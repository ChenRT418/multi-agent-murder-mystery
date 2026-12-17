"""炸金花（AI 棋牌对局）：配置校验 + 规则引擎（纯函数/状态机）+ AI 决策跑局。

与角色23杀/血染钟楼分开：炸金花是下注型牌局，塞不进剧本杀的阶段引擎，
所以这里是独立的规则引擎 + 独立房间（server.ZhajinhuaRoom）。共同点照旧：
规则引擎写死管状态，模型只在引擎枚举的合法动作里选编号，选错重试、
再错走安全兜底；逐座位模型走 model_settings 的 player_rows（slot=座位序），
房间配置可用 seat_models 覆盖单个座位（只影响本房间，不写回 settings）。

【规则版本 v1（定死，改规则先改这里和开始页说明）】
- 3–6 人，52 张牌（无大小王），每人 3 张。座位名按 NAMES 池顺序。
- 牌型大小：豹子 > 顺金 > 金花 > 顺子 > 对子 > 散牌。
  同型比点：
  * 豹子：比三张的点（2 最小，A 最大）。
  * 顺金 / 顺子：比顺子的最高点；A23 是最小顺子（记为 3 点），
    234 次之，QKA 最大；KA2 不是顺子。
  * 金花 / 散牌：三张点数从大到小逐张比。
  * 对子：先比对子点，再比单张点。
  * 235 特殊牌型默认不采用；设置 rule_235 开启时杂 235 恰能杀豹子
    （与豹子以外的牌型对决仍按散牌最小，双 235 同点）。
- 筹码：系列内跨局账，每人起始 1000。底注每人 1 入池（设置 ante
  可改 1/2/5）。
- 注档：单注档位固定 [1, 2, 3, 4, 5]，开局档位 1，单注封顶 5 档
  （设置 max_tier 可把上限压到 2–5 档）。
  闷牌（未看牌）下注 = 档位值；看牌后下注 = 档位值 × 看牌倍数
  （设置 seen_mult，默认 2，可 3）。
  跟注 = 按当前档位付自己身份（闷/看）的注额；加注 = 选更高档位，
  按新档位付注额（不是补差价，跟常见线上版一致的简化：付全额新注）。
- 看牌：轮到自己时可先看牌（不耗回合，看完在同一回合内继续选动作，
  但注额按看牌价算）。看牌动作由引擎在合法动作里单独给出。
- 比牌：至少完成 1 整轮下注后（第 2 轮起）可比牌。选一名未弃牌对手，
  付与跟注相同的比牌注（按自己闷/看身份计），双方亮牌比大小，
  输者弃牌；平局由先开者（发起比牌的人）负、弃牌。
- 封顶：单局最多 20 轮下注（设置 max_rounds 可改 5–50）；到顶仍未分胜负则强制摊牌，
  未弃牌者比大小定胜负，平局（同点）均分底池（余数按座位序逐个 +1）。
- 只剩一人未弃牌时该玩家直接赢得底池，不摊牌。
- 筹码不够付注时付全部剩余（all-in，不设边池，仍可比牌/摊牌）；
  筹码为 0 时跟注额为 0。每局开局前，筹码 ≤ 0 的座位自动补仓到
  1000，补仓次数记入系列账，终局结算面板展示。
- 庄家每局轮换（座位序 +1），庄家下家先行动，顺时针轮转。
- AI 兜底：模型输出非法编号重试 1 次（带纠正提示）；仍非法或调用
  失败时，未看牌弃牌、已看牌跟注（跟注不在列表时弃牌）。
"""

import random

MIN_PLAYERS = 3
MAX_PLAYERS = 6
DEFAULT_PLAYERS = 4
DEFAULT_HANDS = 5
MAX_HANDS = 50
START_CHIPS = 1000
ANTE = 1
STAKE_TIERS = [1, 2, 3, 4, 5]
MAX_ROUNDS = 20
COMPARE_MIN_ROUND = 2

NAMES = ["阿豹", "阿顺", "阿金", "阿花", "阿对", "阿散"]
SUITS = ["♠", "♥", "♦", "♣"]
RANK_LABEL = {11: "J", 12: "Q", 13: "K", 14: "A"}
for _r in range(2, 11):
    RANK_LABEL[_r] = str(_r)

CAT_NAMES = {6: "豹子", 5: "顺金", 4: "金花", 3: "顺子", 2: "对子", 1: "散牌"}


# ---------- 配置 ----------

def validate_config(cfg):
    """校验炸金花配置。返回 (规范化配置 dict, 错误列表)。

    配置：{players: 3–6（默认 4）, hands: 局数 1–50（默认 5）,
    ante: 底注 1/2/5（默认 1）, max_tier: 注档上限 2–5（默认 5）,
    seen_mult: 看牌倍数 2/3（默认 2）, rule_235: 235 杀豹子开关,
    max_rounds: 摊牌封顶轮次 5–50（默认 20）,
    seat_models: 可选 [{model: str}] 按座位覆盖模型（只影响本房间）}。
    """
    cfg = dict(cfg or {})
    errors = []
    try:
        n = int(cfg.get("players", DEFAULT_PLAYERS))
    except (TypeError, ValueError):
        errors.append("人数必须是数字")
        n = DEFAULT_PLAYERS
    if not (MIN_PLAYERS <= n <= MAX_PLAYERS):
        errors.append(f"人数须在 {MIN_PLAYERS}–{MAX_PLAYERS} 之间")
    try:
        hands = int(cfg.get("hands", DEFAULT_HANDS))
    except (TypeError, ValueError):
        errors.append("局数必须是数字")
        hands = DEFAULT_HANDS
    if not (1 <= hands <= MAX_HANDS):
        errors.append(f"局数须在 1–{MAX_HANDS} 之间")
    try:
        ante = int(cfg.get("ante", ANTE))
    except (TypeError, ValueError):
        errors.append("底注必须是数字")
        ante = ANTE
    if ante not in (1, 2, 5):
        errors.append("底注只能是 1/2/5")
    try:
        max_tier = int(cfg.get("max_tier", 5))
    except (TypeError, ValueError):
        errors.append("注档上限必须是数字")
        max_tier = 5
    if not (2 <= max_tier <= 5):
        errors.append("注档上限须在 2–5 之间")
    try:
        seen_mult = int(cfg.get("seen_mult", 2))
    except (TypeError, ValueError):
        errors.append("看牌倍数必须是数字")
        seen_mult = 2
    if seen_mult not in (2, 3):
        errors.append("看牌倍数只能是 2/3")
    rule_235 = bool(cfg.get("rule_235", False))
    try:
        max_rounds = int(cfg.get("max_rounds", MAX_ROUNDS))
    except (TypeError, ValueError):
        errors.append("封顶轮次必须是数字")
        max_rounds = MAX_ROUNDS
    if not (5 <= max_rounds <= 50):
        errors.append("摊牌封顶轮次须在 5–50 之间")
    seat_models = []
    raw_sm = cfg.get("seat_models") or []
    if not isinstance(raw_sm, list):
        errors.append("seat_models 必须是列表")
        raw_sm = []
    for i in range(n):
        item = raw_sm[i] if i < len(raw_sm) else None
        model = None
        if isinstance(item, dict):
            model = item.get("model") or None
        elif isinstance(item, str):
            model = item or None
        seat_models.append({"model": model} if model else None)
    out = {"players": n, "hands": hands, "seat_models": seat_models,
           "start_chips": START_CHIPS, "ante": ante, "max_tier": max_tier,
           "seen_mult": seen_mult, "rule_235": rule_235,
           "max_rounds": max_rounds,
           "anim_speed": cfg.get("anim_speed", "normal")
           if cfg.get("anim_speed", "normal") in ("normal", "fast", "off")
           else "normal"}
    return out, errors


def build_config_yaml(cfg):
    """把房间配置落成 YAML 文本（只做记录，不走剧本引擎）。"""
    import yaml
    return yaml.safe_dump(
        {"meta": {"game_type": "zhajinhua", "mode": "auto",
                  "zhajinhua_config": cfg}},
        allow_unicode=True, sort_keys=False)


# ---------- 牌与牌型 ----------

def new_deck():
    """52 张牌：(花色 0–3, 点 2–14)。"""
    return [(s, r) for s in range(4) for r in range(2, 15)]


def card_text(card):
    s, r = card
    return f"{SUITS[s]}{RANK_LABEL[r]}"


def hand_text(cards):
    return " ".join(card_text(c) for c in cards)


def _straight_value(ranks):
    """三张点（降序）若成顺子，返回顺子强度（最高点；A23 记 3）；否则 None。"""
    rs = sorted(ranks)
    if rs == [2, 3, 14]:
        return 3                      # A23：最小顺子
    if rs[2] - rs[1] == 1 and rs[1] - rs[0] == 1:
        return rs[2]
    return None


def evaluate(cards):
    """3 张牌 → 可比较的牌力键 (类别, 比点元组)。类别见 CAT_NAMES。"""
    ranks = [r for _, r in cards]
    flush = len({s for s, _ in cards}) == 1
    sv = _straight_value(ranks)
    counts = {}
    for r in ranks:
        counts[r] = counts.get(r, 0) + 1
    if len(counts) == 1:
        return (6, (ranks[0],))                       # 豹子
    if flush and sv is not None:
        return (5, (sv,))                             # 顺金
    if flush:
        return (4, tuple(sorted(ranks, reverse=True)))  # 金花
    if sv is not None:
        return (3, (sv,))                             # 顺子
    if len(counts) == 2:
        pair = max(r for r, c in counts.items() if c == 2)
        kicker = max(r for r, c in counts.items() if c == 1)
        return (2, (pair, kicker))                    # 对子
    return (1, tuple(sorted(ranks, reverse=True)))    # 散牌


def hand_name(cards):
    cat, key = evaluate(cards)
    return f"{CAT_NAMES[cat]}（{hand_text(cards)}）"


def _is_235(cards):
    return sorted(r for _, r in cards) == [2, 3, 5] \
        and len({s for s, _ in cards}) > 1


def compare_hands(a, b, rule_235=False):
    """a 大返回 1，小返回 -1，完全同点返回 0。
    rule_235 时杂 235 杀豹子（仅对豹子生效）。"""
    if rule_235:
        a235, b235 = _is_235(a), _is_235(b)
        if a235 != b235:
            other = b if a235 else a
            if evaluate(other)[0] == 6:      # 对方是豹子才杀
                return 1 if a235 else -1
    ka, kb = evaluate(a), evaluate(b)
    if ka > kb:
        return 1
    if ka < kb:
        return -1
    return 0


# ---------- 单局状态机 ----------

class HandState:
    """一局炸金花。引擎写死管状态：外部只能通过 legal_actions/apply 推进。"""

    def __init__(self, n, chips, dealer, rng, cfg=None):
        self.n = n
        cfg = cfg or {}
        self.ante = cfg.get("ante", ANTE)
        mt = cfg.get("max_tier", 5)
        self.tiers = [t for t in STAKE_TIERS if t <= mt]
        self.seen_mult = cfg.get("seen_mult", 2)
        self.rule_235 = bool(cfg.get("rule_235", False))
        self.chips = list(chips)          # 本局实时筹码（引用系列账的副本）
        self.dealer = dealer
        deck = new_deck()
        rng.shuffle(deck)
        self.hands = [deck[i * 3:(i + 1) * 3] for i in range(n)]
        self.folded = [False] * n
        self.seen = [False] * n
        self.pot = 0
        self.contributed = [0] * n        # 每人本局已投入（对账用）
        self.tier_idx = 0                 # STAKE_TIERS 下标
        self.round = 1                    # 当前下注轮（完成一整圈 +1）
        self._acted = set()               # 本轮（自上次加注起）已行动的座位
        self.current = (dealer + 1) % n
        self.over = False
        self.winners = []
        self.gains = {}
        self.log = []                     # 本局动作日志（给模型看近况）
        for s in range(n):
            self._pay(s, min(self.ante, self.chips[s]))

    # ----- 基础 -----
    @property
    def tier(self):
        return self.tiers[self.tier_idx]

    def active(self):
        return [s for s in range(self.n) if not self.folded[s]]

    def bet_cost(self, seat, tier_idx=None):
        """某座位按某档位下注要付的钱（闷 1 倍 / 看 seen_mult 倍）。"""
        t = self.tiers[self.tier_idx if tier_idx is None else tier_idx]
        cost = t * (self.seen_mult if self.seen[seat] else 1)
        return min(cost, self.chips[seat])

    def _pay(self, seat, amount):
        amount = max(0, min(amount, self.chips[seat]))
        self.chips[seat] -= amount
        self.pot += amount
        self.contributed[seat] += amount
        return amount

    # ----- 合法动作 -----
    def legal_actions(self, seat):
        """枚举某座位当前合法动作。返回 [{kind, label, ...}]，编号即下标。"""
        if self.over or seat != self.current or self.folded[seat]:
            return []
        acts = []
        if not self.seen[seat]:
            acts.append({"kind": "look", "label": "看牌（看完在本回合内继续行动）"})
        call_cost = self.bet_cost(seat)
        verb = "跟注" if self.seen[seat] else "闷跟注"
        acts.append({"kind": "call", "cost": call_cost,
                     "label": f"{verb} {call_cost}"})
        for ti in range(self.tier_idx + 1, len(self.tiers)):
            c = self.bet_cost(seat, ti)
            rverb = "加注" if self.seen[seat] else "闷加注"
            acts.append({"kind": "raise", "to_tier_idx": ti, "cost": c,
                         "label": f"{rverb}到 {self.tiers[ti]} 档（付 {c}）"})
        if self.round >= COMPARE_MIN_ROUND:
            for t in self.active():
                if t != seat:
                    acts.append({"kind": "compare", "target": t,
                                 "cost": call_cost,
                                 "label": f"比牌 {NAMES[t]}（付 {call_cost}）"})
        acts.append({"kind": "fold", "label": "弃牌"})
        return acts

    # ----- 推进 -----
    def apply(self, seat, action):
        """执行一个合法动作。返回事件 dict。看牌不推进回合（current 不变）。"""
        kind = action["kind"]
        ev = {"seat": seat, "kind": kind}
        if kind == "look":
            self.seen[seat] = True
            ev["text"] = f"{NAMES[seat]} 看牌"
            self.log.append(ev["text"])
            return ev
        if kind == "fold":
            self.folded[seat] = True
            ev["text"] = f"{NAMES[seat]} 弃牌"
        elif kind == "call":
            paid = self._pay(seat, action["cost"])
            ev["paid"] = paid
            ev["text"] = (f"{NAMES[seat]} {'跟注' if self.seen[seat] else '闷跟注'}"
                          f" {paid}（底池 {self.pot}）")
        elif kind == "raise":
            self.tier_idx = action["to_tier_idx"]
            paid = self._pay(seat, action["cost"])
            ev["paid"] = paid
            ev["text"] = (f"{NAMES[seat]} {'加注' if self.seen[seat] else '闷加注'}"
                          f"到 {self.tier} 档，付 {paid}（底池 {self.pot}）")
            self._acted = set()
        elif kind == "compare":
            target = action["target"]
            paid = self._pay(seat, action["cost"])
            ev["paid"] = paid
            ev["target"] = target
            cmp = compare_hands(self.hands[seat], self.hands[target],
                                self.rule_235)
            loser = target if cmp > 0 else seat   # 平局先开者（seat）负
            self.folded[loser] = True
            ev["loser"] = loser
            ev["text"] = (f"{NAMES[seat]} 比牌 {NAMES[target]}（付 {paid}）："
                          f"{NAMES[seat]} {hand_name(self.hands[seat])} vs "
                          f"{NAMES[target]} {hand_name(self.hands[target])}，"
                          f"{NAMES[loser]} 弃牌")
        else:
            raise ValueError(f"未知动作 {kind}")
        self.log.append(ev["text"])
        self._acted.add(seat)
        self._after_action()
        ev["tier"] = self.tier
        ev["current"] = None if self.over else self.current
        ev["pot_after"] = sum(self.contributed)
        return ev

    def _after_action(self):
        act = self.active()
        if len(act) <= 1:
            self._finish(act)
            return
        if all(s in self._acted for s in act):
            self.round += 1
            self._acted = set()
        nxt = self.current
        for _ in range(self.n):
            nxt = (nxt + 1) % self.n
            if not self.folded[nxt]:
                break
        self.current = nxt

    def _finish(self, winners):
        """结算本局：winners 均分底池（余数按座位序 +1）。做对账断言。"""
        assert sum(self.contributed) == self.pot, "底池对账失败"
        self.over = True
        self.winners = list(winners)
        self.gains = {}
        share = self.pot // len(winners)
        rem = self.pot % len(winners)
        gains = {}
        for i, w in enumerate(sorted(winners)):
            g = share + (1 if i < rem else 0)
            gains[w] = g
            self.chips[w] += g
        self.pot = 0
        self.gains = gains
        return gains

    def forced_showdown(self):
        """封顶摊牌：未弃牌者比大小，最大的赢（同点均分）。"""
        act = self.active()
        winners = [s for s in act
                   if all(compare_hands(self.hands[s], self.hands[o],
                                        self.rule_235) >= 0 for o in act)]
        return winners

    # ----- 给模型的局面描述 -----
    def view_text(self, seat, hand_no, total_hands, series_chips_note=""):
        lines = [f"第 {hand_no}/{total_hands} 局，第 {self.round} 轮下注，"
                 f"底池 {self.pot}，当前注档 {self.tier} 档"
                 f"（闷牌付 {self.tier}，看牌付 {self.tier * self.seen_mult}）。"]
        if self.seen[seat]:
            lines.append(f"你的手牌：{hand_name(self.hands[seat])}。")
        else:
            lines.append("你还没看牌（闷牌中，下注只要一半价）。")
        lines.append(f"你的筹码：{self.chips[seat]}。{series_chips_note}")
        table = []
        for s in range(self.n):
            if self.folded[s]:
                st = "已弃牌"
            elif self.seen[s]:
                st = "已看牌"
            else:
                st = "闷牌中"
            table.append(f"{NAMES[s]}：{st}，筹码 {self.chips[s]}，"
                         f"本局已投入 {self.contributed[s]}")
        lines.append("牌桌：" + "；".join(table))
        if self.log:
            lines.append("最近动作：" + "；".join(self.log[-10:]))
        return "\n".join(lines)


# ---------- 系列（多局 + 跨局筹码账） ----------

class Series:
    """一个系列 = 一次建房的多局。筹码跨局结转，输光下局开局自动补仓。"""

    def __init__(self, cfg, rng=None):
        self.cfg = cfg
        self.n = cfg["players"]
        self.total_hands = cfg["hands"]
        self.rng = rng or random.Random()
        self.chips = [cfg.get("start_chips", START_CHIPS)] * self.n
        self.rebuys = [0] * self.n
        self.hands_won = [0] * self.n
        self.dealer = 0
        self.hand_no = 0
        self.results = []                 # 每局结算记录

    def maybe_rebuy(self):
        """开局前补仓：筹码 ≤0 的座位补到起始额，记补仓次数。返回补仓座位。"""
        out = []
        start = self.cfg.get("start_chips", START_CHIPS)
        for s in range(self.n):
            if self.chips[s] <= 0:
                self.chips[s] = start
                self.rebuys[s] += 1
                out.append(s)
        return out

    def settlement(self):
        start = self.cfg.get("start_chips", START_CHIPS)
        rows = []
        for s in range(self.n):
            rows.append({
                "seat": s, "name": NAMES[s], "chips": self.chips[s],
                "rebuys": self.rebuys[s], "hands_won": self.hands_won[s],
                "net": self.chips[s] - start * (1 + self.rebuys[s]),
            })
        rows.sort(key=lambda r: -r["chips"])
        return rows


async def play_series(cfg, decide, emit, delay=0.0):
    """跑完整个系列。decide(seat, view_text, actions) -> 动作下标（async）；
    emit(event_dict) 收全程事件（房间日志/转录共用）。返回系列账 dict。"""
    import asyncio
    series = Series(cfg)
    n = series.n
    emit({"type": "series_start", "players": n, "hands": series.total_hands,
          "names": NAMES[:n], "start_chips": series.chips[0]})
    for hand_no in range(1, series.total_hands + 1):
        for s in series.maybe_rebuy():
            emit({"type": "rebuy", "hand_no": hand_no, "seat": s,
                  "text": f"💰 {NAMES[s]} 筹码输光，自动补仓到 "
                          f"{series.chips[s]}（第 {series.rebuys[s]} 次补仓）"})
        series.hand_no = hand_no
        dealer = (hand_no - 1) % n
        hand = HandState(n, series.chips, dealer, series.rng, cfg)
        emit({"type": "hand_start", "hand_no": hand_no, "dealer": dealer,
              "hands": {s: hand_text(hand.hands[s]) for s in range(n)},
              "hand_names": {s: hand_name(hand.hands[s]) for s in range(n)},
              "pot": hand.pot,
              "text": f"🃏 第 {hand_no}/{series.total_hands} 局开始，"
                      f"庄家 {NAMES[dealer]}，底注 {hand.ante}×{n} 入池（底池 {hand.pot}）"})
        while not hand.over:
            if hand.round > cfg['max_rounds']:
                winners = hand.forced_showdown()
                hand._finish(winners)
                emit({"type": "showdown", "hand_no": hand_no,
                      "winners": winners, "gains": dict(hand.gains),
                      "text": f"⏱ 已达 {cfg['max_rounds']} 轮封顶，强制摊牌：" +
                              "；".join(f"{NAMES[s]} {hand_name(hand.hands[s])}"
                                        for s in hand.active())})
                break
            seat = hand.current
            actions = hand.legal_actions(seat)
            # 看牌是同回合内的前置动作：模型选了看牌就先执行再重新枚举
            while True:
                view = hand.view_text(seat, hand_no, series.total_hands)
                idx = await decide(seat, view, actions)
                action = actions[idx]
                ev = hand.apply(seat, action)
                emit({"type": "action", "hand_no": hand_no, **ev})
                if action["kind"] != "look" or hand.over:
                    break
                actions = hand.legal_actions(seat)
            if delay:
                await asyncio.sleep(delay)
        gains = hand.gains
        series.chips = hand.chips
        for w in (hand.winners or []):
            series.hands_won[w] += 1
        rec = {"hand_no": hand_no, "winners": hand.winners,
               "gains": gains, "chips_after": list(series.chips),
               "hands": {s: hand_text(hand.hands[s]) for s in range(n)}}
        series.results.append(rec)
        emit({"type": "hand_end", **rec,
              "text": f"🏆 第 {hand_no} 局结束：" +
                      "、".join(f"{NAMES[w]} 赢得 {gains.get(w, 0)}"
                                for w in (hand.winners or [])) +
                      f"；当前筹码 " +
                      "，".join(f"{NAMES[s]} {series.chips[s]}" for s in range(n))})
    settle = series.settlement()
    emit({"type": "series_end", "settlement": settle,
          "results": series.results, "rebuys": list(series.rebuys)})
    return {"settlement": settle, "results": series.results,
            "rebuys": list(series.rebuys), "chips": list(series.chips)}


# ---------- AI 决策（模型只在合法动作里选编号） ----------

def fallback_index(actions, seen):
    """安全兜底：未看牌弃牌、已看牌跟注（无跟注时弃牌）。"""
    if seen:
        for i, a in enumerate(actions):
            if a["kind"] == "call":
                return i
    for i, a in enumerate(actions):
        if a["kind"] == "fold":
            return i
    return 0


def make_llm_decider(cfg, emit):
    """按座位模型配置生成 decide 函数。

    座位模型：cfg['seat_models'][i]['model'] 优先；否则走 model_settings
    的玩家行（llm.model_for(category='player', slot=i)）。只读 settings，
    不写回。模型输出非法编号 → 带纠正提示重试 1 次 → 安全兜底。
    每次决策（含重试/兜底）都 emit 一条 decision 事件供转录对账。
    """
    import llm
    from pydantic import BaseModel

    class ZjChoice(BaseModel):
        action: int
        reason: str = ""

    seat_models = cfg.get("seat_models") or []

    async def decide(seat, view, actions):
        seen = any(a["kind"] != "look" for a in actions) and \
            not any(a["kind"] == "look" for a in actions)
        model = None
        if seat < len(seat_models) and seat_models[seat]:
            model = seat_models[seat].get("model")
        if not model:
            model = llm.model_for("answer", category="player", slot=seat)
        listing = "\n".join(f"{i}. {a['label']}" for i, a in enumerate(actions))
        sys_prompt = (
            "你在玩炸金花（三张牌比大小的下注游戏）。牌型大小："
            "豹子>顺金>金花>顺子>对子>散牌，A23 是最小顺子。"
            "闷牌下注便宜一半但看不到牌；看牌后注额翻倍。"
            "只能从给定的合法动作里选一个编号，不要发明动作。"
            "输出 JSON：{\"action\": 编号, \"reason\": \"一句话理由\"}。")
        user = f"{view}\n\n合法动作：\n{listing}\n\n你选哪个编号？"
        last_err = ""
        for attempt in range(2):
            try:
                prompt = user if attempt == 0 else (
                    user + f"\n\n⚠️ 上次输出不合法（{last_err}）。"
                    f"action 必须是 0–{len(actions) - 1} 的整数编号，重新选。")
                r = await llm.call_json(model, sys_prompt, prompt, ZjChoice,
                                        retries=1, category="player",
                                        slot=seat)
                if isinstance(r.action, int) and 0 <= r.action < len(actions):
                    emit({"type": "decision", "seat": seat, "model": model,
                          "action": r.action, "reason": r.reason,
                          "fallback": False, "attempt": attempt})
                    return r.action
                last_err = f"编号 {r.action!r} 越界"
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
        idx = fallback_index(actions, seen)
        emit({"type": "decision", "seat": seat, "model": model,
              "action": idx, "reason": f"（兜底：{last_err}）",
              "fallback": True, "attempt": 2})
        return idx

    return decide
