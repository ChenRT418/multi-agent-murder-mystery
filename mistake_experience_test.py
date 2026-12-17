"""出错经验（kind="mistake"）回归测试（离线，不联网）。

验证：
A. 玩家侧提炼：投错票 / 票数分散 / 路线沉默 / 毒物沉默的触发与不触发
   （合成摘要，确定性）；无关键词配置的剧本不触发沉默类。
B. 裁判侧提炼：投票兜底 / 错发提示 / 公开决策不可用 / 私聊称呼错位 /
   兜底台词的触发与不触发；错发提示只在 vote_hint=none 时触发。
C. 称呼错位启发式 _vocative_mismatch：点名式开场算错位，讨论第三人不算。
D. 防泄漏：两边存储都拦得住角色名、私有线索正文片段、结论句式；
   裁判条目 id 用 R 前缀。
E. 经验块：玩家块给 mistake 条目标【教训】；裁判块用自己的 header；
   角色上下文含玩家块、绝不含裁判块；DM.referee_block 能读到裁判块。
F. 两个 SKILL.md 同步：experience 章节含 [mistake]；referee 章节插在
   「已习得规则」之前、该区块原样不动；referee_brain.sync_skill() 跑过
   之后裁判章节还在。
G. AutoPlay 钩子：_load_experience 两边都读；_record_experience 两边
   都写；_record_publish 记公开决策不可用；_review_goals 的 judge 提示
   词含裁判块、且裁判块不进任何播报记录。
H. 回填脚本：gather_backfill_entries 只产 4 条机械证据条目（已验证的
   兜底票 5、错发提示 seq、c30 决策不可用），且本身不写文件。
I. 编译侧读：load_compile_lessons 空库返回 []，有 compile 条目时返回；
   record_compile_lesson 拦结论句式。
J. 真实记录计数：summary_from_transcript 在 heian run1/run2/canghai run1
   上数出的出错数与已验证的数一致。
"""
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import agents
import autoplay
import experience as exp
import memory_store
import referee_experience as rexp
from backfill_mistakes import gather_backfill_entries
from main import Game, new_game_from_db
import script_db

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


def _tmp_store(name="ref_exp.json"):
    d = Path(tempfile.mkdtemp(prefix="mm_mist_"))
    return d, d / name


def _synth(**kw):
    base = {
        "script_id": "ju", "room": "synth", "ending_key": "miss_killer",
        "votes": {}, "killer_ids": ["liang_zhi"], "killer_votes": 0,
        "total_votes": 5, "vote_counts": [3, 2], "has_majority": True,
        "public_clue_ids": [], "public_clue_count": 0,
        "chat_texts": [], "speech_texts": [], "speech_speakers": [],
        "check_texts": [], "goal_items": [], "clue_map": {},
        "agent_names": {}, "vote_hint": "route",
        "fallback_votes": 0, "publish_unavailable": 0,
        "publish_unavailable_clues": [], "route_hints_shown": 0,
        "wrong_hint_count": 0, "wrong_hint_seqs": [],
        "whisper_replies": 0, "whisper_mismatch": 0, "safe_lines": 0,
    }
    base.update(kw)
    return base


def _texts(entries):
    return [e["text"] for e in entries]


# ---------- A. 玩家侧提炼 ----------
p, r = exp.extract_mistakes(_synth())
check("A1 投错票触发（miss 且真凶得票不到一半）",
      exp.MISTAKE_TEXTS["wrong_vote"] in _texts(p), _texts(p))
p2, _r2 = exp.extract_mistakes(_synth(ending_key="catch_killer", killer_votes=5))
check("A2 抓到真凶时投错票不触发",
      exp.MISTAKE_TEXTS["wrong_vote"] not in _texts(p2), _texts(p2))
p3, _r3 = exp.extract_mistakes(_synth(killer_votes=3))
check("A3 真凶得票过半时投错票不触发",
      exp.MISTAKE_TEXTS["wrong_vote"] not in _texts(p3), _texts(p3))
p4, _r4 = exp.extract_mistakes(_synth(has_majority=False, vote_counts=[2, 2, 1]))
check("A4 票数分散触发",
      exp.MISTAKE_TEXTS["vote_split"] in _texts(p4), _texts(p4))
check("A5 有多数票时票数分散不触发",
      exp.MISTAKE_TEXTS["vote_split"] not in _texts(p), _texts(p))
s_route = _synth(speech_texts=["大家聊聊动机吧"], speech_speakers=["角色06"],
                 public_clue_ids=["c64"], public_clue_count=1)
p5, _r5 = exp.extract_mistakes(s_route)
check("A6 路线沉默触发（自由发言无路线词）",
      exp.MISTAKE_TEXTS["route_silence"] in _texts(p5), _texts(p5))
check("A7 无关键词配置时毒物沉默不触发（ju 有毒物配置，应触发）",
      exp.MISTAKE_TEXTS["poison_silence"] in _texts(p5), _texts(p5))
s_talked = _synth(
    speech_texts=["消防楼梯那边有痕迹", "水管也能爬上去"],
    speech_speakers=["角色06", "角色07"],
    public_clue_ids=["c64"], public_clue_count=1)
p6, _r6 = exp.extract_mistakes(s_talked)
check("A8 路线被两人讨论过时路线沉默不触发",
      exp.MISTAKE_TEXTS["route_silence"] not in _texts(p6), _texts(p6))
s_nocfg = _synth(script_id="sample-a", speech_texts=["大家聊聊动机吧"],
                 speech_speakers=["该隐"], public_clue_ids=["c01"],
                 public_clue_count=1)
p7, _r7 = exp.extract_mistakes(s_nocfg)
check("A9 无关键词配置的剧本不触发沉默类（但投错票仍触发）",
      exp.MISTAKE_TEXTS["route_silence"] not in _texts(p7)
      and exp.MISTAKE_TEXTS["poison_silence"] not in _texts(p7)
      and exp.MISTAKE_TEXTS["wrong_vote"] in _texts(p7), _texts(p7))
p10, _r10 = exp.extract_mistakes(_synth(public_clue_ids=["c64"],
                                        public_clue_count=1))
check("A10 玩家侧条目全是 kind=mistake（投错票+路线沉默+毒物沉默=3 条）",
      all(e["kind"] == "mistake" for e in p10) and len(p10) == 3, _texts(p10))

# ---------- B. 裁判侧提炼 ----------
_pr, rr = exp.extract_mistakes(_synth(fallback_votes=3))
check("B1 投票兜底触发（3 张）",
      exp.MISTAKE_TEXTS["vote_fallback"] in _texts(rr)
      and [e for e in rr if e["text"] == exp.MISTAKE_TEXTS["vote_fallback"]][0]
      ["evidence"]["fallback_votes"] == 3, _texts(rr))
_pr, rr0 = exp.extract_mistakes(_synth())
check("B2 无兜底时不触发", not any("静默改投" in t for t in _texts(rr0)), _texts(rr0))
_pr, rr2 = exp.extract_mistakes(_synth(vote_hint="none", wrong_hint_count=2,
                                       wrong_hint_seqs=[340, 407]))
check("B3 错发提示触发（vote_hint=none），且存本剧本",
      exp.MISTAKE_TEXTS["wrong_hint"] in _texts(rr2)
      and [e for e in rr2 if e["text"] == exp.MISTAKE_TEXTS["wrong_hint"]][0]
      ["script_id"] == "ju"
      and [e for e in rr2 if e["text"] == exp.MISTAKE_TEXTS["wrong_hint"]][0]
      ["evidence"]["seqs"] == [340, 407], _texts(rr2))
_pr, rr3 = exp.extract_mistakes(_synth(vote_hint="route", wrong_hint_count=2,
                                       wrong_hint_seqs=[1, 2]))
check("B4 开关开着时提示是正常的，不触发错发",
      exp.MISTAKE_TEXTS["wrong_hint"] not in _texts(rr3), _texts(rr3))
_pr, rr4 = exp.extract_mistakes(_synth(publish_unavailable=1,
                                       publish_unavailable_clues=["c30"]))
check("B5 公开决策不可用触发，证据含线索号",
      exp.MISTAKE_TEXTS["publish_unavailable"] in _texts(rr4)
      and [e for e in rr4
           if e["text"] == exp.MISTAKE_TEXTS["publish_unavailable"]][0]
      ["evidence"]["clue_ids"] == ["c30"], _texts(rr4))
_pr, rr5 = exp.extract_mistakes(_synth(whisper_mismatch=3, whisper_replies=48))
check("B6 私聊称呼错位触发",
      exp.MISTAKE_TEXTS["whisper_mismatch"] in _texts(rr5)
      and [e for e in rr5
           if e["text"] == exp.MISTAKE_TEXTS["whisper_mismatch"]][0]
      ["evidence"] == {"whisper_mismatch": 3, "whisper_replies": 48,
                       "mismatch_detected": 0, "reask_done": 0,
                       "reask_still_mismatch": 0,
                       "whisper_asks": 0, "whisper_ask_mismatch": 0,
                       "ask_retargeted": 0},
      _texts(rr5))
_pr, rr6 = exp.extract_mistakes(_synth(safe_lines=2))
check("B7 兜底台词触发",
      exp.MISTAKE_TEXTS["safe_line"] in _texts(rr6), _texts(rr6))
check("B8 全部干净时裁判侧 0 条", exp.extract_mistakes(_synth())[1] == [],
      exp.extract_mistakes(_synth()))
_pr, rr9 = exp.extract_mistakes(_synth(whisper_ask_mismatch=2, whisper_asks=29,
                                       ask_retargeted=2))
check("B9 提问侧错位触发提问侧教训，证据含终态数与改投数",
      exp.MISTAKE_TEXTS["whisper_ask_mismatch"] in _texts(rr9)
      and [e for e in rr9
           if e["text"] == exp.MISTAKE_TEXTS["whisper_ask_mismatch"]][0]
      ["evidence"] == {"whisper_ask_mismatch": 2, "whisper_asks": 29,
                       "ask_retargeted": 2}, _texts(rr9))
_pr, rr10 = exp.extract_mistakes(_synth())
check("B10 提问侧 0 错位时不触发提问侧教训",
      exp.MISTAKE_TEXTS["whisper_ask_mismatch"] not in _texts(rr10), _texts(rr10))

# ---------- C. 称呼错位启发式 ----------
NAMES = ["角色02", "卢仕安", "莉莉丝", "瑟西", "巴尔", "该隐"]
check("C1 点名式开场算错位",
      exp._vocative_mismatch("角色02，你刚才私下承认去过", {"角色22", "该隐"}, NAMES)
      == "角色02")
check("C2 讨论第三人不算错位（名字后跟“和”）",
      exp._vocative_mismatch("卢仕安和莉莉丝的时间线虽然对得上", {"角色22", "该隐"}, NAMES)
      is None)
check("C3 称呼提问者本人不算错位",
      exp._vocative_mismatch("瑟西，你何必纠结这种细节", {"瑟西", "该隐"}, NAMES)
      is None)
check("C4 名字不在开头不算错位",
      exp._vocative_mismatch("刚才角色02，你说的那句我没听清", {"角色22", "该隐"}, NAMES)
      is None)
check("C5 空回复不算错位",
      exp._vocative_mismatch("", {"角色22", "该隐"}, NAMES) is None)

# ---------- D. 防泄漏（两边存储） ----------
GUARD = {"killer_names": ["角色04"], "all_names": ["角色04", "角色06"],
         "private_names": ["某私有线索"],
         "private_frags": ["抽屉里有一些用途不明的白色粉末"]}


def _fake(sid, text, kind="mistake"):
    return {"script_id": sid, "room": "t", "ts": "2026-11-21 00:00:00",
            "kind": kind, "text": text, "evidence": {}}


bad_name = _fake("general", "角色04投错票了，下次注意")
bad_priv = _fake("general", "抽屉里有一些用途不明的白色粉末是关键")
bad_conc = _fake("general", "真凶是角色06，先投他")
good = _fake("general", exp.MISTAKE_TEXTS["vote_fallback"])
_d, pp = _tmp_store("experience.json")
added, dropped = exp.store_entries([good, bad_name, bad_priv, bad_conc], pp, GUARD)
check("D1 玩家库：干净的教训进、坏的丢（加1丢3）", (added, dropped) == (1, 3),
      (added, dropped))
_d, rp = _tmp_store("referee_experience.json")
added, dropped = rexp.store_entries([good, bad_name, bad_priv, bad_conc], rp, GUARD)
check("D2 裁判库：同样拦得住（加1丢3）", (added, dropped) == (1, 3),
      (added, dropped))
kept = rexp.load_store(rp)["entries"]
check("D3 裁判条目 id 用 R 前缀",
      len(kept) == 1 and kept[0]["id"].startswith("R"), kept)
check("D4 证据里带角色名也拦",
      exp.sanitize_entry({"text": "上局有票被改投",
                          "evidence": {"voter": "角色04"}}, GUARD)[0] is False)

# ---------- E. 经验块与隔离 ----------
_d, pp = _tmp_store("experience.json")
exp.store_entries([_fake("general", "投票前先把路线和时间对一遍再投。",
                         kind="method"),
                   _fake("general", exp.MISTAKE_TEXTS["wrong_vote"])], pp)
block = exp.load_experience_block("ju", pp)
check("E1 玩家块给教训条目标【教训】、方法条目不标",
      "- 【教训】上局多数票没投中真凶" in block
      and "- 投票前先把路线和时间对一遍再投。" in block, block)
_d, rp = _tmp_store("referee_experience.json")
rexp.store_entries([_fake("general", exp.MISTAKE_TEXTS["vote_fallback"])], rp)
rblock = rexp.load_experience_block("sample-a", rp)
check("E2 裁判块用自己的 header 且含教训",
      rblock.startswith("（之前对局里总结出的裁判教训")
      and exp.MISTAKE_TEXTS["vote_fallback"] in rblock, rblock)
_tmp = tempfile.mkdtemp(prefix="mm_mist_ctx_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)
msgs = []
game = new_game_from_db(db, "ju", out=msgs.append)
agent = game.agent("gu_dong")
game.ws.experience_block = ("（之前对局里总结出的方法）\n"
                            "- PLAYER-MARKER-经验句。\n"
                            "- 【教训】PLAYER-MARKER-教训句。")
game.ws.referee_experience_block = ("（之前对局里总结出的裁判教训）\n"
                                    "- REFEREE-MARKER-教训句。")
ctx = agent._context()
check("E3 角色上下文含玩家块（含教训标）",
      "PLAYER-MARKER-经验句" in ctx and "PLAYER-MARKER-教训句" in ctx, ctx[-300:])
check("E4 角色上下文绝不含裁判块",
      "REFEREE-MARKER" not in ctx, ctx[-300:])
check("E5 DM.referee_block 能读到裁判块",
      "REFEREE-MARKER-教训句" in game.dm.referee_block, game.dm.referee_block)
# 跨剧本同文去重回归（R000008 被 R000009 顶掉）：同文不同剧本是两条教训，
# 各自剧本加载时必须拿到自己的那条；通用同文条目不与本剧本条目重复显示。
_d, rp2 = _tmp_store("referee_experience.json")
rexp.store_entries([_fake("sample-a", "同文教训句。"),
                    _fake("sample-b", "同文教训句。"),
                    _fake("general", "同文教训句。")], rp2)
ents_h = rexp.load_entries("sample-a", rp2)
ents_c = rexp.load_entries("sample-b", rp2)
check("E6 同文不同剧本：heian 拿到自己的条目",
      any(e.get("script_id") == "sample-a" for e in ents_h)
      and not any(e.get("script_id") == "sample-b" for e in ents_h),
      [e.get("script_id") for e in ents_h])
check("E7 同文不同剧本：canghai 拿到自己的条目",
      any(e.get("script_id") == "sample-b" for e in ents_c)
      and not any(e.get("script_id") == "sample-a" for e in ents_c),
      [e.get("script_id") for e in ents_c])
check("E8 同文通用条目不与本剧本条目重复显示",
      sum(1 for e in ents_h if e.get("text") == "同文教训句。") == 1,
      [e.get("script_id") for e in ents_h])

# ---------- F. 两个 SKILL.md 同步 ----------
_d, pp = _tmp_store("experience.json")
exp.store_entries([_fake("general", exp.MISTAKE_TEXTS["wrong_vote"])], pp)
_d, rp = _tmp_store("referee_experience.json")
rexp.store_entries([_fake("general", exp.MISTAKE_TEXTS["vote_fallback"])], rp)
_tmpd = Path(tempfile.mkdtemp(prefix="mm_mist_sync_"))
eskill = _tmpd / "experience_skill.md"
eskill.write_text(Path("experience_skill/SKILL.md").read_text(encoding="utf-8"),
                  encoding="utf-8")
rskill = _tmpd / "referee_skill.md"
rskill.write_text(Path("referee_skill/SKILL.md").read_text(encoding="utf-8"),
                  encoding="utf-8")
learned_before = rskill.read_text(encoding="utf-8").split(
    "<!-- LEARNED_RULES_START -->")[1].split("<!-- LEARNED_RULES_END -->")[0]
exp.sync_skill_md(pp, eskill)
rexp.sync_skill_md(rp, rskill)
es = eskill.read_text(encoding="utf-8")
rs = rskill.read_text(encoding="utf-8")
check("F1 玩家 skill 章节含 [mistake] 教训",
      "[mistake] 上局多数票没投中真凶" in es, es[-500:])
check("F2 裁判 skill 章节插在「已习得规则」之前",
      rs.index("## 裁判过往教训") < rs.index("## 已习得规则")
      and "[mistake/game] 上局有票因名字解析失败被静默改投" in rs, rs[-600:])
learned_after = rs.split("<!-- LEARNED_RULES_START -->")[1].split(
    "<!-- LEARNED_RULES_END -->")[0]
check("F3 同步后「已习得规则」区块原样不动",
      learned_before == learned_after, (learned_before[:80], learned_after[:80]))
# referee_brain.sync_skill() 跑过之后裁判章节还在（改写只截断 LEARNED_RULES_START 之后）
import referee_brain as rb
old_skill, old_user = rb.SKILL_PATH, rb.USER_SKILL_PATH
rb.SKILL_PATH, rb.USER_SKILL_PATH = rskill, _tmpd / "user_skill.md"
try:
    rb.sync_skill()
finally:
    rb.SKILL_PATH, rb.USER_SKILL_PATH = old_skill, old_user
rs2 = rskill.read_text(encoding="utf-8")
check("F4 referee_brain.sync_skill() 后裁判章节还在",
      "## 裁判过往教训" in rs2
      and "上局有票因名字解析失败被静默改投" in rs2, rs2[-600:])
check("F5 referee_brain.sync_skill() 后习得规则还在",
      "DMG-L001" in rs2, rs2[-400:])
# 再同步一次不叠加章节
rexp.sync_skill_md(rp, rskill)
rs3 = rskill.read_text(encoding="utf-8")
check("F6 重复同步不叠加章节",
      rs3.count("## 裁判过往教训") == 1
      and rs3.count("<!-- REFEREE_EXPERIENCE_START -->") == 1, rs3.count("## 裁判过往教训"))

# ---------- G. AutoPlay 钩子 ----------
_d, pp = _tmp_store("experience.json")
_d, rp = _tmp_store("referee_experience.json")
exp.store_entries([_fake("ju", "本剧本经验句。"),
                   _fake("general", exp.MISTAKE_TEXTS["wrong_vote"])], pp)
rexp.store_entries([_fake("ju", "本剧本裁判教训句。"),
                    _fake("general", exp.MISTAKE_TEXTS["vote_fallback"])], rp)
msgs_g = []
game_g = new_game_from_db(db, "ju", out=msgs_g.append)
ap_g = autoplay.AutoPlay(game_g, rounds=3, script_id="ju", room_id="synth-room",
                         experience_path=pp, referee_experience_path=rp)
ap_g._load_experience()
check("G1 _load_experience 两边都读进 ws",
      "本剧本经验句" in game_g.ws.experience_block
      and "本剧本裁判教训句" in game_g.ws.referee_experience_block,
      (game_g.ws.experience_block, game_g.ws.referee_experience_block))
check("G2 开局播报两条载入消息",
      any("已载入过往经验" in m.get("text", "") for m in game_g.log)
      and any("裁判侧已载入过往教训" in m.get("text", "") for m in game_g.log),
      [m.get("text", "") for m in game_g.log])
# _record_publish 计数
cid0 = ap_g.actors[0]
clue0 = next(iter(game_g.ws.clues))
ap_g._record_publish(cid0, clue0, False, "agent", "（决策不可用，默认藏着）")
check("G3 _record_publish 记公开决策不可用",
      ap_g._mistake_stats["publish_unavailable"] == 1, ap_g._mistake_stats)
# _record_experience 两边都写（用 run_ju5 存档构造的假终局）
saved = json.loads(Path("saves/f1a73866.json").read_text(encoding="utf-8"))
ws2 = memory_store.WorldState.from_dict(saved["world"])
goals = []
for line in open("run_ju5_transcript.jsonl", encoding="utf-8"):
    r = json.loads(line)
    if r.get("kind") == "goals":
        goals = (r.get("data") or {}).get("items") or []
        break
ws2.goal_results = goals
import re as _re
_chk = []
for _line in open("run_ju5_transcript.jsonl", encoding="utf-8"):
    _r = json.loads(_line)
    if _r.get("kind") == "check":
        _t = _re.sub(r"^【[^】]+·核对】", "", _r.get("text") or "")
        _chk.append({"speaker": (_r.get("data") or {}).get("speaker", ""),
                     "content": _t})
ws2.check_statements = _chk
_d, pp2 = _tmp_store("experience.json")
_d, rp2 = _tmp_store("referee_experience.json")
msgs_f = []
game_f = Game(ws2, out=msgs_f.append)
ap_f = autoplay.AutoPlay(game_f, rounds=3, script_id="ju", room_id="f1a73866",
                         experience_path=pp2, referee_experience_path=rp2,
                         whisper_stats_dir=_d)
ap_f._mistake_stats = {"fallback_votes": 2, "publish_unavailable": 0,
                       "route_hints_shown": 1}
ap_f._record_experience()
stored_p = exp.load_store(pp2)["entries"]
stored_r = rexp.load_store(rp2)["entries"]
check("G4 局后玩家侧写出教训（含投错票）",
      any(e["text"] == exp.MISTAKE_TEXTS["wrong_vote"] for e in stored_p),
      [e["text"][:20] for e in stored_p])
check("G5 局后裁判侧写出兜底教训（fallback_votes=2）",
      any(e["text"] == exp.MISTAKE_TEXTS["vote_fallback"]
          and e["evidence"].get("fallback_votes") == 2 for e in stored_r),
      stored_r)
check("G6 裁判侧条目无泄漏（无角色名/结论句）",
      all("角色04" not in e["text"]
          and not any(pat in e["text"] for pat in exp.CONCLUSION_PATTERNS)
          for e in stored_r), stored_r)
# _review_goals：judge 提示词含裁判块，且不进播报
game_h = new_game_from_db(db, "ju", out=lambda m: None)
game_h.ws.votes = {c: "liang_zhi" for c in list(game_h.ws.agents)[:1]}
game_h.ws.result = {}
game_h.ws.reveal()
game_h.ws.referee_experience_block = ("（之前对局里总结出的裁判教训）\n"
                                      "- JUDGE-MARKER-教训句。")
ap_h = autoplay.AutoPlay(game_h, rounds=3, delay=0, director=None)
captured = {}


class _Item:
    def __init__(self, cid, g, done, reason):
        self.character, self.goal, self.done, self.reason = cid, g, done, reason

    def model_dump(self):
        return {"character": self.character, "goal": self.goal,
                "done": self.done, "reason": self.reason}


async def _fake_goals(sys_prompt, user_text, **_kw):
    captured["user_text"] = user_text
    items = [_Item(cid, g, True, "模型：达成")
             for cid, c in game_h.ws.agents.items() for g in (c.get("goals") or [])]
    return type("G", (), {"items": items})()


import llm
_old = llm.do_goal_review
llm.do_goal_review = _fake_goals
try:
    asyncio.run(ap_h._review_goals())
finally:
    llm.do_goal_review = _old
check("G7 judge 提示词含裁判块",
      "JUDGE-MARKER-教训句" in captured.get("user_text", ""),
      captured.get("user_text", "")[-300:])
check("G8 裁判块不进任何播报记录",
      not any("JUDGE-MARKER" in (m.get("text", "") or "")
              for m in game_h.log), [m.get("text", "") for m in game_h.log])

# ---------- H. 回填脚本 ----------
before = rexp.load_store()["entries"]
entries_h, notes_h = gather_backfill_entries()
after = rexp.load_store()["entries"]
check("H1 回填 gather 产出 4 条",
      len(entries_h) == 4, [(r, e["text"][:12]) for r, e in entries_h])
keys_h = sorted(exp.MISTAKE_TEXTS and
                {k: v for k, v in exp.MISTAKE_TEXTS.items()
                 if v in [e["text"] for _r, e in entries_h]}.keys())
check("H2 回填条目正文全是固定模板（兜底/错发×2/决策不可用）",
      keys_h == ["publish_unavailable", "vote_fallback", "wrong_hint"],
      keys_h)
ev_h = {(r, e["text"]): e["evidence"] for r, e in entries_h}
check("H3 兜底票证据 5/6",
      any(e["evidence"].get("fallback_votes") == 5
          and e["evidence"].get("total_votes") == 6 for _r, e in entries_h),
      ev_h)
check("H4 错发提示证据 seq 对得上（340/407 与 288/332）",
      sorted(tuple(e["evidence"].get("seqs") or [])
             for _r, e in entries_h if "通用进出路线提示" in e["text"])
      == [(288, 332), (340, 407)], ev_h)
check("H5 c30 决策不可用证据对得上",
      any(e["evidence"].get("clue_ids") == ["c30"] for _r, e in entries_h),
      ev_h)
check("H6 gather 本身不写文件（真实库条数不变）",
      len(before) == len(after), (len(before), len(after)))
check("H7 回填条目过防泄漏检查（逐条用对应存档 guard）",
      all(exp.sanitize_entry(
          e, exp.build_guard(__import__("memory_store").WorldState.from_dict(
              json.loads(Path(f"saves/{room}.json").read_text(
                  encoding="utf-8"))["world"])))[0]
          for room, e in entries_h), "")

# ---------- I. 编译侧读 ----------
_d, rp3 = _tmp_store("referee_experience.json")
check("I1 空库编译教训返回 []", rexp.load_compile_lessons(rp3) == [], "")
ok_rec = rexp.record_compile_lesson(
    "编译时发现卡面重读不一致，要以第二遍为准，不要只信第一遍。",
    {"sheets": 2}, room="test", path=rp3)
check("I2 record_compile_lesson 写 clean 条目",
      ok_rec is True
      and rexp.load_compile_lessons(rp3) == [
          "编译时发现卡面重读不一致，要以第二遍为准，不要只信第一遍。"],
      rexp.load_compile_lessons(rp3))
check("I3 record_compile_lesson 拦结论句式",
      rexp.record_compile_lesson("真凶是角色04，先记下来。",
                                 {}, room="test", path=rp3) is False)

# ---------- J. 真实记录计数 ----------
saved_h = json.loads(Path("saves/4856d15b.json").read_text(encoding="utf-8"))
ws_h = memory_store.WorldState.from_dict(saved_h["world"])
s_h1 = exp.summary_from_transcript("run_heian_transcript.jsonl", ws_h,
                                   "sample-a", "4856d15b", vote_hint="none")
check("J1 heian run1：错发提示 2 次（seq 340/407）",
      s_h1["wrong_hint_count"] == 2 and s_h1["wrong_hint_seqs"] == [340, 407],
      (s_h1["wrong_hint_count"], s_h1["wrong_hint_seqs"]))
check("J2 heian run1：记录里无 fallback 字段（数为 0，靠回填补 5）",
      s_h1["fallback_votes"] == 0, s_h1["fallback_votes"])
check("J3 heian run1：私聊回复 48 次、称呼错位 21 次（启发式口径）",
      s_h1["whisper_replies"] == 48 and s_h1["whisper_mismatch"] == 21,
      (s_h1["whisper_replies"], s_h1["whisper_mismatch"]))
saved_h2 = json.loads(Path("saves/20399617.json").read_text(encoding="utf-8"))
ws_h2 = memory_store.WorldState.from_dict(saved_h2["world"])
s_h2 = exp.summary_from_transcript("run_heian2_transcript.jsonl", ws_h2,
                                   "sample-a", "20399617", vote_hint="none")
check("J4 heian run2：公开决策不可用 1 次、线索 c30",
      s_h2["publish_unavailable"] == 1
      and s_h2["publish_unavailable_clues"] == ["c30"],
      (s_h2["publish_unavailable"], s_h2["publish_unavailable_clues"]))
check("J5 heian run2：无错发提示",
      s_h2["wrong_hint_count"] == 0, s_h2["wrong_hint_count"])
check("J6 heian run2：兜底台词 1 次",
      s_h2["safe_lines"] == 1, s_h2["safe_lines"])
saved_c = json.loads(Path("saves/037611bb.json").read_text(encoding="utf-8"))
ws_c = memory_store.WorldState.from_dict(saved_c["world"])
s_c = exp.summary_from_transcript("run_canghai_transcript.jsonl", ws_c,
                                  "sample-b", "037611bb", vote_hint="none")
check("J7 canghai run1：错发提示 2 次（seq 288/332）",
      s_c["wrong_hint_count"] == 2 and s_c["wrong_hint_seqs"] == [288, 332],
      (s_c["wrong_hint_count"], s_c["wrong_hint_seqs"]))
saved_h4 = json.loads(Path("saves/f3810cd9.json").read_text(encoding="utf-8"))
ws_h4 = memory_store.WorldState.from_dict(saved_h4["world"])
s_h4 = exp.summary_from_transcript("run_heian4_transcript.jsonl", ws_h4,
                                   "sample-a", "f3810cd9", vote_hint="none")
check("J8 heian run4：提问 29 次、提问错位 5 次；回复 29 次、错位 0 次",
      s_h4["whisper_asks"] == 29 and s_h4["whisper_ask_mismatch"] == 5
      and s_h4["whisper_replies"] == 29 and s_h4["whisper_mismatch"] == 0,
      (s_h4["whisper_asks"], s_h4["whisper_ask_mismatch"],
       s_h4["whisper_replies"], s_h4["whisper_mismatch"]))

# 恢复真实 skill 文件：G4/G5 的 _record_experience 用临时库跑，但同步默认
# 写真实 skill 文件——跑完必须从真实库重新同步回来（json 是唯一真相源）。
exp.sync_skill_md()
rexp.sync_skill_md()

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
