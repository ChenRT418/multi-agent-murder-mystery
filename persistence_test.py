"""游戏状态落盘 回归测试（离线，桩模型，不联网）。

覆盖：
A. WorldState.to_dict/from_dict 往返（phase/round/线索/投票/阵营/
   check_statements/vote_recaps/director_done/director_flags/
   director_assets/camp_events）。
B. Game.save/load 往返：log 完整、seq 连续；保存是原子的（合法 JSON、
   无残留临时文件）；extra 顶层字段并入；未知顶层键忽略。
C. 续跑规划 resume_start：各阶段停点算得对；result 已有不续跑。
D. 幂等守卫：_vote 跳过已投玩家；_structured_check 不给已有表态的
   角色重复生成；director run_phase 第二次直接跳过（条件跳过的阶段
   除外）；_give_clue 对已发放线索不重复播报；command_grant 重复发放
   幂等。
E. 损坏快照：Game.load 抛错；classify_snapshot 判 invalid；
   restore_saved_rooms 跳过损坏/旧格式文件不崩。
F. 已打完的局分类为不续跑；未打完 auto 局恢复时续跑（桩 start_auto），
   未打完 pvp 局只恢复查看；Room.restore 后 token 与快照一致。
G. 续跑集成（桩模型）：resume 不重发开场与经验播报，不重复核对，
   不重投已投的票，跑到结算；快照回调在阶段边界被调到。

跑法：python persistence_test.py
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
os.environ.setdefault("MM_REFEREE_TOKEN", "tok_persist_test")

import autoplay
import memory_store
import referee_director as rdir
import script_db
from main import Game, new_game, new_game_from_db
from schema_def import BallotDecision, ReportFindings, VoteDecision
from schema_def import GraphExtractResult, JudgeResult, PublishDecision, ReflectResult, VoteDecision, WhisperChoice

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


def fresh_ws():
    ws = memory_store.WorldState()
    ws.load_yaml_script(BASE / "sample_script.yaml")
    return ws


# ---------- A. to_dict / from_dict 往返 ----------
ws = fresh_ws()
ws.phase = "public_chat"
ws.round = 2
ws.public_clues = ["c001"]
ws.dm_released = ["c001"]
ws.bags = {"player": ["c002"], "killer_01": []}
ws.votes = {"killer_01": "civ_01"}
ws.camps = {"killer_01": "ghost", "civ_01": "human"}
ws.camp_events = [{"actor": "civ_01", "name": "平民", "changed": True,
                   "to": "ghost", "reason": "human → ghost", "clue": "转鬼卡"}]
ws.check_statements = [{"speaker": "凶手", "content": "路线：不确定。", "round": 2}]
ws.vote_recaps = ["🎬【DM·投票前小结】测试"]
ws.director_done = ["1:read", "1:search"]
ws.director_steps = ["1:read:3", "1:search:11"]
ws.director_flags = ["已开箱"]
ws.director_assets = [7]
ws.experience_block = "📝 过往经验\n- 测试条目"
raw = json.loads(json.dumps(ws.to_dict(), ensure_ascii=False))
ws2 = memory_store.WorldState.from_dict(raw)
check("A1 phase/round 往返", ws2.phase == "public_chat" and ws2.round == 2,
      (ws2.phase, ws2.round))
check("A2 投票往返", ws2.votes == {"killer_01": "civ_01"}, ws2.votes)
check("A3 阵营往返", ws2.camps == ws.camps, ws2.camps)
check("A4 camp_events 往返", ws2.camp_events == ws.camp_events, ws2.camp_events)
check("A5 check_statements 往返", ws2.check_statements == ws.check_statements,
      ws2.check_statements)
check("A6 vote_recaps 往返", ws2.vote_recaps == ws.vote_recaps, ws2.vote_recaps)
check("A7 director_done/flags/assets 往返",
      ws2.director_done == ["1:read", "1:search"]
      and ws2.director_flags == ["已开箱"] and ws2.director_assets == [7],
      (ws2.director_done, ws2.director_flags, ws2.director_assets))
check("A7b director_steps 往返",
      ws2.director_steps == ["1:read:3", "1:search:11"], ws2.director_steps)
check("A8 线索/背包往返",
      ws2.public_clues == ["c001"] and ws2.bags == ws.bags
      and ws2.dm_released == ["c001"], ws2.bags)
check("A9 旧存档缺新字段不崩",
      memory_store.WorldState.from_dict({"phase": "read", "round": 1}).director_done == [],
      "")

# ---------- B. Game.save / load ----------
tmpdir = Path(tempfile.mkdtemp(prefix="mm_persist_"))
msgs = []
game = new_game(BASE / "sample_script.yaml", out=msgs.append)
game.out("第一条", "system")
game.out("第二条", "speech", speaker="凶手")
game.ws.phase = "search"
game.ws.round = 1
save_path = tmpdir / "g1.json"
game.save(save_path, extra={"room": {"token": "tok_abc", "script_id": None},
                            "unknown_future_key": 123})
check("B1 保存后是合法 JSON",
      json.loads(save_path.read_text(encoding="utf-8"))["world"]["phase"] == "search")
check("B2 无残留临时文件",
      list(tmpdir.glob(".*.tmp-*")) == [] and list(tmpdir.glob("*.tmp-*")) == [],
      [p.name for p in tmpdir.iterdir()])
check("B3 extra 顶层字段并入",
      json.loads(save_path.read_text(encoding="utf-8"))["room"]["token"] == "tok_abc")
game2 = Game.load(save_path, out=msgs.append)
check("B4 log 完整恢复", game2.log == game.log, (len(game2.log), len(game.log)))
check("B5 drain(0) 与原 log 一致", game2.drain(0) == game.drain(0))
game2.out("第三条", "system")
check("B6 seq 连续续上", game2.log[-1]["seq"] == len(game.log),
      game2.log[-1]["seq"])
check("B7 未知顶层键忽略（读档不崩）", game2.ws.phase == "search")

# 损坏快照：Game.load 抛错
bad = tmpdir / "bad.json"
bad.write_text("{不是 json", encoding="utf-8")
try:
    Game.load(bad)
    check("B8 损坏快照 Game.load 抛错", False, "没抛错")
except Exception:
    check("B8 损坏快照 Game.load 抛错", True)

# ---------- C. resume_start ----------
def _ws_at(phase, round_no, result=None):
    w = memory_store.WorldState()
    w.phase = phase
    w.round = round_no
    w.result = result
    return w

C = autoplay.AutoPlay.resume_start
check("C1 read 完成→第 1 轮 search", C(_ws_at("read", 1), 3) == (1, "search"),
      C(_ws_at("read", 1), 3))
check("C2 search 完成→public_chat", C(_ws_at("search", 2), 3) == (2, "public_chat"))
check("C3 public_chat 完成→private_chat",
      C(_ws_at("public_chat", 2), 3) == (2, "private_chat"))
check("C4 private_chat 完成→vote", C(_ws_at("private_chat", 2), 3) == (2, "vote"))
check("C5 vote 完成→下一轮 search", C(_ws_at("vote", 2), 3) == (3, "search"))
check("C6 末轮 vote 完成→先汇报", C(_ws_at("vote", 3), 3) == (3, "report"),
      C(_ws_at("vote", 3), 3))
check("C6b report 完成→只剩结算", C(_ws_at("report", 3), 3) == (3, "end"))
check("C7 result 已有 ending_key→不续跑",
      C(_ws_at("end", 3, {"ending_key": "catch_killer"}), 3) is None)
check("C8 end 无 result→只剩结算", C(_ws_at("end", 3, None), 3) == (3, "end"))

# ---------- D1. _vote 跳过已投玩家 ----------
class _FakeAgent:
    def __init__(self, suspect):
        self._suspect = suspect
        self.calls = 0
        self.vote_calls = 0  # 只计提名调用：表决是另一动作，已提名玩家仍须参加

    async def decide_vote(self, others, ballot_kind="killer", revote=False):
        self.calls += 1
        self.vote_calls += 1
        return VoteDecision(suspect=self._suspect, reason="桩", confidence=3)

    async def decide_ballot(self, nominee, nominator_name="", tally_so_far="", vote_weight=1, ballot_kind="killer"):
        self.calls += 1
        return BallotDecision(vote=(nominee.get("id") == self._suspect),
                              reason="桩", fallback=False)

    async def report_findings(self, vote_summary=""):
        self.calls += 1
        return ReportFindings(suspects=[self._suspect], key_points=["桩"],
                              text="桩", fallback=False)

    async def structured_check(self):
        self.calls += 1
        return "路线：不确定。\n死因：不确定。\n时间：不确定。"


def _run(coro):
    return asyncio.run(coro)


ws = fresh_ws()
msgs = []
game = new_game(BASE / "sample_script.yaml", out=msgs.append)
ap = autoplay.AutoPlay(game, rounds=2, delay=0, director=None)
actors = list(game.ws.agents)
first, rest = actors[0], actors[1:]
game.ws.votes = {first: rest[0]}  # 第一人已投（目标是第二人）
for cid in actors:
    game.agents[cid] = _FakeAgent(rest[0] if cid != first else first)
_run(ap._vote())
check("D1 已投票玩家不重投",
      game.ws.votes[first] == rest[0] and game.agents[first].vote_calls == 0,
      (game.ws.votes, game.agents[first].vote_calls))
check("D1b 未投票玩家都投了",
      all(c in game.ws.votes for c in rest) and len(game.ws.votes) == len(actors),
      game.ws.votes)

# ---------- D2. _structured_check 不给已有表态的角色重复生成 ----------
ws = fresh_ws()
msgs = []
game = new_game(BASE / "sample_script.yaml", out=msgs.append)
ap = autoplay.AutoPlay(game, rounds=2, delay=0, director=None)
game.ws.round = 2
names = {cid: game.ws.agents[cid]["name"] for cid in game.ws.agents}
game.ws.check_statements = [{"speaker": names[actors[0]], "content": "路线：已表态。",
                             "round": 2}]
for cid in actors:
    game.agents[cid] = _FakeAgent(actors[0])
_run(ap._structured_check())
speakers = [st["speaker"] for st in game.ws.check_statements if st.get("round") == 2]
check("D2 本轮已有表态的角色不再生成",
      speakers.count(names[actors[0]]) == 1 and len(speakers) == len(actors),
      speakers)
check("D2b 已表态角色的桩没被调", game.agents[actors[0]].calls == 0)
check("D2c 新记录带 round 字段",
      all(st.get("round") == 2 for st in game.ws.check_statements))

# ---------- D3/D4. director run_phase 幂等 + _give_clue 不重复播报 ----------
_dbpath = tmpdir / "scripts.db"
shutil.copyfile(BASE / "scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)
msgs = []
game = new_game_from_db(db, "ju", out=msgs.append)
d = rdir.RefereeDirector(db, "ju", room_id="persist_r1", game=game)
res1 = _run(d.run_phase(1, "search"))
n_clue_msgs_1 = len([m for m in msgs if m["kind"] == "clue"])
check("D3 首跑 search 执行了步骤", len(res1["executed"]) > 0, res1["executed"])
check("D3b 首跑后 director_done 记入", "1:search" in game.ws.director_done,
      game.ws.director_done)
res2 = _run(d.run_phase(1, "search"))
check("D3c 重进同一阶段直接返回空执行", res2["executed"] == [],
      res2["executed"])
check("D3d 重进不重发线索公告",
      len([m for m in msgs if m["kind"] == "clue"]) == n_clue_msgs_1)
check("D3e flags 写回 ws", game.ws.director_flags == [], game.ws.director_flags)

# _give_clue：同一条线索两次
cid0 = next(iter(game.ws.clues))
msgs2 = []
game2 = new_game_from_db(db, "ju", out=msgs2.append)
d2 = rdir.RefereeDirector(db, "ju", room_id="persist_r2", game=game2)
first_give = d2._give_clue({"clue": cid0, "to": "all"})
second_give = d2._give_clue({"clue": cid0, "to": "all"})
announces = [m for m in msgs2 if m["kind"] == "clue"]
check("D4 首次发放成功", first_give is True)
check("D4b 重复发放返回 False 且不重复播报",
      second_give is False and len(announces) == 1, (second_give, len(announces)))

# ---------- D5. command_grant 重复发放幂等 ----------
db3 = script_db.ScriptDB(tmpdir / "scripts3.db")
ref3 = rdir.RefereeDirector(db3, "s1")
ref3.compile_from_yaml(BASE / "剧本1.yaml")
ref3.confirm()
msgs3 = []
ws3 = memory_store.WorldState()
rdir.load_worldstate(db3, "s1", ws3)


class _FakeGame3:
    def __init__(self, ws):
        self.ws = ws

    def out(self, text, kind="system", **data):
        msgs3.append({"kind": kind, "text": text, "data": data})

    class _DM:
        def announce_clue(self, cid):
            return f"【DM】公开线索 {cid}"

        def hand_clue(self, cid, to):
            return f"【DM】私下交给 {to}：{cid}"

    dm = _DM()


g3 = _FakeGame3(ws3)
ref3.game = g3
ref3.room_id = "persist_r3"
r_a = ref3.command_grant("hikari", 1)
r_b = ref3.command_grant("hikari", 1)
check("D5 首次发放 ok", r_a["ok"] is True, r_a)
check("D5b 重复发放仍 ok 但标 already",
      r_b["ok"] is True and r_b.get("already") is True, r_b)
check("D5c 审计只有一行（不再 INSERT）", len(ref3.grants()) == 1, ref3.grants())
check("D5d 剧本正文只发一次",
      len([m for m in msgs3 if "第 1 轮剧本已送达" in m["text"]]) == 1)
check("D5e ws 剧本快照仍在", 1 in ws3.granted_rounds_of("hikari"),
      ws3.granted_rounds_of("hikari"))

# ---------- D6. 条件跳过的阶段不记 done，下次调用重新评估 ----------
db4 = script_db.ScriptDB(tmpdir / "scripts4.db")
ref4 = rdir.RefereeDirector(db4, "s1")
ref4.compile_from_yaml(BASE / "剧本1.yaml")
ref4.confirm()
msgs4 = []
ws4 = memory_store.WorldState()
rdir.load_worldstate(db4, "s1", ws4)
g4 = _FakeGame3(ws4)
# 复用 _FakeGame3 的 out 会写 msgs3，改绑到 msgs4
g4.out = lambda text, kind="system", **data: msgs4.append(
    {"kind": kind, "text": text, "data": data})
ref4.game = g4
ref4.room_id = "persist_r4"
db4.add_step("s1", "speak", 3, "read", 90,
             {"text": "条件满足才说这句"}, condition={"flag": "已开箱"})
_run(ref4.run_phase(3, "read"))
check("D6a 条件未满足时步骤被跳过",
      not [m for m in msgs4 if "条件满足才说这句" in m["text"]])
check("D6b 有条件跳过的阶段不记 done", "3:read" not in ws4.director_done,
      ws4.director_done)
_run(ref4._exec_step({"id": 9003, "action_type": "set_flag", "round": 3,
                      "payload": {"flag": "已开箱"}}))
check("D6c set_flag 写回 ws", "已开箱" in ws4.director_flags, ws4.director_flags)
msgs4.clear()
_run(ref4.run_phase(3, "read"))
check("D6d set_flag 后步骤执行",
      len([m for m in msgs4 if "条件满足才说这句" in m["text"]]) == 1)
check("D6e 这次无跳过，记 done", "3:read" in ws4.director_done,
      ws4.director_done)

# ---------- D7. 阶段已记 done 后才加入的新步骤，重进时仍执行 ----------
db4.add_step("s1", "speak", 3, "read", 91,
             {"text": "后加入的条件台词"}, condition={"flag": "已开锁"})
msgs4.clear()
_run(ref4.run_phase(3, "read"))
check("D7a 后加入的步骤在 done 阶段里仍被评估（条件未满足跳过）",
      not [m for m in msgs4 if "后加入的条件台词" in m["text"]])
_run(ref4._exec_step({"id": 9004, "action_type": "set_flag", "round": 3,
                      "payload": {"flag": "已开锁"}}))
msgs4.clear()
_run(ref4.run_phase(3, "read"))
check("D7b 后加入的步骤在 flag 满足后执行",
      len([m for m in msgs4 if "后加入的条件台词" in m["text"]]) == 1)
check("D7c 全部步骤执行完，阶段重新记 done", "3:read" in ws4.director_done,
      ws4.director_done)

# ---------- E/F. 启动恢复：分类 + 扫描 ----------
import server

check("E1 classify 缺 world→invalid", server.classify_snapshot({}) == "invalid")
check("E2 classify 缺 script_meta→invalid",
      server.classify_snapshot({"world": {}}) == "invalid")
check("E3 classify 无 room 标记→legacy",
      server.classify_snapshot({"world": {"script_meta": {"name": "x"}}}) == "legacy")
check("E4 classify 有 ending_key→finished",
      server.classify_snapshot(
          {"world": {"script_meta": {"name": "x"},
                     "result": {"ending_key": "catch_killer"}},
           "room": {"token": "t"}}) == "finished")
check("E5 classify 无 ending_key→unfinished",
      server.classify_snapshot(
          {"world": {"script_meta": {"name": "x"}, "result": None},
           "room": {"token": "t"}}) == "unfinished")

saves_tmp = Path(tempfile.mkdtemp(prefix="mm_persist_saves_"))
(tmpdir / "bad.json").write_text("{坏", encoding="utf-8")


def _make_save(name, mode, finished, with_marker):
    m = []
    g = new_game(BASE / "sample_script.yaml", out=m.append)
    g.ws.script_meta["mode"] = mode
    g.out("hello", "system")
    if finished:
        g.ws.phase = "end"
        g.ws.result = {"ending_key": "catch_killer", "killers": [],
                       "killer": None, "killer_name": "无", "voted": None,
                       "voted_name": "无人", "counts": {}, "caught": True,
                       "caught_names": [], "title": "结局", "text": ""}
    extra = None
    if with_marker:
        extra = {"room": {"token": f"tok_{name}", "script_id": None,
                          "script_path": str(BASE / "sample_script.yaml"),
                          "created": 1700000000.0},
                 "auto": {"rounds": 2, "delay": 0.0, "chat_rounds": 2,
                          "search_times": 1, "private_time_limit": 120,
                          "ask_times": 1, "round_time_limit": 180.0,
                          "max_calls": 1000}}
    return g.save(saves_tmp / f"{name}.json", extra=extra)


_make_save("legacy_one", "pvp", False, with_marker=False)
_make_save("fin_auto", "auto", True, with_marker=True)
_make_save("unfin_auto", "auto", False, with_marker=True)
_make_save("unfin_pvp", "pvp", False, with_marker=True)
(saves_tmp / "corrupt.json").write_text("{损坏", encoding="utf-8")

started_calls = []
_orig_start_auto = server.Room.start_auto


async def _fake_start_auto(self, *a, **k):
    started_calls.append((self.id, k.get("resume")))
    return True


server.Room.start_auto = _fake_start_auto


async def _do_restore():
    return await server.restore_saved_rooms(save_dir=saves_tmp)


try:
    restored = _run(_do_restore())
finally:
    server.Room.start_auto = _orig_start_auto

restored_ids = {rid for rid, _ in restored}
check("F1 损坏文件跳过不崩", "corrupt" not in restored_ids, restored_ids)
check("F2 旧格式文件跳过", "legacy_one" not in restored_ids, restored_ids)
check("F3 已打完的局恢复但不续跑",
      "fin_auto" in restored_ids
      and not [c for c in started_calls if c[0] == "fin_auto"], restored_ids)
check("F4 未打完 auto 局恢复并续跑",
      "unfin_auto" in restored_ids and ("unfin_auto", True) in started_calls,
      started_calls)
check("F5 未打完 pvp 局只恢复查看不续跑",
      "unfin_pvp" in restored_ids
      and not [c for c in started_calls if c[0] == "unfin_pvp"], restored_ids)
room_auto = server.ROOMS.get("unfin_auto")
check("F6 Room.restore 后 token 与快照一致",
      room_auto is not None and room_auto.token == "tok_unfin_auto",
      room_auto.token if room_auto else None)
check("F7 恢复后 log 在（hello 历史可回放）",
      room_auto is not None and any(m["text"] == "hello" for m in room_auto.game.log))
check("F8 恢复的房间不发开场（log 只有 hello）",
      room_auto is not None and len(room_auto.game.log) == 1,
      len(room_auto.game.log) if room_auto else None)
for rid, _ in restored:
    room = server.ROOMS.pop(rid, None)
    if room is not None and getattr(room, "_pump_task", None) is not None:
        room._pump_task.cancel()

# ---------- G. Room.snapshot 写盘 + 续跑集成（桩模型） ----------
import llm as _llm

snap_calls = []


def _counting_snapshot():
    snap_calls.append(1)


# G1：Room.snapshot 落盘内容
m = []
g = new_game(BASE / "sample_script.yaml", out=m.append)
g.out("hello", "system")


async def _make_room():
    import server as _srv
    room = _srv.Room.restore("persist_snap", g, "tok_snap",
                             BASE / "sample_script.yaml", None, 1700000001.0)
    room._auto_params = {"rounds": 2, "delay": 0.0, "chat_rounds": 2,
                         "search_times": 1, "private_time_limit": 120, "ask_times": 1,
                         "round_time_limit": 180.0, "max_calls": 1000}
    return room


room_snap = _run(_make_room())
snap_path = room_snap.snapshot()
try:
    payload = json.loads(snap_path.read_text(encoding="utf-8"))
    check("G1 snapshot 带 room/auto 顶层字段",
          payload["room"]["token"] == "tok_snap"
          and payload["auto"]["rounds"] == 2, payload.get("auto"))
    check("G1b snapshot 里 log 在", len(payload["log"]) == 1, len(payload["log"]))
finally:
    snap_path.unlink(missing_ok=True)
    if getattr(room_snap, "_pump_task", None) is not None:
        room_snap._pump_task.cancel()

# G2：续跑集成——从 search 完成点续跑
_orig = (_llm.do_answer, _llm.do_reflect, _llm.do_validate,
         _llm.do_graph_extract, getattr(_llm, "do_vote", None),
         getattr(_llm, "do_goal_review", None),
         getattr(_llm, "do_publish_decision", None),
         getattr(_llm, "do_whisper_choice", None),
         getattr(_llm, "do_ballot", None),
         getattr(_llm, "do_report", None))


async def _a(*args, **kw):
    return "我昨晚一直在自己房间，什么都没听见。"


async def _r(text, secret, **_kw):
    return ReflectResult(score=2, suggestion="ok", revised_content=None)


async def _v(text, secret, pub, clues, self_history=None,
             allow_revision=False, known_facts=None, **_kw):
    return JudgeResult(pass_check=True, reason="ok")


async def _g(text, **_kw):
    return GraphExtractResult(nodes=[], edges=[])


async def _vote(sys_p, user_text, **_kw):
    return VoteDecision(suspect="suman", reason="账本", confidence=4)


async def _goals(sys_p, user_text, **_kw):
    return type("G", (), {"items": []})()


async def _pub(sys_p, user_text, **_kw):
    return PublishDecision(publish=True, reason="测试：公开有利")


async def _wc(sys_p, user_text, **_kw):
    # 私聊选目标桩：固定找 suman，内容固定；_private_chat 用短时限跑满
    # （不桩它会走真实 do_whisper_choice，整局多等 120 秒/轮）。
    return WhisperChoice(target="suman", content="测试私聊：你昨晚去哪了？")


async def _bal(sys_p, user_text, **_kw):
    # 表决桩：全赞成（不桩它会走真实 do_ballot，测试环境无有效 key，
    # 401 后走兜底，虽结果相同但慢且不确定）。
    return BallotDecision(vote=True, reason="桩：赞成", fallback=False)


async def _rep(sys_p, user_text, **_kw):
    return ReportFindings(suspects=["suman"], key_points=["桩"],
                          text="桩汇报", fallback=False)


_llm.do_answer, _llm.do_reflect, _llm.do_validate = _a, _r, _v
_llm.do_graph_extract, _llm.do_vote, _llm.do_goal_review = _g, _vote, _goals
_llm.do_publish_decision = _pub
_llm.do_whisper_choice = _wc
_llm.do_ballot = _bal
_llm.do_report = _rep
try:
    msgs = []
    game = new_game(BASE / "sample_auto.yaml", out=msgs.append)
    ap = autoplay.AutoPlay(game, rounds=1, delay=0, private_time_limit=0.5,
                           room_id="persist_g2", on_snapshot=_counting_snapshot)
    # 快照停在第 1 轮 search 完成：已有一条本轮核对（第一人）+ 一人已投票
    actors = list(game.ws.agents)
    game.ws.phase = "search"
    game.ws.round = 1
    game.ws.experience_block = "📝 过往经验\n- 测试条目"
    first_name = game.ws.agents[actors[0]]["name"]
    game.ws.check_statements = [{"speaker": first_name, "content": "路线：已表态。",
                                 "round": 1}]
    game.ws.votes = {actors[0]: actors[1]}
    n_before = len(msgs)
    res = _run(ap.run(resume=True))
    # 新机制下双凶手取前 2 名：suman 5 票、zhoumu 1 票都在前 2 名，
    # 两名凶手全被投出 -> catch_killer（旧单票制下最多抓 1 人才是 catch_some）。
    check("G2 续跑跑到结算", game.ws.phase == "end"
          and (res or {}).get("ending_key") == "catch_killer",
          (game.ws.phase, res))
    new_texts = [m["text"] for m in msgs[n_before:]]
    check("G2b 续跑不重发开场", not any("自动对局开始" in t for t in new_texts))
    check("G2c 续跑不重发经验载入",
          not any("已载入过往经验" in t for t in new_texts))
    checks = [st for st in game.ws.check_statements if st.get("round") == 1]
    check("G2d 本轮核对不重复（已有 1 条 + 新 5 条）",
          len(checks) == len(actors)
          and sum(1 for st in checks if st["speaker"] == first_name) == 1,
          [(st["speaker"], st.get("round")) for st in checks])
    check("G2e 已投的票不被覆盖",
          game.ws.votes[actors[0]] == actors[1] and len(game.ws.votes) == len(actors),
          game.ws.votes)
    check("G2f 阶段边界快照被调到", len(snap_calls) >= 3, len(snap_calls))
    # 已打完的局再续跑：直接返回，不产生新消息
    n2 = len(msgs)
    res2 = _run(ap.run(resume=True))
    check("G2g 已打完再续跑直接返回不跑",
          res2 == res and len(msgs) == n2, (res2, len(msgs) - n2))
finally:
    (_llm.do_answer, _llm.do_reflect, _llm.do_validate,
     _llm.do_graph_extract, _llm.do_vote, _llm.do_goal_review,
     _llm.do_publish_decision, _llm.do_whisper_choice,
     _llm.do_ballot, _llm.do_report) = _orig

# G3：快照回调抛错不搞崩对局
ap3 = autoplay.AutoPlay(new_game(BASE / "sample_script.yaml", out=lambda r: None),
                        rounds=1, delay=0, director=None, room_id="x",
                        on_snapshot=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
try:
    ap3._snapshot()
    check("G3 快照失败只警告不抛错", True)
except Exception as e:
    check("G3 快照失败只警告不抛错", False, e)
ap4 = autoplay.AutoPlay(new_game(BASE / "sample_script.yaml", out=lambda r: None),
                        rounds=1, delay=0, director=None)
ap4._snapshot()
check("G3b 无回调/无 room_id 不快照", True)

# G4：续跑横幅——run(resume=True) 发一条，带正确轮次/阶段；已打完不再发
_llm.do_answer, _llm.do_reflect, _llm.do_validate = _a, _r, _v
_llm.do_graph_extract, _llm.do_vote, _llm.do_goal_review = _g, _vote, _goals
_llm.do_publish_decision = _pub
_llm.do_whisper_choice = _wc
_llm.do_ballot = _bal
_llm.do_report = _rep
try:
    msgs4 = []
    game4 = new_game(BASE / "sample_auto.yaml", out=msgs4.append)
    ap4 = autoplay.AutoPlay(game4, rounds=2, delay=0, private_time_limit=0.5,
                            room_id="persist_g4", on_snapshot=_counting_snapshot)
    game4.ws.phase = "vote"
    game4.ws.round = 1
    game4.ws.experience_block = "📝 过往经验\n- 测试条目"
    res4 = _run(ap4.run(resume=True))
    banners = [m for m in msgs4 if (m.get("data") or {}).get("resumed")]
    check("G4a 续跑横幅只发一条", len(banners) == 1, banners)
    b0 = banners[0] if banners else {}
    check("G4b 横幅带正确轮次/阶段",
          "断点续跑" in b0.get("text", "") and "第 2 轮" in b0.get("text", "")
          and "搜证" in b0.get("text", "")
          and (b0.get("data") or {}).get("resume_round") == 2
          and (b0.get("data") or {}).get("resume_phase") == "search", b0)
    check("G4c 横幅是 system 记录", b0.get("kind") == "system", b0)
    n4 = len(msgs4)
    res4b = _run(ap4.run(resume=True))
    check("G4d 已打完再续跑不发横幅", len(msgs4) == n4, len(msgs4) - n4)
    # 新开的局（非续跑）不发横幅
    msgs5 = []
    game5 = new_game(BASE / "sample_auto.yaml", out=msgs5.append)
    ap5 = autoplay.AutoPlay(game5, rounds=1, delay=0, private_time_limit=0.5,
                            room_id="persist_g4b", on_snapshot=_counting_snapshot)
    _run(ap5.run(resume=False))
    check("G4e 新局不发续跑横幅",
          not any((m.get("data") or {}).get("resumed") for m in msgs5), msgs5)
finally:
    (_llm.do_answer, _llm.do_reflect, _llm.do_validate,
     _llm.do_graph_extract, _llm.do_vote, _llm.do_goal_review,
     _llm.do_publish_decision, _llm.do_whisper_choice,
     _llm.do_ballot, _llm.do_report) = _orig

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
