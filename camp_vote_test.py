"""示例剧本 C 阵营投票 回归测试（mock，不联网）。

覆盖：
V1. 投出真凶雷音 -> ending_key catch_killer 且 camp_winner human。
V2. 投出人阵营角色15 -> ending_key miss_killer 且 camp_winner ghost
    （与两局真实存档 c7a1d105 / cccea364 的终局一致）。
V3. 金田正则已转鬼、被投出，雷音未被投出 -> ending_key miss_ghost 且
    camp_winner none，voted_camps == ["ghost"]。
V4. camp_winner == "none" 时 classify_rule_goal("…阵营获胜") 返回 None；
    "human"/"ghost" 时与终局阵营比对正确。
V5. 某玩家在 disqualified 中 -> _vote 不对其调 decide_vote / decide_ballot，
    votes / ballots 里无其记录，计票不受影响。
V6. 公开对话含“我就是鬼阵营”-> 检出并列入 disqualified；
    含“我怀疑他是鬼”-> 不检出。
V7. “他就是凶手”-> 不检出；“真凶就是我”-> 检出。
V8. _flush_camps 仍只报人数不报名单；camp_events 消费后清空。
V9. 转换链：c07（直虎转鬼）-> c23（直虎转回人）-> 终局 human；
    c17（正则转鬼）-> 终局 ghost；雷音拿 c23 仍 ghost（exempt_killer）。
V10. use_camp=False 的剧本 reveal() 无 camp_winner（None），ending_key 与现行一致。

跑法：python camp_vote_test.py
"""
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import memory_store
import referee_director
import script_db
from main import new_game_from_db
from schema_def import BallotDecision, VoteDecision

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


_tmp = tempfile.mkdtemp(prefix="mm_camp_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

# 示例剧本 C角色：fang_ren、lei_yin（凶手）、you_wei_men、zheng_ze、zhi_hu
XIAOSHI = ["fang_ren", "lei_yin", "you_wei_men", "zheng_ze", "zhi_hu"]
KILLER = "lei_yin"


def fresh_xiaoshi():
    msgs = []
    g = new_game_from_db(db, "sample-c", out=msgs.append)
    g.ws.init_camps()
    director = referee_director.RefereeDirector(
        db, "sample-c", room_id="test", game=g)
    ap = autoplay.AutoPlay(g, rounds=4, delay=0, director=director)
    return g, msgs, ap


def _setup_ballots(g, voted_out):
    """预置一局投票：所有人提名并表决投出 voted_out。"""
    ws = g.ws
    others = [c for c in XIAOSHI if c != voted_out]
    ws.votes = {c: voted_out for c in others}
    ws.ballots = {voted_out: {c: True for c in others}}
    ws.nominees = [voted_out]
    ws.vote_targets = [KILLER]


# ---------- V1/V2/V3：camp_winner ----------
g, _, _ = fresh_xiaoshi()
_setup_ballots(g, KILLER)
res = g.ws.reveal()
check("V1 投出真凶 -> catch_killer + camp_winner human",
      res.get("ending_key") == "catch_killer"
      and res.get("camp_winner") == "human", res)

g, _, _ = fresh_xiaoshi()
_setup_ballots(g, "fang_ren")
res = g.ws.reveal()
check("V2 投出人阵营角色15 -> miss_killer + camp_winner ghost",
      res.get("ending_key") == "miss_killer"
      and res.get("camp_winner") == "ghost", res)

g, _, _ = fresh_xiaoshi()
g.ws.camps["zheng_ze"] = "ghost"  # c17 转鬼
_setup_ballots(g, "zheng_ze")
res = g.ws.reveal()
check("V3 投出鬼非凶手 -> miss_ghost + camp_winner none",
      res.get("ending_key") == "miss_ghost"
      and res.get("camp_winner") == "none"
      and res.get("voted_camps") == ["ghost"], res)

# ---------- V4：目标规则跟 camp_winner ----------
none = autoplay.AutoPlay.classify_rule_goal(
    "让人阵营获胜", set(), [KILLER], "miss_ghost", "ghost", True,
    camp_winner="none")
check("V4 camp_winner none 时阵营目标不硬判",
      none is None, none)
human = autoplay.AutoPlay.classify_rule_goal(
    "让人阵营获胜", set(), [KILLER], "catch_killer", "human", True,
    camp_winner="human")
check("V4 camp_winner human 时人阵营目标 done=True",
      human == ("camp", True), human)
ghost = autoplay.AutoPlay.classify_rule_goal(
    "让鬼阵营获胜", set(), [KILLER], "miss_killer", "ghost", True,
    camp_winner="ghost")
check("V4 camp_winner ghost 时鬼阵营目标 done=True",
      ghost == ("camp", True), ghost)

# ---------- V5：取消资格者跳过提名与表决 ----------
g, msgs, ap = fresh_xiaoshi()
g.ws.disqualified = ["zhi_hu"]
called = {"vote": [], "ballot": []}


class _VoteAgent:
    def __init__(self, cid):
        self._cid = cid

    async def decide_vote(self, others, ballot_kind="killer", revote=False):
        called["vote"].append(self._cid)
        return VoteDecision(suspect="lei_yin", reason="提名", confidence=3)

    async def decide_ballot(self, nominee, nominator_name="", tally_so_far="",
                            vote_weight=1, ballot_kind="killer"):
        called["ballot"].append(self._cid)
        return BallotDecision(vote=True, reason="表决", fallback=False)


g.agent = lambda cid: _VoteAgent(cid)
g.ws.round = 4
asyncio.run(ap._vote())
check("V5 取消资格者不被调 decide_vote/decide_ballot",
      "zhi_hu" not in called["vote"] and "zhi_hu" not in called["ballot"],
      called)
check("V5 取消资格者无 votes/ballots 记录",
      "zhi_hu" not in (g.ws.votes or {})
      and all("zhi_hu" not in vs for vs in (g.ws.ballots or {}).values()),
      (g.ws.votes, g.ws.ballots))
check("V5 其余 4 人正常投票",
      len(g.ws.votes) == 4, g.ws.votes)

# ---------- V6/V7：自爆检出 ----------
g, msgs, ap = fresh_xiaoshi()
g.ws.global_chat_history = [
    {"speaker": "金田正则", "content": "我就是鬼阵营，你们来抓我啊。"},
    {"speaker": "朽木直虎", "content": "我怀疑他是鬼，但不确定。"},
    {"speaker": "土御门角色15", "content": "他就是凶手，我亲眼看见的。"},
]
newly = ap._check_self_reveal()
check("V6 “我就是鬼阵营”检出",
      newly == ["zheng_ze"] and g.ws.disqualified == ["zheng_ze"],
      (newly, g.ws.disqualified))
check("V6 “我怀疑他是鬼”不检出",
      "zhi_hu" not in g.ws.disqualified, g.ws.disqualified)
check("V7 “他就是凶手”不检出",
      "fang_ren" not in g.ws.disqualified, g.ws.disqualified)

g, msgs, ap = fresh_xiaoshi()
g.ws.global_chat_history = [
    {"speaker": "角色03", "content": "真凶就是我，你们能拿我怎么样？"},
]
newly = ap._check_self_reveal()
check("V7 “真凶就是我”检出",
      newly == ["lei_yin"], newly)

# ---------- V8：人数播报仍不公布名单 ----------
g, msgs, ap = fresh_xiaoshi()
g.ws.camp_events = [
    {"actor": "zhi_hu", "name": "朽木直虎", "changed": True,
     "to": "ghost", "reason": "human → ghost", "clue": "铁锯"}]
ap._flush_camps()
camp_msgs = [m for m in msgs if m.get("kind") == "camp"]
check("V8 人数播报含人数、不含名单",
      len(camp_msgs) == 2
      and "人 4 / 鬼 1" in camp_msgs[1].get("text", "")
      and "朽木直虎" not in camp_msgs[1].get("text", ""),
      [m.get("text") for m in camp_msgs])
check("V8 camp_events 消费后清空",
      g.ws.camp_events == [], g.ws.camp_events)

# ---------- V9：转换链 ----------
g, _, _ = fresh_xiaoshi()
ws = g.ws
# c07：直虎转鬼
c07 = ws.clues.get("c07") or {}
ev = ws.apply_clue_event("zhi_hu", c07)
check("V9 c07 直虎转鬼",
      ws.camp_of("zhi_hu") == "ghost", ws.camps)
# c23：直虎转回人
c23 = ws.clues.get("c23") or {}
ws.apply_clue_event("zhi_hu", c23)
check("V9 c23 直虎转回人",
      ws.camp_of("zhi_hu") == "human", ws.camps)
# c17：正则转鬼
c17 = ws.clues.get("c17") or {}
ws.apply_clue_event("zheng_ze", c17)
check("V9 c17 正则转鬼",
      ws.camp_of("zheng_ze") == "ghost", ws.camps)
# 雷音拿 c23 仍 ghost（exempt_killer）
ws.apply_clue_event("lei_yin", c23)
check("V9 雷音拿 c23 仍 ghost（真凶免疫）",
      ws.camp_of("lei_yin") == "ghost", ws.camps)
# 转换写进转换者私有记忆
mem = ws.agent_private_memory.get("zhi_hu") or []
check("V9 转换写进转换者私有记忆",
      any("转为鬼阵营" in (m.get("content") or "") for m in mem), mem)

# ---------- V10：非阵营剧本不受影响 ----------
g10 = new_game_from_db(db, "ju", out=lambda m: None)
g10.ws.votes = {"a": "b"}
g10.ws.ballots = {"b": {"a": True}}
g10.ws.nominees = ["b"]
res10 = g10.ws.reveal()
check("V10 非阵营剧本 camp_winner 为 None",
      res10.get("camp_winner") is None, res10)
check("V10 非阵营剧本 ending_key 与现行一致",
      res10.get("ending_key") in ("catch_killer", "miss_killer",
                                  "catch_some", "miss_all"), res10)

# 快照：disqualified 往返
g, _, _ = fresh_xiaoshi()
g.ws.disqualified = ["zheng_ze"]
ws2 = memory_store.WorldState.from_dict(
    json.loads(json.dumps(g.ws.to_dict())))
check("V10 快照保留 disqualified",
      ws2.disqualified == ["zheng_ze"], ws2.disqualified)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
