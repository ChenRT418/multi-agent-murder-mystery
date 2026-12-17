"""麻将·四川血战到底回归测试（纯引擎，不联网）。

覆盖：
M1. 胡牌判定：标准顺子型、七对、副露张数口径、非胡牌型。
M2. 定缺约束：手里留缺门牌不能胡；听牌不含缺门牌。
M3. 番型计分：平胡/碰碰胡/七对/龙七对/清一色、封顶番截断、单位分。
M4. 杠即时结算：直杠点杠者付 2、巴杠各付 1、暗杠各付 2，已胡者不付。
M5. 抢杠结算：抢杠者胡、杠者付单位分，番型含抢杠。
M6. 流局查叫：未听赔听牌者封顶单位，花猪双倍，已胡者不参与。
M7. 托管兜底：定缺选最少门、打牌先打缺门、响应能胡则胡。
M8. 设置生效：dingque 关 → 无定缺；mode=one → 第一家胡即止。
M9. 整系列：托管决策跑满，分数零和、胡牌计数一致、无死循环。

跑法：python mahjong_test.py
"""
import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import mahjong as mj

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name} {extra}")


def T(s, *rs):
    return [(s, r) for r in rs]


CFG, _ = mj.validate_config({"hands": 1})


def fresh_hand(seed=1):
    return mj.HandState(CFG, 0, random.Random(seed))


# ---------- M1 胡牌判定 ----------
print("M1 胡牌判定")
hand = T(0, 2, 3, 4) + T(0, 5, 6, 7) + T(1, 7, 8, 9) + T(2, 3, 4, 5) \
    + T(2, 9, 9)
check("标准顺子型胡牌", mj.can_win(hand, 0, None))
check("散牌不胡", not mj.can_win(
    T(0, 1, 3, 5) + T(0, 7, 9) + T(1, 2, 4, 6) + T(2, 1, 3, 5, 8, 9),
    0, None))
qidui = T(0, 2, 2, 3, 3, 5, 5) + T(1, 2, 2, 7, 7) + T(2, 4, 4, 9, 9)
check("七对胡牌", mj.can_win(qidui, 0, None))
meld_hand = T(0, 2, 3, 4) + T(0, 5, 6, 7) + T(0, 9, 9, 9) + T(1, 5, 5)
check("一副露 11 张胡牌", mj.can_win(meld_hand, 1, None))
check("张数口径不对不胡", not mj.can_win(meld_hand, 0, None))
peng = T(0, 2, 2, 2) + T(0, 5, 5, 5) + T(1, 3, 3, 3) + T(2, 7, 7, 7) \
    + T(0, 8, 8)
check("碰碰胡型胡牌", mj.can_win(peng, 0, None))

# ---------- M2 定缺约束 ----------
print("M2 定缺约束")
check("留缺门牌不能胡", not mj.can_win(hand, 0, missing=2))
check("缺门是手里没有的门可胡", mj.can_win(
    T(0, 2, 3, 4) + T(0, 5, 6, 7) + T(1, 7, 8, 9) + T(1, 3, 4, 5)
    + T(1, 9, 9), 0, missing=2))
ting_hand = T(0, 2, 3, 4) + T(0, 5, 6, 7) + T(1, 7, 8, 9) + T(2, 3, 4) \
    + T(2, 9, 9)
wt = mj.winning_tiles(ting_hand, 0, None)
check("听牌算对", set(wt) == {(2, 2), (2, 5)}, str(wt))
wt2 = mj.winning_tiles(ting_hand, 0, missing=1)
check("听牌排除缺门", all(t[0] != 1 for t in wt2))

# ---------- M3 番型计分 ----------
print("M3 番型计分")
f = mj.calc_fan(hand, [], None)
check("平胡 1 番单位 1", f["fan"] == 1 and f["unit"] == 1
      and f["names"] == ["平胡"], str(f))
f = mj.calc_fan(peng, [], None)
check("碰碰胡 2 番", f["fan"] == 2 and "碰碰胡" in f["names"], str(f))
f = mj.calc_fan(qidui, [], None)
check("七对 2 番", f["fan"] == 2 and "七对" in f["names"], str(f))
long7 = T(0, 2, 2, 2, 2) + T(0, 5, 5) + T(1, 3, 3) + T(1, 8, 8) \
    + T(2, 6, 6) + T(2, 9, 9)
f = mj.calc_fan(long7, [], None)
check("龙七对 3 番", f["fan"] == 3 and "龙七对" in f["names"], str(f))
qing_peng = T(0, 2, 2, 2) + T(0, 5, 5, 5) + T(0, 8, 8, 8) \
    + T(0, 3, 3, 3) + T(0, 9, 9)
f3 = mj.calc_fan(qing_peng, [], None, cap=3)
f5 = mj.calc_fan(qing_peng, [], None, cap=5)
check("清一色碰碰胡原始 4 番", f5["raw_fan"] == 4 and f5["fan"] == 4
      and f5["unit"] == 8, str(f5))
check("封顶 3 番截断", f3["fan"] == 3 and f3["unit"] == 4, str(f3))
f = mj.calc_fan(hand, [], None, gang_hua=True)
check("杠上花 +1 番", f["fan"] == 2 and "杠上花" in f["names"], str(f))

# ---------- M4 杠即时结算 ----------
print("M4 杠即时结算")
h = fresh_hand()
h.hands[0] = T(0, 5, 5, 5, 5) + T(1, 2, 3)
tr = h.complete_gang(0, "gang_an", (0, 5))
check("暗杠各付 2", h.scores == [-0 + 6, -2, -2, -2]
      and len(tr) == 3, str(h.scores))
h = fresh_hand()
h.hands[1] = T(1, 7, 7, 7) + T(0, 2)
tr = h.complete_gang(1, "gang_zhi", (1, 7), from_seat=2)
check("直杠点杠者付 2", h.scores[1] == 2 and h.scores[2] == -2
      and h.scores[0] == 0, str(h.scores))
h = fresh_hand()
h.melds[2] = [{"kind": "pong", "tile": (2, 3)}]
h.hands[2] = T(2, 3) + T(0, 9)
h.hu[3] = True     # 已胡者不参与巴杠收支
tr = h.complete_gang(2, "gang_ba", (2, 3))
check("巴杠各付 1 且已胡不付", h.scores[2] == 2 and h.scores[0] == -1
      and h.scores[1] == -1 and h.scores[3] == 0, str(h.scores))
check("巴杠副露升级", h.melds[2][0]["kind"] == "gang_ba")

# ---------- M5 抢杠结算 ----------
print("M5 抢杠结算")
h = fresh_hand()
h.hands[1] = T(0, 2, 3, 4) + T(0, 5, 6, 7) + T(1, 7, 8, 9) \
    + T(2, 3, 4) + T(2, 9, 9)     # 13 张，听 2/5 筒
h.hands[0] = T(2, 5) + T(0, 1)   # 杠者手里有待补的 5 筒
ev = h.process_win(1, "rob", payer=0, win_tile=(2, 5))
check("抢杠胡成立", h.hu[1] and "抢杠" in ev["fan_names"]
      and h.scores[1] == ev["unit"] and h.scores[0] == -ev["unit"],
      str(ev))

# ---------- M6 流局查叫 ----------
print("M6 流局查叫")
h = fresh_hand()
h.missing = [2, None, 0, None]
h.hands[0] = ting_hand                       # 听牌（缺筒但手里有筒？见下）
h.missing[0] = None                          # 座位 0 无缺门，纯听牌
h.hands[1] = T(0, 1, 4, 6, 8) + T(1, 1, 3, 6, 8) + T(2, 2, 5, 8)
h.hands[2] = T(0, 1, 1, 4, 7) + T(1, 2, 5, 8) + T(2, 3, 6, 9)
# 座位 2 缺万但手里有万 → 花猪（且未听）
h.hu[3] = True
h.hu_info[3] = {"names": ["平胡"], "fan": 1}
ev = h.liuju_settle()
check("查叫未听赔听牌", h.scores[1] == -4, str(h.scores))
check("花猪双倍赔", h.scores[2] == -8, str(h.scores))
check("听牌者得满", h.scores[0] == 12, str(h.scores))
check("已胡者不参与查叫", h.scores[3] == 0)

# ---------- M7 托管兜底 ----------
print("M7 托管兜底")
h = fresh_hand()
h.hands[0] = T(0, 3) + T(1, 2, 3, 4, 5, 6, 7, 8) + T(2, 2, 3, 4, 5, 6)
opts = h.dingque_options(0)
idx = mj.fallback_index(h, 0, opts, "dingque")
check("定缺选最少门（万）", opts[idx]["suit"] == 0)
h.missing[0] = 1
h.hands[0] = T(1, 9) + T(0, 2, 3, 4) + T(0, 5, 6, 7) + T(2, 3, 4, 5) \
    + T(2, 8, 8) + T(2, 1)
opts = h.turn_options(0)
idx = mj.fallback_index(h, 0, opts, "turn")
check("打牌先打缺门", opts[idx]["kind"] == "discard"
      and opts[idx]["tile"] == (1, 9), str(opts[idx]))
opts = [{"kind": "pong", "tile": (0, 2), "label": "碰"},
        {"kind": "hu", "label": "胡牌"},
        {"kind": "pass", "label": "过"}]
idx = mj.fallback_index(h, 0, opts, "response")
check("响应能胡则胡", opts[idx]["kind"] == "hu")

# ---------- M8/M9 设置与整系列 ----------
print("M8/M9 设置与整系列")
holder = {}


async def fb_decide(seat, view, options, ctx):
    return mj.fallback_index(holder["hand"], seat, options, ctx)


fb_decide.set_state = lambda hand: holder.update(hand=hand)


async def run(cfg_dict, seed):
    cfg, errs = mj.validate_config(cfg_dict)
    assert not errs, errs
    evs = []
    res = await mj.play_series(cfg, fb_decide, evs.append, delay=0,
                               rng=random.Random(seed))
    return res, evs


res, evs = asyncio.run(run({"hands": 2, "dingque": False}, 7))
hs = [e for e in evs if e["type"] == "hand_start"]
check("定缺关无定缺事件", hs and all(
    m is None for e in hs for m in e["missing"]))
check("系列零和", sum(res["totals"]) == 0, str(res["totals"]))
check("胡牌计数与结果一致", sum(r["hands_won"] for r in
      res["settlement"]) == sum(len(r["hu"]) for r in res["results"]))

res1, _ = asyncio.run(run({"hands": 4, "mode": "one"}, 11))
one_ok = all(r["end_reason"] in ("first_hu", "liuju")
             and len(r["hu"]) <= 1 for r in res1["results"])
check("一胡即止每局至多一家胡", one_ok, str(res1["results"]))
check("一胡即止零和", sum(res1["totals"]) == 0)

res2, _ = asyncio.run(run({"hands": 2, "cap_fan": 5}, 3))
check("血战系列跑满零和", len(res2["results"]) == 2
      and sum(res2["totals"]) == 0, str(res2["totals"]))

print(f"\n{ok}/{total} 通过")
sys.exit(0 if ok == total else 1)
