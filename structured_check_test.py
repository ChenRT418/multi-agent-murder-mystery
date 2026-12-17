"""公聊前结构化核对（P2）回归测试（离线，不联网）。

验证：
A. 核对提示词是通用的：含三栏（路线/死因/时间），不含任何《示例剧本 D》专名
   （401/301/太极/真鸩/安眠药/消防楼梯/水管/钱业/角色04）。
B. CharacterAgent.structured_check：桩模型返回三栏表态即原样返回，并记入
   自己的公开台词；校验驳回一次后重写；一直驳回/作答失败时给兜底三行。
C. AutoPlay._structured_check：五人表态按角色顺序进入公开对话（ws.say +
   kind="check" 记录），且下一位角色的上下文里能看到前面的表态。
D. _public_chat：核对记录先于自由发言；chat_rounds=0 时不核对；核对不产生
   新的 DM 提示文字。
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
import memory_store
import referee_director as rdir
import script_db
from main import new_game_from_db
from schema_def import JudgeResult, ThoughtResult

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


# ---------- A. 提示词通用性 ----------
extra = agents.STRUCTURED_CHECK_EXTRA
check("A1 含三栏：路线/死因/时间",
      all(k in extra for k in ("路线", "死因", "时间")), extra)
for bad in ("401", "301", "太极", "真鸩", "安眠药", "消防楼梯", "水管",
            "钱业", "角色04", "角色06"):
    check(f"A2 不含专名 {bad}", bad not in extra, extra)
check("A3 兜底是三栏不确定",
      agents.STRUCTURED_CHECK_FALLBACK.count("不确定") == 3,
      agents.STRUCTURED_CHECK_FALLBACK)

# ---------- 准备：DB 加载 ju ----------
_tmp = tempfile.mkdtemp(prefix="mm_structcheck_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

STMT = ("路线：凶手可能从窗户翻进来。\n"
        "死因：死者死于中毒，毒物在角色06手里。\n"
        "时间：20:42 左右大家都在各自房间。")
REWRITE = ("路线：不确定。\n"
           "死因：死者死于中毒，来源不确定。\n"
           "时间：20:42 左右角色06在 402，别人不确定。")

_orig_answer = llm.do_answer
_orig_validate = llm.do_validate


async def _pass_validate(*a, **k):
    return JudgeResult(pass_check=True, reason="通过", kind="none")


async def _fail_validate(*a, **k):
    return JudgeResult(pass_check=False, reason="疑似泄密", kind="leak")


def _run(coro):
    return asyncio.run(coro)


# ---------- B. structured_check ----------
msgs = []
game = new_game_from_db(db, "ju", out=msgs.append)
cid = "gu_dong"
agent = game.agent(cid)

calls = []


async def _answer_ok(sys_prompt, history, **kw):
    calls.append(history)
    return STMT


llm.do_answer = _answer_ok
llm.do_validate = _pass_validate
try:
    got = _run(agent.structured_check())
finally:
    llm.do_answer = _orig_answer
    llm.do_validate = _orig_validate
check("B1 桩模型的三栏表态原样返回", got == STMT, got)
check("B2 表态记入自己的公开台词", STMT in agent.own_lines, agent.own_lines)

# 校验驳回一次 -> 重写一次
calls.clear()
validate_calls = [0]


async def _validate_once(*a, **k):
    validate_calls[0] += 1
    if validate_calls[0] == 1:
        return JudgeResult(pass_check=False, reason='疑似泄密', kind='leak')
    return JudgeResult(pass_check=True, reason='通过', kind='none')


answers = [STMT, REWRITE]


async def _answer_twice(sys_prompt, history, **kw):
    return answers.pop(0)


llm.do_answer = _answer_twice
llm.do_validate = _validate_once
try:
    got2 = _run(agent.structured_check())
finally:
    llm.do_answer = _orig_answer
    llm.do_validate = _orig_validate
check("B3 校验驳回后重写并返回重写版", got2 == REWRITE, got2)

# 一直驳回 -> 兜底
llm.do_answer = _answer_ok
llm.do_validate = _fail_validate
try:
    got3 = _run(agent.structured_check())
finally:
    llm.do_answer = _orig_answer
    llm.do_validate = _orig_validate
check("B4 一直驳回时返回兜底三行", got3 == agents.STRUCTURED_CHECK_FALLBACK, got3)

# 作答失败 -> 兜底（重试 4 次；测试里把 sleep 换成空操作，省时间）
raise_calls = [0]


async def _answer_raise(sys_prompt, history, **kw):
    raise_calls[0] += 1
    raise RuntimeError("boom")


_orig_sleep = asyncio.sleep


async def _no_sleep(s):
    return None


asyncio.sleep = _no_sleep
llm.do_answer = _answer_raise
llm.do_validate = _pass_validate
try:
    got4 = _run(agent.structured_check())
finally:
    llm.do_answer = _orig_answer
    llm.do_validate = _orig_validate
check("B5 作答失败时返回兜底三行", got4 == agents.STRUCTURED_CHECK_FALLBACK, got4)
check("B6 作答失败时重试 4 次", raise_calls[0] == 4, raise_calls)

# E. speak() 首句作答失败 -> 安全台词，不抛异常（整局不再因此中断）
raise_calls[0] = 0
llm.do_answer = _answer_raise
try:
    got5 = _run(agent.speak())
finally:
    llm.do_answer = _orig_answer
    asyncio.sleep = _orig_sleep
check("E1 speak 作答失败时返回安全台词", got5 == agents.SAFE_LINE, got5)
check("E2 speak 作答失败时同样重试 4 次", raise_calls[0] == 4, raise_calls)

# ---------- C. _structured_check：进入公开对话 ----------
msgs_c = []
game_c = new_game_from_db(db, "ju", out=msgs_c.append)
ap_c = autoplay.AutoPlay(game_c, rounds=3, delay=0, director=None,
                         round_time_limit=0)
game_c.ws.round = 1


class FakeAgent:
    def __init__(self, text):
        self.text = text

    async def structured_check(self):
        return self.text

    async def think(self):
        return ThoughtResult(thought="（想）", suspect=None, relation=None)

    async def speak(self, extra=None, channel="public"):
        return "自由发言。"


actors = ap_c.actors
check("C0 角色数为 5", len(actors) == 5, actors)
for c in actors:
    game_c.agents[c] = FakeAgent(f"路线：{c}版路线。\n死因：{c}版死因。\n时间：{c}版时间。")
_run(ap_c._structured_check())
kinds_c = [m.get("kind") for m in msgs_c]
check("C1 发出 5 条 kind=check 记录", kinds_c.count("check") == 5, kinds_c)
check("C2 核对不产生新的 DM 记录", "dm" not in kinds_c, kinds_c)
check("C3 check 记录按角色顺序",
      [m.get("data", {}).get("agent") for m in msgs_c if m.get("kind") == "check"] == actors,
      [m.get("data", {}).get("agent") for m in msgs_c if m.get("kind") == "check"])
hist = game_c.ws.global_chat_history
check("C4 5 条表态都进了公开对话", len(hist) == 5
      and all(f"{c}版路线" in h["content"] for c, h in zip(actors, hist)), hist)
# 下一位角色的上下文能看到表态
real = agents.CharacterAgent(actors[0], game_c.ws)
ctx = real._context()
check("C5 后续发言的上下文含他人的核对表态",
      f"{actors[1]}版路线" in ctx, ctx[-500:])

# ---------- D. _public_chat：核对先于自由发言 ----------
msgs_d = []
game_d = new_game_from_db(db, "ju", out=msgs_d.append)
ap_d = autoplay.AutoPlay(game_d, rounds=3, delay=0, director=None,
                         chat_rounds=1, ask_times=0, do_graph=False,
                         round_time_limit=0)
game_d.ws.round = 1
for c in ap_d.actors:
    game_d.agents[c] = FakeAgent(f"路线：{c}版路线。\n死因：{c}版死因。\n时间：{c}版时间。")
_run(ap_d._public_chat())
seqs = [(m.get("seq"), m.get("kind")) for m in msgs_d]
first_check = min(s for s, k in seqs if k == "check")
first_speech = min(s for s, k in seqs if k == "speech")
check("D1 核对记录先于自由发言", first_check < first_speech, seqs)
check("D2 本轮共 5 条核对",
      sum(1 for _, k in seqs if k == "check") == 5, seqs)

msgs_e = []
game_e = new_game_from_db(db, "ju", out=msgs_e.append)
ap_e = autoplay.AutoPlay(game_e, rounds=3, delay=0, director=None,
                         chat_rounds=0, round_time_limit=0)
game_e.ws.round = 1
for c in ap_e.actors:
    game_e.agents[c] = FakeAgent("路线：x。\n死因：x。\n时间：x。")
_run(ap_e._public_chat())
check("D3 chat_rounds=0 时不核对",
      all(m.get("kind") != "check" for m in msgs_e), msgs_e)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
