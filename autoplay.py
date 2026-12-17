"""全自动对局引擎：所有角色由 AI 扮演，DM 自动推进，跑到投票出结果为止。

和 main.Game 的分工：
    Game    —— 单步动作与消息出口（人机对局用）
    AutoPlay—— 决定"下一步该谁干什么"，串成一条自动流水线

成本上限：每次对局最多 MAX_CALLS 次模型调用，超了就提前收尾，避免跑飞。
"""
import asyncio
import json
import random
import re
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import clocktower
import llm
import werewolf
from agents import STRUCTURED_CHECK_FALLBACK, resolve_candidate_id
from main import Game

MAX_CALLS = 1000

# 私聊阶段用的问题池：不额外调模型，随机取
QUESTIONS = [
    "昨晚那个时间点，你到底在哪？",
    "你和死者最后一次说话是什么时候？",
    "你有没有什么事瞒着大家？",
    "现场那样东西，你怎么解释？",
    "你手上/身上这处痕迹是怎么来的？",
    "如果我说有人看见你进过现场，你怎么说？",
    "你觉得谁最可疑？为什么？",
]

# 角色23杀白天质询用的问题池（剧本杀 QUESTIONS 里有"死者/现场"等词，角色23杀不能用）。
QUESTIONS_WEREWOLF = [
    "昨晚你到底在哪？有人能证明吗？",
    "你为什么一直盯着他不放？",
    "你觉得昨晚死的那个人，角色23为什么选他？",
    "如果你是预言家，昨晚你会验谁？",
    "你刚才那句话，前后是不是矛盾了？",
    "你觉得谁最可疑？为什么？",
    "你昨晚有没有听到什么动静？",
]

QUESTIONS_CLOCKTOWER = [
    "昨晚你到底在哪？有人能证明吗？",
    "你为什么一直盯着他不放？",
    "你觉得昨晚死的那个人，角色21为什么选他？",
    "如果你是占卜师，昨晚你会测哪两个人？",
    "你刚才那句话，前后是不是矛盾了？",
    "你觉得谁最可疑？为什么？",
    "你昨晚有没有听到什么动静？",
]

# 隐藏类目标的文字标记（凶手"不要被人发现…"类目标）。
# 注意"不要被人发现"里含"发现"，分类时须先排除，否则会被误判为"发现真凶"类
# （《示例剧本 D》run3：角色04"不要被人发现你是杀死钱业的凶手"被规则判了"未投中真凶"）。
HIDE_GOAL_MARKERS = ("不要被人发现", "隐瞒", "隐藏")

# 隐藏类目标须是“藏自己”：强信号（不要被人发现 / 隐藏你 / 隐瞒你）直接认；
# 其余含“隐藏/隐瞒”的，先排除调查类开头——“查明/找出/发现/调查……隐藏的秘密/真相”
# 是调查目标，不是隐藏目标（《示例剧本 B》run1：角色05“查明秦沧海临死前隐藏的秘密”
# 曾被隐藏规则误判为通过）。
HIDE_SELF_MARKERS = ("不要被人发现", "隐藏你", "隐瞒你")
INVESTIGATE_PREFIXES = ("查明", "找出", "发现", "调查", "寻找", "揭开", "查清", "弄清", "探明")


def _is_hide_goal(goal):
    """是否属于凶手的隐藏类目标（藏自己），而不是调查类目标。"""
    g = (goal or "").strip()
    if any(m in g for m in HIDE_SELF_MARKERS):
        return True
    if any(g.startswith(p) for p in INVESTIGATE_PREFIXES):
        return False
    return any(h in g for h in HIDE_GOAL_MARKERS)

# ---------- P2 合并实验：首轮回应 + 投票前小结 ----------
# 强制回应/重播，不是再加提示文字（前面已证明光加提示没用）。
# (a) 每轮公聊的首位自由发言者，必须先回应一条他人的核对表态（R1/R3 路线优先，
# R2 死因/毒物优先，档位是毒物名 → 通用死因词 → 路线，命中死因档时要求点名毒物/凶器；
# 首发言人按轮次轮换，不再固定 actors[0]）或一条经验条目：
# 要回应的原话写进他的发言指令里。
# (b) 投票前 DM 重播小结：本局核对里的路线要点 + 死因/毒物要点（去重），
# 再加过往经验里的一两条；既发 dm 记录，也进公开对话让投票者看到。
RESPOND_ROUTE_WORDS = ("消防楼梯", "水管", "正下方", "爬窗", "楼梯", "窗户")
RESPOND_POISON_WORDS = ("太极", "真鸩", "安眠药", "艾司唑仑", "毒", "凶器")
# R2（毒物轮）通用层：核对里没有毒物名时，死因栏本身就是目标——
# 每条核对都有“死因：……”一行，通用词只认死因/药物，不认路线；
# 否则 R2 会静默回落到路线，毒名永远进不了发言（《示例剧本 D》run8 教训：
# “没轮换到”不是“轮换到了但不接”）。
RESPOND_GENERIC_CAUSE_WORDS = ("死因", "药")
# R2 点名要求：回应死因/毒物类表态时，必须点出毒物或凶器的名字；
# 名字只能来自本局核对表态或公开线索（这里不写任何剧本专名）。
RESPOND_NAME_POISON_SUFFIX = (
    "回应时要点出毒物或凶器的名字：核对表态或公开线索里已经提到名字的，"
    "就直接用那个名字；如果还没人提过具体名字，就说出它的通用类型"
    "（毒药或者凶器），并追问到底是哪一种。")
RESPOND_INSTRUCTION = (
    "【必须先回应】{target}刚才核对时说：「{quote}」。"
    "你发言的第一句必须先回应这条：同意还是不同意、它和你知道的线索对不对应，"
    "然后再说你自己的看法。不要跳过回应，不要只说你自己的。")
RESPOND_EXPERIENCE_INSTRUCTION = (
    "【必须先回应】过往经验里有这么一条：「{quote}」。"
    "你发言的第一句必须先回应这条：它和本局你看到的情况对不对应，"
    "然后再说你自己的看法。不要跳过回应，不要只说你自己的。")


def _keywords_for(script_id):
    """本剧本的路线/毒物关键词：有专属配置用配置，否则用通用词。"""
    try:
        import experience as _exp
        cfg = (_exp.KEYWORD_CONFIG or {}).get(script_id or "")
        if cfg:
            return list(cfg.get("route") or []), list(cfg.get("poison") or [])
    except Exception:
        pass
    return list(RESPOND_ROUTE_WORDS), list(RESPOND_POISON_WORDS)


def _pick_check_line(content, keywords):
    """从一条核对表态里挑一行：给了关键词只认含关键词的行；没给关键词取首行。
    “不确定”的行不算（没信息）。没有可用行返回 None。"""
    lines = [ln.strip() for ln in str(content or "").splitlines() if ln.strip()]
    usable = [ln for ln in lines if "不确定" not in ln]
    if not usable:
        return None
    if keywords:
        for ln in usable:
            if any(kw and kw in ln for kw in keywords):
                return ln
        return None
    return usable[0]


def pick_respond_target(speaker_cid, speaker_name, round_checks, experience_block,
                        script_id=None, round_no=None):
    """给首位自由发言者挑一条要回应的内容。

    round_checks: 本轮核发表态 [{speaker, content}]；speaker_name 是发言者显示名。
    轮换优先级：R1/R3 路线优先；R2 死因/毒物优先，档位是毒物名 → 通用死因词
    （死因/药）→ 路线 → 任意（run_ju8 的教训：核对里没有毒物名时旧代码静默
    回落到路线，毒名永远进不了发言）；R2 命中毒物/通用死因档时，指令追加点名
    要求（名字只能来自本局核对或公开线索）。round_no 为空时保持旧行为（路线优先）。
    每档内部：他人含关键词的表态 > 他人任意表态 > 经验条目。
    返回 (instruction, info)；没得可回应返回 (None, None)。
    info: {"target": 目标说话人或"过往经验", "quote": 引用原话,
           "kind": "check"|"experience", "tier": "poison"|"cause"|"route"|"any"}。
    """
    route_words, poison_words = _keywords_for(script_id)
    others = [c for c in (round_checks or [])
              if (c or {}).get("speaker") != speaker_name and (c or {}).get("content")]
    if round_no == 2:
        # R2（毒物轮）档位：毒物名 → 通用死因词 → 路线 → 任意 → 经验。
        # 通用层是关键：核对里没有毒物名时，死因栏本身就是目标，不能静默回落到路线。
        tiers = (("poison", poison_words), ("cause", RESPOND_GENERIC_CAUSE_WORDS),
                 ("route", route_words), ("any", None))
    else:
        tiers = (("route", route_words), ("poison", poison_words), ("any", None))
    for tier, words in tiers:
        for c in others:
            line = _pick_check_line(c.get("content", ""), words)
            if line:
                target = c.get("speaker") or ""
                ins = RESPOND_INSTRUCTION.format(target=target, quote=line)
                if round_no == 2 and tier in ("poison", "cause"):
                    # 点名毒物：名字只能来自本局核对/公开线索，这里不写任何剧本专名
                    ins += RESPOND_NAME_POISON_SUFFIX
                return (ins, {"target": target, "quote": line, "kind": "check",
                              "tier": tier})
    for ln in str(experience_block or "").splitlines():
        ln = ln.strip()
        if ln.startswith("- "):
            text = ln[2:].strip()
            if text:
                return (RESPOND_EXPERIENCE_INSTRUCTION.format(quote=text),
                        {"target": "过往经验", "quote": text, "kind": "experience"})
    return None, None


def build_vote_recap(ws, script_id=None):
    """投票前 DM 小结：本局核对里的路线要点 + 死因/毒物要点（去重），
    再加过往经验里的一两条。纯函数，不改 ws；没内容返回 ""。"""
    checks = list(getattr(ws, "check_statements", []) or [])
    route_words, poison_words = _keywords_for(script_id)

    def _classify(ln):
        if ln.startswith("路线："):
            return "route"
        if ln.startswith("死因："):
            return "cause"
        if any(k in ln for k in route_words):
            return "route"
        if any(k in ln for k in poison_words):
            return "cause"
        return None

    route_pts, cause_pts = [], []
    seen = set()

    def _add(bucket, line):
        key = re.sub(r"\s+", "", line or "")
        if not line or key in seen or "不确定" in line:
            return
        seen.add(key)
        bucket.append(line)

    # 先收含关键词的行（最相关），再收其余的路线/死因行（去重后补齐）
    for content in (c.get("content", "") for c in checks):
        for ln in str(content or "").splitlines():
            ln = ln.strip()
            kind = _classify(ln)
            if kind == "route" and any(k in ln for k in route_words):
                _add(route_pts, ln)
            elif kind == "cause" and any(k in ln for k in poison_words):
                _add(cause_pts, ln)
    for content in (c.get("content", "") for c in checks):
        for ln in str(content or "").splitlines():
            ln = ln.strip()
            kind = _classify(ln)
            if kind == "route":
                _add(route_pts, ln)
            elif kind == "cause":
                _add(cause_pts, ln)
    route_pts = route_pts[:4]
    cause_pts = cause_pts[:4]
    exp_lines = []
    for ln in str(getattr(ws, "experience_block", "") or "").splitlines():
        ln = ln.strip()
        if ln.startswith("- ") and len(exp_lines) < 2:
            exp_lines.append(ln[2:].strip())
    if not route_pts and not cause_pts and not exp_lines:
        return ""
    parts = ["🎬【DM·投票前小结】投票之前，先把本局核对过的要点对一遍："]
    if route_pts:
        parts.append("路线要点：")
        parts += [f"- {p}" for p in route_pts]
    if cause_pts:
        parts.append("死因/毒物要点：")
        parts += [f"- {p}" for p in cause_pts]
    if exp_lines:
        parts.append("过往经验提醒：")
        parts += [f"- {p}" for p in exp_lines]
    parts.append("上面都是本局大家核对过的内容，投票前先对一遍路线和时间，再投出你的一票。")
    return "\n".join(parts)



def write_whisper_stats(stats_dir, room_id: str, summary: Dict) -> Optional[Path]:
    """把本局私聊称呼错位计数写进 saves/{room}_stats.json（A3 计数持久化）。

    只写私聊计数：提问/回复终态数（whisper_asks / whisper_ask_mismatch /
    whisper_replies / whisper_mismatch）+ 三个重问计数（mismatch_detected /
    reask_done / reask_still_mismatch）+ 改投数（ask_retargeted）。不依赖
    R4 教训：回复错位为 0 的局也会写，局后无需翻教训就能查到。写失败只
    返回 None，不抛异常、不影响结算。
    summary 里带 model_usage / cost_estimate 时一并持久化（token 看板用）。
    """
    if not room_id:
        return None
    try:
        stats = {
            "room": room_id,
            "script_id": summary.get("script_id") or "",
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "ending_key": summary.get("ending_key") or "",
            "whisper_asks": int(summary.get("whisper_asks") or 0),
            "whisper_ask_mismatch": int(summary.get("whisper_ask_mismatch") or 0),
            "whisper_replies": int(summary.get("whisper_replies") or 0),
            "whisper_mismatch": int(summary.get("whisper_mismatch") or 0),
            "mismatch_detected": int(summary.get("mismatch_detected") or 0),
            "reask_done": int(summary.get("reask_done") or 0),
            "reask_still_mismatch": int(summary.get("reask_still_mismatch") or 0),
            "ask_retargeted": int(summary.get("ask_retargeted") or 0),
        }
        if summary.get("model_usage") is not None:
            stats["model_usage"] = summary["model_usage"]
        if summary.get("cost_estimate") is not None:
            stats["cost_estimate"] = summary["cost_estimate"]
        d = Path(stats_dir)
        d.mkdir(parents=True, exist_ok=True)
        out = d / f"{room_id}_stats.json"
        out.write_text(json.dumps(stats, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        return out
    except Exception:
        return None


def write_usage_stats(stats_dir, room_id: str, usage: Dict,
                      cost_estimate: Optional[Dict] = None,
                      script_id: str = "") -> Optional[Path]:
    """只更新 saves/{room}_stats.json 里的用量 + 费用（阶段边界落盘用）。

    读已有文件、保留其它字段（私聊计数、结局等只在 _finish 写全）；
    没有文件时建一个最小的。写失败只返回 None，不抛异常、不影响对局。
    """
    if not room_id:
        return None
    try:
        d = Path(stats_dir)
        d.mkdir(parents=True, exist_ok=True)
        out = d / f"{room_id}_stats.json"
        try:
            stats = json.loads(out.read_text(encoding="utf-8"))
            if not isinstance(stats, dict):
                stats = {}
        except Exception:
            stats = {}
        stats["room"] = room_id
        if script_id:
            stats.setdefault("script_id", script_id)
        stats["ts"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        stats["model_usage"] = usage
        if cost_estimate is not None:
            stats["cost_estimate"] = cost_estimate
        out.write_text(json.dumps(stats, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        return out
    except Exception:
        return None


def _vote_target_set(vote_target) -> set:
    """vote_target 归一化为集合：兼容旧调用传单个 id 与新调用传赞成集合。"""
    if not vote_target:
        return set()
    if isinstance(vote_target, (list, tuple, set)):
        return {t for t in vote_target if t}
    return {vote_target}


class AutoPlay:
    def __init__(self, game: Game, rounds: int = 2,
                 do_private: bool = True, do_ask: bool = True, do_graph: bool = True,
                 delay: float = 0.0, max_calls: int = MAX_CALLS,
                 chat_rounds: int = 2, search_times: int = 3,
                 private_time_limit: float = 120.0, ask_times: int = 2,
                 round_time_limit: float = 180.0, director=None,
                 script_id: Optional[str] = None, room_id: Optional[str] = None,
                 experience_path=None, referee_experience_path=None,
                 whisper_stats_dir=None, on_snapshot=None):
        self.game = game
        self.ws = game.ws
        self.rounds = max(1, rounds)
        # 已决策过的 (holder, clue_id) -> bool：同一条线索只决策一次，
        # 断点续跑重放发放步骤时不再重新决策（也不重新广播）。
        self._publish_decisions = {}
        self.do_private = do_private
        self.do_ask = do_ask
        self.do_graph = do_graph
        # 角色23杀/血染钟楼：没有线索/路线那套，图谱抽取跳过（省调用）。
        if (self.ws.script_meta or {}).get("game_type") in ("werewolf", "clocktower"):
            self.do_graph = False
        self.delay = delay
        self.max_calls = max_calls
        # 调用预算：按房间隔离（contextvar 记本局用量）+ 投票/汇报预留。
        # USAGE 是进程级全局，多房并发会互相污染（zero_vote 根因）；快照
        # 基数也不够——后建的房间会把先建房间的调用算进自己。run() 把本字典
        # 装进任务上下文，llm._record_usage 每次调用都计入它；_budget_ok
        # 一律按本局用量对照 max_calls。预留保证投票与汇报一定有模型调用：
        # vote_reserve 覆盖提名 N + 表决最坏 N*(N-1) + 汇报 N + 复盘；
        # report_reserve 只覆盖汇报 + 复盘。续跑是新实例，计数从 0 起
        # （续跑重获一份预算——已知局限）。
        self._room_usage: Dict[str, int] = {"calls": 0}
        # 已落盘用量水位：normalize 后的累计用量快照（_flush_usage 更新）。
        # 续跑是新实例，计数器从 0 起，水位从 None 起——差值即本段增量。
        self._usage_flushed: Optional[Dict] = None
        _n = max(1, len(self.ws.agents))
        self._report_reserve = _n + 2
        self._vote_reserve = min(100, _n * _n + _n + 2)
        # 每轮互动密度：更多公聊轮次 / 搜证 / 私聊时长 / 质询，避免每轮太单薄
        # 0 = 该环节关闭（模块化调度要求"关掉真的不执行"，不能悄悄变 1）
        self.chat_rounds = max(0, chat_rounds)
        self.search_times = max(0, search_times)
        # 私聊按时间跑（秒），默认 120；<=0 = 跳过私聊阶段。
        # 有自己独立的 deadline，不复用本轮时钟（公聊跑完 240 秒后本轮时钟
        # 通常已到时，再用它私聊会立刻结束）。
        self.private_time_limit = float(private_time_limit) if private_time_limit else 0.0
        self.ask_times = max(0, ask_times)
        # 每轮私聊统计（实例内存，不进 WorldState 序列化；快照只在阶段边界落，
        # 崩在私聊中途按既有语义整段重放、私聊时钟重开）：
        # [{"round", "exchanges", "participants", "pairs", "seconds"}]
        self.private_stats: List[Dict] = []
        # 每轮对话时间上限（秒）：超时立即收尾该轮（本轮投票就进入投票，
        # 否则进入下一轮）。0 或负数 = 不限时。
        self.round_time_limit = float(round_time_limit) if round_time_limit else 0.0
        self._round_started = 0.0
        self._timeout_warned_round = 0  # 本轮超时提示只发一次
        self.stop_flag = False
        # token 预算提示只出一次（软路径：提示后继续跑，不停止）
        self._budget_warned = False
        # 裁判编排器：给了就由它按流程数据库执行 DM 行为（发言/发线索/物料）
        self.director = director
        # 跨局经验：剧本 id / 房间号（局后提炼用）；没给则不读写经验库
        self.script_id = script_id
        self.room_id = room_id
        self.experience_path = experience_path
        self.referee_experience_path = referee_experience_path
        # A3 计数持久化写盘位置（None = 项目 saves/；测试可指向临时目录）。
        self.whisper_stats_dir = whisper_stats_dir
        # 出错计数（只读仪表盘，不参与任何判定逻辑；局后 _record_experience
        # 合并进提炼摘要。ws 里没有这些字段——投票兜底/公开决策不可用/
        # 路线提示次数只存在于记录流里，靠这里在事件发生时数下来）：
        # fallback_votes（投票兜底张数）、publish_unavailable（公开决策
        # 不可用条数）、route_hints_shown（通用路线提示发出次数）。
        # 私聊称呼错位 A2（_private_chat）：mismatch_detected（检测到错位
        # 次数，提问+回复两侧合计）、reask_done（重问产出可用结果的次数）、
        # reask_still_mismatch（重问结果仍错位的次数）。漏斗关系：
        # detected N → reask_done M（M≤N；N-M 是重问没产出可用结果——模型
        # 失败/换了目标/内容为空，原内容保留）→ still K（K≤M；M-K 是重问
        # 修好的条数）。
        # A3 提问侧改投 ask_retargeted（重问仍错位时把目标改成正文实际称呼
        # 的人、正文不动的次数；终态提问错位数见摘要 whisper_ask_mismatch）。
        self._mistake_stats = {"fallback_votes": 0, "publish_unavailable": 0,
                               "route_hints_shown": 0,
                               "mismatch_detected": 0, "reask_done": 0,
                               "reask_still_mismatch": 0, "ask_retargeted": 0}
        # 自动快照回调（Room 在 start_auto 时把自己的快照方法绑进来）：
        # 没有回调或没有 room_id 时不快照，命令行用法不受影响。
        self.on_snapshot = on_snapshot
        # P2 合并实验：每轮首位自由发言者的回应目标（供验证与复盘）
        self.respond_targets: List[Dict] = []

    # ---------- 基础 ----------
    @property
    def actors(self) -> List[str]:
        return list(self.ws.agents)

    def _is_werewolf(self) -> bool:
        """本局是不是角色23杀。"""
        return self.ws.is_werewolf()

    def _alive_actors(self) -> List[str]:
        """角色23杀用存活者；剧本杀返回全部（骰子杀人里死者仍可被提名投票，D12）。"""
        if self._is_werewolf():
            return self.ws.alive_ids()
        return self.actors

    def _role_alive(self, role: str) -> Optional[str]:
        """角色23杀：某个身份还活着的角色 id（没有或已死返回 None）。"""
        roles = (self.ws.wolf_config or {}).get("roles") or {}
        for cid in self.ws.alive_ids():
            if roles.get(cid) == role:
                return cid
        return None

    def _name(self, cid: str) -> str:
        return self.ws.agents.get(cid, {}).get("name", cid)

    def _who(self, cid: str, role: str) -> str:
        """名字 + 角色标签：名字本身就是角色名时不重复写。
        角色23杀里角色名即人名（如骑士的名字就是“骑士”），写成
        “骑士（骑士）”是重复；名字不同时保留标签，如“角色231号（狼王）”。"""
        name = self._name(cid)
        return name if name == role else f"{name}（{role}）"

    def _safe_camp(self, cid: str) -> str:
        try:
            return self.ws.camp_of(cid)
        except Exception:
            return "human"

    def _budget_ok(self, reserve: Optional[int] = None) -> bool:
        """本局预算是否还够：按本局用量（contextvar 记的 room_usage）对照 max_calls，
        与其他并发房间互不干扰。

        reserve：要预留的调用次数（默认 _vote_reserve，即投票+汇报所需；
        投票阶段传 _report_reserve，汇报阶段传 0）。预留耗尽时提前收尾，
        但投票与汇报本身一定能拿到模型调用——0 票的根因就是这里
        曾经只看全局累计、投票阶段直接 return。
        直接调 _vote/_report 等（不在 run() 里）时本局用量为 0，不拦截。
        """
        if reserve is None:
            reserve = self._vote_reserve
        used = self._room_usage["calls"]
        if used >= self.max_calls - reserve:
            dest = "提前进入投票" if self._should_vote(self.ws.round) else "提前进入下一轮"
            if reserve:
                self.game.out(
                    f"⚠️ 调用预算仅剩投票预留 {reserve} 次，{dest}", "warn")
            else:
                self.game.out(f"⚠️ 已达调用上限 {self.max_calls} 次，{dest}", "warn")
            return False
        # token 预算是软上限：首次超限只提示一次（之后作答自动降级为 flash），继续跑
        if llm.BUDGET.exceeded() and not self._budget_warned:
            self._budget_warned = True
            self.game.out("⚠️ 已达 token 预算，之后作答自动降级为 flash", "warn")
        return True

    def _start_round_clock(self) -> None:
        """每轮开始时调一次，记录该轮对话的起点。"""
        self._round_started = time.monotonic()
        self._timeout_warned_round = 0

    def _round_time_up(self) -> bool:
        """本轮对话是否已到时间上限（秒）。0=不限时。"""
        if self.round_time_limit <= 0:
            return False
        return (time.monotonic() - self._round_started) >= self.round_time_limit

    def _can_continue(self) -> bool:
        """是否还能继续本轮的发言/质询/私聊（预算 + 时间 + 外部停止）。"""
        if self.stop_flag:
            return False
        if not self._budget_ok():
            return False
        if self._round_time_up():
            if self._timeout_warned_round != self.ws.round:
                self._timeout_warned_round = self.ws.round
                dest = "进入投票" if self._should_vote(self.ws.round) else "进入下一轮"
                self.game.out(
                    f"⏱️ 本轮对话已达 {int(self.round_time_limit)} 秒上限，提前收尾{dest}",
                    "warn")
            return False
        return True

    async def _pause(self) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)

    def _should_vote(self, round_no: int) -> bool:
        """本轮是否投票：有裁判就按数据库/模块，没有就每轮都投（旧行为）。"""
        if self.director is None:
            return True
        try:
            return bool(self.director.vote_enabled(round_no, self.rounds))
        except Exception:
            return True

    # ---------- 自动快照 / 断点续跑 ----------
    def _usage_delta(self):
        """返回 (当前累计用量, 自上次落盘以来的增量)。"""
        cur = llm.normalize_usage(self._room_usage)
        if self._usage_flushed:
            return cur, llm.diff_usage(cur, self._usage_flushed)
        return cur, cur

    def _usage_total(self) -> Dict:
        """本局至今的全部用量 = stats 文件里的已落盘段 + 本实例未落盘的增量。"""
        import usage_report as _ureport
        _cur, delta = self._usage_delta()
        prev = None
        if self.room_id:
            prev = _ureport.read_stats_usage(
                self.whisper_stats_dir
                or Path(__file__).resolve().parent / "saves",
                self.room_id)
        if prev and delta.get("calls"):
            return llm.merge_usage(prev, delta)
        return prev or _cur

    def _flush_usage(self) -> None:
        """把本实例自上次落盘以来的新增用量并进 stats 文件（分段累加，不重复计）。

        供 _snapshot 在阶段边界调用：进程被换 cell 杀掉时，已打完的段用量
        已落盘，续跑实例从 stats 里读回上一段，再接着计。失败只打警告，
        不影响对局。"""
        if not self.room_id:
            return
        try:
            import pricing as _pricing
            import usage_report as _ureport
            cur, delta = self._usage_delta()
            if not delta.get("calls"):
                return
            d = self.whisper_stats_dir \
                or Path(__file__).resolve().parent / "saves"
            prev = _ureport.read_stats_usage(d, self.room_id)
            merged = llm.merge_usage(prev, delta) if prev else delta
            write_usage_stats(d, self.room_id, merged,
                              _pricing.estimate_cost(merged),
                              script_id=self.script_id or "")
            self._usage_flushed = cur
        except Exception as e:
            print(f"  ⚠️ 用量落盘失败：{type(e).__name__}: {e}")

    def _snapshot(self) -> None:
        """调一次 on_snapshot，并把本段新增用量落盘进 stats（断点续跑不丢数）。
        两步各自失败只打印警告，绝不能把对局搞崩。"""
        cb = getattr(self, "on_snapshot", None)
        if cb is not None and self.room_id:
            try:
                cb()
            except Exception as e:
                print(f"  ⚠️ 自动快照失败：{type(e).__name__}: {e}")
        self._flush_usage()

    @staticmethod
    def resume_start(ws, rounds):
        """算续跑起点：(轮次, 阶段)；不用续跑返回 None。

        续跑语义（写死）：**从快照记录的最后一个已完成阶段的下一个阶段开始；
        若快照停在 vote 完成，则从下一轮 search 开始（末轮 vote 完成后进
        report 汇报阶段）；若 ws.result 已有 ending_key，本局已结束，
        不续跑。**快照只在阶段边界落（见 run），所以 ws.phase 就是
        刚完成的那个阶段。
        返回的阶段一定是 search / public_chat / private_chat / vote /
        report / end 其中之一；"end" 表示只剩结算（末轮 report 已完成，
        result 还没写）。
        """
        if (getattr(ws, "result", None) or {}).get("ending_key"):
            return None
        phase = getattr(ws, "phase", None)
        try:
            r = int(getattr(ws, "round", 1) or 1)
        except (TypeError, ValueError):
            r = 1
        _wolf = (getattr(ws, "script_meta", None) or {}).get("game_type") == "werewolf"
        _ct = (getattr(ws, "script_meta", None) or {}).get("game_type") == "clocktower"
        if phase == "read":
            return (r, "night") if (_wolf or _ct) else (r, "search")
        if phase == "night":
            return (r, "public_chat")
        if phase == "search":
            return (r, "public_chat")
        if phase == "public_chat":
            return (r, "private_chat")
        if phase == "private_chat":
            return (r, "nominate") if _ct else (r, "vote")
        if phase == "nominate":
            if r >= int(rounds):
                return (r, "report")
            return (r + 1, "night")
        if phase == "vote":
            if r >= int(rounds):
                return (r, "report")
            return (r + 1, "night") if _wolf else (r + 1, "search")
        if phase == "report":
            return (r, "end")
        if phase == "end":
            return (r, "end")
        return None

    async def _finish(self) -> Dict:
        """结算收尾：recap 写 result → 目标复盘 → 经验沉淀 → 快照。"""
        ws = self.ws
        ws.phase = "end"
        if self._is_clocktower():
            # 血染钟楼：result 已在胜负判定处写好（夜里/处决后）；轮次打满
            # 仍无胜负时按人数判坏人胜。复盘走血染钟楼模板，不走剧本杀 reveal。
            if not (ws.result or {}).get("ending_key"):
                ws.clocktower_result(ws.clocktower_winner() or "evil")
            self.game.out(self.game.dm.clocktower_recap(), "ending",
                          ending_key=(self.ws.result or {}).get("ending_key"))
            await self._review_goals()
            self._record_experience()
            self._snapshot()
            return ws.result or {}
        if self._is_werewolf():
            # 角色23杀：result 已在胜负判定处写好（夜里/放逐后）；轮次打满
            # 仍无胜负时按人数判好人胜。复盘走角色23杀模板，不走剧本杀 reveal。
            if not (ws.result or {}).get("ending_key"):
                ws.werewolf_result(ws.werewolf_winner() or "good")
            self.game.out(self.game.dm.werewolf_recap(), "ending",
                          ending_key=(self.ws.result or {}).get("ending_key"))
            await self._review_goals()
            self._record_experience()
            self._snapshot()
            return ws.result or {}
        # 局骰子杀人：先显式 reveal() 算出 result，再把已结算的 kills 与
        # dice_outcome 并入（recap() 内部调 reveal()，缓存已含 kills，
        # 复盘文本里能看到杀人结果）。
        if (self.ws.kill_attempts or []) and (self.ws.script_meta or {}).get("dice_kill"):
            ws.reveal()
            if ws.result is not None:
                ws.result["kills"] = self._settled_kills()
                ws.result["dice_outcome"] = self._dice_outcome()
        # recap() 内部调 reveal()，结算后 ws.result 里有 ending_key；直接带上，
        # 记录器不用再靠文本"墙内沉冤"兜底识别结局。
        self.game.out(self.game.dm.recap(), "ending",
                      ending_key=(self.ws.result or {}).get("ending_key"))
        await self._review_goals()
        self._record_experience()
        self._snapshot()
        return ws.result or {}

    def _enter(self, phase: str) -> None:
        self.ws.phase = phase
        self.game.out(f"✅ 阶段：{phase}（第 {self.ws.round} 轮）", "system",
                      phase=phase, round=self.ws.round)
        line = self.game.dm.phase_line()
        if line:
            self.game.out(line, "dm")
        if phase == "public_chat" and self.ws.round == self.rounds:
            # 引擎层通用提醒：终轮公聊就把进出路线对一遍，不要等到投票才想
            # （投票时提醒已太晚：《示例剧本 D》run3 里票其实已经定好了）。
            # vote_hint 开关关了时 route_hint() 返回 ""，不发。
            _hint = self.game.dm.route_hint()
            if _hint:
                self._mistake_stats["route_hints_shown"] += 1
                self.game.out(_hint, "dm")
        if phase == "vote":
            # 引擎层通用提醒：投票前把进出路线对一遍（与剧本无关）
            # vote_hint 开关关了时 vote_hint() 返回 ""，不发。
            _hint = self.game.dm.vote_hint()
            if _hint:
                self._mistake_stats["route_hints_shown"] += 1
                self.game.out(_hint, "dm")
            # P2 合并实验：投票前 DM 重播小结（本局核对要点 + 过往经验）。
            # 既发 dm 记录（观众可见），也进公开对话（投票者投票时能看到）；
            # 不是再加一段提示文字。没内容时不发。角色23杀没有核对/路线，跳过。
            recap = "" if self._is_werewolf() else build_vote_recap(self.ws, self.script_id)
            if recap:
                buf = getattr(self.ws, "vote_recaps", None)
                if buf is None:
                    buf = self.ws.vote_recaps = []
                # 同一轮只发一次：recap 由本轮核对 + 经验块确定性生成，
                # 内容已在 vote_recaps 里（已持久化）就说明本轮发过，跳过。
                if recap not in buf:
                    buf.append(recap)
                    self.ws.say("DM", recap)
                    self.game.out(recap, "dm")
        self.game.enforce_clues()
        if not self.director:
            self.game.dm_dispatch()     # 数据库模式下由裁判 dm_steps 负责发线索
        self.game.push_acts()

    # ---------- 主流程 ----------
    # 快照点（只在阶段边界，不在发言中途）：read 之后；每轮 search /
    # public_chat / private_chat（含 _flush_camps 后）/ 投票块结束各一次；
    # run() 末尾（_record_experience 之后）一次。快照时 ws.phase 就是
    # 刚完成的阶段，续跑起点靠 resume_start() 从它算出来。
    # 续跑的轮内时钟：每轮开始 _start_round_clock 重置，续跑的轮拿一个
    # 全新的 round_time_limit（语义如此，不修）。
    async def run(self, resume: bool = False) -> Dict:
        """入口：本局的模型调用记进 self._room_usage（contextvar，任务内有效），
        预算按本局用量算，与其他并发房间互不干扰。"""
        with llm.room_usage(self._room_usage):
            return await self._run_inner(resume=resume)

    async def _run_inner(self, resume: bool = False) -> Dict:
        ws = self.ws
        if self._is_clocktower():
            return await self._run_clocktower(resume=resume)
        if self._is_werewolf():
            return await self._run_werewolf(resume=resume)
        if resume:
            # 续跑语义：从快照记录的最后一个已完成阶段的下一个阶段开始；
            # 若快照停在 vote 完成，则从下一轮 search 开始；若 ws.result
            # 已有 ending_key，本局已结束，不续跑。
            plan = self.resume_start(ws, self.rounds)
            if plan is None:
                return ws.result or {}
            start_round, start_phase = plan
            # 续跑起点是 report：轮次已跑完，跳过轮次循环直接进汇报块。
            skip_loop = (start_phase == "report")
            label = {"read": "读本", "search": "搜证", "public_chat": "公聊",
                     "private_chat": "私聊", "vote": "投票",
                     "report": "汇报", "end": "结算"}.get(start_phase, start_phase)
            # 续跑横幅：一次续跑只发一条，进 log（落盘）也进 WS 实时流；
            # hello 重发历史时只是重放这条记录，不会重复触发。
            self.game.out(
                f"🔄 断点续跑：从第 {start_round} 轮{label}阶段继续",
                "system", auto=True, resumed=True,
                resume_round=start_round, resume_phase=start_phase)
            if start_phase == "end":
                return await self._finish()
            # 续跑跳过开场系统消息和 _load_experience 的重复播报：
            # experience_block 已在 ws 里（随快照恢复），直接沿用；
            # _load_experience 末尾那条"已载入过往经验"系统消息也不重发。
        else:
            killers = ws.killer_ids()
            _priv = (f"私聊每轮 {int(self.private_time_limit)} 秒" if self.private_time_limit > 0
                     else "不私聊")
            self.game.out(
                f"🤖 自动对局开始：{len(self.actors)} 个角色全由 AI 扮演，共 {self.rounds} 轮；"
                f"每轮公聊 {self.chat_rounds} 轮、每人搜证 {self.search_times} 次、"
                f"{_priv}、质询 {self.ask_times} 次；"
                f"每轮对话上限 {int(self.round_time_limit)} 秒。",
                "system", auto=True)
            self.game.out(f"（本局有 {len(killers)} 名凶手，注意是合谋还是各自为战）", "system")

            self._load_experience()
            self._enter("read")
            await self._director_phase("read")
            self._snapshot()
            await self._pause()
            start_round, start_phase = 1, "search"
            skip_loop = False

        # 每轮的四个阶段按固定顺序走；续跑的第一轮只走起点之后的阶段，
        # 后面的轮次全量走（todo 按 start_phase 切片）。
        _ORDER = ("search", "public_chat", "private_chat", "vote")
        for r in range(start_round, self.rounds + 1):
            if skip_loop:
                break
            ws.round = r
            ws.reset_actions()   # 手册：行动力每轮重置（剧本开了 action_points 才生效）
            self._start_round_clock()
            if self.stop_flag:
                break
            todo = [ph for ph in _ORDER
                    if r != start_round or _ORDER.index(ph) >= _ORDER.index(start_phase)]

            # 局骰子杀人：R1 单独告诉每位玩家可以杀人及规则（私下，不进公聊；
            # 不提骰子、不提哪些是凶器——手册要求骰子细则只在行凶时才说）。
            # 幂等：每人只发一次（续跑重进 R1 时已发过的跳过）。
            if (r == 1 and (self.ws.script_meta or {}).get("dice_kill")):
                for cid in self.actors:
                    mem = self.ws.agent_private_memory.get(cid, []) or []
                    if any("可以杀人" in (m.get("content") or "") for m in mem):
                        continue
                    self.ws.agent_private_memory.setdefault(cid, []).append(
                        {"role": "user",
                         "content": "（主持人私下告诉你）从第二轮搜证起，持有凶器的人"
                                    "与目标同处一层楼、且该层恰好只有你们两个人时，"
                                    "可以动手杀人。别人问起能不能杀人，请回答：我不知道。"})

            if "search" in todo:
                self._enter("search")
                before = self._bag_snapshot()
                await self._director_phase("search")
                dealt = self._new_clues(before)
                await self._do_search()
                before = self._bag_snapshot()
                self._request_clues()
                dealt += self._new_clues(before)
                await self._publish_batch(dealt)
                self._snapshot()
                await self._pause()

            # 局骰子杀人：R2/R3 搜证后、公聊前（行凶发生在搜证中）。
            # 只在本轮跑过搜证时触发（续跑从 vote 起点进时不重复企图）。
            if ("search" in todo and r >= 2
                    and (self.ws.script_meta or {}).get("dice_kill")
                    and not self.stop_flag):
                await self._kill_phase()

            # 公聊/私聊受时间上限约束：超时就跳过对话阶段，直接进入投票收尾
            if "public_chat" in todo:
                if self._can_continue():
                    self._enter("public_chat")
                    await self._director_phase("public_chat")
                    await self._public_chat()
                    self._snapshot()
                    await self._pause()
                else:
                    dest = "直接投票" if self._should_vote(r) else "进入下一轮"
                    self.game.out(f"⏱️ 第 {r} 轮对话超时，跳过公聊{dest}", "warn")

            # 示例剧本 C自爆检出：每轮公聊后跑一次（自爆可能发生在任何一轮）。
            if self.ws.rules.get("use_camp"):
                self._check_self_reveal()

            if "private_chat" in todo:
                # 私聊有自己独立的时钟：不走 _can_continue（本轮时钟公聊跑完
                # 通常已到时，再用它会直接跳过私聊）。只受预算与外部停止约束。
                if self.do_private and not self.stop_flag and self._budget_ok():
                    self._enter("private_chat")
                    await self._director_phase("private_chat")
                    await self._private_chat()
                    await self._pause()

            # 阵营转换播报：续跑从 vote 起点进时也先跑一次——
            # 快照若停在 private_chat 结束、_flush_camps 之前，
            # camp_events 已持久化，这里补播，不会丢那条播报。
            self._flush_camps()
            if "private_chat" in todo:
                self._snapshot()

            # 投票模块：不是每轮都投（手册里有些轮次不投票）；
            # 最后一轮默认强制投票，否则整局没有结算。
            if "vote" in todo:
                if self._should_vote(r):
                    if (r == self.rounds
                            and self.ws.rules.get("written_statement")
                            and not self.stop_flag):
                        await self._written_statements()
                    # 青龙山抓疯子：终轮私聊后、投票前一次全组抓捕判定，
                    # 结果单独记录，不碰投票结局。
                    if (r == self.rounds
                            and (self.ws.script_meta or {}).get("capture")
                            and not self.stop_flag):
                        await self._capture_madman()
                    self._enter("vote")
                    await self._director_phase("vote")
                    await self._vote()
                else:
                    self.game.out(f"🗳️ 第 {r} 轮按剧本设置不投票，进入下一轮", "system")

            # 东方之星号 R1 信任/怀疑票：R1 末尾（私聊后），不进 vote 阶段。
            if (r == 1 and self.ws.rules.get("trust_vote")
                    and not self._should_vote(1) and not self.stop_flag):
                await self._trust_vote()

            if r < self.rounds and not self.stop_flag:
                ws.votes.clear()
                ws.ballots.clear()
                ws.nominees.clear()
                ws.ballot_sets.clear()
                ws.tie_revote.clear()
                if self._should_vote(r):
                    self.game.out("⏳ 票型未定，进入下一轮，重新投票", "system")
                await self._pause()
            if "vote" in todo:
                self._snapshot()

        # 末轮投票后、结算前：每位玩家向 DM 汇报调查结果（新阶段 report）。
        # 续跑起点是 report 时同样走这里（幂等：已有汇报的玩家跳过）。
        # 末轮不投票的局没有投票结果可汇报，直接结算。
        if not self.stop_flag and self._should_vote(self.rounds):
            # 局骰子杀人延迟结算：投票后、汇报前（“指认完凶手后再结算”）。
            if (self.ws.script_meta or {}).get("dice_kill"):
                await self._settle_kills()
            self._enter("report")
            await self._director_phase("report")
            await self._report()
            self._snapshot()
            await self._pause()

        return await self._finish()

    # ---------- 角色23杀主流程 ----------

    async def _run_werewolf(self, resume: bool = False) -> Dict:
        """角色23杀主流程：夜晚 → 公聊 → 投票，循环到分出胜负为止。

        rounds 是安全上限（YAML 里 10 轮）；一般 9 人局 4~5 轮打完。
        没有搜证、私聊、结构化核对；每轮夜里或放逐后各判一次胜负。
        """
        ws = self.ws
        if not ws.wolf_config:
            ws.wolf_config = (ws.script_meta or {}).get("werewolf_config") or {}
        if not (ws.wolf_config or {}).get("roles"):
            # 老房间/老存档的 wolf_config 可能没有 roles：从剧本 meta 里补
            ws.wolf_config = dict(ws.wolf_config or {})
            ws.wolf_config["roles"] = (
                (ws.script_meta or {}).get("werewolf_config") or {}).get("roles") or {}
        if resume:
            plan = self.resume_start(ws, self.rounds)
            if plan is None:
                return ws.result or {}
            start_round, start_phase = plan
            skip_loop = (start_phase == "report")
            label = {"read": "读本", "night": "夜晚", "public_chat": "公聊",
                     "vote": "投票", "report": "汇报", "end": "结算"}.get(
                         start_phase, start_phase)
            self.game.out(
                f"🔄 断点续跑：从第 {start_round} 轮{label}阶段继续",
                "system", auto=True, resumed=True,
                resume_round=start_round, resume_phase=start_phase)
            if start_phase == "end":
                return await self._finish()
        else:
            cfg = ws.wolf_config or {}
            self.game.out(
                f"🤖 角色23杀开始：{len(self.actors)} 名玩家全由 AI 扮演，"
                f"{cfg.get('wolves', '?')} 狼 / {cfg.get('villagers', '?')} 平民；"
                f"每轮夜晚 → 公聊 {self.chat_rounds} 轮 → 投票；"
                f"每轮对话上限 {int(self.round_time_limit)} 秒。",
                "system", auto=True)
            self._load_experience()
            self._enter("read")
            await self._director_phase("read")
            self._snapshot()
            await self._pause()
            start_round, start_phase = 1, "night"
            skip_loop = False

        _ORDER = ("night", "public_chat", "vote")
        for r in range(start_round, self.rounds + 1):
            if skip_loop:
                break
            ws.round = r
            self._start_round_clock()
            if self.stop_flag:
                break
            todo = [ph for ph in _ORDER
                    if r != start_round or _ORDER.index(ph) >= _ORDER.index(start_phase)]

            if "night" in todo:
                if await self._night():
                    break  # 夜里已分胜负
                self._snapshot()
                await self._pause()

            if "public_chat" in todo:
                if self._can_continue():
                    self._enter("public_chat")
                    await self._director_phase("public_chat")
                    await self._public_chat()
                    self._snapshot()
                    await self._pause()
                else:
                    self.game.out(f"⏱️ 第 {r} 轮对话超时，跳过公聊直接投票", "warn")

            if "vote" in todo:
                self._enter("vote")
                # 骑士决斗：公聊后、投票前；决斗分出胜负时直接结束本轮。
                if await self._knight_duel():
                    break
                await self._director_phase("vote")
                await self._vote()
                exiled = self._exile_top()
                await self._apply_exile(exiled)
                if self._werewolf_win_check():
                    break
                self._snapshot()

            if r < self.rounds and not self.stop_flag:
                # 清票前存下末轮票据：夜里结束的对局没有“本轮票”，
                # 结算 counts 与目标复盘的“投中谁”都读这里。
                ws.last_vote_ballots = {k: dict(v)
                                        for k, v in (ws.ballots or {}).items()}
                ws.last_vote_votes = dict(ws.votes or {})
                ws.votes.clear()
                ws.ballots.clear()
                ws.nominees.clear()
                ws.ballot_sets.clear()
                ws.tie_revote.clear()
                self.game.out("⏳ 票型未定，进入下一轮，重新投票", "system")
                await self._pause()
            if "vote" in todo:
                self._snapshot()

        # 轮次打满仍无胜负：狼没达到人数优势，判好人胜。
        if not (ws.result or {}).get("ending_key"):
            winner = ws.werewolf_winner() or "good"
            ws.werewolf_result(winner)
            self.game.out(f"⏱️ 轮次已打满（{self.rounds} 轮），按人数判定："
                          f"{'角色23' if winner == 'wolves' else '好人'}获胜", "system")

        if not self.stop_flag:
            self._enter("report")
            await self._director_phase("report")
            await self._report()
            self._snapshot()
            await self._pause()

        return await self._finish()

    def _werewolf_win_check(self) -> bool:
        """判一次胜负：分出胜负时写 result 并播报，返回 True。"""
        winner = self.ws.werewolf_winner()
        if not winner:
            return False
        self.ws.werewolf_result(winner)
        self.game.out(f"🏆 {'角色23' if winner == 'wolves' else '好人'}获胜！", "dm")
        return True

    def _exile_top(self) -> Optional[str]:
        """放逐得票最高者（须至少 1 票赞成，全 0 票时无人出局）。"""
        counts = self.ws.ballot_counts()
        if not counts:
            return None
        top = self.ws.tally_top(1)
        if not top:
            return None
        cid = top[0]
        if counts.get(cid, 0) <= 0:
            self.game.out("🗳️ 本轮无人获得赞成票，无人出局。", "system")
            return None
        # 白痴翻牌：第一次被投票放逐时免于出局，留在场上但失去投票权；
        # 已翻过牌再被投出时正常出局。
        if (self._is_werewolf()
                and (self.ws.wolf_config.get("roles") or {}).get(cid) == "idiot"
                and not self.ws.idiot_revealed):
            self.ws.idiot_revealed = True
            if cid not in (self.ws.disqualified or []):
                self.ws.disqualified.append(cid)
            self.game.out(
                f"🃏 {self._name(cid)}被投票放逐时翻牌白痴，自证身份免于出局，"
                f"继续留在场上，但失去了投票权。", "dm")
            return None
        if cid not in self.ws.deaths:
            self.ws.deaths.append(cid)
        self.ws.wolf_exiled.append(cid)
        self.game.out(f"🗳️ {self._name(cid)}被投票放逐出局。", "dm")
        return cid

    async def _apply_exile(self, exiled: Optional[str]) -> None:
        """放逐后结算：狼王开枪 + 猎人开枪。

        狼王被投票放逐时，场上还有别的狼才可开枪带走一人；
        是最后存活的狼时不能开枪。猎人被放逐时照常开枪。
        exiled 为 None（无人出局/白痴翻牌）时什么都不做。
        """
        if not exiled:
            return
        if self._is_wolf_king(exiled):
            others = [c for c in self.ws.wolf_ids()
                      if c in self.ws.alive_ids()]
            if others:
                await self._wolf_king_shot(exiled)
        if (self.ws.wolf_config.get("roles") or {}).get(exiled) == "hunter":
            await self._hunter_shot(exiled)

    # ---------- 血染钟楼 ----------

    def _is_clocktower(self) -> bool:
        """本局是不是血染钟楼。"""
        return self.ws.is_clocktower()

    def _ct_role_alive(self, role: str) -> Optional[str]:
        """血染钟楼：某个角色还活着的玩家 id（没有或已死返回 None）。

        按 Grimoire 的当前角色表查（猩红角色22继任 / Imp 自杀换人后角色会变）。
        """
        roles = self.ws.ct_roles()
        for cid in self.ws.alive_ids():
            if roles.get(cid) == role:
                return cid
        return None

    async def _run_clocktower(self, resume: bool = False) -> Dict:
        """血染钟楼主流程：夜晚 → 公聊 → 私聊 → 提名处决，循环到分出胜负为止。

        rounds 是安全上限（YAML 里 10 轮）；一般 9 人局 4~5 轮打完。
        没有搜证、结构化核对；每轮夜里或处决后各判一次胜负。
        """
        ws = self.ws
        if not ws.ct_config:
            ws.ct_config = (ws.script_meta or {}).get("clocktower_config") or {}
        if not (ws.ct_config or {}).get("roles"):
            # 老房间/老存档的 ct_config 可能没有 roles：从剧本 meta 里补
            ws.ct_config = dict(ws.ct_config or {})
            _meta_cfg = (ws.script_meta or {}).get("clocktower_config") or {}
            ws.ct_config["roles"] = _meta_cfg.get("roles") or {}
            ws.ct_config["grimoire"] = _meta_cfg.get("grimoire") or {}
        if not ws.ct_demon:
            ws.ct_demon = (ws.ct_config.get("grimoire") or {}).get("demon") or "imp"
        if resume:
            plan = self.resume_start(ws, self.rounds)
            if plan is None:
                return ws.result or {}
            start_round, start_phase = plan
            skip_loop = (start_phase == "report")
            label = {"read": "读本", "night": "夜晚", "public_chat": "公聊",
                     "private_chat": "私聊", "nominate": "提名处决",
                     "report": "汇报", "end": "结算"}.get(start_phase, start_phase)
            self.game.out(
                f"🔄 断点续跑：从第 {start_round} 轮{label}阶段继续",
                "system", auto=True, resumed=True,
                resume_round=start_round, resume_phase=start_phase)
            if start_phase == "end":
                return await self._finish()
        else:
            cfg = ws.ct_config or {}
            self.game.out(
                f"🤖 血染钟楼开始：{len(self.actors)} 名玩家全由 AI 扮演，"
                f"剧本 Trouble Brewing；"
                f"每轮夜晚 → 公聊 {self.chat_rounds} 轮 → 私聊 → 提名处决；"
                f"每轮对话上限 {int(self.round_time_limit)} 秒。",
                "system", auto=True)
            self._load_experience()
            self._enter("read")
            await self._director_phase("read")
            self._snapshot()
            await self._pause()
            start_round, start_phase = 1, "night"
            skip_loop = False

        _ORDER = ("night", "public_chat", "private_chat", "nominate")
        for r in range(start_round, self.rounds + 1):
            if skip_loop:
                break
            ws.round = r
            self._start_round_clock()
            if self.stop_flag:
                break
            todo = [ph for ph in _ORDER
                    if r != start_round or _ORDER.index(ph) >= _ORDER.index(start_phase)]

            if "night" in todo:
                if await self._clocktower_night(first_night=(r == 1)):
                    break  # 夜里已分胜负
                self._snapshot()
                await self._pause()

            if "public_chat" in todo:
                if self._can_continue():
                    self._enter("public_chat")
                    await self._director_phase("public_chat")
                    await self._public_chat()
                    self._snapshot()
                    await self._pause()
                else:
                    self.game.out(f"⏱️ 第 {r} 轮对话超时，跳过公聊直接私聊", "warn")

            if "private_chat" in todo:
                # 私聊有自己独立的时钟：不走 _can_continue（本轮时钟公聊跑完
                # 通常已到时，再用它会直接跳过私聊）。只受预算与外部停止约束。
                # 与剧本杀循环同一扇门（见本文件约 848 行）。
                if self.do_private and not self.stop_flag and self._budget_ok():
                    self._enter("private_chat")
                    await self._director_phase("private_chat")
                    await self._private_chat()
                    self._snapshot()
                    await self._pause()

            if "nominate" in todo:
                self._enter("nominate")
                await self._director_phase("nominate")
                if await self._clocktower_nominations():
                    break  # 白天已分胜负
                # 市长 3 人规则：市长活着、只剩 3 名活人、当天无人被处决 → 好人胜
                if (self._ct_role_alive("mayor")
                        and clocktower.mayor_day_win(len(ws.alive_ids()),
                                                     ws.ct_executed_today)):
                    ws.clocktower_result("good")
                    self.game.out("🏆 只剩 3 名活人且今天无人被处决，市长规则：好人获胜！",
                                  "dm")
                    break
                self._snapshot()

        # 轮次打满仍无胜负：角色21没被处决，判坏人胜（与角色23杀“打满判好人胜”相反：
        # 血染钟楼里拖时间对坏人有利）。
        if not (ws.result or {}).get("ending_key"):
            winner = ws.clocktower_winner() or "evil"
            ws.clocktower_result(winner)
            self.game.out(f"⏱️ 轮次已打满（{self.rounds} 轮），按人数判定："
                          f"{'坏人' if winner == 'evil' else '好人'}获胜", "system")

        if not self.stop_flag:
            self._enter("report")
            await self._director_phase("report")
            await self._report()
            self._snapshot()
            await self._pause()

        return await self._finish()

    def _clocktower_win_check(self) -> bool:
        """判一次胜负：分出胜负时写 result 并播报，返回 True。

        圣徒被处决 → 坏人立即胜（优先于角色21死亡的判断）。
        """
        ws = self.ws
        roles = ws.ct_roles()
        if any(roles.get(c) == "saint" for c in (ws.ct_executed or [])):
            ws.clocktower_result("evil")
            self.game.out("🏆 圣徒被处决了！坏人获胜！", "dm")
            return True
        winner = ws.clocktower_winner()
        if not winner:
            return False
        ws.clocktower_result(winner)
        self.game.out(f"🏆 {'坏人' if winner == 'evil' else '好人'}获胜！", "dm")
        return True

    # ----- 夜晚 -----

    def _ct_deliver_role_info(self, role, holder, poisoned, drunk, rng, night):
        """算一条夜信息并发给 holder 的私有记忆；同时记进 night['info']。

        造假由 clocktower 的 info_* 纯函数算（引擎只负责把算出的文本发给
        对应玩家，不自己编信息）。返回是否发出了信息。
        """
        ws = self.ws
        roles = ws.ct_roles()
        grimoire = ws.ct_grimoire()
        alive = ws.alive_ids()
        name = self._name
        text = None
        fake = False
        if role == "washerwoman":
            info = clocktower.info_washerwoman(roles, grimoire, alive,
                                               poisoned, drunk, rng)
            pair = "和".join(name(p) for p in info["pair"])
            text = (f"说书人告诉你：{pair}之中，有一个是"
                    f"{clocktower.ROLE_NAMES.get(info['role'], info['role'])}。")
            fake = bool(info.get("fake"))
        elif role == "librarian":
            info = clocktower.info_librarian(roles, grimoire, alive,
                                             poisoned, drunk, rng)
            if info.get("none"):
                text = "说书人告诉你：镇上没有外来者。"
            else:
                pair = "和".join(name(p) for p in info["pair"])
                text = (f"说书人告诉你：{pair}之中，有一个是"
                        f"{clocktower.ROLE_NAMES.get(info['role'], info['role'])}"
                        f"（外来者）。")
            fake = bool(info.get("fake"))
        elif role == "investigator":
            info = clocktower.info_investigator(roles, grimoire, alive,
                                                poisoned, drunk, rng)
            pair = "和".join(name(p) for p in info["pair"])
            text = (f"说书人告诉你：{pair}之中，有一个是"
                    f"{clocktower.ROLE_NAMES.get(info['role'], info['role'])}"
                    f"（爪牙）。")
            fake = bool(info.get("fake"))
        elif role == "chef":
            info = clocktower.info_chef(roles, grimoire, alive, poisoned, drunk, rng)
            text = f"说书人告诉你：座位圆圈上有 {info['count']} 对相邻的坏人。"
            fake = bool(info.get("fake"))
        elif role == "empath":
            info = clocktower.info_empath(roles, grimoire, alive, holder,
                                          poisoned, drunk, rng)
            text = f"说书人告诉你：你左右两边还活着的邻居里，有 {info['count']} 个是坏人。"
            fake = bool(info.get("fake"))
        else:
            return False
        ws.agent_private_memory.setdefault(holder, []).append(
            {"role": "user", "content": f"（说书人私下告诉你）{text}"})
        night["info"].append({"role": role, "target": holder, "fake": fake})
        return True

    def _ct_spy_grimoire(self, holder, night):
        """间谍夜里看账本：所有人的真实角色（只进间谍私有记忆）。"""
        ws = self.ws
        roles = ws.ct_roles()
        parts = [f"{self._name(c)}是{clocktower.ROLE_NAMES.get(r, r)}"
                 for c, r in roles.items()]
        text = "说书人让你看账本——所有人的真实角色：" + "、".join(parts) + "。"
        ws.agent_private_memory.setdefault(holder, []).append(
            {"role": "user", "content": f"（说书人私下告诉你）{text}"})
        night["info"].append({"role": "spy", "target": holder, "fake": False})

    async def _ct_poison_choice(self, poisoner):
        """毒药师夜里下毒：毒谁（失败兜底毒第一个活着的非毒药师）。"""
        ws = self.ws
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != poisoner]
        if not candidates:
            return None
        ag = self.game.agent(poisoner)
        try:
            choice = await ag.decide_ct_poison(candidates)
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 毒药师下毒失败：{e}")
            return candidates[0]["id"]
        if target not in [c["id"] for c in candidates]:
            return candidates[0]["id"]
        return target

    async def _ct_monk_choice(self):
        """僧侣夜里守护一人（不能守护自己）：当晚角色21杀不死他。"""
        ws = self.ws
        monk = self._ct_role_alive("monk")
        if not monk:
            return None
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != monk]
        if not candidates:
            return None
        ag = self.game.agent(monk)
        try:
            choice = await ag.decide_ct_pick(
                candidates,
                "你是僧侣。今晚守护谁？被守护的人今晚不会被角色21杀死。不能守护自己。")
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 僧侣守护失败：{e}")
            return None
        if not target or target not in [c["id"] for c in candidates]:
            return None
        return target

    async def _ct_kill_choice(self, demon):
        """角色21 Imp 夜里杀人：杀谁（可以杀自己；失败兜底杀第一个活着的非角色21）。"""
        ws = self.ws
        candidates = [{"id": c, "name": self._name(c)} for c in ws.alive_ids()]
        if not candidates:
            return None
        ag = self.game.agent(demon)
        try:
            choice = await ag.decide_ct_kill(candidates)
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 角色21杀人失败：{e}")
            non_self = [c for c in candidates if c["id"] != demon]
            return (non_self[0]["id"] if non_self else demon)
        if target not in [c["id"] for c in candidates]:
            non_self = [c for c in candidates if c["id"] != demon]
            return (non_self[0]["id"] if non_self else demon)
        return target

    async def _ct_fortune_teller(self, holder, poisoned, drunk, rng, night):
        """占卜师夜里选两个人，测其中有没有角色21（结果只进占卜师私有记忆）。"""
        ws = self.ws
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != holder]
        if len(candidates) < 2:
            return
        ag = self.game.agent(holder)
        try:
            choice = await ag.decide_ct_pair(candidates)
            t1, t2 = choice.target1, choice.target2
        except Exception as e:
            print(f"  ⚠️ 占卜师选人失败：{e}")
            return
        if (t1 not in [c["id"] for c in candidates]
                or t2 not in [c["id"] for c in candidates] or t1 == t2):
            t1, t2 = candidates[0]["id"], candidates[1]["id"]
        info = clocktower.info_fortune_teller(
            ws.ct_roles(), ws.ct_grimoire(), pair=[t1, t2],
            poisoned=poisoned, drunk=drunk, rng=rng)
        text = (f"说书人告诉你：你测的{self._name(t1)}和{self._name(t2)}之中，"
                f"{'有' if info.get('demon') else '没有'}角色21。")
        ws.agent_private_memory.setdefault(holder, []).append(
            {"role": "user", "content": f"（说书人私下告诉你）{text}"})
        night["info"].append({"role": "fortune_teller", "target": holder,
                              "fake": bool(info.get("fake"))})

    async def _ct_fortune_teller_step(self, drunk, drunk_fake, rng, night):
        """占卜师夜里选人（酒鬼以为自己是占卜师时也一样走这一步，拿到假结果）。"""
        ws = self.ws
        holder = next((c for c, r in ws.ct_roles().items()
                       if r == "fortune_teller" and c in ws.alive_ids()), None)
        poison_target = ws.ct_poisoned_tonight
        if holder:
            await self._ct_fortune_teller(
                holder, poisoned=(holder == poison_target), drunk=False,
                rng=rng, night=night)
        if drunk and drunk_fake == "fortune_teller":
            await self._ct_fortune_teller(
                drunk, poisoned=(drunk == poison_target), drunk=True,
                rng=rng, night=night)

    async def _ct_undertaker_step(self, night):
        """掘墓人夜里知道今天被处决者的真实角色（今天没人被处决就不叫醒）。"""
        ws = self.ws
        holder = next((c for c, r in ws.ct_roles().items()
                       if r == "undertaker" and c in ws.alive_ids()), None)
        if not holder:
            return
        executed = ws.ct_executed_today_cid
        if not executed:
            return
        poisoned = (holder == ws.ct_poisoned_tonight)
        info = clocktower.info_undertaker(ws.ct_roles(), ws.ct_grimoire(),
                                          executed, poisoned=poisoned)
        text = (f"说书人告诉你：今天被处决的{self._name(executed)}，真实角色是"
                f"{clocktower.ROLE_NAMES.get(info['role'], info['role'])}。")
        ws.agent_private_memory.setdefault(holder, []).append(
            {"role": "user", "content": f"（说书人私下告诉你）{text}"})
        night["info"].append({"role": "undertaker", "target": holder,
                              "fake": bool(info.get("fake"))})

    async def _ct_ravenkeeper(self, holder, night, poisoned):
        """守鸦人夜里死了：临死前选一个人，得知他的真实角色。"""
        ws = self.ws
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != holder]
        if not candidates:
            return
        ag = self.game.agent(holder)
        try:
            choice = await ag.decide_ct_pick(
                candidates,
                "你是守鸦人，今晚你死了。临死前选一个人，说书人会告诉你他的真实角色。")
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 守鸦人选人失败：{e}")
            return
        if not target or target not in [c["id"] for c in candidates]:
            return
        info = clocktower.info_ravenkeeper(ws.ct_roles(), ws.ct_grimoire(),
                                           target, poisoned=poisoned)
        text = (f"说书人告诉你（临死前）：{self._name(target)}的真实角色是"
                f"{clocktower.ROLE_NAMES.get(info['role'], info['role'])}。")
        ws.agent_private_memory.setdefault(holder, []).append(
            {"role": "user", "content": f"（说书人私下告诉你）{text}"})
        night["info"].append({"role": "ravenkeeper", "target": holder,
                              "fake": bool(info.get("fake"))})

    async def _ct_butler_choice(self, night):
        """管家夜里选明天的主人：第二天只有主人投赞成时，他的赞成票才算数。"""
        ws = self.ws
        butler = self._ct_role_alive("butler")
        if not butler:
            return
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != butler]
        if not candidates:
            return
        ag = self.game.agent(butler)
        try:
            choice = await ag.decide_ct_pick(
                candidates,
                "你是管家。今晚选一个人当明天的主人：明天白天，只有他投票赞成时，你的赞成票才算数。")
            master = choice.target
        except Exception as e:
            print(f"  ⚠️ 管家选主人失败：{e}")
            return
        if not master or master not in [c["id"] for c in candidates]:
            return
        night["butler_master"] = master

    def _ct_make_demon(self, new_demon, note):
        """某人成为新的角色21 Imp：Grimoire 角色表 + ct_demon 一起改，并私下告诉他。"""
        ws = self.ws
        roles = ws.ct_roles()
        roles[new_demon] = "imp"
        ws.ct_demon = new_demon
        ws.agent_private_memory.setdefault(new_demon, []).append(
            {"role": "user", "content": f"（说书人私下告诉你）{note}"})

    def _ct_settle_demon_kill(self, kill_target, monk_target, rng, night):
        """角色21杀人结算：僧侣守护 / 士兵免疫 / 市长替死；返回今晚新死名单。"""
        ws = self.ws
        roles = ws.ct_roles()
        alive = ws.alive_ids()
        deaths, substituted = clocktower.resolve_demon_kill(
            kill_target, monk_target, roles, alive, rng)
        night["substituted"] = substituted
        new_dead = []
        for cid in deaths:
            if cid and cid not in ws.deaths:
                ws.deaths.append(cid)
                new_dead.append(cid)
        if substituted:
            ws.ct_mayor_sub = {"round": ws.round, "substitute": substituted}
        return new_dead

    async def _clocktower_night(self, first_night: bool) -> bool:
        """血染钟楼夜晚：按官方叫醒顺序表逐个叫醒角色；信息只进私有记忆。

        返回 True 表示夜里已分胜负（调用方直接结束轮次循环）。
        夜晚记录进 ws.ct_nights（随快照持久化，断点续跑不丢）。
        中毒/酒鬼的造假由 clocktower 的 info_* 纯函数算（引擎只负责
        把算出的文本发给对应玩家，不自己编信息）。
        爪牙互认与角色21伪装牌不用单独走一步：角色书的秘密里已经写明
        （爪牙的秘密含角色21与同伙，角色21的秘密含 3 张伪装牌）；间谍的
        账本每夜单独发（他的秘密里没有完整角色表）。
        """
        ws = self.ws
        self._enter("night")
        roles = ws.ct_roles()
        grimoire = ws.ct_grimoire()
        rng = random.Random()
        self.game.out(f"🌙 第 {ws.round} 夜：天黑请闭眼。", "dm")
        night = {"round": ws.round, "first_night": bool(first_night),
                 "poison_target": None, "monk_target": None,
                 "kill_target": None, "substituted": None,
                 "butler_master": None, "deaths": [], "info": []}

        # (0) 毒药师：每夜第一个行动（首夜也毒）
        poison_target = None
        poisoner = self._ct_role_alive("poisoner")
        if poisoner:
            poison_target = await self._ct_poison_choice(poisoner)
        night["poison_target"] = poison_target
        ws.ct_poisoned_tonight = poison_target
        ws.ct_poisoned_today = poison_target

        def _holder(role):
            return next((c for c, r in roles.items()
                         if r == role and c in ws.alive_ids()), None)

        def _poisoned(cid):
            return bool(cid and poison_target and cid == poison_target)

        drunk = _holder("drunk")
        drunk_fake = (grimoire or {}).get("drunk_role")
        new_dead = []

        async def _pure_info(role):
            holder = _holder(role)
            if holder:
                self._ct_deliver_role_info(role, holder, _poisoned(holder),
                                           False, rng, night)
            # 酒鬼在假角色的叫醒时段被叫醒，领到假信息
            if drunk and drunk_fake == role:
                self._ct_deliver_role_info(role, drunk, _poisoned(drunk),
                                           True, rng, night)

        if first_night:
            # 首夜：毒药师 → 洗衣妇 → 图书管理员 → 调查员 → 厨师 →
            # 共情者 → 占卜师 → 管家 → 间谍；角色21首夜不杀人。
            for role in ("washerwoman", "librarian", "investigator", "chef"):
                await _pure_info(role)
            await _pure_info("empath")
            await self._ct_fortune_teller_step(drunk, drunk_fake, rng, night)
            await self._ct_butler_choice(night)
            spy = _holder("spy")
            if spy:
                self._ct_spy_grimoire(spy, night)
        else:
            # 其他夜：毒药师 → 僧侣 → 间谍 → 猩红角色22（无动作）→ Imp →
            # 守鸦人（仅夜死才叫醒）→ 共情者 → 占卜师 → 掘墓人 → 管家。
            monk_target = await self._ct_monk_choice()
            night["monk_target"] = monk_target
            spy = _holder("spy")
            if spy:
                self._ct_spy_grimoire(spy, night)
            # Imp 杀人 + 结算
            demon = ws.ct_demon or "imp"
            if demon in ws.alive_ids():
                kill_target = await self._ct_kill_choice(demon)
                night["kill_target"] = kill_target
                if kill_target == demon:
                    # Imp 自杀：随机一名活着的爪牙变成新角色21
                    minions = [c for c in ws.alive_ids()
                               if roles.get(c) in clocktower.MINIONS]
                    if minions:
                        new_demon = rng.choice(minions)
                        self._ct_make_demon(
                            new_demon,
                            "角色21杀死了自己，你现在是新的角色21 Imp。今晚开始由你杀人。")
                        self.game.out(
                            f"🌙 角色21杀死了自己，{self._name(new_demon)}成为新的角色21。",
                            "dm")
                    if demon not in ws.deaths:
                        ws.deaths.append(demon)
                        new_dead.append(demon)
                elif kill_target:
                    new_dead = self._ct_settle_demon_kill(
                        kill_target, monk_target, rng, night)
            # 守鸦人：夜里死了才叫醒
            ravenkeeper = next((c for c in new_dead
                                if roles.get(c) == "ravenkeeper"), None)
            if ravenkeeper:
                await self._ct_ravenkeeper(ravenkeeper, night,
                                           _poisoned(ravenkeeper))
            await _pure_info("empath")
            await self._ct_fortune_teller_step(drunk, drunk_fake, rng, night)
            await self._ct_undertaker_step(night)
            await self._ct_butler_choice(night)

        night["deaths"] = list(new_dead)
        ws.ct_nights.append(night)
        if new_dead:
            names = "、".join(self._name(c) for c in new_dead)
            self.game.out(f"🌅 天亮了。昨晚死亡的是：{names}。", "dm")
        else:
            self.game.out("🌅 天亮了。昨晚平安无事，无人死亡。", "dm")
        return self._clocktower_win_check()

    # ----- 白天：杀手、提名、处决 -----

    async def _clocktower_slayer(self) -> bool:
        """杀手白天技能：每局一次公开点名；点中角色21则角色21死。返回 True 表示已分胜负。"""
        ws = self.ws
        if ws.ct_slayer_used:
            return False
        slayer = self._ct_role_alive("slayer")
        if not slayer:
            return False
        if ws.ct_poisoned_today == slayer:
            return False  # 中毒的杀手白天技能失效
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != slayer]
        if not candidates:
            return False
        ag = self.game.agent(slayer)
        try:
            choice = await ag.decide_ct_slayer(candidates)
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 杀手点名失败：{e}")
            return False
        if not target or target not in [c["id"] for c in candidates]:
            return False  # 跳过，机会留着
        ws.ct_slayer_used = True
        hit = bool(target == ws.ct_demon)
        ws.ct_slayer_pick = {"round": ws.round, "target": target, "hit": hit}
        if hit:
            self.game.out(
                f"⚔️ 杀手{self._name(slayer)}公开点名{self._name(target)}——点中角色21！",
                "dm")
            await self._ct_execute(target, "slayer")
            return self._clocktower_win_check()
        self.game.out(
            f"⚔️ 杀手{self._name(slayer)}公开点名{self._name(target)}——没点中角色21。",
            "dm")
        return False

    async def _ct_virgin_check(self, nominator, nominee) -> bool:
        """处女触发：首次被提名且提名者是村民 → 提名者立即被处决。返回是否触发。"""
        ws = self.ws
        if ws.ct_virgin_triggered:
            return False
        if ws.ct_roles().get(nominee) != "virgin":
            return False
        if ws.ct_poisoned_today == nominee:
            return False  # 中毒的处女白天技能失效
        # 提名者必须是村民（townsfolk 阵营，不含外来者/爪牙/角色21）
        if ws.ct_roles().get(nominator) not in clocktower.TOWNSFOLK:
            return False
        ws.ct_virgin_triggered = True
        ws.ct_virgin_record = {"round": ws.round, "nominator": nominator,
                               "virgin": nominee}
        self.game.out(
            f"🌸 {self._name(nominator)}提名了处女{self._name(nominee)}——"
            f"处女触发，{self._name(nominator)}被立即处决！", "dm")
        await self._ct_execute(nominator, "virgin")
        ws.ct_executed_today = True  # 当天的处决名额已用掉
        return True

    async def _ct_defense(self, nominee):
        """被提名人辩护一句（公开）。"""
        ag = self.game.agent(nominee)
        extra = "【提名辩护】有人提名了你处决。现在为自己辩护：一句话，说你为什么不是角色21。"
        try:
            text = await ag.speak(extra=extra)
        except Exception as e:
            print(f"  ⚠️ 辩护失败：{e}")
            return
        if (text or "").strip():
            self.ws.say(self._name(nominee), text)
            self.game.out(f"【{self._name(nominee)}】：{text}", "speech",
                          speaker=self._name(nominee), agent=nominee)

    async def _ct_nominate_choice(self, cid):
        """一名玩家决定是否提名（每人每天一次机会；返回 nominee id 或 None）。"""
        ws = self.ws
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != cid]
        if not candidates:
            return None
        ag = self.game.agent(cid)
        try:
            choice = await ag.decide_ct_nominate(candidates)
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 提名失败：{e}")
            return None
        if not target or target not in [c["id"] for c in candidates]:
            return None
        return target

    async def _ct_execute(self, cid, cause):
        """处决结算：记入 deaths / ct_executed；角色21被处决 → 猩红角色22继任。"""
        ws = self.ws
        if cid not in ws.deaths:
            ws.deaths.append(cid)
        if cid not in ws.ct_executed:
            ws.ct_executed.append(cid)
        ws.ct_executed_today_cid = cid
        name = self._name(cid)
        if cause == "vote":
            self.game.out(f"🗳️ {name}被投票处决。", "dm")
        elif cause == "virgin":
            self.game.out(f"🗳️ {name}提名了处女，被立即处决。", "dm")
        elif cause == "slayer":
            self.game.out(f"⚔️ 杀手点中角色21，{name}死了。", "dm")
        # 角色21被处决 → 猩红角色22继任（活人 ≥5 且她还活着）
        if cid == ws.ct_demon:
            roles = ws.ct_roles()
            alive = ws.alive_ids()
            scarlet = next((c for c, r in roles.items()
                            if r == "scarlet_woman"), None)
            if scarlet and scarlet in alive and len(alive) >= 5:
                self._ct_make_demon(
                    scarlet, "角色21死了，你现在是新的角色21 Imp。今晚开始由你杀人。")
                self.game.out(
                    f"🌹 猩红角色22{self._name(scarlet)}继任成为新的角色21。", "dm")

    async def _ct_vote_on_nominee(self, nominator, nominee) -> bool:
        """一次提名的投票：活人依次表决 + 死人幽灵票；过半赞成则处决。

        返回 True 表示处决了 nominee。投票记录进 ct_nominations。
        被提名者不能投自己这一票；管家的票只在主人投赞成时算数（中毒的
        管家当天投票不算）；死人全场只有一张幽灵票——只在活人票差一票
        到阈值时才问（其他情况幽灵票改变不了结果），有人用了就停。
        """
        ws = self.ws
        alive = ws.alive_ids()
        voters = [c for c in alive if c != nominee]
        ballots = {}
        budget_warned = False
        for voter in voters:
            if not self._budget_ok(reserve=self._report_reserve):
                if not budget_warned:
                    budget_warned = True
                    self.game.out("⚠️ 调用预算仅剩汇报预留，剩余表决按不赞成计", "warn")
                ballots[voter] = False
                continue
            ag = self.game.agent(voter)
            try:
                d = await ag.decide_ballot(
                    {"id": nominee, "name": self._name(nominee)},
                    nominator_name=self._name(nominator))
                yes = bool(d.vote)
            except Exception as e:
                print(f"  ⚠️ 提名投票失败：{e}，{self._name(voter)} 兜底反对")
                yes = False
            ballots[voter] = yes
            self.game.out(
                f"🗳️ {self._name(voter)} {'赞成' if yes else '不赞成'}"
                f"处决 {self._name(nominee)}：{getattr(d, 'reason', '')}",
                "ballot", voter=voter, target=nominee, vote=yes,
                reason=getattr(d, "reason", ""))
        # 管家：中毒当天投票不算；主人没投赞成时，管家的赞成票不算
        roles = ws.ct_roles()
        butler = next((c for c, r in roles.items() if r == "butler"), None)
        if butler and butler in ballots and ballots[butler]:
            if ws.ct_poisoned_today == butler:
                ballots[butler] = False
                self.game.out(
                    f"🎩 管家{self._name(butler)}今天中毒了，他的赞成票不算。",
                    "system")
            else:
                master = None
                if ws.ct_nights:
                    master = (ws.ct_nights[-1] or {}).get("butler_master")
                # 没选主人（首夜管家跳过/还没过夜）时管家自由投票；
                # 有主人时只有主人投赞成，他的赞成票才算数。
                if master and not ballots.get(master):
                    ballots[butler] = False
                    self.game.out(
                        f"🎩 管家{self._name(butler)}的主人没有投赞成，"
                        f"他的赞成票不算。", "system")
        # 幽灵票：全场只有一张；只在活人票差一票到阈值时才问
        ghost_votes = {}
        threshold = len(alive) // 2 + 1  # 活人过半数
        living_yes = sum(1 for v in ballots.values() if v)
        if not (ws.ct_ghost_used or []) and living_yes == threshold - 1:
            for dead in [c for c in self.actors if c in (ws.deaths or [])]:
                if ws.ct_ghost_used:
                    break
                ag = self.game.agent(dead)
                try:
                    g = await ag.decide_ct_ghost(self._name(nominee))
                except Exception as e:
                    print(f"  ⚠️ 幽灵票失败：{e}")
                    continue
                if g.use_vote:
                    ws.ct_ghost_used.append(dead)
                    ghost_votes[dead] = bool(g.vote_yes)
                    self.game.out(
                        f"👻 幽灵{self._name(dead)}用掉了全场唯一的幽灵票："
                        f"{'赞成' if g.vote_yes else '反对'}处决"
                        f"{self._name(nominee)}。", "dm")
                    break
        yes_count = living_yes + sum(1 for v in ghost_votes.values() if v)
        executed = yes_count >= threshold
        ws.ct_nominations.append({
            "round": ws.round, "nominator": nominator, "nominee": nominee,
            "yes": yes_count, "threshold": threshold, "executed": executed,
            "ballots": dict(ballots), "ghost_votes": dict(ghost_votes),
        })
        self.game.out(
            f"🗳️ 表决小结：{self._name(nominee)} 得 {yes_count} 票赞成"
            f"（需 {threshold} 票）{'→ 处决' if executed else '→ 未处决'}。",
            "system")
        if executed:
            await self._ct_execute(nominee, "vote")
        return executed

    async def _clocktower_nominations(self) -> bool:
        """白天提名处决：活人按座位顺序依次提名（每人每天一次机会）。

        返回 True 表示白天已分胜负（调用方直接结束轮次循环）。
        一天最多处决一人；每天最多 3 次提名（v1 成本控制，手册本身不限，
        见 clocktower.py）；活人过半赞成则处决；平票/不足半数无人处决。
        """
        ws = self.ws
        # 每天开始：处决名额重置（掘墓人读的是上一天的 ct_executed_today_cid，
        # 在夜里已用过，这里重置不影响他；下一夜他读的是今天新设的值）。
        ws.ct_executed_today = False
        ws.ct_executed_today_cid = None
        # 杀手先行（公聊后、提名前）
        if await self._clocktower_slayer():
            return True
        alive = list(ws.alive_ids())
        nominated_today = 0
        for cid in alive:
            if nominated_today >= clocktower.MAX_NOMINATIONS_PER_DAY:
                break
            if ws.ct_executed_today:
                break  # 今天已处决过人，不再提名
            if cid not in ws.alive_ids():
                continue
            if any(n.get("round") == ws.round and n.get("nominator") == cid
                   for n in (ws.ct_nominations or [])):
                continue  # 每人每天一次提名机会
            if not self._budget_ok(reserve=self._report_reserve):
                self.game.out("⚠️ 调用预算仅剩汇报预留，停止提名", "warn")
                break
            nominee = await self._ct_nominate_choice(cid)
            if not nominee:
                continue
            nominated_today += 1
            self.game.out(
                f"🗳️ {self._name(cid)} 提名 {self._name(nominee)} 处决。",
                "vote", voter=cid, target=nominee)
            # 处女触发：首次被提名且提名者是村民 → 提名者立即被处决
            if await self._ct_virgin_check(cid, nominee):
                return self._clocktower_win_check()
            # 辩护：被提名人说一句
            await self._ct_defense(nominee)
            # 投票：活人 + 幽灵票
            if await self._ct_vote_on_nominee(cid, nominee):
                ws.ct_executed_today = True
                if self._clocktower_win_check():
                    return True
                break  # 一天最多处决一人
        return False

    # ----- 目标复盘 -----

    def _clocktower_goal_verdict(self, cid, goal, vote_targets, killers, ending_key):
        """血染钟楼目标的规则判定；不属于规则目标返回 None（仍走模型）。

        覆盖四类：
        - 活到最后/存活：终局还活着即达成；
        - 隐藏（坏人不要被人发现）：坏人终局还活着即达成（死了=已被识破或刀掉）；
        - 找出角色21/投票处决角色21：提名或赞成过角色21且好人胜即达成；
        - 杀手点名 / 处女触发：点中角色21即达成（没点中即未达成；从未触发留给模型）。
        其余（毒药师毒倒、僧侣守护等）太模糊，留给模型判。
        vote_targets 参数是按剧本杀 ballots 算的（血染钟楼为空），这里按
        ct_nominations 重算：该玩家提名或赞成过的被提名人集合。
        """
        g = (goal or "").strip()
        name = self._name(cid)
        dead = set(self.ws.deaths or [])
        alive = cid not in dead
        demon = self.ws.ct_demon or "imp"
        is_evil = (cid in (killers or [])
                   or self.ws.ct_roles().get(cid) in ("imp",)
                   or self.ws.ct_roles().get(cid) in clocktower.MINIONS)
        voted_for = set()
        for nom in (self.ws.ct_nominations or []):
            if (nom.get("ballots") or {}).get(cid):
                voted_for.add(nom.get("nominee"))
            if (nom.get("ghost_votes") or {}).get(cid):
                voted_for.add(nom.get("nominee"))
            if nom.get("nominator") == cid:
                voted_for.add(nom.get("nominee"))
        good_win = ending_key == "good_win"
        if any(k in g for k in ("活到最后", "活着", "存活")):
            return alive, (f"规则判定：{name}{'终局还活着' if alive else '终局已死亡'}，"
                          f"故{'达成' if alive else '未达成'}。")
        if _is_hide_goal(g) and is_evil:
            return alive, (f"规则判定：{name}是坏人，本局"
                          f"{'活到了最后，未被识破' if alive else '已经死了'}，"
                          f"故{'达成' if alive else '未达成'}。")
        if any(k in g for k in ("找出", "找到", "投出", "放逐", "指认", "处决")) and not is_evil:
            done = bool(demon in voted_for and good_win)
            target_name = "、".join(self._name(t) for t in sorted(voted_for)) or "无人"
            return done, (f"规则判定：{name}指认了{target_name}，"
                         f"好人{'获胜' if good_win else '未获胜'}；"
                         f"{'投中角色21且好人胜' if done else '未同时满足投中角色21且好人胜'}，"
                         f"故{'达成' if done else '未达成'}。")
        if "点名" in g:
            pick = self.ws.ct_slayer_pick or None
            if pick is None:
                return None  # 杀手从未点名，留给模型判
            done = bool(pick.get("hit"))
            return done, (f"规则判定：{name}第 {pick.get('round')} 轮点名"
                         f"{self._name(pick.get('target') or '')}，"
                         f"{'点中角色21' if done else '没点中角色21'}，"
                         f"故{'达成' if done else '未达成'}。")
        if "处女" in g and (self.ws.ct_roles().get(cid) == "virgin"):
            if not self.ws.ct_virgin_triggered:
                return None  # 处女从未被提名，留给模型判
            return True, (f"规则判定：{name}是处女，有人提名她时提名者被立即处决，"
                         f"故达成。")
        return None


    async def _night(self) -> bool:
        """角色23杀夜晚：角色23商量+定刀 → 预言家验人 → 角色22用药 → 结算 → 天亮播报。

        返回 True 表示夜里已分胜负（调用方直接结束轮次循环）。
        夜晚记录进 ws.wolf_nights（随快照持久化，断点续跑不丢）。
        """
        ws = self.ws
        self._enter("night")
        alive = ws.alive_ids()
        wolves = [c for c in ws.wolf_ids() if c in alive]
        if not wolves:
            return True  # 不应发生：上一轮结束时已判胜负
        self.game.out(f"🌙 第 {ws.round} 夜：天黑请闭眼。", "dm")

        # (0) 守卫守护：先于角色23行动，盲选目标；不能连续两夜守护同一人
        guard_target = await self._guard_choice()

        # (1) 角色23商量：多狼时每人说一句（只进狼队私有记忆 + 旁观可见的私聊记录）
        if len(wolves) >= 2:
            await self._wolf_discuss(wolves)
        # (2) 角色23定刀：每人结构化选一次，多数为准
        kill_target = await self._wolf_kill_choice(wolves)

        # (3) 预言家验人（结果只进预言家私有记忆）
        checked, check_is_wolf = None, None
        seer = self._role_alive("seer")
        if seer:
            checked, check_is_wolf = await self._seer_check(seer)

        # (4) 角色22用药
        saved, poison_target = False, None
        if self._role_alive("witch"):
            saved, poison_target = await self._witch_action(kill_target)

        # (5) 结算：刀口（守卫挡刀、奶穿致死、角色22救抵消）+ 毒口
        deaths = werewolf.resolve_night_deaths(kill_target, saved, poison_target,
                                               guard_target)
        new_dead: List[str] = []
        for cid in deaths:
            if cid and cid not in ws.deaths:
                ws.deaths.append(cid)
                new_dead.append(cid)
        night = {
            "round": ws.round,
            "kill_target": kill_target,
            "guard_target": guard_target,
            "saved": bool(saved),
            "poison_target": poison_target,
            "checked": checked,
            "check_is_wolf": check_is_wolf,
            "hunter_shot": False,
            "hunter_target": None,
            "deaths": [],
        }
        # (6) 猎人夜里死了：开枪（目标也算进今晚死亡）
        for cid in list(new_dead):
            if (ws.wolf_config.get("roles") or {}).get(cid) == "hunter":
                target = await self._hunter_shot(cid)
                if target:
                    night["hunter_shot"] = True
                    night["hunter_target"] = target
                    if target not in new_dead:
                        new_dead.append(target)
        night["deaths"] = list(new_dead)
        ws.wolf_nights.append(night)

        if new_dead:
            names = "、".join(self._name(c) for c in new_dead)
            self.game.out(f"🌅 天亮了。昨晚死亡的是：{names}。", "dm")
        else:
            self.game.out("🌅 天亮了。昨晚平安无事，无人死亡。", "dm")
        return self._werewolf_win_check()

    async def _wolf_discuss(self, wolves: List[str]) -> None:
        """角色23夜里商量：每人说一句，记进所有活狼的私有记忆（狼队共享），
        再以私聊记录下来（旁观者可见，角色间不可见）。"""
        for cid in wolves:
            ag = self.game.agent(cid)
            extra = ("【夜里·角色23商量】现在是夜晚，只有狼队友能听见你。"
                     "和队友商量今晚刀谁：一句话，说出你想刀的人和理由。")
            try:
                text = await ag.speak(extra=extra, channel="private")
            except Exception as e:
                print(f"  ⚠️ 角色23商量失败：{e}")
                continue
            if not (text or "").strip():
                continue
            for w in wolves:
                self.ws.agent_private_memory.setdefault(w, []).append(
                    {"role": "assistant" if w == cid else "user",
                     "content": text,
                     "speaker": self._name(cid) if w != cid else None})
            for w in wolves:
                if w != cid:
                    self.ws.whisper(cid, w, cid, text)

    def _is_wolf_king(self, cid: str) -> bool:
        """该角色是不是狼王（wolf_king 开启时 wolf_1 即为狼王，占一个狼位）。"""
        return bool((self.ws.wolf_config or {}).get("wolf_king")) and cid == "wolf_1"

    async def _guard_choice(self) -> Optional[str]:
        """守卫夜里守护：盲选一名存活玩家（不能是上夜守护目标）。

        守卫死了或本局没守卫时返回 None。决策失败/非法时不守护
        （fail-closed），绝不因兜底守错人。"""
        ws = self.ws
        guard = self._role_alive("guard")
        if guard is None:
            return None
        banned = ws.last_guard_target
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != banned]
        if not candidates:
            return None
        ag = self.game.agent(guard)
        try:
            choice = await ag.decide_night_guard(candidates, last_target=banned)
        except Exception as e:
            print(f"  ⚠️ 守卫守护失败：{e}")
            return None
        target = (choice.target or "").strip()
        if not target:
            return None
        target = resolve_candidate_id(target, candidates)
        if target is None:
            return None
        ws.guard_target = target
        ws.last_guard_target = target
        return target

    async def _knight_duel(self) -> bool:
        """骑士决斗：公聊后、投票前，骑士可决斗一名存活玩家（整局限一次）。

        返回 True 表示决斗已分胜负（调用方直接结束本轮）。
        决斗不触发狼王开枪（不是投票出局）；决斗杀死猎人时猎人照常开枪。
        """
        ws = self.ws
        if ws.knight_used:
            return False
        knight = self._role_alive("knight")
        if knight is None:
            return False
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != knight]
        if not candidates:
            return False
        ag = self.game.agent(knight)
        try:
            choice = await ag.decide_knight_challenge(candidates)
        except Exception as e:
            print(f"  ⚠️ 骑士决斗失败：{e}")
            return False
        target = (choice.target or "").strip()
        if not target:
            self.game.out(f"⚔️ {self._who(knight, '骑士')}没有发起决斗。", "system")
            return False
        target = resolve_candidate_id(target, candidates)
        if target is None:
            return False
        ws.knight_used = True
        is_wolf = target in ws.wolf_ids()
        ws.knight_duel = {"round": ws.round, "target": target,
                          "killed": "wolf" if is_wolf else "knight",
                          "knight_died": not is_wolf}
        if is_wolf:
            if target not in ws.deaths:
                ws.deaths.append(target)
            self.game.out(
                f"⚔️ {self._who(knight, '骑士')}决斗{self._name(target)}："
                f"对方是角色23，{self._name(target)}死了！", "dm")
        else:
            if knight not in ws.deaths:
                ws.deaths.append(knight)
            self.game.out(
                f"⚔️ {self._who(knight, '骑士')}决斗{self._name(target)}："
                f"对方是好人，骑士自己死了！", "dm")
        # 决斗杀死猎人时猎人照常开枪（狼王被决斗杀死不触发开枪）。
        if is_wolf and (ws.wolf_config.get("roles") or {}).get(target) == "hunter":
            await self._hunter_shot(target)
        return self._werewolf_win_check()

    async def _wolf_king_shot(self, king_cid: str) -> None:
        """狼王被投票放逐时开枪：带走一名存活玩家。

        只在投票放逐时触发；狼王是最后存活的狼时不触发（调用方已判断）。
        开枪带走猎人时猎人照常开枪。"""
        ws = self.ws
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != king_cid]
        if not candidates:
            return
        ag = self.game.agent(king_cid)
        try:
            choice = await ag.decide_wolf_king_shot(candidates)
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 狼王开枪失败：{e}")
            return
        target = resolve_candidate_id(target, candidates)
        if target is None:
            target = candidates[0]["id"]
        if target not in ws.deaths:
            ws.deaths.append(target)
        ws.wolf_king_shot = {"round": ws.round, "target": target}
        self.game.out(f"🔫 {self._who(king_cid, '狼王')}临死前开枪，"
                      f"带走了{self._name(target)}。", "dm")
        if (ws.wolf_config.get("roles") or {}).get(target) == "hunter":
            await self._hunter_shot(target)

    async def _wolf_kill_choice(self, wolves: List[str]) -> Optional[str]:
        """每匹活狼结构化选一次刀口，多数为准；平票取先发言的狼的选择。
        全失败时兜底刀第一个活着的非角色23。"""
        candidates = [{"id": c, "name": self._name(c)}
                      for c in self.ws.alive_ids()
                      if c not in self.ws.wolf_ids()]
        if not candidates:
            return None
        votes: Dict[str, int] = {}
        order: List[str] = []
        for cid in wolves:
            ag = self.game.agent(cid)
            try:
                choice = await ag.decide_night_kill(candidates)
            except Exception as e:
                print(f"  ⚠️ 角色23定刀失败：{e}")
                continue
            t = choice.target
            if t not in [c["id"] for c in candidates]:
                continue
            votes[t] = votes.get(t, 0) + 1
            order.append(t)
        if not order:
            return candidates[0]["id"]
        return max(votes, key=lambda k: (votes[k], -order.index(k)))

    async def _seer_check(self, seer: str):
        """预言家验人：返回 (验的目标 id, 是不是角色23)；失败返回 (None, None)。"""
        candidates = [{"id": c, "name": self._name(c)}
                      for c in self.ws.alive_ids() if c != seer]
        if not candidates:
            return None, None
        ag = self.game.agent(seer)
        try:
            choice = await ag.decide_night_check(candidates)
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 预言家验人失败：{e}")
            return None, None
        if target not in [c["id"] for c in candidates]:
            target = candidates[0]["id"]
        is_wolf = target in self.ws.wolf_ids()
        self.ws.agent_private_memory.setdefault(seer, []).append(
            {"role": "user",
             "content": f"（主持人私下告诉你）你验了{self._name(target)}："
                        f"{'他是角色23。' if is_wolf else '他不是角色23，是好人。'}"})
        return target, is_wolf

    async def _witch_action(self, kill_target):
        """角色22用药：返回 (是否救了刀口, 毒口 id 或 None)。
        药的状态（救/毒各剩一次）由 ws.witch_save_used / witch_poison_used 管，
        模型说救但没药/没刀口时不生效。"""
        ws = self.ws
        can_save = (not ws.witch_save_used) and bool(kill_target)
        can_poison = not ws.witch_poison_used
        if not can_save and not can_poison:
            return False, None
        witch = self._role_alive("witch")
        if witch is None:
            return False, None
        candidates = [{"id": c, "name": self._name(c)}
                      for c in self.ws.alive_ids() if c != witch]
        if not candidates:
            return False, None
        ag = self.game.agent(witch)
        kill_name = self._name(kill_target) if kill_target else ""
        try:
            choice = await ag.decide_night_witch(kill_name, can_save, can_poison,
                                                 candidates)
        except Exception as e:
            print(f"  ⚠️ 角色22用药失败：{e}")
            return False, None
        saved = bool(choice.save) and can_save and bool(kill_target)
        poison = None
        if (choice.poison_target or "").strip() and can_poison:
            pid = resolve_candidate_id(choice.poison_target, candidates)
            if pid:
                poison = pid
        if saved:
            ws.witch_save_used = True
        if poison:
            ws.witch_poison_used = True
        return saved, poison

    async def _hunter_shot(self, hunter_cid: str) -> Optional[str]:
        """猎人死时开枪：选一名活着的玩家带走（返回目标 id 或 None）。"""
        ws = self.ws
        candidates = [{"id": c, "name": self._name(c)}
                      for c in ws.alive_ids() if c != hunter_cid]
        if not candidates:
            return None
        ag = self.game.agent(hunter_cid)
        try:
            choice = await ag.decide_hunter_shot(candidates)
            target = choice.target
        except Exception as e:
            print(f"  ⚠️ 猎人开枪失败：{e}")
            return None
        if target not in [c["id"] for c in candidates]:
            target = candidates[0]["id"]
        if target not in ws.deaths:
            ws.deaths.append(target)
        self.game.out(f"🔫 {self._name(hunter_cid)}临死前开枪，"
                      f"带走了{self._name(target)}。", "dm")
        return target


    # ---------- 目标复盘规则判定 ----------
    # 模型自由判屡次判错（《示例剧本 C》run3/run4 角色15阵营胜误判通过、
    # 《示例剧本 D》run1 角色06投对角色04却判“发现真凶”不通过、《示例剧本 D》run2 票数算错且标准不一），
    # 下列四类目标直接按官方记录（投票 + 结局 + 终局阵营）算，覆盖模型结论。
    # 优先级：阵营 > 隐藏 > 投票胜利 > 发现真凶（阵营目标常同时含“投票/胜利”，须先按阵营算；
    # 隐藏类目标常含“发现/凶手”，须在发现真凶之前先排除）。
    @staticmethod
    def classify_rule_goal(goal, vote_target, killers, ending_key, camp, use_camp,
                           is_killer=False, voted_out=False,
                           undercover_targets=None, undercover_ids=None,
                           capture_success=None, camp_winner=None,
                           killed_names=None):
        """纯函数：返回 (类别, 是否达成)；不属于规则目标返回 None（仍走模型）。
        vote_target: 该玩家本局赞成的目标集合（多票制 ballots 反查），
        或单个角色 id（兼容旧调用）；没投票为空集合 / None。
        camp: 该玩家终局阵营 human/ghost。
        is_killer: 该玩家是否为真凶；voted_out: 是否被多数票投出（已被识破）。
        undercover_targets: 该玩家在卧底票中的赞成集合；
        undercover_ids: 真正的卧底 id 集合。
        capture_success: 青龙山抓疯子是否成功（None = 本局无抓捕）；
        成功时“抓住/控制疯子”类目标全员达成，失败时不硬判（走模型）。
        camp_winner: 示例剧本 C阵营胜方（"human"/"ghost"/"none"，None = 非阵营本）；
        有值时优先于 ending_key 推断胜方；"none" 时不硬判（走模型）。
        killed_names: 局骰子杀人里被杀者的名字集合（空 = 无人被杀）；
        目标含“杀死/惩治”且对象在其中 → done。
        hide 类只适用于凶手的隐藏类目标：没被多数票投出即未被识破，算达成；
        非凶手的隐藏类目标不适用规则（仍走模型）。"""
        if not goal:
            return None
        if use_camp and "阵营" in goal:
            if camp_winner is not None:
                # 示例剧本 C：camp_winner 优先；"none"（投出鬼非凶手/无人出局）
                # 时手册无胜负说法，不硬判。
                if camp_winner == "none":
                    return None
                winner = camp_winner
            elif ending_key in ("catch_killer", "catch_some"):
                winner = "human"
            elif ending_key in ("miss_killer", "miss_all"):
                winner = "ghost"
            else:
                return None
            return ("camp", camp == winner)
        if is_killer and _is_hide_goal(goal):
            return ("hide", not voted_out)
        targets = _vote_target_set(vote_target)
        if "投票" in goal and any(w in goal for w in ("胜利", "获胜", "取胜", "赢")):
            done = bool(targets & set(killers or [])) \
                and ending_key in ("catch_killer", "catch_some")
            return ("vote", done)
        if (any(v in goal for v in ("发现", "找到", "查明", "找出"))
                and ("真凶" in goal or "凶手" in goal)
                and not any(h in goal for h in HIDE_GOAL_MARKERS)):
            done = bool(targets & set(killers or []))
            return ("find", done)
        uc_targets = _vote_target_set(undercover_targets)
        if (any(v in goal for v in ("发现", "找到", "查明", "找出"))
                and "卧底" in goal
                and not any(h in goal for h in HIDE_GOAL_MARKERS)):
            done = bool(uc_targets & set(undercover_ids or []))
            return ("find_undercover", done)
        # 青龙山抓疯子：全组共用一个结论。抓住 → “抓住/控制疯子”类目标全员
        # 达成；没抓住 → 不硬判（走模型），因个别目标是嫁祸型（如“让别人相信
        # 张光是疯子”）而非抓捕型。无抓捕的局 capture_success 为 None，不触发。
        if ("疯子" in goal and any(w in goal for w in ("抓住", "控制"))
                and capture_success is not None):
            if capture_success:
                return ("capture", True)
            return None
        # 局骰子杀人：目标含“杀死/惩治”且对象已被杀死 → done。
        if (any(w in goal for w in ("杀死", "惩治"))
                and (killed_names or set())
                and any(n in goal for n in (killed_names or set()))):
            return ("kill", True)
        return None

    def _rule_goal_verdict(self, cid, goal, votes, killers, ending_key):
        """对单个目标算规则结论；返回 (done, reason) 或 None（不适用规则）。"""
        # 模型返回的 character 可能是名字（如黑议会“角色02”）也可能是 id；
        # votes 以角色 id 为键，先把名字映射回 id 再查（与 decide_vote 同一套映射）。
        roster = [{"id": a, "name": self._name(a)} for a in self.actors]
        resolved = resolve_candidate_id(cid, roster)
        if resolved is not None:
            cid = resolved
        res0 = self.ws.result or {}
        voted_list = res0.get("voted_list") or (
            [res0.get("voted")] if res0.get("voted") else [])
        voted_out = cid in voted_list
        # 该玩家的赞成集合：有表决记录时按 ballots 反查，否则用提名；
        # 夜里结束的对局本轮票已清，用清票前存下的末轮票据。
        ballots = (self.ws.ballots or {}) or (
            getattr(self.ws, "last_vote_ballots", None) or {})
        if ballots:
            vote_targets = {n for n, vs in ballots.items() if vs.get(cid)}
        else:
            _t = (votes or {}).get(cid)
            vote_targets = {_t} if _t else set()
        # 卧底票的赞成集合（黑议会拆票）：与真凶票分开算
        uc_ballots = (self.ws.ballot_sets.get("undercover") or {}).get("ballots") or {}
        uc_targets = {n for n, vs in uc_ballots.items() if vs.get(cid)}
        uc_ids = set()
        if res0.get("undercover"):
            uc_ids = {res0.get("undercover")}
        elif "undercover" in (self.ws.ballot_sets or {}):
            uc_ids = {t for t in (self.ws.ballot_sets["undercover"].get("targets") or [])
                      if t not in (killers or [])}
        if self.ws.is_clocktower():
            # 血染钟楼目标另有规则（见 _clocktower_goal_verdict）；不适用时返回
            # None，仍走模型判定。
            return self._clocktower_goal_verdict(
                cid, goal, vote_targets, killers, ending_key)
        if self.ws.is_werewolf():
            # 角色23杀目标另有规则（见 _werewolf_goal_verdict）；不适用时返回
            # None，仍走模型判定。
            return self._werewolf_goal_verdict(
                cid, goal, vote_targets, killers, ending_key)
        cls = self.classify_rule_goal(
            goal, vote_targets, killers, ending_key,
            self._safe_camp(cid), bool(self.ws.rules.get("use_camp")),
            is_killer=cid in (killers or []), voted_out=voted_out,
            undercover_targets=uc_targets, undercover_ids=uc_ids,
            capture_success=(None if self.ws.capture_result is None
                             else bool(self.ws.capture_result.get("success"))),
            camp_winner=res0.get("camp_winner"),
            killed_names={self._name(v) for v in (self.ws.deaths or [])})
        if cls is None:
            return None
        kind, done = cls
        name = self._name(cid)
        target_name = "、".join(self._name(t) for t in sorted(vote_targets)) or "无人"
        if kind == "kill":
            reason = (f"规则判定：{name}的目标对象已被杀死（骰子杀人结算），"
                      f"故达成。")
        if kind == "capture":
            reason = (f"规则判定：疯子已被抓住（全组共用结论），"
                      f"{name}的“抓住/控制疯子”目标故达成。")
        if kind == "camp":
            cw = res0.get("camp_winner")
            if cw in ("human", "ghost"):
                winner_name = "人" if cw == "human" else "鬼"
            else:
                winner_name = "人" if ending_key in ("catch_killer", "catch_some") else "鬼"
            camp_name = "人" if self._safe_camp(cid) == "human" else "鬼"
            reason = (f"规则判定：阵营胜方为{winner_name}阵营；"
                      f"{name}终局阵营为{camp_name}，故{'达成' if done else '未达成'}。")
        elif kind == "hide":
            reason = (f"规则判定：{name}是真凶，本局"
                      f"{'未被多数票投出，未被识破' if done else '已被多数票投出，已被识破'}，"
                      f"故{'达成' if done else '未达成'}。")
        elif kind == "vote":
            reason = (f"规则判定：{name}指认了{target_name}，结局 {ending_key}；"
                      f"{'投中真凶且抓到真凶' if done else '未同时满足投中真凶且抓到真凶'}，"
                      f"故{'达成' if done else '未达成'}。")
        elif kind == "find_undercover":
            uc_name = "、".join(self._name(t) for t in sorted(uc_targets)) or "无人"
            reason = (f"规则判定：{name}在卧底票中指认了{uc_name}，"
                      f"{'投中卧底' if done else '未投中卧底'}，"
                      f"故{'达成' if done else '未达成'}。")
        else:  # find
            reason = (f"规则判定：{name}指认了{target_name}，"
                      f"{'投中真凶' if done else '未投中真凶'}，"
                      f"故{'达成' if done else '未达成'}。")
        return done, reason

    def _werewolf_goal_verdict(self, cid, goal, vote_targets, killers, ending_key):
        """角色23杀目标的规则判定；不属于规则目标返回 None（仍走模型）。

        覆盖四类：
        - 活到最后/存活：终局还活着即达成；
        - 隐藏（角色23不要被人发现）：角色23终局还活着即达成（死了=已被识破或刀掉）；
        - 找出角色23/投票放逐角色23：末轮投中角色23且好人胜即达成；
        - 猎人开枪：死时带走了角色23即达成（活到最后则未触发，判未达成）。
        其余（角色22用药合理与否等）太模糊，留给模型判。
        """
        g = (goal or "").strip()
        name = self._name(cid)
        dead = set(self.ws.deaths or [])
        alive = cid not in dead
        is_wolf = cid in (killers or [])
        voted_wolf = bool((vote_targets or set()) & set(killers or []))
        good_win = ending_key == "good_win"
        if any(k in g for k in ("活到最后", "活着", "存活")):
            return alive, (f"规则判定：{name}{'终局还活着' if alive else '终局已死亡'}，"
                          f"故{'达成' if alive else '未达成'}。")
        if _is_hide_goal(g) and is_wolf:
            return alive, (f"规则判定：{name}是角色23，本局"
                          f"{'活到了最后，未被识破' if alive else '已经死了'}，"
                          f"故{'达成' if alive else '未达成'}。")
        if any(k in g for k in ("找出", "找到", "投出", "放逐", "指认")) and not is_wolf:
            done = bool(voted_wolf and good_win)
            target_name = "、".join(self._name(t) for t in sorted(vote_targets)) or "无人"
            return done, (f"规则判定：{name}指认了{target_name}，"
                         f"好人{'获胜' if good_win else '未获胜'}；"
                         f"{'投中角色23且好人胜' if done else '未同时满足投中角色23且好人胜'}，"
                         f"故{'达成' if done else '未达成'}。")
        if "决斗" in g:
            duel = self.ws.knight_duel or None
            if duel is None:
                return None  # 骑士还没决斗过（跳过/未到时机），留给模型判
            done = duel.get("killed") == "wolf"
            return done, (f"规则判定：{name}第 {duel.get('round')} 轮决斗"
                          f"{self._name(duel.get('target') or '')}，"
                          f"{'对方是角色23，决斗成功' if done else '对方是好人，骑士自己死了'}，"
                          f"故{'达成' if done else '未达成'}。")
        if "开枪" in g:
            shot = None
            for night in (self.ws.wolf_nights or []):
                if night.get("hunter_target"):
                    shot = night.get("hunter_target")
            if shot is None:
                if alive:
                    return False, (f"规则判定：{name}是猎人，活到了最后，"
                                  f"开枪条件未触发，故未达成。")
                return None
            done = shot in (killers or [])
            return done, (f"规则判定：{name}死时开枪带走了{self._name(shot)}，"
                         f"{'是角色23' if done else '不是角色23'}，"
                         f"故{'达成' if done else '未达成'}。")
        return None

    async def _review_goals(self) -> None:
        goals = [(cid, g) for cid, c in self.ws.agents.items()
                 for g in (c.get("goals") or [])]
        if not goals:
            return
        text = "\n".join(f"- {self._name(cid)}（{cid}）：{g}" for cid, g in goals)
        log = "\n".join(f"{i['speaker']}：{i['content']}"
                         for i in self.ws.global_chat_history[-50:])
        # 投票与结局是官方记录（发言记录里没有）：不附这一节，
        # “阵营获胜”这类目标会被判“记录中无投票环节结果”，明明投过票也判错。
        res = self.ws.result or {}
        killers = self.ws.killer_ids()
        _votes = (self.ws.votes or {}) or (
            getattr(self.ws, "last_vote_votes", None) or {})
        _ballots = (self.ws.ballots or {}) or (
            getattr(self.ws, "last_vote_ballots", None) or {})
        vote_lines = [f"- {self._name(v)} 提名 {self._name(t)}"
                      for v, t in _votes.items()]
        for _n, _vs in _ballots.items():
            _yes = [self._name(v) for v, y in _vs.items() if y]
            _w = sum(self.ws.vote_weights.get(v, 1) for v, y in _vs.items() if y)
            vote_lines.append(
                f"- {self._name(_n)}：{_w} 票赞成"
                + (f"（{'、'.join(_yes)}）" if _yes else ""))
        for _nom in (getattr(self.ws, "ct_nominations", None) or []):
            _yes_voters = [self._name(v) for v, y in (_nom.get("ballots") or {}).items() if y]
            _ghosts = [self._name(v) for v, y in (_nom.get("ghost_votes") or {}).items() if y]
            vote_lines.append(
                f"- {self._name(_nom.get('nominator'))} 提名 {self._name(_nom.get('nominee'))}："
                f"{_nom.get('yes', 0)} 票赞成（需 {_nom.get('threshold', 0)} 票）"
                f"{'→ 处决' if _nom.get('executed') else '→ 未处决'}"
                + (f"（赞成：{'、'.join(_yes_voters)}）" if _yes_voters else "")
                + (f"（幽灵票：{'、'.join(_ghosts)}）" if _ghosts else ""))
        for _n, _vs in ((self.ws.ballot_sets.get("undercover") or {})
                        .get("ballots") or {}).items():
            _yes = [self._name(v) for v, y in _vs.items() if y]
            _w = sum(self.ws.vote_weights.get(v, 1) for v, y in _vs.items() if y)
            vote_lines.append(
                f"- {self._name(_n)}（卧底票）：{_w} 票赞成"
                + (f"（{'、'.join(_yes)}）" if _yes else ""))
        voted = res.get("voted")
        voted_list = res.get("voted_list") or ([voted] if voted else [])
        human = [self._name(c) for c in self.actors if self._safe_camp(c) == "human"]
        ghost = [self._name(c) for c in self.actors if self._safe_camp(c) == "ghost"]
        outcome = "\n".join([
            "【投票与结局】（官方记录，可直接作为判定依据）",
            "投票：",
            *(vote_lines or ["- 无人投票"]),
            f"投出：{'、'.join(self._name(a) for a in voted_list) or '无人'}",
            f"{'角色23' if self._is_werewolf() else ('角色21' if self._is_clocktower() else '真凶')}："
            f"{'、'.join(self._name(k) for k in killers) or '未知'}",
            f"{'是否找出全部角色23' if self._is_werewolf() else ('是否处决角色21' if self._is_clocktower() else '是否抓到真凶')}："
            f"{'是' if res.get('caught') else '否'}",
            f"结局：{res.get('ending_key') or '未知'}",
            *([f"卧底：{self._name(res['undercover'])}，"
               f"是否找到卧底：{'是' if res.get('undercover_caught') else '否'}，"
               f"卧底结局：{res.get('undercover_title') or res.get('undercover_ending_key') or '未知'}"]
              if res.get("undercover_ending_key") else []),
            *([] if self._is_werewolf() else
              [f"最终阵营：人 {'、'.join(human) or '无'}；鬼 {'、'.join(ghost) or '无'}"]),
            *([f"阵营胜方：{'人' if res.get('camp_winner') == 'human' else '鬼'}"
               ] if res.get("camp_winner") in ("human", "ghost") else []),
            *([f"丧失投票权：{'、'.join(self._name(c) for c in (self.ws.disqualified or []))}"
               f"（{'白痴翻牌后失去投票权' if (self._is_werewolf() and self.ws.idiot_revealed) else '自爆阵营身份，按手册罚则'}）"
               ] if (self.ws.disqualified or []) else []),
        ])
        # 裁判侧过往教训（只进 judge 提示词，不进任何玩家上下文、不广播）：
        # 教训只讲做法（如"解析失败必须重问一次"），不含本局信息、不含人名。
        _ref_block = getattr(self.ws, "referee_experience_block", "") or ""
        _ref_section = (f"\n\n【裁判过往教训】（之前对局里总结出的做法，只讲怎么做，"
                        f"不含本局信息）\n{_ref_block}") if _ref_block else ""
        _judge_game = ("角色23杀" if self._is_werewolf()
                       else ("血染钟楼" if self._is_clocktower() else "剧本杀"))
        # 不用 f-string：提示词里的 JSON 大括号会被当成插值（ValueError）。
        sys_prompt = ("你是" + _judge_game + "复盘裁判。根据整局记录判断每个角色的任务是否达成。\n"
                      "只看记录里确实发生的事；拿不准判 false；reason 一句话并引用具体发言或行为。\n"
                      '输出 JSON：{"items": [{"character": "角色id", "goal": "任务原文", "done": true, "reason": "..."}]}')
        try:
            r = await llm.do_goal_review(
                sys_prompt,
                f"任务清单：\n{text}\n\n对局记录：\n{log}\n\n{outcome}{_ref_section}",
                category="referee")
        except Exception as e:
            self.game.out(f"⚠️ 任务判定失败：{type(e).__name__}: {e}", "warn")
            return
        items = [i.model_dump() for i in r.items]
        # 规则覆盖：三类目标按官方记录算，不采信模型结论
        votes = self.ws.votes or {}
        ending_key = res.get("ending_key")
        for it in items:
            verdict = self._rule_goal_verdict(
                it.get("character"), it.get("goal"), votes, killers, ending_key)
            if verdict is not None:
                it["done"], it["reason"] = verdict
        self.ws.goal_results = items          # 供评分模块读取
        self.game.out("任务结算", "goals", items=items)

    # ---------- 跨局经验 ----------
    def _load_experience(self) -> None:
        """开局读入过往经验，放进角色上下文（只含公开信息；空库不显示）。

        同时读入裁判侧教训（ws.referee_experience_block）：只给 DM /
        目标评审 judge，绝不进玩家上下文。续跑不重读——两块都随快照恢复。"""
        try:
            import experience as _exp
            path = self.experience_path or _exp.EXPERIENCE_PATH
            block = _exp.load_experience_block(self.script_id, path) if self.script_id else ""
        except Exception as e:
            print(f"  ⚠️ 经验读入失败：{type(e).__name__}: {e}")
            block = ""
        self.ws.experience_block = block
        if block:
            n = block.count("\n- ")
            self.game.out(f"📝 已载入过往经验 {n} 条（只讲方法，不含本局信息）", "system")
        try:
            import referee_experience as _rexp
            rpath = self.referee_experience_path or _rexp.REFEREE_EXPERIENCE_PATH
            rblock = _rexp.load_experience_block(self.script_id, rpath) \
                if self.script_id else ""
        except Exception as e:
            print(f"  ⚠️ 裁判教训读入失败：{type(e).__name__}: {e}")
            rblock = ""
        self.ws.referee_experience_block = rblock
        if rblock:
            n = rblock.count("\n- ")
            self.game.out(f"📝 裁判侧已载入过往教训 {n} 条（只讲做法，不含本局信息）",
                          "system")

    def _record_experience(self) -> None:
        """局后自动提炼经验并写入（规则提炼 + 防泄漏检查；失败不影响结算）。

        玩家侧（方法 + 教训）进 experience.json；裁判侧教训进
        referee_experience.json（同一道 guard，失败只打警告、不影响结算）。
        只在 run() 末尾跑一次（_finish），续跑不重复写。"""
        if not self.script_id:
            return
        mistakes_r = []
        try:
            import experience as _exp
            summary = _exp.summary_from_ws(self.ws, self.script_id, self.room_id)
            # ws 里没有的三个数（投票兜底/公开决策不可用/路线提示次数）
            # 由本局实例计数合并进来；其余出错计数摘要里已从 ws 算好。
            summary.update(self._mistake_stats)
            # vote_hint=none 的局里，发出过的通用路线提示全算错发；
            # 开关开着时是正常提示，不算错。
            if str(summary.get("vote_hint") or "").strip().lower() == "none":
                summary["wrong_hint_count"] = summary.get("route_hints_shown") or 0
                summary["wrong_hint_seqs"] = []
            # A3 计数持久化：私聊计数写进 saves/{room}_stats.json，不依赖
            # R4 教训——回复错位为 0 的局也能查到三个重问计数与终态数。
            # 写失败只返回 None，不影响结算。
            # 用量落盘：本局模型用量（按模型分输入/输出、按角色分）+ 费用预估
            # 一起写进同一份 stats。续跑时把上一段的用量并进来（新实例的
            # 计数器从 0 起，不合并会丢前一段的数）。
            try:
                import pricing as _pricing
                # 已落盘段（阶段边界 _flush_usage 写的）+ 本实例未落盘的增量；
                # 直接拿全量当前计数器再并一次会把已落盘段算两遍。
                _usage = self._usage_total()
                # 本段已并进 _usage，记下水位：随后 _finish 的 _snapshot
                # 再冲量时增量为 0，不重复计。
                self._usage_flushed = llm.normalize_usage(self._room_usage)
                summary["model_usage"] = _usage
                summary["cost_estimate"] = _pricing.estimate_cost(_usage)
            except Exception as e:
                print(f"  ⚠️ 用量落盘失败：{type(e).__name__}: {e}")
            write_whisper_stats(
                self.whisper_stats_dir
                or Path(__file__).resolve().parent / "saves",
                self.room_id, summary)
            guard = _exp.build_guard(self.ws)
            entries = _exp.extract_experience(summary)
            mistakes_p, mistakes_r = _exp.extract_mistakes(summary)
            path = self.experience_path or _exp.EXPERIENCE_PATH
            # 新鲜度：本局里被引用过的“未引用”线索，旧条目即过期，先 retire
            # （再写入本局新提炼的条目；措辞不带时态，过期靠这条规则清）。
            retired = _exp.retire_mentioned(summary, path)
            if retired:
                print(f"  🧹 经验新鲜度：{retired} 条过期“未引用”条目已 retire")
            added, dropped = _exp.store_entries(entries + mistakes_p, path, guard)
            _exp.sync_skill_md(path)
            if added:
                self.game.out(f"📝 本局经验已沉淀 {added} 条（已过防泄漏检查）", "system")
            if dropped:
                print(f"  ⚠️ 经验提炼：{dropped} 条未通过防泄漏检查，已丢弃")
        except Exception as e:
            print(f"  ⚠️ 经验沉淀失败：{type(e).__name__}: {e}")
        # 裁判侧单独 try：它失败不影响玩家侧已写好的沉淀。
        try:
            import referee_experience as _rexp
            if mistakes_r:
                rpath = self.referee_experience_path or _rexp.REFEREE_EXPERIENCE_PATH
                radded, rdropped = _rexp.store_entries(mistakes_r, rpath, guard)
                _rexp.sync_skill_md(rpath)
                if radded:
                    self.game.out(f"📝 本局裁判教训已沉淀 {radded} 条（已过防泄漏检查）",
                                  "system")
                if rdropped:
                    print(f"  ⚠️ 裁判教训提炼：{rdropped} 条未通过防泄漏检查，已丢弃")
        except Exception as e:
            print(f"  ⚠️ 裁判教训沉淀失败：{type(e).__name__}: {e}")

    # ---------- 各阶段 ----------
    async def _do_search(self, times: int = 0) -> None:
        """每人搜多次：随机地点，保证线索上桌率。times<=0 时用密度配置。
        局骰子杀人：有 dice_kill 配置时，每人先选一张地图（楼层），
        本轮只在所选楼层的地点里搜证；无配置时行为不变。"""
        times = self.search_times if times <= 0 else times
        if times <= 0:
            return          # 搜证模块关闭
        dice_cfg = (self.ws.script_meta or {}).get("dice_kill") or {}
        floors = None
        if dice_cfg:
            floors = list(type(self.ws).FLOORS)
            for cid in self.actors:
                if self.stop_flag:
                    break
                if not self._budget_ok(reserve=self._report_reserve):
                    break  # 预算不足：剩余玩家楼层未定，搜证时按随机地点
                try:
                    f = await self.game.agent(cid).decide_floor(floors)
                    self.ws.floor_of[cid] = (f.floor or "").strip() or None
                except Exception as e:
                    print(f"  ⚠️ 选楼层失败：{e}，{self._name(cid)} 楼层未定")
                    self.ws.floor_of[cid] = None
        places = sorted({c.get("place") for c in self.ws.clues.values() if c.get("place")})
        found: List[Tuple[str, str]] = []
        for cid in self.actors:
          for _ in range(max(1, times)):
            if floors and self.ws.floor_of.get(cid):
                # 只在所选楼层的地点里抽；该楼层无地点时回落到全部地点
                fl = self.ws.floor_of[cid]
                scoped = [p for p in places
                          if type(self.ws).floor_of_place(p) == fl]
                pool = scoped if scoped else places
            else:
                pool = places
            place = random.choice(pool) if pool else None
            got = self.ws.search_clue(place, cid)
            if not got:
                continue
            clue_id, c = got
            self.game.out(f"🔍 {self._name(cid)} 在{place or '现场'}搜到线索：{c['name']}",
                          "clue", clue_id=clue_id, holder=cid, public=False,
                          clue=self.game.clue_card(clue_id))
            found.append((cid, clue_id))
        # 搜到的线索是否公开，由持有人自己判断（批量并行决策）
        await self._publish_batch(found)

    def _bag_snapshot(self) -> Dict[str, set]:
        """各角色背包快照：用于算出本轮新发放的线索。"""
        return {cid: set(self.ws.bag_of(cid)) for cid in self.actors}

    def _new_clues(self, before: Dict[str, set]) -> List[Tuple[str, str]]:
        """快照之后新进背包的 (角色, 线索)。"""
        out: List[Tuple[str, str]] = []
        for cid in self.actors:
            for clue_id in self.ws.bag_of(cid):
                if clue_id not in before.get(cid, ()):
                    out.append((cid, clue_id))
        return out

    async def _decide_one(self, cid: str, clue_id: str) -> bool:
        """一条线索的公开决策：返回是否公开。硬规则先行，其余问持有人。

        vis=public 必公开、internal/sealed 永不公开——这两条不经过 agent；
        其余由持有人自己的 agent 判断（公开是否对自己有利）。
        决策调用出错/超时/返回异常时重试一次（与投票重问、私聊重问同一
        模式，只重试一次）；两次都失败才 fail-closed：藏着，并记 warn。
        第一次失败无论重试成败都只记一次 publish_unavailable：重试成功
        时由这里补记（真实理由不触发 _record_publish 的计数），两次都失败
        时由 _record_publish 按“决策不可用”理由记一次，不重复记。
        决策本身是私密的（不进公开对话），只有结果和一句话理由以
        kind="publish" 的记录留给监督者核查——理由里可能含持有人心思，
        不进任何角色的上下文。
        """
        c = self.ws.clues.get(clue_id) or {}
        name = self._name(cid)
        if c.get("internal") or c.get("sealed"):
            return False
        if self.ws.vis_of(clue_id) == "public":
            self._record_publish(cid, clue_id, True, "must_public",
                                 "剧本标为公开线索")
            return True
        key = (cid, clue_id)
        if key in self._publish_decisions:
            return self._publish_decisions[key]
        publish, reason = False, "（决策不可用，默认藏着）"
        failed_once = retry_ok = False
        try:
            d = await self.game.agent(cid).decide_publish(clue_id)
            publish = bool(getattr(d, "publish", False))
            reason = (getattr(d, "reason", "") or "（无理由）")[:80]
        except Exception as e:
            failed_once = True
            print(f"  ⚠️ 公开决策失败（{name}/{clue_id}）：{type(e).__name__}: {e}，重试一次")
            try:
                d = await self.game.agent(cid).decide_publish(clue_id)
                publish = bool(getattr(d, "publish", False))
                reason = (getattr(d, "reason", "") or "（无理由）")[:80]
                retry_ok = True
            except Exception as e2:
                print(f"  ⚠️ 公开决策重试失败（{name}/{clue_id}）：{type(e2).__name__}: {e2}，默认藏着")
        if failed_once and retry_ok:
            # 第一次失败已重试成功：失败仍记一次；两次都失败时理由仍含
            # “决策不可用”，由 _record_publish 记一次，这里不再重复记。
            self._mistake_stats["publish_unavailable"] += 1
        self._publish_decisions[key] = publish
        self._record_publish(cid, clue_id, publish, "agent", reason)
        return publish

    def _record_publish(self, cid: str, clue_id: str, publish: bool,
                        decision: str, reason: str) -> None:
        """公开决策留痕（监督用）：不进角色上下文，不进公开对话。"""
        if "决策不可用" in (reason or ""):
            self._mistake_stats["publish_unavailable"] += 1
        verb = "公开" if publish else "藏着"
        self.game.out(
            f"📋 {self._name(cid)} 决定把线索「{(self.ws.clues.get(clue_id) or {}).get('name', clue_id)}」{verb}（{decision}：{reason}）",
            "publish", clue_id=clue_id, holder=cid, publish=publish,
            decision=decision, reason=reason)

    async def _publish_batch(self, pairs: List[Tuple[str, str]]) -> None:
        """一批线索的公开决策：逐条先过硬规则（必公开/永不公开），
        需要问持有人的并行决策（与 structured_check 同样的 gather 做法）。
        已公开过的跳过；同一条线索只决策一次（续跑重放不再决策）。"""
        todo: List[Tuple[str, str]] = []
        for cid, clue_id in pairs:
            if clue_id in self.ws.public_clues:
                continue
            c = self.ws.clues.get(clue_id) or {}
            if c.get("internal") or c.get("sealed"):
                continue
            if self.ws.vis_of(clue_id) == "public":
                self._record_publish(cid, clue_id, True, "must_public",
                                     "剧本标为公开线索")
                self.ws.show_clue(clue_id, cid)
                self.game.out(self.game.dm.announce_clue(clue_id), "clue",
                              clue_id=clue_id, public=True,
                              clue=self.game.clue_card(clue_id))
                continue
            if (cid, clue_id) in self._publish_decisions:
                if self._publish_decisions[(cid, clue_id)]:
                    self.ws.show_clue(clue_id, cid)
                    self.game.out(self.game.dm.announce_clue(clue_id), "clue",
                                  clue_id=clue_id, public=True,
                                  clue=self.game.clue_card(clue_id))
                continue
            todo.append((cid, clue_id))
        if not todo:
            return
        results = await asyncio.gather(
            *(self._decide_one(cid, clue_id) for cid, clue_id in todo),
            return_exceptions=True)
        for (cid, clue_id), r in zip(todo, results):
            if r is True:
                self.ws.show_clue(clue_id, cid)
                self.game.out(self.game.dm.announce_clue(clue_id), "clue",
                              clue_id=clue_id, public=True,
                              clue=self.game.clue_card(clue_id))

    def _request_clues(self) -> None:
        """模拟玩家回合内找 DM 要线索：问地点，DM 按地点给。"""
        places = sorted({c.get("place") for c in self.ws.clues.values() if c.get("place")})
        if not places:
            return
        # 找 DM 要线索的人数与私聊参数无关（旧代码借 private_pairs+1，
        # 改计时制后给它独立的计数依据：固定 3 人，行为与原来一致）。
        n = min(3, len(self.actors))
        for cid in random.sample(self.actors, n):
            self.game.do_request_clue(random.choice(places), cid)

    async def _structured_check(self) -> None:
        """每轮公聊前的结构化核对（P2）：每人按三栏（路线/死因/时间）各表态一句，
        表态进入公开对话，自由讨论时所有人都能看到。不新增提示文字；
        核对内容来自角色已知的公开线索/地图说明/手上线索。
        五人表态互不依赖，并行生成，不挤占公聊时间。"""
        if not self.actors:
            return
        # 幂等：只给本轮还没有表态的角色生成——续跑重进 public_chat 时
        # 本轮已表态的角色不再重复生成。round 字段是判断依据；
        # build_vote_recap 只读 content/speaker，不受新字段影响。
        done = {(st or {}).get("speaker")
                for st in (getattr(self.ws, "check_statements", None) or [])
                if (st or {}).get("round") == self.ws.round}
        targets = [cid for cid in self.actors if self._name(cid) not in done]
        if not targets:
            return
        results = await asyncio.gather(
            *(self.game.agent(cid).structured_check() for cid in targets),
            return_exceptions=True)
        for cid, stmt in zip(targets, results):
            if isinstance(stmt, Exception):
                print(f"  ⚠️ {self._name(cid)} 核对异常：{stmt}")
                stmt = STRUCTURED_CHECK_FALLBACK
            stmt = str(stmt or "").strip() or STRUCTURED_CHECK_FALLBACK
            self.ws.say(self._name(cid), stmt)
            buf = getattr(self.ws, "check_statements", None)
            if buf is None:
                buf = self.ws.check_statements = []
            buf.append({"speaker": self._name(cid), "content": stmt,
                        "round": self.ws.round})
            self.game.out(f"【{self._name(cid)}·核对】{stmt}", "check",
                          speaker=self._name(cid), agent=cid)
            await self._pause()

    async def _public_chat(self) -> None:
        # 多轮公聊：每轮所有角色依次发言；后一轮能看到前一轮的发言，
        # 讨论会层层推进，而不是每人只说一句就过。
        if self.chat_rounds <= 0:
            return          # 公聊模块关闭
        before_checks = len(getattr(self.ws, "check_statements", []) or [])
        if self._can_continue() and not self._is_werewolf() and not self._is_clocktower():
            await self._structured_check()
        round_checks = list(getattr(self.ws, "check_statements", []) or [])[before_checks:]
        # 首发言人按轮次轮换（run_ju7：3 轮全是 actors[0] 角色06回应角色07）：
        # 本轮发言顺序 = actors 从 (round-1) 处轮转，首位发言者随之轮换。
        order = list(self._alive_actors())
        if len(order) > 1:
            rot = (int(getattr(self.ws, "round", 1)) - 1) % len(order)
            order = order[rot:] + order[:rot]
        first_speech = True
        for rd in range(1, self.chat_rounds + 1):
            if not self._can_continue():
                return
            if self.chat_rounds > 1:
                self.game.out(f"🗣️ 公聊第 {rd}/{self.chat_rounds} 轮", "system")
            for cid in order:
                if not self._can_continue():
                    return
                agent = self.game.agent(cid)
                t = await agent.think()
                self.game.out(t.thought, "thought", agent=cid,
                              speaker=self._name(cid), suspect=t.suspect,
                              relation=t.relation)
                # P2 第二轮：本轮首位自由发言者必须先回应一条他人的核对
                # 表态（R1/R3 路线优先，R2 死因/毒物优先）或一条经验条目；
                # 不是再加提示文字，而是把要回应的那条原话写进他的发言指令里。
                extra = None
                if first_speech:
                    first_speech = False
                    extra, info = pick_respond_target(
                        cid, self._name(cid), round_checks,
                        getattr(self.ws, "experience_block", ""), self.script_id,
                        round_no=int(getattr(self.ws, "round", 1)))
                    if extra and info:
                        self.respond_targets.append({
                            "round": self.ws.round, "speaker": self._name(cid),
                            "target": info.get("target"), "quote": info.get("quote"),
                            "kind": info.get("kind")})
                reply = await agent.speak(extra=extra)
                self.ws.say(self._name(cid), reply)
                self.game.out(f"【{self._name(cid)}】：{reply}", "speech",
                              speaker=self._name(cid), agent=cid)
                await self._pause()

        if self.do_ask:
            for _ in range(self.ask_times):
                if not self._can_continue():
                    break
                await self._one_ask()

        # 每轮抽一次图谱：每个角色的关系网都从这个全局图里按可见性过滤
        if self.do_graph and self._budget_ok():
            await self._extract_graph()

    async def _extract_graph(self) -> None:
        lines = "\n".join(f"{i['speaker']}：{i['content']}"
                           for i in self.ws.global_chat_history[-14:])
        if not lines.strip():
            return
        try:
            g = await llm.do_graph_extract(lines, category="referee")
            n, e = self.ws.add_graph(g)
            if n or e:
                self.game.out(f"🕸️ 关系图谱更新：+{n} 节点 +{e} 条边", "graph")
        except Exception as ex:
            self.game.out(f"⚠️ 图谱抽取失败：{type(ex).__name__}", "warn")

    async def _one_ask(self) -> None:
        alive = self._alive_actors()
        if len(alive) < 2:
            return
        asker, target = random.sample(alive, 2)
        q = random.choice(QUESTIONS_CLOCKTOWER if self._is_clocktower()
                          else (QUESTIONS_WEREWOLF if self._is_werewolf() else QUESTIONS))
        self.ws.say(self._name(asker), f"（质询 {self._name(target)}）{q}")
        self.game.out(f"❓{self._name(asker)} 质询 {self._name(target)}：{q}", "speech",
                      speaker=self._name(asker), agent=asker, ask_target=target)
        self.ws.record_ask(target, q, asker=asker)
        reply = await self.game.agent(target).answer(q)
        self.ws.say(self._name(target), reply)
        self.game.out(f"【{self._name(target)}】：{reply}", "speech",
                      speaker=self._name(target), agent=target)

    async def _director_phase(self, phase: str) -> None:
        """让裁判按流程数据库执行该轮该阶段的 dm_steps。"""
        if not self.director:
            return
        try:
            res = await self.director.run_phase(self.ws.round, phase)
            if res.get("executed"):
                self.game.out(
                    f"🎬【裁判】第 {self.ws.round} 轮 {phase}：执行 {len(res['executed'])} 个编排步骤",
                    "system", director=True)
        except Exception as e:
            self.game.out(f"⚠️ 裁判编排失败：{type(e).__name__}: {e}", "warn")

    def _flush_camps(self) -> None:
        """播报阵营转换（手册：主持人每轮公布各阵营人数，不公布名单）。"""
        ws = self.ws
        if not ws.rules.get("use_camp"):
            ws.camp_events.clear()
            return
        for ev in ws.camp_events:
            who = ev["name"]
            if ev["changed"]:
                self.game.out(f"🔄【阵营】{who} 拿到「{ev['clue']}」，阵营 {ev['reason']}。"
                              f"（私下信息，他人不知）", "camp", actor=ev["actor"],
                              camp=ev["to"], changed=True)
            elif "真凶" in ev["reason"]:
                self.game.out(f"🔄【阵营】{who} 拿到「{ev['clue']}」，但"
                              f"{ev['reason']}。", "camp", actor=ev["actor"],
                              camp=ws.camp_of(ev["actor"]), changed=False)
        if ws.camp_events:
            counts = ws.camp_counts()
            self.game.out(f"📊【主持人】当前阵营人数：人 {counts['human']} / 鬼 {counts['ghost']}"
                          f"（不公布名单）", "camp", counts=counts)
        ws.camp_events.clear()

    # 示例剧本 C自爆检出（保守版）：只罚明确的第一人称自认。
    # 命中：“我就是鬼/我是鬼/我是鬼阵营”、“我就是凶手/我是真凶”、“真凶就是我”。
    # 不罚：第三人称（“他就是凶手”）、怀疑（“我怀疑他是鬼”）、暗示反讽。
    _SELF_REVEAL_PATTERNS = (
        re.compile(r"我(就是|是)(鬼|凶手|真凶)"),
        re.compile(r"(真凶|凶手|鬼)就是我"),
    )

    def _check_self_reveal(self) -> List[str]:
        """扫描公开对话，检出自爆者并记入 ws.disqualified（丧失投票权）。
        只对 use_camp 剧本生效；发现即罚，罚的是之后轮次的投票权，
        已投出的票不追回。返回新检出的角色 id 列表。"""
        if not self.ws.rules.get("use_camp"):
            return []
        newly = []
        for h in (self.ws.global_chat_history or []):
            speaker = h.get("speaker", "")
            content = h.get("content", "") or ""
            if not content:
                continue
            cid = None
            for a in self.actors:
                if self._name(a) == speaker:
                    cid = a
                    break
            if cid is None or cid in (self.ws.disqualified or []):
                continue
            if any(p.search(content) for p in self._SELF_REVEAL_PATTERNS):
                self.ws.disqualified.append(cid)
                newly.append(cid)
                self.game.out(
                    f"🚫【主持人】{speaker} 自爆阵营身份，按手册丧失投票权。",
                    "system", actor=cid)
        return newly

    # 私聊兜底台词：结构化选目标失败时用，不复用 QUESTIONS（那是质询的问题池）。
    _WHISPER_FALLBACK = "刚才公聊里你说的那句，我想私下再问问你——你当时到底在哪？"

    async def _private_chat(self) -> None:
        """计时制自由配对私聊：按时间跑，不按对数。

        循环直到私聊时限到（做完当前一来回再收尾）：
        - 发言者轮换：最久没发言的优先，不让一个人连占；
        - 发言者一次结构化调用定出目标+内容（候选名单 + 本轮已聊 pair 记录，
          鼓励换目标），目标 reply_whisper 回复；一对之间可以多轮来回；
        - 同一对连续 2 次后强制换目标（提示里压一句 + 代码兜底）。
        可见性：记录走 kind="whisper"（frm/to=角色 id），观战者全看、
        坐席玩家只看自己参与的 pair（Game._can_see / Room._visible）。
        记忆隔离：发起方的话进发起方自己的私有记忆，回复进双方各自的记忆；
        _context 永远不读 ws.private_chat 全量历史。
        """
        if len(self.actors) < 2 or not self._budget_ok():
            return
        if self.private_time_limit <= 0:
            return          # 私聊模块关闭（0=跳过）
        deadline = time.monotonic() + self.private_time_limit
        started = time.monotonic()
        # 本轮状态只放局部变量（不进 WorldState；快照在阶段边界落，
        # 崩在中途整段重放、时钟重开）。
        spoke_idx = {cid: -1 for cid in self.actors}   # 上次发言的轮次序号
        pair_counts: Dict[Tuple[str, str], int] = {}   # (发起方, 目标) -> 次数
        last_target: Dict[str, Tuple[str, int]] = {}   # 发起方 -> (目标, 连续次数)
        participants = set()
        exchanges = 0
        tick = 0
        # A2 称呼错位检测用：全部玩家名字（判定口径复用 experience 的
        # vocative_mismatch，与局后计数完全一致）。
        import experience as _exp
        all_names = [self._name(c) for c in self.actors]
        while time.monotonic() < deadline:
            if self.stop_flag or not self._budget_ok():
                break
            # 发言者：最久没发言的优先（序号最小），同序号按 actors 顺序
            a = min(self.actors, key=lambda c: (spoke_idx[c], self.actors.index(c)))
            others = [o for o in self.actors if o != a]
            chatted = [f"{self._name(x)}→{self._name(y)}×{n}"
                       for (x, y), n in sorted(pair_counts.items())]
            avoid = (last_target.get(a) or (None, 0))[0]
            choice = await self.game.agent(a).choose_whisper(
                [{"id": o, "name": self._name(o)} for o in others], chatted,
                avoid_target=avoid)
            b, content = None, ""
            if choice is not None:
                if choice.target in others:
                    b = choice.target
                content = (choice.content or "").strip()
            if b is None or not content:
                # 选目标失败：目标取本轮和发起方聊得最少的人，内容用兜底台词
                b = min(others, key=lambda o: (pair_counts.get((a, o), 0),
                                               self.actors.index(o)))
                if not content:
                    content = self._WHISPER_FALLBACK
            # 同一对连续 2 次后强制换目标：提示已压一句，这里是代码兜底。
            # 换目标必须重问一次模型：写给旧目标的话不能原样发给新目标
            # （称呼/所指会对不上人）。重问最多一次，avoid_target 设为刚用过
            # 的目标；重问失败、仍选旧目标或内容为空时，新目标配通用兜底
            # 台词（不带人名、不带具体所指、不编造线索）。
            prev, streak = last_target.get(a, (None, 0))
            if b == prev and streak >= 2:
                alts = [o for o in others if o != prev]
                if alts:
                    new_b = min(alts, key=lambda o: (pair_counts.get((a, o), 0),
                                                     self.actors.index(o)))
                    retry = await self.game.agent(a).choose_whisper(
                        [{"id": o, "name": self._name(o)} for o in others], chatted,
                        avoid_target=prev)
                    if (retry is not None and retry.target in others
                            and retry.target != prev
                            and (retry.content or "").strip()):
                        b, content = retry.target, retry.content.strip()
                    else:
                        b, content = new_b, self._WHISPER_FALLBACK
            # A2 提问侧称呼错位检测+重问：内容开头称呼的人应为目标本人。
            # 命中时重问一次模型（明确告诉它在问谁，目标不变），绝不改写正文
            # ——整段话的“你”指的都是叫错的那个人，改称呼会造假话（run 3
            # seq 262/120 已证伪）。重问失败/换了目标/内容为空时保留原内容。
            if _exp.vocative_mismatch(content, {self._name(a), self._name(b)}, all_names):
                self._mistake_stats["mismatch_detected"] += 1
                try:
                    retry2 = await self.game.agent(a).choose_whisper(
                        [{"id": o, "name": self._name(o)} for o in others], chatted,
                        address_name=self._name(b))
                except Exception:
                    retry2 = None
                if (retry2 is not None and retry2.target == b
                        and (retry2.content or "").strip()):
                    self._mistake_stats["reask_done"] += 1
                    content = retry2.content.strip()
                    if _exp.vocative_mismatch(content, {self._name(a), self._name(b)},
                                              all_names):
                        self._mistake_stats["reask_still_mismatch"] += 1
            # A3 提问侧改投：重问仍错位时，把目标改成正文开头实际称呼的人，
            # 正文一字不动。重问已给过模型一次把话写对的机会；改投不花 LLM
            # 调用、不改写正文——_vocative_mismatch 返回的正是被称呼的第三
            # 方名字（run 4 的 5 条全是“问该隐、开头叫瑟西/莉莉丝”，正文整
            # 段的“你”指的都是被叫的那个人，改投后记录的目标与正文一致，
            # 离线复现 5/5 可改投）。找不到有效改投对象时保留原目标。
            addressed = _exp.vocative_mismatch(
                content, {self._name(a), self._name(b)}, all_names)
            if addressed:
                _by_name = {self._name(c): c for c in self.actors}
                new_b = _by_name.get(addressed)
                if new_b is not None and new_b != a and new_b != b:
                    b = new_b
                    self._mistake_stats["ask_retargeted"] += 1
            # 发起：进全量 pair 历史（裁判/复盘用）+ 发起方自己的私有记忆
            self.ws.whisper(a, b, self._name(a), content)
            self.game.agent(a).note_whisper_sent(self._name(b), content)
            self.game.out(f"🔒 {self._name(a)} 私下问 {self._name(b)}：{content}", "whisper",
                          frm=a, to=b)
            reply = await self.game.agent(b).reply_whisper(content, from_name=self._name(a))
            # A2 回复侧称呼错位检测+重问：开头称呼的人应为提问者本人。
            # 命中时重问一次模型（明确告诉它在回谁），重问结果直接采用——
            # 即使仍错位也不改写、不循环。重问失败时保留首次回复。
            if _exp.vocative_mismatch(reply, {self._name(a), self._name(b)}, all_names):
                self._mistake_stats["mismatch_detected"] += 1
                try:
                    reply = await self.game.agent(b).reply_whisper_reask(self._name(a))
                    self._mistake_stats["reask_done"] += 1
                    if _exp.vocative_mismatch(reply, {self._name(a), self._name(b)},
                                              all_names):
                        self._mistake_stats["reask_still_mismatch"] += 1
                except Exception:
                    pass
            self.ws.whisper(a, b, self._name(b), reply)
            self.game.agent(a).note_whisper_reply(self._name(b), reply)
            self.game.out(f"🔒 {self._name(b)} 私下答：{reply}", "whisper", frm=b, to=a)
            pair_counts[(a, b)] = pair_counts.get((a, b), 0) + 1
            last_target[a] = (b, streak + 1 if b == prev else 1)
            spoke_idx[a] = tick
            spoke_idx[b] = tick
            tick += 1
            participants.add(a)
            participants.add(b)
            exchanges += 1
            await self._pause()
        seconds = time.monotonic() - started
        self.private_stats.append({
            "round": self.ws.round, "exchanges": exchanges,
            "participants": sorted(participants),
            "pairs": {f"{x}->{y}": n for (x, y), n in sorted(pair_counts.items())},
            "seconds": round(seconds, 1),
        })
        self.game.out(
            f"🔒 私聊结束：本轮 {exchanges} 次私下来回，{len(participants)} 人参与，"
            f"用时 {seconds:.0f} 秒（时限 {int(self.private_time_limit)} 秒）",
            "system")


    def _vote_config(self) -> Dict:
        """本局投票配置（读 DB vote_rules 的 extra_json）：
        {
          "targets": 须指认的目标列表（默认全部凶手）,
          "first_nominator": 先提名人（默认空）,
          "vote_weights": {角色 id: 赞成票权重}（默认全部 1，如警察 2 票）,
          "ballots": [{kind, targets, label}]（多票本，如黑议会；空 = 单张真凶票）,
          "nomination_exclude": [不得被提名的角色 id]（如警察）,
          "chair": 议会长角色 id（黑议会，默认空）。
        }
        没有裁判或读不到时返回默认配置。
        """
        targets = self.ws.killer_ids()
        first = ""
        weights: Dict[str, int] = {}
        ballots: List[Dict] = []
        nom_exclude: List[str] = []
        chair = ""
        try:
            if self.director is not None:
                cfg = self.director.vote_config(self.ws.round, self.rounds) or {}
                t = [x for x in (cfg.get("vote_targets") or []) if x in self.ws.agents]
                if t:
                    targets = t
                f = cfg.get("first_nominator") or ""
                if f in self.ws.agents:
                    first = f
                w = cfg.get("vote_weights") or {}
                weights = {k: int(v) for k, v in w.items()
                           if k in self.ws.agents and int(v) > 1}
                b = cfg.get("ballots") or []
                ballots = [x for x in b if isinstance(x, dict)
                           and (x.get("kind") or "killer") in ("killer", "undercover")]
                ne = cfg.get("nomination_exclude") or []
                nom_exclude = [x for x in ne if x in self.ws.agents]
                c = cfg.get("chair") or ""
                if c in self.ws.agents:
                    chair = c
        except Exception:
            pass
        return {"targets": targets, "first_nominator": first,
                "vote_weights": weights, "ballots": ballots,
                "nomination_exclude": nom_exclude, "chair": chair}

    def _vote_budget_reserve(self, kind: str) -> int:
        """本轮投票的预算预留：汇报预留 + 逼供预留（沧海 6 次，仅真凶票）。
        逼供在提名循环内触发，预留保证它不挤占表决与汇报预算。"""
        r = self._report_reserve
        if kind == "killer" and self.ws.rules.get("interrogation") \
                and self.ws.first_nominator:
            r += 6
        return r

    def _ballot_fallback(self, nominee: str, voter: str,
                         bset: Optional[Dict] = None) -> bool:
        """预算耗尽时的确定性表决兜底：只投自己提名的人，不投其他人。

        有据可依（自己的提名就是自己的判断），不编造第一候选人；
        计入 fallback_votes（模型没参与的表决）。bset 给定时写该票的
        记录（多票本的卧底票），不给时写扁平字段（真凶票）。返回 yes。
        """
        votes = (bset or {}).get("votes") if bset is not None else self.ws.votes
        my_nomination = (votes or {}).get(voter)
        yes = bool(my_nomination) and my_nomination == nominee
        if bset is not None:
            bset.setdefault("ballots", {}).setdefault(nominee, {})[voter] = yes
        else:
            self.ws.ballot(nominee, voter, yes)
        self._mistake_stats["fallback_votes"] += 1
        self.game.out(
            f"🗳️ {self._name(voter)} {'赞成' if yes else '不赞成'}"
            f"投 {self._name(nominee)}：（预算耗尽，按提名兜底）",
            "ballot", voter=voter, target=nominee, vote=yes,
            reason="（预算耗尽，按提名兜底）", fallback=True)
        return yes

    async def _vote(self) -> None:
        """逐个提名、逐个表决，最后按票数取前 n 名。

        1. 提名：每人调一次 decide_vote，记入该票的 votes；去重后成
           nominees（先提名人的提名排第一）。
        2. 表决：按 nominees 顺序逐个表决；除被提名人本人外每人调一次
           decide_ballot，记入该票的 ballots。预算耗尽时剩余表决按确定性
           兜底（只投自己提名人、不投其他人），绝不静默 0 票。
        3. 平票重投：仅第 n 名处平票时触发（见 _tie_revote）。
        特殊规则（见 _vote_config / vote_rules extra_json）：
        - vote_weights：角色 id -> 赞成票权重（如警察 2 票），只加权赞成票；
        - ballots：多票本（如黑议会）按配置逐张投，真凶票后卧底票，且
          卧底候选排除真凶票的投出者；
        - nomination_exclude：不得被提名的角色 id（如警察）。
        真凶票同步写扁平字段（ws.votes/ballots/nominees）以兼容旧流程；
        各票的完整记录在 ws.ballot_sets[kind]。
        幂等：已提名 / 已表决的跳过不重做——续跑重进 vote 时只补没做的。
        投票只受预算约束，不受轮内时间约束；预算只留汇报预留。
        """
        cfg = self._vote_config()
        targets = cfg["targets"]
        self.ws.vote_targets = targets
        self.ws.first_nominator = cfg["first_nominator"]
        self.ws.vote_weights = cfg["vote_weights"]
        self.ws.chair_id = cfg.get("chair") or ""
        ballots_cfg = cfg.get("ballots") or []
        if not ballots_cfg:
            label = "角色23" if self._is_werewolf() else "真凶"
            await self._vote_one("killer", targets, label,
                                 nomination_exclude=cfg["nomination_exclude"])
            await self._tie_revote("killer", targets,
                                   n_override=1 if self._is_werewolf() else None)
            return
        # 多票本：按 ballots 配置逐张投（真凶票须在卧底票之前）。
        # 卧底候选排除真凶票的投出者：先算出真凶票的目标（供 _accused_list 用）。
        killer_targets = list(targets)
        for b in ballots_cfg:
            if (b.get("kind") or "killer") == "killer":
                bt0 = [x for x in (b.get("targets") or []) if x in self.ws.agents]
                if bt0:
                    killer_targets = bt0
                break
        for b in ballots_cfg:
            kind = b.get("kind") or "killer"
            bt = [x for x in (b.get("targets") or []) if x in self.ws.agents]
            if not bt:
                bt = targets
            label = b.get("label") or ("卧底" if kind == "undercover" else "真凶")
            exclude = set()
            if kind != "killer":
                # 卧底候选排除真凶票的投出者（手册：真凶和卧底不可能是同一人）。
                exclude = set(self._accused_list("killer", killer_targets))
            await self._vote_one(kind, bt, label, exclude=exclude,
                                 nomination_exclude=cfg["nomination_exclude"])
            await self._tie_revote(kind, bt)

    def _accused_list(self, kind: str, targets: List[str]) -> List[str]:
        """某张票的最终投出者（与 memory_store.reveal() 同口径）：
        前 n 名 + 先提名人的提名（仅真凶票）；平票“双双出局”时为平票者全员。
        """
        tie = (self.ws.tie_revote or {}).get(kind) or {}
        if tie.get("resolved_by") == "double_out":
            return list(tie.get("tied") or [])
        n = max(1, len(targets))
        top = self.ws.tally_top(n, kind)
        first_pick = None
        if kind == "killer":
            first_pick = (self.ws.votes.get(self.ws.first_nominator)
                          if self.ws.first_nominator else None)
        accused = list(top)
        if first_pick and first_pick not in accused:
            accused.append(first_pick)
        return accused

    async def _vote_one(self, kind: str, targets: List[str], label: str,
                        exclude: Optional[Set[str]] = None,
                        nomination_exclude: Optional[List[str]] = None) -> Dict:
        """一张票的完整流程：提名 + 逐个表决。

        kind="killer" 时同步写扁平字段（ws.votes/ballots/nominees）；
        各票记录存 ws.ballot_sets[kind]。label 只用于展示（真凶/卧底）。
        exclude：不得成为该票候选的角色（如卧底票排除真凶票投出者）；
        nomination_exclude：不得被提名的角色（如警察）。
        幂等：从 ws.ballot_sets[kind] 恢复已做部分，只补没做的。
        """
        exclude = set(exclude or ())
        nomination_exclude = set(nomination_exclude or ())
        bset = self.ws.ballot_sets.get(kind) or {}
        if kind == "killer" and not bset.get("votes") and self.ws.votes:
            # 兼容：扁平字段已有提名（如测试预置 / 旧快照恢复）但 ballot_sets 为空
            bset = {"votes": dict(self.ws.votes),
                    "nominees": list(self.ws.nominees or []),
                    "ballots": {k: dict(v)
                                for k, v in (self.ws.ballots or {}).items()},
                    "targets": list(targets),
                    "first_nominator": self.ws.first_nominator or ""}
        bset = {
            "votes": dict(bset.get("votes") or {}),
            "nominees": list(bset.get("nominees") or []),
            "ballots": {k: dict(v) for k, v in (bset.get("ballots") or {}).items()},
            "targets": list(targets),
            "first_nominator": (self.ws.first_nominator
                                if kind == "killer" else ""),
        }
        order = list(self._alive_actors())
        first = bset["first_nominator"]
        if first in order:
            order.remove(first)
            order.insert(0, first)
        # --- 1. 提名 ---
        for cid in order:
            if cid in bset["votes"]:
                continue
            # 示例剧本 C自爆罚则：丧失投票权者不提名（提名是表决的前置步骤，一并跳过）
            if cid in (self.ws.disqualified or []):
                continue
            if self.stop_flag:
                return bset
            if not self._budget_ok(reserve=self._vote_budget_reserve(kind)):
                break  # 预算只剩汇报预留：停止提名，仍可对已有提名人表决
            others = [{"id": o, "name": self._name(o)} for o in self._alive_actors()
                      if o != cid and o not in exclude
                      and o not in nomination_exclude]
            if not others:
                continue
            v = await self.game.agent(cid).decide_vote(
                others, ballot_kind=kind)
            if getattr(v, "fallback", False):
                self._mistake_stats["fallback_votes"] += 1
            bset["votes"][cid] = v.suspect
            self.game.out(
                f"🗳️ {self._name(cid)} 提名 {self._name(v.suspect)}"
                f"（{label}票）：{v.reason}",
                "vote", voter=cid, target=v.suspect, reason=v.reason,
                confidence=v.confidence,
                fallback=bool(getattr(v, "fallback", False)))
            # 示例剧本 B逼供：先提名人（侦探）直指凶手时立即触发（手册：随后全体投票）。
            if (kind == "killer" and cid == self.ws.first_nominator
                    and self.ws.rules.get("interrogation")
                    and not (self.ws.interrogation or [])):
                target = bset["votes"].get(cid)
                if target and target in self.ws.killer_ids():
                    self.game.out("🔍 侦探直指凶手，当场宣布，进入逼供环节", "system")
                    await self._interrogate(questioner=cid, target=target)
            await self._pause()
        seen: List[str] = []
        for cid in order:
            t = bset["votes"].get(cid)
            if t and t not in seen:
                seen.append(t)
        bset["nominees"] = seen
        if kind == "killer":
            self.ws.votes = bset["votes"]
            self.ws.nominees = seen
            self.ws.vote_targets = list(targets)
            self.ws.first_nominator = first
        self.ws.ballot_sets[kind] = bset
        if not seen:
            self.game.out(f"🗳️ 无人提名，本轮无表决（{label}票）", "warn")
            return bset
        # 逼供兜底：续跑重进时先提名人已提名（循环内跳过），若其提名是凶手且
        # 逼供未发生，在表决前补触发一次（顺序略晚于手册，但不断局）。
        if (kind == "killer" and self.ws.rules.get("interrogation")
                and not (self.ws.interrogation or [])):
            _ft = bset["votes"].get(self.ws.first_nominator)
            if _ft and _ft in self.ws.killer_ids():
                self.game.out("🔍 侦探直指凶手，当场宣布，进入逼供环节", "system")
                await self._interrogate(questioner=self.ws.first_nominator,
                                        target=_ft)
        # --- 2. 表决 ---
        for nominee in seen:
            if self.stop_flag:
                return bset
            nominator = next((c for c in order
                              if bset["votes"].get(c) == nominee), None)
            nom_name = self._name(nominator) if nominator else ""
            done = set(bset["ballots"].get(nominee, {}))
            yes_so_far = sum(self.ws.vote_weights.get(v, 1)
                             for v, y in bset["ballots"].get(nominee, {}).items()
                             if y)
            total_so_far = len(done)
            for voter in self._alive_actors():
                if voter == nominee or voter in done:
                    continue
                # 示例剧本 C自爆罚则：丧失投票权者不表决
                if voter in (self.ws.disqualified or []):
                    continue
                if self.stop_flag:
                    return bset
                if not self._budget_ok(reserve=self._vote_budget_reserve(kind)):
                    yes = self._ballot_fallback(nominee, voter, bset)
                    total_so_far += 1
                    yes_so_far += self.ws.vote_weights.get(voter, 1) if yes else 0
                    continue
                tally_txt = (f"已表决 {total_so_far} 人，赞成 {yes_so_far} 票"
                             if total_so_far else "")
                b = await self.game.agent(voter).decide_ballot(
                    {"id": nominee, "name": self._name(nominee)},
                    nominator_name=nom_name, tally_so_far=tally_txt,
                    vote_weight=self.ws.vote_weights.get(voter, 1),
                    ballot_kind=kind)
                if getattr(b, "fallback", False):
                    self._mistake_stats["fallback_votes"] += 1
                bset["ballots"].setdefault(nominee, {})[voter] = bool(b.vote)
                total_so_far += 1
                yes_so_far += self.ws.vote_weights.get(voter, 1) if b.vote else 0
                self.game.out(
                    f"🗳️ {self._name(voter)} {'赞成' if b.vote else '不赞成'}"
                    f"投 {self._name(nominee)}（{label}票）：{b.reason}",
                    "ballot", voter=voter, target=nominee, vote=bool(b.vote),
                    reason=b.reason, fallback=bool(getattr(b, "fallback", False)))
                await self._pause()
            # 小结用本轮本地累计的 yes_so_far：ws.ballot_counts(kind) 在此时
            # 读的还是旧 ballots（ws.ballot_sets[kind] 在循环结束后才更新），
            # 会全显示 0 票（034351f0 实测：实际 3/3/6，小结全 0）。
            self.game.out(
                f"🗳️ 表决小结（{label}票）：{self._name(nominee)} 得 "
                f"{yes_so_far} 票赞成",
                "system")
        if kind == "killer":
            self.ws.ballots = bset["ballots"]
        self.ws.ballot_sets[kind] = bset
        return bset

    async def _tie_revote(self, kind: str, targets: List[str],
                          n_override: Optional[int] = None) -> None:
        """平票重投：仅当第 n 名处平票时触发（n = 目标数）。

        重投人 = 首轮表决中对所有平票者都投了 no（或未表决）的玩家
        （平票者本人除外），两轮共用同一集合；单选 decide_vote
        （候选 = 平票者）；最多 2 轮，每轮重算平票者集合（只缩小，不扩展
        到重投范围外的候选人）；重投票数替代首轮票数（仅平票者）。
        2 轮仍平：真凶票按最早提名回落；卧底票按手册“双双出局”。
        无重投人时直接按上述默认处理。结果记 ws.tie_revote[kind]。
        预算耗尽时重投人用确定性兜底（首轮提名在平票者中则投它，否则弃权）。
        """
        if self.stop_flag:
            return
        # 角色23杀放逐只取第 1 名：平票看第 1 名处（targets 是全部角色23，n 不能取狼数）。
        n = max(1, n_override) if n_override else max(1, len(targets))
        counts = self.ws.ballot_counts(kind)
        if not counts:
            return
        ranked = sorted(counts.items(), key=lambda kv: -kv[1])
        if len(ranked) <= n:
            return
        c_n = ranked[n - 1][1]
        if c_n <= 0 or c_n != ranked[n][1]:
            return
        tied = [k for k, v in counts.items() if v == c_n]
        _, nominees = self.ws._ballots_for(kind)
        order = {x: i for i, x in enumerate(nominees)}
        tied.sort(key=lambda k: order.get(k, 1 << 30))
        # 重投人（按首轮表决算一次，两轮共用同一集合）。
        ballots, _ = self.ws._ballots_for(kind)
        voters = [v for v in self._alive_actors()
                  if v not in tied
                  and v not in (self.ws.disqualified or [])
                  and all(not (ballots.get(t) or {}).get(v, False) for t in tied)]
        rounds: List[Dict] = []
        resolved_by = "earliest_nomination"
        double_out = (kind == "undercover")  # 黑议会手册：平票则再投或双双出局
        if not voters:
            resolved_by = "double_out" if double_out else "earliest_nomination"
        else:
            for rnd in range(2):
                if self.stop_flag:
                    return
                picks: Dict[str, Optional[str]] = {}
                for voter in voters:
                    if self.stop_flag:
                        return
                    my_nom = ((self.ws.ballot_sets.get(kind) or {})
                              .get("votes") or {}).get(voter)
                    if not self._budget_ok(reserve=self._vote_budget_reserve(kind)):
                        picks[voter] = my_nom if my_nom in tied else None
                        if picks[voter] is not None:
                            # 确定性兜底投了一票才计 fallback；弃权不是表决，不计
                            self._mistake_stats["fallback_votes"] += 1
                        continue
                    cands = [{"id": t, "name": self._name(t)} for t in tied]
                    v = await self.game.agent(voter).decide_vote(
                        cands, ballot_kind=kind, revote=True)
                    if getattr(v, "fallback", False):
                        self._mistake_stats["fallback_votes"] += 1
                    pick = v.suspect if v.suspect in tied else None
                    if pick is None:
                        pick = my_nom if my_nom in tied else None
                    picks[voter] = pick
                    if pick:
                        self.game.out(
                            f"🗳️ {self._name(voter)} 平票重投"
                            f"（第 {rnd + 1} 轮）：{self._name(pick)}",
                            "ballot", voter=voter, target=pick,
                            fallback=bool(getattr(v, "fallback", False)))
                    else:
                        # 弃权不是表决：只留一条系统记录，不计入 ballot 统计
                        self.game.out(
                            f"🗳️ {self._name(voter)} 平票重投"
                            f"（第 {rnd + 1} 轮）：弃权",
                            "system")
                    await self._pause()
                rounds.append({"voters": list(voters), "picks": dict(picks)})
                if all(p is None for p in picks.values()):
                    # 全部弃权：重投无信息，不改票数，直接按默认处理
                    resolved_by = "double_out" if double_out else "earliest_nomination"
                    break
                # 重投票数替代首轮票数（仅平票者）。
                for t in tied:
                    ballots[t] = {v: (p == t) for v, p in picks.items()}
                counts = self.ws.ballot_counts(kind)
                # 平票者集合只会缩小（不扩展到重投范围外的候选人）。
                top_in_tied = max(counts.get(t, 0) for t in tied)
                new_tied = [t for t in tied if counts.get(t, 0) == top_in_tied]
                if len(new_tied) == 1:
                    resolved_by = "revote"
                    break
                tied = new_tied
                self.game.out(
                    f"🗳️ 平票重投第 {rnd + 1} 轮仍平票："
                    f"{'、'.join(self._name(t) for t in tied)}",
                    "system")
            else:
                # 2 轮都平。
                if double_out:
                    resolved_by = "double_out"
        self.ws.tie_revote[kind] = {
            "tied": tied, "rounds": rounds, "resolved_by": resolved_by}
        self.game.out(
            f"🗳️ 平票重投（{kind}）：平票者 "
            f"{'、'.join(self._name(t) for t in tied)}，结果：{resolved_by}",
            "system")

    async def _trust_vote(self) -> None:
        """东方之星号 R1 信任/怀疑票：每人一次调用出两票（信任 + 怀疑），
        存 ws.trust_votes。只进手册计分，绝不进 reveal() / 目标复盘 / 评分推理维。
        幂等：已有记录的玩家跳过。预算耗尽时剩余玩家记缺席，不编造，不断局。"""
        if self.stop_flag:
            return
        for cid in self.actors:
            if cid in (self.ws.trust_votes or {}):
                continue
            if self.stop_flag:
                return
            if not self._budget_ok(reserve=self._report_reserve):
                break  # 预算只剩汇报预留：记缺席，不断局
            others = [{"id": o, "name": self._name(o)} for o in self.actors if o != cid]
            if not others:
                continue
            v = await self.game.agent(cid).decide_trust_vote(others)
            if getattr(v, "fallback", False):
                self._mistake_stats["fallback_votes"] += 1
            self.ws.trust_votes[cid] = {"trust": v.trust or "",
                                         "suspect": v.suspect or ""}
            if v.trust and v.suspect:
                self.game.out(
                    f"🗳️ {self._name(cid)} 信任 {self._name(v.trust)}、"
                    f"怀疑 {self._name(v.suspect)}：{v.reason}",
                    "trust_vote", voter=cid, trust=v.trust, suspect=v.suspect,
                    reason=v.reason,
                    fallback=bool(getattr(v, "fallback", False)))
            else:
                self.game.out(
                    f"🗳️ {self._name(cid)} 信任/怀疑票缺席：{v.reason}",
                    "trust_vote", voter=cid, trust="", suspect="",
                    reason=v.reason,
                    fallback=bool(getattr(v, "fallback", False)))
            await self._pause()
        tv = self.ws.trust_votes or {}
        if tv:
            from collections import Counter
            tc = Counter(x.get("trust") for x in tv.values() if x.get("trust"))
            sc = Counter(x.get("suspect") for x in tv.values() if x.get("suspect"))
            top_t = tc.most_common(1)[0][0] if tc else None
            top_s = sc.most_common(1)[0][0] if sc else None
            self.game.out(
                f"🗳️ 第一轮信任/怀疑票：信任最多 "
                f"{self._name(top_t) if top_t else '无人'}、怀疑最多 "
                f"{self._name(top_s) if top_s else '无人'}（不影响最终指认）",
                "system")

    async def _written_statements(self) -> None:
        """东方之星号书面陈述：终轮投票前，每人写下认定的犯人 + 作案手法。
        复用 report_findings(want_method=True)。不进公开对话，只存
        ws.written_statements + 日志流。幂等：已有记录的玩家跳过。
        预算耗尽时该人记兜底（method=""，fallback=True），不断局。"""
        if self.stop_flag:
            return
        done = {r.get("reporter") for r in (self.ws.written_statements or [])}
        for cid in self.actors:
            if cid in done:
                continue
            if self.stop_flag:
                return
            if not self._budget_ok(reserve=self._report_reserve):
                rec = {"reporter": cid, "suspects": [],
                       "method": "", "text": "（本局没有形成明确结论。）",
                       "fallback": True}
                self.ws.written_statements.append(rec)
                self.game.out(
                    f"📝 {self._name(cid)} 书面结论：{rec['text']}",
                    "report", reporter=cid, suspects=[], method="",
                    fallback=True)
                continue
            r = await self.game.agent(cid).report_findings(want_method=True)
            mapped = []
            for s in (r.suspects or []):
                sid = resolve_candidate_id(
                    s, [{"id": o, "name": self._name(o)} for o in self.actors])
                if sid is not None and sid not in mapped:
                    mapped.append(sid)
            rec = {"reporter": cid, "suspects": mapped,
                   "method": (r.method or "").strip(),
                   "text": r.text or "", "fallback": bool(r.fallback)}
            self.ws.written_statements.append(rec)
            self.game.out(
                f"📝 {self._name(cid)} 书面结论：犯人 "
                f"{'、'.join(self._name(s) for s in mapped) or '未定'}，"
                f"手法：{rec['method'] or '未写明'}",
                "report", reporter=cid, suspects=mapped, method=rec["method"],
                fallback=bool(r.fallback))
            await self._pause()

    async def _interrogate(self, questioner: str, target: str) -> None:
        """示例剧本 B侦探逼供：侦探连问 3 问，凶手如实供认（只能用剧本内容）。
        问答写进公开对话（后续表决可见），不改变 reveal() / 目标复盘 / 计分。
        幂等：ws.interrogation 已有记录时跳过。预算耗尽时剩余问答跳过并记
        一条 system 说明，不断局。"""
        if self.stop_flag:
            return
        if self.ws.interrogation:
            return
        q_name = self._name(questioner)
        t_name = self._name(target)
        target_info = {"id": target, "name": t_name}
        prior_qa: List[Dict] = []
        for rnd in range(3):
            if self.stop_flag:
                return
            if not self._budget_ok(reserve=self._report_reserve):
                self.game.out(
                    f"🔍 逼供中断：预算耗尽，剩余问题跳过（已问 {len(prior_qa)} 问）",
                    "system")
                break
            q = await self.game.agent(questioner).ask_interrogation(
                target_info, prior_qa)
            if not self._budget_ok(reserve=self._report_reserve):
                self.game.out(
                    f"🔍 逼供中断：预算耗尽，剩余回答跳过（已问 {len(prior_qa)} 问）",
                    "system")
                break
            a = await self.game.agent(target).answer_interrogation(q)
            rec = {"questioner": questioner, "target": target,
                   "question": q, "answer": a, "round": rnd + 1,
                   "fallback": False}
            self.ws.interrogation.append(rec)
            prior_qa.append({"question": q, "answer": a})
            self.game.out(f"🔍 {q_name}逼问{t_name}：{q}", "interrogate",
                          questioner=questioner, target=target, question=q)
            self.game.out(f"💬 {t_name}供认：{a}", "interrogate",
                          questioner=questioner, target=target, answer=a)
            # 写进公开对话：后续表决（decide_ballot 的 _context）必须看到供词
            self.ws.global_chat_history.append(
                {"speaker": q_name, "content": f"（逼供）{q}"})
            self.ws.global_chat_history.append(
                {"speaker": t_name, "content": f"（供认）{a}"})
            await self._pause()
        if prior_qa:
            self.game.out(
                f"🔍 逼供结束：{q_name}问了 {len(prior_qa)} 个问题，"
                f"{t_name}如实供认（仅限其剧本内容）",
                "system")

    def _capture_materials(self) -> List[str]:
        """青龙山抓疯子：本局已在场（背包 + 公开池）的材料名。
        只取线索名（不取正文，防泄漏）；去重、保持线索顺序。"""
        in_play = set()
        for bag in (self.ws.bags or {}).values():
            in_play.update(bag or [])
        in_play.update(self.ws.public_clues or [])
        names = []
        for cid, clue in (self.ws.clues or {}).items():
            if cid in in_play:
                name = (clue or {}).get("name") or cid
                if name not in names:
                    names.append(name)
        return names

    def _verify_capture_materials(self, materials: List[str]) -> List[str]:
        """代码核对：方案里的材料是否真实在场。
        真实 = 材料名等于在场线索名，或材料名是在场线索名/正文的子串，
        或在场线索名是材料名的子串。返回真实在场的材料名列表；
        编造的材料（如“电击枪”）不在其中。"""
        in_play = set()
        for bag in (self.ws.bags or {}).values():
            in_play.update(bag or [])
        in_play.update(self.ws.public_clues or [])
        names = []
        texts = []
        for cid, clue in (self.ws.clues or {}).items():
            if cid in in_play:
                name = (clue or {}).get("name") or ""
                body = ((clue or {}).get("desc") or ""
                        or (clue or {}).get("text") or ""
                        or (clue or {}).get("content") or ""
                        or (clue or {}).get("doc") or "")
                if name:
                    names.append(name)
                texts.append(name + " " + body)
        real = []
        for m in (materials or []):
            m = (m or "").strip()
            if not m:
                continue
            if (m in names
                    or any(m in t for t in texts)
                    or any(n and n in m for n in names)):
                real.append(m)
        return real

    async def _capture_madman(self) -> None:
        """青龙山抓疯子：终轮投票前一次全组抓捕判定，结果单独记录，不碰投票结局。
        每人提交一个方案 → 代码核对材料真实性 → DM 一次模型裁决。
        幂等：ws.capture_result 已有时跳过。预算耗尽时记 missed，不断局。"""
        if self.stop_flag:
            return
        if self.ws.capture_result is not None:
            return
        cfg = (self.ws.script_meta or {}).get("capture") or {}
        if not cfg:
            # 无 capture 配置的剧本不触发（_run_inner 也有守卫，这里是双保险）
            return
        target_name = cfg.get("target") or "院长"
        min_materials = int(cfg.get("min_materials") or 2)
        materials = self._capture_materials()
        self.game.out(
            f"🏥【DM】{target_name}开始巡视了。说出你们抓住他的办法："
            f"用什么材料、怎么做。（{target_name}是真正的疯子，抓住他才能提早出院）",
            "capture")
        plans: Dict[str, Dict] = {}
        for cid in self.actors:
            if self.stop_flag:
                break
            if not self._budget_ok(reserve=self._report_reserve):
                break  # 预算只剩汇报预留：剩余玩家记未提交
            try:
                p = await self.game.agent(cid).decide_capture_plan(
                    materials, target_name)
            except Exception as e:
                print(f"  ⚠️ 抓捕方案调用失败：{e}，{self._name(cid)} 未提交")
                p = None
            if p is None or getattr(p, "fallback", False):
                continue
            real = self._verify_capture_materials(p.materials or [])
            plans[cid] = {
                "materials": list(p.materials or []),
                "real_materials": real,
                "method": (p.method or "").strip(),
                "target": (p.target or "").strip(),
            }
        # 指认错对象（不是院长）的方案不计入成功候选，只留痕
        wrong_target = [cid for cid, pl in plans.items()
                        if pl["target"] and pl["target"] != target_name
                        and target_name not in pl["target"]]
        candidates = {cid: pl for cid, pl in plans.items()
                      if cid not in wrong_target}
        success = False
        plan_by = ""
        reason = ""
        if candidates:
            # 代码核对优先：真实材料 < min_materials 的方案直接判失败，
            # 不交给模型（即使模型说行也判失败）。
            eligible = {cid: pl for cid, pl in candidates.items()
                        if len(pl["real_materials"]) >= min_materials
                        and pl["method"]}
            if eligible:
                plan_text = "\n".join(
                    f"- {self._name(cid)}：材料 {', '.join(pl['materials'])}"
                    f"（真实在场：{', '.join(pl['real_materials'])}），"
                    f"做法：{pl['method']}"
                    for cid, pl in eligible.items())
                sys_prompt = (
                    f"你是剧本杀的 DM（主持人）。玩家们要抓住真正的疯子"
                    f"“{target_name}”。抓捕成功的标准：材料真实存在、做法在"
                    f"物理上说得通（绊倒、砸晕、捆住之类）。只喊口号没有具体"
                    f"办法不算成功。\n各人的方案：\n{plan_text}\n"
                    f"输出 JSON：{{\"success\": true/false, \"plan_by\": "
                    f"\"采纳了谁的方案（角色id）\", \"reason\": \"一句话理由\"}}")
                try:
                    j = await llm.do_capture_judgment(
                        sys_prompt, "请裁决是否抓住疯子。", category="referee")
                    success = bool(j.success)
                    plan_by = j.plan_by or ""
                    reason = (j.reason or "").strip()
                    if plan_by and plan_by not in eligible:
                        plan_by = ""
                    if success and not plan_by:
                        plan_by = next(iter(eligible))
                except Exception as e:
                    print(f"  ⚠️ 抓捕裁决失败：{e}，记 missed")
                    success = False
                    reason = "裁决调用失败，未能确认抓住。"
            else:
                reason = "没有方案同时满足“至少 %d 件真实在场材料 + 具体做法”。" % min_materials
        else:
            reason = "无人提交有效方案（或指认的疯子不是院长）。"
        if success and plan_by:
            method = candidates[plan_by]["method"]
            mats = candidates[plan_by]["real_materials"]
        else:
            method = ""
            mats = []
            success = False
        self.ws.capture_result = {
            "success": success,
            "plan_by": plan_by if success else "",
            "method": method,
            "materials": mats,
            "wrong_target": wrong_target,
            "reason": reason,
            "round": self.ws.round,
        }
        if success:
            self.game.out(
                f"🏥【DM】疯子{target_name}被抓住了！采纳了"
                f"{self._name(plan_by)}的方案：{method}。"
                f"各位说不定能提早出院。",
                "capture", success=True, plan_by=plan_by)
        else:
            self.game.out(
                f"🏥【DM】没能抓住疯子{target_name}。{reason}",
                "capture", success=False)

    def _dice_weapons(self, cid: str) -> List[Dict]:
        """局骰子杀人：某玩家持有的凶器（持有凶器线索卡即持有该凶器）。
        返回 [{clue_id, name, bonus, kind}]；无 dice_kill 配置时为空。"""
        cfg = (self.ws.script_meta or {}).get("dice_kill") or {}
        weapons = cfg.get("weapons") or []
        bag = set(self.ws.bag_of(cid) or [])
        out = []
        for w in weapons:
            if (w.get("clue_id") or "") in bag:
                out.append({"clue_id": w.get("clue_id", ""),
                            "name": w.get("name", ""),
                            "bonus": int(w.get("bonus") or 0),
                            "kind": w.get("kind") or "weapon"})
        return out

    def _roll_dice(self, faces: int = 6) -> int:
        """掷一次骰子（d6 默认）。独立方法供测试 mock 固定点数。"""
        return random.randint(1, max(1, faces))

    async def _kill_phase(self) -> None:
        """局骰子杀人：R2/R3 搜证后、公聊前。持有凶器 + 与目标同楼层 +
        该层恰好两人时可企图；每人每轮至多 1 次。
        掷骰（武器）或自动成功（真鸩）；结果只记 ws.kill_attempts，不公开；
        失败暴露时只写进目标的私有记忆。预算耗尽视为放弃，不兜底企图。"""
        if self.stop_flag:
            return
        cfg = (self.ws.script_meta or {}).get("dice_kill") or {}
        if not cfg or self.ws.round < 2:
            return
        faces = int(cfg.get("dice_faces") or 6)
        floor_of = self.ws.floor_of or {}
        for cid in self.actors:
            if self.stop_flag:
                break
            # 已在本轮企图过 → 至多 1 次
            if any(a.get("attacker") == cid and a.get("round") == self.ws.round
                   for a in (self.ws.kill_attempts or [])):
                continue
            weapons = self._dice_weapons(cid)
            if not weapons:
                continue
            my_floor = floor_of.get(cid)
            if not my_floor:
                continue
            same_floor = [o for o in self.actors
                          if o != cid and floor_of.get(o) == my_floor]
            if len(same_floor) != 1:
                continue  # 该层不是恰好两人，不能行凶
            target = same_floor[0]
            if not self._budget_ok(reserve=self._report_reserve):
                break  # 预算耗尽：剩余玩家视为放弃
            try:
                k = await self.game.agent(cid).decide_kill_attempt(
                    {"id": target, "name": self._name(target)}, weapons)
            except Exception as e:
                print(f"  ⚠️ 杀人企图调用失败：{e}，{self._name(cid)} 视为放弃")
                continue
            if getattr(k, "fallback", False):
                continue
            if not (k.target or "").strip() or not (k.weapon or "").strip():
                continue  # 放弃
            if k.target != target:
                continue  # 目标不是同楼层那个人，无效
            weapon = next((w for w in weapons
                           if w.get("clue_id") == k.weapon), None)
            if weapon is None:
                continue  # 凶器不在背包里，无效
            # 掷骰结算
            if weapon.get("kind") == "poison":
                # 真鸩：同楼层企图成立即视为已让目标喝下，自动成功，不掷骰
                outcome = "success"
                roll_a = roll_t = None
                diff = None
            else:
                roll_a = self._roll_dice(faces) + int(weapon.get("bonus") or 0)
                roll_t = self._roll_dice(faces)
                diff = roll_a - roll_t
                if diff >= 3:
                    outcome = "success"
                elif diff >= 0:
                    outcome = "fail_hidden"
                else:
                    outcome = "fail_exposed"
            rec = {"round": self.ws.round, "attacker": cid,
                   "target": target, "weapon": weapon.get("clue_id"),
                   "weapon_name": weapon.get("name"),
                   "bonus": int(weapon.get("bonus") or 0),
                   "roll_attacker": roll_a, "roll_target": roll_t,
                   "diff": diff, "outcome": outcome, "settled": False}
            self.ws.kill_attempts.append(rec)
            # 只写进攻击者私有记忆（不当场结算、不要声张）
            self.ws.agent_private_memory.setdefault(cid, []).append(
                {"role": "user",
                 "content": f"你对{self._name(target)}动手了（{weapon.get('name')}），"
                            f"结果要等指认完凶手后才结算，不要声张。"})
            if outcome == "fail_exposed":
                # 目标得知谁是行凶者（只写进目标私有记忆，不公开）
                self.ws.agent_private_memory.setdefault(target, []).append(
                    {"role": "user",
                     "content": f"{self._name(cid)}刚才想杀你（{weapon.get('name')}），"
                                f"但失败了。"})

    def _settled_kills(self) -> Dict[str, Dict]:
        """已结算成功的杀人结果 {victim: {attacker, weapon, weapon_name, round}}。
        从 kill_attempts 里 outcome==success 且 settled 的记录算出。"""
        kills: Dict[str, Dict] = {}
        for a in (self.ws.kill_attempts or []):
            if a.get("outcome") == "success" and a.get("settled"):
                victim = a.get("target")
                if victim:
                    kills[victim] = {"attacker": a.get("attacker"),
                                     "weapon": a.get("weapon"),
                                     "weapon_name": a.get("weapon_name"),
                                     "round": a.get("round")}
        return kills

    def _dice_outcome(self) -> Optional[int]:
        """局 5 结局映射（L=角色04杀角色06、A=角色04被指认、U=路遇杀角色04）：
        L and U → 2；not L and U → 5；L and not A → 1；A → 4；否则 3。
        无人被杀时返回 None（无骰子结局可映射）。"""
        kills = self._settled_kills()
        if not kills:
            return None
        voted = (self.ws.result or {}).get("voted_list") or []
        liang = "liang_zhi"
        gu = "gu_dong"
        lu = "lu_yu"
        L = kills.get(gu, {}).get("attacker") == liang
        A = liang in voted
        U = kills.get(liang, {}).get("attacker") == lu
        if L and U:
            return 2
        if (not L) and U:
            return 5
        if L and (not A):
            return 1
        if A:
            return 4
        return 3

    async def _settle_kills(self) -> None:
        """局骰子杀人延迟结算：投票后、汇报前。成功企图记入 deaths，
        DM 公开播报。死者继续留在局里完成投票与汇报（结算在投票后，
        死者已投完票）。kills/dice_outcome 不在这里写 result——
        reveal() 尚未跑，直接写会挡住 _finish 的结算；由 _finish 在
        reveal() 之后合并。"""
        if self.stop_flag:
            return
        cfg = (self.ws.script_meta or {}).get("dice_kill") or {}
        if not cfg:
            return
        if not (self.ws.kill_attempts or []):
            return
        kills: Dict[str, Dict] = {}
        for a in (self.ws.kill_attempts or []):
            if a.get("settled"):
                continue
            a["settled"] = True
            if a.get("outcome") == "success":
                victim = a.get("target")
                if victim and victim not in (self.ws.deaths or []):
                    self.ws.deaths.append(victim)
                if victim:
                    kills[victim] = {"attacker": a.get("attacker"),
                                     "weapon": a.get("weapon"),
                                     "weapon_name": a.get("weapon_name"),
                                     "round": a.get("round")}
        if kills:
            lines = []
            for victim, info in kills.items():
                lines.append(
                    f"{self._name(info.get('attacker') or '')}杀死了"
                    f"{self._name(victim)}（{info.get('weapon_name') or ''}）")
            self.game.out(
                f"🔪【DM】指认结束，现在结算行凶结果：{'；'.join(lines)}。",
                "system")

    async def _report(self) -> None:
        """结束向 DM 汇报调查结果：每位玩家依次汇报认定的凶手与关键发现。

        在末轮 vote 之后、_finish() 的 recap 之前；DM 不回应、不追问；
        汇报不计入目标复盘与经验沉淀，只展示。幂等：已有汇报的玩家跳过。
        预算耗尽时剩余玩家用无模型兜底汇报（提名 + 一句），不断局。
        """
        done = {r.get("reporter") for r in (self.ws.reports or [])}
        counts = self.ws.ballot_counts()
        targets = self.ws.vote_target_ids()
        top = self.ws.tally_top(max(1, len(targets))) \
            if (self.ws.ballots or self.ws.votes) else []
        vote_summary = ""
        if top:
            vote_summary = ("投出 " + "、".join(
                f"{self._name(t)}（{counts.get(t, 0)} 票）" for t in top))
        if self._is_clocktower() and (self.ws.ct_executed or []):
            ct_part = "处决 " + "、".join(self._name(t) for t in self.ws.ct_executed)
            vote_summary = (vote_summary + "；" + ct_part) if vote_summary else ct_part
        if "undercover" in (self.ws.ballot_sets or {}):
            uc_counts = self.ws.ballot_counts("undercover")
            uc_targets = (self.ws.ballot_sets["undercover"].get("targets")
                          or [""])
            uc_accused = self._accused_list("undercover", uc_targets)
            if uc_accused:
                uc_part = ("卧底票投出 " + "、".join(
                    f"{self._name(t)}（{uc_counts.get(t, 0)} 票）" for t in uc_accused))
                vote_summary = (vote_summary + "；" + uc_part) \
                    if vote_summary else uc_part
        for cid in self._alive_actors():
            if cid in done:
                continue
            if self.stop_flag:
                return
            if not self._budget_ok(reserve=0):
                nom = self.ws.votes.get(cid)
                rec = {"reporter": cid,
                       "suspects": [nom] if nom else [],
                       "key_points": [],
                       "text": "（本局没有形成明确结论。）",
                       "fallback": True}
                self.ws.reports.append(rec)
                self.game.out(
                    f"📋 {self._name(cid)} 向 DM 汇报：{rec['text']}",
                    "report", reporter=cid, suspects=rec["suspects"],
                    key_points=[], fallback=True)
                continue
            r = await self.game.agent(cid).report_findings(vote_summary)
            rec = {"reporter": cid, "suspects": list(r.suspects or []),
                   "key_points": list(r.key_points or []),
                   "text": (r.text or "").strip(),
                   "fallback": bool(r.fallback)}
            self.ws.reports.append(rec)
            display = rec["text"]
            if rec["key_points"]:
                display += " 关键发现：" + "；".join(rec["key_points"])
            self.game.out(
                f"📋 {self._name(cid)} 向 DM 汇报：{display}",
                "report", reporter=cid, suspects=rec["suspects"],
                key_points=rec["key_points"], fallback=bool(r.fallback))
            await self._pause()

    # ---------- 外部停止 ----------
    def stop(self) -> None:
        self.stop_flag = True


async def run_autoplay(game: Game, rounds: int = 2, delay: float = 0.0,
                       do_private: bool = True,
                       chat_rounds: int = 2, search_times: int = 3,
                       private_time_limit: float = 120.0, ask_times: int = 2,
                       round_time_limit: float = 180.0,
                       script_id: Optional[str] = None, room_id: Optional[str] = None,
                       experience_path=None,
                       referee_experience_path=None) -> Dict:
    return await AutoPlay(game, rounds=rounds, delay=delay,
                          do_private=do_private,
                          chat_rounds=chat_rounds, search_times=search_times,
                          private_time_limit=private_time_limit, ask_times=ask_times,
                          round_time_limit=round_time_limit,
                          script_id=script_id, room_id=room_id,
                          experience_path=experience_path,
                          referee_experience_path=referee_experience_path).run()
