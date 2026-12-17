"""首轮回应 + 投票前小结（P2 合并实验）回归测试（离线，不联网）。

验证：
A. pick_respond_target：路线优先于毒物、毒物优先于任意、永不选自己、
   没核对时退到经验条目、都没得回时返回 None；指令含目标名与引用原话。
B. AutoPlay._public_chat：只有本轮首位自由发言者拿到回应指令（extra），
   其他人 extra 为 None；respond_targets 有记录；chat_rounds=0 时不触发；
   chat_rounds=2 时仍只触发一次。
C. build_vote_recap：含本局核对的路线/毒物要点、去重、不确定不入选、
   含过往经验一两条、没内容返回 ""、内容全部来自核对或经验（不编造）；
   _enter("vote") 发一次 dm 且进公开对话、进投票者上下文；_enter("search") 不发。
D. 不改规则：投票轮次/轮数/时间上限不变；小结不改 ws；经验提炼统计排除小结。
"""
import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import agents
import autoplay
import experience as _exp
import referee_director as rdir
import script_db
from main import new_game_from_db
from schema_def import ThoughtResult

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


def _run(coro):
    return asyncio.run(coro)


_tmp = tempfile.mkdtemp(prefix="mm_respond_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

CHK_ROUTE = ("路线：凶手从室外消防楼梯爬进 401。\n"
             "死因：死者死于中毒。\n"
             "时间：20:42 大家都在各自房间。")
CHK_POISON = ("路线：不确定。\n"
              "死因：死者中了太极毒。\n"
              "时间：20:42 我在 301。")
CHK_PLAIN = ("路线：窗户有攀爬痕迹。\n"
             "死因：不确定。\n"
             "时间：不确定。")
CHK_NONE = "路线：不确定。\n死因：不确定。\n时间：不确定。"
EXP_BLOCK = ("（之前对局里总结出的方法，只讲怎么做，不含本局信息）\n"
             "- 投票前先把路线和时间对一遍再投。\n"
             "- 死因和毒物先对清楚再讨论嫌疑。")

CHECKS_AP = [
    {"speaker": "角色06", "content": CHK_ROUTE},
    {"speaker": "角色04", "content": CHK_POISON},
    {"speaker": "角色07", "content": CHK_PLAIN},
]

# ---------- A. pick_respond_target ----------
ins, info = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", CHECKS_AP, EXP_BLOCK, "ju")
check("A1 路线优先于毒物", info and info["target"] == "角色06"
      and "消防楼梯" in info["quote"], info)
check("A2 指令含目标名与引用原话",
      ins and "角色06" in ins and "消防楼梯" in ins and "必须先回应" in ins, ins)
ins3, info3 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然",
    [{"speaker": "角色04", "content": CHK_POISON},
     {"speaker": "角色07", "content": CHK_PLAIN}], EXP_BLOCK, "ju")
check("A3 没路线时毒物优先", info3 and info3["target"] == "角色04"
      and "太极" in info3["quote"], info3)
ins4, info4 = autoplay.pick_respond_target(
    "gu_dong", "角色06", CHECKS_AP, EXP_BLOCK, "ju")
check("A4 不选自己", info4 and info4["target"] != "角色06", info4)
ins5, info5 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", [], EXP_BLOCK, "ju")
check("A5 没核对时退到经验条目",
      info5 and info5["kind"] == "experience" and info5["target"] == "过往经验"
      and "投票前先把路线和时间对一遍" in info5["quote"], info5)
check("A6 经验指令也含必须先回应",
      ins5 and "必须先回应" in ins5 and "过往经验" in ins5, ins5)
ins7, info7 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", [], "", "ju")
check("A7 没核对没经验时返回 None", ins7 is None and info7 is None, (ins7, info7))
ins8, info8 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然",
    [{"speaker": "角色06", "content": CHK_NONE}], EXP_BLOCK, "ju")
check("A8 全是不确定时退到经验", info8 and info8["kind"] == "experience", info8)


# ---------- B. _public_chat 接线 ----------
class FakeAgent:
    def __init__(self, text, tag):
        self.text = text
        self.tag = tag
        self.extras = []

    async def structured_check(self):
        return self.text

    async def think(self):
        return ThoughtResult(thought="（想）", suspect=None, relation=None)

    async def speak(self, extra=None, channel="public"):
        self.extras.append(extra)
        return f"{self.tag}自由发言。"


def _setup_public(chat_rounds):
    msgs = []
    game = new_game_from_db(db, "ju", out=msgs.append)
    ap = autoplay.AutoPlay(game, rounds=3, delay=0, director=None,
                           chat_rounds=chat_rounds, ask_times=0, do_graph=False,
                           round_time_limit=0)
    game.ws.round = 1
    texts = {}
    actors = ap.actors
    texts[actors[0]] = CHK_PLAIN
    texts[actors[1]] = CHK_ROUTE
    for c in actors[2:]:
        texts[c] = CHK_NONE
    fakes = {}
    for c in actors:
        fakes[c] = FakeAgent(texts[c], c)
        game.agents[c] = fakes[c]
    return msgs, game, ap, fakes


msgs_b, game_b, ap_b, fakes_b = _setup_public(1)
_run(ap_b._public_chat())
actors_b = ap_b.actors
first = actors_b[0]
check("B1 首位发言者拿到回应指令",
      len(fakes_b[first].extras) == 1 and fakes_b[first].extras[0]
      and "必须先回应" in fakes_b[first].extras[0], fakes_b[first].extras)
check("B2 回应指令指明路线目标",
      fakes_b[first].extras[0] and ap_b._name(actors_b[1]) in fakes_b[first].extras[0]
      and "消防楼梯" in fakes_b[first].extras[0], fakes_b[first].extras)
check("B3 其他人 extra 为 None",
      all(fakes_b[c].extras == [None] for c in actors_b[1:]),
      {c: fakes_b[c].extras for c in actors_b[1:]})
check("B4 respond_targets 有记录",
      len(ap_b.respond_targets) == 1
      and ap_b.respond_targets[0]["round"] == 1
      and ap_b.respond_targets[0]["speaker"] == ap_b._name(first)
      and ap_b.respond_targets[0]["target"] == ap_b._name(actors_b[1])
      and ap_b.respond_targets[0]["kind"] == "check", ap_b.respond_targets)
check("B5 自由发言仍按角色顺序",
      [m.get("data", {}).get("agent") for m in msgs_b if m.get("kind") == "speech"]
      == actors_b,
      [m.get("data", {}).get("agent") for m in msgs_b if m.get("kind") == "speech"])

msgs_b2, game_b2, ap_b2, fakes_b2 = _setup_public(2)
_run(ap_b2._public_chat())
n_extra = sum(1 for c in ap_b2.actors for e in fakes_b2[c].extras if e)
check("B6 chat_rounds=2 时仍只触发一次",
      n_extra == 1 and len(ap_b2.respond_targets) == 1, (n_extra, ap_b2.respond_targets))
check("B7 chat_rounds=2 时发言 10 条",
      sum(1 for m in msgs_b2 if m.get("kind") == "speech") == 10, msgs_b2)

msgs_b3, game_b3, ap_b3, fakes_b3 = _setup_public(0)
_run(ap_b3._public_chat())
check("B8 chat_rounds=0 时不触发",
      all(not fakes_b3[c].extras for c in ap_b3.actors)
      and not ap_b3.respond_targets
      and all(m.get("kind") != "check" for m in msgs_b3), msgs_b3)

# ---------- C. build_vote_recap ----------
msgs_c = []
game_c = new_game_from_db(db, "ju", out=msgs_c.append)
ws_c = game_c.ws
ws_c.check_statements = [
    {"speaker": "角色06", "content":
        "路线：凶手从室外消防楼梯爬进 401。\n死因：死者中了太极毒。\n时间：20:42。"},
    {"speaker": "角色04", "content":
        "路线：凶手从室外消防楼梯爬进 401。\n死因：死者中了太极毒。\n时间：20:42。"},
    {"speaker": "角色07", "content": CHK_NONE},
    {"speaker": "路遇", "content":
        "路线：水管从楼顶直通一楼。\n死因：真鸩涂在杯子上。\n时间：20:45。"},
]
ws_c.experience_block = EXP_BLOCK
recap = autoplay.build_vote_recap(ws_c, "ju")
check("C1 小结含路线要点", "消防楼梯" in recap and "水管" in recap, recap)
check("C2 小结含毒物要点", "太极" in recap and "真鸩" in recap, recap)
check("C3 重复行去重", recap.count("凶手从室外消防楼梯爬进 401") == 1, recap)
check("C4 不确定不入选", "不确定" not in recap, recap)
check("C5 小结含过往经验", "投票前先把路线和时间对一遍" in recap, recap)
# C6：空 ws
import memory_store as _ms
_empty_ws = _ms.WorldState()
check("C6b 空核对空经验时返回空串",
      autoplay.build_vote_recap(_empty_ws, "ju") == "", recap)
# C7 内容全部来自核对或经验（不编造）
bullets = [ln[2:].strip() for ln in recap.splitlines() if ln.startswith("- ")]
src = "\n".join(c["content"] for c in ws_c.check_statements) + "\n" + EXP_BLOCK
check("C7 小结要点全部有出处", all(b in src for b in bullets), bullets)

# C8 _enter("vote") 发一次 dm 且进公开对话
ap_c = autoplay.AutoPlay(game_c, rounds=3, delay=0, director=None)
game_c.ws.round = 3
ap_c._enter("vote")
dm_c = [m for m in msgs_c if m.get("kind") == "dm"]
check("C8 _enter(vote) 只发一次小结",
      sum("投票前小结" in (m.get("text") or "") for m in dm_c) == 1, dm_c)
check("C9 小结进了公开对话",
      any((h.get("speaker") == "DM" and "投票前小结" in h.get("content", ""))
          for h in game_c.ws.global_chat_history), game_c.ws.global_chat_history[-3:])
check("C10 小结记在 ws.vote_recaps",
      len(getattr(game_c.ws, "vote_recaps", [])) == 1
      and "投票前小结" in game_c.ws.vote_recaps[0], game_c.ws.vote_recaps)
real = agents.CharacterAgent(ap_c.actors[0], game_c.ws)
check("C11 小结进投票者上下文", "消防楼梯" in real._context(), real._context()[-400:])

msgs_c2 = []
game_c2 = new_game_from_db(db, "ju", out=msgs_c2.append)
ap_c2 = autoplay.AutoPlay(game_c2, rounds=3, delay=0, director=None)
game_c2.ws.round = 1
ap_c2._enter("search")
check("C12 _enter(search) 不发小结",
      all("投票前小结" not in (m.get("text") or "") for m in msgs_c2), msgs_c2)

# ---------- D. 不改规则 ----------
msgs_d = []
game_d = new_game_from_db(db, "ju", out=msgs_d.append)
# D1 用真裁判：director=None 时 _should_vote 恒为 True（旧行为），
# 只有挂上 DB 裁判才能验 ju“投票只在第 3 轮”的规则。
director_d = rdir.RefereeDirector(db, "ju", room_id="t", game=game_d)
ap_d = autoplay.AutoPlay(game_d, rounds=3, delay=0, director=director_d,
                         round_time_limit=240)
check("D1 投票只在第 3 轮",
      ap_d._should_vote(1) is False and ap_d._should_vote(2) is False
      and ap_d._should_vote(3) is True,
      (ap_d._should_vote(1), ap_d._should_vote(2), ap_d._should_vote(3)))
check("D2 轮数与时间上限不变", ap_d.rounds == 3 and ap_d.round_time_limit == 240,
      (ap_d.rounds, ap_d.round_time_limit))
before_checks = list(ws_c.check_statements)
before_votes = dict(ws_c.votes)
autoplay.build_vote_recap(ws_c, "ju")
check("D3 小结不改 ws",
      list(ws_c.check_statements) == before_checks and dict(ws_c.votes) == before_votes,
      None)
# D4 经验提炼统计排除小结
ws_d = game_d.ws
ws_d.check_statements = []
ws_d.vote_recaps = [recap]
ws_d.say("DM", recap)
ws_d.say("角色06", "我觉得斧子最可疑。")
summary_d = _exp.summary_from_ws(ws_d, "ju", "t")
check("D4 小结不算自由发言", recap not in summary_d["speech_texts"],
      summary_d["speech_texts"])
m_d, who_d = _exp._mention_stats(
    summary_d["speech_texts"], summary_d["speech_speakers"],
    ["消防楼梯", "水管", "太极", "真鸩"])
check("D5 小结的词不计入自由发言统计", (m_d, who_d) == (0, 0), (m_d, who_d))

# ---------- E. 第二轮：轮换回应目标 + 首发言人轮换 + 过期经验 retire + 死因栏点名 ----------
# E1/E2 pick_respond_target 按轮次轮换优先级
ins_e1, info_e1 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", CHECKS_AP, EXP_BLOCK, "ju", round_no=2)
check("E1 R2 毒物优先于路线",
      info_e1 and info_e1["target"] == "角色04" and "太极" in info_e1["quote"], info_e1)
ins_e2a, info_e2a = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", CHECKS_AP, EXP_BLOCK, "ju", round_no=1)
check("E2a R1 路线优先",
      info_e2a and info_e2a["target"] == "角色06" and "消防楼梯" in info_e2a["quote"], info_e2a)
ins_e2b, info_e2b = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", CHECKS_AP, EXP_BLOCK, "ju", round_no=3)
check("E2b R3 路线优先",
      info_e2b and info_e2b["target"] == "角色06" and "消防楼梯" in info_e2b["quote"], info_e2b)
ins_e2c, info_e2c = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", CHECKS_AP, EXP_BLOCK, "ju")
check("E2c 不传轮次时保持旧行为（路线优先）",
      info_e2c and info_e2c["target"] == "角色06", info_e2c)


def _setup_public_round(round_no, chat_rounds, texts):
    msgs = []
    game = new_game_from_db(db, "ju", out=msgs.append)
    # 必须传 script_id="ju"，否则 _keywords_for 退回通用词表（含泛“毒”），
    # R2 的毒物优先会被“死者死于中毒”这类泛泛的死因行抢走；正式跑局时
    # server.py 的 start_auto 一定会传 script_id。
    ap = autoplay.AutoPlay(game, rounds=3, delay=0, director=None,
                           chat_rounds=chat_rounds, ask_times=0, do_graph=False,
                           round_time_limit=0, script_id="ju")
    game.ws.round = round_no
    fakes = {}
    for c in ap.actors:
        fakes[c] = FakeAgent(texts[c], c)
        game.agents[c] = fakes[c]
    return msgs, game, ap, fakes


# E3：R2 首发言人轮换到 actors[1]，回应目标是毒物类
_a = ap_b.actors  # 复用 B 节的角色顺序
_texts_e3 = {_a[0]: CHK_ROUTE, _a[1]: CHK_PLAIN, _a[2]: CHK_POISON,
             _a[3]: CHK_NONE, _a[4]: CHK_NONE}
msgs_e3, game_e3, ap_e3, fakes_e3 = _setup_public_round(2, 1, _texts_e3)
_run(ap_e3._public_chat())
_speech_order_e3 = [m.get("data", {}).get("agent") for m in msgs_e3
                    if m.get("kind") == "speech"]
check("E3a R2 首发言人轮换到 actors[1]",
      _speech_order_e3[:1] == [_a[1]] and _speech_order_e3 == _a[1:] + _a[:1],
      _speech_order_e3)
check("E3b R2 首发言者拿到毒物回应指令",
      fakes_e3[_a[1]].extras[0]
      and "必须先回应" in fakes_e3[_a[1]].extras[0]
      and "太极" in fakes_e3[_a[1]].extras[0]
      and ap_e3._name(_a[2]) in fakes_e3[_a[1]].extras[0],
      fakes_e3[_a[1]].extras)
check("E3c R2 respond_targets 记录轮次与目标",
      len(ap_e3.respond_targets) == 1
      and ap_e3.respond_targets[0]["round"] == 2
      and ap_e3.respond_targets[0]["speaker"] == ap_e3._name(_a[1])
      and ap_e3.respond_targets[0]["target"] == ap_e3._name(_a[2]),
      ap_e3.respond_targets)
check("E3d R2 其他人 extra 为 None",
      all(fakes_e3[c].extras == [None] for c in _a if c != _a[1]),
      {c: fakes_e3[c].extras for c in _a})

# E4：R3 首发言人轮换到 actors[2]，回应目标回到路线类
_texts_e4 = {_a[0]: CHK_ROUTE, _a[1]: CHK_PLAIN, _a[2]: CHK_PLAIN,
             _a[3]: CHK_POISON, _a[4]: CHK_NONE}
msgs_e4, game_e4, ap_e4, fakes_e4 = _setup_public_round(3, 1, _texts_e4)
_run(ap_e4._public_chat())
_speech_order_e4 = [m.get("data", {}).get("agent") for m in msgs_e4
                    if m.get("kind") == "speech"]
check("E4a R3 首发言人轮换到 actors[2]",
      _speech_order_e4[:1] == [_a[2]] and _speech_order_e4 == _a[2:] + _a[:2],
      _speech_order_e4)
check("E4b R3 首发言者拿到路线回应指令",
      fakes_e4[_a[2]].extras[0]
      and "必须先回应" in fakes_e4[_a[2]].extras[0]
      and "消防楼梯" in fakes_e4[_a[2]].extras[0]
      and ap_e4._name(_a[0]) in fakes_e4[_a[2]].extras[0],
      fakes_e4[_a[2]].extras)

# E5：过期经验 retire（被引用过的“未引用”条目）
import json as _json
_p_e5 = Path(_tmp) / "exp_e5.json"
_legacy_e5 = {"version": 1, "entries": [
    {"id": "E000001", "script_id": "ju", "room": "old", "ts": "2026-11-20 00:00:00",
     "kind": "evidence", "text": "公开线索「室外消防楼梯」已经公布，值得优先拿出来核对，再往下讨论。",
     "evidence": {"clue_id": "c64"}},
    {"id": "E000002", "script_id": "ju", "room": "old", "ts": "2026-11-20 00:00:00",
     "kind": "evidence", "text": "公开线索「401房间」已经公布，值得优先拿出来核对，再往下讨论。",
     "evidence": {"clue_id": "c19"}},
    {"id": "E000003", "script_id": "ju", "room": "old", "ts": "2026-11-20 00:00:00",
     "kind": "evidence", "text": "公开线索「监控室·四楼监控录像」已经公布，值得优先拿出来核对，再往下讨论。",
     "evidence": {"clue_id": "c43"}},
]}
Path(_p_e5).write_text(_json.dumps(_legacy_e5, ensure_ascii=False, indent=2), encoding="utf-8")
_ret = _exp.retire_mentioned(
    {"script_id": "ju",
     "speech_texts": ["消防楼梯那边有痕迹", "猪头摆得很刻意"]}, _p_e5)
_kept_e5 = _exp.load_store(_p_e5)["entries"]
check("E5a 被引用过的条目 retire（c64/c19 走，c43 留）",
      _ret == 2 and len(_kept_e5) == 1
      and _kept_e5[0]["evidence"].get("clue_id") == "c43", (_ret, _kept_e5))
check("E5b retire 后经验块里没有过期条目",
      "消防楼梯" not in _exp.load_experience_block("ju", _p_e5)
      and "401房间" not in _exp.load_experience_block("ju", _p_e5),
      _exp.load_experience_block("ju", _p_e5))
_ret0 = _exp.retire_mentioned(
    {"script_id": "ju", "speech_texts": ["大家聊聊动机吧"]}, _p_e5)
check("E5c 没引用时 retire 0 条",
      _ret0 == 0 and len(_exp.load_store(_p_e5)["entries"]) == 1, _ret0)

# E6：规则 8 新措辞不带时态
_s_e6 = {"script_id": "ju", "room": "t", "ending_key": "miss_killer",
         "killer_votes": 0, "total_votes": 5, "vote_counts": [2, 1, 1, 1],
         "has_majority": False, "goal_items": [], "public_clue_count": 1,
         "speech_texts": ["大家聊聊动机吧"], "speech_speakers": ["角色06"],
         "clue_map": {"c64": {"name": "室外消防楼梯（公共线索）",
                              "desc": "室外有一架消防楼梯", "vis": "public",
                              "round": 1, "public": True}}}
_e6 = [e for e in _exp.extract_experience(_s_e6)
       if (e.get("evidence") or {}).get("clue_id") == "c64"]
check("E6 规则 8 新措辞不带时态",
      len(_e6) == 1 and "值得优先拿出来核对" in _e6[0]["text"]
      and "没人引用" not in _e6[0]["text"] and "本局" not in _e6[0]["text"],
      [e["text"] for e in _e6])

# E7：死因栏要求说出名字，且提示词仍是通用的（无《示例剧本 D》专名）
_extra_e7 = agents.STRUCTURED_CHECK_EXTRA
check("E7a 死因栏要求说出毒物/凶器的名字",
      "说出" in _extra_e7 and "毒物的名字" in _extra_e7
      and "凶器要说出是哪一件" in _extra_e7, _extra_e7)
check("E7b 死因栏改法仍是通用的",
      all(w not in _extra_e7 for w in ("401", "301", "太极", "真鸩", "消防楼梯", "水管")),
      _extra_e7)


# ---------- F. 第三处修复：R2 通用层 + 点名毒物 ----------
# 核对里没有毒物名时，R2 必须回落到通用死因层（死因/药），不能回落到路线；
# 命中毒物/通用死因档时，指令追加点名要求。
CHK_CAUSE_GENERIC = ("路线：窗户有攀爬痕迹。\n"
                     "死因：死者像是被勒死的，脖子上有勒痕。\n"
                     "时间：不确定。")
CHK_CAUSE_DRUG = ("路线：不确定。\n"
                  "死因：死者血液里检出了药物，服了有半年。\n"
                  "时间：不确定。")
CHK_ROUTE_ONLY = ("路线：凶手从室外消防楼梯爬到四楼。\n"
                  "死因：不确定。\n"
                  "时间：不确定。")

_checks_f1 = [{"speaker": "角色06", "content": CHK_ROUTE_ONLY},
              {"speaker": "角色04", "content": CHK_CAUSE_GENERIC}]
ins_f1, info_f1 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", _checks_f1, EXP_BLOCK, "ju", round_no=2)
check("F1 R2 无毒名时回落到通用死因层、不回落到路线",
      info_f1 and info_f1["target"] == "角色04" and info_f1.get("tier") == "cause"
      and "死因" in info_f1["quote"], info_f1)
check("F2 R2 通用层指令追加点名要求",
      ins_f1 and "点出毒物或凶器的名字" in ins_f1, ins_f1)

_checks_f2 = [{"speaker": "角色06", "content": CHK_ROUTE_ONLY},
              {"speaker": "角色04", "content": CHK_CAUSE_DRUG}]
ins_f2, info_f2 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", _checks_f2, EXP_BLOCK, "ju", round_no=2)
check("F3 R2 含药物的死因行走通用层",
      info_f2 and info_f2["target"] == "角色04" and info_f2.get("tier") == "cause"
      and "药物" in info_f2["quote"], info_f2)

ins_f3, info_f3 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", CHECKS_AP, EXP_BLOCK, "ju", round_no=2)
check("F4 R2 有毒名时毒物档仍优先且带点名要求",
      info_f3 and info_f3.get("tier") == "poison" and "太极" in info_f3["quote"]
      and ins_f3 and "点出毒物或凶器的名字" in ins_f3, (info_f3, ins_f3))

ins_f4, info_f4 = autoplay.pick_respond_target(
    "song_liaoran", "宋了然", _checks_f1, EXP_BLOCK, "ju", round_no=1)
check("F5 R1 路线档优先且不带点名要求",
      info_f4 and info_f4["target"] == "角色06" and info_f4.get("tier") == "route"
      and ins_f4 and "点出毒物或凶器的名字" not in ins_f4, (info_f4, ins_f4))

check("F6 通用层与点名后缀不含任何剧本专名",
      all(w not in autoplay.RESPOND_NAME_POISON_SUFFIX
          and w not in " ".join(autoplay.RESPOND_GENERIC_CAUSE_WORDS)
          for w in ("太极", "真鸩", "珍珠草", "艾司唑仑", "安眠药",
                    "消防楼梯", "水管", "401", "301")),
      (autoplay.RESPOND_NAME_POISON_SUFFIX, autoplay.RESPOND_GENERIC_CAUSE_WORDS))

# F7 接线：R2 公聊首发言人拿到通用层指令（带点名要求）
_texts_f7 = {_a[0]: CHK_ROUTE_ONLY, _a[1]: CHK_PLAIN, _a[2]: CHK_CAUSE_GENERIC,
             _a[3]: CHK_NONE, _a[4]: CHK_NONE}
msgs_f7, game_f7, ap_f7, fakes_f7 = _setup_public_round(2, 1, _texts_f7)
_run(ap_f7._public_chat())
check("F7 R2 首发言者拿到通用死因层回应指令",
      fakes_f7[_a[1]].extras[0]
      and "必须先回应" in fakes_f7[_a[1]].extras[0]
      and "点出毒物或凶器的名字" in fakes_f7[_a[1]].extras[0]
      and "死因" in fakes_f7[_a[1]].extras[0]
      and ap_f7._name(_a[2]) in fakes_f7[_a[1]].extras[0],
      fakes_f7[_a[1]].extras)
check("F8 R2 respond_targets 记录通用层目标",
      len(ap_f7.respond_targets) == 1
      and ap_f7.respond_targets[0]["target"] == ap_f7._name(_a[2])
      and ap_f7.respond_targets[0]["kind"] == "check", ap_f7.respond_targets)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
