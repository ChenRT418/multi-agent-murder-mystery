"""德州扑克回归测试（纯引擎，不联网）。

覆盖：
T1. 牌型评估：类别大小序、轮子顺（A2345 最小）、同花顺/皇家、
    双三条取大三条成葫芦、同花逐张比、两对踢脚、完全同点判平。
T2. 边池构建：单池、三人不同投入分主池+边池、未跟注超额退还、
    弃牌者投入只进池无资格、分池余数按按钮下家序 +1。
T3. 下注流程：盲注（3 人/双人 HU 位置）、让牌过完整局到摊牌、
    全下边池实局（小筹码全下后其余两家继续下注，结算分两池）。
T4. 限注结构：固定注额、每轮 4 层封顶后无加注选项。
T5. 配置校验：小盲档位、大盲=2×小盲、起始筹码下限、betting 非法值。
T6. 系列对账：随机决策跑满系列，净收益和为 0（含补仓口径）。
T7. 兜底：有让牌选让牌；小额跟注跟；大额跟注弃牌。

跑法：python texas_test.py
"""
import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import texas as tx

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name} {extra}")


def C(*cards):
    suit = {"♠": 0, "♥": 1, "♦": 2, "♣": 3}
    rank = {"J": 11, "Q": 12, "K": 13, "A": 14}
    out = []
    for t in cards:
        r = t[1:]
        out.append((suit[t[0]], rank.get(r) or int(r)))
    return out


# ---------- T1 牌型评估 ----------
print("T1 牌型评估")
royal = tx.evaluate_best(C("♠A", "♠K", "♠Q", "♠J", "♠10", "♥2", "♦3"))
sf = tx.evaluate_best(C("♥9", "♥8", "♥7", "♥6", "♥5", "♣2", "♦3"))
quads = tx.evaluate_best(C("♠A", "♥A", "♦A", "♣A", "♠K", "♥2", "♦3"))
boat = tx.evaluate_best(C("♠K", "♥K", "♦K", "♠Q", "♥Q", "♦2", "♣3"))
flush = tx.evaluate_best(C("♠A", "♠J", "♠8", "♠6", "♠3", "♥2", "♦4"))
straight = tx.evaluate_best(C("♠9", "♥8", "♦7", "♣6", "♠5", "♥2", "♦3"))
wheel = tx.evaluate_best(C("♠A", "♥2", "♦3", "♣4", "♠5", "♥K", "♦Q"))
trips = tx.evaluate_best(C("♠Q", "♥Q", "♦Q", "♣9", "♠5", "♥2", "♦3"))
twopair = tx.evaluate_best(C("♠J", "♥J", "♦8", "♣8", "♠A", "♥2", "♦3"))
pair = tx.evaluate_best(C("♠10", "♥10", "♦A", "♣8", "♠5", "♥2", "♦3"))
high = tx.evaluate_best(C("♠A", "♥J", "♦8", "♣6", "♠4", "♥2", "♦3"))
check("类别大小序", royal > sf > quads > boat > flush > straight > trips
      > twopair > pair > high)
check("轮子顺是最小顺子", wheel[0] == 4 and wheel[1] == (5,)
      and wheel < straight)
check("皇家同花顺命名", tx.hand_name_of(
    C("♠A", "♠K", "♠Q", "♠J", "♠10", "♥2", "♦3")) == "皇家同花顺")
# 双三条：KKK+QQQ → 葫芦取 K 三条 + Q 对
boat2 = tx.evaluate_best(C("♠K", "♥K", "♦K", "♠Q", "♥Q", "♦Q", "♣3"))
check("双三条葫芦取大三条", boat2 == (6, (13, 12)), str(boat2))
# 同花比点：A 高同花 > K 高同花
f1 = tx.evaluate_best(C("♠A", "♠9", "♠7", "♠5", "♠3", "♥2", "♦4"))
f2 = tx.evaluate_best(C("♥K", "♥Q", "♥9", "♥7", "♥5", "♣2", "♦4"))
check("同花逐张比", f1 > f2)
# 完全同点（不同花色同结构）判平
p1 = tx.evaluate_best(C("♠A", "♥K", "♦Q", "♣J", "♠9", "♥2", "♦3"))
p2 = tx.evaluate_best(C("♥A", "♦K", "♣Q", "♠J", "♥9", "♣2", "♠3"))
check("同点判平", p1 == p2 and tx.compare7(
    C("♠A", "♥K", "♦Q", "♣J", "♠9", "♥2", "♦3"),
    C("♥A", "♦K", "♣Q", "♠J", "♥9", "♣2", "♠3")) == 0)

# ---------- T2 边池构建 ----------
print("T2 边池构建")
pots, refunds = tx.build_pots([100, 100, 100], [False] * 3)
check("单池", len(pots) == 1 and pots[0]["amount"] == 300 and not refunds)
pots, refunds = tx.build_pots([30, 130, 130], [False] * 3)
check("全下边池分两层", len(pots) == 2 and pots[0]["amount"] == 90
      and pots[1]["amount"] == 200 and pots[1]["eligible"] == [1, 2],
      str(pots))
pots, refunds = tx.build_pots([200, 100, 100], [False] * 3)
check("超额未跟注退还", refunds == {0: 100} and len(pots) == 1
      and pots[0]["amount"] == 300, str((pots, refunds)))
pots, refunds = tx.build_pots([100, 100, 100], [True, False, False])
check("弃牌者无资格", pots[0]["eligible"] == [1, 2])
shares = tx.split_amount(101, [1, 2], order=[1, 2, 0])
check("分池余数按序 +1", shares == {1: 51, 2: 50}, str(shares))
keys = {0: (1, (14,)), 1: (2, (13, 12, 5)), 2: (0, (14,))}
pots, _ = tx.build_pots([30, 130, 130], [False] * 3, keys)
check("边池赢家按资格定", pots[0]["winners"] == [1]
      and pots[1]["winners"] == [1], str(pots))

# ---------- T3 下注流程 ----------
print("T3 下注流程")
CFG, errs = tx.validate_config({"players": 3, "hands": 1})
assert not errs, errs


def pick(actions, kind, to=None):
    for i, a in enumerate(actions):
        if a["kind"] == kind and (to is None or a.get("to") == to):
            return i
    raise AssertionError(f"找不到动作 {kind} to={to}：{actions}")


def drive(hand, script):
    """script(seat, actions) -> 下标；跑到局结束。"""
    guard = 0
    while not hand.over:
        guard += 1
        assert guard < 500, "死循环"
        seat = hand.current
        if seat is None:
            hand._close_street()
            continue
        acts = hand.legal_actions(seat)
        assert acts, f"座位 {seat} 无合法动作"
        hand.apply(seat, acts[script(seat, acts)])


h = tx.HandState(3, [1000] * 3, 0, CFG, random.Random(7))
check("3 人盲注位置", h.sb_seat == 1 and h.bb_seat == 2
      and h.street_contrib == [0, 5, 10] and h.current == 0)
drive(h, lambda s, a: pick(a, "call") if any(
    x["kind"] == "call" for x in a) else pick(a, "check"))
check("跟注+让牌打到摊牌", h.over and h.results
      and not h.results["by_fold"] and len(h.board) == 5)
check("摊牌对账", sum(h.results["gains"].values()) == 30
      and sum(h.stacks) == 3000, str(h.results["gains"]))

h2 = tx.HandState(2, [1000] * 2, 0, CFG, random.Random(3))
check("HU 按钮=小盲先行", h2.sb_seat == 0 and h2.bb_seat == 1
      and h2.current == 0)
drive(h2, lambda s, a: pick(a, "call") if any(
    x["kind"] == "call" for x in a) else pick(a, "check"))
check("HU 打到摊牌", h2.over and len(h2.board) == 5
      and sum(h2.stacks) == 2000)

# 全下边池实局：座位 0 只有 30 筹码，全下后 1/2 继续下注
h3 = tx.HandState(3, [30, 1000, 1000], 0, CFG, random.Random(11))
state = {"flop_bet_done": False}


def script3(seat, acts):
    if seat == 0:
        return pick(acts, "allin")
    if any(a["kind"] == "call" for a in acts) and \
            h3.street == "preflop":
        return pick(acts, "call")
    if h3.street == "flop" and not state["flop_bet_done"]:
        state["flop_bet_done"] = True
        for i, a in enumerate(acts):
            if a["kind"] == "raise":
                return i
    if any(a["kind"] == "call" for a in acts):
        return pick(acts, "call")
    return pick(acts, "check")


drive(h3, script3)
pots = (h3.results or {}).get("pots") or []
check("全下边池实局分两池", len(pots) == 2 and pots[0]["amount"] == 90
      and pots[1]["amount"] > 0, str(pots))
check("边池实局对账", sum(h3.stacks) == 2030, str(h3.stacks))

# ---------- T4 限注 ----------
print("T4 限注结构")
CFGL, errs = tx.validate_config({"players": 3, "hands": 1,
                                  "betting": "limit"})
assert not errs, errs
hl = tx.HandState(3, [1000] * 3, 0, CFGL, random.Random(5))
acts = hl.legal_actions(hl.current)
raises = [a for a in acts if a["kind"] == "raise"]
check("限注只有一个固定加注额", len(raises) == 1
      and raises[0]["to"] == 20, str(acts))
# 连续加注到 4 层封顶：翻前层数从 1 起，3 次加注后到 4 层不再给加注
for _ in range(3):
    seat = hl.current
    acts = hl.legal_actions(seat)
    hl.apply(seat, acts[pick(acts, "raise")])
seat = hl.current
acts = hl.legal_actions(seat)
check("限注 4 层封顶无加注", not any(a["kind"] == "raise" for a in acts)
      and hl.layers == 4, str(acts))

# ---------- T5 配置校验 ----------
print("T5 配置校验")
_, e1 = tx.validate_config({"small_blind": 3})
check("小盲档位非法报错", any("小盲" in e for e in e1))
_, e2 = tx.validate_config({"small_blind": 5, "big_blind": 15})
check("大盲非 2 倍报错", any("大盲" in e for e in e2))
_, e3 = tx.validate_config({"small_blind": 25, "start_chips": 500})
check("起始筹码不足 20BB 报错", any("20" in e for e in e3))
_, e4 = tx.validate_config({"betting": "potlimit"})
check("betting 非法报错", any("nolimit" in e for e in e4))
c5, e5 = tx.validate_config({"players": 2, "small_blind": 2})
check("合法配置规范化", not e5 and c5["big_blind"] == 4
      and c5["players"] == 2 and c5["anim_speed"] == "normal")

# ---------- T6 系列对账 ----------
print("T6 系列对账")


async def run_series():
    cfg, _ = tx.validate_config({"players": 5, "hands": 4,
                                 "start_chips": 500, "small_blind": 5})
    rng = random.Random(42)

    async def decide(seat, view, actions):
        return rng.randrange(len(actions))
    evs = []
    return await tx.play_series(cfg, decide, evs.append, delay=0), evs


res, evs = asyncio.run(run_series())
check("系列跑满 4 局", len(res["results"]) == 4)
check("系列净收益和为 0", sum(r["net"] for r in res["settlement"]) == 0,
      str(res["settlement"]))
check("摊牌局有公共牌", all(len(r["board"].split()) == 5 or r["by_fold"]
                            for r in res["results"]))

# ---------- T7 兜底 ----------
print("T7 兜底")
acts = [{"kind": "fold", "label": "弃牌"},
        {"kind": "check", "label": "让牌"}]
check("兜底优先让牌", tx.fallback_index(acts, 10) == 1)
acts = [{"kind": "fold", "label": "弃牌"},
        {"kind": "call", "cost": 10, "label": "跟注 10"},
        {"kind": "raise", "to": 30, "label": "加注"}]
check("兜底小额跟注", tx.fallback_index(acts, 10) == 1)
acts[1]["cost"] = 50
check("兜底大额弃牌", tx.fallback_index(acts, 10) == 0)

print(f"\n{ok}/{total} 通过")
sys.exit(0 if ok == total else 1)
