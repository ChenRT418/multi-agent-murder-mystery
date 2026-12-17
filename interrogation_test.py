"""示例剧本 B 侦探逼供 3 问 回归测试（mock，不联网）。

覆盖：
I1. _interrogate() 问满 3 轮，ws.interrogation 记 3 条（question/answer/round）。
I2. 侦探提名凶手时，提名循环内触发逼供（3 条记录在第一张表决前）。
I3. 侦探提名非凶手时不触发逼供。
I4. 非侦探提名凶手时不触发逼供。
I5. _interrogate() 幂等：第二次调用是空操作。
I6. 凶手回答提示词含“不能说谎”与“只能说出你剧本里的内容”。
I7. to_dict/from_dict 往返保留 interrogation。
I8. 预算耗尽时逼供跳过并记一条 system 说明，不断局。
I9. 逼供问答不进 experience 的 speech_texts（自由发言统计排除）。
I10. 逼供问答写进公开对话（global_chat_history 含 6 条（逼供）/（供认））。

跑法：python interrogation_test.py
"""
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import experience
import referee_director
import llm
import memory_store
import script_db
from main import new_game_from_db
from schema_def import BallotDecision, InterrogationAnswer, VoteDecision

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


_tmp = tempfile.mkdtemp(prefix="mm_interr_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

# 沧海角色：geng_shicheng（侦探）、zhang_lan（凶手）、luo_he（幕后）
DETECTIVE = "geng_shicheng"
KILLER = "zhang_lan"
MASTERMIND = "luo_he"


def fresh_canghai():
    msgs = []
    g = new_game_from_db(db, "sample-b", out=msgs.append)
    return g, msgs


def make_ap(g):
    """带真 director 的 AutoPlay（_vote_config 读 DB vote_rules）。"""
    director = referee_director.RefereeDirector(
        db, "sample-b", room_id="test", game=g)
    return autoplay.AutoPlay(g, rounds=3, delay=0, director=director)


class _CanghaiAgent:
    def __init__(self, cid, noms=None):
        self._cid = cid
        self._noms = noms or {}

    async def ask_interrogation(self, target, prior_qa):
        return f"第{len(prior_qa) + 1}问：你为什么换药？"

    async def answer_interrogation(self, question):
        return f"供认：{question}"

    async def decide_vote(self, others, ballot_kind="killer", revote=False):
        return VoteDecision(suspect=self._noms.get(self._cid, others[0]["id"]),
                            reason="提名", confidence=3)

    async def decide_ballot(self, nominee, nominator_name="", tally_so_far="",
                            vote_weight=1, ballot_kind="killer"):
        return BallotDecision(
            vote=(nominee.get("id") == self._noms.get(self._cid)),
            reason="表决", fallback=False)


# ---------- I1：问满 3 轮 ----------
g, _ = fresh_canghai()
g.agent = lambda cid: _CanghaiAgent(cid)
ap = make_ap(g)
asyncio.run(ap._interrogate(DETECTIVE, KILLER))
interr = g.ws.interrogation
check("I1 逼供 3 轮记 3 条",
      len(interr) == 3 and all(set(r.keys()) >=
                               {"questioner", "target", "question", "answer",
                                "round", "fallback"} for r in interr), interr)
check("I1 轮次 1/2/3 且问答非空",
      [r["round"] for r in interr] == [1, 2, 3]
      and all(r["question"] and r["answer"] for r in interr), interr)

# ---------- I10：写进公开对话 ----------
hist = [h for h in g.ws.global_chat_history
        if h.get("content", "").startswith(("（逼供）", "（供认）"))]
check("I10 公开对话含 6 条（逼供）/（供认）",
      len(hist) == 6, hist)

# ---------- I5：幂等 ----------
asyncio.run(ap._interrogate(DETECTIVE, KILLER))
check("I5 第二次 _interrogate() 是空操作",
      len(g.ws.interrogation) == 3, g.ws.interrogation)

# ---------- I7：快照往返 ----------
ws2 = memory_store.WorldState.from_dict(
    json.loads(json.dumps(g.ws.to_dict())))
check("I7 快照保留 interrogation",
      ws2.interrogation == g.ws.interrogation, ws2.interrogation)

# ---------- I2/I3/I4：提名循环内触发 ----------
def _vote_one_with(noms, first_nominator="geng_shicheng"):
    g, msgs = fresh_canghai()
    g.agent = lambda cid: _CanghaiAgent(cid, noms=noms)
    ap = make_ap(g)
    # 模拟终轮（R3）投票：_vote_config 按当前轮读 DB vote_rules，
    # 只有 R3 启用投票并配了 first_nominator
    g.ws.round = 3
    asyncio.run(ap._vote())
    return g, msgs, ap


# I2：侦探提名凶手 -> 触发（3 条），且在第一张表决前
NOMS_KILLER = {"geng_shicheng": "zhang_lan", "geng_caier": "zhang_lan",
               "geng_yan": "zhang_lan", "han_yulian": "zhang_lan",
               "hu_ren": "zhang_lan", "luo_he": "zhang_lan",
               "yu_ansheng": "zhang_lan", "zhang_lan": "geng_shicheng"}
g, msgs, ap = _vote_one_with(NOMS_KILLER)
check("I2 侦探提名凶手触发逼供（3 条）",
      len(g.ws.interrogation) == 3, g.ws.interrogation)
texts = [m.get("text", "") for m in msgs]
interr_idx = [i for i, t in enumerate(texts) if "逼问" in t or "供认" in t]
ballot_idx = [i for i, t in enumerate(texts) if "赞成" in t or "反对" in t]
check("I2 逼供在第一张表决前",
      interr_idx and ballot_idx and max(interr_idx) < min(ballot_idx),
      (interr_idx, ballot_idx))

# I3：侦探提名非凶手 -> 不触发
NOMS_NOT_KILLER = dict(NOMS_KILLER)
NOMS_NOT_KILLER["geng_shicheng"] = "luo_he"
g, msgs, ap = _vote_one_with(NOMS_NOT_KILLER)
check("I3 侦探提名非凶手不触发逼供",
      g.ws.interrogation == [], g.ws.interrogation)

# I4：非侦探提名凶手 -> 不触发
NOMS_OTHER = dict(NOMS_KILLER)
NOMS_OTHER["geng_shicheng"] = "han_yulian"
NOMS_OTHER["geng_caier"] = "zhang_lan"
g, msgs, ap = _vote_one_with(NOMS_OTHER)
check("I4 非侦探提名凶手不触发逼供",
      g.ws.interrogation == [], g.ws.interrogation)

# ---------- I6：凶手回答提示词 ----------
g, _ = fresh_canghai()
agent = g.agent(KILLER)
prompts = []
orig = llm.do_interrogate_answer


async def _cap_answer(sys_prompt, user_text, **kw):
    prompts.append(sys_prompt)
    return InterrogationAnswer(answer="供认：换药。")


llm.do_interrogate_answer = _cap_answer
try:
    asyncio.run(agent.answer_interrogation("你为什么换药？"))
finally:
    llm.do_interrogate_answer = orig
check("I6 凶手回答提示词含不能说谎 + 只凭剧本",
      len(prompts) == 1 and "不能说谎" in prompts[0]
      and "只能说出你剧本里的内容" in prompts[0], prompts)

# ---------- I8：预算耗尽 ----------
g, msgs = fresh_canghai()
g.agent = lambda cid: _CanghaiAgent(cid)
ap = make_ap(g)
ap._room_usage["calls"] = 10 ** 6
asyncio.run(ap._interrogate(DETECTIVE, KILLER))
check("I8 预算耗尽逼供跳过（无记录）",
      g.ws.interrogation == [], g.ws.interrogation)
check("I8 预算耗尽记一条 system 说明",
      any("逼供中断" in m.get("text", "") for m in msgs), msgs)

# ---------- I9：不进 experience 自由发言 ----------
g, _ = fresh_canghai()
g.ws.global_chat_history = [
    {"speaker": "耿世诚", "content": "（逼供）你为什么换药？"},
    {"speaker": "角色05", "content": "（供认）我换了药。"},
    {"speaker": "耿世诚", "content": "正常讨论：珍珠草的事大家怎么看？"},
]
g.ws.interrogation = [
    {"questioner": DETECTIVE, "target": KILLER,
     "question": "你为什么换药？", "answer": "我换了药。",
     "round": 1, "fallback": False}]
s = experience.summary_from_ws(g.ws, "sample-b", "test")
check("I9 speech_texts 排除逼供问答",
      s["speech_texts"] == ["正常讨论：珍珠草的事大家怎么看？"],
      s["speech_texts"])

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
