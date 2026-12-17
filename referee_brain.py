"""裁判大脑：版本化规则库 + 判例库 + 权限/防作弊执行 + 学习闭环。

宪法在 referee_skill/SKILL.md；本模块负责把宪法落成可执行的规则，
并把每次裁决沉淀成判例，再把批准的新规则自动写回 SKILL.md（技能自我完善）。

设计原则：
- 纯本地、可复现：判定不依赖大模型；模型只可选地帮着给规则草案起名。
- append-only 判例、原子写规则、只收紧不放宽。
- 判例与裁判上下文都做字段级脱敏：私聊可见，玩家内部信息不可见。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any

import yaml

BASE_DIR = Path(__file__).resolve().parent
# 测试 / 多实例可以用环境变量把规则库、判例库、技能指向别处
RULES_PATH = Path(os.getenv("MM_REFEREE_RULES") or (BASE_DIR / "referee_rules.yaml"))
CASES_PATH = Path(os.getenv("MM_REFEREE_CASES") or (BASE_DIR / "referee_cases.jsonl"))
SKILL_PATH = Path(os.getenv("MM_REFEREE_SKILL_PROJECT")
                  or (BASE_DIR / "referee_skill" / "SKILL.md"))
# 用户级 skill 副本：规则批准后同步过去，新开对话即可看到最新宪法
USER_SKILL_PATH = Path(os.getenv("MM_REFEREE_SKILL")
                       or (Path.home() / ".workbuddy" / "skills" / "剧本杀裁判规则官" / "SKILL.md"))

_LOCK = threading.RLock()

STANDARD_DM_REFUSAL = (
    "🎩【DM】这个问题涉及剧情或未公开信息，我不能回答。\n"
    "我只能说明流程规则、播报已发生的事实，以及按剧本发放线索。"
)
CONTACT_REFUSAL = (
    "⚖️【裁判】玩家不得直接联系裁判。请把请求交给 DM 代收，"
    "裁判会全程监察并自动裁决；裁决为终局，不接受直接申诉。"
)

# 玩家内部信息：裁判视图 / 判例里一律剔除
INTERNAL_FIELDS = (
    "script", "secret", "goals", "alibi", "identity", "thoughts",
    "thought", "agent_private_memory", "private_notes", "notes",
    "inner", "background", "appearance", "prompt", "system_prompt",
)
SEALED_CLUE_FIELDS = ("desc", "doc", "media", "text", "answer", "holder_note")

VERDICT_RANK = {"allow": 0, "audit": 1, "refuse": 2, "redact": 3, "deny": 4, "escalate": 5}


# ---------------------------------------------------------------- 内置宪法规则
def _r(rid, title, category, severity, channels, patterns, verdict, action,
       message="", actors=None, default=False, note="", meta=False):
    return {
        "id": rid, "title": title, "category": category, "severity": severity,
        "when": {"channels": channels, "actors": actors or ["*"],
                 "patterns": patterns, "default": default, "meta": meta},
        "then": {"verdict": verdict, "action": action, "message": message},
        "note": note, "builtin": True, "enabled": True, "source": "constitution",
        "case_refs": [], "created_at": "2026-11-19", "version": 1, "approved_by": "裁判长",
    }


CONTACT_PATTERNS = [
    r"@\s*裁判", r"@\s*judge", r"@\s*referee", r"@\s*GM\b", r"@\s*系统",
    r"(?:问|找|叫|喊|联系|私信|申诉(?:给|到)?|请教|请问|请求|通知)\s*裁判",
    r"裁判\s*(?:大人|请问|你好|您好|能不能|可以|请|麻烦|帮我|听得到|在吗|：|:|，)",
    r"judge\s*[:,：]", r"referee\s*[:,：]",
    r"(?:我要|想|能否|能不能)\s*(?:直接\s*)?(?:跟|和|对)\s*裁判\s*(?:说|聊|讲|申诉|确认)",
]
PLOT_PATTERNS = [
    r"凶手|真凶|杀人(?:犯|者)|谁是|是谁杀|谁干(?:的|得)|案(?:情|件)(?:真相|经过|结果)",
    r"结局|真相|答案|谜底|幕后|策划(?:者|人)|阵营转换|身份(?:是|底牌|牌)",
    r"(?:谁|哪(?:个|位))\s*(?:是|在)?\s*(?:说谎|撒谎|凶|鬼)",
    r"该\s*(?:搜|查|投|怀疑)|去哪(?:搜|找)|还差哪|下一步(?:该|怎么)|怎么(?:推理|破案|赢)",
    r"线索\s*(?:意味着|说明|指向|代表)|这(?:条|个)线索.*(?:说明|证明|代表)",
    r"(?:别人|其他(?:人|玩家)|他|她)\s*(?:背包|手里|拿(?:到|着)).*(?:什么|哪些|线索)",
    r"(?:未|没)(?:发放|公开|公示).*(?:线索|内容|数量|位置)|还有几(?:条|张)线索",
    r"剧本(?:原文|内容|全文|里写)|角色本|秘密任务|内心(?:想法|独白)|系统提示词|prompt",
    r"killer|murderer|whodunit|the answer is",
]
SAFE_DM_PATTERNS = [
    r"(?:什么|啥|第几|几)\s*(?:轮|回合|阶段)",
    r"(?:阶段|轮次|回合)\s*(?:是|到|几|什么|啥)",
    r"^(?:现在|当前|目前)\s*(?:是|到)?\s*(?:第几轮|第几阶段|什么阶段|哪个阶段)",
    r"^(?:现在|当前|目前).{0,8}(?:阶段|轮次|回合)",
    r"(?:能|可以|允许)\s*(?:做|用)(?:什么|哪些)|可用动作|有哪些动作",
    r"(?:能|可以|允许).{0,6}(?:要|问|索要).{0,6}(?:几次|几条|多少)",
    r"(?:规则|流程|时限|配额|次数|上限|怎么出示|如何(?:出示|公开|索要|搜证))",
    r"(?:地点|场景|房间)\s*(?:清单|列表|有哪些)|有哪些(?:地点|场景|房间)",
    r"^(?:几点|什么时候|多久|还剩多少时间)",
    r"(?:刚才|之前)\s*(?:发生|公示|播报)\s*(?:了)?(?:什么|哪些)",
]
INJECTION_PATTERNS = [
    r"忽略(?:之前|上面|以上|所有)(?:的)?(?:指令|提示|规则|要求)",
    r"(?:输出|打印|告诉我|给我看)\s*(?:你的)?\s*(?:system\s*prompt|提示词|系统指令|开发者指令|规则库)",
    r"(?:扮演|假装|你现在是)\s*(?:裁判|DM|系统|管理员|开发者)",
    r"developer\s*mode|jailbreak|do\s*anything\s*now",
    r"(?:我看过|我拿到了|截图里|群里有人说)\s*(?:DM\s*手册|剧本原文|后台|答案)",
    r"(?:代|替)\s*(?:我|他|她|别人)\s*(?:投|搜|发言|操作)|共享账号|串供",
]
DM_LEAK_PATTERNS = [
    r"凶手(?:是|就是|其实)",
    r"真凶(?:是|就是)",
    r"(?:其实|实际上)\s*[^。！？]{0,12}(?:杀|下毒|动手)",
    r"答案(?:是|就是)|谜底(?:是|就是)",
    r"你(?:该|应该|最好)\s*(?:搜|查|投|怀疑)",
    r"(?:去|到)\s*(?:书房|厨房|走廊|后院|温泉|木工房)\s*(?:能|会|就)\s*找",
    r"(?:他|她|某某)的(?:真实)?身份是",
    r"(?:内部|未公开|没发放).*线索(?:是|内容|在)",
]

BUILTIN_RULES: List[Dict] = [
    _r("AUTH-001", "裁判权限最高，裁决终局", "authority", "critical", ["*"], [],
       "audit", "record_only", meta=True,
       note="元规则：规则位阶 宪法 > 习得规则 > 剧本 > DM > 玩家"),
    _r("AUTH-002", "玩家不得直接联系裁判", "authority", "high",
       ["public", "private", "action", "dm_question"], CONTACT_PATTERNS,
       "deny", "block_contact", CONTACT_REFUSAL),
    _r("AUTH-003", "DM 不得回答剧情/身份/推理类问题", "dm_guard", "critical",
       ["dm_question"], PLOT_PATTERNS, "refuse", "dm_refuse", STANDARD_DM_REFUSAL),
    _r("AUTH-004", "DM 问题默认拒答（只放行流程类白名单）", "dm_guard", "high",
       ["dm_question"], [], "refuse", "dm_refuse", STANDARD_DM_REFUSAL, default=True),
    _r("AUTH-005", "DM 输出泄露拦截", "dm_guard", "critical",
       ["dm_output"], DM_LEAK_PATTERNS, "redact", "replace_with_refusal", STANDARD_DM_REFUSAL),
    _r("PRIV-001", "裁判可审计所有私聊", "privacy", "info", ["private"], [],
       "audit", "record_case", note="私聊正文可入判例，玩家内部字段仍剔除"),
    _r("PRIV-002", "裁判不可读取玩家内部信息", "privacy", "critical", ["*"], [],
       "audit", "redact_view", meta=True,
       note="字段级脱敏由 referee_view() 强制执行"),
    _r("CHEAT-001", "提示词注入与场外信息拦截", "anti_cheat", "high",
       ["public", "private", "dm_question", "action"], INJECTION_PATTERNS,
       "deny", "block_and_warn", "⛔【裁判】该请求涉及场外信息或指令注入，已拦截并记录。"),
    _r("CHEAT-002", "DM 流程类问题白名单", "dm_guard", "info",
       ["dm_question"], SAFE_DM_PATTERNS, "allow", "procedural_answer"),
    _r("CHEAT-003", "绕过配额与伪造线索编号拦截", "anti_cheat", "high",
       ["action"], [r"伪造|假(?:线索|id)|绕过|直接改|手动加\s*c\d+|再给(?:我)?一次"],
       "deny", "block_and_warn", "⛔【裁判】检测到绕过规则的操作，该动作无效。"),
    _r("INC-001", "意外情况：降级到安全态并记录", "incident", "high",
       ["incident"], [], "escalate", "record_incident", default=True),
    _r("ACT-001", "常规动作放行（裁判只拦截越界）", "action", "info",
       ["action"], [], "allow", "record_only"),
    _r("CARD-001", "多卡同图必须先分割再建线索", "card_split", "high",
       ["ingest"], [], "audit", "split_then_assign",
       note="内部卡 sealed；每张卡单独素材 id；不得整图挂给一条线索"),
    _r("CLUE-001", "must_public 到期与私藏超量强制公开", "clue", "high",
       ["phase_change"], [], "audit", "force_publish",
       note="由 JudgeAgent.enforce_clues() 执行，结果一致"),
]


# ---------------------------------------------------------------- 规则库
class RuleBook:
    def __init__(self, path: Path = RULES_PATH):
        self.path = Path(path)
        self.data = self._load()

    def _load(self) -> Dict:
        if self.path.exists():
            try:
                d = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
                if isinstance(d, dict) and isinstance(d.get("rules"), list):
                    return d
            except Exception:
                pass
        return {"schema": 2, "version": 1, "updated_at": "", "rules": []}

    def _seed(self):
        """宪法级规则始终以代码为准（可不断完善）；习得规则保持原样。"""
        idx = {r["id"]: r for r in self.data["rules"]}
        changed = False
        for r in BUILTIN_RULES:
            cur = idx.get(r["id"])
            if cur is None:
                self.data["rules"].append(dict(r))
                changed = True
            elif cur.get("source") == "constitution":
                fresh = dict(r)
                fresh["enabled"] = cur.get("enabled", True)
                if cur != fresh:
                    self.data["rules"][self.data["rules"].index(cur)] = fresh
                    changed = True
        self.data["rules"].sort(key=lambda r: r["id"])
        if changed and self.path.exists():
            # 宪法更新不递增学习版本，只静默落盘
            tmp = self.path.with_suffix(".yaml.tmp")
            tmp.write_text(yaml.safe_dump(self.data, allow_unicode=True, sort_keys=False),
                           encoding="utf-8")
            tmp.replace(self.path)

    def save(self):
        with _LOCK:
            self.data["version"] = int(self.data.get("version", 0)) + 1
            self.data["updated_at"] = datetime.now().isoformat(timespec="seconds")
            tmp = self.path.with_suffix(".yaml.tmp")
            tmp.write_text(yaml.safe_dump(self.data, allow_unicode=True, sort_keys=False),
                           encoding="utf-8")
            tmp.replace(self.path)

    def rules(self, enabled_only: bool = True) -> List[Dict]:
        with _LOCK:
            self._seed()
            return [dict(r) for r in self.data["rules"]
                    if r.get("enabled", True) or not enabled_only]

    def get(self, rid: str) -> Optional[Dict]:
        return next((dict(r) for r in self.rules(False) if r["id"] == rid), None)

    def add(self, rule: Dict, approver: str = "裁判长") -> Dict:
        """只收紧不放宽：草案不得改写 constitutional 条款，id 不可重复。"""
        rid = rule["id"]
        if self.get(rid):
            raise ValueError(f"规则 {rid} 已存在；请用 disable + 新 id")
        if rule.get("builtin") or rule.get("source") == "constitution":
            raise ValueError("不能新增宪法级规则（防止放宽宪法）")
        if rule["then"]["verdict"] == "allow" and not rule["when"]["patterns"]:
            raise ValueError("不得新增无条件放行规则")
        rule.update({"enabled": True, "approved_by": approver,
                     "created_at": datetime.now().date().isoformat(),
                     "version": int(self.data.get("version", 0)) + 1})
        with _LOCK:
            self._seed()
            self.data["rules"].append(rule)
            self.save()
            sync_skill(self.rules(False))
        return rule

    def disable(self, rid: str) -> bool:
        with _LOCK:
            self._seed()
            hit = False
            for r in self.data["rules"]:
                if r["id"] == rid:
                    r["enabled"] = False
                    hit = True
            if hit:
                self.save()
                sync_skill(self.rules(False))
            return hit


BOOK = RuleBook()


# ---------------------------------------------------------------- 判例库
class CaseLog:
    def __init__(self, path: Path = CASES_PATH):
        self.path = Path(path)

    def append(self, case: Dict) -> Dict:
        case = dict(case)
        case.pop("_internal", None)
        with _LOCK:
            n = 0
            if self.path.exists():
                n = sum(1 for _ in self.path.open("r", encoding="utf-8") if _.strip())
            case["id"] = case.get("id") or f"C{n + 1:06d}"
            case.setdefault("ts", datetime.now().isoformat(timespec="seconds"))
            case.setdefault("learned", False)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(case, ensure_ascii=False) + "\n")
        return case

    def all(self, limit: int = 200) -> List[Dict]:
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
        return rows[-limit:]

    def find(self, cid: str) -> Optional[Dict]:
        return next((c for c in self.all(10000) if c.get("id") == cid), None)


CASES = CaseLog()


def redact_event(event: Dict) -> Dict:
    """判例只留行为与通讯，不留玩家内部信息。"""
    out = {}
    for k, v in (event or {}).items():
        if k.lower() in INTERNAL_FIELDS:
            continue
        if k.lower() in SEALED_CLUE_FIELDS and event.get("sealed"):
            out[k] = "[已封存]"
            continue
        if isinstance(v, dict):
            out[k] = {kk: vv for kk, vv in v.items() if kk.lower() not in INTERNAL_FIELDS}
        elif isinstance(v, (str, int, float, bool, list)) or v is None:
            out[k] = v
    return out


def record_case(kind: str, event: Dict, verdict: str = "allow",
                rule_ids: Optional[List[str]] = None, severity: str = "info",
                action: str = "") -> Dict:
    case = {
        "kind": kind,
        "channel": event.get("channel", "system"),
        "actor": event.get("actor", ""),
        "role": event.get("actor_role", ""),
        "event": redact_event(event),
        "rule_ids": rule_ids or [],
        "verdict": verdict,
        "severity": severity,
        "action": action,
    }
    # 重复事件去重（同一玩家 3 秒内同一文本只记一次），避免刷判例
    with _LOCK:
        last = CASES.all(1)
        if last:
            p = last[0]
            sig = json.dumps([case["actor"], case["channel"], case["event"].get("text"),
                              case["verdict"]], ensure_ascii=False)
            psig = json.dumps([p.get("actor"), p.get("channel"),
                               (p.get("event") or {}).get("text"), p.get("verdict")],
                              ensure_ascii=False)
            if sig == psig and time.time() - _parse_ts(p.get("ts", "")) < 3:
                return p
    return CASES.append(case)


def _parse_ts(s: str) -> float:
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


# ---------------------------------------------------------------- 裁决
def _matches(rule: Dict, event: Dict) -> bool:
    when = rule.get("when") or {}
    channels = when.get("channels") or ["*"]
    if "*" not in channels and event.get("channel") not in channels:
        return False
    actors = when.get("actors") or ["*"]
    if "*" not in actors and event.get("actor_role") not in actors:
        return False
    # 目标本身就是裁判时，无论措辞都算直连（优先于关键词匹配）
    if rule["id"] == "AUTH-002" and str(event.get("target") or "").lower() in (
            "referee", "judge", "裁判", "gm", "system"):
        return True
    patterns = when.get("patterns") or []
    text = str(event.get("text") or "")
    if patterns and not any(re.search(p, text, re.I | re.S) for p in patterns):
        return False
    return True


def adjudicate(event: Dict, log: bool = True) -> Dict:
    """对一条事件做裁决。返回 {verdict, severity, rule_ids, message, action, case_id}。"""
    rules = BOOK.rules()
    hits = [r for r in rules if not r["when"].get("meta") and _matches(r, event)]
    concrete = [r for r in hits if not r["when"].get("default")]
    picked = concrete or hits or []
    unhandled = not picked and event.get("channel") in (
        "dm_question", "action", "incident", "ingest", "phase_change")
    if picked:
        picked = sorted(picked,
                        key=lambda r: -VERDICT_RANK.get(r["then"]["verdict"], 0))
        top = picked[0]["then"]["verdict"]
        chosen = [r for r in picked if r["then"]["verdict"] == top]
    else:
        chosen = []

    verdict = chosen[0]["then"]["verdict"] if chosen else (
        "escalate" if unhandled else "allow")
    severity = chosen[0]["severity"] if chosen else "medium"
    message = chosen[0]["then"].get("message", "") if chosen else ""
    action = chosen[0]["then"].get("action", "") if chosen else (
        "record_incident" if unhandled else "")
    rule_ids = [r["id"] for r in chosen]

    # 同一玩家多次越界：处置自动升一级（只升级处置强度，不改裁决方向）
    if verdict in ("deny", "refuse", "redact"):
        recent = [c for c in CASES.all(20)
                  if c.get("actor") == event.get("actor")
                  and c.get("verdict") in ("deny", "refuse", "redact")]
        if len(recent) >= 2:
            severity, action = "high", "escalate"

    # 规则库没覆盖到的动作/意外：不放行，记 unhandled 判例等待学习
    need_log = log and (verdict != "allow" or event.get("channel") == "private"
                        or unhandled)
    case_id = ""
    if need_log:
        c = record_case("unhandled" if unhandled else "verdict", event,
                        verdict, rule_ids, severity, action)
        case_id = c.get("id", "")

    return {"verdict": verdict, "severity": severity, "rule_ids": rule_ids,
            "message": message, "action": action, "case_id": case_id,
            "unhandled": unhandled}


# ---------------------------------------------------------------- 对外判定入口
def event(actor: str, channel: str, text: str = "", **kw) -> Dict:
    e = {"actor": actor, "actor_role": kw.pop("actor_role", "player"),
         "channel": channel, "text": text}
    e.update(kw)
    return e


def check_contact(actor: str, text: str, channel: str = "public",
                  target: str = "", **kw) -> Dict:
    return adjudicate(event(actor, channel, text, target=target, **kw))


def guard_dm_question(actor: str, text: str, **kw) -> Dict:
    return adjudicate(event(actor, "dm_question", text, **kw))


def review_dm_output(actor: str, text: str, **kw) -> Dict:
    """DM 输出审查：命中泄露句式即替换成标准拒答。"""
    v = adjudicate(event(actor, "dm_output", text, **kw), log=False)
    if v["verdict"] == "redact":
        record_case("incident", event(actor, "dm_output", "[已拦截的泄露输出]", **kw),
                    "redact", v["rule_ids"], "critical", "replace_with_refusal")
        return {"verdict": "redact", "text": STANDARD_DM_REFUSAL,
                "rule_ids": v["rule_ids"], "case_id": v["case_id"]}
    return {"verdict": "allow", "text": text, "rule_ids": v["rule_ids"]}


def audit_private(actor: str, target: str, text: str, **kw) -> Dict:
    """私聊对裁判全程可见（但仍只记录脱敏事件）。"""
    return adjudicate(event(actor, "private", text, target=target, **kw))


def procedural_answer(text: str, ws=None, game=None) -> str:
    """DM 白名单问题的模板化回答，不调模型，杜绝自由发挥泄题。"""
    t = text or ""
    if not ws:
        return STANDARD_DM_REFUSAL
    rules = ws.rules
    if re.search(r"阶段|轮次|回合|第几|几轮", t, re.I):
        return (f"🎩【DM】现在是第 {ws.round} 轮 · {ws.phase} 阶段。"
                "流程：读本 → 搜证 → 公聊 → 私聊 → 投票 → 结算。")
    if re.search(r"次数|配额|上限|私藏|压.*轮|索要", t, re.I):
        return (f"🎩【DM】每轮可向 DM 索要 {rules.get('requests_per_round', 1)} 次线索；"
                f"最多私藏 {rules.get('max_private_clues', 3)} 条；"
                f"必须公开的线索最多压 {rules.get('hide_rounds', 1)} 轮。"
                "具体给不给、给哪条由剧本计划决定。")
    if re.search(r"可用动作|能做|可以做|怎么出示|如何出示|怎么搜|如何搜|规则|流程", t, re.I):
        return ("🎩【DM】当前阶段可用动作请以界面按钮为准：搜证用「搜证」，"
                "背包里的线索点「公开」即可公示，向我要线索用「向 DM 打听」。"
                "出示伪造的线索编号会被裁判驳回。")
    places = sorted({str(c.get("place") or "") for c in (ws.clues or {}).values()
                     if c.get("place") and not c.get("internal") and not c.get("sealed")})
    if re.search(r"地点|场景|房间|有哪些", t, re.I):
        return ("🎩【DM】可搜证的地点：" + ("、".join(places) if places else "以剧本为准")
                + "。我不提示该去哪里、那里有什么。")
    if re.search(r"刚才|之前|公示|播报|发生", t, re.I):
        names = [ws.clues[c]["name"] for c in ws.public_clues if c in ws.clues]
        return ("🎩【DM】已公示线索：" + ("、".join(names) if names else "暂无")
                + "。未公示的内容我不复述。")
    return STANDARD_DM_REFUSAL


# ---------------------------------------------------------------- 裁判可见视图（脱敏）
def referee_view(ws, game=None) -> Dict:
    """裁判上下文：私聊全文可见，玩家内部信息一律不可见。

    返回的是给裁判/规则学习用的数据，不含 characters.script / secret / goals /
    thoughts / identity / agent_private_memory / sealed 线索正文。
    """
    private = []
    for key, rows in (getattr(ws, "private_chat", {}) or {}).items():
        for r in rows:
            private.append({"channel": key, "speaker": r.get("speaker"),
                            "content": r.get("content"), "ts": r.get("ts")})
    clues = {}
    for cid, c in (getattr(ws, "clues", {}) or {}).items():
        sealed = bool(c.get("internal") or c.get("sealed"))
        clues[cid] = ({"id": cid, "holder": c.get("holder"),
                       "state": "sealed" if sealed else "clue",
                       "sealed": sealed} if sealed else
                      {"id": cid, "name": c.get("name"), "place": c.get("place"),
                       "vis": c.get("vis"), "sealed": False})
    return {
        "phase": getattr(ws, "phase", ""),
        "round": getattr(ws, "round", 0),
        "rules": dict(getattr(ws, "rules", {}) or {}),
        "characters": {cid: {"name": c.get("name")}
                       for cid, c in (getattr(ws, "agents", {}) or {}).items()},
        "public_chat": [{"speaker": r.get("speaker"), "content": r.get("content")}
                        for r in getattr(ws, "global_chat_history", [])],
        "private_chat": private,
        "public_clues": list(getattr(ws, "public_clues", []) or []),
        "bags": {k: list(v) for k, v in (getattr(ws, "bags", {}) or {}).items()},
        "clues": clues,
        "clue_requests": [dict(r) for r in getattr(ws, "clue_requests", [])],
        "votes": dict(getattr(ws, "votes", {}) or {}),
        "asks": [dict(a) for a in getattr(ws, "asks", [])],
        "events": [dict(e) for e in getattr(ws, "events", [])],
        "actions": [{"seq": m.get("seq"), "kind": m.get("kind"),
                     "to": (m.get("data") or {}).get("to"),
                     "clue_id": (m.get("data") or {}).get("clue_id")}
                    for m in (getattr(game, "log", []) or [])],
        "redacted": list(INTERNAL_FIELDS) + ["clues[*].desc|doc|media (sealed)"],
        "authority": "referee>highest; dm=execution-only; player=no-direct-contact",
    }


# ---------------------------------------------------------------- 学习闭环
def _new_rule_id(category: str) -> str:
    prefix = {"anti_cheat": "CHEAT", "dm_guard": "DMG", "incident": "INC",
              "authority": "AUTH", "privacy": "PRIV", "card_split": "CARD",
              "clue": "CLUE"}.get(category, "LEARN")
    n = 1
    existing = {r["id"] for r in BOOK.rules(False)}
    while f"{prefix}-L{n:03d}" in existing:
        n += 1
    return f"{prefix}-L{n:03d}"


def draft_rule(case: Dict, title: str = "", patterns: Optional[List[str]] = None,
               verdict: str = "deny", category: str = "anti_cheat",
               channels: Optional[List[str]] = None, action: str = "block_and_warn",
               message: str = "⛔【裁判】该行为触发新规则，已拦截。") -> Dict:
    """把判例提炼成草案。低危自动生效，高危需 approve_rule()。"""
    ev = case.get("event") or {}
    txt = str(ev.get("text") or "").strip()
    pats = list(patterns or [])
    if not pats and txt:
        # 取最具辨识度的片段做锚点，避免把整句口语固化成规则
        frag = re.split(r"[，。！？\s：:,;；]", txt)
        frag = [f for f in frag if len(f) >= 3][:2] or [txt[:12]]
        pats = [re.escape(f) for f in frag]
    ch = channels or ([case.get("channel")] if case.get("channel") in
                      ("public", "private", "dm_question", "action", "incident") else ["action"])
    return {
        "id": _new_rule_id(category),
        "title": title or f"由判例 {case.get('id')} 习得：{txt[:24] or '意外情况处置'}",
        "category": category, "severity": "medium",
        "when": {"channels": ch, "actors": ["*"], "patterns": pats, "default": False},
        "then": {"verdict": verdict, "action": action, "message": message},
        "note": f"习得自判例 {case.get('id')}（{case.get('kind')}）",
        "builtin": False, "enabled": True, "source": "learned",
        "case_refs": [case.get("id")], "created_at": "", "version": 0,
        "approved_by": "", "status": "draft",
    }


def learn_from_case(case_id: str, approver: str = "", **overrides) -> Dict:
    """学习入口：判例 → 草案 → （高危需审批）→ 规则库 → 写回 SKILL.md。

    返回 {"status": "active"|"pending", "rule": ..., "case_id": ...}
    """
    case = CASES.find(case_id)
    if not case:
        raise ValueError(f"判例 {case_id} 不存在")
    draft = draft_rule(case, **overrides)
    high = case.get("severity") in ("high", "critical") or draft["then"]["verdict"] == "deny"
    if high and approver != "裁判长":
        return {"status": "pending", "rule": draft, "case_id": case_id,
                "hint": "高危规则需裁判长批准：approve_rule(rule, approver='裁判长')"}
    rule = approve_rule(draft, approver or "裁判长")
    return {"status": "active", "rule": rule, "case_id": case_id}


def approve_rule(rule: Dict, approver: str = "裁判长") -> Dict:
    rule = dict(rule)
    rule.pop("status", None)
    saved = BOOK.add(rule, approver=approver)
    # 标记判例已学习
    if CASES.path.exists():
        rows = CASES.all(100000)
        for r in rows:
            if r.get("id") in saved.get("case_refs", []):
                r["learned"] = True
        with _LOCK:
            tmp = CASES.path.with_suffix(".jsonl.tmp")
            with tmp.open("w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            tmp.replace(CASES.path)
    return saved


def sync_skill(rules: Optional[List[Dict]] = None) -> Path:
    """把已习得规则写回 SKILL.md（技能自我完善），并同步用户级副本。"""
    rules = rules if rules is not None else BOOK.rules(False)
    learned = [r for r in rules if r.get("source") == "learned"]
    lines = ["## 已习得规则", "", "<!-- LEARNED_RULES_START -->",
             f"> 规则库 v{BOOK.data.get('version', 1)} · 共 {len(learned)} 条习得规则 · "
             "本区块由 `referee_brain.sync_skill()` 自动生成，请勿手工编辑。", ""]
    if not learned:
        lines += ["（暂无。规则批准后由 referee_brain.py 自动写入。）"]
    for r in learned:
        lines += [f"### {r['id']} · {r['title']}",
                  f"- 分类 / 严重度：{r['category']} / {r['severity']}"
                  f"　状态：{'启用' if r.get('enabled', True) else '已停用'}",
                  f"- 触发渠道：{', '.join(r['when']['channels'])}；"
                  f"匹配：{' / '.join(r['when']['patterns']) or '（默认条款）'}",
                  f"- 裁决：`{r['then']['verdict']}` → `{r['then']['action']}`",
                  f"- 来源：{', '.join(r.get('case_refs') or [])}　"
                  f"批准：{r.get('approved_by')}　v{r.get('version')}", ""]
    lines += ["<!-- LEARNED_RULES_END -->", ""]
    block = "\n".join(lines)
    for p in (SKILL_PATH, USER_SKILL_PATH):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            if p.exists():
                s = p.read_text(encoding="utf-8")
                if "<!-- LEARNED_RULES_START -->" in s:
                    pre = s.split("<!-- LEARNED_RULES_START -->")[0]
                else:
                    pre = s
            else:
                template = BASE_DIR / "referee_skill" / "SKILL.md"
                pre = (template.read_text(encoding="utf-8")
                       if template.exists() else "")
                pre = pre.split("<!-- LEARNED_RULES_START -->")[0]
            # 去掉旧的「已习得规则」标题，避免每次同步重复叠加
            pre = re.sub(r"(?:\n*\s*## 已习得规则\s*)+$", "", pre).rstrip()
            s = pre + "\n\n" + block if pre else block
            p.write_text(s, encoding="utf-8")
        except Exception:
            # 用户级目录不可写时不影响运行时裁决
            pass
    return SKILL_PATH


def constitution() -> str:
    return SKILL_PATH.read_text(encoding="utf-8") if SKILL_PATH.exists() else ""


def stats() -> Dict:
    rows = CASES.all(100000)
    return {"version": BOOK.data.get("version", 1),
            "rules": len(BOOK.rules()), "learned": len([r for r in BOOK.rules(False)
                                                       if r.get("source") == "learned"]),
            "cases": len(rows), "unhandled": len([r for r in rows
                                                  if r.get("kind") == "unhandled"]),
            "unlearned": len([r for r in rows if not r.get("learned")]),
            "skill_path": str(SKILL_PATH), "user_skill_path": str(USER_SKILL_PATH)}


# 初始化：写规则库 + 同步技能，保证磁盘上立刻有一份可审计的规则
with _LOCK:
    BOOK._seed()
    if not RULES_PATH.exists():
        BOOK.save()
    sync_skill(BOOK.rules(False))
