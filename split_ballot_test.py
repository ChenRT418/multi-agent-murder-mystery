"""示例剧本 A拆票 回归测试（mock，不联网）。

覆盖：
S1. ballot_sets 两张票独立存储、独立计票。
S2. 卧底票候选排除真凶票的投出者（_vote 全流程）。
S3. reveal 卧底结算：undercover_caught / ending_key / title / text。
S4. 平票双双出局时 undercover_accused = 平票者全员。
S5. 议会长被投出时 chair_transfer=True。
S6. 被投为真凶者的个人结局（三年之后又三年 / 圣光审判）。
S7. _vote 按 ballots 配置跑两张票（真凶票后卧底票）。
S8. find_undercover 目标规则（classify_rule_goal）。
S9. 无卧底票时 reveal 不带卧底字段（向后兼容）。

跑法：python split_ballot_test.py
"""
import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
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


_tmp = tempfile.mkdtemp(prefix="mm_split_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

# ju 角色作替身：liang_zhi=真凶（替角色02）、gu_dong=卧底目标（替角色20）
C = autoplay.AutoPlay.classify_rule_goal


def fresh_game():
    msgs = []
    g = new_game_from_db(db, "ju", out=msgs.append)
    return g, msgs


def setup_heian_like():
    """建一个带卧底票的局：真凶票投出 liang_zhi，卧底票投出 gu_dong。"""
    g, _ = fresh_game()
    ws = g.ws
    ws.endings = dict(ws.endings or {})
    ws.endings["undercover_found"] = {"title": "黑暗降临", "text": "卧底被找到。"}
    ws.endings["undercover_hidden"] = {"title": "迟到的黎明", "text": "卧底藏起来了。"}
    ws.votes = {"gu_dong": "liang_zhi", "lu_yu": "liang_zhi",
                "ji_chunyan": "liang_zhi", "liang_zhi": "gu_dong",
                "song_liaoran": "gu_dong"}
    ws.ballots = {
        "liang_zhi": {"gu_dong": True, "lu_yu": True, "ji_chunyan": True,
                      "song_liaoran": False},
        "gu_dong": {"liang_zhi": True, "lu_yu": False, "ji_chunyan": False,
                    "song_liaoran": True},
    }
    ws.nominees = ["liang_zhi", "gu_dong"]
    ws.vote_targets = ["liang_zhi"]
    ws.first_nominator = ""
    ws.ballot_sets = {
        "killer": {"votes": dict(ws.votes), "nominees": list(ws.nominees),
                   "ballots": {n: dict(v) for n, v in ws.ballots.items()},
                   "targets": ["liang_zhi"], "first_nominator": ""},
        "undercover": {"votes": {"gu_dong": "gu_dong", "lu_yu": "gu_dong",
                                 "ji_chunyan": "gu_dong",
                                 "song_liaoran": "gu_dong"},
                       "nominees": ["gu_dong"],
                       "ballots": {"gu_dong": {"lu_yu": True, "ji_chunyan": True,
                                               "song_liaoran": True,
                                               "liang_zhi": False}},
                       "targets": ["gu_dong"], "first_nominator": ""},
    }
    return g


# ---------- S1：两张票独立 ----------
g = setup_heian_like()
ws = g.ws
check("S1 killer 计票独立",
      ws.ballot_counts() == {"liang_zhi": 3, "gu_dong": 2}, ws.ballot_counts())
check("S1 undercover 计票独立",
      ws.ballot_counts("undercover") == {"gu_dong": 3},
      ws.ballot_counts("undercover"))
check("S1 tally_top 分票",
      ws.tally_top(1) == ["liang_zhi"]
      and ws.tally_top(1, "undercover") == ["gu_dong"],
      (ws.tally_top(1), ws.tally_top(1, "undercover")))

# ---------- S3：卧底结算 ----------
g = setup_heian_like()
res = g.ws.reveal()
check("S3 卧底被找到（undercover_caught）",
      res.get("undercover_caught") is True, res)
check("S3 卧底结局键 undercover_found",
      res.get("undercover_ending_key") == "undercover_found", res)
check("S3 卧底标题/正文来自 endings",
      res.get("undercover_title") == "黑暗降临"
      and res.get("undercover_text") == "卧底被找到。", res)
check("S3 卧底 accused 为 gu_dong",
      res.get("undercover_accused") == ["gu_dong"], res)
check("S3 真凶结局不受卧底票影响",
      res.get("ending_key") == "catch_killer" and res.get("caught") is True,
      res)

# 卧底未被找到：卧底票投出别人
g = setup_heian_like()
g.ws.ballot_sets["undercover"]["ballots"] = {
    "lu_yu": {"gu_dong": True, "liang_zhi": True, "ji_chunyan": True,
              "song_liaoran": True}}
g.ws.ballot_sets["undercover"]["nominees"] = ["lu_yu"]
g.ws.ballot_sets["undercover"]["targets"] = ["gu_dong"]
res = g.ws.reveal()
check("S3 卧底未被找到（投出非目标）",
      res.get("undercover_caught") is False
      and res.get("undercover_ending_key") == "undercover_hidden", res)

# ---------- S4：双双出局 ----------
g = setup_heian_like()
g.ws.tie_revote = {"undercover": {"tied": ["gu_dong", "lu_yu"], "rounds": [],
                                  "resolved_by": "double_out"}}
res = g.ws.reveal()
check("S4 double_out 时 accused = 平票者全员",
      res.get("undercover_accused") == ["gu_dong", "lu_yu"], res)
check("S4 double_out 且目标在内算找到",
      res.get("undercover_caught") is True, res)

# ---------- S5：议会长转让 ----------
g = setup_heian_like()
g.ws.chair_id = "gu_dong"  # 议会长 gu_dong 被卧底票投出
res = g.ws.reveal()
check("S5 议会长在 accused 里 chair_transfer=True",
      res.get("chair_transfer") is True, res)
g = setup_heian_like()
g.ws.chair_id = "lu_yu"  # 议会长 lu_yu 未被投出
res = g.ws.reveal()
check("S5 议会长未被投出 chair_transfer=False",
      res.get("chair_transfer") is False, res)

# ---------- S6：个人结局 ----------
g = setup_heian_like()
# 卧底目标 gu_dong 同时在真凶票 voted_list 里（被投为真凶）-> 三年之后又三年
g.ws.ballots = {
    "gu_dong": {"liang_zhi": True, "lu_yu": True, "ji_chunyan": True,
                "song_liaoran": True},
}
g.ws.ballot_sets["killer"]["ballots"] = {
    "gu_dong": {"liang_zhi": True, "lu_yu": True, "ji_chunyan": True,
                "song_liaoran": True},
}
g.ws.vote_targets = ["liang_zhi"]
res = g.ws.reveal()
check("S6 卧底目标被投为真凶 -> 三年之后又三年",
      res.get("killer_accused_personal_ending") == "三年之后又三年"
      and res.get("voted_list") == ["gu_dong"], res)
g = setup_heian_like()
res = g.ws.reveal()
check("S6 卧底目标未被投为真凶 -> 圣光审判",
      res.get("killer_accused_personal_ending") == "圣光审判", res)

# ---------- S7：_vote 跑两张票 ----------
class _StubDirector:
    def __init__(self, extra):
        self._extra = extra

    def vote_config(self, round_no, rounds):
        return dict(self._extra)


class _SplitAgent:
    def __init__(self, cid, noms):
        self._cid = cid
        self._noms = noms

    async def decide_vote(self, others, ballot_kind="killer", revote=False):
        if ballot_kind == "undercover":
            for c in others:
                if c["id"] == "gu_dong":
                    return VoteDecision(suspect="gu_dong", reason="卧底", confidence=3)
            return VoteDecision(suspect=others[0]["id"], reason="卧底", confidence=3)
        return VoteDecision(suspect=self._noms[self._cid], reason="提名", confidence=3)

    async def decide_ballot(self, nominee, nominator_name="", tally_so_far="",
                            vote_weight=1, ballot_kind="killer"):
        yes = nominee.get("id") in ("liang_zhi", "gu_dong")
        return BallotDecision(vote=yes, reason="表决", fallback=False)


NOMS = {"gu_dong": "liang_zhi", "lu_yu": "liang_zhi", "ji_chunyan": "liang_zhi",
        "liang_zhi": "gu_dong", "song_liaoran": "gu_dong"}
g, _ = fresh_game()
g.agent = lambda cid: _SplitAgent(cid, NOMS)
ap = autoplay.AutoPlay(g, rounds=1, delay=0, director=_StubDirector({
    "vote_targets": ["liang_zhi"],
    "ballots": [{"kind": "killer", "targets": ["liang_zhi"], "label": "真凶"},
                {"kind": "undercover", "targets": ["gu_dong"], "label": "卧底"}],
}))
asyncio.run(ap._vote())
ws = g.ws
check("S7 _vote 跑出两张票",
      set(ws.ballot_sets.keys()) == {"killer", "undercover"}, ws.ballot_sets.keys())
check("S7 真凶票投出 liang_zhi",
      ws.tally_top(1) == ["liang_zhi"], ws.tally_top(1))
check("S7 卧底票候选排除真凶票投出者（liang_zhi 不在卧底 nominees）",
      "liang_zhi" not in (ws.ballot_sets["undercover"].get("nominees") or []),
      ws.ballot_sets["undercover"].get("nominees"))
check("S7 卧底票投出 gu_dong",
      ws.tally_top(1, "undercover") == ["gu_dong"],
      ws.tally_top(1, "undercover"))
res = ws.reveal()
check("S7 两张票结算：真凶抓到 + 卧底找到",
      res.get("caught") is True and res.get("undercover_caught") is True, res)

# ---------- S8：find_undercover 规则 ----------
check("S8 卧底票投中卧底 -> find_undercover True",
      C("找到卧底", set(), ["liang_zhi"], "catch_killer", "human", False,
        undercover_targets={"gu_dong"}, undercover_ids={"gu_dong"})
      == ("find_undercover", True))
check("S8 卧底票投错 -> find_undercover False",
      C("找到卧底", set(), ["liang_zhi"], "catch_killer", "human", False,
        undercover_targets={"lu_yu"}, undercover_ids={"gu_dong"})
      == ("find_undercover", False))
check("S8 未投卧底票 -> find_undercover False",
      C("查明谁是卧底", set(), ["liang_zhi"], "catch_killer", "human", False,
        undercover_targets=set(), undercover_ids={"gu_dong"})
      == ("find_undercover", False))
check("S8 找真凶目标不受卧底票影响",
      C("找到真凶", {"liang_zhi"}, ["liang_zhi"], "catch_killer", "human", False,
        undercover_targets={"gu_dong"}, undercover_ids={"gu_dong"})
      == ("find", True))

# ---------- S9：无卧底票向后兼容 ----------
g, _ = fresh_game()
ws = g.ws
ws.votes = dict(NOMS)
ws.ballots = {"liang_zhi": {"gu_dong": True, "lu_yu": True, "ji_chunyan": True,
                            "song_liaoran": False}}
ws.nominees = ["liang_zhi"]
ws.vote_targets = ["liang_zhi"]
res = ws.reveal()
check("S9 无卧底票时 reveal 无卧底字段",
      "undercover_caught" not in res and "undercover_ending_key" not in res
      and res.get("ending_key") == "catch_killer", res)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
