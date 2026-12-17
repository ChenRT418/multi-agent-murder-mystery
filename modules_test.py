"""模块化调度回归测试（假模型，不联网）。

覆盖：注册表/默认值/校验钳制/关闭语义/轮数回落/注入 WorldState/
      投票按轮开关/线索池模式/0 值真的不执行。
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_mod_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "mod.db")
os.environ["MM_MEDIA_DIR"] = os.path.join(_TMP, "media")

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import llm
import memory_store
import modules
import referee_director as rdir
import script_db
from main import new_game_from_db
from schema_def import GraphExtractResult, PublishDecision, ThoughtResult, VoteDecision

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
ref.confirm()

# ==================== 1. 注册表 ====================
reg = modules.registry()
ids = [m["id"] for m in reg]
check("注册表 12 个模块", len(ids) == 12, ids)
check("模块 id 唯一", len(set(ids)) == len(ids))
check("每个参数都有默认值",
      all("default" in p for m in reg for p in m["params"]))
check("registry 是深拷贝",
      (reg[0]["params"][0].__setitem__("default", 999)
       or modules.registry()[0]["params"][0]["default"]) == 4)

d = modules.defaults()
check("默认值含核心键",
      {"rounds", "round_time_limit", "chat_rounds", "vote_every_round",
       "clue_pool_mode", "score_enabled"} <= set(d))

# ==================== 2. resolve ====================
mods = modules.resolve(db, "juben1")
check("resolve 覆盖全部模块", set(mods) == set(ids))
check("clock 默认 180", mods["clock"]["params"]["round_time_limit"] == 180)
check("clue_pool 默认 manual", mods["clue_pool"]["params"]["clue_pool_mode"] == "manual")
check("script_grant 默认自动发本轮剧本",
      mods["script_grant"]["params"]["auto_grant"] is True)

# ==================== 3. save 校验 ====================
modules.save(db, "juben1", "clock", params={"round_time_limit": 120})
check("保存生效", modules.resolve(db, "juben1")["clock"]["params"]["round_time_limit"] == 120)
modules.save(db, "juben1", "clock", params={"round_time_limit": 99999})
check("超上限被钳到 3600",
      modules.resolve(db, "juben1")["clock"]["params"]["round_time_limit"] == 3600)
modules.save(db, "juben1", "clock", params={"round_time_limit": -5})
check("负数被钳到 0",
      modules.resolve(db, "juben1")["clock"]["params"]["round_time_limit"] == 0)
modules.save(db, "juben1", "clock", params={"不存在的参数": 1})
check("未知参数被忽略",
      "不存在的参数" not in modules.resolve(db, "juben1")["clock"]["params"])
try:
    modules.save(db, "juben1", "不存在的模块")
    check("未知模块应报错", False)
except KeyError:
    check("未知模块报错 KeyError", True)
modules.save(db, "juben1", "clock", params={"round_time_limit": 180})

# ==================== 4. 关闭语义 ====================
modules.save(db, "juben1", "clock", enabled=False)
check("clock 关 → 不限时 0", modules.settings(db, "juben1")["round_time_limit"] == 0)
modules.save(db, "juben1", "clock", enabled=True, params={"round_time_limit": 180})

modules.save(db, "juben1", "chat", enabled=False)
check("chat 关 → 公聊 0 轮", modules.settings(db, "juben1")["chat_rounds"] == 0)
modules.save(db, "juben1", "chat", enabled=True, params={"chat_rounds": 2})

modules.save(db, "juben1", "search", enabled=False)
ss = modules.settings(db, "juben1")
check("search 关 → 搜证 0 次", ss["search_times"] == 0)
check("search 关 → 行动力 0", ss["action_points"] == 0)
modules.save(db, "juben1", "search", enabled=True)

modules.save(db, "juben1", "vote", enabled=False)
sv = modules.settings(db, "juben1")
check("vote 关 → 不是每轮投", sv["vote_every_round"] is False)
check("vote 关 → 仍保最后一轮（否则无结算）", sv["vote_final_always"] is True)
modules.save(db, "juben1", "vote", enabled=True)

modules.save(db, "juben1", "score", enabled=False)
check("score 关 → 不自动评分",
      modules.settings(db, "juben1")["score_enabled"] is False)
modules.save(db, "juben1", "score", enabled=True)

# ==================== 5. 轮数回落 meta ====================
modules.save(db, "juben1", "round", enabled=False)
check("轮数模块关 → 回落剧本 meta",
      modules.settings(db, "juben1", {"rounds": 4})["rounds"] == 4)
modules.save(db, "juben1", "round", enabled=True, params={"rounds": 4})

# ==================== 6. 注入 WorldState ====================
ws = memory_store.WorldState()
rdir.load_worldstate(db, "juben1", ws)
modules.apply_to_ws(ws, {"rounds": 6, "action_points": 3})
check("rules.action_points 写入", ws.rules.get("action_points") == 3, ws.rules)
check("script_meta.rounds 写入", ws.script_meta.get("rounds") == 6)

# ==================== 7. 投票按轮开关 ====================
db.set_vote_rule("juben1", 2, enabled=False)
ref2 = rdir.RefereeDirector(db, "juben1", settings={
    "rounds": 4, "vote_every_round": True, "vote_final_always": True})
check("vote_rules 单轮关闭生效", ref2.vote_enabled(2, 4) is False)
check("未配置的轮次按模块走", ref2.vote_enabled(1, 4) is True)
check("最后一轮强制投票", ref2.vote_enabled(4, 4) is True)

ref_off = rdir.RefereeDirector(db, "juben1", settings={
    "rounds": 3, "vote_every_round": False, "vote_final_always": True,
    "modules": {"vote": False}})
check("vote 模块关 → 中间轮不投", ref_off.vote_enabled(1, 3) is False)
check("vote 模块关 → 最后轮仍投", ref_off.vote_enabled(3, 3) is True)

# ==================== 8. 0 值真的不执行 ====================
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


async def _run_quiet():
    """关掉搜证/公聊/私聊/质询，且线索池只允许索要。"""
    modules.save(db, "juben1", "clue_pool", params={"clue_pool_mode": "request"})
    msgs = []
    game = new_game_from_db(db, "juben1", out=msgs.append)
    director = rdir.RefereeDirector(db, "juben1", room_id="mq", game=game, settings={
        "rounds": 1, "vote_every_round": True, "vote_final_always": True,
        "clue_pool_mode": "request", "auto_grant": False})
    ap = autoplay.AutoPlay(game, rounds=1, delay=0, chat_rounds=0, search_times=0,
                           private_time_limit=0, ask_times=0, round_time_limit=180,
                           max_calls=400, director=director)
    res = await ap.run()
    return msgs, res


msgs, res = asyncio.run(_run_quiet())
kinds = {}
for m in msgs:
    kinds[m.get("kind")] = kinds.get(m.get("kind"), 0) + 1
check("全关仍能跑完并结算", bool(res.get("ending_key")), res.get("ending_key"))
check("公聊关闭后没有 speech", kinds.get("speech", 0) == 0, kinds)
check("私聊关闭后没有 whisper", kinds.get("whisper", 0) == 0, kinds)
# request 模式下 DM 不主动发线索；玩家索要到的不算"主动发"
active_clues = [m for m in msgs if m.get("kind") == "clue"
                and (m.get("data") or {}).get("active")]
check("线索池 request 模式不主动发线索", len(active_clues) == 0,
      [m.get("text") for m in active_clues][:2])
check("投票仍然发生", kinds.get("vote", 0) > 0, kinds)
# 复原线索池，避免影响后面的用例（load_worldstate 会读库）
modules.save(db, "juben1", "clue_pool", params={"clue_pool_mode": "manual"})


async def _run_skip_vote():
    """2 轮、中间轮不投票：验证只在最后一轮投。"""
    msgs = []
    game = new_game_from_db(db, "juben1", out=msgs.append)
    db.set_vote_rule("juben1", 1, enabled=False)
    db.set_vote_rule("juben1", 2, enabled=True)
    director = rdir.RefereeDirector(db, "juben1", room_id="mv", game=game, settings={
        "rounds": 2, "vote_every_round": False, "vote_final_always": True,
        "clue_pool_mode": "manual", "auto_grant": False})
    ap = autoplay.AutoPlay(game, rounds=2, delay=0, chat_rounds=1, search_times=1,
                           private_time_limit=0, ask_times=0, round_time_limit=180,
                           max_calls=600, director=director)
    res = await ap.run()
    return msgs, res


msgs2, res2 = asyncio.run(_run_skip_vote())
skip_msgs = [m for m in msgs2 if "不投票" in (m.get("text") or "")]
check("第 1 轮按规则跳过投票", len(skip_msgs) >= 1, [m.get("text") for m in skip_msgs])
check("跳过投票后仍能结算", bool(res2.get("ending_key")), res2.get("ending_key"))

# ==================== 9. 线索池 random ====================
async def _run_random():
    modules.save(db, "juben1", "clue_pool", params={"clue_pool_mode": "random"})
    msgs = []
    game = new_game_from_db(db, "juben1", out=msgs.append)
    director = rdir.RefereeDirector(db, "juben1", room_id="mr", game=game, settings={
        "rounds": 1, "vote_every_round": True, "vote_final_always": True,
        "clue_pool_mode": "random", "auto_grant": False})
    ap = autoplay.AutoPlay(game, rounds=1, delay=0, chat_rounds=0, search_times=0,
                           private_time_limit=0, ask_times=0, round_time_limit=180,
                           max_calls=400, director=director)
    res = await ap.run()
    return msgs, res


msgs3, res3 = asyncio.run(_run_random())
priv = [m for m in msgs3 if m.get("kind") == "clue" and (m.get("data") or {}).get("private")]
check("random 模式仍有线索发放", len(priv) > 0, len(priv))
check("random 模式发给了具体角色",
      all((m.get("data") or {}).get("to") for m in priv), priv[:1])
check("random 模式能结算", bool(res3.get("ending_key")), res3.get("ending_key"))

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)