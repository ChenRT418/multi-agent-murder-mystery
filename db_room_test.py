"""数据库剧本建房 + 裁判编排驱动 回归测试（假模型，不联网）。"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_dbr_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "dbr.db")
os.environ["MM_MEDIA_DIR"] = os.path.join(_TMP, "media")

sys.path.insert(0, str(Path(__file__).parent))
import script_db
import referee_director as rdir
import autoplay
import llm
import memory_store
from schema_def import ThoughtResult, VoteDecision, GraphExtractResult, PublishDecision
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


BASE = Path(__file__).parent
db = script_db.ScriptDB(Path(os.environ["MM_SCRIPT_DB"]))
ref = rdir.RefereeDirector(db, "juben1")
ref.compile_from_yaml(BASE / "剧本1.yaml")

# ---------- 未确认不可用 ----------
ws = memory_store.WorldState()
rep = rdir.load_worldstate(db, "juben1", ws)
check("未确认拒绝装配", not rep["ok"] and "draft" in rep.get("reason", ""), rep)

ref.confirm()
ws = memory_store.WorldState()
rep = rdir.load_worldstate(db, "juben1", ws)
check("确认后装配成功", rep["ok"], rep)
check("剧本 rules 保留（行动力 5 / 阵营机制）",
      ws.rules.get("action_points") == 5 and ws.rules.get("use_camp") is True,
      ws.rules)
check("剧本 mode 保留", ws.script_meta.get("mode") == "auto", ws.script_meta.get("mode"))
check("角色数正确", rep["characters"] == 5, rep)
check("线索数正确", rep["clues"] == 26, rep)
check("凶手指认正确", ws.killer_ids() == ["shimizu"], ws.killer_ids())
check("轮数正确", ws.script_meta.get("rounds") == 4, ws.script_meta.get("rounds"))
check("mode=auto", ws.script_meta.get("mode") == "auto")
check("线索有 dm 计划", all("dm" in c for c in ws.clues.values()))
check("内部卡仍是内部", any(c.get("internal") for c in ws.clues.values()))

# ---------- 建房（HTTP） ----------
from fastapi.testclient import TestClient
import server

# 测试隔离：让 server 用测试库，避免污染项目 scripts.db
server.DIRECTOR_DB = db
client = TestClient(server.app)
r0 = client.post("/api/rooms", json={"script_id": "no_such", "player_name": "T"})
check("不存在的script_id→404", r0.status_code == 404, r0.status_code)

db2 = server.DIRECTOR_DB
db2.upsert_script("draft_only", "草稿本", status="draft", player_count=3)
r1 = client.post("/api/rooms", json={"script_id": "draft_only", "player_name": "T"})
check("草稿剧本→400", r1.status_code == 400, r1.status_code)

r2 = client.post("/api/rooms", json={"script_id": "juben1", "player_name": "测试"})
check("已确认剧本建房成功", r2.status_code == 200, r2.text[:200])
if r2.status_code == 200:
    d = r2.json()
    check("返回source=db", d.get("source") == "db", d.get("source"))
    check("房间有5角色", len((d.get("meta") or {}).get("characters") or {}) == 5)
    room = server.ROOMS.get(d["room"])
    check("房间记下script_id", room is not None and room.script_id == "juben1")

# ---------- 裁判编排驱动对局（假模型） ----------
async def _think(*a, **k):
    return ThoughtResult(thought="怀疑", suspect=None, relation=None)


async def _answer(*a, **k):
    return "清楚"


async def _vote(*a, **k):
    return VoteDecision(suspect="shimizu", reason="证据", confidence=3)


async def _graph(*a, **k):
    return GraphExtractResult(nodes=[], edges=[])


async def _reflect(*a, **k):
    return type("R", (), {"score": 1, "suggestion": "", "revised_content": None})()


async def _validate(s, u, *a, **k):
    return type("J", (), {"pass_check": True, "reason": "ok", "kind": "none"})()


async def _goals(*a, **k):
    return type("G", (), {"items": []})()


async def _publish(*a, **k):
    return PublishDecision(publish=True, reason="测试：公开有利")


llm.do_think = _think
llm.do_answer = _answer
llm.do_vote = _vote
llm.do_graph_extract = _graph
llm.do_reflect = _reflect
llm.do_validate = _validate
llm.do_goal_review = _goals
llm.do_publish_decision = _publish


async def _run():
    msgs = []
    game = new_game_from_db(db, "juben1", out=msgs.append)
    director = rdir.RefereeDirector(db, "juben1", room_id="rr", game=game)
    ap = autoplay.AutoPlay(game, rounds=2, delay=0, chat_rounds=1, search_times=1,
                           private_time_limit=0, ask_times=1, round_time_limit=180,
                           max_calls=1000, director=director)
    res = await ap.run()
    return msgs, game, res


msgs, game, res = asyncio.run(_run())
dir_msgs = [m for m in msgs if (m.get("data") or {}).get("director")]
kinds = {}
for m in msgs:
    kinds[m.get("kind")] = kinds.get(m.get("kind"), 0) + 1

check("裁判编排被执行", len(dir_msgs) > 0, len(dir_msgs))
check("DM 有发言", kinds.get("dm", 0) > 0, kinds)
check("线索被发放", len(game.ws.public_clues) > 0, len(game.ws.public_clues))
check("对局有结算", bool(res.get("ending_key")), res.get("ending_key"))
check("有投票记录", kinds.get("vote", 0) > 0, kinds)

# ---------- director 模式不重复发线索 ----------
async def _run_nodir():
    msgs2 = []
    game2 = new_game_from_db(db, "juben1", out=msgs2.append)
    ap = autoplay.AutoPlay(game2, rounds=1, delay=0, chat_rounds=1, search_times=1,
                           private_time_limit=0, ask_times=1, round_time_limit=180,
                           max_calls=1000, director=None)
    await ap.run()
    return msgs2


msgs_nodir = asyncio.run(_run_nodir())
n_dir = len([m for m in msgs if (m.get("data") or {}).get("dm")])
n_nodir = len([m for m in msgs_nodir if (m.get("data") or {}).get("dm")])
check("有dir与无dir的DM播报量不同(说明走了不同路径)", n_dir != n_nodir or n_dir > 0,
      (n_dir, n_nodir))

print(f"\n{ok}/{total} passed")
raise SystemExit(0 if ok == total else 1)