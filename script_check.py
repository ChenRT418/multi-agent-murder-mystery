"""剧本校验器：在开局前把结构性问题挑出来，别等玩家跑到第三幕才崩。

用法：
    python script_check.py sample_script.yaml
    python main.py --check sample_script.yaml

退出码：0=无 error，1=有 error。
"""
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

import yaml

from memory_store import PHASES

IDENTITIES = {"ai_killer", "killer", "npc", "civilian"}
EVENT_TYPES = {"asked", "clue_shown", "whispered"}
VIS_TYPES = {"public", "private", "must_public"}
RULE_KEYS = {"requests_per_round", "max_private_clues", "hide_rounds", "dm_release"}
ACTION_HINT = "检查 yaml 缩进、字段名拼写"


@dataclass
class Issue:
    level: str          # error / warn
    where: str
    msg: str

    def __str__(self) -> str:
        tag = "❌" if self.level == "error" else "⚠️"
        return f"{tag} [{self.where}] {self.msg}"


def _err(out: List[Issue], where: str, msg: str) -> None:
    out.append(Issue("error", where, msg))


def _warn(out: List[Issue], where: str, msg: str) -> None:
    out.append(Issue("warn", where, msg))


def validate_script(data: Dict) -> List[Issue]:
    out: List[Issue] = []
    if not isinstance(data, dict):
        _err(out, "root", "剧本必须是 YAML 映射（键值结构）")
        return out

    meta = data.get("meta") or {}
    mode = (meta.get("mode") or "pvp").lower()
    if mode not in ("pvp", "auto"):
        _err(out, "meta.mode", f"只能是 pvp（人机对局）或 auto（全 AI 自动），当前 {mode!r}")
    if not meta.get("name"):
        _warn(out, "meta.name", "没写剧本名，控制台会显示「未命名」")
    for ph in (meta.get("phase_lines") or {}):
        if ph not in PHASES:
            _err(out, f"meta.phase_lines.{ph}", f"未知阶段，合法值：{PHASES}")

    rules = meta.get("rules") or {}
    if rules and not isinstance(rules, dict):
        _err(out, "meta.rules", "必须是映射")
        rules = {}
    for k, v in (rules or {}).items():
        if k not in RULE_KEYS:
            _warn(out, f"meta.rules.{k}", f"未知规则项，可用：{sorted(RULE_KEYS)}")
        elif k == "dm_release":
            if not isinstance(v, bool):
                _err(out, f"meta.rules.{k}", "必须是 true/false")
        elif not isinstance(v, int) or v < 0:
            _err(out, f"meta.rules.{k}", "必须是非负整数")

    # ---------- 角色 ----------
    chars = data.get("characters") or {}
    if not isinstance(chars, dict) or not chars:
        _err(out, "characters", "至少要有一个角色")
        chars = {}
    killers = []
    for cid, c in chars.items():
        if not isinstance(c, dict):
            _err(out, f"characters.{cid}", "角色必须是映射")
            continue
        for f in ("name", "secret", "background"):
            if not c.get(f):
                _err(out, f"characters.{cid}.{f}", "必填字段缺失")
        ident = c.get("identity")
        if ident not in IDENTITIES:
            _err(out, f"characters.{cid}.identity", f"必须是 {IDENTITIES} 之一，当前 {ident!r}")
        elif ident in ("ai_killer", "killer"):
            killers.append(cid)
        if not c.get("alibi"):
            _warn(out, f"characters.{cid}.alibi", "没写对外不在场证明，多轮追问容易前后不一致")
    if not killers:
        _err(out, "characters", "至少要有一个凶手（identity: killer）")
    elif len(killers) > 1:
        _warn(out, "characters",
              f"{len(killers)} 个凶手：{killers}，请在剧本里写清是合谋还是各自动手")

    # ---------- 线索 ----------
    clues = data.get("clues") or {}
    if not isinstance(clues, dict):
        _err(out, "clues", "clues 必须是映射")
        clues = {}
    holders: List[str] = []
    dm_planned = 0
    for cid, c in clues.items():
        if not isinstance(c, dict):
            _err(out, f"clues.{cid}", "线索必须是映射")
            continue
        for f in ("name", "desc"):
            if not c.get(f):
                _err(out, f"clues.{cid}.{f}", "必填字段缺失")
        if not c.get("place"):
            _warn(out, f"clues.{cid}.place", "没写地点，按地点搜证时永远搜不到")

        holder = c.get("holder")
        if holder is not None:
            if holder in chars:
                holders.append(cid)
            else:
                _err(out, f"clues.{cid}.holder", f"角色 {holder!r} 不存在")

        vis = c.get("vis")
        if vis is not None and vis not in VIS_TYPES:
            _err(out, f"clues.{cid}.vis", f"必须是 {sorted(VIS_TYPES)} 之一，当前 {vis!r}")

        media = c.get("media")
        if media is not None:
            if not isinstance(media, list) or not all(isinstance(a, str) for a in media):
                _err(out, f"clues.{cid}.media", "必须是素材 id 列表，如 [m1a2b3c4d5]")
            else:
                try:
                    import media_store
                    missing = [a for a in media if not media_store.get(a)]
                    if missing:
                        _warn(out, f"clues.{cid}.media",
                              f"素材不存在：{missing}（前端会显示占位）")
                except Exception:
                    pass

        doc = c.get("doc")
        if doc is not None and not isinstance(doc, str):
            _err(out, f"clues.{cid}.doc", "必须是文本块")

        d = c.get("dm")
        if d is not None:
            if not isinstance(d, dict):
                _err(out, f"clues.{cid}.dm", "dm 必须是映射，如 {round: 1, phase: search, to: all}")
            else:
                dm_planned += 1
                rr = d.get("round")
                if rr is not None and (not isinstance(rr, int) or rr < 1):
                    _err(out, f"clues.{cid}.dm.round", "必须是 >=1 的整数")
                ph = d.get("phase")
                if ph is not None and ph not in PHASES:
                    _err(out, f"clues.{cid}.dm.phase", f"未知阶段，合法值：{PHASES}")
                to = d.get("to")
                if to not in (None, "all", "*") and to not in chars:
                    _err(out, f"clues.{cid}.dm.to", f"角色 {to!r} 不存在（全场发请用 all）")
                if "on_request" in d and not isinstance(d["on_request"], bool):
                    _err(out, f"clues.{cid}.dm.on_request", "必须是 true/false")

        req = c.get("requestable")
        if req is not None and not isinstance(req, bool):
            _err(out, f"clues.{cid}.requestable", "必须是 true/false")

    if clues and not dm_planned:
        _warn(out, "clues", "没有线索配置 dm 计划，DM 不会按轮自动发线索")
    if clues and not holders:
        _warn(out, "clues", "没有线索配置 holder，开局不会预分配给角色")

    # ---------- 分幕 ----------
    acts = data.get("acts") or []
    if not isinstance(acts, list):
        _err(out, "acts", "acts 必须是列表")
        acts = []
    if acts and len(acts) < 3:
        _warn(out, "acts", f"只有 {len(acts)} 幕，建议至少 3 幕（开局 / 搜证 / 终局）")
    seen = set()
    for i, act in enumerate(acts):
        where = f"acts[{i}]"
        if not isinstance(act, dict):
            _err(out, where, "分幕必须是映射")
            continue
        aid = act.get("act_id")
        if not aid:
            _err(out, where, "缺 act_id")
        elif aid in seen:
            _err(out, f"{where}.act_id", f"act_id 重复：{aid}")
        else:
            seen.add(aid)
        if not (act.get("text") or "").strip():
            _warn(out, f"{where}.text", "正文为空，下发给玩家会是空白")

        u = act.get("unlock") or {}
        if u.get("phase") and u["phase"] not in PHASES:
            _err(out, f"{where}.unlock.phase", f"未知阶段 {u['phase']}，合法值：{PHASES}")
        if "min_clues" in u and (not isinstance(u["min_clues"], int) or u["min_clues"] < 0):
            _err(out, f"{where}.unlock.min_clues", "必须是非负整数")
        if u.get("requires_clue") and u["requires_clue"] not in clues:
            _err(out, f"{where}.unlock.requires_clue", f"线索 {u['requires_clue']} 不存在")

        conds = u.get("events")
        if conds is not None and not isinstance(conds, list):
            _err(out, f"{where}.unlock.events", "events 必须是列表（AND 关系）")
            conds = []
        for j, cond in enumerate(conds or []):
            cw = f"{where}.unlock.events[{j}]"
            if not isinstance(cond, dict):
                _err(out, cw, "事件条件必须是映射")
                continue
            etype = cond.get("type")
            if etype not in EVENT_TYPES:
                _err(out, f"{cw}.type", f"必须是 {EVENT_TYPES} 之一，当前 {etype!r}")
                continue
            target = cond.get("target")
            if etype in ("asked", "whispered") and target not in chars:
                _err(out, f"{cw}.target", f"角色 {target!r} 不存在")
            if etype == "clue_shown" and target not in clues:
                _err(out, f"{cw}.target", f"线索 {target!r} 不存在")
            cnt = cond.get("count", 1)
            if not isinstance(cnt, int) or cnt < 1:
                _err(out, f"{cw}.count", "必须是 >=1 的整数")

        for j, item in enumerate(act.get("on_unlock") or []):
            ow = f"{where}.on_unlock[{j}]"
            if isinstance(item, str):
                continue
            if not isinstance(item, dict):
                _err(out, ow, "必须是字符串或映射")
                continue
            tgt = item.get("target")
            if tgt not in (None, "all", "*") and tgt not in chars:
                _err(out, f"{ow}.target", f"角色 {tgt!r} 不存在（广播请用 all）")
            if not (item.get("say") or "").strip():
                _err(out, f"{ow}.say", "注入的事实不能为空")

    # ---------- 结局 ----------
    endings = data.get("endings") or {}
    ending_keys = ["catch_killer", "miss_killer"]
    if len(killers) > 1:
        ending_keys = ["catch_some", "miss_all"]
    for key in ending_keys:
        if key not in endings:
            _warn(out, f"endings.{key}", "缺这个结局，结算时会显示占位文本")
        elif not (endings[key] or {}).get("text"):
            _warn(out, f"endings.{key}.text", "结局正文为空")

    return out


def check_file(path) -> List[Issue]:
    p = Path(path)
    if not p.exists():
        return [Issue("error", "file", f"找不到文件：{p}")]
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        return [Issue("error", "yaml", f"YAML 解析失败：{e}")]
    return validate_script(data)


def has_error(issues: List[Issue]) -> bool:
    return any(i.level == "error" for i in issues)


def report(path) -> bool:
    """打印报告，返回是否通过。"""
    issues = check_file(path)
    name = Path(path).name
    errors = [i for i in issues if i.level == "error"]
    warns = [i for i in issues if i.level == "warn"]
    print(f"📋 校验 {name}：{len(errors)} error / {len(warns)} warn")
    for i in issues:
        print("  " + str(i))
    if errors:
        print(f"❌ 未通过，先修上面 {len(errors)} 个问题（{ACTION_HINT}）")
        return False
    print("✅ 通过" + ("（warn 不影响运行）" if warns else ""))
    return True


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "sample_script.yaml"
    sys.exit(0 if report(target) else 1)
