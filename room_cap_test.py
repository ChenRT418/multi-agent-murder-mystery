"""房间上限腾位置 回归测试（不联网，不起服务）。

覆盖 _evict_ended_rooms：
R1 20 间已结束 -> 腾 1 间（只够开一局），最旧的先走；
R2 1 间未打完 + 19 间已结束 -> 只腾已结束，未打完保留；
R3 20 间全未打完 -> 腾 0 间；
R4 有观众在看的已结束房间不腾；
R5 未满 20 间 -> 不动；
R6 20 间已结束且都有观众 -> 腾 0 间。

背景：2026-11-22 重跑批，20 间全是已结束，建房 429 卡住整批。

跑法：python room_cap_test.py
"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))
import server

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


def _room(phase, conns=()):
    return SimpleNamespace(game=SimpleNamespace(ws=SimpleNamespace(phase=phase)),
                           conns=set(conns))


_orig = dict(server.ROOMS)
try:
    server.ROOMS.clear()
    for i in range(20):
        server.ROOMS[f"r{i:02d}"] = _room("end")
    n = server._evict_ended_rooms()
    check("R1 20 间已结束腾 1 间", n == 1 and len(server.ROOMS) == 19, (n, len(server.ROOMS)))
    check("R1 最旧的已结束房间先走", "r00" not in server.ROOMS and "r19" in server.ROOMS)

    server.ROOMS.clear()
    server.ROOMS["live1"] = _room("public_chat")
    for i in range(19):
        server.ROOMS[f"r{i:02d}"] = _room("end")
    n = server._evict_ended_rooms()
    check("R2 未打完保留、已结束腾 1 间",
          n == 1 and len(server.ROOMS) == 19 and "live1" in server.ROOMS,
          (n, len(server.ROOMS)))

    server.ROOMS.clear()
    for i in range(20):
        server.ROOMS[f"r{i:02d}"] = _room("public_chat")
    n = server._evict_ended_rooms()
    check("R3 全未打完腾 0 间", n == 0 and len(server.ROOMS) == 20, (n, len(server.ROOMS)))

    server.ROOMS.clear()
    for i in range(20):
        server.ROOMS[f"r{i:02d}"] = _room("end", conns={"ws1"} if i == 0 else ())
    n = server._evict_ended_rooms()
    check("R4 有观众的已结束房间不腾",
          n == 1 and len(server.ROOMS) == 19 and "r00" in server.ROOMS,
          (n, len(server.ROOMS)))

    server.ROOMS.clear()
    for i in range(19):
        server.ROOMS[f"r{i:02d}"] = _room("end")
    n = server._evict_ended_rooms()
    check("R5 未满 20 间不动", n == 0 and len(server.ROOMS) == 19, (n, len(server.ROOMS)))

    server.ROOMS.clear()
    for i in range(20):
        server.ROOMS[f"r{i:02d}"] = _room("end", conns={"ws1"})
    n = server._evict_ended_rooms()
    check("R6 都有观众腾 0 间", n == 0 and len(server.ROOMS) == 20, (n, len(server.ROOMS)))
finally:
    server.ROOMS.clear()
    server.ROOMS.update(_orig)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
