"""裁判编排器（Referee Director）——裁判 Agent 当"总导演"。

职责
----
1. **权限矩阵**（用户硬要求）：
     裁判 Agent  → 读 + 写数据库（唯一写入者）
     DM Agent    → **只读**，且只能读"已由裁判发放"的角色剧本
     玩家        → 只能看到 DM 发给自己的那一轮

2. **按数据库编排流程**：按 round / phase / seq 依次执行 dm_steps
   （speak / give_clue / show_asset / grant_script / vote / custom）。

3. **命令 DM 发放角色剧本**：裁判决定"第几轮、哪个角色、发哪份剧本"，
   DM 只能照做、不能改内容、不能自行决定发给谁。

权限是怎么保证的
----------------
不是靠"记得不要调写方法"，而是**类型层面**：
  - 裁判拿 `RefereeDirector`（有写方法）
  - DM 拿 `DMReadOnlyView`（只暴露查询，**物理上没有写方法**）
  - 玩家拿 `PlayerScriptView`（只能读自己已发放的轮次）
"""
import random
import time
from typing import Any, Dict, List, Optional

import yaml

import script_db as sdb

ROLE_REFEREE = "referee"
ROLE_DM = "dm"
ROLE_PLAYER = "player"

# 一期支持的步骤动作
ACTION_SPEAK = "speak"
ACTION_GIVE_CLUE = "give_clue"
ACTION_SHOW_ASSET = "show_asset"
ACTION_GRANT_SCRIPT = "grant_script"
ACTION_PUBLIC_TASK = "public_task"
ACTION_VOTE = "vote"
# 特殊环节
ACTION_GIVE_PROP = "give_prop"      # 道具发放（只通知，不进背包）
ACTION_NPC_LINE = "npc_line"        # NPC 台词
ACTION_SET_FLAG = "set_flag"        # 打标记，供条件分支使用
ACTION_CUSTOM = "custom"


class PermissionError_(Exception):
    """越权访问。裁判编排器内部用，避免和内置 PermissionError 混淆。"""


# ============================================================
# own-place 守卫（纯函数：一处实现，引擎与编译管线共用）
# ============================================================
def is_own_place(place, holder, own_places=None):
    """地点 place 是否属于 holder 自己的地点（不能搜自己的房间/线索）。

    own_places 为 None 时退化为旧语义：地点字符串 == 持有者标识
    （地点就是玩家名的剧本，如《示例剧本 A》的“角色23/角色22”）。
    给了映射则以映射为准：place 在 own_places[holder] 里才算。
    """
    if not place or not holder:
        return False
    if own_places is not None:
        return place in (own_places.get(holder) or [])
    return place == holder


def derive_own_places(characters, extra=None):
    """人名式自动推导 own_places：{role_id: [中文名, role_id]}（去重去空）。

    地点 == 中文名（《示例剧本 B》式）与地点 == 角色 id（《示例剧本 A》式）
    都覆盖；房间式（《示例剧本 D》）地点与人名无关，需由 extra 显式给出。
    extra 逐人覆盖推导值（显式输入优先于推导）。
    """
    out = {}
    for rid, c in (characters or {}).items():
        vals = []
        for v in ((c or {}).get("name"), rid):
            if v and v not in vals:
                vals.append(v)
        out[rid] = vals
    for rid, vals in (extra or {}).items():
        out[rid] = [v for v in (vals or []) if v]
    return out


def _own_place_warn(msg):
    print(f"WARN own-place: {msg}")


def enforce_own_place_ban(by_round, assign, final_place, own_places=None, avoid=None):
    """确定性禁搜本人地点（纯函数）：分发是轮盘算法，只看顺序不看地点；
    地点与玩家同名时（如《示例剧本 A》的搜证地点就是六名玩家）会把卡分给本人，
    违反手册“不能搜自己的线索”。同轮内换手：只交换两张卡的 dm.to，
    不动轮次/vis/每人总数。返回 [(temp_id_a, temp_id_b)]。
    换无可换时只记日志、不阻塞（verify 会报出）。
    own_places：{role_id: [地点, ...]}，None 时退化为旧语义（地点 == 持有者 id）。
    avoid：{temp_id}，换手对象优先避开这些卡（如关键定时卡；实在无可换时仍只记日志）。
    """
    moves = []
    avoid = set(avoid or [])
    for rnd, lst in sorted(by_round.items()):
        for _ in range(len(lst) + 2):
            bad = [c for c in lst
                   if is_own_place(final_place.get(c["temp_id"]),
                                   assign.get(c["temp_id"]), own_places)]
            if not bad:
                break
            v = bad[0]
            vp = final_place[v["temp_id"]]
            vh = assign.get(v["temp_id"])
            partner = None
            for w in lst:
                if w is v or w["temp_id"] in avoid:
                    continue
                wp = final_place[w["temp_id"]]
                wh = assign.get(w["temp_id"])
                # 换手后：v 的卡给 wh（不能是 vp 的主人），w 的卡给 vh（不能是 wp 的主人）
                if (not is_own_place(vp, wh, own_places)
                        and not is_own_place(wp, vh, own_places)):
                    partner = w
                    break
            if partner is None:
                _own_place_warn(f"R{rnd} {v['temp_id']}（{vp}）无可换手对象，保留原分发")
                break
            assign[v["temp_id"]], assign[partner["temp_id"]] = (
                assign[partner["temp_id"]], assign[v["temp_id"]])
            moves.append((v["temp_id"], partner["temp_id"]))
    return moves


# ============================================================
# 只读视图：DM 与玩家
# ============================================================
class DMReadOnlyView:
    """DM 的只读视图。

    **没有任何写方法**——这就是"DM 不可写数据库"的技术保证。
    发放动作只能由裁判调用 `RefereeDirector.command_grant()` 触发。
    """

    def __init__(self, db: sdb.ScriptDB, script_id: str, room_id: Optional[str] = None):
        # 初始化绕过 __setattr__ 保护，之后身份字段即只读
        object.__setattr__(self, "_db", db)
        object.__setattr__(self, "script_id", script_id)
        object.__setattr__(self, "room_id", room_id)

    # -- 可读 --
    def script_info(self) -> Optional[Dict]:
        return self._db.get_script(self.script_id)

    def clues(self, batch: Optional[int] = None) -> List[Dict]:
        return self._db.clues(self.script_id, batch)

    def lines(self, round: Optional[int] = None) -> List[Dict]:
        return self._db.lines(self.script_id, round)

    def steps(self, round: Optional[int] = None, phase: Optional[str] = None) -> List[Dict]:
        return self._db.steps(self.script_id, round, phase)

    def assets(self, round: Optional[int] = None) -> List[Dict]:
        return self._db.assets(self.script_id, round)

    def role_script(self, role_id: str, round: int) -> Optional[Dict]:
        """只能读到**裁判已发放**的轮次；未发放的返回 None（不透剧透）。"""
        if not self.room_id:
            return None
        if not self._db.is_granted(self.room_id, role_id, round):
            return None
        return self._db.role_script(self.script_id, role_id, round)

    def granted_rounds(self, role_id: str) -> List[int]:
        if not self.room_id:
            return []
        return self._db.granted_rounds(self.room_id, role_id)

    # -- 明确拒绝写操作（给出清晰错误，而不是静默失败）--
    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            super().__setattr__(name, value)
            return
        raise PermissionError_(f"DM 只读：不允许修改 {name}")


class PlayerScriptView:
    """玩家视图：只能读**自己**、且**已发放**的轮次剧本。"""

    def __init__(self, db: sdb.ScriptDB, script_id: str, room_id: str, role_id: str):
        object.__setattr__(self, "_db", db)
        object.__setattr__(self, "script_id", script_id)
        object.__setattr__(self, "room_id", room_id)
        object.__setattr__(self, "role_id", role_id)

    def my_script(self, round: int) -> Optional[Dict]:
        if not self._db.is_granted(self.room_id, self.role_id, round):
            return None
        return self._db.role_script(self.script_id, self.role_id, round)

    def my_granted_rounds(self) -> List[int]:
        return self._db.granted_rounds(self.room_id, self.role_id)

    def my_scripts(self) -> List[Dict]:
        """已发放过的全部轮次（供角色记忆回看）。"""
        out = []
        for r in self.my_granted_rounds():
            doc = self._db.role_script(self.script_id, self.role_id, r)
            if doc:
                out.append(doc)
        return out

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            super().__setattr__(name, value)
            return
        raise PermissionError_(f"玩家只读：不允许修改 {name}")


# ============================================================
# 裁判编排器（唯一写者）
# ============================================================
class RefereeDirector:
    """裁判 Agent 的编排入口。

    用法：
        db = script_db.ScriptDB()
        ref = RefereeDirector(db, script_id="s1", room_id="r1", game=game)
        ref.compile_from_yaml("剧本1.yaml")      # 手册/YAML → 数据库
        ref.confirm()                            # 人工确认后生效
        await ref.run_phase(round=1, phase="search")   # 按数据库编排执行
        ref.command_grant(role_id="p1", round=1)       # 命令 DM 发放角色剧本
        dm_view = ref.dm_view()                        # 交给 DM（只读）
    """

    def __init__(self, db: sdb.ScriptDB, script_id: str,
                 room_id: Optional[str] = None, game=None, out=None,
                 settings: Optional[Dict] = None):
        self.db = db
        self.script_id = script_id
        self.room_id = room_id
        self.game = game
        self._out = out
        # 模块设置：给了就用，没给就现场解析（保证单独用编排器也能拿到配置）
        if settings is None:
            try:
                import modules as _mods
                settings = _mods.settings(db, script_id)
            except Exception:
                settings = {}
        self.settings = settings or {}
        # 条件分支用的标记；每个房间一份（Director 是每房间实例）
        self.flags: set = set()
        # 已播过的物料，避免同一物料在多阶段重复播放
        self._played: set = set()

    # ---------- 模块：投票与线索池 ----------
    def vote_enabled(self, round_no: int, total_rounds: Optional[int] = None) -> bool:
        """该轮是否投票。

        优先级（从高到低）：
        1. `vote` 模块被**关闭** → 只在最后一轮投票（否则永远没有结算）
        2. `vote_rules` 表里该轮的显式配置（手册"某些轮不投票"就靠这个）
        3. `vote` 模块的 `vote_every_round`

        注意：编译器会为每轮写入 enabled=True 的默认行，所以模块开关必须
        **优先于表**，否则"关掉投票模块"完全不起作用。
        """
        total = int(total_rounds or self.settings.get("rounds") or 0)
        final_always = bool(self.settings.get("vote_final_always", True))
        is_final = bool(total) and round_no >= total

        mods_on = self.settings.get("modules") or {}
        if mods_on.get("vote") is False:
            return bool(is_final and final_always)

        if is_final and final_always:
            return True
        for r in self.db.vote_rules(self.script_id):
            if int(r.get("round") or 0) == int(round_no):
                return bool(r.get("enabled"))
        return bool(self.settings.get("vote_every_round", True))

    def vote_config(self, round_no: int, total_rounds: Optional[int] = None) -> Dict:
        """本轮投票配置（多票制）：{"vote_targets": [...], "first_nominator": ...}。

        读 vote_rules 表该轮 extra_json；没有配置返回 {}（调用方回落到
        全部凶手 + 无先提名人）。vote_targets 是须指认的角色 id 列表
        （如沧海：凶手角色05 + 主谋洛河；黑议会：真凶角色02 + 卧底莉莉丝）；
        first_nominator 是先提名的角色 id（如沧海侦探耿世诚）。
        """
        try:
            for r in self.db.vote_rules(self.script_id):
                if int(r.get("round") or 0) == int(round_no):
                    extra = r.get("extra") or {}
                    return dict(extra) if isinstance(extra, dict) else {}
        except Exception:
            pass
        return {}

    def _clue_pool_mode(self) -> str:
        return (self.settings.get("clue_pool_mode") or "manual").lower()

    def _pick_random_role(self, exclude_place: Optional[str] = None) -> Optional[str]:
        """随机挑一个还活着的角色（线索池 random 模式用）。
        exclude_place 给了就跳过拥有该地点的人（own-place 守卫）；
        没有 own_places 映射时不做任何禁发（兼容老剧本）。"""
        if self.game is None:
            return None
        try:
            roles = [c for c in self.game.ws.agents
                     if not (self.game.ws.role_state(c) == "out")]
        except Exception:
            roles = list(self.game.ws.agents)
        if exclude_place:
            own = self._own_places() or {}
            roles = [c for c in roles
                     if not is_own_place(exclude_place, c, own)]
        return random.choice(roles) if roles else None

    def _own_places(self) -> Optional[Dict]:
        """本局 own_places 映射（ws.script_meta）；没有该键或为空返回 None，
        表示不做任何禁发（兼容老剧本）。"""
        if self.game is None:
            return None
        try:
            op = (self.game.ws.script_meta or {}).get("own_places")
        except Exception:
            return None
        return op if isinstance(op, dict) and op else None

    def _clue_place(self, cid: str) -> Optional[str]:
        if self.game is None:
            return None
        try:
            return (self.game.ws.clues.get(cid) or {}).get("place")
        except Exception:
            return None

    def _swap_own_place_steps(self, steps: List[Dict]) -> List:
        """own-place 预处理：对本轮待执行的 give_clue 步骤做同轮换手。

        只改内存里步骤 payload 的 to，不动数据库；确定性（同样输入同样输出）。
        只对传入的待执行步骤换手——断点续跑重进 run_phase 时，已执行步骤
        由 ws.director_steps 跳过、不参与换手，已发结果不影响待发步骤的无违规性。
        to=all 的公共线索不受影响。返回换手记录 [(clue_a, clue_b)]。
        """
        own = self._own_places()
        if not own:
            return []
        by_round: Dict = {}
        assign: Dict = {}
        final_place: Dict = {}
        for st in steps:
            if st.get("action_type") != ACTION_GIVE_CLUE:
                continue
            p = st.get("payload") or {}
            cid, to = p.get("clue"), p.get("to")
            if not cid or not to or to in ("all", "*"):
                continue
            assign[cid] = to
            final_place[cid] = self._clue_place(cid)
            by_round.setdefault(st.get("round") or 0, []).append({"temp_id": cid})
        if not assign:
            return []
        moves = enforce_own_place_ban(by_round, assign, final_place,
                                      own_places=own)
        if moves:
            by_cid = {}
            for st in steps:
                p = st.get("payload") or {}
                if p.get("clue"):
                    by_cid[p["clue"]] = st
            for a, b in moves:
                by_cid[a]["payload"]["to"] = assign[a]
                by_cid[b]["payload"]["to"] = assign[b]
                self._emit(f"🔀【own-place 换手】{a} <-> {b}（避开本人地点）",
                           "referee", clue_a=a, clue_b=b)
        return moves

    # ---------- 输出 ----------
    def _emit(self, text: str, kind: str = "referee", **data) -> None:
        if self.game is not None:
            self.game.out(text, kind, **data)
        elif self._out:
            self._out({"kind": kind, "text": text, "data": data})

    # ---------- 编译：YAML → 数据库（一期最小编译器）----------
    def compile_from_yaml(self, path) -> Dict:
        """把现有 YAML 剧本编译进数据库。

        一期只做"结构化搬运"：
          characters.script → role_scripts（按幕/轮拆），
          clues → clues 表 + 生成 give_clue 步骤，
          acts → dm_lines，meta → scripts。
        真正的"AI 从手册自然语言编译"是后续增强，接口不变。
        """
        from pathlib import Path
        p = Path(path)
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        meta = data.get("meta") or {}
        chars = data.get("characters") or {}
        clues = data.get("clues") or {}
        acts = data.get("acts") or []
        endings = data.get("endings") or {}
        rounds = int(meta.get("rounds") or 4)
        killers = [cid for cid, c in chars.items()
                   if (c.get("identity") or "").lower() in ("killer", "ai_killer")]

        # 幂等：重复编译先清空旧派生数据，避免步骤累加
        self.db.reset_script_data(self.script_id)
        # 分类 tag：纯规则路径（meta desc + 角色名 + 线索名拼文本），不调 LLM，
        # 保持 YAML 编译离线可用
        tag_text = " ".join([
            str(meta.get("desc") or ""),
            " ".join(str((c or {}).get("name") or "") for c in chars.values()),
            " ".join(str((c or {}).get("name") or "") for c in clues.values()),
        ])
        import manual_compiler as _mc
        tags = _mc.rule_tags(tag_text)
        self.db.upsert_script(
            self.script_id, meta.get("name") or p.stem,
            source_file=p.name, player_count=len(chars),
            killer_count=len(killers), rounds=rounds,
            meta={"desc": meta.get("desc", ""), "endings": endings,
                  "phase_lines": meta.get("phase_lines", {}),
                  "rules": meta.get("rules", {}),
                  "mode": meta.get("mode", "auto"),
                  "vote_hint": meta.get("vote_hint", "route"),
                  "own_places": meta.get("own_places") or {}},
            status="draft", tags=tags)

        # 角色：身份/秘密/背景入 characters 表；剧本整段放第 1 轮
        for cid, c in chars.items():
            ident = (c.get("identity") or "civilian").strip().lower()
            self.db.add_character(
                self.script_id, cid, name=c.get("name") or cid, identity=ident,
                secret=(c.get("secret") or "").strip(),
                background=(c.get("background") or "").strip(),
                alibi=(c.get("alibi") or "").strip(),
                goals=c.get("goals") or [])
            script = (c.get("script") or "").strip()
            tasks = "；".join(c.get("goals") or []) or ""
            if script:
                self.db.add_role_script(self.script_id, cid, 1,
                                        content_md=script, tasks_md=tasks,
                                        status="draft")
        # 分幕：每幕解锁轮次 → 生成对应轮次的开场 DM 发言
        for i, act in enumerate(acts, start=1):
            unlock = act.get("unlock") or {}
            r = int(unlock.get("round") or min(i, rounds))
            text = (act.get("text") or "").strip()
            if text:
                self.db.add_step(self.script_id, ACTION_SPEAK, r, "read", 0,
                                 {"text": text, "act": act.get("title", "")})

        # 线索 → clues 表 + 按 dm.round 生成发放步骤
        for cid, c in clues.items():
            dm = c.get("dm") or {}
            r = int(dm.get("round") or 1)
            to = dm.get("to") or c.get("holder") or ("all" if not dm.get("on_request") else "on_request")
            self.db.add_clue(
                self.script_id, cid, c.get("name") or cid,
                content=(c.get("doc") or c.get("desc") or ""),
                number=None, batch=r, source=c.get("place"),
                visibility=c.get("vis") or "public",
                holder_rule=(c.get("holder") or to),
                media_id=(c.get("media") or [None])[0],
                is_internal=bool(c.get("internal")),
                extra={"desc": c.get("desc", ""), "requestable": c.get("requestable")})
            if not dm.get("on_request"):
                self.db.add_step(self.script_id, ACTION_GIVE_CLUE, r, "search", 10,
                                 {"clue": cid, "to": to})

        # 投票规则：每轮都开（可按剧本 module_config 覆盖）
        # 特殊投票配置写进最后一轮（投票轮）的 extra：meta.vote_weights
        # （角色 id -> 赞成票权重，如警察 2 票）与 meta.nomination_exclude
        # （不得被提名的角色 id，如警察）；vote_config() 在投票时读当轮 extra。
        vote_extra = {}
        _vw = {k: int(v) for k, v in (meta.get("vote_weights") or {}).items()
               if k in chars and int(v) > 1}
        if _vw:
            vote_extra["vote_weights"] = _vw
        _ne = [c for c in (meta.get("nomination_exclude") or []) if c in chars]
        if _ne:
            vote_extra["nomination_exclude"] = _ne
        for r in range(1, rounds + 1):
            self.db.set_vote_rule(self.script_id, r, enabled=True,
                                  extra=vote_extra if r == rounds else None)

        # 默认模块
        for mid, params in (("clock", {"round_time_limit": 180}),
                            ("round", {"rounds": rounds}),
                            ("clue_pool", {}), ("search", {"action_points": 0}),
                            ("chat", {"chat_rounds": 2}), ("whisper", {"private_time_limit": 120}),
                            ("ask", {"ask_times": 2}), ("vote", {}),
                            ("script_grant", {}), ("score", {})):
            self.db.set_module(self.script_id, mid, True, params)

        self.db.log(self.script_id,
                    f"编译完成：角色 {len(chars)} / 线索 {len(clues)} / "
                    f"分幕 {len(acts)} / 轮数 {rounds}", "info")
        return self.db.stats(self.script_id)

    def confirm(self, role_id: Optional[str] = None) -> bool:
        """人工确认后生效（AI 编译 + 人工确认 的落点）。

        role_id 给了就只确认该角色的剧本，否则确认全剧本 + 所有角色剧本。
        """
        ok = self.db.confirm_script(self.script_id)
        n = self.db.confirm_role_scripts(self.script_id, role_id)
        if ok:
            self.db.log(self.script_id,
                        f"已人工确认（角色剧本 {n} 条），可用于建房", "confirm")
        return ok

    # ---------- 视图分发（权限隔离）----------
    def dm_view(self) -> DMReadOnlyView:
        return DMReadOnlyView(self.db, self.script_id, self.room_id)

    def player_view(self, role_id: str) -> PlayerScriptView:
        if not self.room_id:
            raise PermissionError_("玩家视图需要 room_id")
        return PlayerScriptView(self.db, self.script_id, self.room_id, role_id)

    # ---------- 裁判命令 DM 发放角色剧本 ----------
    def command_grant(self, role_id: str, round: int,
                      notify: Optional[str] = None) -> Dict:
        """裁判唯一的写入口：命令 DM 把某角色某轮剧本发给该玩家。

        DM 自己不决定、不修改；这里只做"裁判下令 + 写审计 + 通知"。
        """
        if not self.room_id:
            raise PermissionError_("发放需要 room_id")
        doc = self.db.role_script(self.script_id, role_id, round)
        if not doc:
            return {"ok": False, "reason": f"数据库没有 {role_id} 第 {round} 轮剧本"}
        if doc.get("status") != "confirmed":
            return {"ok": False,
                    "reason": f"{role_id} 第 {round} 轮剧本未确认（需人工核对后 confirm）"}
        if self.db.is_granted(self.room_id, role_id, round):
            # 幂等：db.grant 每次 INSERT 新行，重复发放会攒重复审计。
            # 已发放过就不写新行、不重发剧本正文（不断点续跑重进该阶段时
            # 靠这支守卫），但 ws 快照要补齐，否则该角色看不到这轮剧本。
            content = doc.get("content_md") or ""
            tasks = doc.get("tasks_md") or ""
            if self.game is not None and hasattr(self.game.ws, "grant_role_script"):
                self.game.ws.grant_role_script(role_id, round, content, tasks)
            return {"ok": True, "grant_id": None, "already": True,
                    "round": round, "role": role_id}
        grant_id = self.db.grant(self.room_id, self.script_id, round, role_id,
                                 granted_by=ROLE_REFEREE)
        content = doc.get("content_md") or ""
        tasks = doc.get("tasks_md") or ""
        # 写入 WorldState 内存快照：AI 角色与玩家看到同一份（防 AI 提前剧透）
        if self.game is not None and hasattr(self.game.ws, "grant_role_script"):
            self.game.ws.grant_role_script(role_id, round, content, tasks)
        # 通知玩家（私发），并给 DM 一条"已发放"的播报
        self._emit(f"📜 你的第 {round} 轮剧本已送达。\n{content}"
                   + (f"\n\n【本轮任务】{tasks}" if tasks else ""),
                   "role_script", to=role_id, round=round, private=True)
        self._emit(f"📨【DM·执行裁判命令】已向 {role_id} 发放第 {round} 轮剧本。",
                   "referee", grant_id=grant_id, role=role_id, round=round)
        return {"ok": True, "grant_id": grant_id, "round": round, "role": role_id}

    def command_grant_all(self, round: int, roles: Optional[List[str]] = None) -> Dict:
        """裁判一次性给所有（或指定）角色发放该轮剧本。"""
        roles = roles or self.db.roles_with_scripts(self.script_id)
        done, skipped = [], []
        for rid in roles:
            res = self.command_grant(rid, round)
            if res.get("ok"):
                done.append(rid)
            else:
                skipped.append({rid: res.get("reason")})
        return {"ok": not skipped, "granted": done, "skipped": skipped, "round": round}

    # ---------- 按数据库编排执行 ----------
    async def run_phase(self, round: int, phase: str) -> Dict:
        """执行某个轮次/阶段的所有 dm_steps（按 seq 顺序）。

        断点续跑守卫（两层）：
        1. 步骤级：ws.director_steps 记 "轮:阶段:步骤id"，已执行的步骤跳过，
           不重发 dm 台词、不重发线索、不重发角色剧本；全部执行过的阶段
           重进时直接返回空执行结果。
        2. 阶段级：ws.director_done 记 "轮:阶段"，只有全部步骤都执行
           （没有任何步骤因条件未满足被跳过）才记入。
        只看阶段 done 是不够的：条件跳过的步骤、阶段完成后才加入的新步骤，
        重进该阶段时必须重新评估——flag 可能在两次调用之间才被 set_flag
        打上（assets_test 的 flag 场景），新步骤也可能在阶段记 done 之后
        才登记；只看阶段 done 会让它们永远等不到执行。所以每轮调用都按
        步骤过滤，done 在每次调用末尾按"是否全部执行完"重算（未完成就移出）。
        flags（条件分支用）与已播物料 id 都以 ws 为真相源：Director 实例
        每局新建，续跑时从 ws 读回，跑完写回 ws，随快照落盘。
        """
        # 让条件分支能读到当前轮次（AutoPlay 也会设，但编排器单独调用时不能依赖它）
        if self.game is not None:
            try:
                self.game.ws.round = int(round)
            except Exception:
                pass
        ws = self.game.ws if self.game is not None else None
        key = f"{int(round)}:{phase}"
        done_steps = set()
        if ws is not None:
            try:
                self.flags |= set(getattr(ws, "director_flags", None) or [])
                self._played |= set(getattr(ws, "director_assets", None) or [])
                done_steps = set(getattr(ws, "director_steps", None) or [])
            except Exception:
                pass
        steps = self.db.steps(self.script_id, round, phase)

        def _skey(st):
            return f"{key}:{st.get('id')}"

        executed, skipped = [], []
        # own-place 预处理（仅 search 阶段）：先对本轮待执行的 give_clue 步骤
        # 做同轮换手，再执行。只看待执行步骤（已执行步骤由 director_steps 跳过），
        # 所以断点续跑重算时已发结果不影响待发步骤的无违规性；换手只改内存
        # payload 的 to，不动数据库，每人背包数不变。
        pending = [st for st in steps if _skey(st) not in done_steps]
        if phase == "search":
            self._swap_own_place_steps(pending)
        for st in pending:
            cond = st.get("condition") or {}
            if cond and not self._check_condition(cond):
                skipped.append({"step": st["id"], "reason": "条件未满足"})
                continue
            ok = await self._exec_step(st)
            executed.append({"step": st["id"], "type": st["action_type"], "ok": ok})
            # 已执行：ok 为真记入；give_clue 返回 False 但线索已在
            # dm_released 里（重复发放被守卫拦下）也算执行完——效果已达成。
            if ok or (st.get("action_type") == ACTION_GIVE_CLUE
                      and ws is not None
                      and (st.get("payload") or {}).get("clue") in (ws.dm_released or [])):
                done_steps.add(_skey(st))
        # 特殊环节：该轮该阶段触发的物料（NPC / 音频 / 地图 / 道具）
        assets = self.play_assets(round, phase)
        for a in assets:
            executed.append({"step": None, "type": "asset",
                             "ok": True, "asset": a})
        # 角色剧本模块：read 阶段开始时自动发放本轮剧本（默认关，按开关走）。
        # 阶段已记 done 就不再跑（command_grant 本身已幂等，这里是防重复记 executed）。
        if phase == "read" and self.settings.get("auto_grant"):
            if ws is None or key not in (getattr(ws, "director_done", None) or []):
                res = self.command_grant_all(round)
                executed.append({"step": None, "type": "auto_grant",
                                 "ok": bool(res.get("ok")), "round": round})
        if ws is not None:
            ws.director_steps = sorted(done_steps)
            remaining = [st for st in steps if _skey(st) not in done_steps]
            done = list(getattr(ws, "director_done", None) or [])
            if not skipped and not remaining:
                if key not in done:
                    done.append(key)
            elif key in done:
                done.remove(key)
            ws.director_done = done
            ws.director_flags = sorted(self.flags)
            ws.director_assets = sorted(self._played)
        return {"round": round, "phase": phase,
                "executed": executed, "skipped": skipped, "assets": assets}

    async def _exec_step(self, st: Dict) -> bool:
        at = st["action_type"]
        payload = st.get("payload") or {}
        if at == ACTION_SPEAK:
            self._emit(payload.get("text", ""), "dm", step=st["id"])
            return True
        if at == ACTION_GIVE_CLUE:
            return self._give_clue(payload)
        if at == ACTION_GRANT_SCRIPT:
            r = self.command_grant(payload.get("role"), int(payload.get("round", st["round"])))
            return bool(r.get("ok"))
        if at == ACTION_SHOW_ASSET:
            return self._emit_asset({
                "type": payload.get("type") or payload.get("asset_type") or "prop",
                "name": payload.get("name") or "物料",
                "media_id": payload.get("media_id"),
                "payload": payload,
            })
        if at == ACTION_PUBLIC_TASK:
            self._emit(f"🎯【公共任务】{payload.get('text', '')}", "public_task",
                       text=payload.get("text", ""))
            return True
        if at == ACTION_GIVE_PROP:
            return self._give_prop(payload)
        if at == ACTION_NPC_LINE:
            return self._npc_say(payload.get("npc") or "NPC", payload.get("lines")
                                 or payload.get("text") or "")
        if at == ACTION_SET_FLAG:
            flag = payload.get("flag")
            if flag:
                self.flags.add(str(flag))
                if self.game is not None:
                    try:
                        self.game.ws.director_flags = sorted(self.flags)
                    except Exception:
                        pass
            return bool(flag)
        if at == ACTION_VOTE:
            return True          # 投票交给 vote 模块
        self._emit(f"（自定义步骤：{at}）", "system")
        return True

    # ---------- 特殊环节：物料 / NPC / 道具 ----------
    @staticmethod
    def _media_of(asset: Dict) -> List[Dict]:
        """把 media_id 解析成前端能直接用的 [{kind,url,name}]。"""
        mid = asset.get("media_id")
        payload = asset.get("payload") or {}
        raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
        mid = mid or payload.get("media_id") or raw.get("media_id")
        if not mid:
            return []
        try:
            import media_store
            return media_store.resolve([mid])
        except Exception:
            return []

    def _emit_asset(self, asset: Dict) -> bool:
        """按物料类型播报：npc 登场 / 音频 / 地图照片 / 道具。"""
        atype = (asset.get("type") or "prop").strip().lower()
        name = (asset.get("name") or "物料").strip()
        payload = asset.get("payload") or {}
        raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
        media = self._media_of(asset)
        hint = "" if media else "（未绑定素材：在「编译与确认」详情里给物料绑定素材 id）"

        if atype == "npc":
            lines = payload.get("lines") or raw.get("lines") or payload.get("text") or raw.get("text")
            self._emit(f"🎭【NPC 登场】{name}", "npc", npc=name, media=media,
                       asset_type="npc", first=True)
            return self._npc_say(name, lines)

        if atype == "audio":
            self._emit(f"🎧【播放音频】{name}{hint}", "asset",
                       asset_type="audio", name=name, media=media)
            return True

        if atype in ("map", "photo"):
            label = "地图" if atype == "map" else "照片"
            self._emit(f"🗺️【{label}】{name}{hint}", "asset",
                       asset_type=atype, name=name, media=media)
            return True

        # prop / 其他：当道具
        desc = (payload.get("text") or raw.get("desc") or payload.get("desc") or "").strip()
        self._emit(f"🎁【道具】{name}{('：' + desc) if desc else ''}{hint}", "prop",
                   asset_type="prop", name=name, media=media, desc=desc)
        return True

    def _npc_say(self, name: str, lines) -> bool:
        if isinstance(lines, str):
            lines = [ln for ln in lines.splitlines() if ln.strip()]
        for ln in (lines or []):
            self._emit(f"{name}：{ln}", "npc", npc=name, line=ln, asset_type="npc")
        return True

    def _give_prop(self, payload: Dict) -> bool:
        """道具发放：只做通知（背包只装线索，不塞道具，避免污染线索检索）。"""
        item = (payload.get("item") or payload.get("name") or "道具").strip()
        to = payload.get("to") or ""
        desc = (payload.get("desc") or payload.get("text") or "").strip()
        body = f"🎁【道具】{item}" + (f"：{desc}" if desc else "")
        if to and to not in ("all", "*"):
            self._emit(body + f"（交给 {self._role_name(to)}）", "prop",
                       private=True, to=to, item=item, desc=desc)
        else:
            self._emit(body + "（全场可见）", "prop", item=item, desc=desc)
        return True

    def _role_name(self, cid: str) -> str:
        if self.game is None:
            return cid
        return (self.game.ws.agents.get(cid) or {}).get("name", cid)

    def play_assets(self, round: int, phase: str) -> List[Dict]:
        """播放该轮该阶段应触发的物料（不依赖 dm_steps，手册里的物料也能播）。

        触发规则：
          `{phase}_start` → 该阶段开始
          `phase_start` / `round_start` / `once` → 只在 read 阶段（轮次开始）播一次
        同一物料整局只播一次，避免重复。
        """
        played: List[Dict] = []
        for a in self.db.assets(self.script_id, round):
            aid = a.get("id")
            if aid in self._played:
                continue
            trig = (a.get("trigger") or "phase_start").strip().lower()
            hit = (trig == f"{phase}_start"
                   or (trig in ("phase_start", "round_start", "once") and phase == "read")
                   or trig == phase)
            if not hit:
                continue
            self._played.add(aid)
            self._emit_asset(a)
            played.append({"asset": aid, "type": a.get("type"), "name": a.get("name")})
        return played

    def _give_clue(self, payload: Dict) -> bool:
        cid = payload.get("clue")
        if not cid or self.game is None:
            return False
        to = payload.get("to") or "all"

        # 线索池模块：改的是"发给谁"，不改成"发哪条"
        mode = self._clue_pool_mode()
        if mode == "request":
            # 只能索要：不在阶段里主动发，留给玩家 request_clue
            self._emit(f"（线索 {cid} 转为可索要，不主动公开）", "system", clue_id=cid)
            return True
        if mode == "random":
            picked = self._pick_random_role(exclude_place=self._clue_place(cid))
            if picked:
                to = picked

        # 最后一道防线：万一某条违规线索未经换手就走到发放（中途新加的步骤、
        # 或 random 模式挑中了主人），绝不发给主人，改放公共池并记 warn，
        # 不要静默跳过丢线索。to=all 的公共线索不受影响。
        if to not in ("all", "*"):
            own = self._own_places()
            if own and is_own_place(self._clue_place(cid), to, own):
                place = self._clue_place(cid)
                self._emit(f"⚠️ 线索 {cid}（{place}）是 {self._role_name(to)} 自己的地点，"
                           f"不发给本人，改放公共池", "warn",
                           clue_id=cid, to=to, place=place)
                to = "all"

        try:
            if to in ("all", "*"):
                # release_clue 有 dm_released 守卫：重复发放返回 False，
                # 必须跳过播报，否则重进该阶段会把同一条线索公告两次。
                if not self.game.ws.release_clue(cid, "all"):
                    return False
                self._emit(self.game.dm.announce_clue(cid), "clue",
                           clue_id=cid, public=True, dm=True, active=True)
            else:
                if not self.game.ws.release_clue(cid, to):
                    return False
                self._emit(self.game.dm.hand_clue(cid, to), "clue",
                           clue_id=cid, private=True, to=to, dm=True, active=True)
            return True
        except Exception as e:
            self._emit(f"⚠️ 发放线索失败：{e}", "warn")
            return False

    def _check_condition(self, cond: Dict) -> bool:
        """条件分支判断。

        支持（手册里"若…则…"的常见形态）：
          clue_shown   线索已公开
          min_clues    公开线索数 >= n
          asked        某人被质询次数 >= times
          votes_cast   已投票人数 >= n
          flag         flag 已打过（配合 set_flag 步骤）
          no_flag      flag 未打过
          round_min / round_max  轮次区间
        多个条件同时给出时按"与"处理。
        """
        if not cond:
            return True
        if self.game is None:
            return True
        ws = self.game.ws
        r = int(getattr(ws, "round", 0) or 0)

        if "clue_shown" in cond and cond["clue_shown"] not in ws.public_clues:
            return False
        if "min_clues" in cond and len(ws.public_clues) < int(cond["min_clues"]):
            return False
        if "asked" in cond:
            if ws.pressure(str(cond["asked"])) < int(cond.get("times", 2)):
                return False
        if "votes_cast" in cond:
            if len(getattr(ws, "votes", {}) or {}) < int(cond["votes_cast"]):
                return False
        if "flag" in cond and str(cond["flag"]) not in self.flags:
            return False
        if "no_flag" in cond and str(cond["no_flag"]) in self.flags:
            return False
        if "round_min" in cond and r < int(cond["round_min"]):
            return False
        if "round_max" in cond and r > int(cond["round_max"]):
            return False
        return True

    # ---------- 裁判专有：审计与统计 ----------
    def grants(self) -> List[Dict]:
        return self.db.grants(self.room_id) if self.room_id else []

    def stats(self) -> Dict:
        return self.db.stats(self.script_id)

# ============================================================
# 数据库 → WorldState（让"编译出的流程数据库"能真正驱动一局）
# ============================================================
def load_worldstate(db: sdb.ScriptDB, script_id: str, ws) -> Dict:
    """把数据库里的剧本装配进 WorldState。

    只搬运数据、不做校验（校验在编译与确认阶段完成）。
    返回装配报告 {ok, characters, clues, rounds, warnings}
    """
    script = db.get_script(script_id)
    if not script:
        return {"ok": False, "reason": f"剧本不存在：{script_id}"}
    if script.get("status") != "confirmed":
        return {"ok": False,
                "reason": f"剧本 {script_id} 还是 draft，请先在「编译与确认」里确认生效"}

    warnings: List[str] = []
    meta = script.get("meta") or {}
    rounds = int(script.get("rounds") or meta.get("rounds") or 4)

    # ---- 元数据 ----
    ws.script_meta = {
        "name": script.get("name") or script_id,
        "mode": (meta.get("mode") or "auto"),
        "rounds": rounds,
        "desc": meta.get("desc", ""),
        "phase_lines": meta.get("phase_lines") or {},
        "rules": meta.get("rules") or {},
        "vote_hint": meta.get("vote_hint", "route"),
        "own_places": meta.get("own_places") or {},
        "manual_scoring": meta.get("manual_scoring") or {},
        "capture": meta.get("capture") or {},
        "dice_kill": meta.get("dice_kill") or {},
        "source": f"db:{script_id}",
    }
    ws.endings = meta.get("endings") or {}
    ws.phase_lines = meta.get("phase_lines") or {}

    # ---- 角色 ----
    chars = db.characters(script_id)
    if not chars:
        return {"ok": False, "reason": "数据库里没有角色，无法建房"}
    ws.characters = {}
    ws.agents = {}
    for c in chars:
        rid = c["role_id"]
        rs = db.role_script(script_id, rid, 1) or {}
        info = {
            "name": c.get("name") or rid,
            "identity": c.get("identity") or "civilian",
            "secret": c.get("secret") or "",
            "background": c.get("background") or "",
            "alibi": c.get("alibi") or "",
            "goals": c.get("goals") or [],
            "script": (rs.get("content_md") or "").strip(),
        }
        ws.characters[rid] = dict(info)
        ws.agents[rid] = dict(info)
        ws.agent_private_memory[rid] = []

    # ---- 线索 ----
    rows = db.clues(script_id)
    ws.clues = {}
    for r in rows:
        cid = r["id"]
        extra = r.get("extra") or {}
        rule = (r.get("holder_rule") or "all").strip()
        dm: Dict = {"round": int(r.get("batch") or 1), "phase": "search"}
        item: Dict = {
            "name": r.get("name") or cid,
            "place": r.get("source") or "现场",
            "desc": (extra.get("desc") or r.get("content") or "")[:120],
            "doc": r.get("content") or "",
            "vis": r.get("visibility") or "public",
            "media": [r["media_id"]] if r.get("media_id") else [],
        }
        if r.get("is_internal"):
            item["internal"] = True
        if extra.get("camp_change"):
            item["camp_change"] = extra["camp_change"]
        if rule == "on_request":
            dm = {"on_request": True}
            item["requestable"] = True
        elif rule == "random":
            dm["to"] = "random"
        elif rule in ("all", "*", ""):
            dm["to"] = "all"
        elif rule in ws.agents:
            # dm.to 只是“该轮由 DM 私下交给谁”，不是开局预分配（holder）。
            # holder 语义只属于 YAML 直读路径；这里不写 item["holder"]，
            # 否则 assign_initial_clues 会在开局把全剧本线索提前发完，
            # 批次与阵营转换（camp_change）都会在第 1 轮之前误触发。
            dm["to"] = rule
        else:
            dm["to"] = "all"
            warnings.append(f"线索 {cid} 的 holder_rule={rule} 不是已知角色，按 all 处理")
        item["dm"] = dm
        ws.clues[cid] = item

    # ---- 分幕 ----
    ws.acts = []

    # ---- 规则与阵营/行动力初始化 ----
    for k, v in (meta.get("rules") or {}).items():
        if k in ws.rules:
            ws.rules[k] = v
    ws.init_camps()
    ws.reset_actions()

    # 线索池模块：request 模式表示"不主动给任何线索，只能索要"，
    # 所以连开局的预分配也要跳过；random 模式照常预分配，阶段发放时改随机对象。
    try:
        import modules as _mods
        _settings = _mods.settings(db, script_id, meta)
    except Exception:
        _settings = {}
    pool_mode = (_settings.get("clue_pool_mode") or "manual").lower()
    if pool_mode == "request":
        assigned = 0
        for cid in ws.clues:
            ws.clues[cid]["requestable"] = True
            ws.clues[cid]["dm"] = {"on_request": True}
    else:
        assigned = ws.assign_initial_clues()

    return {"ok": True, "characters": len(ws.agents), "clues": len(ws.clues),
            "rounds": rounds, "assigned": assigned, "warnings": warnings,
            "clue_pool_mode": pool_mode}
