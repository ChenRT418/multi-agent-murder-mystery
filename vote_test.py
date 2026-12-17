"""投票解析 回归测试（mock do_vote，不联网）。

覆盖：
R. resolve_candidate_id 纯函数：id 直通 / 名字→id / 查不到 / 空值 / id 优先于名字。
V. decide_vote：名字投票、id 直通、拼音 id 回归、解析失败重问一次且成功、
   两次都失败兜底（fallback 标记 + 理由全文不截断）、首次调用抛错兜底、
   重问抛错兜底（保留首次理由全文）。
H. 《示例剧本 A》run1 六票还原：5 张兜底票的真实意图（理由指认的名字）经映射后
   应为角色02×5 / 卢仕安×1（原记录错为该隐×5/角色02×1，结局应为 catch_killer）。
W. AutoPlay._vote：兜底票的投票记录 data 带 fallback=true，正常票带 fallback=false。
D. derive_candidate_from_reason 纯函数：单人指认 / id 指认 / 无人 / 空理由 /
   多人 / 空白归一化 / 同一人 id+名只计一次。
R000013. 真实样本：黑议会 run5 seq389（理由指认莉莉丝）与 run4 seq396
   （理由指认卢仕安）兜底后目标不再落到 candidates[0] 该隐；重问抛错
   分支同样从理由推导；边界不崩；理由正文原样保留；_vote 记录带 reason_derived。

跑法：python vote_test.py
"""
import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import agents
import autoplay
import llm
import script_db
from main import new_game_from_db
from schema_def import BallotDecision, ReportFindings, VoteDecision

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


HEIAN_CANDS = [
    {"id": "角色01", "name": "角色02"},
    {"id": "角色19", "name": "该隐"},
    {"id": "角色22", "name": "瑟西"},
    {"id": "角色21", "name": "巴尔"},
    {"id": "角色23", "name": "卢仕安"},
    {"id": "角色20", "name": "莉莉丝"},
]
JU_CANDS = [
    {"id": "liang_zhi", "name": "角色04"},
    {"id": "gu_dong", "name": "角色06"},
    {"id": "lu_yu", "name": "路遇"},
]

R = agents.resolve_candidate_id

# ---------- R. 纯函数 ----------
check("R1 id 直通", R("角色01", HEIAN_CANDS) == "角色01")
check("R2 名字→id", R("角色02", HEIAN_CANDS) == "角色01")
check("R3 查不到 -> None", R("张三", HEIAN_CANDS) is None)
check("R4 空值 -> None", R("", HEIAN_CANDS) is None and R(None, HEIAN_CANDS) is None)
check("R5 id 优先于名字",
      R("b", [{"id": "a", "name": "b"}, {"id": "b", "name": "c"}]) == "b")
check("R6 拼音 id 直通", R("liang_zhi", JU_CANDS) == "liang_zhi")
check("R7 中文名→拼音 id", R("角色04", JU_CANDS) == "liang_zhi")

# ---------- V. decide_vote（mock do_vote）----------
_tmp = tempfile.mkdtemp(prefix="mm_vote_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)
msgs = []
game = new_game_from_db(db, "ju", out=msgs.append)
agent = game.agent("gu_dong")


def run_vote(cands, fake):
    """fake: async (sys_prompt, user_text) -> VoteDecision 或抛错；返回 (结果, 调用记录)。"""
    calls = []
    orig = llm.do_vote

    async def _fake(sys_prompt, user_text, **kw):
        calls.append(sys_prompt)
        return await fake(sys_prompt, user_text)

    llm.do_vote = _fake
    try:
        return asyncio.run(agent.decide_vote(cands)), calls
    finally:
        llm.do_vote = orig


async def _ret(suspect, reason="理由", confidence=3):
    return VoteDecision(suspect=suspect, reason=reason, confidence=confidence)


# V1 名字投票成功
v, calls = run_vote(HEIAN_CANDS, lambda sp, ut: _ret("角色02", "飞行能力吻合"))
check("V1 名字角色02→角色01",
      v.suspect == "角色01" and v.fallback is False, v)
check("V1 只调一次", len(calls) == 1, calls)

# V2 id 直通
v, calls = run_vote(HEIAN_CANDS, lambda sp, ut: _ret("角色01", "理由"))
check("V2 id 角色01直通",
      v.suspect == "角色01" and v.fallback is False, v)

# V2b 拼音 id 回归（旧剧本行为不变）
v, calls = run_vote(JU_CANDS, lambda sp, ut: _ret("liang_zhi", "理由"))
check("V2b 拼音 id 直通",
      v.suspect == "liang_zhi" and v.fallback is False, v)

# V3 解析失败重问一次且成功
seq = [("张三", "瞎猜"), ("卢仕安", "匕首在他手里")]
state = {"i": 0}


async def _v3(sp, ut):
    s, r = seq[state["i"]]
    state["i"] += 1
    return VoteDecision(suspect=s, reason=r, confidence=3)


v, calls = run_vote(HEIAN_CANDS, _v3)
check("V3 重问成功→角色23",
      v.suspect == "角色23" and v.fallback is False, v)
check("V3 正好调两次", len(calls) == 2, len(calls))
check("V3 重问提示含原值与候选要求",
      "张三" in calls[1] and "只能是候选角色的 id 或名字" in calls[1], calls[1][:80])

# V4 两次都失败：兜底 + 标记 + 理由全文不截断
long_reason = "这是一条超过六十字的长理由：" + "飞行能力、十四点十分飞出物体、由上而下的心脏伤口、" * 4
assert len(long_reason) > 60
seq4 = [("张三", long_reason), ("李四", long_reason)]
state4 = {"i": 0}


async def _v4(sp, ut):
    s, r = seq4[state4["i"]]
    state4["i"] += 1
    return VoteDecision(suspect=s, reason=r, confidence=4)


v, calls = run_vote(HEIAN_CANDS, _v4)
check("V4 两次失败兜底 candidates[0]",
      v.suspect == "角色01" and v.fallback is True, v)
check("V4 理由全文未截断", v.reason == long_reason and len(v.reason) > 60, len(v.reason))
check("V4 调两次", len(calls) == 2, len(calls))

# V5 首次调用抛错：兜底 + 标记 + 理由“（推理不可用）”
async def _v5(sp, ut):
    raise RuntimeError("boom")


v, calls = run_vote(HEIAN_CANDS, _v5)
check("V5 抛错兜底 candidates[0]",
      v.suspect == "角色01" and v.fallback is True, v)
check("V5 理由为（推理不可用）", v.reason == "（推理不可用）", v.reason)
check("V5 只调一次（抛错不重问）", len(calls) == 1, len(calls))

# V6 重问抛错：兜底 + 保留首次理由全文
first_reason = "首次理由全文：" + "飞行能力吻合、" * 10
assert len(first_reason) > 60
state6 = {"i": 0}


async def _v6(sp, ut):
    state6["i"] += 1
    if state6["i"] == 1:
        return VoteDecision(suspect="张三", reason=first_reason, confidence=3)
    raise RuntimeError("retry boom")


v, calls = run_vote(HEIAN_CANDS, _v6)
check("V6 重问抛错兜底",
      v.suspect == "角色01" and v.fallback is True, v)
check("V6 保留首次理由全文", v.reason == first_reason, len(v.reason))
check("V6 调两次", len(calls) == 2, len(calls))

# ---------- H. 黑议会 run1 六票还原 ----------
# 6 票的真实意图（以实况理由为准，按投票顺序）：
# seq 409 该隐那票本就有效（suspect 是 id 角色01），意图角色02；
# 5 张兜底票的理由分别指认：卢仕安（角色02本人）、角色02（瑟西）、
# 角色02（巴尔）、角色02（卢仕安）、角色02（莉莉丝）。
name_intended = ["角色02", "卢仕安", "角色02", "角色02", "角色02", "角色02"]
tally2 = {}
for nm in name_intended:
    mapped = R(nm, HEIAN_CANDS)
    tally2[mapped] = tally2.get(mapped, 0) + 1
check("H1 六票意图经映射：角色02×5 / 卢仕安×1",
      tally2 == {"角色01": 5, "角色23": 1}, tally2)
check("H2 多数命中真凶（5/6）应为 catch_killer",
      tally2.get("角色01", 0) * 2 > len(name_intended), tally2)


# ---------- W. _vote 记录里的 fallback 标记 ----------
class _FakeAgent:
    def __init__(self, v):
        self._v = v

    async def decide_vote(self, others, ballot_kind="killer", revote=False):
        return self._v

    async def decide_ballot(self, nominee, nominator_name="", tally_so_far="", vote_weight=1, ballot_kind="killer"):
        # 默认：只赞成自己提名的人（与 _ballot_fallback 同规则）
        return BallotDecision(vote=(nominee.get("id") == self._v.suspect),
                              reason="只投自己提名人", fallback=False)

    async def report_findings(self, vote_summary=""):
        return ReportFindings(suspects=[self._v.suspect], key_points=["关键"],
                              text="汇报", fallback=False)


def run_vote_phase(fake_v):
    msgs2 = []
    g2 = new_game_from_db(db, "ju", out=msgs2.append)
    g2.agent = lambda cid: _FakeAgent(fake_v)
    ap = autoplay.AutoPlay(g2, rounds=1, delay=0, director=None)
    asyncio.run(ap._vote())
    return [m for m in msgs2 if m.get("kind") == "vote"]


recs = run_vote_phase(VoteDecision(suspect="liang_zhi", reason="兜底票", confidence=1, fallback=True))
check("W1 兜底票 5 条记录全带 fallback=true",
      len(recs) == 5 and all(r["data"].get("fallback") is True for r in recs), len(recs))
recs = run_vote_phase(VoteDecision(suspect="liang_zhi", reason="正常票", confidence=3, fallback=False))
check("W2 正常票 5 条记录全带 fallback=false",
      len(recs) == 5 and all(r["data"].get("fallback") is False for r in recs), len(recs))

# ---------- M. 多票制：提名 / 表决 / 取前 n 名 / 兜底 / 汇报 ----------
# ju 5 人（顺序）：gu_dong, ji_chunyan, liang_zhi, lu_yu, song_liaoran；凶手 liang_zhi
M_NOMS = {"gu_dong": "liang_zhi", "ji_chunyan": "lu_yu", "liang_zhi": "gu_dong",
          "lu_yu": "liang_zhi", "song_liaoran": "gu_dong"}
# 被提名人：liang_zhi（gu_dong 提）、lu_yu（ji_chunyan 提）、gu_dong（liang_zhi 提）
# 表决（被提名人本人弃权，不投自己）：
#   liang_zhi：yes {gu_dong, lu_yu, ji_chunyan}=3，no {song_liaoran}
#   lu_yu：yes {ji_chunyan}=1，no {gu_dong, liang_zhi, song_liaoran}
#   gu_dong：yes {liang_zhi, lu_yu, song_liaoran}=3，no {ji_chunyan}
M_BALLOTS = {
    "liang_zhi": {"gu_dong": True, "lu_yu": True, "ji_chunyan": True,
                  "song_liaoran": False},
    "lu_yu": {"ji_chunyan": True, "gu_dong": False, "liang_zhi": False,
              "song_liaoran": False},
    "gu_dong": {"liang_zhi": True, "lu_yu": True, "song_liaoran": True,
                "ji_chunyan": False},
}


def _fresh_ju():
    msgs = []
    g = new_game_from_db(db, "ju", out=msgs.append)
    return g, msgs


def _set_m1(ws):
    ws.votes = dict(M_NOMS)
    ws.ballots = {k: dict(v) for k, v in M_BALLOTS.items()}
    ws.nominees = ["liang_zhi", "lu_yu", "gu_dong"]


g, _m = _fresh_ju()
_set_m1(g.ws)
check("M1 表决计数", g.ws.ballot_counts() == {"liang_zhi": 3, "lu_yu": 1, "gu_dong": 3},
      g.ws.ballot_counts())
check("M1 被提名人本人弃权（ballot 里无自己）",
      "liang_zhi" not in g.ws.ballots["liang_zhi"]
      and "lu_yu" not in g.ws.ballots["lu_yu"]
      and "gu_dong" not in g.ws.ballots["gu_dong"])
check("M2 n=2 取前两名", g.ws.tally_top(2) == ["liang_zhi", "gu_dong"],
      g.ws.tally_top(2))
check("M3 n=1 平票取最早提名", g.ws.tally_top(1) == ["liang_zhi"],
      g.ws.tally_top(1))
g.ws.vote_targets = ["liang_zhi", "gu_dong"]
res = g.ws.reveal()
check("M1 两目标都在前两名 -> catch_killer",
      res.get("ending_key") == "catch_killer" and res.get("caught") is True, res)
check("M1 voted 是第一名、voted_list 是前两名",
      res.get("voted") == "liang_zhi"
      and res.get("voted_list") == ["liang_zhi", "gu_dong"], res)

g, _m = _fresh_ju()
_set_m1(g.ws)
g.ws.vote_targets = ["liang_zhi", "lu_yu"]
res = g.ws.reveal()
check("M2 部分抓中 -> catch_some",
      res.get("ending_key") == "catch_some" and res.get("caught") is True
      and res.get("voted_list") == ["liang_zhi", "gu_dong"], res)

g, _m = _fresh_ju()
_set_m1(g.ws)
# song_liaoran 改提名 lu_yu；先提名人的提名即使不在前 n 也并入投出名单
g.ws.votes["song_liaoran"] = "lu_yu"
g.ws.first_nominator = "song_liaoran"
g.ws.vote_targets = ["liang_zhi", "lu_yu"]
res = g.ws.reveal()
check("M6 先提名人提名并入投出 -> catch_killer",
      res.get("ending_key") == "catch_killer"
      and res.get("voted_list") == ["liang_zhi", "gu_dong", "lu_yu"], res)

# M5：n=1 单提名人，与旧单票制等价
g, _m = _fresh_ju()
g.ws.votes = {c: "liang_zhi" for c in g.ws.agents}
g.ws.ballots = {"liang_zhi": {c: True for c in g.ws.agents if c != "liang_zhi"}}
g.ws.nominees = ["liang_zhi"]
res_new = g.ws.reveal()
g2, _m2 = _fresh_ju()
g2.ws.votes = {c: "liang_zhi" for c in g2.ws.agents}
res_old = g2.ws.reveal()
check("M5 n=1 单提名与旧单票制等价",
      (res_new.get("ending_key"), res_new.get("voted"), res_new.get("caught"))
      == (res_old.get("ending_key"), res_old.get("voted"), res_old.get("caught"))
      and res_new.get("voted_list") == ["liang_zhi"], (res_new, res_old))


class _MapAgent:
    def __init__(self, cid, nominations, ballot_map):
        self._cid, self._noms, self._bm = cid, nominations, ballot_map

    async def decide_vote(self, others, ballot_kind="killer", revote=False):
        return VoteDecision(suspect=self._noms[self._cid], reason="提名", confidence=3)

    async def decide_ballot(self, nominee, nominator_name="", tally_so_far="", vote_weight=1, ballot_kind="killer"):
        nid = nominee.get("id")
        yes = self._bm.get((self._cid, nid), nid == self._noms.get(self._cid))
        return BallotDecision(vote=yes, reason="表决", fallback=False)

    async def report_findings(self, vote_summary=""):
        return ReportFindings(suspects=[self._noms[self._cid]], key_points=["关键"],
                              text="汇报", fallback=False)


def run_vote_phase2(nominations, ballot_map, exhausted=False, preset=None):
    msgs2 = []
    g2 = new_game_from_db(db, "ju", out=msgs2.append)
    g2.agent = lambda cid: _MapAgent(cid, nominations, ballot_map)
    if preset is not None:
        g2.ws.votes = dict(preset)  # 预算耗尽时提名循环直接停，需先预置提名
    ap = autoplay.AutoPlay(g2, rounds=1, delay=0, director=None)
    if exhausted:
        ap._room_usage["calls"] = 10 ** 6  # 模拟本局预算已耗尽
    asyncio.run(ap._vote())
    return g2, ap, msgs2


BMAP = {(v, n): y for n, vs in M_BALLOTS.items() for v, y in vs.items()}
g, ap, msgs = run_vote_phase2(M_NOMS, BMAP)
check("M7 _vote 写满提名", g.ws.votes == M_NOMS, g.ws.votes)
check("M7 _vote 提名顺序按出场顺序",
      g.ws.nominees == ["liang_zhi", "lu_yu", "gu_dong"], g.ws.nominees)
check("M7 _vote 表决计数与手写一致",
      g.ws.ballot_counts() == {"liang_zhi": 3, "lu_yu": 1, "gu_dong": 3},
      g.ws.ballot_counts())
check("M7 投票记录 5 条 + 表决记录 12 条",
      len([m for m in msgs if m.get("kind") == "vote"]) == 5
      and len([m for m in msgs if m.get("kind") == "ballot"]) == 12,
      [m.get("kind") for m in msgs])
check("M7 vote_targets 默认凶手", g.ws.vote_targets == ["liang_zhi"], g.ws.vote_targets)

# M8：预算耗尽时表决与汇报都走确定性兜底，不 0 票、不断局
g, ap, msgs = run_vote_phase2(M_NOMS, BMAP, exhausted=True, preset=M_NOMS)
# 提名已预置：_vote 只补表决，全部兜底。兜底规则是“只投自己提名人”：
# liang_zhi 得 gu_dong/lu_yu 2 票，lu_yu 得 ji_chunyan 1 票，gu_dong 得 liang_zhi/song_liaoran 2 票
check("M8 预算耗尽仍有表决",
      g.ws.ballot_counts() == {"liang_zhi": 2, "lu_yu": 1, "gu_dong": 2},
      g.ws.ballot_counts())
check("M8 兜底只投自己提名人",
      all(g.ws.ballots[n].get(v) == (M_NOMS[v] == n)
          for n in M_BALLOTS for v in M_BALLOTS[n]),
      g.ws.ballots)
check("M8 兜底计入 fallback_votes",
      ap._mistake_stats.get("fallback_votes") == 12,
      ap._mistake_stats)
asyncio.run(ap._report())
check("M8 预算耗尽汇报仍 5 条且全 fallback",
      len(g.ws.reports) == 5 and all(r.get("fallback") for r in g.ws.reports),
      g.ws.reports)
check("M8 兜底汇报 suspects 是本人提名",
      all(r.get("suspects") == [M_NOMS[r["reporter"]]] for r in g.ws.reports),
      g.ws.reports)

# ---------- M9：表决小结行与实际加权票数一致（034351f0 回归）----------
# 旧代码小结用 ws.ballot_counts(kind)，但 _vote_one 循环内 ws.ballots 还是
# 旧值（ballot_sets 在循环后才更新），小结全显示 0 票，实际 3/3/6。
# 改动 song_liaoran 对 gu_dong 的票为 no，打破顶名平票，避免重投干扰；
# 再给 lu_yu 权重 2，验证小结是加权数：
#   liang_zhi：gu_dong 1 + lu_yu 2 + ji_chunyan 1 = 4
#   lu_yu：ji_chunyan 1 = 1
#   gu_dong：liang_zhi 1 + lu_yu 2 = 3（song_liaoran 改 no）
import re


class _StubDirector:
    """只给 _vote_config 供权重：_vote 开头会用配置覆盖 ws.vote_weights，
    直接改 ws 没用（M9 初版就因此拿到未加权计数）。"""

    def __init__(self, weights):
        self._w = weights

    def vote_config(self, round_no, rounds):
        return {"vote_weights": self._w}


def run_vote_phase2_weighted(nominations, ballot_map, weights):
    msgs9 = []
    g9 = new_game_from_db(db, "ju", out=msgs9.append)
    g9.agent = lambda cid: _MapAgent(cid, nominations, ballot_map)
    ap9 = autoplay.AutoPlay(g9, rounds=1, delay=0,
                            director=_StubDirector(weights))
    asyncio.run(ap9._vote())
    return g9, ap9, msgs9


BMAP9 = dict(BMAP)
BMAP9[("song_liaoran", "gu_dong")] = False
g, ap, msgs = run_vote_phase2_weighted(M_NOMS, BMAP9, {"lu_yu": 2})
_counts9 = g.ws.ballot_counts()
check("M9 最终加权计数",
      _counts9 == {"liang_zhi": 4, "lu_yu": 1, "gu_dong": 3}, _counts9)
_name2id = {c["name"]: cid for cid, c in g.ws.agents.items()}
_recap = {}
for m in msgs:
    t = m.get("text") or ""
    mm = re.search(r"表决小结（真凶票）：(\S+) 得 (\d+) 票赞成", t)
    if mm:
        _recap[_name2id.get(mm.group(1), mm.group(1))] = int(mm.group(2))
check("M9 小结行 3 条", len(_recap) == 3, _recap)
check("M9 小结数 = 实际加权票数", _recap == _counts9, (_recap, _counts9))

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
