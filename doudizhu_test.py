"""斗地主回归测试（纯引擎，不联网）。

覆盖：
D1. 牌库构成：54 张不重复、大小王各一、发牌 17×3 + 底牌 3 = 54。
D2. 配置校验：局数越界报错；固定 3 人；默认 5 局；seat_models 规范化。
D3. 叫分流程：选项只能高于当前最高或不叫；叫 3 分立即定地主；
    最高者得地主、底牌并入（20 张）、地主先出；低叫分被引擎拒绝。
D4. 全员不叫 → bidding_failed；force_landlord 兜底（按 1 分计）。
D5. 出牌轮转：地主先出、首出不能过、两家都过后最后出牌者重新领出。
D6. 报张：剩 2 张和剩 1 张都带 report 标记。
D7. 结算翻倍：无炸弹基础分、炸弹 ×2、王炸 ×2、春天 ×2（地主版/
    农民版各一）、农民同队零和、单份口径。
D8. 系列跑局（兜底策略）：跑满、每局张数守恒 54、总分零和且与
    每局得分累计对得上、总分榜口径。
D9. 全员不叫重发系列：decide_bid 恒不叫 → 重发达上限后强制地主，
    系列仍能跑完且重发次数被记录。
D10. 兜底：叫分兜底不叫；出牌兜底最小可管/过牌。
D11. 呈现裁剪：选项超过 40 裁剪到 ≤41（含过牌），炸弹/王炸保留；
    王炸在桌面时其余家只剩过牌。

跑法：python doudizhu_test.py
"""
import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import card_combos as cc
import doudizhu as dz

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name} {extra}")


def H(text):
    suit = {"♠": 0, "♥": 1, "♦": 2, "♣": 3}
    rank = {"J": 11, "Q": 12, "K": 13, "A": 14, "2": 15}
    out = []
    for t in text.split():
        if t == "小王":
            out.append(cc.SMALL_JOKER)
        elif t == "大王":
            out.append(cc.BIG_JOKER)
        else:
            r = t[1:]
            out.append((suit[t[0]], rank.get(r) or int(r)))
    return out


def pad(cards, n, used_extra=()):
    """把手牌补到 n 张（用牌库里未用过的牌填充）。"""
    used = set(cards) | set(used_extra)
    pool = [c for c in dz.new_deck() if c not in used]
    return dz.sort_hand(list(cards) + pool[:n - len(cards)])


def make_state(first_bidder=0, seed=3):
    hands, bottom = dz.deal(random.Random(seed))
    return dz.HandState(hands, bottom, first_bidder)


def bid(st, seat, value):
    opts = st.legal_bid_options(seat)
    opt = next(o for o in opts if o["bid"] == value)
    return st.apply_bid(seat, opt)


def play_opt(st, seat, pred, kind="play"):
    opts = st.legal_options(seat)
    return next(o for o in opts if o["kind"] == kind and (kind == "pass" or pred(o)))


def force_playing(st, landlord=0, bid_value=1, hands=None):
    """跳过叫分，直接把状态机摆到出牌段（结算/轮转测试用）。"""
    st.landlord = landlord
    st.bid_value = bid_value
    st.phase = "playing"
    st.current = landlord
    if hands is not None:
        st.hands = [dz.sort_hand(list(h)) for h in hands]
    return st


# ---------- D1 牌库 ----------
deck = dz.new_deck()
check("D1a 牌库 54 张不重复", len(deck) == 54 and len(set(deck)) == 54)
check("D1b 大小王各一张",
      deck.count(cc.SMALL_JOKER) == 1 and deck.count(cc.BIG_JOKER) == 1)
hands, bottom = dz.deal(random.Random(7))
check("D1c 发牌 17×3 + 底牌 3 = 54 不重复",
      [len(h) for h in hands] == [17, 17, 17] and len(bottom) == 3
      and len(set(c for h in hands for c in h) | set(bottom)) == 54)

# ---------- D2 配置 ----------
cfg, errs = dz.validate_config({})
check("D2a 默认配置", not errs and cfg["players"] == 3 and cfg["hands"] == 5,
      str((cfg, errs)))
_, errs = dz.validate_config({"players": 4})
check("D2b 人数固定 3", bool(errs))
_, errs = dz.validate_config({"hands": 0})
check("D2c 局数下限", bool(errs))
_, errs = dz.validate_config({"hands": 51})
check("D2d 局数上限", bool(errs))
cfg, errs = dz.validate_config({"hands": 2, "seat_models": [{"model": "m1"}]})
check("D2e seat_models 规范化",
      not errs and cfg["seat_models"][0] == {"model": "m1"}
      and cfg["seat_models"][1] is None and len(cfg["seat_models"]) == 3)

# ---------- D3 叫分流程 ----------
st = make_state(first_bidder=0)
opts0 = st.legal_bid_options(0)
check("D3a 首叫选项含不叫与 1/2/3 分",
      [o["bid"] for o in opts0] == [0, 1, 2, 3], str(opts0))
check("D3b 没轮到的座位无叫分选项", st.legal_bid_options(1) == [])
bid(st, 0, 1)
opts1 = st.legal_bid_options(1)
check("D3c 后叫只能高于最高分或不叫",
      [o["bid"] for o in opts1] == [0, 2, 3], str(opts1))
try:
    st.apply_bid(1, {"kind": "bid", "bid": 1})
    check("D3d 不高于最高分的叫分被拒", False)
except ValueError:
    check("D3d 不高于最高分的叫分被拒", True)
bid(st, 1, 0)
bid(st, 2, 2)
check("D3e 最高者为地主、进入出牌段",
      st.landlord == 2 and st.bid_value == 2 and st.phase == "playing")
check("D3f 底牌并入地主手牌（20 张）、地主先出",
      len(st.hands[2]) == 20 and all(c in st.hands[2] for c in st.bottom)
      and st.current == 2)
check("D3g 其余两家仍 17 张", len(st.hands[0]) == 17 and len(st.hands[1]) == 17)

st = make_state(first_bidder=1)
bid(st, 1, 3)
check("D3h 叫 3 分立即定地主（后续不再叫）",
      st.landlord == 1 and st.bid_value == 3 and st.phase == "playing"
      and st.bids[2] is None and st.legal_bid_options(2) == [])

# ---------- D4 全员不叫 / 强制地主 ----------
st = make_state(first_bidder=0)
bid(st, 0, 0)
bid(st, 1, 0)
bid(st, 2, 0)
check("D4a 全员不叫 bidding_failed", st.bidding_failed and st.landlord is None)
st.force_landlord(1)
check("D4b 强制地主：按 1 分计、底牌并入、先出",
      st.landlord == 1 and st.bid_value == 1 and st.forced_landlord
      and len(st.hands[1]) == 20 and st.current == 1
      and st.phase == "playing")

# ---------- D5 出牌轮转 ----------
st = force_playing(make_state(), landlord=0, bid_value=1, hands=[
    pad(H("♠3 ♥9"), 20), pad(H("♠4"), 17), pad(H("♣5"), 17)])
check("D5a 地主首出无过牌选项",
      all(o["kind"] == "play" for o in st.legal_options(0)))
try:
    st.apply(0, {"kind": "pass"})
    check("D5b 首出过牌被拒", False)
except ValueError:
    check("D5b 首出过牌被拒", True)
st.apply(0, play_opt(st, 0, lambda o: len(o["cards"]) == 1
                     and o["cards"][0] == (0, 3)))
st.apply(1, play_opt(st, 1, lambda o: True, kind="pass"))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
check("D5c 两家都过后地主重新领出（桌面清空）",
      st.current == 0 and st.last_play is None)
check("D5d 重新领出无过牌选项",
      all(o["kind"] == "play" for o in st.legal_options(0)))

# ---------- D6 报张（剩 2 / 剩 1） ----------
st = force_playing(make_state(), landlord=0, bid_value=1, hands=[
    H("♠3 ♥9 ♦K"), pad(H("♠4"), 17), pad(H("♣5"), 17)])
ev = st.apply(0, play_opt(st, 0, lambda o: o["cards"] == [(0, 3)]))
check("D6a 出到剩 2 张带报张标记", ev.get("report") is True
      and ev.get("report_count") == 2 and ev["remaining"] == 2, str(ev))
st.apply(1, play_opt(st, 1, lambda o: True, kind="pass"))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
ev = st.apply(0, play_opt(st, 0, lambda o: len(o["cards"]) == 1))
check("D6b 出到剩 1 张带报张标记", ev.get("report") is True
      and ev.get("report_count") == 1, str(ev))

# ---------- D7 结算翻倍 ----------
# D7a 无炸弹地主胜：基础 2 分 ×1，单份 2 → [+4, -2, -2]
# （农民须出过牌才不是春天：地主 ♠3 → 农民 ♠4 → 过 → 地主 ♥9 出完）
st = force_playing(make_state(), landlord=0, bid_value=2, hands=[
    H("♠3 ♥9"), pad(H("♠4"), 17), pad(H("♣5"), 17)])
st.apply(0, play_opt(st, 0, lambda o: o["cards"] == [(0, 3)]))
st.apply(1, play_opt(st, 1, lambda o: o["cards"] == [(0, 4)]))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
st.apply(0, play_opt(st, 0, lambda o: len(o["cards"]) == 1))
bd = st.breakdown()
check("D7a 无翻倍地主胜零和",
      st.over and st.winner == 0 and bd["multiplier"] == 1
      and bd["unit"] == 2 and st.scores() == [4, -2, -2],
      str((bd, st.scores())))
# D7b 炸弹 ×2：地主先炸再出完，基础 1 → 单份 2 → [+4, -2, -2]，非春天
st = force_playing(make_state(), landlord=0, bid_value=1, hands=[
    H("♠3 ♠8 ♥8 ♦8 ♣8 ♠K"), pad(H("♠4"), 17), pad(H("♣5"), 17)])
st.apply(0, play_opt(st, 0, lambda o: o["cards"] == [(0, 3)]))
st.apply(1, play_opt(st, 1, lambda o: o["cards"] == [(0, 4)]))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
st.apply(0, play_opt(st, 0, lambda o: True, kind="pass"))
_lead = min((o for o in st.legal_options(1)
             if o["kind"] == "play" and o["play"].type == "single"),
            key=lambda o: o["play"].main)
st.apply(1, _lead)
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
st.apply(0, play_opt(st, 0, lambda o: o["play"].is_bomb))
st.apply(1, play_opt(st, 1, lambda o: True, kind="pass"))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
st.apply(0, play_opt(st, 0, lambda o: len(o["cards"]) == 1))
bd = st.breakdown()
check("D7b 炸弹翻倍（农民出过牌则非春天）",
      bd["bombs"] == 1 and bd["multiplier"] == 2 and not bd["spring"]
      and st.scores() == [4, -2, -2], str((bd, st.scores())))
# D7c 王炸 ×2 且管炸弹：农民胜（农民出王炸后出完）
st = force_playing(make_state(), landlord=0, bid_value=3, hands=[
    H("♠8 ♥8 ♦8 ♣8 ♠3 ♠K"), H("小王 大王 ♠4"), pad(H("♣5"), 17)])
st.apply(0, play_opt(st, 0, lambda o: o["play"].is_bomb))
st.apply(1, play_opt(st, 1, lambda o: True, kind="pass"))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
st.apply(0, play_opt(st, 0, lambda o: o["cards"] == [(0, 3)]))
ev = st.apply(1, play_opt(st, 1, lambda o: o["play"].is_rocket))
check("D7c-1 王炸可管单张（炸弹已在局内计数）",
      ev.get("rocket") is True, str(ev))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
st.apply(0, play_opt(st, 0, lambda o: True, kind="pass"))
st.apply(1, play_opt(st, 1, lambda o: len(o["cards"]) == 1))
bd = st.breakdown()
check("D7c-2 炸弹+王炸 ×4、农民胜同队零和",
      bd["bombs"] == 1 and bd["rockets"] == 1 and bd["multiplier"] == 4
      and bd["unit"] == 12 and st.scores() == [-24, 12, 12],
      str((bd, st.scores())))
# D7d 春天（地主版）：农民一张没出，地主出完 → 基础 1 ×2 = 单份 2
st = force_playing(make_state(), landlord=0, bid_value=1, hands=[
    H("♠3 ♥9"), pad(H("♠4"), 17), pad(H("♣5"), 17)])
st.apply(0, play_opt(st, 0, lambda o: o["cards"] == [(0, 3)]))
st.apply(1, play_opt(st, 1, lambda o: True, kind="pass"))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
st.apply(0, play_opt(st, 0, lambda o: len(o["cards"]) == 1))
bd = st.breakdown()
check("D7d 春天地主版（农民零出牌）",
      bd["spring"] is True and bd["multiplier"] == 2
      and st.scores() == [4, -2, -2], str((bd, st.scores())))
# D7e 春天（农民版）：地主只出开局一手，农民出完 → ×2
st = force_playing(make_state(), landlord=0, bid_value=1, hands=[
    pad(H("♠3"), 20), H("♠5 ♠9"), pad(H("♣4"), 17)])
st.apply(0, play_opt(st, 0, lambda o: o["cards"] == [(0, 3)]))
st.apply(1, play_opt(st, 1, lambda o: o["cards"] == [(0, 5)]))
st.apply(2, play_opt(st, 2, lambda o: True, kind="pass"))
st.apply(0, play_opt(st, 0, lambda o: True, kind="pass"))
st.apply(1, play_opt(st, 1, lambda o: len(o["cards"]) == 1))
bd = st.breakdown()
check("D7e 春天农民版（地主只出一手）",
      bd["spring"] is True and bd["multiplier"] == 2
      and st.winner == 1 and st.scores() == [-4, 2, 2],
      str((bd, st.scores())))
check("D7f 每局得分恒零和",
      all(sum(s.scores()) == 0 for s in [st]))

# ---------- D8 系列跑局（兜底策略） ----------
async def run_series(hands_n=3, seed=11, bid_fn=None):
    events = []

    async def decide_bid(seat, view, options):
        if bid_fn is not None:
            return bid_fn(seat, options)
        # 默认策略：能叫 1 分就叫（先叫者得地主），否则不叫
        for i, o in enumerate(options):
            if o["bid"] == 1:
                return i
        return dz.fallback_bid_index(options)

    async def decide_play(seat, view, options):
        return dz.fallback_index(None, seat, options)
    cfg2, _ = dz.validate_config({"hands": hands_n})
    res = await dz.play_series(cfg2, decide_bid, decide_play,
                               events.append, rng=random.Random(seed))
    return res, events


res, events = asyncio.run(run_series())
ends = [e for e in events if e["type"] == "hand_end"]
check("D8a 跑满 3 局", len(ends) == 3, str(len(ends)))
check("D8b 每局得分零和且与倍数明细对得上",
      all(sum(e["scores"]) == 0
          and e["scores"][e["landlord"]] ==
          (2 * e["breakdown"]["unit"] if e["landlord_win"]
           else -2 * e["breakdown"]["unit"])
          for e in ends), str(ends[:1]))
check("D8c 总分 = 每局得分累计",
      all(res["totals"][s] == sum(e["scores"][s] for e in ends)
          for s in range(3)), str(res["totals"]))
check("D8d 终局总分和为 0", sum(res["totals"]) == 0)
acts = [e for e in events if e["type"] == "action"]
for hn in (1, 2, 3):
    played = sum(len(e["cards"].split()) for e in acts
                 if e["hand_no"] == hn and e["kind"] == "play")
    end = next(e for e in ends if e["hand_no"] == hn)
    check(f"D8e 第{hn}局张数守恒（已出 {played} + 剩余 "
          f"{sum(end['remaining'])} == 54）",
          played + sum(end["remaining"]) == 54)
landlords = [e for e in events if e["type"] == "landlord"]
check("D8f 每局都有地主且底牌 3 张入账",
      len(landlords) == 3
      and all(len(e["bottom"].split()) == 3 for e in landlords))
_se = next(e for e in events if e["type"] == "series_end")
check("D8g 终局总分榜与累计总分一致",
      all(r["score"] == res["totals"][r["seat"]] for r in _se["settlement"]))

# ---------- D9 全员不叫重发系列 ----------
async def run_all_pass():
    events = []

    async def decide_bid(seat, view, options):
        return dz.fallback_bid_index(options)   # 恒不叫

    async def decide_play(seat, view, options):
        return dz.fallback_index(None, seat, options)
    cfg2, _ = dz.validate_config({"hands": 1})
    res2 = await dz.play_series(cfg2, decide_bid, decide_play,
                                events.append, rng=random.Random(5))
    return res2, events


res2, events2 = asyncio.run(run_all_pass())
forced = [e for e in events2 if e["type"] == "forced_landlord"]
redeal_evs = [e for e in events2 if e["type"] == "redeal"]
check("D9a 恒不叫触发重发且达上限后强制地主",
      len(forced) == 1 and len(redeal_evs) == dz.MAX_REDEAL,
      str((len(forced), len(redeal_evs))))
check("D9b 强制地主后系列仍跑完、总分零和",
      len([e for e in events2 if e["type"] == "hand_end"]) == 1
      and sum(res2["totals"]) == 0, str(res2["totals"]))

# ---------- D10 兜底 ----------
st = make_state(first_bidder=0)
opts = st.legal_bid_options(0)
check("D10a 叫分兜底不叫", opts[dz.fallback_bid_index(opts)]["bid"] == 0)
st2 = force_playing(make_state(), landlord=0, bid_value=1, hands=[
    pad(H("♠3"), 20), pad(H("♠9 ♥K"), 17), pad(H("♣4"), 17)])
st2.last_play = cc.classify(H("♦5"), mode="doudizhu")
st2.last_seat = 0
st2.current = 1
opts2 = st2.legal_options(1)
idx2 = dz.fallback_index(None, 1, opts2)
min_main = min(o["play"].main for o in opts2
               if o["kind"] == "play" and not o["play"].is_bomb_like)
check("D10b 能管时兜底出最小可管（非炸弹最小主值）",
      opts2[idx2]["kind"] == "play" and not opts2[idx2]["play"].is_bomb_like
      and opts2[idx2]["play"].main == min_main, str(opts2[idx2]))
st2.last_play = cc.classify(H("小王 大王"), mode="doudizhu")
opts3 = st2.legal_options(1)
idx3 = dz.fallback_index(None, 1, opts3)
check("D10c 王炸在桌面兜底过牌", opts3[idx3]["kind"] == "pass")

# ---------- D11 呈现裁剪 ----------
big = dz.sort_hand(H("♠3 ♥3 ♦3 ♣3 ♠4 ♥4 ♦4 ♣5 ♠5 ♥6 ♦7 ♣8 ♠9 ♥10 ♦J ♣Q ♠K ♥A 小王 大王"))
st = force_playing(make_state(), landlord=0, bid_value=1, hands=[
    big, pad(H("♥3"), 17), pad(H("♣4"), 17)])
opts = st.legal_options(0)
check("D11a 大枚举被裁剪到 ≤40 个出牌选项",
      len([o for o in opts if o["kind"] == "play"]) <= dz.MAX_PRESENT,
      str(len(opts)))
check("D11b 裁剪后王炸仍保留",
      any(o["kind"] == "play" and o["play"].is_rocket for o in opts))
st.last_play = cc.classify(H("小王 大王"), mode="doudizhu")
st.last_seat = 1
st.current = 0
opts_r = st.legal_options(0)
check("D11c 王炸在桌面时只剩过牌选项",
      len(opts_r) == 1 and opts_r[0]["kind"] == "pass", str(opts_r))


# ---------- D12 设置项生效 ----------
print("D12 设置项")
_cfgx, _e = dz.validate_config({"shuffle": False, "landlord_mode": "rotate",
                                "bomb_double": False, "spring": False})
check("D12a 设置校验通过", not _e, str(_e))
check("D12b 非法地主模式报错",
      bool(dz.validate_config({"landlord_mode": "x"})[1]))


async def _run_cfg(cfg, seed, bid_fn=None):
    evs = []

    async def db(seat, view, options):
        if bid_fn is not None:
            return bid_fn(seat, options)
        return dz.fallback_bid_index(options)

    async def dp(seat, view, options):
        return dz.fallback_index(None, seat, options)

    res = await dz.play_series(cfg, db, dp, evs.append,
                               rng=random.Random(seed))
    return res, evs


# 不洗牌：首局牌序 = 有序牌组切片；同 seed 两跑全程可复现
_cfgns, _ = dz.validate_config({"shuffle": False, "hands": 2})
_r1, _e1 = asyncio.run(_run_cfg(_cfgns, 5))
_r2, _e2 = asyncio.run(_run_cfg(_cfgns, 5))
_d1 = [e for e in _e1 if e["type"] == "deal"]
_d2 = [e for e in _e2 if e["type"] == "deal"]
check("D12c 不洗牌同 seed 两跑牌序一致",
      [e["hands"] for e in _d1] == [e["hands"] for e in _d2]
      and [e["bottom"] for e in _d1] == [e["bottom"] for e in _d2])
_ordered, _obot = dz.deal_from(dz.new_deck())
check("D12d 不洗牌首局=有序牌组发牌",
      _d1[0]["hands"][0] == dz.cards_text(_ordered[0])
      and _d1[0]["bottom"] == dz.cards_text(_obot),
      str(_d1[0]["hands"][0]))
check("D12e 不洗牌事件标注", all(e["shuffle"] is False for e in _d1))
# 轮庄：4 局地主按座位 0,1,2,0 轮转
_cfgrot, _ = dz.validate_config({"landlord_mode": "rotate", "hands": 4})
_rr, _er = asyncio.run(_run_cfg(_cfgrot, 3))
_lords = [e["landlord"] for e in _er if e["type"] == "landlord"]
check("D12f 轮庄地主按座位轮转", _lords == [0, 1, 2, 0], str(_lords))
check("D12g 轮庄基础分 1 分",
      all(e["bid"] == 1 for e in _er if e["type"] == "landlord"))
# 抢地主：除首问外都抢 → 最后问的人抢得，grabs=2，倍数含抢夺
_seen_ask = []


def _grab_fn2(seat, options):
    _seen_ask.append(seat)
    want = len(_seen_ask) > 1          # 第一个问的不抢，之后都抢
    for i, o in enumerate(options):
        if o.get("kind") == "grab" and o["grab"] == want:
            return i
    return dz.fallback_bid_index(options)


_cfgg, _ = dz.validate_config({"landlord_mode": "grab", "hands": 1})
_rg, _eg = asyncio.run(_run_cfg(_cfgg, 6, bid_fn=_grab_fn2))
_gl = [e for e in _eg if e["type"] == "landlord"]
check("D12h 抢地主最后抢者得地主",
      _gl and _gl[0]["grabs"] == 2
      and _gl[0]["landlord"] == _seen_ask[-1], str(_gl))
_ge = [e for e in _eg if e["type"] == "hand_end"]
check("D12i 抢夺进倍数（×2）",
      _ge and _ge[0]["breakdown"]["grabs"] == 2
      and _ge[0]["breakdown"]["multiplier"] % 2 == 0, str(_ge[:1]))
# 炸弹翻倍关 / 春天关：HandState 级验证倍数构成
_hands, _bottom = dz.deal(random.Random(1))
_st = dz.HandState(_hands, _bottom, 0, {"bomb_double": False,
                                        "spring": False})
_st.designate_landlord(0)
_st.bomb_count = 1
_st.over = True
_st.winner = 0
_st.played_count = [20, 0, 0]      # 农民全程没出牌：本是春天局面
_bd = _st.breakdown()
check("D12j 炸弹翻倍关+春天关倍数=1",
      _bd["multiplier"] == 1 and _bd["spring"] is False, str(_bd))
_st2 = dz.HandState(_hands, _bottom, 0, {})
_st2.designate_landlord(0)
_st2.bomb_count = 1
_st2.over = True
_st2.winner = 0
_st2.played_count = [20, 0, 0]
_bd2 = _st2.breakdown()
check("D12k 开关默认开倍数=4（炸弹+春天）",
      _bd2["multiplier"] == 4 and _bd2["spring"] is True, str(_bd2))


print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
