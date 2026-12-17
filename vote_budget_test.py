"""预算隔离 回归测试（不联网）。

覆盖：
B. llm.room_usage：contextvar 计数只在激活的任务里生效；两个并发任务的
   计数互不干扰；全局 USAGE 仍累计全部。
R. AutoPlay._budget_ok：按本局用量（_room_usage）算；两个实例互不干扰；
   直接调 _vote/_report（不在 run() 里）时用量为 0，不拦截。

跑法：python vote_budget_test.py
"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import llm
import script_db
from main import new_game_from_db

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


class _Resp:
    usage = None


def _tick(n=1):
    for _ in range(n):
        llm._record_usage("qwen3.8-flash", _Resp())


# ---------- B. room_usage 上下文 ----------
c1, c2 = {"calls": 0}, {"calls": 0}
base = llm.USAGE["calls"]
with llm.room_usage(c1):
    _tick(3)
check("B1 激活上下文里调用计入 counter", c1["calls"] == 3, c1)
check("B2 未激活的 counter 不变", c2["calls"] == 0, c2)
_tick(2)
check("B3 上下文外不计入 counter", c1["calls"] == 3, c1)
check("B4 全局 USAGE 累计全部", llm.USAGE["calls"] == base + 5, llm.USAGE["calls"])


async def _task_counter(counter, n):
    with llm.room_usage(counter):
        _tick(n)
        await asyncio.sleep(0)  # 让出控制权，模拟并发交错
        _tick(n)
        return counter["calls"]


async def _both():
    return await asyncio.gather(_task_counter({"calls": 0}, 3),
                                _task_counter({"calls": 0}, 5))


r1, r2 = asyncio.run(_both())
check("B5 两个并发任务计数互不干扰", (r1, r2) == (6, 10), (r1, r2))

# ---------- R. AutoPlay._budget_ok 按本局用量 ----------
import shutil
_tmp = tempfile.mkdtemp(prefix="mm_budget_")
shutil.copyfile("scripts.db", Path(_tmp) / "scripts.db")
db = script_db.ScriptDB(Path(_tmp) / "scripts.db")


def _ap():
    g = new_game_from_db(db, "ju", out=lambda m: None)
    return autoplay.AutoPlay(g, rounds=1, delay=0, director=None, max_calls=100)


ap1, ap2 = _ap(), _ap()
ap1._room_usage["calls"] = 95  # 本局用了 95/100，只剩 5 < vote_reserve(32)
check("R1 本局用量超预留 -> False", ap1._budget_ok() is False)
check("R2 另一局用量为 0 -> True", ap2._budget_ok() is True)
ap1._room_usage["calls"] = 60  # 剩 40 >= vote_reserve(32)，但 < 报告预留？
check("R3 剩 40 >= vote_reserve -> True", ap1._budget_ok() is True)
ap1._room_usage["calls"] = 95
check("R4 投票阶段用 report_reserve(7)：剩 5 < 7 -> False",
      ap1._budget_ok(reserve=ap1._report_reserve) is False)
ap1._room_usage["calls"] = 95
check("R5 汇报阶段 reserve=0：剩 5 >= 0 -> True",
      ap1._budget_ok(reserve=0) is True)
ap1._room_usage["calls"] = 100
check("R6 用满 100：汇报阶段 reserve=0 也 False",
      ap1._budget_ok(reserve=0) is False)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
