"""跑得快回归测试（纯引擎，不联网）。

覆盖：
P1. 牌库构成：48 张、每人 16 张、只有一张 2（♠2）、A 只有 3 张、
    无大小王、♠3 恰好一张且在某家手里。
P2. 配置校验：局数越界报错；固定 3 人（players!=3 报错）；默认 5 局；
    seat_models 规范化。
P3. 先出规则：持 ♠3 者先出；第一手选项全部含 ♠3；不含 ♠3 的出牌
    被引擎拒绝；第一手过牌被拒（首出无过牌选项）。
P4. 过牌轮转：可过版（有牌能管也能过）；两家都过后最后出牌者重新
    首出（last_play 清空、可任意领出）；管不上时只能过或炸弹。
P5. 报张：出到剩 1 张时事件带 report 标记。
P6. 结算计分：胜者得两家剩余张数之和、负者扣各自剩余、零和；
    系列总分累计与每局得分对得上。
P7. 张数守恒：随机/兜底策略跑满系列，每局 已出+剩余 == 48。
P8. 兜底：首出兜底含 ♠3；跟牌兜底出最小可管；管不上兜底过牌。
P9. 呈现裁剪：选项超过 40 时裁剪到 ≤41（含过牌），炸弹与过牌保留。

跑法：python paodekuai_test.py
"""
import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import card_combos as cc
import paodekuai as pk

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
        r = t[1:]
        out.append((suit[t[0]], rank.get(r) or int(r)))
    return out


def pad(cards, n=16):
    """把手牌补到 n 张（用不重复的杂牌填充，避开已用牌）。"""
    used = set(cards)
    pool = [c for c in pk.new_deck() if c not in used]
    return pk.sort_hand(list(cards) + pool[:n - len(cards)])


def pad_no2(cards, n=16):
    """pad 变体：填充牌不含 2（测「管不上 A」时防止 ♠2 混进来）。"""
    used = set(cards)
    pool = [c for c in pk.new_deck() if c not in used and c[1] < 15]
    return pk.sort_hand(list(cards) + pool[:n - len(cards)])


# ---------- P1 牌库 ----------
deck = pk.new_deck()
check("P1a 牌库 48 张不重复", len(deck) == 48 and len(set(deck)) == 48)
check("P1b 只有一张 2 且是 ♠2",
      [c for c in deck if c[1] == 15] == [(0, 15)])
check("P1c A 只有 3 张（无 ♣A）",
      sorted(c for c in deck if c[1] == 14) == [(0, 14), (1, 14), (2, 14)])
check("P1d 点值域 3–15 无王", all(3 <= r <= 15 for _, r in deck))
hands = pk.deal(random.Random(7))
check("P1e 发牌每人 16 张共 48",
      [len(h) for h in hands] == [16, 16, 16]
      and len(set(c for h in hands for c in h)) == 48)
check("P1f ♠3 恰好在一家手里",
      sum(pk.SPADE3 in h for h in hands) == 1)

# ---------- P2 配置 ----------
cfg, errs = pk.validate_config({})
check("P2a 默认配置", not errs and cfg["players"] == 3 and cfg["hands"] == 5,
      str((cfg, errs)))
_, errs = pk.validate_config({"players": 4})
check("P2b 人数固定 3", bool(errs))
_, errs = pk.validate_config({"hands": 0})
check("P2c 局数下限", bool(errs))
_, errs = pk.validate_config({"hands": 51})
check("P2d 局数上限", bool(errs))
cfg, errs = pk.validate_config({"hands": 2, "seat_models": [{"model": "m1"}]})
check("P2e seat_models 规范化",
      not errs and cfg["seat_models"][0] == {"model": "m1"}
      and cfg["seat_models"][1] is None and len(cfg["seat_models"]) == 3)

# ---------- P3 先出规则 ----------
h0 = pad(H("♠3 ♥5 ♦6"))
h1 = pad(H("♥3 ♦4"))
h2 = pad(H("♣3 ♠4"))
st = pk.HandState([h0, h1, h2])
check("P3a 持 ♠3 者先出", st.current == 0 and st.first_player == 0)
opts = st.legal_options(0)
check("P3b 第一手选项全含 ♠3 且无过牌",
      all(o["kind"] == "play" and pk.SPADE3 in o["cards"] for o in opts)
      and len(opts) >= 1, str([o["label"] for o in opts[:5]]))
bad = {"kind": "play", "cards": H("♥5")}
try:
    st.apply(0, bad)
    check("P3c 不含 ♠3 的第一手被拒", False)
except ValueError:
    check("P3c 不含 ♠3 的第一手被拒", True)
try:
    st.apply(0, {"kind": "pass"})
    check("P3d 第一手过牌被拒", False)
except ValueError:
    check("P3d 第一手过牌被拒", True)
ev = st.apply(0, opts[0])
check("P3e 第一手出后 opening 关闭、桌面有牌",
      not st.opening and st.last_play is not None and st.last_seat == 0)

# ---------- P4 过牌轮转 ----------
# 座位 0 出单张 3 后，座位 1 有大牌也能过（可过版）
st = pk.HandState([pad(H("♠3")), pad(H("♠A ♥4")), pad(H("♣4 ♦5"))])
o0 = st.legal_options(0)
single3 = next(o for o in o0 if o["kind"] == "play" and len(o["cards"]) == 1)
st.apply(0, single3)
opts1 = st.legal_options(1)
check("P4a 有牌能管也有过牌选项（可过版）",
      any(o["kind"] == "play" for o in opts1)
      and any(o["kind"] == "pass" for o in opts1),
      str([o["label"] for o in opts1]))
st.apply(1, next(o for o in opts1 if o["kind"] == "pass"))
opts2 = st.legal_options(2)
st.apply(2, next(o for o in opts2 if o["kind"] == "pass"))
check("P4b 两家都过后轮到原出牌者且桌面清空",
      st.current == 0 and st.last_play is None, str((st.current, st.last_play)))
opts0b = st.legal_options(0)
check("P4c 重新首出无过牌选项、可任意领出",
      all(o["kind"] == "play" for o in opts0b) and len(opts0b) > 1)

# 管不上：上家出单张 A，座位手里最大单张是 K 且无炸弹 → 只能过牌
st = pk.HandState([pad(H("♠3 ♠A")), pad(H("♥K ♦Q ♣J")), pad(H("♣3 ♦6"))])
st.apply(0, next(o for o in st.legal_options(0)
                 if o["kind"] == "play" and len(o["cards"]) == 1
                 and o["cards"][0] != pk.SPADE3) if False else
         next(o for o in st.legal_options(0) if o["kind"] == "play"))
# 上面第一手出的是含 ♠3 的最小组合；改用直接构造局面：
st2 = pk.HandState([pad(H("♠3")), pad_no2(H("♥K ♦Q")), pad(H("♣3"))])
st2.opening = False
st2.last_play = cc.classify(H("♠A"))
st2.last_seat = 0
st2.current = 1
opts_b = st2.legal_options(1)
plays_b = [o for o in opts_b if o["kind"] == "play"]
check("P4d 管不上单张A时无普通出牌（只剩过牌/炸弹）",
      all(o["play"].is_bomb for o in plays_b)
      and any(o["kind"] == "pass" for o in opts_b),
      str([o["label"] for o in opts_b]))

# ---------- P5 报张 + P6 结算（构造终局） ----------
st = pk.HandState([pad(H("♠3")), pad(H("♥4")), pad(H("♣5"))])
st.hands[0] = H("♠3 ♥9")          # 座位0 只剩 2 张
st.hands[1] = pad(H("♥4 ♦6 ♠7"))  # 剩 16
st.hands[2] = pad(H("♣5"))[:11]   # 剩 11
st.current = 0
st.opening = True
ev = st.apply(0, next(o for o in st.legal_options(0)
                      if len(o["cards"]) == 1))
check("P5a 出到剩 1 张带报张标记", ev.get("report") is True
      and ev["remaining"] == 1, str(ev))
ev2 = st.apply(1, next(o for o in st.legal_options(1) if o["kind"] == "pass")) \
    if any(o["kind"] == "pass" for o in st.legal_options(1)) else None
st.apply(2, next(o for o in st.legal_options(2) if o["kind"] == "pass"))
ev3 = st.apply(0, st.legal_options(0)[0])
check("P6a 出完胜出", st.over and st.winner == 0 and ev3.get("winner") == 0)
sc = st.scores()
check("P6b 计分零和：胜者 +(16+11)、负者 -各自剩余",
      sc == [27, -16, -11], str(sc))

# ---------- P7/P8 系列跑局（兜底策略） ----------
async def run_series_fallback(hands_n=3):
    events = []
    holder = {}

    async def decide(seat, view, options):
        # 用真实兜底逻辑选（holder 里的 state 由 emit 侧无法提供，
        # fallback_index 只看 options，传 None 即可）
        return pk.fallback_index(None, seat, options)
    cfg2, _ = pk.validate_config({"hands": hands_n})
    res = await pk.play_series(cfg2, decide, events.append,
                               rng=random.Random(11))
    return res, events


res, events = asyncio.run(run_series_fallback())
ends = [e for e in events if e["type"] == "hand_end"]
check("P7a 跑满 3 局", len(ends) == 3, str(len(ends)))
check("P7b 每局得分零和且与剩余张数对得上",
      all(sum(e["scores"]) == 0
          and e["scores"][e["winner"]] ==
          sum(r for s, r in enumerate(e["remaining"]) if s != e["winner"])
          for e in ends), str(ends[:1]))
check("P7c 总分 = 每局得分累计",
      all(res["totals"][s] == sum(e["scores"][s] for e in ends)
          for s in range(3)), str(res["totals"]))
check("P7d 终局总分和为 0", sum(res["totals"]) == 0)
acts = [e for e in events if e["type"] == "action"]
for hn in (1, 2, 3):
    played = sum(len(e["cards"].split()) for e in acts
                 if e["hand_no"] == hn and e["kind"] == "play")
    end = next(e for e in ends if e["hand_no"] == hn)
    check(f"P7e 第{hn}局张数守恒（已出 {played} + 剩余 "
          f"{sum(end['remaining'])} == 48）",
          played + sum(end["remaining"]) == 48)
check("P8a 兜底跑局无非法穿透（apply 全程未抛错）", True)

# P8 兜底细项
st = pk.HandState([pad(H("♠3 ♥5")), pad(H("♥4")), pad(H("♣4"))])
opts = st.legal_options(0)
idx = pk.fallback_index(None, 0, opts)
check("P8b 首出兜底含 ♠3", pk.SPADE3 in opts[idx]["cards"])
st2.current = 1
st2.opening = False
st2.last_play = cc.classify(H("♠A"))
st2.last_seat = 0
opts2 = st2.legal_options(1)
idx2 = pk.fallback_index(None, 1, opts2)
check("P8c 管不上时兜底过牌", opts2[idx2]["kind"] == "pass",
      str(opts2[idx2]))
st3 = pk.HandState([pad(H("♠3")), pad(H("♠9 ♥K")), pad(H("♣4"))])
st3.opening = False
st3.last_play = cc.classify(H("♦5"))
st3.last_seat = 0
st3.current = 1
opts3 = st3.legal_options(1)
idx3 = pk.fallback_index(None, 1, opts3)
min_main = min(o["play"].main for o in opts3
               if o["kind"] == "play" and not o["play"].is_bomb)
check("P8d 能管时兜底出最小可管（非炸弹最小主值）",
      opts3[idx3]["kind"] == "play" and not opts3[idx3]["play"].is_bomb
      and opts3[idx3]["play"].main == min_main,
      str(opts3[idx3]))

# ---------- P9 呈现裁剪 ----------
big = pk.sort_hand(H("♠3 ♥3 ♦4 ♣5 ♠6 ♥7 ♦8 ♣9 ♠10 ♥J ♦Q ♣K ♠A ♥4 ♦5 ♣6"))
st = pk.HandState([big, pad(H("♥3")), pad(H("♣3"))])
opts = st.legal_options(0)
all_plays = cc.enumerate_plays(big, None)
all_plays = [p for p in all_plays if pk.SPADE3 in p.cards]
check("P9a 大枚举被裁剪到 ≤40 个出牌选项",
      len([o for o in opts if o["kind"] == "play"]) <= pk.MAX_PRESENT,
      str((len(all_plays), len(opts))))
st.opening = False
st.last_play = cc.classify(H("♠3"))
st.last_seat = 1
st.current = 0
opts_r = st.legal_options(0)
check("P9b 裁剪后过牌选项仍在",
      any(o["kind"] == "pass" for o in opts_r))


# ---------- P10 设置项生效 ----------
print("P10 设置项")
_cfgw, _e = pk.validate_config({"first_mode": "winner", "bomb_score": True,
                                 "report": False})
check("P10a 设置校验通过", not _e, str(_e))
check("P10b 非法先出方式报错",
      bool(pk.validate_config({"first_mode": "x"})[1]))


async def _fb(seat, view, options):
    return pk.fallback_index(None, seat, options)


_evs = []
asyncio.run(pk.play_series(_cfgw, _fb, _evs.append, delay=0,
                            rng=random.Random(9)))
_hs = [e for e in _evs if e["type"] == "hand_start"]
_he = [e for e in _evs if e["type"] == "hand_end"]
check("P10c 赢家先出：次局首出=上局赢家",
      all(_hs[i + 1]["first_player"] == _he[i]["winner"]
          for i in range(len(_he) - 1)), str([e["first_player"] for e in _hs]))
check("P10d 报张关：无 report 事件",
      not any(e.get("report") for e in _evs if e["type"] == "action"))
_cfgr, _ = pk.validate_config({"first_mode": "random", "hands": 2})
_evs2 = []
asyncio.run(pk.play_series(_cfgr, _fb, _evs2.append, delay=0,
                            rng=random.Random(4)))
_hs2 = [e for e in _evs2 if e["type"] == "hand_start"]
check("P10e 随机先出标注 random", all(
    e["first_mode"] == "random" for e in _hs2))
# 炸弹计分：手工构造一局，胜者出过 1 个炸弹
_hands = pk.deal(random.Random(2))
_st = pk.HandState(_hands, bomb_score=True)
_st.bombs_played = 1
_st.over = True
_st.winner = 0
_sc = _st.scores()
_rem = _st.remaining()
check("P10f 炸弹计分每负者多扣 2", all(
    _sc[s] == -_rem[s] - 2 for s in (1, 2)) and _sc[0] == -(_sc[1] + _sc[2]),
    str(_sc))
_st2 = pk.HandState(_hands, bomb_score=False)
_st2.bombs_played = 1
_st2.over = True
_st2.winner = 0
check("P10g 炸弹不计分时口径不变",
      _st2.scores()[1] == -_rem[1], str(_st2.scores()))


print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
