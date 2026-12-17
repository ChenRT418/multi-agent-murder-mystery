"""DM 投票阶段空间引导 回归测试（离线，不联网）。

验证：
A. DB 里 ju 的 phase_lines.vote 已含 301 在 401 正下方 + 消防楼梯（YAML 与 DB 一致）。
B. AutoPlay._enter("vote") 同时输出新的 phase_lines.vote 文本与引擎层通用提醒；
   _enter("search") 不输出提醒。
C. 控制台路径 Game.goto_next() 进入 vote 阶段时同样输出通用提醒。
"""
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import memory_store
import referee_director as rdir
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


_tmp = tempfile.mkdtemp(prefix="mm_votehint_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

# A. load_worldstate 读到的 vote 行
ws = memory_store.WorldState()
rep = rdir.load_worldstate(db, "ju", ws)
check("A1 ju 装配成功", rep.get("ok"), rep)
vote_line = (ws.phase_lines or {}).get("vote", "")
check("A2 vote 行含 301 在 401 正下方", "301 就在 401 的正下方" in vote_line, vote_line)
check("A3 vote 行含消防楼梯", "消防楼梯" in vote_line, vote_line)
check("A4 vote 行含水管", "水管" in vote_line, vote_line)

# B. AutoPlay._enter("vote")
msgs = []
game = new_game_from_db(db, "ju", out=msgs.append)
ap = autoplay.AutoPlay(game, rounds=3, delay=0, director=None)
game.ws.round = 3
ap._enter("vote")
texts = [(m.get("kind"), m.get("text") or m.get("content") or "") for m in msgs]
joined = "\n".join(t for _, t in texts)
dm_texts = [t for k, t in texts if k == "dm"]
check("B1 _enter(vote) 输出了 phase_lines.vote 文本",
      any("301 就在 401 的正下方" in t for t in dm_texts), dm_texts)
check("B2 _enter(vote) 输出了引擎层通用提醒",
      any("凶手是怎么进入案发现场的" in t and "消防楼梯" in t for t in dm_texts),
      dm_texts)
check("B3 提醒只在 vote 阶段出现一次", sum("凶手是怎么进入案发现场" in t for t in dm_texts) == 1,
      dm_texts)

msgs2 = []
game2 = new_game_from_db(db, "ju", out=msgs2.append)
ap2 = autoplay.AutoPlay(game2, rounds=3, delay=0, director=None)
game2.ws.round = 1
ap2._enter("search")
joined2 = "\n".join((m.get("text") or m.get("content") or "") for m in msgs2)
check("B4 _enter(search) 不输出投票提醒", "凶手是怎么进入案发现场" not in joined2, joined2)

# C. 控制台路径 goto_next
msgs3 = []
game3 = new_game_from_db(db, "ju", out=msgs3.append)
game3.ws.phase = "private_chat"
game3.ws.round = 3
game3.goto_next()
joined3 = "\n".join((m.get("text") or m.get("content") or "") for m in msgs3)
check("C1 goto_next 进入 vote 阶段", game3.ws.phase == "vote", game3.ws.phase)
check("C2 goto_next 输出了引擎层通用提醒",
      "凶手是怎么进入案发现场" in joined3, joined3)
check("C3 goto_next 输出了新的 phase_lines.vote 文本",
      "301 就在 401 的正下方" in joined3, joined3)

# D. P2：终轮公聊的路线提醒（不要等到投票才想）
# D1. DB 里 ju 的 phase_lines.public_chat 已含 301/消防楼梯/水管
ws_d = memory_store.WorldState()
rep_d = rdir.load_worldstate(db, "ju", ws_d)
pc_line = (ws_d.phase_lines or {}).get("public_chat", "")
check("D1 public_chat 行含 301 在 401 正下方", "301 就在 401 的正下方" in pc_line, pc_line)
check("D2 public_chat 行含消防楼梯+水管", "消防楼梯" in pc_line and "水管" in pc_line, pc_line)

# D2. AutoPlay._enter("public_chat")：终轮出提醒，非终轮不出
msgs4 = []
game4 = new_game_from_db(db, "ju", out=msgs4.append)
ap4 = autoplay.AutoPlay(game4, rounds=3, delay=0, director=None)
game4.ws.round = 3
ap4._enter("public_chat")
dm4 = [m.get("text") or m.get("content") or "" for m in msgs4 if m.get("kind") == "dm"]
check("D3 _enter(public_chat) 终轮输出了引擎层路线提醒",
      any("把每一条进出路线和时间对一遍，再往下盘" in t for t in dm4), dm4)
check("D4 _enter(public_chat) 终轮输出了新的 phase_lines.public_chat 文本",
      any("301 就在 401 的正下方" in t for t in dm4), dm4)
check("D5 路线提醒在终轮公聊只出现一次",
      sum("把每一条进出路线和时间对一遍，再往下盘" in t for t in dm4) == 1, dm4)

msgs5 = []
game5 = new_game_from_db(db, "ju", out=msgs5.append)
ap5 = autoplay.AutoPlay(game5, rounds=3, delay=0, director=None)
game5.ws.round = 1
ap5._enter("public_chat")
joined5 = "\n".join((m.get("text") or m.get("content") or "") for m in msgs5)
check("D6 _enter(public_chat) 非终轮不输出路线提醒",
      "把每一条进出路线和时间对一遍，再往下盘" not in joined5, joined5)

# D3. 控制台路径 goto_next：进入终轮公聊出提醒，进入首轮公聊不出
msgs6 = []
game6 = new_game_from_db(db, "ju", out=msgs6.append)
game6.ws.phase = "search"
game6.ws.round = 2
game6.goto_next()
joined6 = "\n".join((m.get("text") or m.get("content") or "") for m in msgs6)
check("D7 goto_next 进入终轮公聊", game6.ws.phase == "public_chat" and game6.ws.round == 3,
      (game6.ws.phase, game6.ws.round))
check("D8 goto_next 终轮公聊输出了路线提醒",
      "把每一条进出路线和时间对一遍，再往下盘" in joined6, joined6)

msgs7 = []
game7 = new_game_from_db(db, "ju", out=msgs7.append)
game7.ws.phase = "search"
game7.ws.round = 1
game7.goto_next()
joined7 = "\n".join((m.get("text") or m.get("content") or "") for m in msgs7)
check("D9 goto_next 进入首轮公聊不输出路线提醒",
      "把每一条进出路线和时间对一遍，再往下盘" not in joined7, joined7)


# E. 第一处修复：vote_hint 按剧本区分（meta.vote_hint，默认 route）
# 《示例剧本 B》是慢性投毒本、无入室谜题：vote_hint=none，投票/终轮公聊不发通用路线提示；
# ju 仍是默认 route（B/C/D 已覆盖）。
from agents import DMAgent

_ws_none = memory_store.WorldState()
_ws_none.script_meta = {"vote_hint": "none"}
_dm_none = DMAgent(_ws_none)
check("E1 开关 none 时 vote_hint() 返回空",
      _dm_none.vote_hint() == "", repr(_dm_none.vote_hint()))
check("E2 开关 none 时 route_hint() 返回空",
      _dm_none.route_hint() == "", repr(_dm_none.route_hint()))
_ws_def = memory_store.WorldState()
_ws_def.script_meta = {}
_dm_def = DMAgent(_ws_def)
check("E3 缺省时 vote_hint() 仍发提醒",
      "凶手是怎么进入案发现场的" in _dm_def.vote_hint(), _dm_def.vote_hint())
check("E4 缺省时 route_hint() 仍发提醒",
      "把每一条进出路线和时间对一遍，再往下盘" in _dm_def.route_hint(),
      _dm_def.route_hint())
_ws_route = memory_store.WorldState()
_ws_route.script_meta = {"vote_hint": "route"}
check("E5 开关 route 时 vote_hint() 发提醒",
      "凶手是怎么进入案发现场的" in DMAgent(_ws_route).vote_hint())

# E6. canghai _enter("vote")：phase_lines.vote 的毒链提示还在，引擎路线提示没了
msgs_e = []
game_e = new_game_from_db(db, "sample-b", out=msgs_e.append)
ap_e = autoplay.AutoPlay(game_e, rounds=3, delay=0, director=None)
game_e.ws.round = 3
ap_e._enter("vote")
dm_e = [m.get("text") or m.get("content") or "" for m in msgs_e if m.get("kind") == "dm"]
check("E6 canghai _enter(vote) 仍有 phase_lines.vote 毒链提示",
      any("毒药是谁换的" in t for t in dm_e), dm_e)
check("E7 canghai _enter(vote) 没有引擎路线提示",
      not any("凶手是怎么进入案发现场的" in t for t in dm_e), dm_e)

# E8. canghai _enter("public_chat") 终轮：没有引擎路线提醒
msgs_e2 = []
game_e2 = new_game_from_db(db, "sample-b", out=msgs_e2.append)
ap_e2 = autoplay.AutoPlay(game_e2, rounds=3, delay=0, director=None)
game_e2.ws.round = 3
ap_e2._enter("public_chat")
dm_e2 = [m.get("text") or m.get("content") or "" for m in msgs_e2 if m.get("kind") == "dm"]
check("E8 canghai _enter(public_chat) 终轮没有引擎路线提醒",
      not any("把每一条进出路线和时间对一遍，再往下盘" in t for t in dm_e2), dm_e2)

# E9. canghai 控制台路径 goto_next 进入 vote：没有引擎路线提示
msgs_e3 = []
game_e3 = new_game_from_db(db, "sample-b", out=msgs_e3.append)
game_e3.ws.phase = "private_chat"
game_e3.ws.round = 3
game_e3.goto_next()
joined_e3 = "\n".join((m.get("text") or m.get("content") or "") for m in msgs_e3)
check("E9 canghai goto_next 进入 vote 阶段", game_e3.ws.phase == "vote", game_e3.ws.phase)
check("E10 canghai goto_next 没有引擎路线提示",
      "凶手是怎么进入案发现场的" not in joined_e3, joined_e3)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
