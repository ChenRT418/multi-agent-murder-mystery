"""共享牌型引擎（跑得快 / 斗地主等出牌类游戏共用）。

牌的表示：(花色 0–3, 点值)，点值 3–15：3 最小 … 11=J、12=Q、13=K、
14=A、15=2。花色 0=♠ 1=♥ 2=♦ 3=♣（与 zhajinhua 的 SUITS 顺序一致）。
大小王只在斗地主口径出现：小王 (4, 16)、大王 (5, 17)，花色 4/5 只作
占位（王无花色），card_text 直接输出「小王 / 大王」。

模式（mode 参数，classify / enumerate_plays 用）：
- "paodekuai"（默认）：跑得快口径，行为与最初版本完全一致——王牌型
  不识别（跑得快牌库本就没有王），飞机带翅膀走 plane_one/plane_two。
- "doudizhu"：斗地主口径，在跑得快牌型基础上启用王炸、四带二、
  飞机带翅膀（plane_wings），且不识别 plane_one（一组带 1 张不是
  斗地主牌型；一组带 1 对的打法按 plane_wings 识别）。跑得快调用方
  不传 mode，行为不变。

牌型（type）：
- single     单张
- pair       对子
- triple     三张（不带）
- triple_one 三带一（3+1）
- triple_two 三带二（3+对子）
- straight   顺子（≥5 张连续单张，点值 ≤ A，不含 2）
- pair_chain 连对（≥3 对连续对子，点值 ≤ A，不含 2）
- plane      飞机不带翅膀（≥2 组连续三张，点值 ≤ A，不含 2）
- plane_one  飞机带翅膀·带单（每组三张带 1 张任意散牌）【跑得快口径】
- plane_two  飞机带翅膀·带对（每组三张带 1 对）【跑得快口径】
- plane_wings 飞机带翅膀·斗地主口径（见下）【斗地主口径】
- four_two   四带二【斗地主口径，见下】
- bomb       炸弹（四张同点）
- rocket     王炸（双王）【斗地主口径】

【斗地主口径定死规则（本文件与 doudizhu.py、开始页说明三处一致）】
- 飞机带翅膀：k≥2 组连续三张（机身，点 ≤ A）+ 恰好 2k 张翅膀；翅膀
  可单可对任意混搭，但每点至多占 2 张翅膀位（翅膀里不许藏三张/炸弹，
  避免机身判定歧义，欢乐斗地主同口径）。总张数 5k。
- 四带二：四张同点 + 2 张任意牌（共 6 张，两张翅膀可成对、可含王），
  或四张同点 + 2 对（共 8 张，四带二对）。两种同为 four_two 型，靠
  总张数区分，6 张管不上 8 张、反之亦然。四带二不是炸弹：管不上
  炸弹，也被炸弹/王炸管。
- 王炸：小王+大王，全场最大，管一切；炸弹管除王炸外的一切；
  王炸只能被——没有能管王炸的牌（can_beat 对 last=rocket 恒 False）。

比较规则（can_beat，模式无关：跑得快局面里不会出现斗地主牌型）：
- 王炸管一切；炸弹管一切非炸弹/非王炸；炸弹之间比点值。
- 非炸弹只能管同型、且长度（总张数）与组数都相同的牌，比主值。
- 主值：单/对/三/炸弹/四带二 = 该点值；三带一/二 = 三张的点值；
  顺子/连对/飞机（含带翅膀）= 连续段的最高点值；王炸 = 17。
"""

from itertools import combinations

SUITS = ["♠", "♥", "♦", "♣"]
RANK_LABEL = {11: "J", 12: "Q", 13: "K", 14: "A", 15: "2",
              16: "小王", 17: "大王"}
for _r in range(3, 11):
    RANK_LABEL[_r] = str(_r)

MIN_RANK = 3
MAX_RANK = 15          # 2
CHAIN_MAX = 14         # 顺子/连对/飞机只能到 A
SMALL_JOKER = (4, 16)
BIG_JOKER = (5, 17)
JOKER_RANKS = (16, 17)

TYPE_NAMES = {
    "single": "单张", "pair": "对子", "triple": "三张",
    "triple_one": "三带一", "triple_two": "三带二",
    "straight": "顺子", "pair_chain": "连对",
    "plane": "飞机", "plane_one": "飞机带翅膀", "plane_two": "飞机带对子",
    "plane_wings": "飞机带翅膀", "four_two": "四带二",
    "bomb": "炸弹", "rocket": "王炸",
}


def card_text(card):
    s, r = card
    if r in JOKER_RANKS:
        return RANK_LABEL[r]
    return f"{SUITS[s]}{RANK_LABEL[r]}"


def cards_text(cards):
    return " ".join(card_text(c) for c in
                    sorted(cards, key=lambda c: (c[1], c[0])))


class Play:
    """一次出牌的牌型判定结果。cards 为实际打出的牌（按点值/花色排序）。"""

    __slots__ = ("type", "main", "length", "groups", "cards")

    def __init__(self, ptype, main, cards, groups=1):
        self.type = ptype
        self.main = main
        self.cards = tuple(sorted(cards, key=lambda c: (c[1], c[0])))
        self.length = len(cards)
        self.groups = groups      # 顺子=张数，连对=对数，飞机=三张组数，其余 1

    @property
    def is_bomb(self):
        return self.type == "bomb"

    @property
    def is_rocket(self):
        return self.type == "rocket"

    @property
    def is_bomb_like(self):
        """炸弹或王炸（裁剪永不裁、排序置后用）。"""
        return self.type in ("bomb", "rocket")

    @property
    def name(self):
        return TYPE_NAMES[self.type]

    def label(self):
        return f"{self.name}（{cards_text(self.cards)}）"

    def __repr__(self):
        return f"Play({self.type}, main={self.main}, {cards_text(self.cards)})"

    def __eq__(self, other):
        return (isinstance(other, Play) and self.type == other.type
                and self.main == other.main and self.cards == other.cards)


def _counts(cards):
    cnt = {}
    for _, r in cards:
        cnt[r] = cnt.get(r, 0) + 1
    return cnt


def _chain_top(ranks_sorted, size_each, min_groups):
    """ranks 是否构成连续段（每点恰好 size_each 张、点 ≤ A、组数 ≥ min_groups）。

    是则返回最高点，否则 None。"""
    if len(ranks_sorted) < min_groups:
        return None
    if ranks_sorted[-1] > CHAIN_MAX:
        return None
    if ranks_sorted != list(range(ranks_sorted[0], ranks_sorted[0] + len(ranks_sorted))):
        return None
    return ranks_sorted[-1]


def classify(cards, with_wings=True, mode="paodekuai"):
    """识别一手出牌的牌型。合法返回 Play，非法返回 None。

    mode="doudizhu" 时启用王炸/四带二/飞机带翅膀（plane_wings），
    且 plane_one 不识别（plane_two 形态按 plane_wings 识别）；
    mode="paodekuai"（默认）行为与原版完全一致。
    """
    ddz = (mode == "doudizhu")
    cards = list(cards)
    n = len(cards)
    if n == 0:
        return None
    cnt = _counts(cards)
    distinct = sorted(cnt)
    if n == 1:
        return Play("single", distinct[0], cards)
    if n == 2:
        if ddz and set(distinct) == {16, 17}:
            return Play("rocket", 17, cards)
        if len(cnt) == 1:
            return Play("pair", distinct[0], cards)
        return None
    if n == 3:
        if len(cnt) == 1:
            return Play("triple", distinct[0], cards)
        return None
    if n == 4:
        if len(cnt) == 1:
            return Play("bomb", distinct[0], cards)
        tri = [r for r, c in cnt.items() if c == 3]
        if tri:
            return Play("triple_one", tri[0], cards)
        return None
    if n == 5:
        tri = [r for r, c in cnt.items() if c == 3]
        if tri and any(c == 2 for c in cnt.values()):
            return Play("triple_two", tri[0], cards)
    if ddz:
        # 四带二（6 张：四张同点 + 任意 2 张翅膀）
        if n == 6:
            four = [r for r, c in cnt.items() if c == 4]
            if four:
                return Play("four_two", four[0], cards)
        # 四带二对（8 张：四张同点 + 2 对）
        if n == 8:
            four = [r for r, c in cnt.items() if c == 4]
            if four and sorted(cnt.values()) == [2, 2, 4]:
                return Play("four_two", four[0], cards)
    # 顺子：≥5 张各不相同且连续
    if n >= 5 and len(cnt) == n:
        top = _chain_top(distinct, 1, 5)
        if top is not None:
            return Play("straight", top, cards, groups=n)
    # 连对：≥3 对
    if n >= 6 and n % 2 == 0 and all(c == 2 for c in cnt.values()):
        top = _chain_top(distinct, 2, 3)
        if top is not None:
            return Play("pair_chain", top, cards, groups=n // 2)
    # 飞机：先找连续三张组作为机身
    tri_ranks = sorted(r for r, c in cnt.items() if c >= 3)
    for k in range(len(tri_ranks), 1, -1):
        for i in range(0, len(tri_ranks) - k + 1):
            body = tri_ranks[i:i + k]
            top = _chain_top(body, 3, 2)
            if top is None:
                continue
            rest_n = n - 3 * k
            if rest_n == 0:
                return Play("plane", top, cards, groups=k)
            if not with_wings:
                continue
            rest = dict(cnt)
            for r in body:
                rest[r] -= 3
                if rest[r] == 0:
                    del rest[r]
            if ddz:
                # 斗地主口径：翅膀恰好 2k 张、每点至多 2 张
                if rest_n == 2 * k and all(c <= 2 for c in rest.values()):
                    return Play("plane_wings", top, cards, groups=k)
                continue
            if rest_n == k:
                # 带单：剩余恰好 k 张（任意点任意张数构成，只要总数对；
                # 剩余里若含整三张/四张会让机身判定歧义，这里要求剩余
                # 每点 <3，避免把更大的机身拆小误判）
                if all(c < 3 for c in rest.values()):
                    return Play("plane_one", top, cards, groups=k)
            if rest_n == 2 * k and all(c == 2 for c in rest.values()):
                return Play("plane_two", top, cards, groups=k)
    return None


def can_beat(play, last_play):
    """play 能否管上 last_play。last_play=None（首出）时任意合法牌型可出。

    王炸管一切（含炸弹）；王炸在场时没有任何牌能管上它。
    炸弹管除王炸外的一切；其余牌型同型同长同组数比主值。
    """
    if play is None:
        return False
    if last_play is None:
        return True
    if play.is_rocket:
        return not last_play.is_rocket
    if last_play.is_rocket:
        return False
    if play.is_bomb:
        return True if not last_play.is_bomb else play.main > last_play.main
    if last_play.is_bomb:
        return False
    if play.type != last_play.type:
        return False
    if play.length != last_play.length or play.groups != last_play.groups:
        return False
    return play.main > last_play.main


# ---------- 枚举 ----------

def _pick(hand_by_rank, rank_multiset):
    """按点值多重集从手牌里取实际牌（每点按花色序取前若干张，♠ 优先）。"""
    need = {}
    for r in rank_multiset:
        need[r] = need.get(r, 0) + 1
    out = []
    for r, k in need.items():
        out.extend(hand_by_rank[r][:k])
    return out


def enumerate_plays(hand, last_play=None, with_wings=True, mode="paodekuai"):
    """枚举手牌中全部合法出牌组合（last_play=None 为首出）。

    去重口径：同一牌型只按点值多重集区分（花色不影响大小，花色靠
    _pick 确定性选取，♠ 优先——跑得快首出含黑桃 3 靠这条成立）。
    顺子/连对/飞机按（起点，长度）逐一枚举，规模随手牌线性增长；
    飞机带翅膀的翅膀组合按点值多重集去重枚举，16–20 张手牌内可控。
    mode="doudizhu" 时额外枚举王炸/四带二/飞机带翅膀（plane_wings），
    不枚举 plane_one/plane_two；默认跑得快口径与原版完全一致。
    返回按「非炸弹在前、主值小在前、张数少在前、王炸最后」排序的
    Play 列表，已按 can_beat(last_play) 过滤。
    """
    ddz = (mode == "doudizhu")
    hand = list(hand)
    by_rank = {}
    for c in hand:
        by_rank.setdefault(c[1], []).append(c)
    for r in by_rank:
        by_rank[r].sort(key=lambda c: c[0])
    cnt = {r: len(v) for r, v in by_rank.items()}
    ranks = sorted(cnt)
    found = {}

    def add(rank_multiset):
        cards = _pick(by_rank, rank_multiset)
        p = classify(cards, with_wings=with_wings, mode=mode)
        if p is None:
            return
        key = (p.type, tuple(sorted(rank_multiset)))
        if key not in found:
            found[key] = p

    # 单张 / 对子 / 三张 / 炸弹
    for r in ranks:
        add([r])
        if cnt[r] >= 2:
            add([r, r])
        if cnt[r] >= 3:
            add([r, r, r])
        if cnt[r] >= 4:
            add([r, r, r, r])
    if ddz and cnt.get(16) and cnt.get(17):
        add([16, 17])                     # 王炸
    # 三带一 / 三带二
    for r in ranks:
        if cnt[r] < 3:
            continue
        for k in ranks:
            if k == r:
                continue
            add([r, r, r, k])
            if cnt[k] >= 2:
                add([r, r, r, k, k])
    if ddz:
        # 四带二：四张同点 + 任意 2 张（翅膀按点多重集去重，每点至多 2 张）
        for r in ranks:
            if cnt[r] < 4:
                continue
            pool = []
            for k in ranks:
                if k != r:
                    pool.extend([k] * min(cnt[k], 2))
            seen = set()
            for combo in combinations(pool, 2):
                if combo in seen:
                    continue
                seen.add(combo)
                add([r, r, r, r] + list(combo))
            # 四带二对：四张同点 + 2 对
            pair_ranks = [k for k in ranks if k != r and cnt[k] >= 2]
            for combo in combinations(pair_ranks, 2):
                add([r, r, r, r] + [x for x in combo for _ in (0, 0)])
    # 顺子：每点至多取 1 张，点 ≤ A
    chain_ranks = [r for r in ranks if r <= CHAIN_MAX]
    for start in chain_ranks:
        run = []
        r = start
        while r <= CHAIN_MAX and cnt.get(r, 0) >= 1:
            run.append(r)
            if len(run) >= 5:
                add(list(run))
            r += 1
    # 连对：每点至多取 1 对
    for start in chain_ranks:
        run = []
        r = start
        while r <= CHAIN_MAX and cnt.get(r, 0) >= 2:
            run.append(r)
            if len(run) >= 3:
                add([x for x in run for _ in (0, 0)])
            r += 1
    # 飞机机身：连续三张组
    tri_ranks = [r for r in chain_ranks if cnt[r] >= 3]
    bodies = []
    for i, start in enumerate(tri_ranks):
        run = [start]
        j = i
        while (j + 1 < len(tri_ranks) and tri_ranks[j + 1] == run[-1] + 1):
            j += 1
            run.append(tri_ranks[j])
            if len(run) >= 2:
                bodies.append(list(run))
    for body in bodies:
        k = len(body)
        add([x for x in body for _ in (0, 0, 0)])
        if not with_wings:
            continue
        rest_cnt = dict(cnt)
        for r in body:
            rest_cnt[r] -= 3
        rest_ranks = [r for r in sorted(rest_cnt) if rest_cnt[r] > 0]
        if ddz:
            # 飞机带翅膀（斗地主口径）：选 2k 张翅膀，每点至多 2 张
            # （pool 每点至多 2 张入池，组合天然满足 classify 的口径）
            pool = []
            for r in rest_ranks:
                pool.extend([r] * min(rest_cnt[r], 2))
            seen = set()
            for combo in combinations(pool, 2 * k):
                if combo in seen:
                    continue
                seen.add(combo)
                add([x for x in body for _ in (0, 0, 0)] + list(combo))
            continue
        # 带单：选 k 张翅膀（按点值多重集去重）
        pool = []
        for r in rest_ranks:
            pool.extend([r] * min(rest_cnt[r], 2))  # 每点至多 2 张入池防爆炸
        seen = set()
        for combo in combinations(pool, k):
            if combo in seen:
                continue
            seen.add(combo)
            # 翅膀每点 <3 才合法（classify 会再验，这里先剪）
            cc = {}
            for r in combo:
                cc[r] = cc.get(r, 0) + 1
            if any(v >= 3 for v in cc.values()):
                continue
            add([x for x in body for _ in (0, 0, 0)] + list(combo))
        # 带对：选 k 个对子作翅膀
        pair_ranks = [r for r in rest_ranks if rest_cnt[r] >= 2]
        for combo in combinations(pair_ranks, k):
            add([x for x in body for _ in (0, 0, 0)]
                + [x for x in combo for _ in (0, 0)])

    plays = [p for p in found.values() if can_beat(p, last_play)]

    def _sort_key(p):
        bomb_rank = 2 if p.is_rocket else (1 if p.is_bomb else 0)
        return (bomb_rank, p.main, p.length, p.type)

    plays.sort(key=_sort_key)
    return plays
