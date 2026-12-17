"""own-place 守卫回归测试（离线，不联网）。

覆盖：
A. 纯函数：房间式（局）/人名式（沧海）/地点==角色 id（黑议会）三种映射的禁发；
   无可换手时只记日志、不阻塞；正常发放不受影响；derive_own_places 推导。
B. 运行时：run_phase 预处理换手且每人包数不变；_give_clue 最后一道防线
   （违规线索改放公共池 + warn）；random 模式跳过地点主人；
   断点续跑重进 run_phase 后仍无违规（待发步骤重算、已发不受影响）；
   重进幂等；没有 own_places 键的老剧本不禁发、不崩。
C. 真实剧本（复制库）：四剧本装配后 own_places 就位、开局直发 0 条；
   每轮守卫模拟 0 违规且包数不变；YAML==DB；沧海/黑议会/局 0 违规；
   示例剧本 C禁查表仍成立、own_places 为 {}。
"""
import asyncio
import contextlib
import copy
import io
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import memory_store
import referee_director as rdir
import script_db
import yaml
from main import new_game_from_db
from referee_director import (derive_own_places, enforce_own_place_ban,
                              is_own_place)

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


OWN_JU = {"liang_zhi": ["403房间", "荒地", "301房间"], "gu_dong": ["402房间"],
          "ji_chunyan": ["404房间"], "song_liaoran": ["总经理办公室"],
          "lu_yu": ["员工休息室"]}
OWN_CH = {"zhang_lan": ["角色05"], "luo_he": ["洛河"], "yu_ansheng": ["角色12"],
          "han_yulian": ["角色09"], "geng_shicheng": ["耿世诚"], "geng_yan": ["耿言"],
          "geng_caier": ["角色08"], "hu_ren": ["胡忍"]}


def _viol(assign, places, own):
    return {cid: t for cid, t in assign.items()
            if t not in ("all", "*") and is_own_place(places[cid], t, own)}


def _bags_clean(ws, own):
    """ws 背包里没有任何人拿到自己地点的线索。"""
    for role, bag in (ws.bags or {}).items():
        for cid in bag:
            place = (ws.clues.get(cid) or {}).get("place")
            if is_own_place(place, role, own):
                return False, (role, cid, place)
    return True, ""


# ---------- A. 纯函数 ----------
# A1 房间式（局）：c20 402->角色06、c29 403->角色04、c38 404->角色07、c57 休息室->路遇
_a_by = {2: [{"temp_id": t} for t in
             ["c09", "c20", "c21", "c29", "c38", "c57"]]}
_a_as = {"c09": "lu_yu", "c20": "gu_dong", "c21": "lu_yu",
         "c29": "liang_zhi", "c38": "ji_chunyan", "c57": "lu_yu"}
_a_pl = {"c09": "301房间", "c20": "402房间", "c21": "402房间",
         "c29": "403房间", "c38": "404房间", "c57": "员工休息室"}
_a_cnt = Counter(_a_as.values())
_a_moves = enforce_own_place_ban(_a_by, _a_as, _a_pl, own_places=OWN_JU)
check("A1 房间式：换手后无人分到自己房间的卡",
      not _viol(_a_as, _a_pl, OWN_JU), _a_as)
check("A2 房间式：只换 to，每人总数不变",
      Counter(_a_as.values()) == _a_cnt, dict(Counter(_a_as.values())))
check("A3 房间式：角色04禁荒地/301 也被换手",
      _a_as["c09"] != "liang_zhi", _a_as)
# A4 人名式（沧海）：c03 角色12->角色12、c09 角色05->角色05
_b_by = {1: [{"temp_id": t} for t in ["c02", "c03", "c09", "c14"]]}
_b_as = {"c02": "luo_he", "c03": "yu_ansheng", "c09": "zhang_lan", "c14": "geng_yan"}
_b_pl = {"c02": "胡忍", "c03": "角色12", "c09": "角色05", "c14": "耿言"}
_b_cnt = Counter(_b_as.values())
enforce_own_place_ban(_b_by, _b_as, _b_pl, own_places=OWN_CH)
check("A4 人名式：换手后无人分到自己名下的卡",
      not _viol(_b_as, _b_pl, OWN_CH), _b_as)
check("A5 人名式：只换 to，每人总数不变",
      Counter(_b_as.values()) == _b_cnt, dict(Counter(_b_as.values())))
# A6 地点==角色 id（黑议会）：显式映射与旧语义（own_places=None）都禁发
_c_by = {1: [{"temp_id": t} for t in ["t01", "t02", "t03"]]}
_c_as = {"t01": "角色23", "t02": "角色22", "t03": "角色21"}
_c_pl = {"t01": "角色23", "t02": "角色22", "t03": "角色21"}
_c_own = {r: [r] for r in ["角色23", "角色22", "角色21", "角色19", "角色01", "角色20"]}
enforce_own_place_ban(_c_by, _c_as, _c_pl, own_places=_c_own)
check("A6 地点==角色 id：显式映射换手后 0 违规",
      not _viol(_c_as, _c_pl, _c_own), _c_as)
_c_as2 = dict({"t01": "角色23", "t02": "角色22", "t03": "角色21"})
enforce_own_place_ban(_c_by, _c_as2, _c_pl)  # own_places=None：旧语义
check("A7 地点==角色 id：旧语义（own_places=None）同样禁发",
      not _viol(_c_as2, _c_pl, None), _c_as2)
# A8 正常发放不受影响
_d_as = {"t01": "a", "t02": "b"}
_d_pl = {"t01": "X", "t02": "Y"}
check("A8 无违规时 moves 为空、assign 不动",
      enforce_own_place_ban({1: [{"temp_id": "t01"}, {"temp_id": "t02"}]},
                            _d_as, _d_pl, own_places={"a": ["PA"], "b": ["PB"]}) == []
      and _d_as == {"t01": "a", "t02": "b"}, _d_as)
# A9 换无可换：只记日志、不阻塞、不丢卡
_e_as = {"t01": "a"}
_e_pl = {"t01": "PA"}
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    _e_moves = enforce_own_place_ban({1: [{"temp_id": "t01"}]}, _e_as, _e_pl,
                                     own_places={"a": ["PA"]})
check("A9 单人单卡无可换手：moves 为空、assign 不动、记了日志",
      _e_moves == [] and _e_as == {"t01": "a"}
      and "无可换手对象" in _buf.getvalue(), (_e_moves, _buf.getvalue()))
# A10 is_own_place 语义
check("A10 is_own_place：映射为准、空映射不禁、None 退化旧语义",
      is_own_place("403房间", "liang_zhi", OWN_JU)
      and not is_own_place("403房间", "gu_dong", OWN_JU)
      and not is_own_place("403房间", "liang_zhi", {})
      and is_own_place("角色23", "角色23", None)
      and not is_own_place(None, "a", OWN_JU))
# A11 derive_own_places
_der = derive_own_places({"yu_ansheng": {"name": "角色12"},
                          "角色23": {"name": "卢仕安"},
                          "liang_zhi": {"name": "角色04"}},
                         extra={"liang_zhi": ["403房间", "荒地", "301房间"]})
check("A11 推导：人名式含中文名、id 式含 role_id、显式逐人覆盖",
      _der["yu_ansheng"] == ["角色12", "yu_ansheng"]
      and _der["角色23"] == ["卢仕安", "角色23"]
      and _der["liang_zhi"] == ["403房间", "荒地", "301房间"], _der)


# ---------- B. 运行时（合成剧本，临时库） ----------
def _build_db(path, sid, players, clues, own_places, rounds=1):
    """players: [(rid, name)]；clues: [(cid, place, to, round)]。
    own_places=None 表示 meta 里根本没有该键（老剧本兼容）。"""
    db = script_db.ScriptDB(Path(path))
    meta = {"desc": "", "endings": {}, "phase_lines": {}, "rules": {},
            "mode": "auto", "vote_hint": "route"}
    if own_places is not None:
        meta["own_places"] = own_places
    db.upsert_script(sid, "test", meta=meta, status="confirmed",
                     rounds=rounds, player_count=len(players), killer_count=0)
    for rid, name in players:
        db.add_character(sid, rid, name=name, identity="civilian")
    for i, (cid, place, to, rnd) in enumerate(clues):
        db.add_clue(sid, cid, cid, content="x", batch=rnd, source=place,
                    visibility="private", holder_rule=to)
        db.add_step(sid, "give_clue", rnd, "search", 10 + i,
                    {"clue": cid, "to": to})
    return db


_tmp = tempfile.mkdtemp(prefix="mm_ownplace_")
_players = [("a", "阿甲"), ("b", "阿乙"), ("c", "阿丙")]
_own3 = {"a": ["PA"], "b": ["PB"], "c": ["PC"]}
_clues = [("c1", "PA", "a", 1), ("c2", "PB", "b", 1), ("c3", "PX", "c", 1),
          ("c4", "PX", "a", 1), ("c5", "PY", "b", 1), ("c6", "PZ", "c", 1)]
_db = _build_db(Path(_tmp) / "t.db", "op1", _players, _clues, _own3)


def _fresh_game(db, sid, msgs):
    return new_game_from_db(db, sid, out=msgs.append)


# B1 run_phase 预处理换手
_msgs = []
_g1 = _fresh_game(_db, "op1", _msgs)
_ref1 = rdir.RefereeDirector(_db, "op1", room_id="r1", game=_g1)
_res1 = asyncio.run(_ref1.run_phase(1, "search"))
check("B1 run_phase 执行了 6 条 give_clue",
      len(_res1["executed"]) == 6, _res1)
check("B2 run_phase 后 6 条线索全发放、无重复",
      sorted(_g1.ws.dm_released) == ["c1", "c2", "c3", "c4", "c5", "c6"],
      _g1.ws.dm_released)
_clean, _bad = _bags_clean(_g1.ws, _own3)
check("B3 run_phase 后背包 0 违规", _clean, _bad)
check("B4 run_phase 后每人包数不变（原计划 2/2/2）",
      {r: len(_g1.ws.bags.get(r, [])) for r in "abc"} == {"a": 2, "b": 2, "c": 2},
      {r: len(_g1.ws.bags.get(r, [])) for r in "abc"})
check("B5 run_phase 记了换手日志",
      any("own-place 换手" in (m.get("text") or "") for m in _msgs), _msgs)
# B6 _give_clue 最后一道防线：绕过预处理直接发违规线索
_msgs2 = []
_g2 = _fresh_game(_db, "op1", _msgs2)
_ref2 = rdir.RefereeDirector(_db, "op1", room_id="r2", game=_g2)
check("B6 最后一道防线：违规直发返回 True",
      _ref2._give_clue({"clue": "c1", "to": "a"}) is True)
check("B7 最后一道防线：违规线索改放公共池、不进主人背包",
      "c1" in _g2.ws.public_clues and "c1" not in _g2.ws.bags.get("a", []),
      (_g2.ws.public_clues, _g2.ws.bags))
check("B8 最后一道防线：记了 warn",
      any(m.get("kind") == "warn" and "自己的地点" in (m.get("text") or "")
          for m in _msgs2), _msgs2)
# B9 random 模式：随机挑人时跳过地点主人
_db_r = _build_db(Path(_tmp) / "r.db", "op2", [("a", "阿甲"), ("b", "阿乙")],
                  [("k1", "PA", "all", 1), ("k2", "PA", "all", 1),
                   ("k3", "PA", "all", 1), ("k4", "PA", "all", 1),
                   ("k5", "PA", "all", 1)], {"a": ["PA"], "b": ["PB"]})
_msgs3 = []
_g3 = _fresh_game(_db_r, "op2", _msgs3)
_ref3 = rdir.RefereeDirector(_db_r, "op2", room_id="r3", game=_g3,
                             settings={"clue_pool_mode": "random"})
for _cid in ["k1", "k2", "k3", "k4", "k5"]:
    _ref3._give_clue({"clue": _cid, "to": "all"})
check("B9 random 模式：地点主人的卡 5 次全发给另一人",
      _g3.ws.bags.get("a", []) == [] and sorted(_g3.ws.bags.get("b", [])) ==
      ["k1", "k2", "k3", "k4", "k5"], _g3.ws.bags)
# B10 断点续跑：第一步已按换手结果发完，剩余步骤重算仍无违规、不丢卡
_msgs4 = []
_g4 = _fresh_game(_db, "op1", _msgs4)
_ref4 = rdir.RefereeDirector(_db, "op1", room_id="r4", game=_g4)
_steps = _db.steps("op1", 1, "search")
_assign_full = {s["payload"]["clue"]: s["payload"]["to"] for s in _steps}
_places = {cid: place for cid, place, _, _ in _clues}
_by = {1: [{"temp_id": cid} for cid in _assign_full]}
_assign_swap = dict(_assign_full)
enforce_own_place_ban(_by, _assign_swap, _places, own_places=_own3)
_s0 = _steps[0]
_cid0 = _s0["payload"]["clue"]
_g4.ws.release_clue(_cid0, _assign_swap[_cid0])
_g4.ws.director_steps = [f"1:search:{_s0['id']}"]
_res4 = asyncio.run(_ref4.run_phase(1, "search"))
_pending = {cid: to for cid, to in _assign_full.items() if cid != _cid0}
_final_pending = {}
for _role, _bag in _g4.ws.bags.items():
    for _cid in _bag:
        if _cid != _cid0:
            _final_pending[_cid] = _role
_clean4, _bad4 = _bags_clean(_g4.ws, _own3)
check("B10 续跑：剩余步骤重算后背包 0 违规", _clean4, _bad4)
check("B11 续跑：6 条线索全发放、无重复",
      sorted(_g4.ws.dm_released) == ["c1", "c2", "c3", "c4", "c5", "c6"],
      _g4.ws.dm_released)
check("B12 续跑：待发步骤的持有人多重集不变（换手只在待发集内）",
      Counter(_final_pending.values()) == Counter(_pending.values()),
      (_final_pending, _pending))
# B13 重进幂等
_res4b = asyncio.run(_ref4.run_phase(1, "search"))
check("B13 重进已跑完的阶段：executed 为空、无重复发放",
      _res4b["executed"] == [] and sorted(_g4.ws.dm_released) ==
      ["c1", "c2", "c3", "c4", "c5", "c6"], _res4b)
# B14 没有 own_places 键：不禁发、不崩（老剧本兼容）
_db_old = _build_db(Path(_tmp) / "old.db", "op3", _players, _clues, None)
_msgs5 = []
_g5 = _fresh_game(_db_old, "op3", _msgs5)
_ref5 = rdir.RefereeDirector(_db_old, "op3", room_id="r5", game=_g5)
_res5 = asyncio.run(_ref5.run_phase(1, "search"))
check("B14 无 own_places 键：按原计划发放、不崩",
      "c1" in _g5.ws.bags.get("a", []) and "c2" in _g5.ws.bags.get("b", []),
      _g5.ws.bags)
check("B15 无 own_places 键：不记换手日志",
      not any("own-place" in (m.get("text") or "") for m in _msgs5), _msgs5)


# ---------- C. 真实剧本（复制库，不动原库） ----------
_tmp2 = tempfile.mkdtemp(prefix="mm_ownplace_real_")
_dbpath = Path(_tmp2) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
_rdb = script_db.ScriptDB(_dbpath)
_EXPECT_OWN = {"ju": OWN_JU, "sample-b": OWN_CH,
               "sample-a": {r: [r] for r in
                               ["角色19", "角色01", "角色22", "角色21", "角色23", "角色20"]},
               "sample-c": {}}
_YAML = {"ju": "ju.yaml", "sample-b": "sample-b.yaml",
         "sample-c": "xiaoshi_shiti.yaml"}
for _sid, _exp in _EXPECT_OWN.items():
    _ws = memory_store.WorldState()
    _rep = rdir.load_worldstate(_rdb, _sid, _ws)
    check(f"C1 {_sid} 装配成功", _rep.get("ok"), _rep)
    check(f"C2 {_sid} 开局直发 0 条（无 holder 线索）",
          _rep.get("assigned") == 0, _rep.get("assigned"))
    check(f"C3 {_sid} ws.script_meta own_places 就位",
          (_ws.script_meta or {}).get("own_places") == _exp,
          (_ws.script_meta or {}).get("own_places"))
    _msgs_c = []
    _game_c = new_game_from_db(_rdb, _sid, out=_msgs_c.append)
    _ref_c = rdir.RefereeDirector(_rdb, _sid, room_id="rc", game=_game_c)
    _clues_c = {c["id"]: c for c in _rdb.clues(_sid)}
    _fp_c = {cid: c["source"] for cid, c in _clues_c.items()}
    _all_ok = True
    for _rnd in sorted({s["round"] for s in _rdb.steps(_sid, phase="search")}):
        _sts = [s for s in _rdb.steps(_sid, round=_rnd, phase="search")
                if s["action_type"] == "give_clue"]
        _orig = {s["payload"]["clue"]: s["payload"]["to"] for s in _sts
                 if s["payload"]["to"] not in ("all", "*")}
        _copies = copy.deepcopy(_sts)
        _moves = _ref_c._swap_own_place_steps(_copies)
        _new = {s["payload"]["clue"]: s["payload"]["to"] for s in _copies
                if s["payload"]["to"] not in ("all", "*")}
        if _viol(_new, _fp_c, _exp) or Counter(_new.values()) != Counter(_orig.values()):
            _all_ok = False
    check(f"C4 {_sid} 每轮守卫模拟 0 违规、包数不变", _all_ok)
    check(f"C5 {_sid} 守卫在已修数据上是 no-op（moves 为空）",
          not any("own-place" in (m.get("text") or "") for m in _msgs_c), _msgs_c)
    if _sid in _YAML:
        _y = yaml.safe_load((Path(__file__).parent / _YAML[_sid]).read_text(
            encoding="utf-8"))
        _y_to = {cid: (c.get("dm") or {}).get("to")
                 for cid, c in _y["clues"].items()}
        _db_to = {s["payload"]["clue"]: s["payload"]["to"]
                  for s in _rdb.steps(_sid, phase="search")
                  if s["action_type"] == "give_clue"}
        check(f"C6 {_sid} YAML dm.to == 库 dm_steps",
              all(_y_to[cid] == _db_to[cid] for cid in _db_to), "")
        check(f"C7 {_sid} YAML meta own_places == 库",
              (_y.get("meta") or {}).get("own_places") == _exp, "")
        check(f"C8 {_sid} YAML 0 违规", not _viol(_y_to, _fp_c, _exp),
              _viol(_y_to, _fp_c, _exp))
    else:
        check("C6 sample-a 无顶层 YAML（只查库）",
              not (Path(__file__).parent / "sample-a.yaml").exists(), "")
# C9 示例剧本 C：线索级禁查表仍成立
_hr_xs = {c["id"]: c["holder_rule"] for c in _rdb.clues("sample-c")}
_ban_xs = {"c06": "lei_yin", "c14": "zheng_ze", "c20": "zheng_ze",
           "c10": "you_wei_men", "c18": "you_wei_men", "c08": "zhi_hu",
           "c09": "zhi_hu", "c16": "fang_ren", "c22": "fang_ren"}
check("C9 xiaoshi 禁查表仍成立（9 条禁查无人违规）",
      all(_hr_xs[cid] != p for cid, p in _ban_xs.items()), _hr_xs)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
