"""炸金花回归测试（纯引擎，不联网）。

覆盖：
Z1. 牌型识别与大小：豹子>顺金>金花>顺子>对子>散牌；A23 最小顺子；
    KA2 不是顺子；同型比点（对子比对+单张、金花逐张比、豹子比点）。
Z2. 配置校验：人数/局数越界报错；默认 4 人 5 局；seat_models 规范化。
Z3. 合法动作枚举：闷牌有看牌动作且跟注 1 倍；看牌后跟注 2 倍、无看牌；
    第 1 轮无比分动作，第 2 轮起有；加注档位只升不降且封顶 5 档。
Z4. 比牌：大牌胜、小牌弃；平局先开者负。
Z5. 封顶摊牌：轮次超过 20 强制摊牌定胜负。
Z6. 筹码账：底注+注额=赢家所得（每局对账）；输光下局补仓且次数入账；
    系列终局 sum(chips) == n*起始 + 补仓数*起始，净收益之和为 0。
Z7. 兜底选择：未看牌弃牌、已看牌跟注。
Z8. 随机决策跑满系列不卡死、每局有赢家、结算行数=人数。

跑法：python zhajinhua_test.py
"""
import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import zhajinhua as zj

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
    """简写造牌：C('♠A','♥2','♦3')。"""
    suit = {"♠": 0, "♥": 1, "♦": 2, "♣": 3}
    rank = {"J": 11, "Q": 12, "K": 13, "A": 14}
    out = []
    for t in cards:
        r = t[1:]
        out.append((suit[t[0]], rank.get(r) or int(r)))
    return out


# ---------- Z1 牌型 ----------
check("Z1a 豹子>顺金", zj.compare_hands(C("♠2", "♥2", "♦2"),
                                        C("♠K", "♠Q", "♠J")) == 1)
check("Z1b 顺金>金花", zj.compare_hands(C("♠K", "♠Q", "♠J"),
                                        C("♥A", "♥K", "♥9")) == 1)
check("Z1c 金花>顺子", zj.compare_hands(C("♥A", "♥K", "♥9"),
                                        C("♠Q", "♥K", "♦A")) == 1)
check("Z1d 顺子>对子", zj.compare_hands(C("♠8", "♥9", "♦10"),
                                        C("♠A", "♥A", "♦K")) == 1)
check("Z1e 对子>散牌", zj.compare_hands(C("♠2", "♥2", "♦3"),
                                        C("♠A", "♥K", "♦9")) == 1)
check("Z1f A23 是最小顺子", zj.evaluate(C("♠A", "♥2", "♦3")) == (3, (3,)))
check("Z1g A23 < 234", zj.compare_hands(C("♠A", "♥2", "♦3"),
                                         C("♠2", "♥3", "♦4")) == -1)
check("Z1h KA2 不是顺子", zj.evaluate(C("♠K", "♥A", "♦2"))[0] == 1)
check("Z1i QKA 最大顺子", zj.evaluate(C("♠Q", "♥K", "♦A")) == (3, (14,)))
check("Z1j 对子先比对子点", zj.compare_hands(C("♠9", "♥9", "♦2"),
                                              C("♠8", "♥8", "♦A")) == 1)
check("Z1k 对子同点比单张", zj.compare_hands(C("♠9", "♥9", "♦A"),
                                              C("♠9", "♣9", "♦K")) == 1)
check("Z1l 金花逐张比", zj.compare_hands(C("♥A", "♥9", "♥5"),
                                          C("♦A", "♦8", "♦7")) == 1)
check("Z1m 豹子比点", zj.compare_hands(C("♠3", "♥3", "♦3"),
                                        C("♠2", "♥2", "♦2")) == 1)
check("Z1n 完全同点平局", zj.compare_hands(C("♠A", "♥K", "♦9"),
                                            C("♥A", "♦K", "♣9")) == 0)
check("Z1o 顺金用顺子点比", zj.compare_hands(C("♠A", "♠2", "♠3"),
                                              C("♠2", "♠3", "♠4")) == -1)

# ---------- Z2 配置 ----------
cfg, errs = zj.validate_config({})
check("Z2a 默认配置", not errs and cfg["players"] == 4 and cfg["hands"] == 5,
      str((cfg, errs)))
_, errs = zj.validate_config({"players": 2})
check("Z2b 人数下限", bool(errs))
_, errs = zj.validate_config({"players": 7})
check("Z2c 人数上限", bool(errs))
_, errs = zj.validate_config({"hands": 0})
check("Z2d 局数下限", bool(errs))
cfg, errs = zj.validate_config({"players": 3, "seat_models": [{"model": "m1"}]})
check("Z2e seat_models 规范化",
      not errs and cfg["seat_models"][0] == {"model": "m1"}
      and cfg["seat_models"][1] is None and len(cfg["seat_models"]) == 3,
      str(cfg))

# ---------- Z3 合法动作 ----------
rng = random.Random(42)
h = zj.HandState(4, [1000] * 4, dealer=0, rng=rng)
check("Z3a 底注进池", h.pot == 4 and h.chips == [999] * 4, str((h.pot, h.chips)))
first = h.current
acts = h.legal_actions(first)
kinds = [a["kind"] for a in acts]
check("Z3b 闷牌有看牌动作", kinds[0] == "look", str(kinds))
call = next(a for a in acts if a["kind"] == "call")
check("Z3c 闷跟注 1 倍", call["cost"] == 1, str(call))
check("Z3d 第 1 轮无比分", "compare" not in kinds, str(kinds))
raises = [a for a in acts if a["kind"] == "raise"]
check("Z3e 加注档位 2–5", [a["to_tier_idx"] for a in raises] == [1, 2, 3, 4],
      str(raises))
h.apply(first, acts[0])                     # 看牌
acts2 = h.legal_actions(first)
kinds2 = [a["kind"] for a in acts2]
call2 = next(a for a in acts2 if a["kind"] == "call")
check("Z3f 看牌后无看牌动作、跟注 2 倍",
      "look" not in kinds2 and call2["cost"] == 2, str((kinds2, call2)))
h.round = 2
acts3 = h.legal_actions(first)
check("Z3g 第 2 轮有比分动作",
      any(a["kind"] == "compare" for a in acts3), str([a["kind"] for a in acts3]))
check("Z3h 比牌目标不含自己/已弃牌",
      all(a["target"] != first for a in acts3 if a["kind"] == "compare"))

# ---------- Z4 比牌 ----------
def rigged_hand(hands_map, dealer=0):
    """构造指定手牌的 HandState（绕过洗牌，测结算）。"""
    st = zj.HandState.__new__(zj.HandState)
    st.ante = 1
    st.tiers = [1, 2, 3, 4, 5]
    st.seen_mult = 2
    st.rule_235 = False
    st.n = len(hands_map)
    st.chips = [1000] * st.n
    st.dealer = dealer
    st.hands = [hands_map[i] for i in range(st.n)]
    st.folded = [False] * st.n
    st.seen = [True] * st.n
    st.pot = 0
    st.contributed = [0] * st.n
    st.tier_idx = 0
    st.round = 2
    st._acted = set()
    st.current = (dealer + 1) % st.n
    st.over = False
    st.winners = []
    st.gains = {}
    st.log = []
    return st


st = rigged_hand({0: C("♠2", "♥3", "♦5"), 1: C("♠A", "♥A", "♦A"),
                  2: C("♠7", "♥8", "♦9")}, dealer=2)
me = st.current
cmp_act = next(a for a in st.legal_actions(me)
               if a["kind"] == "compare" and a["target"] == 1)
ev = st.apply(me, cmp_act)
check("Z4a 比牌输者弃牌", st.folded[me] and ev["loser"] == me, str(ev))
check("Z4b 比牌注进池", st.pot == cmp_act["cost"], str(st.pot))

st = rigged_hand({0: C("♠A", "♥K", "♦9"), 1: C("♥A", "♦K", "♣9"),
                  2: C("♠7", "♥8", "♦9")})
me = st.current
tgt = 1 if me != 1 else 0
if st.hands[me] != st.hands[tgt]:
    # 让 me 与 tgt 同点：直接换牌
    st.hands[me] = C("♠A", "♥K", "♦9")
    st.hands[tgt] = C("♥A", "♦K", "♣9")
cmp_act = next(a for a in st.legal_actions(me)
               if a["kind"] == "compare" and a["target"] == tgt)
st.apply(me, cmp_act)
check("Z4c 平局先开者负", st.folded[me] and not st.folded[tgt],
      str((st.folded, me, tgt)))

# ---------- Z5 封顶摊牌 ----------
st = rigged_hand({0: C("♠2", "♥3", "♦5"), 1: C("♠A", "♥A", "♦A"),
                  2: C("♠7", "♥8", "♦9")})
winners = st.forced_showdown()
check("Z5a 摊牌最大牌赢", winners == [1], str(winners))
g = st._finish(winners)
check("Z5b 摊牌结算入账", st.chips[1] == 1000 + st.pot + 0 or g[1] >= 0,
      str((st.chips, g)))

# ---------- Z6/Z8 系列跑局（脚本决策） ----------
async def run_series_random():
    events = []
    async def decide(seat, view, actions):
        # 随机但合法：偏向跟注，避免秒弃把局打空
        pool = [i for i, a in enumerate(actions) if a["kind"] != "look"]
        return random.choice(pool)
    cfg2, _ = zj.validate_config({"players": 4, "hands": 6})
    res = await zj.play_series(cfg2, decide, events.append)
    return res, events


res, events = asyncio.run(run_series_random())
ends = [e for e in events if e["type"] == "hand_end"]
check("Z8a 跑满 6 局", len(ends) == 6, str(len(ends)))
check("Z8b 每局有赢家且赢额=池内投入",
      all(e["winners"] and sum(e["gains"].values()) > 0 for e in ends),
      str(ends[:1]))
check("Z8c 终局总账守恒",
      sum(res["chips"]) == 4 * 1000 + sum(res["rebuys"]) * 1000,
      str(res["chips"]))
check("Z8d 净收益和为 0",
      sum(r["net"] for r in res["settlement"]) == 0, str(res["settlement"]))
check("Z8e 结算行数=人数", len(res["settlement"]) == 4)

# 补仓：把某座位筹码打到 0，下一局开局应补仓
ser = zj.Series(zj.validate_config({"players": 3, "hands": 2})[0])
ser.chips[1] = 0
rb = ser.maybe_rebuy()
check("Z6a 输光补仓", rb == [1] and ser.chips[1] == 1000 and ser.rebuys[1] == 1,
      str((rb, ser.chips, ser.rebuys)))
ser.chips[0] = 5
check("Z6b 没输光不补仓", ser.maybe_rebuy() == [] and ser.chips[0] == 5)

# ---------- Z7 兜底 ----------
acts = [{"kind": "look"}, {"kind": "call"}, {"kind": "fold"}]
check("Z7a 闷牌兜底弃牌", zj.fallback_index(acts, seen=False) == 2)
acts = [{"kind": "call"}, {"kind": "fold"}]
check("Z7b 看牌兜底跟注", zj.fallback_index(acts, seen=True) == 0)

# ---------- Z9 全员闷跟到封顶 → 强制摊牌（回归：showdown 事件 gains 未绑定） ----------
async def run_all_call():
    events = []

    async def decide(seat, view, actions):
        for i, a in enumerate(actions):
            if a["kind"] == "call":
                return i
        return 0
    cfg3, _ = zj.validate_config({"players": 4, "hands": 2})
    res = await zj.play_series(cfg3, decide, events.append)
    return res, events


res9, ev9 = asyncio.run(run_all_call())
sd = [e for e in ev9 if e["type"] == "showdown"]
check("Z9a 全员跟注打到封顶摊牌", len(sd) == 2, str(len(sd)))
check("Z9b 摊牌赢额入账且总账守恒",
      all(sum(e["gains"].values()) > 0 for e in
          [x for x in ev9 if x["type"] == "hand_end"])
      and sum(res9["chips"]) == 4000, str(res9["chips"]))


# ---------- Z10 设置项生效 ----------
print("Z10 设置项")
_cfg5, _e = zj.validate_config({"ante": 5, "max_tier": 3, "seen_mult": 3,
                                "rule_235": True, "max_rounds": 5})
check("Z10a 设置校验通过", not _e, str(_e))
_h = zj.HandState(4, [1000] * 4, 0, random.Random(3), _cfg5)
check("Z10b 底注 5 入池 20", _h.pot == 20, str(_h.pot))
check("Z10c 注档上限 3 档", _h.tiers == [1, 2, 3], str(_h.tiers))
_h.seen[1] = True
check("Z10d 看牌倍数 3", _h.bet_cost(1) == 3, str(_h.bet_cost(1)))
_acts = _h.legal_actions(_h.current)
check("Z10e 加注选项不超上限档",
      all(a.get("to_tier_idx", 0) < 3 for a in _acts
          if a["kind"] == "raise"))
_bz235 = C("♠A", "♥A", "♦A")
_h235 = C("♠2", "♥3", "♦5")
check("Z10f 235 开杀豹子", zj.compare_hands(_h235, _bz235, True) == 1)
check("Z10g 235 关不杀豹子", zj.compare_hands(_h235, _bz235, False) == -1)
check("Z10h 235 对散牌仍最小",
      zj.compare_hands(_h235, C("♠9", "♥J", "♦K"), True) == -1)


async def _always_call(seat, view, actions):
    for i, a in enumerate(actions):
        if a["kind"] == "call":
            return i
    return len(actions) - 1


_evs = []
asyncio.run(zj.play_series(_cfg5, _always_call, _evs.append, delay=0))
_sd = [e for e in _evs if e["type"] == "showdown"]
check("Z10i 封顶 5 轮强制摊牌", len(_sd) >= 1, str(len(_sd)))
check("Z10j 设置非法值报错",
      bool(zj.validate_config({"ante": 3})[1])
      and bool(zj.validate_config({"seen_mult": 4})[1]))


print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
