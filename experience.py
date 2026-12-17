"""每局自动记经验：跨局经验 skill（给玩家角色用）。

与裁判大脑（referee_brain.py）的学习闭环不同：
- 裁判学的是「判例 -> 规则」（规则库，管裁决、管 DM）；
- 这里学的是「对局记录 -> 做法」（经验库，管玩家怎么讨论、怎么投票）。
两者不重复：裁判的规则不对玩家可见，这里的经验对所有玩家可见。

红线（写进条目的硬约束，sanitize_entry 强制执行，失败即丢弃）：
- 只写“方法”，绝不写答案：条目正文不得出现凶手名字、不得写“谁是凶手”
  这类结论、不得出现私有线索内容（名字/正文片段）。
- 凶手每剧本固定（《示例剧本 D》角色04、《示例剧本 C》角色03），一旦写进经验，
  下一局直接剧透，测试就废了。
- 公开线索可以引用（它是公开信息），但只能讲“怎么用它核对”，
  不能讲“它证明了谁是凶手”。
- 条目证据（evidence）里同样不得出现凶手名/角色名/私有线索内容；
  投票只记数字（票数分布），不记投了谁、不记谁是凶手。

提炼只用规则模板（确定性），不用模型润色：模型可能把凶手名写进来，
而规则模板的措辞是固定的、可审计的。以后若加模型润色，必须过同一道
sanitize_entry，且默认关闭。

出错提炼（extract_mistakes，kind="mistake"）与方法提炼共用同一套摘要与
同一道防泄漏检查：玩家侧教训进本库；裁判/引擎侧教训进 referee_experience.json
（referee_experience.py，与本模块同构，只给裁判读，绝不进玩家上下文）。

存储：experience.json（人类可读，append-only，超上限时删最旧的）。
- 每剧本最多 30 条（script_id 为具体剧本的条目）；
- 通用经验（script_id == "general"）最多 20 条。
- 字段：id / script_id / room / ts / kind / text / evidence。

使用：开局时取本剧本的 + 通用的，最近最多 5 条（本剧本优先），
拼成“过往经验”块放进角色上下文（所有玩家可见，只含公开信息）；
空库时不显示。
"""

import fcntl
import json
import re
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional

BASE_DIR = Path(__file__).parent
EXPERIENCE_PATH = BASE_DIR / "experience.json"
SKILL_PATH = BASE_DIR / "experience_skill" / "SKILL.md"

MAX_PER_SCRIPT = 30
MAX_GENERAL = 20
MAX_BLOCK_ENTRIES = 5
MAX_EXTRACT_PER_GAME = 8
MAX_UNMENTIONED_PER_GAME = 2
# “被反复提到”的阈值（自由发言里的出现次数）
TRAP_MENTION_THRESHOLD = 10

# 每剧本的关键词配置：只用于检测“公聊里提没提”，不进入条目结论。
# 没有配置的剧本跳过沉默类规则（待按剧本补充）。
KEYWORD_CONFIG = {
    "ju": {
        "route": ["消防楼梯", "水管", "正下方", "爬窗"],
        "poison": ["太极", "真鸩", "安眠药", "艾司唑仑"],
    },
}

# 每剧本的关键公开线索：clue_id -> 用于检测“被提到”的关键词（只取公开线索）。
KEY_CLUES = {
    "ju": {
        "c64": ["消防楼梯"],
        "c43": ["四楼监控"],
        "c69": ["毒市指南", "太极"],
        "c42": ["三楼监控"],
        "c19": ["尸体", "猪头"],
    },
}

# 每剧本的“显眼物证”分组：label -> 关键词。陷阱规则只点名“已公开”的分组
# （至少一条公开线索的名字/正文含该词），私有物证永远不点名。
ITEM_GROUPS = {
    "ju": {
        "斧子": ["斧子", "斧头"],
        "雨衣": ["雨衣"],
        "面具": ["面具"],
        "猪头": ["猪头"],
    },
}

# 结论句式：条目正文里一旦出现即丢弃（宁可错杀，不可泄漏）。
CONCLUSION_PATTERNS = ("真凶是", "凶手是", "就是凶手", "凶手就是", "谁是凶手")

# 隐藏类目标的文字标记（与 autoplay.HIDE_GOAL_MARKERS 一致；复盘来源里
# “不要被人发现…”是凶手的隐藏目标，不是“发现真凶”目标，须先排除）。
HIDE_GOAL_MARKERS = ("不要被人发现", "隐瞒", "隐藏")

# ---------- 出错提炼（kind="mistake"，规则模板、确定性，不用模型） ----------
# 条目正文是固定模板（不含数字、人名、线索内容），数字只进 evidence：
# 同一课再犯时 store_entries 按 script_id+核心句去重，只刷新时间戳，不堆重复。
# 玩家侧教训进 experience.json；裁判/引擎侧教训进 referee_experience.json
#（见 referee_experience.py），两边都过同一道 sanitize_entry。
MISTAKE_TEXTS = {
    # 玩家侧（script_id="general"）
    "wrong_vote": "上局多数票没投中真凶——投票前先把每个人的不在场证明和关键时间点逐一核对，不要只凭印象投。",
    "route_silence": "上局自由发言里路线几乎没人提——先把进出案发现场的路线说清楚再聊动机和嫌疑；路线没对上，投票就是猜。",
    "poison_silence": "上局自由发言里死因和毒物几乎没人提——先把死因和毒物/凶器对清楚：死者中的是什么毒（或死于什么凶器）、毒物在谁手里、谁接触过，再讨论嫌疑。",
    "vote_split": "上局票数分散、没有多数票——先集中讨论得票最高的两个人，把他俩的路线和时间对清楚，再投票。",
    # 裁判/引擎侧（wrong_hint 存本剧本，其余存 general）
    "vote_fallback": "上局有票因名字解析失败被静默改投——解析失败必须重问一次，绝不能静默兜底；重问仍失败也要在投票记录里标出兜底、保留原理由。",
    "wrong_hint": "上局在不需要路线提示的剧本里出现了通用进出路线提示——提示开关与剧本设定不一致时宁可不发；发之前先核对本剧本的提示开关。",
    "publish_unavailable": "上局有线索因公开决策不可用被默认藏着——决策调用失败要记一次并重试或走复核，不能直接按藏着算。",
    "whisper_mismatch": "上局私聊回复里有开头称呼对不上人的情况——回复前先确认提问者是谁，称呼必须与实际提问者一致；写给一个人的话不能原样发给另一个人。",
    "whisper_ask_mismatch": "上局私聊提问里有开头称呼对不上人的情况——提问前先确认要问的是谁，称呼必须与实际提问对象一致；写给一个人的话不能原样发给另一个人。",
    "safe_line": "上局有发言用了兜底台词（模型作答失败）——兜底台词出现就要记一次，排查模型调用，而不是放任空话进公聊。",
    "zero_vote": "上局投票轮 0 票，无人投票——多局并发共用调用预算时，投票前必须预留预算；预算耗尽也不能跳过投票，至少要保底投出票。",
}

# 兜底台词原文（与 agents.SAFE_LINE / EVADE_LINES 同步的镜像；只用于计数，
# 不参与任何判定逻辑。若 agents 侧改了台词，这里要同步改）。
SAFE_LINE_TEXTS = (
    "我刚才走神了，你再说一遍？",
    "你等等，我脑子有点乱，你刚才问的是哪一段？",
    "别急，让我理一理……你这问题问得我一下子没跟上。",
    "这事儿说来话长，你先让我想想从哪儿说起。",
)

# 通用路线提示的标志词：DM 两条模板提示（vote_hint / route_hint）共有的句子。
# 只认 kind="dm" 记录里的这一句，投票前 DM 小结重播的路线要点不含这句，不会误伤。
ROUTE_HINT_MARKER = "楼梯、窗户、水管、消防楼梯"


def _vocative_mismatch(reply: str, pair_names, all_names):
    """私聊称呼错位启发式（已验证口径，只计数，不点名）。

    回复以第三人名字 + "，"开头（点名式称呼，如"角色02，你……"），而该名字
    既不是提问者也不是回复者本人，即算一次错位。只讨论第三人（"卢仕安和
    莉莉丝的时间线……"，名字后跟"和"）不算——那是正常讨论，不是称呼错位。
    返回错位指向的名字（调用方只计数，不写进条目），无错位返回 None。
    """
    head = (reply or "")[:12]
    for n in all_names or []:
        if not n or n in (pair_names or set()):
            continue
        if head.startswith(n) and len(head) > len(n) and head[len(n)] == "，":
            return n
    return None


def vocative_mismatch(reply: str, pair_names, all_names):
    """公开别名：与 _vocative_mismatch 同一口径（已验证）。

    供 autoplay._private_chat 的 A2“检测+重问”复用：不要另写一套判定，
    判定口径必须和局后计数（summary_from_ws / summary_from_transcript）
    完全一致，否则在线检测数与离线复现数对不上。"""
    return _vocative_mismatch(reply, pair_names, all_names)


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _display_name(name: str) -> str:
    """线索展示名：去掉“（公共线索）”后缀，条目里读着顺。"""
    return (name or "").replace("（公共线索）", "").replace("(公共线索)", "").strip() or name


def _now_ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _mention_stats(texts, speakers, keywords):
    """关键词在自由发言里的提及统计：返回 (总次数, 提到过的人数)。

    “被讨论”要求至少两个人提到：一个人自说自话（比如 run_ju5 里只有凶手
    自己提了 4 次“爬窗”，全是在否认）不算讨论，仍按“几乎没被讨论”算。
    """
    mentions = 0
    who = set()
    for t, s in zip(texts, speakers):
        n = sum(t.count(k) for k in keywords)
        if n:
            mentions += n
            who.add(s)
    return mentions, len(who)


# ---------- 防泄漏 ----------
def build_guard(ws) -> Dict:
    """从终局世界状态建防泄漏守卫：凶手名、全角色名、私有线索名与正文片段。

    私有线索只取正文片段（按标点切分，>=4 字）：单字/双字词（如“雨衣”）
    常在公私线索里共用，不能当泄漏判据；整句片段才是私有内容。
    """
    agents = getattr(ws, "agents", {}) or {}
    clues = getattr(ws, "clues", {}) or {}
    try:
        killer_ids = set(ws.killer_ids())
    except Exception:
        killer_ids = set()
    killer_names = [agents[k].get("name", "") for k in killer_ids if k in agents]
    all_names = [a.get("name", "") for a in agents.values()]
    private_names, private_frags = [], []
    for cid, c in clues.items():
        try:
            vis = ws.vis_of(cid)
        except Exception:
            vis = c.get("vis", "")
        if vis == "private" or c.get("internal") or c.get("sealed"):
            nm = (c.get("name") or "").strip()
            if nm:
                private_names.append(nm)
            for frag in re.split(r"[，。；：、\n]", c.get("desc") or ""):
                frag = frag.strip()
                if len(frag) >= 4:
                    private_frags.append(frag)
    return {
        "killer_names": [n for n in killer_names if n],
        "all_names": [n for n in all_names if n],
        "private_names": private_names,
        "private_frags": private_frags,
    }


def sanitize_entry(entry: Dict, guard: Dict) -> tuple:
    """防泄漏检查：返回 (是否通过, 原因)。text 与 evidence 一起查。"""
    text = entry.get("text", "") or ""
    ev = json.dumps(entry.get("evidence") or {}, ensure_ascii=False)
    blob = _norm(text) + "\n" + _norm(ev)
    for name in guard.get("killer_names", []) + guard.get("all_names", []):
        if name and _norm(name) in blob:
            return False, f"含角色名：{name}"
    for name in guard.get("private_names", []):
        if name and _norm(name) in blob:
            return False, f"含私有线索名：{name}"
    for frag in guard.get("private_frags", []):
        if frag and _norm(frag) in blob:
            return False, f"含私有线索正文片段：{frag[:12]}…"
    for pat in CONCLUSION_PATTERNS:
        if pat in text:
            return False, f"含结论句式：{pat}"
    return True, ""


# ---------- 存储 ----------


@contextmanager
def store_lock(path=EXPERIENCE_PATH):
    """跨进程互斥锁：load→改→save 全程持有，防止多进程并发写丢条目。

    锁文件为 <path>.lock（与数据文件同目录）；fcntl.flock 是建议锁，
    只对同样持锁的进程生效——所有写路径（store_entries /
    retire_mentioned / sync_skill_md）都必须走这把锁。锁文件不删除
    （删了可能让另一个进程拿到已删除 inode 的锁，等于没锁）。"""
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_path, "a", encoding="utf-8")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


def _dedup_key(text: str) -> str:
    """近似去重键：取首个“：”或“——”之后的核心句（无则全文），
    去掉全部空白与标点后作键。

    同一条建议常有不同前缀（如规则 4 的方法文本与 wrong_vote 教训模板，
    前缀不同、核心句相同），精确全文匹配拦不住；只比核心句才能拦住。
    \\W（Unicode）去掉空白与全部标点（含全角），中英文与数字保留。"""
    t = str(text or "")
    cuts = []
    i = t.find("：")
    if i >= 0:
        cuts.append((i, 1))
    j = t.find("——")
    if j >= 0:
        cuts.append((j, 2))
    if cuts:
        i, n = min(cuts)
        t = t[i + n:]
    key = re.sub(r"\W+", "", t, flags=re.UNICODE)
    if not key:  # 核心句全是标点时退回全文，避免不同条目撞空键
        key = re.sub(r"\W+", "", str(text or ""), flags=re.UNICODE)
    return key


def _same_advice(ka: str, kb: str) -> bool:
    """两条核心句是否同一建议：相等，或其一是另一的子串（较短者 ≥12 字）。

    有的建议没分隔符（全文作键，如 E000057），有的把同一句放在“——”后
    （如 E000058），键不等但短者是长者的后缀——只比相等拦不住。
    12 字下限防误杀：两条不同建议偶然共享短词组不应合并。
    """
    if ka == kb:
        return True
    short, long_ = (ka, kb) if len(ka) <= len(kb) else (kb, ka)
    return len(short) >= 12 and short in long_


def _is_dup(script_id, core, kept) -> bool:
    """kept: [(script_id, core)] 已保留的键；同一剧本且建议相同即重复。"""
    return any(s == script_id and _same_advice(core, k) for s, k in kept)


def load_store(path=EXPERIENCE_PATH) -> Dict:
    p = Path(path)
    if not p.exists():
        return {"version": 1, "entries": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "entries": []}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return {"version": 1, "entries": []}
    return data


def save_store(data: Dict, path=EXPERIENCE_PATH) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _next_id(data: Dict, prefix: str = "E") -> str:
    n = 0
    for e in data.get("entries", []):
        m = re.match(rf"{re.escape(prefix)}(\d+)$", str(e.get("id", "")))
        if m:
            n = max(n, int(m.group(1)))
    return f"{prefix}{n + 1:06d}"


def store_entries(entries, path=EXPERIENCE_PATH, guard=None, id_prefix: str = "E"):
    """写入条目（先过防泄漏检查，再按上限裁最旧的）。返回 (added, dropped)。

    全程持 store_lock：load→改→save 是“读-改-写”，不加锁时两个进程
    同时读到同一份旧库、各自追加、后写的覆盖先写的，条目就丢了
    （R000014、E000043–45 的断号就是这么来的）。
    去重键是 (script_id, _dedup_key(text))：同一课再犯只刷新时间戳，
    不堆重复；已入库的近似重复（同核心句、不同前缀）也在写入时折叠，
    只留最新一条。"""
    if not entries:
        return 0, 0
    with store_lock(path):
        data = load_store(path)
        added, dropped = 0, 0
        for e in entries:
            if guard is not None:
                ok, _reason = sanitize_entry(e, guard)
                if not ok:
                    dropped += 1
                    continue
            # 同一课再犯：同 script_id + 同核心句的旧条目先删掉
            #（刷新时间戳，不留重复）。否则同一条每局写一次，库里全是
            # 重复，经验块也会重复显示。
            new_key = (e.get("script_id"), _dedup_key(e.get("text") or ""))
            data["entries"] = [x for x in data.get("entries", [])
                               if not (x.get("script_id") == new_key[0]
                                       and _same_advice(
                                           _dedup_key(x.get("text") or ""),
                                           new_key[1]))]
            e = dict(e)
            e["id"] = _next_id(data, id_prefix)
            data.setdefault("entries", []).append(e)
            added += 1
        # 全库折叠：旧库里已有的近似重复（绕开 store_entries 直接写文件、
        # 或去重口径改版前入库的，如 E000053/E000054）在下次写入时合并，
        # 只留最新一条。
        seen, folded = [], []
        for e in reversed(data["entries"]):
            key = (e.get("script_id"), _dedup_key(e.get("text") or ""))
            if _is_dup(key[0], key[1], seen):
                continue
            seen.append(key)
            folded.append(e)
        data["entries"] = list(reversed(folded))
        kept = []
        per_script: Dict[str, int] = {}
        for e in reversed(data["entries"]):
            sid = e.get("script_id") or "general"
            cap = MAX_GENERAL if sid == "general" else MAX_PER_SCRIPT
            if per_script.get(sid, 0) >= cap:
                continue
            per_script[sid] = per_script.get(sid, 0) + 1
            kept.append(e)
        data["entries"] = list(reversed(kept))
        save_store(data, path)
    return added, dropped


# ---------- 使用（开局读入） ----------
def load_entries(script_id, path=EXPERIENCE_PATH) -> List[Dict]:
    """本剧本的 + 通用的，最近最多 5 条（本剧本优先）。"""
    data = load_store(path)
    entries = data.get("entries", [])
    # 按（剧本，核心句）去重（取最新一次）：写路径（store_entries）就是按
    # script_id+核心句去重的，读路径必须一致；只按核心句去重会跨剧本误杀——
    # 如 R000008（sample-a）被同文更新的 R000009（sample-b）
    # 顶掉，导致本剧本的教训自己读不到。通用条目若与本剧本条目同核心句，
    # 只留本剧本那条（块里不重复显示同一句话）。
    seen, deduped = [], []
    for e in reversed(entries):
        key = (e.get("script_id"), _dedup_key(e.get("text") or ""))
        if _is_dup(key[0], key[1], seen):
            continue
        seen.append(key)
        deduped.append(e)
    mine = [e for e in deduped if e.get("script_id") == script_id]
    general = [e for e in deduped if e.get("script_id") == "general"]
    mine_keys = [_dedup_key(e.get("text") or "") for e in mine]
    general = [e for e in general
               if not any(_same_advice(_dedup_key(e.get("text") or ""), k)
                          for k in mine_keys)]
    out = mine[:MAX_BLOCK_ENTRIES]
    if len(out) < MAX_BLOCK_ENTRIES:
        out += general[:MAX_BLOCK_ENTRIES - len(out)]
    return out


def load_experience_block(script_id, path=EXPERIENCE_PATH, header: Optional[str] = None) -> str:
    """开局放进角色上下文的经验块；空库返回空串（调用方不显示）。

    kind=="mistake" 的条目前标"【教训】"，与方法条目区分开。header 可覆盖
    首行说明（裁判块用自己的措辞，见 referee_experience.load_experience_block）。"""
    if not script_id:
        return ""
    entries = load_entries(script_id, path)
    if not entries:
        return ""
    lines = [header or "（之前对局里总结出的方法，只讲怎么做，不含本局信息）"]
    for e in entries:
        tag = "【教训】" if e.get("kind") == "mistake" else ""
        lines.append(f"- {tag}{e.get('text', '').strip()}")
    return "\n".join(lines)


# ---------- 提炼来源 ----------
def summary_from_ws(ws, script_id, room_id, goal_items=None) -> Dict:
    """从终局世界状态建提炼摘要。自由发言 = 公开对话去掉结构化核发表态
    （核对是机制，不是讨论；“没被提到”按自由发言算）。"""
    history = list(getattr(ws, "global_chat_history", []) or [])
    check_contents = set()
    for c in (getattr(ws, "check_statements", []) or []):
        check_contents.add((c or {}).get("content", ""))
    # 投票前 DM 小结同样不是自由发言：播报进公开对话是为了让投票者看到，
    # 统计“自由发言提没提”时要排除，否则 DM 自己的词会算成讨论。
    recap_contents = set(getattr(ws, "vote_recaps", []) or [])
    # 逼供问答同样不是自由发言：供词含凶手剧本事实，计入会把真相算成
    # “讨论热度”并污染 mention 统计、且有泄漏风险，同款排除。
    interrogation_contents = set()
    for rec in (getattr(ws, "interrogation", []) or []):
        q = (rec or {}).get("question", "")
        a = (rec or {}).get("answer", "")
        if q:
            interrogation_contents.add(f"（逼供）{q}")
        if a:
            interrogation_contents.add(f"（供认）{a}")
    chat_texts = [h.get("content", "") for h in history]
    chat_speakers = [h.get("speaker", "") for h in history]
    speech_pairs = [(t, s) for t, s in zip(chat_texts, chat_speakers)
                    if t not in check_contents and t not in recap_contents
                    and t not in interrogation_contents]
    speech_texts = [t for t, _s in speech_pairs]
    speech_speakers = [s for _t, s in speech_pairs]
    check_texts = [t for t in chat_texts if t in check_contents]
    votes = dict(getattr(ws, "votes", {}) or {})
    ballots = dict(getattr(ws, "ballots", {}) or {})
    try:
        killers = list(ws.killer_ids())
    except Exception:
        killers = []
    if ballots:
        # 多票制：按表决统计——每个被提名人得的加权 yes 票（与结算一致）；
        # killer_votes 是投给真凶的加权 yes 票；total_votes 是加权 yes 票总数；
        # has_majority 用加权（counts[0]*2 > total_votes）。
        try:
            ballot_counts = dict(ws.ballot_counts())
        except Exception:
            ballot_counts = {n: sum(1 for y in vs.values() if y)
                             for n, vs in ballots.items()}
        killer_votes = sum(ballot_counts.get(k, 0) for k in killers)
        total_votes = sum(ballot_counts.values())
        counts = sorted(ballot_counts.values(), reverse=True)
    else:
        killer_votes = sum(1 for t in votes.values() if t in killers)
        total_votes = len(votes)
        counts = sorted(Counter(votes.values()).values(), reverse=True)
    result = getattr(ws, "result", None) or {}
    clues = getattr(ws, "clues", {}) or {}
    public_ids = list(getattr(ws, "public_clues", []) or [])
    clue_map = {}
    for cid, c in clues.items():
        try:
            vis = ws.vis_of(cid)
        except Exception:
            vis = c.get("vis", "")
        dm = c.get("dm") or {}
        clue_map[cid] = {
            "name": c.get("name", cid), "desc": c.get("desc", ""),
            "vis": vis, "round": dm.get("round"),
            "public": cid in public_ids,
        }
    agent_names = {cid: (a or {}).get("name", cid)
                   for cid, a in (getattr(ws, "agents", {}) or {}).items()}
    all_names = [n for n in agent_names.values() if n]
    # 私聊称呼错位：ws.private_chat 按 pair 存一问一答，偶数位是提问、奇数位
    # 是回复；以第三人名字 + "，"开头即错位（_vocative_mismatch 的已验证
    # 口径）。提问侧也一样数（A3）：终态数进 whisper_asks /
    # whisper_ask_mismatch，与提问侧改投后的记录口径一致。
    whisper_replies = 0
    whisper_mismatch = 0
    whisper_asks = 0
    whisper_ask_mismatch = 0
    for key, entries in (getattr(ws, "private_chat", {}) or {}).items():
        pair_names = {agent_names.get(i, i) for i in str(key).split("|")}
        for idx, ent in enumerate(entries or []):
            if idx % 2 == 1:
                whisper_replies += 1
                if _vocative_mismatch((ent or {}).get("content", ""),
                                      pair_names, all_names):
                    whisper_mismatch += 1
            else:
                whisper_asks += 1
                if _vocative_mismatch((ent or {}).get("content", ""),
                                      pair_names, all_names):
                    whisper_ask_mismatch += 1
    # 兜底台词：自由发言 + 私聊内容里出现 SAFE_LINE / EVADE_LINES 原文的次数。
    safe_lines = sum(sum(t.count(x) for x in SAFE_LINE_TEXTS)
                     for t in speech_texts)
    for entries in (getattr(ws, "private_chat", {}) or {}).values():
        for ent in entries or []:
            safe_lines += sum(((ent or {}).get("content") or "").count(x)
                              for x in SAFE_LINE_TEXTS)
    return {
        "script_id": script_id, "room": room_id,
        "ending_key": result.get("ending_key"),
        "votes": votes, "killer_ids": killers,
        "killer_votes": killer_votes, "total_votes": total_votes,
        "vote_counts": counts,
        "has_majority": bool(counts) and counts[0] * 2 > total_votes,
        # 卧底票（黑议会拆票）：只记录票数与是否找到，不含任何推理结论
        "undercover": result.get("undercover"),
        "undercover_caught": bool(result.get("undercover_caught")),
        "undercover_ending_key": result.get("undercover_ending_key"),
        "undercover_counts": (dict(ws.ballot_counts("undercover"))
                              if hasattr(ws, "ballot_counts") else {}),
        "public_clue_ids": public_ids,
        "public_clue_count": len(public_ids),
        "chat_texts": chat_texts, "speech_texts": speech_texts,
        "speech_speakers": speech_speakers,
        "check_texts": check_texts,
        "goal_items": list(goal_items if goal_items is not None
                           else (getattr(ws, "goal_results", []) or [])),
        "clue_map": clue_map,
        "agent_names": agent_names,
        # ---- 出错计数（供 extract_mistakes 用；缺省 0，合成摘要不用全填） ----
        # vote_hint：本剧本的提示开关（ws.script_meta）；"none" 时任何通用
        # 路线提示都是错的。fallback_votes / publish_unavailable /
        # route_hints_shown 不在 ws 里，由 AutoPlay 实例计数合并（见
        # autoplay._record_experience）；summary_from_transcript 则从记录文件里数。
        "vote_hint": (getattr(ws, "script_meta", {}) or {}).get("vote_hint", "route"),
        "fallback_votes": 0,
        "publish_unavailable": 0,
        "publish_unavailable_clues": [],
        "route_hints_shown": 0,
        "wrong_hint_count": 0,
        "wrong_hint_seqs": [],
        "whisper_replies": whisper_replies,
        "whisper_mismatch": whisper_mismatch,
        "whisper_asks": whisper_asks,
        "whisper_ask_mismatch": whisper_ask_mismatch,
        "safe_lines": safe_lines,
    }


def summary_from_transcript(jsonl_path, ws, script_id, room_id,
                          vote_hint: Optional[str] = None) -> Dict:
    """从对局记录文件（jsonl）提炼：投票/结局/目标复盘/发言按 kind 取，
    线索与角色数据取 ws（终局快照）。出错计数（投票兜底/公开决策不可用/
    错发的路线提示/私聊称呼错位/兜底台词）同样从记录文件里机械数出来。

    vote_hint：默认取 ws 快照里的 script_meta；老存档的开关可能是局时
    的旧值（如 heian run1 存档里还是 "route"），回填时以当前 DB/YAML 里
    核实过的开关为准，用 vote_hint 参数传进来（事后改 summary 无效，
    因为 wrong_hint_count 在这里就按开关算好了）。"""
    votes, goal_items, speech_texts, check_texts = {}, [], [], []
    speech_speakers = []
    ending_key = None
    public_ids = []
    fallback_votes = 0
    publish_unavailable = 0
    publish_unavailable_clues = []
    route_hints_shown = 0
    wrong_hint_seqs = []
    whisper_replies = 0
    whisper_mismatch = 0
    whisper_asks = 0
    safe_lines = 0
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            kind, data = r.get("kind"), r.get("data") or {}
            text = r.get("text") or ""
            if kind == "vote" and data.get("voter"):
                votes[data["voter"]] = data.get("target")
                if data.get("fallback"):
                    fallback_votes += 1
            elif kind == "ending":
                ending_key = data.get("ending_key") or ending_key
            elif kind == "goals":
                goal_items = list(data.get("items") or [])
            elif kind == "speech":
                speech_texts.append(text)
                speech_speakers.append(data.get("speaker") or "")
                safe_lines += sum(text.count(x) for x in SAFE_LINE_TEXTS)
            elif kind == "check":
                check_texts.append(text)
            elif kind == "clue" and data.get("public"):
                public_ids.append(data.get("clue_id"))
            elif kind == "publish" and "决策不可用" in (data.get("reason") or ""):
                publish_unavailable += 1
                if data.get("clue_id"):
                    publish_unavailable_clues.append(data.get("clue_id"))
            elif kind == "dm" and ROUTE_HINT_MARKER in text:
                route_hints_shown += 1
                wrong_hint_seqs.append(r.get("seq"))
            elif kind == "whisper" and "私下答" in text:
                whisper_replies += 1
                safe_lines += sum(text.count(x) for x in SAFE_LINE_TEXTS)
            elif kind == "whisper" and "私下问" in text:
                whisper_asks += 1
    base = summary_from_ws(ws, script_id, room_id, goal_items=goal_items)
    if vote_hint is not None:
        base["vote_hint"] = vote_hint
    # 私聊错位：记录文件里的回复自带 frm/to（角色 id），比 ws.private_chat
    # 的奇数位口径更直接；以记录为准，覆盖 ws 算出的数。
    agent_names = base.get("agent_names") or {}
    all_names = [n for n in agent_names.values() if n]
    _wm = 0
    _am = 0
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("kind") != "whisper":
                continue
            text = r.get("text") or ""
            d = r.get("data") or {}
            pair_names = {agent_names.get(d.get("frm"), d.get("frm")),
                          agent_names.get(d.get("to"), d.get("to"))}
            if "私下答" in text:
                reply = text.split("私下答：", 1)[1] \
                    if "私下答：" in text else ""
                if _vocative_mismatch(reply, pair_names, all_names):
                    _wm += 1
            elif "私下问" in text:
                # 提问正文 = 第一个全角冒号之后（"🔒 A 私下问 B：正文"，
                # 与 whisper_reask_test.py A 节的口径一致）。
                content = text.split("：", 1)[1] if "：" in text else ""
                if _vocative_mismatch(content, pair_names, all_names):
                    _am += 1
    base["whisper_replies"] = whisper_replies
    base["whisper_mismatch"] = _wm
    base["whisper_asks"] = whisper_asks
    base["whisper_ask_mismatch"] = _am
    base["safe_lines"] = safe_lines
    base["fallback_votes"] = fallback_votes
    base["publish_unavailable"] = publish_unavailable
    base["publish_unavailable_clues"] = publish_unavailable_clues
    base["route_hints_shown"] = route_hints_shown
    # 只有开关确认是 none 时，出现的通用路线提示才算"错发"；开关开着时是正常提示。
    base["wrong_hint_seqs"] = wrong_hint_seqs \
        if str(base.get("vote_hint") or "").strip().lower() == "none" else []
    base["wrong_hint_count"] = len(base["wrong_hint_seqs"])
    base["votes"] = votes
    base["ending_key"] = ending_key or base.get("ending_key")
    killers = base["killer_ids"]
    base["killer_votes"] = sum(1 for t in votes.values() if t in killers)
    base["total_votes"] = len(votes)
    counts = sorted(Counter(votes.values()).values(), reverse=True)
    base["vote_counts"] = counts
    base["has_majority"] = bool(counts) and counts[0] * 2 > len(votes)
    base["speech_texts"] = speech_texts
    base["speech_speakers"] = speech_speakers
    base["check_texts"] = check_texts
    base["chat_texts"] = speech_texts + check_texts
    if public_ids:
        base["public_clue_ids"] = public_ids
        base["public_clue_count"] = len(public_ids)
        for cid, info in base["clue_map"].items():
            info["public"] = cid in public_ids
    return base


# ---------- 规则提炼 ----------
def extract_experience(summary: Dict) -> List[Dict]:
    """规则提炼：只产方法型条目；每条带证据出处（票数/结局/线索号）。"""
    script_id = summary.get("script_id") or "general"
    room = summary.get("room") or ""
    ending = summary.get("ending_key")
    killer_votes = int(summary.get("killer_votes") or 0)
    total = int(summary.get("total_votes") or 0)
    speech = "\n".join(summary.get("speech_texts") or [])
    cfg = KEYWORD_CONFIG.get(script_id, {})
    entries: List[Dict] = []

    def _add(kind, text, evidence, sid):
        entries.append({"script_id": sid, "room": room, "ts": _now_ts(),
                        "kind": kind, "text": text, "evidence": evidence})

    # 1. 投票前先对路线和时间（结局 miss 且凶手得票不到一半）
    if ending in ("miss_killer", "miss_all") and total > 0 and killer_votes * 2 < total:
        _add("method",
             "投票前先把路线和时间对一遍再投：凶手进出案发现场的路线、每个人在关键时间点的行踪，逐一核对后再投票，不要只凭印象投。",
             {"ending_key": ending, "killer_votes": killer_votes, "total_votes": total},
             "general")
    # 2. 多数票投中（正向做法，只讲方法）
    if ending in ("catch_killer", "catch_some") and total > 0:
        _add("method",
             "投票理由里引用公开线索和时间线的做法值得保持：投票前先把理由里的每条线索和时间点核对一遍。",
             {"ending_key": ending, "killer_votes": killer_votes, "total_votes": total},
             "general")
    # 3. 票数分散、没有多数票
    if total > 0 and not summary.get("has_majority"):
        _add("method",
             "票数分散、没有多数票时，先集中讨论得票最高的两个人，把他俩的路线和时间对清楚，再投票。",
             {"vote_counts": list(summary.get("vote_counts") or []), "total_votes": total},
             "general")
    # 4. 有人的“发现真凶”目标没达成（目标复盘来源；隐藏类目标先排除）
    failed_find = 0
    for it in summary.get("goal_items") or []:
        g = (it or {}).get("goal") or ""
        if it.get("done") is False and "发现" in g and ("真凶" in g or "凶手" in g) \
                and not any(h in g for h in HIDE_GOAL_MARKERS):
            failed_find += 1
    if failed_find:
        _add("method",
             "上一局有人把票投给了不是真凶的人：投票前先把每个人的不在场证明和关键时间点逐一核对，不要只凭印象投。",
             {"failed_find_goals": failed_find},
             "general")
    # 5. 路线沉默：路线词在自由发言里几乎没被讨论（0 次，或只被一个人提到过）
    route_words = cfg.get("route") or []
    route_n, route_who = _mention_stats(
        summary.get("speech_texts") or [], summary.get("speech_speakers") or [],
        route_words) if route_words else (-1, 0)
    route_quiet = bool(route_words) and (route_n == 0 or route_who <= 1)
    if route_quiet and (summary.get("public_clue_count") or 0) >= 1:
        _add("method",
             "之前对局里，自由发言中路线几乎没被讨论：先把凶手进出案发现场的路线说清楚（楼梯、窗户、水管这些怎么走），再聊动机和嫌疑；路线没对上，投票就是猜。",
             {"route_mentions": route_n, "route_speakers": route_who,
              "public_clues": summary.get("public_clue_count")},
             "general")
    # 6. 毒物沉默：毒物词在自由发言里几乎没被讨论
    poison_words = cfg.get("poison") or []
    poison_n, poison_who = _mention_stats(
        summary.get("speech_texts") or [], summary.get("speech_speakers") or [],
        poison_words) if poison_words else (-1, 0)
    if poison_words and (poison_n == 0 or poison_who <= 1) \
            and (summary.get("public_clue_count") or 0) >= 1:
        _add("method",
             "之前对局里，自由发言中死因和毒物几乎没被讨论：先把死因和毒物/凶器对清楚：死者中的是什么毒（或死于什么凶器）、毒物在谁手里、谁接触过，再讨论嫌疑。",
             {"poison_mentions": poison_n, "poison_speakers": poison_who,
              "public_clues": summary.get("public_clue_count")},
             "general")
    # 7. 最显眼物证陷阱：某公开物证被反复提到，但路线几乎没被讨论
    if route_quiet:
        groups = ITEM_GROUPS.get(script_id, {})
        scored = []
        for label, kws in groups.items():
            n = sum(speech.count(k) for k in kws)
            if n < TRAP_MENTION_THRESHOLD:
                continue
            # 只点名“已公开”的物证：至少一条公开线索的名字/正文含该词
            public_hit = any(
                info.get("public") and any(
                    k in (info.get("name") or "") + (info.get("desc") or "") for k in kws)
                for info in (summary.get("clue_map") or {}).values())
            if public_hit:
                scored.append((n, label))
        scored.sort(reverse=True)
        if scored:
            names = "、".join(f"「{label}」" for _n, label in scored[:2])
            _add("trap",
                 f"之前对局里，公聊中{names}被反复提到，但路线几乎没被讨论；最显眼的物证不等于真相，先对路线和时间再投票。",
                 {"top_items": [{"name": label, "mentions": n} for n, label in scored[:2]],
                  "route_mentions": route_n, "route_speakers": route_who},
                 script_id)
    # 8. 关键公开线索没人引用（最多 2 条；轮次晚的优先）
    # 措辞不带时态（不写“本局”“没人引用”）：条目一旦写进库就跨局可见，
    # 带时态的断言到下一局就过期；过期由 retire_mentioned() 清理。
    key_clues = KEY_CLUES.get(script_id, {})
    clue_map = summary.get("clue_map") or {}
    missed = []
    for cid, kws in key_clues.items():
        info = clue_map.get(cid) or {}
        if not info.get("public"):
            continue
        if any(speech.count(k) > 0 for k in kws):
            continue
        missed.append((info.get("round") or 0, cid))
    missed.sort(key=lambda t: (-t[0], t[1]))
    for _rnd, cid in missed[:MAX_UNMENTIONED_PER_GAME]:
        info = clue_map[cid]
        _add("evidence",
             f"公开线索「{_display_name(info.get('name') or cid)}」已经公布，值得优先拿出来核对，再往下讨论。",
             {"clue_id": cid, "clue_name": info.get("name"), "mentions": 0},
             script_id)
    # 去重（同文只留一条）+ 上限
    seen, out = set(), []
    for e in entries:
        if e["text"] in seen:
            continue
        seen.add(e["text"])
        out.append(e)
    return out[:MAX_EXTRACT_PER_GAME]


def extract_mistakes(summary: Dict):
    """出错提炼：从终局摘要里机械检测，只产 kind="mistake" 的方法型教训。

    返回 (玩家侧条目, 裁判侧条目)。玩家侧教训复用 extract_experience 里
    规则 3/4/5/6 的触发口径（投错票、票数分散、路线/毒物沉默），措辞改写
    为教训口径；裁判侧全部要有机械证据（计数/线索号/房间号，不带人名）：
    投票兜底、错发的通用路线提示、公开决策不可用、私聊称呼错位、兜底台词。
    正文是固定模板（不含数字与人名），数字只进 evidence；同一课再犯时
    store_entries 按核心句去重，只刷新时间戳。

    目标评审"规则与模型不一致"不在此列：_review_goals 里规则覆盖会直接
    改写 items，模型原判没有留痕，数不到——不编这个数（见 autoplay._review_goals）。
    """
    script_id = summary.get("script_id") or "general"
    room = summary.get("room") or ""
    ending = summary.get("ending_key")
    killer_votes = int(summary.get("killer_votes") or 0)
    total = int(summary.get("total_votes") or 0)
    cfg = KEYWORD_CONFIG.get(script_id, {})
    player: List[Dict] = []
    referee: List[Dict] = []

    def _add(lst, text, evidence, sid):
        lst.append({"script_id": sid, "room": room, "ts": _now_ts(),
                    "kind": "mistake", "text": text, "evidence": evidence})

    # ---- 玩家侧 ----
    # M1 投错票：结局 miss 且真凶得票不到一半（规则 1/4 的口径）
    if ending in ("miss_killer", "miss_all") and total > 0 and killer_votes * 2 < total:
        _add(player, MISTAKE_TEXTS["wrong_vote"],
             {"ending_key": ending, "killer_votes": killer_votes,
              "total_votes": total}, "general")
    # M2 票数分散、没有多数票（规则 3 的口径）
    if total > 0 and not summary.get("has_majority"):
        _add(player, MISTAKE_TEXTS["vote_split"],
             {"vote_counts": list(summary.get("vote_counts") or []),
              "total_votes": total}, "general")
    # M3/M4 路线/毒物沉默（规则 5/6 的口径；只被一个人提到过也算沉默）
    route_words = cfg.get("route") or []
    route_n, route_who = _mention_stats(
        summary.get("speech_texts") or [], summary.get("speech_speakers") or [],
        route_words) if route_words else (-1, 0)
    if route_words and (route_n == 0 or route_who <= 1) \
            and (summary.get("public_clue_count") or 0) >= 1:
        _add(player, MISTAKE_TEXTS["route_silence"],
             {"route_mentions": route_n, "route_speakers": route_who,
              "public_clues": summary.get("public_clue_count")}, "general")
    poison_words = cfg.get("poison") or []
    poison_n, poison_who = _mention_stats(
        summary.get("speech_texts") or [], summary.get("speech_speakers") or [],
        poison_words) if poison_words else (-1, 0)
    if poison_words and (poison_n == 0 or poison_who <= 1) \
            and (summary.get("public_clue_count") or 0) >= 1:
        _add(player, MISTAKE_TEXTS["poison_silence"],
             {"poison_mentions": poison_n, "poison_speakers": poison_who,
              "public_clues": summary.get("public_clue_count")}, "general")

    # ---- 裁判/引擎侧 ----
    # R1 投票走了静默兜底（vote 记录 data.fallback=true 的条数；run1 这类
    # 上线前的局没有该字段，由回填按 vote_test H1/H2 的已验证结论补数）
    fb = int(summary.get("fallback_votes") or 0)
    if fb > 0:
        _add(referee, MISTAKE_TEXTS["vote_fallback"],
             {"fallback_votes": fb, "total_votes": total}, "general")
    # R2 不该出现的通用路线提示（本剧本 vote_hint=none 时 dm 记录里出现提示词）。
    # 开关本身也要再核一次：wrong_hint_count 的语义就是"错发的次数"，
    # 摘要构造层（summary_from_transcript / _record_experience）已按开关
    # 算过，这里是第二道关——开关开着时即使数子非零也不触发。
    wh = int(summary.get("wrong_hint_count") or 0)
    if wh > 0 and str(summary.get("vote_hint") or "").strip().lower() == "none":
        _add(referee, MISTAKE_TEXTS["wrong_hint"],
             {"wrong_hint_records": wh,
              "seqs": list(summary.get("wrong_hint_seqs") or [])}, script_id)
    # R3 公开决策不可用（publish 记录理由含"决策不可用"）
    pu = int(summary.get("publish_unavailable") or 0)
    if pu > 0:
        _add(referee, MISTAKE_TEXTS["publish_unavailable"],
             {"publish_unavailable": pu,
              "clue_ids": list(summary.get("publish_unavailable_clues") or [])},
             "general")
    # R4 私聊称呼错位（回复开头 12 字内以第三人名字 + "，"开场）
    wm = int(summary.get("whisper_mismatch") or 0)
    if wm > 0:
        _add(referee, MISTAKE_TEXTS["whisper_mismatch"],
             {"whisper_mismatch": wm,
              "whisper_replies": int(summary.get("whisper_replies") or 0),
              # A2 检测+重问计数（AutoPlay._mistake_stats 合并进摘要；
              # 提问+回复两侧合计，不分侧。离线摘要没有这三个键时默认 0。
              "mismatch_detected": int(summary.get("mismatch_detected") or 0),
              "reask_done": int(summary.get("reask_done") or 0),
              "reask_still_mismatch": int(summary.get("reask_still_mismatch") or 0),
              # A3 提问侧终态数 + 改投数（summary_from_ws/transcript 已数；
              # 离线摘要没有这些键时默认 0）。
              "whisper_asks": int(summary.get("whisper_asks") or 0),
              "whisper_ask_mismatch": int(summary.get("whisper_ask_mismatch") or 0),
              "ask_retargeted": int(summary.get("ask_retargeted") or 0)},
             "general")
    # R4b 私聊提问称呼错位（终态：记录里提问开头以第三人名字 + "，"开场；
    # 改投已把能改的都改了，剩下的是正文无明确称呼对象、改投不成的）。
    am = int(summary.get("whisper_ask_mismatch") or 0)
    if am > 0:
        _add(referee, MISTAKE_TEXTS["whisper_ask_mismatch"],
             {"whisper_ask_mismatch": am,
              "whisper_asks": int(summary.get("whisper_asks") or 0),
              "ask_retargeted": int(summary.get("ask_retargeted") or 0)},
             "general")
    # R5 兜底台词（SAFE_LINE / EVADE_LINES 原文在发言里出现的次数）
    sl = int(summary.get("safe_lines") or 0)
    if sl > 0:
        _add(referee, MISTAKE_TEXTS["safe_line"],
             {"safe_lines": sl}, "general")
    return player, referee


def retire_mentioned(summary: Dict, path=EXPERIENCE_PATH) -> int:
    """新鲜度规则：某条“未引用”线索在新一局里被引用后，旧条目即过期，retire。

    与规则 8 用同一定义：“被引用”= 出现在自由发言里（speech_texts；
    核对表态不算——规则 8 的 missed 判定也是这个口径，两边一致才不会
    一边 retire、一边又重新写出同一条）。只 retire kind=="evidence"
    且 evidence.clue_id 命中的条目；返回 retire 的条数。"""
    script_id = summary.get("script_id") or ""
    key_clues = KEY_CLUES.get(script_id, {})
    if not key_clues:
        return 0
    speech = "\n".join(summary.get("speech_texts") or [])
    mentioned = {cid for cid, kws in key_clues.items()
                 if any(k in speech for k in kws)}
    if not mentioned:
        return 0
    # 与 store_entries 同一把锁：同样是 load→改→save，不锁会被并发写覆盖。
    with store_lock(path):
        data = load_store(path)
        before = len(data.get("entries", []))
        data["entries"] = [e for e in data.get("entries", [])
                           if not (e.get("kind") == "evidence"
                                   and (e.get("evidence") or {}).get("clue_id") in mentioned)]
        n = before - len(data["entries"])
        if n:
            save_store(data, path)
    return n


# ---------- 技能文档同步 ----------
def sync_skill_md(path=EXPERIENCE_PATH, skill_path=SKILL_PATH) -> Optional[Path]:
    """把当前经验库摘要写回 experience_skill/SKILL.md 的「已沉淀经验」章节
    （与 referee_brain.sync_skill() 同一写法；experience.json 是唯一真相源）。

    读库+写文件全程持 store_lock（与 store_entries 同一把锁）：不同步
    的话，并发写库的进程可能在读库与写文件之间改库，SKILL.md 里就是
    一份过期快照。"""
    with store_lock(path):
        data = load_store(path)
        entries = data.get("entries", [])
        lines = ["## 已沉淀经验", "", "<!-- EXPERIENCE_START -->"]
        if not entries:
            lines.append("（暂无。跑完一局后由 autoplay 自动提炼写入。）")
        else:
            by_script: Dict[str, List[Dict]] = {}
            for e in entries:
                by_script.setdefault(e.get("script_id") or "general", []).append(e)
            for sid in sorted(by_script):
                lines.append(f"### {sid}（{len(by_script[sid])} 条）")
                for e in by_script[sid]:
                    lines.append(f"- [{e.get('kind')}] {e.get('text')}")
                lines.append("")
        lines += ["<!-- EXPERIENCE_END -->", ""]
        block = "\n".join(lines)
        try:
            p = Path(skill_path)
            s = p.read_text(encoding="utf-8") if p.exists() else ""
            if "<!-- EXPERIENCE_START -->" in s:
                pre = s.split("<!-- EXPERIENCE_START -->")[0]
            else:
                pre = s
            pre = re.sub(r"(?:\n*\s*## 已沉淀经验\s*)+$", "", pre).rstrip()
            s = pre + "\n\n" + block if pre else block
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(s, encoding="utf-8")
            return p
        except Exception:
            return None
