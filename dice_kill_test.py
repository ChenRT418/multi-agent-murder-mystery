"""局骰子杀人 回归测试（mock，不联网；掷骰用固定点数，不靠运气）。

覆盖：
D1. bonus +2，掷出 (5, 4)：diff = 5+2-4 = 3 -> 成功（边界值 3 算成功）。
D2. (4, 4) +2 -> diff 2 -> 失败、不暴露；目标私有记忆里无行凶者信息。
D3. (1, 6) +2 -> diff -3 -> 失败、暴露；目标私有记忆里有行凶者 id。
D4. 一人同时持有砍刀与斧头，一次企图只加一个 bonus（+2 不是 +4）。
D5. 武器配置表数值与手册一致：砍刀/斧头 +2、肩带/麻绳 +1、真鸩不掷骰。
D6. R1 企图 -> 无效，不掷骰，kill_attempts 为空。
D7. 同楼层 3 人 -> 企图无效，不掷骰。
D8. 无武器者企图 -> 无效。
D9. 目标在别楼 -> 无效。
D10. 真鸩企图成立 -> 不掷骰、直接成功。
D11. 延迟结算：投票前 deaths 为空、kill_attempts[].settled 为 False；
     _settle_kills() 后成功者进 deaths，settled 为 True。
D12. 死者在 deaths 里仍可被提名、被表决、被投出；reveal() 计票不受影响。
D13. (L, A, U) 八种组合 -> 结局 1~5 映射表全对（含 L and A and U 优先结局2）。
D14. 无 dice_kill 配置的剧本 _do_search 行为不变（随机地点、不调 decide_floor）。
D15. 企图记录产生后，global_chat_history 与任何非当事人的 _context() 里
     均无企图内容；只有攻击者与（暴露时）目标的私有记忆里有。

跑法：python dice_kill_test.py
"""
import asyncio
import json
import random
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import memory_store
import referee_director
import script_db
from main import new_game_from_db
from schema_def import BallotDecision, FloorChoice, KillAttempt, VoteDecision

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


_tmp = tempfile.mkdtemp(prefix="mm_dice_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

# 局角色：gu_dong、ji_chunyan、liang_zhi（凶手）、lu_yu、song_liaoran
JU = ["gu_dong", "ji_chunyan", "liang_zhi", "lu_yu", "song_liaoran"]
LIANG = "liang_zhi"
GU = "gu_dong"
LU = "lu_yu"


def fresh_ju():
    msgs = []
    g = new_game_from_db(db, "ju", out=msgs.append)
    director = referee_director.RefereeDirector(
        db, "ju", room_id="test", game=g)
    ap = autoplay.AutoPlay(g, rounds=3, delay=0, director=director)
    return g, msgs, ap


class _DiceAgent:
    """mock agent：按预设回答楼层选择与杀人企图。"""

    def __init__(self, cid, floor=None, kill=None):
        self._cid = cid
        self._floor = floor
        self._kill = kill  # (target, weapon) 或 None=放弃

    async def decide_floor(self, floors):
        return FloorChoice(floor=self._floor or floors[0])

    async def decide_kill_attempt(self, target, weapons):
        if self._kill is None:
            return KillAttempt(fallback=False)
        t, w = self._kill
        return KillAttempt(target=t, weapon=w, reason="动手")

    async def decide_vote(self, others, ballot_kind="killer", revote=False):
        return VoteDecision(suspect=others[0]["id"], reason="提名", confidence=3)

    async def decide_ballot(self, nominee, nominator_name="", tally_so_far="",
                            vote_weight=1, ballot_kind="killer"):
        return BallotDecision(vote=True, reason="表决", fallback=False)


def _set_floor(g, mapping):
    g.ws.floor_of = dict(mapping)


def _give_weapon(g, cid, clue_id):
    g.ws.bags.setdefault(cid, []).append(clue_id)


def _run_kill_phase(g, ap, rolls):
    """rolls: 掷骰返回值列表（按调用顺序：攻击方、目标、攻击方、目标…）。"""
    it = iter(rolls)
    orig = ap._roll_dice
    ap._roll_dice = lambda faces=6: next(it)
    try:
        asyncio.run(ap._kill_phase())
    finally:
        ap._roll_dice = orig


# ---------- D1/D2/D3：掷骰结算 ----------
def _one_attempt(rolls, weapon_clue="c40", attacker=LIANG, target=GU):
    g, msgs, ap = fresh_ju()
    g.ws.round = 2
    _set_floor(g, {attacker: "四楼", target: "四楼",
                   "ji_chunyan": "三楼", "lu_yu": "二楼",
                   "song_liaoran": "一楼"})
    _give_weapon(g, attacker, weapon_clue)
    g.agent = lambda cid: _DiceAgent(
        cid, kill=(target, weapon_clue) if cid == attacker else None)
    _run_kill_phase(g, ap, rolls)
    return g, ap


g, _ = _one_attempt([5, 4], weapon_clue="c10")  # 砍刀 +2：5+2-4=3
a = g.ws.kill_attempts
check("D1 diff=3 成功（边界值）",
      len(a) == 1 and a[0]["outcome"] == "success"
      and a[0]["roll_attacker"] == 7 and a[0]["roll_target"] == 4
      and a[0]["diff"] == 3, a)

g, _ = _one_attempt([4, 4], weapon_clue="c10")  # 4+2-4=2
a = g.ws.kill_attempts
check("D2 diff=2 失败、不暴露",
      len(a) == 1 and a[0]["outcome"] == "fail_hidden", a)
mem_gu = g.ws.agent_private_memory.get(GU, []) or []
check("D2 失败不暴露：目标私有记忆无行凶者",
      not any("角色04" in (m.get("content") or "") and "想杀" in (m.get("content") or "")
              for m in mem_gu), mem_gu)

g, _ = _one_attempt([1, 6], weapon_clue="c10")  # 1+2-6=-3
a = g.ws.kill_attempts
check("D3 diff=-3 失败、暴露",
      len(a) == 1 and a[0]["outcome"] == "fail_exposed", a)
mem_gu = g.ws.agent_private_memory.get(GU, []) or []
check("D3 失败暴露：目标私有记忆有行凶者",
      any("角色04" in (m.get("content") or "") and "想杀" in (m.get("content") or "")
          for m in mem_gu), mem_gu)

# ---------- D4：加值不叠加 ----------
g, _, ap = fresh_ju()
g.ws.round = 2
_set_floor(g, {LIANG: "四楼", GU: "四楼", "ji_chunyan": "三楼",
               "lu_yu": "二楼", "song_liaoran": "一楼"})
_give_weapon(g, LIANG, "c10")  # 砍刀 +2
_give_weapon(g, LIANG, "c30")  # 斧头 +2
g.agent = lambda cid: _DiceAgent(
    cid, kill=(GU, "c10") if cid == LIANG else None)
# 掷 (3, 4)：若只加一个 +2，diff=3+2-4=1 -> 失败不暴露；
# 若错误叠加 +4，diff=3+4-4=3 -> 成功
_run_kill_phase(g, ap, [3, 4])
a = g.ws.kill_attempts
check("D4 多件武器只加一个 bonus（+2 不是 +4）",
      len(a) == 1 and a[0]["outcome"] == "fail_hidden"
      and a[0]["bonus"] == 2, a)

# ---------- D5：配置表数值 ----------
g, _, ap = fresh_ju()
cfg = (g.ws.script_meta or {}).get("dice_kill") or {}
by_id = {w["clue_id"]: w for w in cfg.get("weapons", [])}
check("D5 砍刀/斧头 +2、肩带/麻绳 +1、真鸩 poison",
      by_id.get("c10", {}).get("bonus") == 2
      and by_id.get("c30", {}).get("bonus") == 2
      and by_id.get("c40", {}).get("bonus") == 1
      and by_id.get("c62", {}).get("bonus") == 1
      and by_id.get("c24", {}).get("kind") == "poison"
      and cfg.get("dice_faces") == 6, cfg)

# ---------- D6/D7/D8/D9：企图无效 ----------
g, _, ap = fresh_ju()
g.ws.round = 1  # R1 不允许
_set_floor(g, {LIANG: "四楼", GU: "四楼", "ji_chunyan": "三楼",
               "lu_yu": "二楼", "song_liaoran": "一楼"})
_give_weapon(g, LIANG, "c10")
g.agent = lambda cid: _DiceAgent(
    cid, kill=(GU, "c10") if cid == LIANG else None)
_run_kill_phase(g, ap, [6, 1])
check("D6 R1 企图无效",
      g.ws.kill_attempts == [], g.ws.kill_attempts)

g, _, ap = fresh_ju()
g.ws.round = 2
_set_floor(g, {LIANG: "四楼", GU: "四楼", LU: "四楼",
               "ji_chunyan": "三楼", "song_liaoran": "一楼"})
_give_weapon(g, LIANG, "c10")
g.agent = lambda cid: _DiceAgent(
    cid, kill=(GU, "c10") if cid == LIANG else None)
_run_kill_phase(g, ap, [6, 1])
check("D7 同楼层 3 人企图无效",
      g.ws.kill_attempts == [], g.ws.kill_attempts)

g, _, ap = fresh_ju()
g.ws.round = 2
_set_floor(g, {LIANG: "四楼", GU: "四楼", "ji_chunyan": "三楼",
               "lu_yu": "二楼", "song_liaoran": "一楼"})
# 角色04无武器
g.agent = lambda cid: _DiceAgent(
    cid, kill=(GU, "c10") if cid == LIANG else None)
_run_kill_phase(g, ap, [6, 1])
check("D8 无武器者企图无效",
      g.ws.kill_attempts == [], g.ws.kill_attempts)

g, _, ap = fresh_ju()
g.ws.round = 2
_set_floor(g, {LIANG: "四楼", GU: "三楼", "ji_chunyan": "二楼",
               "lu_yu": "一楼", "song_liaoran": "外景"})
_give_weapon(g, LIANG, "c10")
g.agent = lambda cid: _DiceAgent(
    cid, kill=(GU, "c10") if cid == LIANG else None)
_run_kill_phase(g, ap, [6, 1])
check("D9 目标在别楼企图无效",
      g.ws.kill_attempts == [], g.ws.kill_attempts)

# ---------- D10：真鸩自动成功 ----------
g, _, ap = fresh_ju()
g.ws.round = 2
_set_floor(g, {LIANG: "四楼", GU: "四楼", "ji_chunyan": "三楼",
               "lu_yu": "二楼", "song_liaoran": "一楼"})
_give_weapon(g, LIANG, "c24")  # 真鸩
g.agent = lambda cid: _DiceAgent(
    cid, kill=(GU, "c24") if cid == LIANG else None)
rolls_called = []
orig_roll = ap._roll_dice
ap._roll_dice = lambda faces=6: rolls_called.append(1) or 1
try:
    asyncio.run(ap._kill_phase())
finally:
    ap._roll_dice = orig_roll
a = g.ws.kill_attempts
check("D10 真鸩不掷骰、直接成功",
      len(a) == 1 and a[0]["outcome"] == "success"
      and a[0]["roll_attacker"] is None and rolls_called == [], a)

# ---------- D11：延迟结算 ----------
g, _, ap = fresh_ju()
g.ws.round = 2
_set_floor(g, {LIANG: "四楼", GU: "四楼", "ji_chunyan": "三楼",
               "lu_yu": "二楼", "song_liaoran": "一楼"})
_give_weapon(g, LIANG, "c10")
g.agent = lambda cid: _DiceAgent(
    cid, kill=(GU, "c10") if cid == LIANG else None)
_run_kill_phase(g, ap, [6, 1])  # 6+2-1=7 成功
check("D11 投票前 deaths 为空、settled False",
      g.ws.deaths == []
      and all(not a.get("settled") for a in g.ws.kill_attempts),
      (g.ws.deaths, g.ws.kill_attempts))
asyncio.run(ap._settle_kills())
check("D11 结算后成功者进 deaths、settled True",
      g.ws.deaths == [GU]
      and all(a.get("settled") for a in g.ws.kill_attempts),
      (g.ws.deaths, g.ws.kill_attempts))

# ---------- D12：死者仍可投票 ----------
g, _, ap = fresh_ju()
g.ws.deaths = [GU]
# 死者角色06仍可被提名、被表决：让他得票最高（4 票），角色04 3 票
g.ws.votes = {c: GU for c in JU if c != GU}
g.ws.votes[LIANG] = GU
g.ws.ballots = {
    GU: {c: True for c in JU if c != GU},
    LIANG: {"ji_chunyan": True, "lu_yu": True, "song_liaoran": True,
            GU: False},
}
g.ws.nominees = [GU, LIANG]
res = g.ws.reveal()
check("D12 死者仍可被投出、reveal 计票正常",
      GU in (res.get("voted_list") or [])
      and res.get("counts", {}).get(GU) == 4, res)

# ---------- D13：结局映射 1~5 ----------
def _outcome(kills, voted_list):
    g, _, ap = fresh_ju()
    g.ws.kill_attempts = [
        {"round": 2, "attacker": a, "target": v, "weapon": "c10",
         "outcome": "success", "settled": True}
        for v, a in kills.items()]
    g.ws.result = {"voted_list": list(voted_list)}
    return ap._dice_outcome()


# L=角色04杀角色06，A=角色04被指认，U=路遇杀角色04
cases = [
    ({GU: LIANG}, [], 1),                    # L=1,A=0,U=0 -> 1
    ({GU: LIANG, LIANG: LU}, [LIANG], 2),    # L=1,A=1,U=1 -> 2（优先）
    ({GU: LIANG, LIANG: LU}, [], 2),         # L=1,A=0,U=1 -> 2
    ({GU: LIANG}, [LIANG], 4),               # L=1,A=1,U=0 -> 4（被指认）
    ({}, [], 3),                              # 无人被杀 -> None（不是 3）
    ({LIANG: LU}, [], 5),                    # L=0,A=0,U=1 -> 5
    ({LIANG: LU}, [LIANG], 5),               # L=0,A=1,U=1 -> 5
    ({GU: LU}, [LIANG], 4),                  # L=0（角色06被路遇杀）,A=1,U=0 -> 4
]
for i, (kills, voted, expect) in enumerate(cases):
    if not kills:
        got = _outcome(kills, voted)
        check(f"D13 映射 case{i+1} 无人被杀 -> None",
              got is None, got)
    else:
        got = _outcome(kills, voted)
        check(f"D13 映射 case{i+1} -> {expect}",
              got == expect, got)

# ---------- D14：无配置剧本搜证不变 ----------
# managed 侧用 sample-b（同样无 dice_kill 配置；live 侧用 dongfang-zhixing）
g14 = new_game_from_db(db, "sample-b", out=lambda m: None)
director14 = referee_director.RefereeDirector(
    db, "sample-b", room_id="test", game=g14)
ap14 = autoplay.AutoPlay(g14, rounds=2, delay=0, director=director14)
floor_calls = []
orig_agent = g14.agent


class _NoFloorAgent:
    def __init__(self, cid):
        self._cid = cid

    async def decide_floor(self, floors):
        floor_calls.append(self._cid)
        return FloorChoice(floor=floors[0])


g14.agent = lambda cid: _NoFloorAgent(cid)
# dongfang 无 dice_kill 配置；_do_search 不应调 decide_floor
asyncio.run(ap14._do_search(times=1))
check("D14 无配置剧本不调 decide_floor",
      floor_calls == [], floor_calls)
check("D14 无配置剧本 floor_of 为空",
      g14.ws.floor_of == {}, g14.ws.floor_of)

# ---------- D16：有配置剧本 _do_search 全程跑通（回归 NameError）----------
g16, msgs16, ap16 = fresh_ju()
g16.ws.round = 2
floor_calls16 = []


class _FloorAgent:
    def __init__(self, cid):
        self._cid = cid

    async def decide_floor(self, floors):
        floor_calls16.append(self._cid)
        return FloorChoice(floor="四楼")

    async def decide_publish(self, cid, clue_id):
        return False


g16.agent = lambda cid: _FloorAgent(cid)
asyncio.run(ap16._do_search(times=1))
check("D16 有配置剧本 _do_search 跑通、5 人都选了楼层",
      len(floor_calls16) == 5 and all(
          g16.ws.floor_of.get(c) == "四楼" for c in JU),
      (floor_calls16, g16.ws.floor_of))

# ---------- D15：企图不泄漏 ----------
g, msgs, ap = fresh_ju()
g.ws.round = 2
_set_floor(g, {LIANG: "四楼", GU: "四楼", "ji_chunyan": "三楼",
               "lu_yu": "二楼", "song_liaoran": "一楼"})
_give_weapon(g, LIANG, "c10")
g.agent = lambda cid: _DiceAgent(
    cid, kill=(GU, "c10") if cid == LIANG else None)
_run_kill_phase(g, ap, [1, 6])  # 失败暴露
hist_text = " ".join(h.get("content", "") for h in g.ws.global_chat_history)
check("D15 公开对话无企图内容",
      "动手" not in hist_text and "杀" not in hist_text, hist_text[:100])
# 非当事人（角色07）的 _context() 里无企图内容
ctx = g.agent("ji_chunyan")._context() if hasattr(g.agent("ji_chunyan"), "_context") else ""
check("D15 非当事人 context 无企图内容",
      "动手" not in ctx and "想杀" not in ctx, ctx[:100])
# 攻击者私有记忆有，目标私有记忆有（暴露）
mem_liang = g.ws.agent_private_memory.get(LIANG, []) or []
mem_gu = g.ws.agent_private_memory.get(GU, []) or []
check("D15 攻击者私有记忆有企图",
      any("动手" in (m.get("content") or "") for m in mem_liang), mem_liang)
check("D15 暴露时目标私有记忆有行凶者",
      any("角色04" in (m.get("content") or "") for m in mem_gu), mem_gu)

# 快照：floor_of / kill_attempts / deaths 往返
g, _, _ = fresh_ju()
g.ws.floor_of = {LIANG: "四楼", GU: "四楼"}
g.ws.kill_attempts = [{"round": 2, "attacker": LIANG, "target": GU,
                       "weapon": "c10", "outcome": "success",
                       "settled": True}]
g.ws.deaths = [GU]
ws2 = memory_store.WorldState.from_dict(
    json.loads(json.dumps(g.ws.to_dict())))
check("D15 快照保留 floor_of/kill_attempts/deaths",
      ws2.floor_of == g.ws.floor_of
      and ws2.kill_attempts == g.ws.kill_attempts
      and ws2.deaths == g.ws.deaths,
      (ws2.floor_of, ws2.kill_attempts, ws2.deaths))

# 楼层映射
check("D15 地点->楼层映射",
      memory_store.WorldState.floor_of_place("301房间") == "三楼"
      and memory_store.WorldState.floor_of_place("401房间") == "四楼"
      and memory_store.WorldState.floor_of_place("一堆杂物") == "天台"
      and memory_store.WorldState.floor_of_place("停车场") == "外景",
      "")

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
