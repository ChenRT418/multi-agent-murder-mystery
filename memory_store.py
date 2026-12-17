import random
import re
import yaml
from typing import Dict, List, Optional, Tuple

from schema_def import GraphNode, GraphEdge, GraphExtractResult

PHASES = ["read", "search", "public_chat", "private_chat", "vote", "report", "end"]

# 线索规则默认值，剧本 meta.rules 可覆盖
DEFAULT_RULES = {
    "requests_per_round": 1,   # 每人每轮能向 DM 索要几次
    "max_private_clues": 3,    # 背包里最多私藏几条
    "hide_rounds": 1,          # must_public 线索最多压几轮
    "dm_release": True,        # 是否启用 DM 按轮自动发线索
    "action_points": 0,        # 每人行动力上限（0=不限，兼容旧本）；每人每轮搜证消耗 1 点
    "use_camp": False,         # 是否启用「人/鬼阵营」机制（手册本开启）
    "trust_vote": False,       # 东方之星号：R1 每人一票信任票 + 一票怀疑票
    "written_statement": False,  # 东方之星号：终轮投票前书面写下犯人 + 作案手法
    "interrogation": False,    # 示例剧本 B：侦探直指凶手后逼供 3 问
}


class WorldState:
    """世界状态：唯一真相源。Agent 只能通过 view 方法拿过滤后的视图。"""

    def __init__(self):
        self.script_meta: Dict = {}
        self.phase: str = "read"
        self.round: int = 1
        self.characters: Dict[str, Dict] = {}
        self.agents: Dict[str, Dict] = {}
        self.clues: Dict[str, Dict] = {}

        # 公池：已公示线索，所有角色可见、可引用
        self.public_clues: List[str] = []
        # 线索规则：每轮索要次数、私藏上限、可压轮数
        self.rules: Dict = dict(DEFAULT_RULES)
        # 剧本按角色分配的线索（开局就在他手里）
        self.role_clues: Dict[str, List[str]] = {}
        # DM 已发过的线索，避免重复播报
        self.dm_released: List[str] = []
        # 线索到手时间：cid -> {owner, round}，强制公开按这个算保留时长
        self.clue_holds: Dict[str, Dict] = {}
        # 向 DM 索要记录：{round, actor, text, cid}
        self.clue_requests: List[Dict] = []
        # 玩家背包：按玩家隔离，player_id -> [clue_id]
        self.bags: Dict[str, List[str]] = {}
        # 公聊：{"speaker": 名字, "content": 台词}
        self.global_chat_history: List[Dict] = []
        # 私聊：key = "a|b"（排序后拼接），互不可见
        self.private_chat: Dict[str, List[Dict]] = {}
        # Agent 私有记忆（仅自己可见的信息流）
        self.agent_private_memory: Dict[str, List[Dict]] = {}
        # 分幕剧本：定义在 YAML，解锁后写入 player_unlocked_acts
        self.acts: List[Dict] = []
        self.player_unlocked_acts: List[str] = []
        self.phase_lines: Dict[str, str] = {}
        self.endings: Dict[str, Dict] = {}
        # 投票与结局
        # votes：每人的提名（= 他认为的凶手），沿用旧含义；ballots：逐个表决
        # 被提名人 -> {投票人: 是否赞成}；nominees：本轮被提名人顺序；
        # vote_targets：本局须指认的目标（默认 = killer_ids()；沧海主谋 /
        # 黑议会卧底等第二目标由投票规则配置，见 referee_director.vote_targets）。
        # first_nominator：先提名的角色 id（如沧海侦探耿世诚），空 = 按 actors 顺序。
        self.votes: Dict[str, str] = {}
        self.ballots: Dict[str, Dict[str, bool]] = {}
        self.nominees: List[str] = []
        self.vote_targets: List[str] = []
        self.first_nominator: str = ""
        # 投票权重：角色 id -> 赞成票权重（默认 1；电梯角色21警察 2 票）。
        # ballot_sets：多张票时每张票一套 {votes, nominees, ballots, targets,
        # first_nominator}；单票本只有 "killer"，扁平字段与它同步。
        # tie_revote：平票重投记录，按票种记 {tied, rounds, resolved_by}。
        # chair_id：议会长角色 id（黑议会：角色21），被投出时记 chair_transfer。
        self.vote_weights: Dict[str, int] = {}
        self.ballot_sets: Dict[str, Dict] = {}
        self.tie_revote: Dict[str, Dict] = {}
        self.chair_id: str = ""
        # 结束汇报：每位玩家向 DM 的调查结论
        # [{"reporter": cid, "suspects": [cid...], "key_points": [...], "text": "..."}]
        self.reports: List[Dict] = []
        # 东方之星号 R1 信任/怀疑票：{voter: {"trust": cid, "suspect": cid}}
        self.trust_votes: Dict[str, Dict] = {}
        # 东方之星号书面陈述：[{reporter, suspects, method, text, fallback}]
        self.written_statements: List[Dict] = []
        # 示例剧本 B侦探逼供：[{questioner, target, question, answer, round, fallback}]
        self.interrogation: List[Dict] = []
        # 青龙山抓疯子：{success, plan_by, method, materials, real_materials,
        #   wrong_target, reason, round}；无 capture 配置的剧本保持 None
        self.capture_result: Optional[Dict] = None
        # 示例剧本 C自爆罚则：丧失投票权的角色 id 列表（鬼阵营禁止自爆）
        self.disqualified: List[str] = []
        # 局骰子杀人：本轮楼层 {cid: floor}、杀人企图列表、已结算死亡者
        self.floor_of: Dict[str, str] = {}
        self.kill_attempts: List[Dict] = []
        self.deaths: List[str] = []
        self.result: Optional[Dict] = None
        # ---------- 角色23杀（game_type=werewolf 才用；剧本杀局保持空值） ----------
        # 本局角色配置 {players, wolves, seer, witch, hunter, villagers}
        self.wolf_config: Dict = {}
        # 每晚记录 [{round, kill_target, saved, poison_target, checked,
        #   check_is_wolf, hunter_shot, hunter_target, deaths: [...]}]
        self.wolf_nights: List[Dict] = []
        # 角色22两瓶药是否已用；被放逐者 id 列表（按放逐顺序）
        self.witch_save_used: bool = False
        self.witch_poison_used: bool = False
        self.wolf_exiled: List[str] = []
        # 新角色状态（角色23杀；断点续跑不能丢）：
        # 守卫本夜守护目标 / 上一夜守护目标（连守禁令看它）
        self.guard_target: Optional[str] = None
        self.last_guard_target: Optional[str] = None
        # 白痴是否已翻牌（翻牌后失去投票权，见 disqualified）
        self.idiot_revealed: bool = False
        # 骑士是否已用过决斗；决斗记录 {round, target, killed, knight_died}
        self.knight_used: bool = False
        self.knight_duel: Optional[Dict] = None
        # 狼王开枪记录 {round, target}（仅投票放逐触发时记）
        self.wolf_king_shot: Optional[Dict] = None
        # 末轮票据（轮间清票前存下）：夜里结束的对局没有“本轮票”，
        # 结算 counts 与目标复盘的“投中谁”都读这里；剧本杀局不用，恒为空。
        self.last_vote_ballots: Dict = {}
        self.last_vote_votes: Dict = {}
        # ---------- 血染钟楼（game_type=clocktower 才用；其余局保持空值） ----------
        # 本局角色配置 {players, townsfolk, outsiders, minions, demon,
        #   roles: {cid: role}, grimoire: {...}}
        self.ct_config: Dict = {}
        # 当前角色21 cid（猩红角色22继任 / Imp 自杀换人时会变）
        self.ct_demon: Optional[str] = None
        # 每晚记录 [{round, first_night, poison_target, kill_target,
        #   monk_target, deaths: [...], info: [{role, target, text}]}]
        self.ct_nights: List[Dict] = []
        # 被处决者 id 列表（按处决顺序）；全部提名记录
        # [{round, nominator, nominee, yes, threshold, executed}]
        self.ct_executed: List[str] = []
        self.ct_nominations: List[Dict] = []
        # 当天是否已处决过人（一天最多一人）及今天被处决者（掘墓人夜里读他）
        self.ct_executed_today: bool = False
        self.ct_executed_today_cid: Optional[str] = None
        self.ct_poisoned_tonight: Optional[str] = None
        self.ct_poisoned_today: Optional[str] = None
        # 死人幽灵票：用过幽灵票的死者 id 列表（全场每人一张）
        self.ct_ghost_used: List[str] = []
        # 杀手是否已用过点名 + 点名记录 {round, target, hit}
        self.ct_slayer_used: bool = False
        self.ct_slayer_pick: Optional[Dict] = None
        # 处女是否已触发过 + 触发记录 {round, nominator, virgin}
        self.ct_virgin_triggered: bool = False
        self.ct_virgin_record: Optional[Dict] = None
        # 最近一次市长替死记录 {round, substitute}（每夜可替，不限次）
        self.ct_mayor_sub: Optional[Dict] = None
        # 每个角色的内心推理：{"agent","phase","round","thought","suspect","relation"}
        self.thoughts: List[Dict] = []
        # 质询记录：{"round": n, "target": cid, "question": "..."}
        self.asks: List[Dict] = []
        # 事件流：分幕解锁的近因。{"type": ..., "target": ..., "round": n}
        self.events: List[Dict] = []
        # 已摊开的事实：剧本强制注入，角色不得再否认
        self.world_facts: List[str] = []
        self.agent_facts: Dict[str, List[str]] = {}
        # 图谱：节点用 dict，边用元组去重
        self.graph_nodes: Dict[str, GraphNode] = {}
        self.graph_edges: Dict[Tuple[str, str, str], GraphEdge] = {}
        self.summary_text: str = ""
        # 行动力：actor -> 本轮剩余搜证次数（action_points>0 时启用）
        self.action_left: Dict[str, int] = {}
        # 阵营：actor -> "human" / "ghost"（use_camp 时启用；开局真凶=ghost，其余=human）
        self.camps: Dict[str, str] = {}
        # 阵营转换事件队列（供上层播报后消费）
        self.camp_events: List[Dict] = []
        # 任务结算结果（goal_review 的 items，供评分模块用）
        self.goal_results: List[Dict] = []
        # 按轮发放的角色剧本：cid -> {round: {content_md, tasks_md, granted_at}}
        # 空 = 该角色没用按轮机制（回退到 characters[cid].script 整段）
        self.role_script_grants: Dict[str, Dict[int, Dict]] = {}
        # 跨局经验：开局由 autoplay 读入，放进角色上下文（只含公开信息）
        self.experience_block: str = ""
        # 裁判侧跨局教训：开局由 autoplay 读入，只给 DM / 目标评审 judge，
        # 绝不进玩家上下文（CharacterAgent._context 只读 experience_block）
        self.referee_experience_block: str = ""
        # 结构化核对表态（P2）：与 global_chat_history 分开记，供经验提炼区分
        # “自由发言”和“核发表态”
        self.check_statements: List[Dict] = []
        # 投票前 DM 小结（P2 合并实验）：播报进公开对话是为了让投票者看到，
        # 但它不是自由发言，经验提炼统计时要排除
        self.vote_recaps: List[str] = []
        # 裁判编排已完成的阶段（断点续跑用）："轮:阶段"，如 "2:search"。
        # 只有全部步骤都执行（无条件跳过）的阶段才记入；见 referee_director.run_phase。
        self.director_done: List[str] = []
        # 裁判编排已执行的步骤："轮:阶段:步骤id"，如 "2:search:41"。
        # 阶段级去重不够：条件跳过的步骤、阶段完成后才加入的新步骤，
        # 重进该阶段时必须重新评估（不能只看阶段 done 就全跳过）。
        self.director_steps: List[str] = []
        # 裁判条件分支用的 flag（set_flag 步骤打的标记），进快照，
        # 否则续跑后 _check_condition 里 flag/no_flag 判断会错。
        self.director_flags: List[str] = []
        # 已播过的物料 id（play_assets 的去重依据），进快照，
        # 否则续跑时新编排器实例会把同一物料再播一遍。
        self.director_assets: List[int] = []

    # ---------- 角色剧本按轮发放 ----------
    def grant_role_script(self, cid: str, round_no: int, content_md: str,
                          tasks_md: str = "") -> None:
        """裁判发放某角色某轮剧本（内存快照，供 agent 组装 prompt 用）。"""
        self.role_script_grants.setdefault(cid, {})[int(round_no)] = {
            "content_md": content_md or "",
            "tasks_md": tasks_md or "",
        }

    def granted_rounds_of(self, cid: str) -> List[int]:
        return sorted(self.role_script_grants.get(cid, {}).keys())

    def role_script_text(self, cid: str) -> str:
        """该角色当前可见的剧本。

        - 有按轮发放记录 → 只拼已发放的轮次（与玩家看到的一致，防 AI 剧透）；
        - 没有 → 回退到 characters[cid].script 整段（向后兼容旧剧本）。
        """
        granted = self.role_script_grants.get(cid) or {}
        if not granted:
            return (self.agents.get(cid, {}).get("script") or "").strip()
        parts: List[str] = []
        for r in sorted(granted):
            g = granted[r]
            block = f"【第 {r} 轮剧本】\n{(g.get('content_md') or '').strip()}"
            tasks = (g.get("tasks_md") or "").strip()
            if tasks:
                block += f"\n【第 {r} 轮任务】\n{tasks}"
            parts.append(block)
        return "\n\n".join(parts).strip()

    # ---------- 载入 ----------
    def load_yaml_script(self, path) -> None:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        self.script_meta = data.get("meta", {})
        self.characters = data.get("characters", {})
        self.clues = data.get("clues", {})
        self.acts = data.get("acts", []) or []
        self.endings = data.get("endings", {}) or {}
        self.phase_lines = self.script_meta.get("phase_lines", {}) or {}
        rules = self.script_meta.get("rules") or {}
        if isinstance(rules, dict):
            for k, v in rules.items():
                if k in DEFAULT_RULES and isinstance(v, (int, bool)):
                    self.rules[k] = v
        for cid, c in self.characters.items():
            self.agents[cid] = dict(c)          # 浅拷贝，避免污染 characters
            self.agent_private_memory[cid] = []
        self.init_camps()
        self.reset_actions()
        assigned = self.assign_initial_clues()
        print(f"✅ 剧本加载完成：{self.script_meta.get('name', '未命名')}"
              f"（角色 {len(self.agents)} / 线索 {len(self.clues)} / 分幕 {len(self.acts)}"
              f" / 预分配 {assigned} 条）")

    # ---------- 轮数 ----------
    def recommended_rounds(self) -> int:
        """按剧本推导应该跑几轮（自动对局默认用这个值）。

        优先级：
          1. meta.rounds / meta.total_rounds 显式声明（正整数）；
          2. 所有线索 dm.round 的最大值（DM 按轮发线索，最后一轮线索发完才收尾）；
          3. 分幕 acts 里 unlock.round 的最大值；
          4. 保底 2 轮。
        """
        def _pos_int(v):
            try:
                n = int(v)
                return n if n > 0 else 0
            except (TypeError, ValueError):
                return 0

        # 1. 显式声明
        for key in ("rounds", "total_rounds", "max_rounds"):
            n = _pos_int(self.script_meta.get(key))
            if n:
                return n

        # 2. 线索发放轮
        best = 0
        for c in self.clues.values():
            d = c.get("dm") or {}
            best = max(best, _pos_int(d.get("round")))
        # 3. 分幕解锁轮
        for act in self.acts or []:
            unlock = act.get("unlock") or {}
            best = max(best, _pos_int(unlock.get("round")))

        return max(2, best)  # 4. 保底 2 轮

    # ---------- 楼层（局骰子杀人）----------
    # 7 张地图对应 7 个楼层。地点→楼层映射：房号推导（301→三楼、401~404→四楼），
    # 其余按酒店布局定表；推导失败归入“外景”兜底（楼层不影响投票，只影响
    # “同楼层两人才能行凶”的判定与搜证地点范围）。
    FLOORS = ["外景", "一楼", "二楼", "三楼", "四楼", "五楼", "天台"]
    FLOOR_OF_PLACE = {
        "301房间": "三楼",
        "401房间": "四楼", "402房间": "四楼",
        "403房间": "四楼", "404房间": "四楼",
        "一堆杂物": "天台",
        "停车场": "外景", "荒地": "外景", "杂货店": "外景",
        "水管": "外景", "室外消防楼梯": "外景", "楼梯间": "外景",
        "前台": "一楼", "餐厅": "一楼", "后厨": "一楼",
        "雨衣雨伞架": "一楼", "杂物间": "一楼", "监控室": "一楼",
        "书架": "一楼", "配电室": "一楼",
        "二楼卫生间": "二楼", "员工休息室": "二楼",
        "总经理办公室": "五楼",
    }

    @classmethod
    def floor_of_place(cls, place: str) -> str:
        """地点→楼层。房号按百位推导（301→三楼、401→四楼）；其余查表；
        查不到归“外景”兜底。"""
        if not place:
            return "外景"
        if place in cls.FLOOR_OF_PLACE:
            return cls.FLOOR_OF_PLACE[place]
        m = re.search(r"(\d)0\d", place)
        if m:
            n = int(m.group(1))
            floor_names = {"1": "一楼", "2": "二楼", "3": "三楼",
                           "4": "四楼", "5": "五楼"}
            if str(n) in floor_names:
                return floor_names[str(n)]
        return "外景"

    # ---------- 阵营（人/鬼）----------
    def init_camps(self) -> None:
        """启用 use_camp 时按身份初始化阵营：开局只有真凶是鬼，其余是人。

        手册规则：调查期间可能有 2 张「转鬼」卡和 1 张「转人」卡，
        转人卡对真凶无效——真凶无论抽到什么都不改变鬼阵营身份。
        """
        if not self.rules.get("use_camp"):
            self.camps = {}
            return
        self.camps = {}
        for cid, a in self.agents.items():
            self.camps[cid] = "ghost" if cid in self.killer_ids() else "human"

    def camp_of(self, cid: str) -> str:
        """角色当前阵营；未启用时一律 human（调用方无需分支）。"""
        if not self.rules.get("use_camp"):
            return "human"
        return self.camps.get(cid, "human")

    def set_camp(self, cid: str, camp: str, exempt_killer: bool = True) -> Tuple[bool, str]:
        """尝试转换阵营。返回 (是否真的改变, 说明)。

        exempt_killer: 转人卡对真凶无效（手册明确）；转鬼卡不受此限。
        """
        if not self.rules.get("use_camp") or cid not in self.agents:
            return False, "阵营机制未启用或角色不存在"
        camp = "ghost" if camp == "ghost" else "human"
        old = self.camp_of(cid)
        if camp == "human" and exempt_killer and self.is_killer(cid):
            return False, "真凶即使抽到转人卡也依然是鬼阵营"
        if old == camp:
            return False, f"已经是{camp}阵营"
        self.camps[cid] = camp
        return True, f"{old} → {camp}"

    def camp_counts(self) -> Dict[str, int]:
        """当前各阵营人数（手册：主持人每轮只公布人数，不公布名单）。"""
        out = {"human": 0, "ghost": 0}
        for camp in self.camps.values():
            out[camp] = out.get(camp, 0) + 1
        return out

    def apply_clue_event(self, cid: str, clue: Dict) -> List[Dict]:
        """线索到手时结算阵营转换卡。线索里 camp_change: {to, exempt_killer}。

        返回事件列表供上层播报；无转换返回空列表。
        """
        ev = (clue.get("camp_change") or {}) if self.rules.get("use_camp") else {}
        if not ev:
            return []
        changed, why = self.set_camp(cid, ev.get("to", "ghost"),
                                     exempt_killer=bool(ev.get("exempt_killer", True)))
        event = {"actor": cid, "name": (self.agents.get(cid) or {}).get("name", cid),
                 "changed": changed, "to": ev.get("to", "ghost"),
                 "reason": why, "clue": clue.get("name", "")}
        self.camp_events.append(event)
        if changed:
            # 转换者本人也要记得自己转了阵营：写进其私有记忆，之后
            # _context() 的私有记忆里能看到；全场人数播报仍不公布名单。
            camp_name = "鬼" if ev.get("to") == "ghost" else "人"
            self.agent_private_memory.setdefault(cid, []).append(
                {"role": "user",
                 "content": f"你拿到「{clue.get('name', '')}」后转为{camp_name}阵营。"})
        return [event]

    # ---------- 行动力 ----------
    def reset_actions(self) -> None:
        """每轮开始重置行动力。未启用(action_points<=0)时不填，视为不限。"""
        cap = int(self.rules.get("action_points", 0) or 0)
        self.action_left = {cid: cap for cid in self.agents} if cap > 0 else {}

    def can_search(self, actor: str) -> bool:
        """行动力未耗尽才能搜证；未启用时永远允许。"""
        if not self.action_left:
            return True
        return self.action_left.get(actor, 0) > 0

    def consume_action(self, actor: str) -> bool:
        """消耗 1 点行动力。返回是否成功消耗（False=已耗尽）。"""
        if not self.action_left:
            return True
        if self.action_left.get(actor, 0) <= 0:
            return False
        self.action_left[actor] -= 1
        return True

    # ---------- 阶段 ----------
    def phase_index(self, phase: Optional[str] = None) -> int:
        return PHASES.index(phase or self.phase)

    def next_phase(self) -> str:
        try:
            i = PHASES.index(self.phase)
        except ValueError:
            # 角色23杀夜晚（phase=night）不在标准阶段表里：手动 next 时直接跳到投票
            self.phase = "vote"
            return self.phase
        if i + 1 < len(PHASES):
            self.phase = PHASES[i + 1]
            # report 是自动局专属阶段（autoplay._report 生成汇报）；手动路径
            # （main.py goto_next，next_phase 的唯一调用方）没有汇报生成，
            # 直接跳到下一阶段，避免手动局卡在一个空阶段。
            if self.phase == "report":
                return self.next_phase()
            if self.phase == "public_chat":
                self.round += 1
        return self.phase

    # ---------- 发言 ----------
    def say(self, speaker: str, content: str) -> None:
        self.global_chat_history.append({"speaker": speaker, "content": content})

    def whisper(self, a_id: str, b_id: str, speaker: str, content: str) -> None:
        key = "|".join(sorted([a_id, b_id]))
        self.private_chat.setdefault(key, []).append({"speaker": speaker, "content": content})
        self.emit("whispered", a_id)
        self.emit("whispered", b_id)

    def private_history(self, a_id: str, b_id: str) -> List[Dict]:
        return self.private_chat.get("|".join(sorted([a_id, b_id])), [])

    # ---------- 内心推理 ----------
    def add_thought(self, cid: str, phase: str, round_no: int, thought: str,
                    suspect: Optional[str] = None, relation: Optional[str] = None) -> None:
        self.thoughts.append({
            "agent": cid, "phase": phase, "round": round_no,
            "thought": thought, "suspect": suspect, "relation": relation,
        })

    def thoughts_of(self, cid: str) -> List[Dict]:
        return [t for t in self.thoughts if t["agent"] == cid]

    # ---------- 事件 ----------
    def emit(self, etype: str, target: Optional[str] = None) -> None:
        self.events.append({"type": etype, "target": target, "round": self.round})

    def event_count(self, etype: str, target: Optional[str] = None) -> int:
        return sum(
            1 for e in self.events
            if e["type"] == etype and (target is None or e["target"] == target)
        )

    # ---------- 搜证 / 背包 ----------
    @property
    def player_bag(self) -> List[str]:
        """兼容单人控制台：等价于 bags["player"]。"""
        return self.bags.setdefault("player", [])

    @player_bag.setter
    def player_bag(self, value: List[str]) -> None:
        self.bags["player"] = value

    def bag_of(self, actor: str) -> List[str]:
        return self.bags.setdefault(actor, [])

    def search_clue(self, place: Optional[str] = None, actor: str = "player"):
        """搜到即进该玩家背包（私有）。有 DM 发放计划的线索不在这里提前流出。

        启用行动力时，每次搜证先消耗 1 点；耗尽返回 None。
        """
        if not self.consume_action(actor):
            return None
        claimed = {c for bag in self.bags.values() for c in bag}
        pool = [
            cid for cid, c in self.clues.items()
            if cid not in self.public_clues
            and cid not in claimed
            and cid not in self.dm_released
            and not c.get("dm")          # 有 DM 计划的（含只等玩家索要的）不靠搜证流出
            and not (c.get("internal") or c.get("sealed"))  # 玩家内部卡只能由其 holder 持有
            and (place is None or c.get("place") == place)
        ]
        if not pool:
            return None
        cid = random.choice(pool)
        self.give_clue(cid, actor)
        return cid, self.clues[cid]

    # ---------- 线索归属 / DM 发放 ----------
    def vis_of(self, cid: str) -> str:
        """线索可见规则：public（到手即公开）/ must_public（压几轮后强制公开）/ private。"""
        c = self.clues.get(cid) or {}
        v = (c.get("vis") or "").strip()
        if v in ("public", "private", "must_public"):
            return v
        # 剧本开给某个角色的私密线索默认可藏；场景线索默认必须见光
        return "private" if c.get("holder") else "must_public"

    def give_clue(self, cid: str, owner: str) -> List[Dict]:
        """把线索放进某人的背包（owner 可以是角色 id，也可以是玩家 id）。

        返回阵营转换事件列表（如有），供上层播报；普通线索返回空列表。
        """
        bag = self.bag_of(owner)
        if cid not in bag:
            bag.append(cid)
        self.clue_holds.setdefault(cid, {"owner": owner, "round": self.round})
        return self.apply_clue_event(owner, self.clues.get(cid) or {})

    def clue_holder(self, cid: str) -> Optional[str]:
        for owner, bag in self.bags.items():
            if cid in bag:
                return owner
        return "all" if cid in self.public_clues else None

    def assign_initial_clues(self) -> int:
        """裁判开局自动分配：剧本写了 holder 的线索直接进该角色手里。"""
        n = 0
        for cid, c in self.clues.items():
            holder = (c.get("holder") or "").strip()
            if not holder or holder not in self.agents:
                continue
            self.give_clue(cid, holder)
            self.clue_holds[cid] = {"owner": holder, "round": self.round, "initial": True}
            self.role_clues.setdefault(holder, [])
            if cid not in self.role_clues[holder]:
                self.role_clues[holder].append(cid)
            n += 1
        return n

    def due_clues(self, round_no: Optional[int] = None) -> List[str]:
        """本轮到点该由 DM 发放的线索。"""
        r = self.round if round_no is None else round_no
        due: List[str] = []
        for cid, c in self.clues.items():
            if cid in self.dm_released:
                continue
            d = c.get("dm") or {}
            if not d or d.get("on_request"):
                continue
            rr = d.get("round")
            if rr is not None and int(rr) > int(r):
                continue
            ph = d.get("phase")
            if ph in PHASES and self.phase_index() < self.phase_index(ph):
                continue
            due.append(cid)
        return due

    def release_clue(self, cid: str, to: str = "all") -> bool:
        """DM 发放：to=all 进公池，否则进某人背包。重复发放返回 False。"""
        if cid in self.dm_released:
            return False
        self.dm_released.append(cid)
        if to in (None, "", "all", "*"):
            if cid not in self.public_clues:
                self.public_clues.append(cid)
            self.clue_holds[cid] = {"owner": "all", "round": self.round}
            self.emit("clue_shown", cid)
        else:
            self.give_clue(cid, to)
        return True

    def request_clue(self, actor: str, text: str = ""):
        """玩家向 DM 要线索。返回 (cid, clue) 或 (None, 原因)。"""
        limit = int(self.rules.get("requests_per_round", 1))
        used = sum(1 for r in self.clue_requests
                   if r["actor"] == actor and r["round"] == self.round)
        if used >= limit:
            return None, "quota"

        claimed = {c for bag in self.bags.values() for c in bag} | set(self.public_clues)
        pool = []
        for cid, c in self.clues.items():
            if cid in claimed or cid in self.dm_released:
                continue
            if c.get("internal") or c.get("sealed"):
                continue            # 内部卡不进索要池，DM 也不能替裁判发放
            if c.get("requestable") is False:
                continue
            d = c.get("dm") or {}
            # 有排期的线索除非显式允许，否则仍按 DM 计划走；on_request 的只等玩家来问
            if d and not d.get("on_request") and c.get("requestable") is not True:
                continue
            pool.append(cid)

        if not pool:
            self.clue_requests.append({"round": self.round, "actor": actor,
                                       "text": text, "cid": None})
            return None, "empty"

        key = (text or "").strip()
        pick: Optional[str] = None
        if key:
            hits = [
                cid for cid in pool
                if key in (self.clues[cid].get("name") or "")
                or key in (self.clues[cid].get("desc") or "")
                or key in (self.clues[cid].get("place") or "")
                or key in (self.clues[cid].get("doc") or "")
            ]
            if hits:
                pick = hits[0]
        if pick is None:
            # 按地点优先：问「书房」就先给书房的线索
            place_hits = [cid for cid in pool if self.clues[cid].get("place") == key]
            pick = random.choice(place_hits or pool)

        self.give_clue(pick, actor)
        self.clue_requests.append({"round": self.round, "actor": actor,
                                   "text": text, "cid": pick})
        return pick, self.clues[pick]

    def force_publish_expired(self) -> List[Dict]:
        """裁判执行公开规则：到期的 must_public、超量的私藏，一律强制公示。"""
        out: List[Dict] = []
        max_private = int(self.rules.get("max_private_clues", 3))
        hide_rounds = int(self.rules.get("hide_rounds", 1))

        for owner, bag in list(self.bags.items()):
            if not bag:
                continue
            forced: List[tuple] = []
            private: List[str] = []
            for cid in list(bag):
                if cid not in self.clues:
                    continue
                if self.clues[cid].get("internal") or self.clues[cid].get("sealed"):
                    continue        # 玩家内部信息：裁判不强制公开，也不计入私藏上限
                vis = self.vis_of(cid)
                held = int(self.clue_holds.get(cid, {}).get("round", self.round))
                if vis == "public":
                    forced.append((cid, "剧本标记为必须公开"))
                elif vis == "must_public" and self.round - held >= hide_rounds:
                    forced.append((cid, f"已压 {self.round - held} 轮，超过 {hide_rounds} 轮上限"))
                else:
                    private.append(cid)
            overflow = len(private) - max_private
            for cid in private[:max(0, overflow)]:
                forced.append((cid, f"私藏超过 {max_private} 条上限"))

            for cid, reason in forced:
                if cid in bag:
                    bag.remove(cid)
                if cid not in self.public_clues:
                    self.public_clues.append(cid)
                self.clue_holds[cid] = {"owner": "all", "round": self.round}
                self.emit("clue_shown", cid)
                out.append({"cid": cid, "owner": owner,
                            "name": self.clues[cid].get("name", cid),
                            "reason": reason})
        return out

    def clue_card(self, cid: str) -> Dict:
        """给前端的线索卡片（media 还是 id，由服务层换成 URL）。"""
        c = self.clues.get(cid) or {}
        return {
            "id": cid,
            "name": c.get("name", cid),
            "desc": c.get("desc", ""),
            "place": c.get("place", ""),
            "doc": c.get("doc", ""),
            "media": list(c.get("media") or []),
            "vis": self.vis_of(cid),
            "public": cid in self.public_clues,
        }

    def show_clue(self, cid: str, actor: str = "player") -> bool:
        """把该玩家背包里的线索出示到公池。不在他背包里返回 False。"""
        bag = self.bag_of(actor)
        if cid not in bag:
            return False
        bag.remove(cid)
        self.public_clues.append(cid)
        self.clue_holds[cid] = {"owner": "all", "round": self.round}
        self.emit("clue_shown", cid)
        return True

    def public_clue_lines(self) -> List[str]:
        """给提示词用的已公开线索文本。"""
        return [
            f"{self.clues[cid].get('name')}（{self.clues[cid].get('desc')}）"
            for cid in self.public_clues if cid in self.clues
        ]

    def bag_lines(self, actor: str = "player") -> List[str]:
        tag = {"public": "须公开", "must_public": "压不住", "private": "可私藏"}
        return [
            f"{cid} {self.clues[cid].get('name')}（{self.clues[cid].get('desc')}）"
            f"[{tag.get(self.vis_of(cid), '')}]"
            for cid in self.bag_of(actor) if cid in self.clues
        ]

    # ---------- 分幕解锁 ----------
    def _act_ready(self, act: Dict) -> bool:
        u = act.get("unlock") or {}
        if "phase" in u and self.phase_index() < self.phase_index(u["phase"]):
            return False
        if "round" in u and self.round < int(u["round"]):
            return False
        if "min_clues" in u and len(self.public_clues) < int(u["min_clues"]):
            return False
        if "requires_clue" in u and u["requires_clue"] not in self.public_clues:
            return False
        # events 是 AND 关系：每条都要满足
        for cond in u.get("events") or []:
            etype = cond.get("type")
            if not etype:
                continue
            need = int(cond.get("count", 1))
            if self.event_count(etype, cond.get("target")) < need:
                return False
        return True

    def unlock_acts(self) -> List[Dict]:
        """返回本次新解锁的片段；重复调用不会重复下发。玩家无法主动索取。"""
        newly = []
        for act in self.acts:
            aid = act.get("act_id")
            if not aid or aid in self.player_unlocked_acts:
                continue
            if self._act_ready(act):
                self.player_unlocked_acts.append(aid)
                self._apply_on_unlock(act)
                newly.append(act)
        return newly

    def _apply_on_unlock(self, act: Dict) -> None:
        """把分幕附带的状态变更写进世界：角色从此不能再否认这些事。"""
        for item in act.get("on_unlock") or []:
            if isinstance(item, str):
                item = {"target": "all", "say": item}
            text = (item.get("say") or "").strip()
            if not text:
                continue
            target = item.get("target")
            if target in (None, "all", "*"):
                if text not in self.world_facts:
                    self.world_facts.append(text)
                targets = list(self.agents)
            else:
                targets = [target]
            for cid in targets:
                buf = self.agent_facts.setdefault(cid, [])
                if text not in buf:
                    buf.append(text)

    def facts_for(self, agent_id: str) -> List[str]:
        return self.agent_facts.get(agent_id, [])

    # ---------- 质询 ----------
    def record_ask(self, target: str, question: str, asker: str = "player") -> None:
        self.asks.append({"round": self.round, "target": target,
                          "question": question, "asker": asker})
        self.emit("asked", target)

    def pressure(self, cid: str) -> int:
        """被质询次数，用于展示谁是本局最被集火的人。"""
        return sum(1 for a in self.asks if a["target"] == cid)

    def pressure_board(self) -> Dict[str, int]:
        board: Dict[str, int] = {}
        for a in self.asks:
            board[a["target"]] = board.get(a["target"], 0) + 1
        return dict(sorted(board.items(), key=lambda kv: -kv[1]))

    # ---------- 投票 / 结局 ----------
    def vote(self, voter: str, target: str) -> None:
        """提名：记下某人认为的凶手（旧含义，全部下游沿用）。"""
        self.votes[voter] = target

    def ballot(self, nominee: str, voter: str, yes: bool) -> None:
        """逐个表决：某人对某个被提名人投赞成 / 不赞成。"""
        self.ballots.setdefault(nominee, {})[voter] = bool(yes)

    def _ballots_for(self, kind=None):
        """取某张票的 (ballots, nominees)：
        kind 为 None 或 "killer" 时读扁平字段（真凶票）；其余 kind 读 ballot_sets。
        扁平字段与 ballot_sets["killer"] 由 _vote 同步维护为同一对象。"""
        if kind is None or kind == "killer":
            return self.ballots, self.nominees
        one = (self.ballot_sets or {}).get(kind) or {}
        return one.get("ballots") or {}, one.get("nominees") or []

    def ballot_counts(self, kind=None) -> Dict[str, int]:
        """每个被提名人的赞成票数（加权；无表决记录时为空）。"""
        ballots, _ = self._ballots_for(kind)
        weights = self.vote_weights or {}
        return {n: sum(weights.get(v, 1) for v, y in vs.items() if y)
                for n, vs in ballots.items()}

    def tally(self, kind=None) -> Tuple[Optional[str], Dict[str, int]]:
        """旧口径计票（单票制）：票数最多者，平票返回 None。

        有表决记录时按赞成票数计（平票取先提名者）；无表决记录时走
        旧逻辑（提名票数，平票 None），手动局与旧存档行为不变。
        kind 指定票种（None = 扁平字段即真凶票）。
        """
        ballots, nominees = self._ballots_for(kind)
        if ballots:
            counts = self.ballot_counts(kind)
            if not counts:
                return None, {}
            order = {n: i for i, n in enumerate(nominees)}
            top = max(counts.values())
            leaders = [k for k, v in counts.items() if v == top]
            leaders.sort(key=lambda k: order.get(k, 1 << 30))
            return leaders[0], counts
        votes = self.votes if kind is None else \
            ((self.ballot_sets or {}).get(kind) or {}).get("votes") or {}
        counts: Dict[str, int] = {}
        for t in votes.values():
            counts[t] = counts.get(t, 0) + 1
        if not counts:
            return None, {}
        top = max(counts.values())
        leaders = [k for k, v in counts.items() if v == top]
        return (leaders[0] if len(leaders) == 1 else None), counts

    def tally_top(self, n: int, kind=None) -> List[str]:
        """按票数取前 n 名（n = 须指认的目标数）。

        有表决记录时按赞成票数排，同票按被提名人顺序（先提名者优先，
        第 n 名处平票的默认规则）；无表决记录时按提名票数排，同票按
        首次被提名顺序。返回角色 id 列表（不足 n 名时有几名算几名）。
        kind 指定票种（None = 扁平字段即真凶票）。
        """
        n = max(1, int(n or 1))
        ballots, nominees = self._ballots_for(kind)
        if ballots:
            counts = self.ballot_counts(kind)
            order = {x: i for i, x in enumerate(nominees)}
            ranked = sorted(counts, key=lambda k: (-counts[k], order.get(k, 1 << 30)))
            return ranked[:n]
        votes = self.votes if kind is None else \
            ((self.ballot_sets or {}).get(kind) or {}).get("votes") or {}
        counts: Dict[str, int] = {}
        first_seen: Dict[str, int] = {}
        for i, t in enumerate(votes.values()):
            counts[t] = counts.get(t, 0) + 1
            first_seen.setdefault(t, i)
        ranked = sorted(counts, key=lambda k: (-counts[k], first_seen.get(k, 1 << 30)))
        return ranked[:n]

    def killer_ids(self) -> List[str]:
        """支持多个凶手（合谋本）。identity 兼容 ai_killer / killer。"""
        return [cid for cid, c in self.agents.items()
                if (c.get("identity") or "").lower() in ("ai_killer", "killer")]

    def killer_id(self) -> Optional[str]:
        """兼容旧调用：返回第一个凶手。"""
        ids = self.killer_ids()
        return ids[0] if ids else None

    def is_killer(self, cid: str) -> bool:
        return cid in self.killer_ids()

    def vote_target_ids(self) -> List[str]:
        """本局须指认的目标：配置的 vote_targets，缺省为全部凶手。"""
        targets = [t for t in (self.vote_targets or []) if t in self.agents]
        return targets or self.killer_ids()

    # ---------- 角色23杀 ----------

    def is_werewolf(self) -> bool:
        """本局是不是角色23杀（meta.game_type == werewolf）。"""
        return (self.script_meta or {}).get("game_type") == "werewolf"

    def alive_ids(self) -> List[str]:
        """还活着的角色 id（出场顺序）；死亡者以 ws.deaths 为准。"""
        dead = set(self.deaths or [])
        return [cid for cid in self.agents if cid not in dead]

    def wolf_ids(self) -> List[str]:
        """角色23 id（= killer_ids，狼的 identity 就是 ai_killer）。"""
        return self.killer_ids()

    def werewolf_winner(self) -> Optional[str]:
        """胜负判定：狼归零 → 好人胜；狼数 >= 好人 → 角色23胜；否则 None（未分胜负）。"""
        alive = set(self.alive_ids())
        wolves = [c for c in self.wolf_ids() if c in alive]
        good = [c for c in alive if c not in wolves]
        if not wolves:
            return "good"
        if len(wolves) >= len(good):
            return "wolves"
        return None

    def werewolf_result(self, winner: str) -> Dict:
        """角色23杀结算：写 ws.result（可重复调用，返回同一结果）。

        ending_key: wolf_win / good_win；caught=True 表示好人胜。
        """
        if self.result:
            return self.result
        wolves = self.wolf_ids()
        alive = self.alive_ids()
        counts = self.ballot_counts()
        if not counts and (self.last_vote_ballots or {}):
            # 夜里结束的对局：本轮票已在轮间清掉，用清票前存下的末轮票据
            weights = self.vote_weights or {}
            counts = {n: sum(weights.get(v, 1) for v, y in vs.items() if y)
                      for n, vs in (self.last_vote_ballots or {}).items()}
        key = "wolf_win" if winner == "wolves" else "good_win"
        ending = (self.endings.get(key) or {})
        self.result = {
            "killers": wolves,
            "killer": wolves[0] if wolves else None,
            "killer_name": "、".join(
                (self.agents.get(k) or {}).get("name", "?") for k in wolves) or "无",
            "targets": wolves,
            "voted": (self.wolf_exiled[-1] if self.wolf_exiled else None),
            "voted_name": (self.agents.get(self.wolf_exiled[-1]).get("name", "无人")
                           if self.wolf_exiled else "无人"),
            "voted_list": list(self.wolf_exiled or []),
            "voted_names": [(self.agents.get(a) or {}).get("name", a)
                            for a in (self.wolf_exiled or [])],
            "counts": counts,
            "caught": winner == "good",
            "caught_names": [],
            "ending_key": key,
            "title": ending.get("title", "结局"),
            "text": (ending.get("text") or "").strip(),
            "vote_weights": dict(self.vote_weights or {}),
            "winner": winner,
            "deaths": list(self.deaths or []),
            "nights": list(self.wolf_nights or []),
            "camp_winner": None,
            "voted_camps": [],
        }
        return self.result

    # ---------- 血染钟楼 ----------

    def is_clocktower(self) -> bool:
        """本局是不是血染钟楼（meta.game_type == clocktower）。"""
        return (self.script_meta or {}).get("game_type") == "clocktower"

    def ct_roles(self) -> Dict:
        """Grimoire 里的真实角色表 {cid: role}（继任/换人后会变）。"""
        return (self.ct_config or {}).get("roles") or {}

    def ct_grimoire(self) -> Dict:
        """Grimoire 账本（红鲱鱼、登记旗标、酒鬼假角色、伪装牌）。"""
        return (self.ct_config or {}).get("grimoire") or {}

    def clocktower_winner(self) -> Optional[str]:
        """胜负判定：角色21已死 → 好人胜；只剩 2 名活人 → 坏人胜；否则 None。
        调用前引擎已处理猩红角色22继任（继任后角色21还在，不算好人胜）。"""
        alive = set(self.alive_ids())
        demon = self.ct_demon or "imp"
        if demon not in alive:
            return "good"
        if len(alive) <= 2:
            return "evil"
        return None

    def clocktower_result(self, winner: str) -> Dict:
        """血染钟楼结算：写 ws.result（可重复调用，返回同一结果）。

        ending_key: evil_win / good_win；caught=True 表示好人胜。
        """
        if self.result:
            return self.result
        demon = self.ct_demon or "imp"
        ending_key = "evil_win" if winner == "evil" else "good_win"
        ending = (self.endings.get(ending_key) or {})
        counts = {}
        for nom in (self.ct_nominations or []):
            counts[nom.get("nominee")] = nom.get("yes", 0)
        self.result = {
            "killers": [demon],
            "killer": demon,
            "killer_name": (self.agents.get(demon) or {}).get("name", "角色21"),
            "targets": [demon],
            "voted": (self.ct_executed[-1] if self.ct_executed else None),
            "voted_name": (self.agents.get(self.ct_executed[-1]).get("name", "无人")
                           if self.ct_executed else "无人"),
            "voted_list": list(self.ct_executed or []),
            "voted_names": [(self.agents.get(a) or {}).get("name", a)
                            for a in (self.ct_executed or [])],
            "counts": counts,
            "caught": winner == "good",
            "caught_names": ([(self.agents.get(demon) or {}).get("name", "角色21")]
                             if winner == "good" else []),
            "ending_key": ending_key,
            "title": ending.get("title", "结局"),
            "text": (ending.get("text") or "").strip(),
            "vote_weights": {},
            "winner": winner,
            "deaths": list(self.deaths or []),
            "nights": list(self.ct_nights or []),
            "camp_winner": None,
            "voted_camps": [],
        }
        return self.result

    def reveal(self) -> Dict:
        """结算一次，重复调用返回同一结果。

        多票制：按赞成票数取前 n 名（n = 目标数），被投出者 = 前 n 名
        （+ 先提名人的提名，如沧海侦探直指）；全部目标都在被投出者里
        算全抓到，部分算抓到一部分，一个没有算全跑掉。n=1 且无表决记录
        时走旧逻辑（单票制，平票无人），行为与旧版一致。
        """
        if self.result:
            return self.result
        killers = self.killer_ids()
        targets = self.vote_target_ids()
        n = max(1, len(targets))
        if self.ballots:
            counts = self.ballot_counts()
            top = self.tally_top(n)
            # 先提名人的提名也算一个名额（如沧海：侦探直指 + 票选前 n 名）。
            first_pick = (self.votes.get(self.first_nominator)
                          if self.first_nominator else None)
            accused = list(top)
            if first_pick and first_pick not in accused:
                accused.append(first_pick)
            voted = accused[0] if accused else None
            caught = any(a in targets for a in accused)
            if not targets:
                key = "miss_all"
            elif all(t in accused for t in targets):
                key = "catch_killer"
            elif caught:
                key = "catch_some"
            elif len(targets) == 1:
                key = "miss_killer"
            else:
                key = "miss_all"
            caught_names = [(self.agents.get(t) or {}).get("name", t)
                            for t in targets if t in accused]
        else:
            voted, counts = self.tally()
            accused = [voted] if voted else []
            caught = bool(voted) and voted in killers
            if not killers:
                key = "miss_all"
            elif len(killers) == 1:
                key = "catch_killer" if caught else "miss_killer"
            else:
                key = "catch_some" if caught else "miss_all"
            caught_names = [(self.agents.get(k) or {}).get("name", k)
                            for k in killers if k == voted]

        ending = (self.endings.get(key)
                  or self.endings.get("catch_killer" if caught else "miss_killer")
                  or {})
        self.result = {
            "killers": killers,
            "killer": killers[0] if killers else None,
            "killer_name": "、".join(
                (self.agents.get(k) or {}).get("name", "?") for k in killers) or "无",
            "targets": targets,
            "voted": voted,
            "voted_name": (self.agents.get(voted) or {}).get("name", "无人"),
            "voted_list": accused,
            "voted_names": [(self.agents.get(a) or {}).get("name", a)
                            for a in accused],
            "counts": counts,
            "caught": caught,
            "caught_names": caught_names,
            "ending_key": key,
            "title": ending.get("title", "结局"),
            "text": (ending.get("text") or "").strip(),
            "vote_weights": dict(self.vote_weights or {}),
        }
        # 卧底票（示例剧本 A拆票）：分别结算，不并入 ending_key。
        uc = (self.ballot_sets or {}).get("undercover") or {}
        if uc:
            uc_counts = self.ballot_counts("undercover")
            uc_tie = (self.tie_revote or {}).get("undercover") or {}
            if uc_tie.get("resolved_by") == "double_out":
                uc_accused = list(uc_tie.get("tied") or [])
            else:
                uc_accused = self.tally_top(1, "undercover")
            uc_targets = [t for t in (uc.get("targets") or []) if t in self.agents]
            uc_caught = any(t in uc_accused for t in uc_targets)
            uc_key = "undercover_found" if uc_caught else "undercover_hidden"
            uc_ending = self.endings.get(uc_key) or {}
            chair = getattr(self, "chair_id", "") or ""
            accused_all = list(self.result.get("voted_list") or []) + list(uc_accused)
            self.result.update({
                "undercover_counts": uc_counts,
                "undercover_accused": uc_accused,
                "undercover_accused_names": [
                    (self.agents.get(a) or {}).get("name", a) for a in uc_accused],
                "undercover_caught": uc_caught,
                "undercover_ending_key": uc_key,
                "undercover_title": uc_ending.get("title", ""),
                "undercover_text": (uc_ending.get("text") or "").strip(),
                "chair_transfer": bool(chair) and chair in accused_all,
            })
            # 被投为真凶者的个人结局：投出卧底目标 → 三年之后又三年，否则圣光审判。
            uc_target = uc_targets[0] if uc_targets else ""
            if uc_target and uc_target in (self.result.get("voted_list") or []):
                self.result["killer_accused_personal_ending"] = "三年之后又三年"
            else:
                self.result["killer_accused_personal_ending"] = "圣光审判"
        # 阵营胜负（示例剧本 C use_camp）：除 ending_key 外另算 camp_winner。
        # 被投出者含全部目标（本局即真凶）→ 人胜；不含凶手且全是人 → 鬼胜；
        # 不含凶手且含鬼非凶手 → 双方皆未达成（camp_winner="none"），
        # ending_key 记新键 miss_ghost（不用 miss_killer，避免谎称鬼胜）。
        # 无人被投出 → camp_winner="none"，ending_key 沿用现行回落。
        if self.rules.get("use_camp"):
            accused = list(self.result.get("voted_list") or [])
            voted_camps = [self.camp_of(a) for a in accused]
            if not accused:
                camp_winner = "none"
            elif all(t in accused for t in targets):
                camp_winner = "human"
            elif all(c == "human" for c in voted_camps):
                camp_winner = "ghost"
            else:
                camp_winner = "none"
                ghost_ending = self.endings.get("miss_ghost") or {}
                self.result["ending_key"] = "miss_ghost"
                self.result["title"] = ghost_ending.get("title", "结局")
                self.result["text"] = (ghost_ending.get("text") or "").strip()
            self.result["camp_winner"] = camp_winner
            self.result["voted_camps"] = voted_camps
        else:
            self.result["camp_winner"] = None
            self.result["voted_camps"] = []
        return self.result

    # ---------- 存档 / 读档 ----------
    def to_dict(self) -> Dict:
        """可 JSON 化的完整快照。图谱里的 pydantic 对象要摊平。"""
        return {
            "version": 1,
            "script_meta": self.script_meta,
            "phase": self.phase,
            "round": self.round,
            "characters": self.characters,
            "agents": self.agents,
            "clues": self.clues,
            "public_clues": self.public_clues,
            "bags": self.bags,
            "rules": self.rules,
            "role_clues": self.role_clues,
            "dm_released": self.dm_released,
            "clue_holds": self.clue_holds,
            "clue_requests": self.clue_requests,
            "global_chat_history": self.global_chat_history,
            "private_chat": self.private_chat,
            "agent_private_memory": self.agent_private_memory,
            "acts": self.acts,
            "player_unlocked_acts": self.player_unlocked_acts,
            "phase_lines": self.phase_lines,
            "endings": self.endings,
            "votes": self.votes,
            "ballots": self.ballots,
            "nominees": self.nominees,
            "vote_targets": self.vote_targets,
            "first_nominator": self.first_nominator,
            "vote_weights": self.vote_weights,
            "ballot_sets": self.ballot_sets,
            "tie_revote": self.tie_revote,
            "chair_id": self.chair_id,
            "reports": self.reports,
            "trust_votes": self.trust_votes,
            "written_statements": self.written_statements,
            "interrogation": self.interrogation,
            "capture_result": self.capture_result,
            "disqualified": self.disqualified,
            "floor_of": self.floor_of,
            "kill_attempts": self.kill_attempts,
            "deaths": self.deaths,
            "result": self.result,
            "wolf_config": self.wolf_config,
            "wolf_nights": self.wolf_nights,
            "witch_save_used": self.witch_save_used,
            "witch_poison_used": self.witch_poison_used,
            "wolf_exiled": self.wolf_exiled,
            "guard_target": self.guard_target,
            "last_guard_target": self.last_guard_target,
            "idiot_revealed": self.idiot_revealed,
            "knight_used": self.knight_used,
            "knight_duel": self.knight_duel,
            "wolf_king_shot": self.wolf_king_shot,
            "last_vote_ballots": self.last_vote_ballots,
            "last_vote_votes": self.last_vote_votes,
            "ct_config": self.ct_config,
            "ct_demon": self.ct_demon,
            "ct_nights": self.ct_nights,
            "ct_executed": self.ct_executed,
            "ct_nominations": self.ct_nominations,
            "ct_executed_today": self.ct_executed_today,
            "ct_executed_today_cid": self.ct_executed_today_cid,
            "ct_poisoned_tonight": self.ct_poisoned_tonight,
            "ct_poisoned_today": self.ct_poisoned_today,
            "ct_ghost_used": self.ct_ghost_used,
            "ct_slayer_used": self.ct_slayer_used,
            "ct_slayer_pick": self.ct_slayer_pick,
            "ct_virgin_triggered": self.ct_virgin_triggered,
            "ct_virgin_record": self.ct_virgin_record,
            "ct_mayor_sub": self.ct_mayor_sub,
            "asks": self.asks,
            "thoughts": self.thoughts,
            "events": self.events,
            "world_facts": self.world_facts,
            "agent_facts": self.agent_facts,
            "summary_text": self.summary_text,
            "experience_block": self.experience_block,
            "referee_experience_block": self.referee_experience_block,
            "check_statements": self.check_statements,
            "vote_recaps": self.vote_recaps,
            "graph_nodes": [n.model_dump() for n in self.graph_nodes.values()],
            "graph_edges": [e.model_dump() for e in self.graph_edges.values()],
            "camps": self.camps,
            "camp_events": self.camp_events,
            "action_left": self.action_left,
            "role_script_grants": self.role_script_grants,
            "director_done": self.director_done,
            "director_steps": self.director_steps,
            "director_flags": self.director_flags,
            "director_assets": self.director_assets,
        }

    @classmethod
    def from_dict(cls, data: Dict) -> "WorldState":
        ws = cls()
        for f in ("script_meta", "phase", "round", "characters", "agents", "clues",
                  "public_clues", "global_chat_history", "private_chat",
                  "agent_private_memory", "acts", "player_unlocked_acts", "phase_lines",
                  "endings", "votes", "ballots", "nominees", "vote_targets",
                  "first_nominator", "vote_weights", "ballot_sets", "tie_revote",
                  "chair_id", "reports", "trust_votes", "written_statements",
                  "interrogation", "capture_result", "disqualified", "result", "asks", "thoughts",
                  "floor_of", "kill_attempts", "deaths",
                  "wolf_config", "wolf_nights", "witch_save_used",
                  "witch_poison_used", "wolf_exiled",
                  "guard_target", "last_guard_target", "idiot_revealed",
                  "knight_used", "knight_duel", "wolf_king_shot",
                  "last_vote_ballots", "last_vote_votes",
                  "ct_config", "ct_demon", "ct_nights", "ct_executed",
                  "ct_nominations", "ct_executed_today",
                  "ct_executed_today_cid",
                  "ct_poisoned_tonight", "ct_poisoned_today",
                  "ct_ghost_used", "ct_slayer_used", "ct_slayer_pick",
                  "ct_virgin_triggered", "ct_virgin_record", "ct_mayor_sub",
                  "events", "world_facts",
                  "agent_facts", "summary_text", "check_statements", "experience_block",
                  "referee_experience_block", "vote_recaps",
                  "rules", "role_clues", "dm_released",
                  "clue_holds", "clue_requests", "camps", "camp_events",
                  "action_left", "director_done", "director_steps",
                  "director_flags", "director_assets"):
            if f in data:
                setattr(ws, f, data[f])
        # 老存档回填：没有 ballot_sets 时由扁平字段拼一套真凶票。
        if not data.get("ballot_sets") and (data.get("votes") or data.get("ballots")):
            ws.ballot_sets = {"killer": {
                "votes": dict(data.get("votes") or {}),
                "nominees": list(data.get("nominees") or []),
                "ballots": {n: dict(vs) for n, vs in (data.get("ballots") or {}).items()},
                "targets": list(data.get("vote_targets") or []),
                "first_nominator": data.get("first_nominator") or ""}}
        # 兼容 v1 存档：只有一个 player 背包
        if "bags" in data:
            ws.bags = {k: list(v) for k, v in data["bags"].items()}
        elif "player_bag" in data:
            ws.bags = {"player": list(data["player_bag"])}
        # 角色剧本按轮发放：JSON 会把 int 轮次键变成 str，转回来
        raw = data.get("role_script_grants") or {}
        ws.role_script_grants = {
            cid: {int(r): v for r, v in rounds.items()}
            for cid, rounds in raw.items()
        }
        for n in data.get("graph_nodes") or []:
            node = GraphNode(**n)
            ws.graph_nodes[node.node_id] = node
        for e in data.get("graph_edges") or []:
            edge = GraphEdge(**e)
            ws.graph_edges[(edge.source, edge.target, edge.rel_type)] = edge
        return ws

    # ---------- 图谱 ----------
    def add_graph(self, res: GraphExtractResult) -> Tuple[int, int]:
        n_new = e_new = 0
        for n in res.nodes:
            if n.node_id not in self.graph_nodes:
                self.graph_nodes[n.node_id] = n
                n_new += 1
        for e in res.edges:
            key = (e.source, e.target, e.rel_type)
            if key not in self.graph_edges:
                self.graph_edges[key] = e
                e_new += 1
        return n_new, e_new

    def graph_view(self, agent_id: str, secret_allow: bool = False):
        """角色局部图谱：未公开的线索节点对普通角色隐藏。

        隐藏判定同时看 node_id 和 name：模型抽出来的 node_id 未必等于 c001，
        常见写法是 c_c001，只按 id 匹配会全部漏掉。
        """
        if secret_allow:
            nodes = list(self.graph_nodes.values())
        else:
            # 公开的 + 这个角色自己背包里的，才是"他知道的东西"
            held = set(self.bag_of(agent_id))
            hidden_ids = {
                cid for cid in self.clues
                if cid not in self.public_clues and cid not in held
            }
            hidden_names = {self.clues[cid].get("name") for cid in hidden_ids}
            nodes = [
                n for nid, n in self.graph_nodes.items()
                if nid not in hidden_ids and n.name not in hidden_names
            ]
        alive = {n.node_id for n in nodes}
        edges = [
            e for e in self.graph_edges.values()
            if e.source in alive and e.target in alive
        ]
        return nodes, edges
