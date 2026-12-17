"""共享牌型引擎 card_combos 回归测试（纯引擎，不联网）。

覆盖：
C1. 牌型识别正例：单张/对子/三张/三带一/三带二/顺子/连对/飞机（不带/
    带单/带对）/炸弹。
C2. 牌型识别反例：顺子含 2、顺子不足 5 张、连对不足 3 对、飞机机身
    不连续、三带一冒充三带二、四张杂牌、空牌。
C3. 管上比较：同型比主值、长度不一致不能管、异型不能管、炸弹管一切、
    非炸弹管不了炸弹、炸弹之间比点、首出（last=None）任意合法可出。
C4. 枚举：首出枚举包含指定的顺子/连对/飞机/三带一/三带二/炸弹；
    跟牌枚举每一组都 classify 合法且能管上 last_play；枚举去重。
C5. with_wings=False 时带翅膀飞机不识别、不枚举。

跑法：python card_combos_test.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import card_combos as cc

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
    """简写造牌：H('♠3 ♥3 ♦4') -> [(0,3),(1,3),(2,4)]。点：J/Q/K/A/2。"""
    suit = {"♠": 0, "♥": 1, "♦": 2, "♣": 3}
    rank = {"J": 11, "Q": 12, "K": 13, "A": 14, "2": 15}
    out = []
    for t in text.split():
        r = t[1:]
        out.append((suit[t[0]], rank.get(r) or int(r)))
    return out


def P(text, **kw):
    return cc.classify(H(text), **kw)


# ---------- C1 识别正例 ----------
check("C1a 单张", (p := P("♠3")) and p.type == "single" and p.main == 3)
check("C1b 对子", (p := P("♠K ♥K")) and p.type == "pair" and p.main == 13)
check("C1c 三张", (p := P("♠7 ♥7 ♦7")) and p.type == "triple" and p.main == 7)
check("C1d 三带一", (p := P("♠7 ♥7 ♦7 ♣9")) and p.type == "triple_one"
      and p.main == 7 and p.length == 4)
check("C1e 三带二", (p := P("♠7 ♥7 ♦7 ♣9 ♦9")) and p.type == "triple_two"
      and p.main == 7 and p.length == 5)
check("C1f 顺子5", (p := P("♠3 ♥4 ♦5 ♣6 ♠7")) and p.type == "straight"
      and p.main == 7 and p.groups == 5)
check("C1g 顺子到A", (p := P("♠10 ♥J ♦Q ♣K ♠A")) and p.type == "straight"
      and p.main == 14)
check("C1h 连对", (p := P("♠3 ♥3 ♦4 ♣4 ♠5 ♥5")) and p.type == "pair_chain"
      and p.main == 5 and p.groups == 3)
check("C1i 飞机不带", (p := P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4")) and p.type == "plane"
      and p.main == 4 and p.groups == 2)
check("C1j 飞机带单", (p := P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣9"))
      and p.type == "plane_one" and p.main == 4 and p.groups == 2)
check("C1k 飞机带对", (p := P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣7 ♠9 ♥9"))
      and p.type == "plane_two" and p.main == 4 and p.groups == 2)
check("C1l 炸弹", (p := P("♠8 ♥8 ♦8 ♣8")) and p.type == "bomb"
      and p.is_bomb and p.main == 8)
check("C1m 2 是最大单张", (p := P("♠2")) and p.main == 15)

# ---------- C2 识别反例 ----------
check("C2a 顺子含2非法", P("♠J ♥Q ♦K ♣A ♠2") is None)
check("C2b 顺子4张非法", P("♠3 ♥4 ♦5 ♣6") is None)
check("C2c 顺子断档非法", P("♠3 ♥4 ♦5 ♣6 ♠8") is None)
check("C2d 连对2对非法", P("♠3 ♥3 ♦4 ♣4") is None)
check("C2e 连对含2非法", P("♠K ♥K ♦A ♣A ♠2 ♥2") is None)
check("C2f 飞机机身不连续", P("♠3 ♥3 ♦3 ♣5 ♠5 ♥5") is None)
check("C2g 三带一不是三带二", (p := P("♠7 ♥7 ♦7 ♣9 ♦10")) is None)
check("C2h 四张杂牌非法", P("♠3 ♥4 ♦5 ♣6") is None and P("♠3 ♥3 ♦4 ♣5") is None)
check("C2i 空牌非法", cc.classify([]) is None)
check("C2j 两张杂牌非法", P("♠3 ♥4") is None)
check("C2k 飞机带单翅膀数不对", P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7") is None)
check("C2l 飞机带对翅膀混单", P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣7 ♠9 ♦10") is None)

# ---------- C3 管上比较 ----------
single5, single6 = P("♠5"), P("♠6")
check("C3a 单张比点", cc.can_beat(single6, single5)
      and not cc.can_beat(single5, single6))
check("C3b 首出任意可出", cc.can_beat(single5, None))
pair9, pair10 = P("♠9 ♥9"), P("♠10 ♥10")
check("C3c 对子比点", cc.can_beat(pair10, pair9)
      and not cc.can_beat(pair9, pair10))
check("C3d 异型不能管", not cc.can_beat(pair10, single5)
      and not cc.can_beat(single6, pair9))
st5 = P("♠3 ♥4 ♦5 ♣6 ♠7")
st6 = P("♠4 ♥5 ♦6 ♣7 ♠8")
st6long = P("♠3 ♥4 ♦5 ♣6 ♠7 ♥8")
check("C3e 顺子同长比主值", cc.can_beat(st6, st5) and not cc.can_beat(st5, st6))
check("C3f 顺子长度不一致不能管", not cc.can_beat(st6long, st5)
      and not cc.can_beat(st5, st6long))
bomb3, bomb9 = P("♠3 ♥3 ♦3 ♣3"), P("♠9 ♥9 ♦9 ♣9")
check("C3g 炸弹管一切非炸弹", cc.can_beat(bomb3, st6long)
      and cc.can_beat(bomb3, pair10))
check("C3h 非炸弹管不了炸弹", not cc.can_beat(st6, bomb3)
      and not cc.can_beat(pair10, bomb3))
check("C3i 炸弹比点", cc.can_beat(bomb9, bomb3) and not cc.can_beat(bomb3, bomb9))
t1a, t1b = P("♠7 ♥7 ♦7 ♣3"), P("♠8 ♥8 ♦8 ♣3")
check("C3j 三带一比三张点（翅膀不比）",
      cc.can_beat(t1b, t1a) and not cc.can_beat(t1a, t1b))
pl_a = P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4")
pl_b = P("♠4 ♥4 ♦4 ♣5 ♠5 ♥5")
pl_c = P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦5 ♣5 ♠5")  # 3 组飞机
check("C3k 飞机同组数比主值", cc.can_beat(pl_b, pl_a)
      and not cc.can_beat(pl_a, pl_b))
check("C3l 飞机组数不同不能管", not cc.can_beat(pl_c, pl_a))

# ---------- C4 枚举 ----------
hand = H("♠3 ♥3 ♦3 ♣3 ♠4 ♥4 ♦4 ♣5 ♠5 ♥6 ♦7 ♣8 ♠9 ♥10 ♦J ♣Q")
plays = cc.enumerate_plays(hand, None)
rank_sets = [tuple(sorted(r for _, r in p.cards)) for p in plays]
check("C4a 枚举去重", len(rank_sets) == len(set(
    (p.type, rs) for p, rs in zip(plays, rank_sets))))
check("C4b 首出枚举含顺子 34567",
      any(p.type == "straight" and tuple(sorted(r for _, r in p.cards))
          == (3, 4, 5, 6, 7) for p in plays))
check("C4c 首出枚举含连对 334455",
      any(p.type == "pair_chain" and tuple(sorted(r for _, r in p.cards))
          == (3, 3, 4, 4, 5, 5) for p in plays))
check("C4d 首出枚举含飞机 333444",
      any(p.type == "plane" and p.main == 4 for p in plays))
check("C4e 首出枚举含三带二 333+44",
      any(p.type == "triple_two" and p.main == 3 for p in plays))
check("C4f 首出枚举含炸弹 3333",
      any(p.type == "bomb" and p.main == 3 for p in plays))
check("C4g 首出枚举每个都合法",
      all(cc.classify(list(p.cards)) is not None for p in plays))
check("C4h 首出枚举含单张3且取黑桃3",
      any(p.type == "single" and p.cards == ((0, 3),) for p in plays),
      str([p for p in plays if p.type == "single" and p.main == 3]))

last = P("♠9")  # 上家出单张 9
beats = cc.enumerate_plays(hand, last)
check("C4i 跟牌枚举全部能管上",
      all(cc.can_beat(p, last) for p in beats), str(beats[:3]))
check("C4j 跟牌枚举含单张10/J/Q 与炸弹",
      any(p.type == "single" and p.main == 10 for p in beats)
      and any(p.type == "bomb" for p in beats))
check("C4k 跟牌枚举不含 ≤9 的单张",
      all(p.main > 9 for p in beats if p.type == "single"))
last_pair = P("♠4 ♥4")
beats2 = cc.enumerate_plays(hand, last_pair)
check("C4l 跟对子枚举只有更大的对子与炸弹",
      all(p.type in ("pair", "bomb") for p in beats2)
      and all(cc.can_beat(p, last_pair) for p in beats2)
      and any(p.type == "pair" and p.main == 5 for p in beats2))
big_hand = H("♠3 ♥4 ♦5 ♣6 ♠7 ♥8 ♦9 ♣10 ♠J ♥Q ♦K ♣A ♠3 ♦3 ♣4 ♥5")
plays_big = cc.enumerate_plays(big_hand, None)
check("C4m 大顺子手牌枚举规模可控（<600）", len(plays_big) < 600,
      str(len(plays_big)))
check("C4n 枚举排序：非炸弹在前、主值升序",
      plays == sorted(plays, key=lambda p: (p.is_bomb, p.main, p.length, p.type)))

# ---------- C5 with_wings 开关 ----------
check("C5a with_wings=False 飞机带单不识别",
      P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣9", with_wings=False) is None)
check("C5b with_wings=False 飞机不带仍识别",
      (p := P("♠3 ♥3 ♦3 ♣4 ♠4 ♥4", with_wings=False)) and p.type == "plane")
plays_nw = cc.enumerate_plays(hand, None, with_wings=False)
check("C5c with_wings=False 枚举无带翅膀飞机",
      all(p.type != "plane_one" and p.type != "plane_two" for p in plays_nw))


# ---------- C6 斗地主口径（mode="doudizhu"） ----------
# 王用文字占位：小=小王(4,16)，大=大王(5,17)
def HJ(text):
    out = []
    for t in text.split():
        if t == "小王":
            out.append(cc.SMALL_JOKER)
        elif t == "大王":
            out.append(cc.BIG_JOKER)
        else:
            out.extend(H(t))
    return out


def PD(text, **kw):
    kw.setdefault("mode", "doudizhu")
    return cc.classify(HJ(text), **kw)


check("C6a 王炸识别", (p := PD("小王 大王")) and p.type == "rocket"
      and p.is_rocket and p.is_bomb_like and p.main == 17)
check("C6b 跑得快口径不识别王炸",
      cc.classify(HJ("小王 大王")) is None)
check("C6c 大小王单张", (p := PD("小王")) and p.type == "single" and p.main == 16
      and (p := PD("大王")) and p.main == 17)
check("C6d 三带二（斗地主口径仍识别）",
      (p := PD("♠7 ♥7 ♦7 ♣9 ♦9")) and p.type == "triple_two" and p.main == 7)
check("C6e 飞机带翅膀·单混搭",
      (p := PD("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣9 ♠J ♥Q")) and p.type == "plane_wings"
      and p.main == 4 and p.groups == 2 and p.length == 10)
check("C6f 飞机带翅膀·全对翅膀也算 plane_wings",
      (p := PD("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣7 ♠9 ♥9")) and p.type == "plane_wings")
check("C6g 斗地主口径不识别飞机带单（一组带1张）",
      PD("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣9") is None)
check("C6h 飞机带翅膀翅膀藏三张非法",
      PD("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣7 ♠7 ♥9 ♥9 ♦9") is None)
check("C6i 四带二（6张散翅膀）",
      (p := PD("♠8 ♥8 ♦8 ♣8 ♦3 ♣K")) and p.type == "four_two"
      and p.main == 8 and p.length == 6)
check("C6j 四带二对（8张）",
      (p := PD("♠8 ♥8 ♦8 ♣8 ♦3 ♣3 ♠K ♥K")) and p.type == "four_two"
      and p.length == 8)
check("C6k 四带二不是炸弹", (p := PD("♠8 ♥8 ♦8 ♣8 ♦3 ♣K"))
      and not p.is_bomb and not p.is_bomb_like)
check("C6l 跑得快口径不识别四带二",
      P("♠8 ♥8 ♦8 ♣8 ♦3 ♣K") is None
      and P("♠8 ♥8 ♦8 ♣8 ♦3 ♣3 ♠K ♥K") is None)
rocket = PD("小王 大王")
bombA = P("♠A ♥A ♦A ♣A")
check("C6m 王炸管炸弹", cc.can_beat(rocket, bombA)
      and not cc.can_beat(bombA, rocket))
check("C6n 炸弹管四带二、四带二管不上炸弹",
      cc.can_beat(bomb3, PD("♠8 ♥8 ♦8 ♣8 ♦3 ♣K"))
      and not cc.can_beat(PD("♠8 ♥8 ♦8 ♣8 ♦3 ♣K"), bomb3))
f2a = PD("♠8 ♥8 ♦8 ♣8 ♦3 ♣K")
f2b = PD("♠9 ♥9 ♦9 ♣9 ♦3 ♣K")
f2p = PD("♠9 ♥9 ♦9 ♣9 ♦3 ♣3 ♠K ♥K")
check("C6o 四带二同长比主值、异长不能管",
      cc.can_beat(f2b, f2a) and not cc.can_beat(f2a, f2b)
      and not cc.can_beat(f2p, f2a) and not cc.can_beat(f2a, f2p))
pw_a = PD("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♦7 ♣9 ♠J ♥Q")
pw_b = PD("♠4 ♥4 ♦4 ♣5 ♠5 ♥5 ♦7 ♣9 ♠J ♥Q")
check("C6p 飞机带翅膀同组数比主值",
      cc.can_beat(pw_b, pw_a) and not cc.can_beat(pw_a, pw_b))
ddz_hand = HJ("♠3 ♥3 ♦3 ♣3 ♠4 ♥4 ♦4 ♣5 ♠5 ♥6 小王 大王 ♠8 ♥8 ♦8 ♣8")
ddz_plays = cc.enumerate_plays(ddz_hand, None, mode="doudizhu")
check("C6q 斗地主枚举含王炸",
      any(p.type == "rocket" for p in ddz_plays))
check("C6r 斗地主枚举含四带二",
      any(p.type == "four_two" and p.length == 6 for p in ddz_plays))
check("C6s 斗地主枚举无 plane_one/plane_two",
      all(p.type not in ("plane_one", "plane_two") for p in ddz_plays))
check("C6t 斗地主枚举每个都合法（ddz 口径复验）",
      all(cc.classify(list(p.cards), mode="doudizhu") is not None
          for p in ddz_plays))
beats_r = cc.enumerate_plays(ddz_hand, bombA, mode="doudizhu")
check("C6u 管炸弹A只剩更大的炸弹与王炸",
      all(p.type in ("bomb", "rocket") for p in beats_r)
      and any(p.type == "rocket" for p in beats_r)
      and all(cc.can_beat(p, bombA) for p in beats_r), str(beats_r))
beats_rk = cc.enumerate_plays(ddz_hand, rocket, mode="doudizhu")
check("C6v 王炸在场无牌可管（枚举为空）", beats_rk == [], str(beats_rk))
check("C6w 王炸排序最后", ddz_plays[-1].type == "rocket")
check("C6x card_text 王", cc.card_text(cc.SMALL_JOKER) == "小王"
      and cc.card_text(cc.BIG_JOKER) == "大王")
big_ddz = HJ("♠3 ♥3 ♦3 ♣4 ♠4 ♥4 ♣5 ♠5 ♥5 ♦6 ♣7 ♠8 ♥9 ♦10 ♣J ♠Q ♥K ♣A ♠2 小王")
plays_ddz_big = cc.enumerate_plays(big_ddz, None, mode="doudizhu")
check("C6y 19张斗地主手牌枚举规模可控（<3000）",
      len(plays_ddz_big) < 3000, str(len(plays_ddz_big)))
check("C6z 飞机带翅膀可枚举（三组机身）",
      any(p.type == "plane_wings" and p.groups == 3 for p in plays_ddz_big),
      str([p for p in plays_ddz_big if p.type == "plane_wings"][:3]))

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
