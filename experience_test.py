"""跨局经验 skill 回归测试（离线，不联网）。

验证：
A. 真实记录提炼（run_ju5 存档 + 记录文件）：摘要字段与官方记录一致；
   提炼结果不含凶手名/结论句/私有线索内容；预期的规则都触发。
B. 防泄漏检查：含凶手名、私有线索正文片段、结论句式的条目一律丢弃；
   干净条目通过；store_entries 带 guard 时丢坏留好。
C. 注入只取本剧本 + 通用，不取别的剧本的；最多 5 条；空库不注入。
D. 条数上限生效（每剧本 30、通用 20）。
E. 角色上下文：ws.experience_block 有内容时 _context 出现【过往经验】块；
   为空时不出现。
F. AutoPlay 钩子：_load_experience 读入、_record_experience 写出（用 run_ju5
   存档构造的假终局）；_structured_check 同时记录 check_statements。
G. 陷阱规则只点名已公开的物证（私有物证再显眼也不点名）。
H. 关键公开线索没人引用才出条目；被提到过的不出。
"""
import asyncio
import json
import multiprocessing
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import agents
import autoplay
import experience as exp
import memory_store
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


def _tmp_store():
    d = Path(tempfile.mkdtemp(prefix="mm_exp_"))
    return d, d / "experience.json"


def _fake_entry(sid, text, kind="method"):
    return {"script_id": sid, "room": "t", "ts": "2026-11-20 00:00:00",
            "kind": kind, "text": text, "evidence": {}}


def _synth_summary(**kw):
    """extract_experience 需要的摘要（合成数据）。"""
    base = {
        "script_id": "ju", "room": "synth", "ending_key": "miss_killer",
        "votes": {}, "killer_ids": ["liang_zhi"], "killer_votes": 0,
        "total_votes": 5, "vote_counts": [3, 2], "has_majority": True,
        "public_clue_ids": [], "public_clue_count": 0,
        "chat_texts": [], "speech_texts": [], "speech_speakers": [],
        "check_texts": [], "goal_items": [], "clue_map": {},
        "agent_names": {},
    }
    base.update(kw)
    return base


def _clue(name, desc, public, round_no=None):
    return {"name": name, "desc": desc, "vis": "public" if public else "private",
            "round": round_no, "public": public}


# ---------- A. 真实记录提炼 ----------
saved = json.loads(Path("saves/f1a73866.json").read_text(encoding="utf-8"))
ws = memory_store.WorldState.from_dict(saved["world"])
goals = []
for line in open("run_ju5_transcript.jsonl", encoding="utf-8"):
    r = json.loads(line)
    if r.get("kind") == "goals":
        goals = (r.get("data") or {}).get("items") or []
        break
summary = exp.summary_from_transcript("run_ju5_transcript.jsonl", ws, "ju", "f1a73866")
guard = exp.build_guard(ws)

check("A1 摘要结局=miss_killer", summary["ending_key"] == "miss_killer",
      summary["ending_key"])
check("A2 摘要凶手得票2/5", summary["killer_votes"] == 2
      and summary["total_votes"] == 5, (summary["killer_votes"], summary["total_votes"]))
check("A3 摘要有多数票", summary["has_majority"] is True, summary["has_majority"])
check("A4 摘要公开线索50条", summary["public_clue_count"] == 50,
      summary["public_clue_count"])
check("A5 摘要自由发言42条", len(summary["speech_texts"]) == 42,
      len(summary["speech_texts"]))
check("A6 摘要核发表态15条", len(summary["check_texts"]) == 15,
      len(summary["check_texts"]))

entries = exp.extract_experience(summary)
texts = [e["text"] for e in entries]
check("A7 run_ju5 提炼出6条", len(entries) == 6,
      [f"{e['script_id']}/{e['kind']}" for e in entries])
check("A8 触发投票前对路线和时间",
      any("投票前先把路线和时间对一遍" in t for t in texts), texts)
check("A9 触发路线沉默",
      any("之前对局里，自由发言中路线几乎没被讨论" in t for t in texts), texts)
check("A10 触发毒物沉默",
      any("之前对局里，自由发言中死因和毒物几乎没被讨论" in t for t in texts), texts)
traps = [e for e in entries if e["kind"] == "trap"]
check("A11 触发显眼物证陷阱且点名斧子/雨衣",
      len(traps) == 1 and "斧子" in traps[0]["text"] and "雨衣" in traps[0]["text"],
      [t["text"] for t in traps])
unm = sorted(e["evidence"].get("clue_id") for e in entries if e["kind"] == "evidence")
check("A12 未引用线索只取c43+c19（轮次晚优先，最多2条）",
      unm == ["c19", "c43"], unm)
check("A13 无人投错票规则不触发（发现真凶目标全达成）",
      not any("把票投给了不是真凶" in t for t in texts), texts)
check("A14 票数分散规则不触发（有多数票）",
      not any("票数分散" in t for t in texts), texts)
for e in entries:
    blob = e["text"] + json.dumps(e["evidence"], ensure_ascii=False)
    check(f"A15-{e.get('id', '?')} 无凶手名/结论/私有内容",
          "角色04" not in blob and "角色03" not in blob
          and "抽屉里有一些用途不明的白色粉末" not in blob
          and "床下有一件酒店制式雨衣" not in blob
          and not any(p in e["text"] for p in exp.CONCLUSION_PATTERNS), blob[:80])
    ok2, _why = exp.sanitize_entry(e, guard)
    check(f"A16-{e.get('id', '?')} 防泄漏检查通过", ok2, _why)

# ---------- B. 防泄漏检查（对抗） ----------
bad_name = _fake_entry("ju", "角色04是凶手，投他")
bad_priv = _fake_entry("ju", "抽屉里有一些用途不明的白色粉末是关键")
bad_conc = _fake_entry("ju", "真凶是角色06，先投他")
bad_conc2 = _fake_entry("ju", "投票前先想想谁是凶手")
good = _fake_entry("general", "投票前先把路线和时间对一遍再投。")
check("B1 含凶手名丢弃", exp.sanitize_entry(bad_name, guard)[0] is False,
      exp.sanitize_entry(bad_name, guard))
check("B2 含私有线索正文丢弃", exp.sanitize_entry(bad_priv, guard)[0] is False,
      exp.sanitize_entry(bad_priv, guard))
check("B3 含结论句式丢弃", exp.sanitize_entry(bad_conc, guard)[0] is False,
      exp.sanitize_entry(bad_conc, guard))
check("B4 含“谁是凶手”丢弃", exp.sanitize_entry(bad_conc2, guard)[0] is False,
      exp.sanitize_entry(bad_conc2, guard))
check("B5 干净条目通过", exp.sanitize_entry(good, guard)[0] is True,
      exp.sanitize_entry(good, guard))
_d, p = _tmp_store()
added, dropped = exp.store_entries([good, bad_name, bad_priv, bad_conc], p, guard)
check("B6 store带guard丢坏留好（加1丢3）", (added, dropped) == (1, 3),
      (added, dropped))

# ---------- C. 注入范围 ----------
_d, p = _tmp_store()
seed = ([_fake_entry("ju", f"本剧本经验{i}") for i in range(3)]
        + [_fake_entry("general", f"通用经验{i}") for i in range(3)]
        + [_fake_entry("sample-c", f"别的剧本经验{i}") for i in range(3)])
exp.store_entries(seed, p)
got = exp.load_entries("ju", p)
check("C1 只取本剧本+通用，不取别的剧本",
      len(got) == 5 and all(e["script_id"] in ("ju", "general") for e in got)
      and not any(e["script_id"] == "sample-c" for e in got),
      [e["script_id"] for e in got])
check("C2 本剧本优先排前面",
      [e["script_id"] for e in got[:3]] == ["ju", "ju", "ju"],
      [e["script_id"] for e in got])
block = exp.load_experience_block("ju", p)
check("C3 经验块最多5条", block.count("\n- ") == 5, block)
check("C4 经验块含本剧本与通用条目",
      "本剧本经验" in block and "通用经验" in block, block)
_d, p = _tmp_store()
check("C5 空库不注入", exp.load_experience_block("ju", p) == "", "")
check("C6 无script_id不注入", exp.load_experience_block("", p) == "", "")

# ---------- D. 条数上限 ----------
_d, p = _tmp_store()
exp.store_entries([_fake_entry("ju", f"条{i}") for i in range(35)], p)
kept = exp.load_store(p)["entries"]
check("D1 每剧本最多30条", sum(1 for e in kept if e["script_id"] == "ju") == 30,
      len(kept))
check("D2 超上限删最旧的（留后30条）",
      kept[-1]["text"] == "条34" and kept[0]["text"] == "条5",
      (kept[0]["text"], kept[-1]["text"]))
exp.store_entries([_fake_entry("general", f"通{i}") for i in range(25)], p)
kept = exp.load_store(p)["entries"]
check("D3 通用最多20条", sum(1 for e in kept if e["script_id"] == "general") == 20,
      len(kept))

# ---------- E. 角色上下文 ----------
_tmp = tempfile.mkdtemp(prefix="mm_exp_ctx_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)
msgs = []
game = new_game_from_db(db, "ju", out=msgs.append)
agent = game.agent("gu_dong")
game.ws.experience_block = ("（之前对局里总结出的方法，只讲怎么做，不含本局信息）\n"
                            "- 投票前先把路线和时间对一遍再投。")
ctx = agent._context()
check("E1 上下文含【过往经验】块",
      "【过往经验】" in ctx and "投票前先把路线和时间对一遍再投" in ctx,
      ctx[-300:])
game.ws.experience_block = ""
ctx2 = agent._context()
check("E2 空经验块时不显示", "【过往经验】" not in ctx2, ctx2[-200:])

# ---------- F. AutoPlay 钩子 ----------
_d, p = _tmp_store()
ws2 = memory_store.WorldState.from_dict(saved["world"])
ws2.goal_results = goals
# 旧存档没有 check_statements：按记录文件补齐（与线上 _structured_check 记的一致）；
# 否则核发表态会被当成自由发言，路线沉默/陷阱规则触发不了。
import re as _re
_chk = []
for _line in open("run_ju5_transcript.jsonl", encoding="utf-8"):
    _r = json.loads(_line)
    if _r.get("kind") == "check":
        _t = _re.sub(r"^【[^】]+·核对】", "", _r.get("text") or "")
        _chk.append({"speaker": (_r.get("data") or {}).get("speaker", ""),
                     "content": _t})
ws2.check_statements = _chk
check("F0 补齐核对后自由发言42条",
      len(exp.summary_from_ws(ws2, "ju", "f1a73866")["speech_texts"]) == 42,
      len(exp.summary_from_ws(ws2, "ju", "f1a73866")["speech_texts"]))
msgs_f = []
game_f = Game(ws2, out=msgs_f.append)
# 裁判侧也要走临时库：_record_experience 两边都写，不给它临时路径
# 就会把测试提炼写进真实 referee_experience.json。
_d, rp_f = _tmp_store()
rp_f = _d / "referee_experience.json"
ap = autoplay.AutoPlay(game_f, rounds=3, script_id="ju", room_id="f1a73866",
                       experience_path=p, referee_experience_path=rp_f,
                       whisper_stats_dir=_d)
ap._record_experience()
stored = exp.load_store(p)["entries"]
# 提炼现为 6 条方法 + 3 条教训（投错票/路线沉默/毒物沉默，见 mistake_experience_test）；
# 教训与方法同进玩家库；但毒物沉默的方法版（规则 6）与教训版（M4）核心句
# 相同，写路径按 core 键去重合并为 1 条（后写的教训版留下），所以是 8 条。
check("F1 局后自动提炼并写入（6方法+3教训，毒物方法/教训同core合并=8条）",
      len(stored) == 8
      and sum(1 for e in stored if e["kind"] == "mistake") == 3
      and any(e["text"] == exp.MISTAKE_TEXTS["poison_silence"] for e in stored)
      and not any("之前对局里，自由发言中死因和毒物几乎没被讨论" in e["text"]
                  for e in stored),
      [f"{e['script_id']}/{e['kind']}" for e in stored])
bad_stored = [e for e in stored
              if "角色04" in e["text"] + json.dumps(e["evidence"], ensure_ascii=False)]
check("F2 写入的条目无泄漏", not bad_stored, bad_stored)
game_f2 = Game(memory_store.WorldState.from_dict(saved["world"]),
               out=lambda m: None)
ap2 = autoplay.AutoPlay(game_f2, rounds=3, script_id="ju", room_id="new-room",
                        experience_path=p)
ap2._load_experience()
# 块仍为 5 条（本剧本 3 条 + 最新通用 2 条）；最新通用 2 条现为教训
#（route/poison 沉默教训），块里标【教训】；方法版路线沉默条目被顶出前 5。
check("F3 开局读入经验块（5条：本剧本3条+最新通用2条教训）",
      "【过往经验】" not in game_f2.ws.experience_block
      and game_f2.ws.experience_block.count("\n- ") == 5
      and "【教训】上局自由发言里死因和毒物几乎没人提" in game_f2.ws.experience_block,
      game_f2.ws.experience_block[:200])
check("F4 读入后【过往经验】进上下文",
      "【过往经验】" in game_f2.agent("gu_dong")._context(),
      game_f2.agent("gu_dong")._context()[-300:])


class FakeAgent:
    def __init__(self, text):
        self.text = text

    async def structured_check(self):
        return self.text


msgs_c = []
game_c = new_game_from_db(db, "ju", out=msgs_c.append)
ap_c = autoplay.AutoPlay(game_c, rounds=3, delay=0, director=None,
                         round_time_limit=0)
game_c.ws.round = 1
for c in ap_c.actors:
    game_c.agents[c] = FakeAgent(f"路线：{c}版路线。\n死因：{c}版死因。\n时间：{c}版时间。")
asyncio.run(ap_c._structured_check())
check("F5 核对同时记入check_statements（5条）",
      len(game_c.ws.check_statements) == 5
      and all(f"{c}版路线" in s["content"] for c, s in zip(ap_c.actors, game_c.ws.check_statements)),
      game_c.ws.check_statements)
check("F6 check_statements与公开对话一一对应",
      len(game_c.ws.global_chat_history) == 5, game_c.ws.global_chat_history)

# ---------- G. 陷阱只点名已公开的物证 ----------
clue_map_g = {
    "c53": _clue("总经理办公室(7)", "柜子里有一个面具，是一个少年的脸", False, 3),
    "c30": _clue("403房间(5)", "床下还有一把斧子，斧刃也沾满了鲜血。", True, 2),
}
speech_g = " ".join(["面具很可疑"] * 12)
s_g = _synth_summary(speech_texts=[speech_g], speech_speakers=["角色06"] * 12,
                     public_clue_ids=["c30"], public_clue_count=1,
                     clue_map=clue_map_g)
ents_g = exp.extract_experience(s_g)
check("G1 私有物证（面具）再显眼也不点名",
      not any("面具" in e["text"] for e in ents_g), [e["text"] for e in ents_g])
speech_g2 = " ".join(["斧子是关键"] * 12)
s_g2 = _synth_summary(speech_texts=[speech_g2], speech_speakers=["角色06"] * 12,
                      public_clue_ids=["c30"], public_clue_count=1,
                      clue_map=clue_map_g)
ents_g2 = exp.extract_experience(s_g2)
check("G2 已公开物证（斧子）可点名",
      any(e["kind"] == "trap" and "斧子" in e["text"] for e in ents_g2),
      [e["text"] for e in ents_g2])

# ---------- H. 关键线索引用判定 ----------
clue_map_h = {"c64": _clue("室外消防楼梯（公共线索）", "室外有一架消防楼梯", True, 1)}
s_h1 = _synth_summary(speech_texts=["大家聊聊动机吧"], speech_speakers=["角色06"],
                      public_clue_ids=["c64"], public_clue_count=1,
                      clue_map=clue_map_h)
ents_h1 = exp.extract_experience(s_h1)
check("H1 没人引用时出条目",
      any(e["evidence"].get("clue_id") == "c64" for e in ents_h1),
      [e["text"] for e in ents_h1])
s_h2 = _synth_summary(speech_texts=["消防楼梯那边有痕迹"], speech_speakers=["角色06"],
                      public_clue_ids=["c64"], public_clue_count=1,
                      clue_map=clue_map_h)
ents_h2 = exp.extract_experience(s_h2)
check("H2 被提到过时不出条目",
      not any(e["evidence"].get("clue_id") == "c64" for e in ents_h2),
      [e["text"] for e in ents_h2])

# ---------- I. 去重（同一课再犯不重复写、块里不重复显示） ----------
_d, p = _tmp_store()
e_dup1 = _fake_entry("general", "投票前先把路线和时间对一遍再投。")
e_dup1["room"] = "room-A"
e_dup2 = _fake_entry("general", "投票前先把路线和时间对一遍再投。")
e_dup2["room"] = "room-B"
exp.store_entries([e_dup1], p)
exp.store_entries([e_dup2], p)
kept = exp.load_store(p)["entries"]
check("I1 同文再写只留一条（刷新为新房间）",
      len(kept) == 1 and kept[0]["room"] == "room-B", kept)
# 旧库里已有的重复（绕开 store_entries 直接写文件），读入时去重
legacy = {"version": 1, "entries": [
    {"id": "E000001", "script_id": "ju", "room": "old", "ts": "2026-11-20 00:00:00",
     "kind": "evidence", "text": "公开线索「401房间」已经公布，但本局公聊里没人引用它；先把它拿出来核对，再往下讨论。",
     "evidence": {"clue_id": "c19"}},
    {"id": "E000002", "script_id": "ju", "room": "new", "ts": "2026-11-20 01:00:00",
     "kind": "evidence", "text": "公开线索「401房间」已经公布，但本局公聊里没人引用它；先把它拿出来核对，再往下讨论。",
     "evidence": {"clue_id": "c19"}},
    {"id": "E000003", "script_id": "general", "room": "new", "ts": "2026-11-20 01:00:00",
     "kind": "method", "text": "投票前先把路线和时间对一遍再投。", "evidence": {}},
]}
Path(p).write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
got = exp.load_entries("ju", p)
check("I2 旧库重复读入时去重（取最新一次）",
      len(got) == 2 and len({e["text"] for e in got}) == 2
      and got[0]["room"] == "new", got)

# ---------- J. 近似去重（core 键）与并发写锁 ----------
def _conc_store_worker(path_s, i):
    """并发测试的写进程：往同一临时库写一条互不相同的条目。"""
    exp.store_entries([{"script_id": "general", "room": f"conc-{i}",
                        "ts": "2026-11-22 00:00:00", "kind": "method",
                        "text": f"并发写入条目{i}：第{i}条并发经验。",
                        "evidence": {}}], Path(path_s))


_T53 = "上一局有人把票投给了不是真凶的人：投票前先把每个人的不在场证明和关键时间点逐一核对，不要只凭印象投。"
_T54 = "上局多数票没投中真凶——投票前先把每个人的不在场证明和关键时间点逐一核对，不要只凭印象投。"
check("J1 _dedup_key：E000053/E000054 两段文本核心句相同",
      exp._dedup_key(_T53) == exp._dedup_key(_T54) != "", _T53[:20])
check("J2 _dedup_key：无分隔符时用全文，不同建议键不同",
      exp._dedup_key("投票前先把路线和时间对一遍再投。") == "投票前先把路线和时间对一遍再投"
      and exp._dedup_key("投票前先把路线和时间对一遍再投。")
      != exp._dedup_key("票数分散时先集中讨论得票最高的两个人。"), "")
_d, p = _tmp_store()
exp.store_entries([_fake_entry("general", _T53)], p)
exp.store_entries([_fake_entry("general", _T54)], p)
kept = exp.load_store(p)["entries"]
check("J3 近似重复先后写入只留一条（留后写的教训版）",
      len(kept) == 1 and kept[0]["text"].startswith("上局多数票没投中真凶"), kept)
# 旧库里已有的近似重复（绕开 store_entries 直接写文件），下次写入时折叠
legacy = {"version": 1, "entries": [
    {"id": "E000053", "script_id": "general", "room": "r1",
     "ts": "2026-11-21 00:00:00", "kind": "method", "text": _T53, "evidence": {}},
    {"id": "E000054", "script_id": "general", "room": "r2",
     "ts": "2026-11-21 01:00:00", "kind": "mistake", "text": _T54, "evidence": {}},
]}
Path(p).write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
exp.store_entries([_fake_entry("general", "一条无关的新经验。")], p)
kept = exp.load_store(p)["entries"]
check("J4 旧库近似重复在下次写入时折叠为一条（留最新 E000054）",
      len(kept) == 2 and kept[0]["id"] == "E000054"
      and kept[0]["text"].startswith("上局多数票没投中真凶"), kept)
# 8 个进程同时往同一临时库各写一条不同条目（无锁时会丢条目、断号）
_d, p = _tmp_store()
_ctx = multiprocessing.get_context("fork")
_procs = [_ctx.Process(target=_conc_store_worker, args=(str(p), i)) for i in range(8)]
for _pr in _procs:
    _pr.start()
for _pr in _procs:
    _pr.join(60)
kept = exp.load_store(p)["entries"]
_ids = sorted(e["id"] for e in kept)
check("J5 8进程并发写：8条全在", len(kept) == 8, kept)
check("J6 8进程并发写：ID连续无断号（E000001–E000008）",
      _ids == [f"E{i:06d}" for i in range(1, 9)], _ids)
check("J7 8进程并发写：8条内容各不相同",
      len({e["text"] for e in kept}) == 8, [e["text"] for e in kept])
check("J8 8进程并发写：无进程异常退出",
      all(_pr.exitcode == 0 for _pr in _procs),
      [_pr.exitcode for _pr in _procs])
check("J9 写库后锁文件存在（<path>.lock）",
      Path(str(p) + ".lock").exists(), "")
# 核心句不同的两条同批写入都保留（去重没扩大成误杀）
_d, p = _tmp_store()
exp.store_entries([_fake_entry("general", "投票前先把路线和时间对一遍再投。"),
                   _fake_entry("general", "票数分散时先集中讨论得票最高的两个人。")], p)
check("J10 核心句不同的两条都保留",
      len(exp.load_store(p)["entries"]) == 2, "")
# J11：E000057/E000058 形——一句无分隔符（全文作键），一句把同一句放“——”后：
# 键不等但短者是长者的子串，_same_advice 应判同一建议，下次写入折叠为一条。
_T57 = "票数分散、没有多数票时，先集中讨论得票最高的两个人，把他俩的路线和时间对清楚，再投票。"
_T58 = "上局票数分散、没有多数票——先集中讨论得票最高的两个人，把他俩的路线和时间对清楚，再投票。"
check("J11 无分隔符句与“——”后同句判同一建议",
      exp._same_advice(exp._dedup_key(_T57), exp._dedup_key(_T58)) is True, "")
check("J12 不同建议不判同一（短者 <12 字或非子串）",
      exp._same_advice(exp._dedup_key("投票前先把路线和时间对一遍再投。"),
                       exp._dedup_key("先集中讨论得票最高的两个人。")) is False, "")
_d, p = _tmp_store()
Path(p).write_text(json.dumps({"version": 1, "entries": [
    {"id": "E000057", "script_id": "general", "room": "r1",
     "ts": "2026-11-21 20:00:00", "kind": "method", "text": _T57, "evidence": {}},
    {"id": "E000058", "script_id": "general", "room": "r1",
     "ts": "2026-11-21 21:00:00", "kind": "method", "text": _T58, "evidence": {}},
]}, ensure_ascii=False, indent=2), encoding="utf-8")
exp.store_entries([_fake_entry("general", "一条无关的新经验。")], p)
kept = exp.load_store(p)["entries"]
check("J13 E57/E58 形近似重复在下次写入时折叠为一条（留最新 E000058）",
      len(kept) == 2 and kept[0]["id"] == "E000058"
      and kept[0]["text"] == _T58, kept)

# ---------- I. 加权票统计（警察 2 票）+ 卧底字段 ----------
_tmpw = tempfile.mkdtemp(prefix="mm_exp_w_")
_dbpathw = Path(_tmpw) / "scripts.db"
shutil.copyfile("scripts.db", _dbpathw)
dbw = script_db.ScriptDB(_dbpathw)
gw = new_game_from_db(dbw, "ju", out=lambda m: None)
wsw = gw.ws
wsw.vote_weights = {"gu_dong": 2}
wsw.ballots = {
    "liang_zhi": {"gu_dong": True, "lu_yu": True, "ji_chunyan": False,
                  "song_liaoran": False},
    "gu_dong": {"liang_zhi": True, "lu_yu": False, "ji_chunyan": False,
                "song_liaoran": True},
}
wsw.votes = {"gu_dong": "liang_zhi", "lu_yu": "liang_zhi",
             "liang_zhi": "gu_dong", "song_liaoran": "gu_dong"}
wsw.nominees = ["liang_zhi", "gu_dong"]
wsw.vote_targets = ["liang_zhi"]
wsw.result = wsw.reveal()
sumw = exp.summary_from_ws(wsw, "ju", "wtest")
# killer_votes：投给真凶的加权 yes 票 = gu_dong 2 + lu_yu 1 = 3；
# total_votes：加权 yes 票总数 = 3 + 2 = 5（人头则是 2 与 4）
check("I1 summary killer_votes 按加权（3）",
      sumw["killer_votes"] == 3, sumw["killer_votes"])
check("I2 summary total_votes 按加权（5）",
      sumw["total_votes"] == 5, sumw["total_votes"])
check("I3 summary vote_counts 按加权",
      sumw["vote_counts"] == [3, 2], sumw["vote_counts"])
check("I4 无卧底票时 undercover 字段为空",
      sumw.get("undercover") is None and sumw.get("undercover_caught") is False
      and sumw.get("undercover_counts") == {}, sumw.get("undercover_counts"))

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
