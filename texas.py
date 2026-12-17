"""德州扑克（AI 棋牌对局）：配置校验 + 规则引擎 + AI 决策跑局。

与炸金花同一套模式：独立规则引擎 + 独立房间（server.TexasRoom），
规则引擎写死管状态，模型只在引擎枚举的合法动作里选编号，选错重试、
再错走安全兜底；逐座位模型走 seat_models 覆盖（只影响本房间）。

【规则版本 v1（无限/限注德州，定死，改规则先改这里和开始页说明）】
- 2–6 人（默认 6），52 张牌。按钮庄家位每局顺时针轮转。
- 盲注：2 人时按钮位发小盲并在翻牌前先行动；3+ 人时按钮下家小盲、
  再下家大盲，翻牌前由大盲下家先行动，翻牌后由小盲位起先行动。
- 四轮下注：翻牌前 → 翻牌（3 张）→ 转牌 → 河牌 → 摊牌。
  7 张选 5 评估牌力：同花顺（皇家同花顺单列名）> 四条 > 葫芦 >
  同花 > 顺子 > 三条 > 两对 > 一对 > 高牌；A2345 是最小顺子（轮子）。
- 下注结构二选一：
  * nolimit（无限）：加注选项由引擎给最小加注 / 底池加注 / 全下三档
    （外加恰好全下时的合并）；全下额小于最小加注额时允许（简化：
    仍视为重新开放下注，不做「不完整加注不重开」的细则）。
  * limit（限注）：翻牌前/翻牌圈每注 = 1 个大盲，转牌/河牌 = 2 个大盲；
    每轮注额层数封顶 4 层（下注 + 3 次加注；翻牌前大盲算第 1 层）。
- 全下与边池：摊牌时按总投入分层建池（主池 + 边池），每层只有投入
  达到该层且未弃牌的玩家有资格赢；无人能赢的顶层切片（未跟注的
  超额下注）退还给出注者。分池平局均分，余数筹码从按钮位下家起
  按座位顺序逐个 +1。只剩一人未弃牌时直接赢全部投入（不摊牌）。
- 筹码：系列内跨局账（起始额可配，默认 1000），输光下局开局自动
  补仓到起始额并记录次数（沿用炸金花口径）。庄家（按钮）每局轮换。
- AI 兜底：模型输出非法编号重试 1 次；仍非法或调用失败时，能让牌
  就让牌，否则跟注额 ≤ 1 个大盲时跟注、再否则弃牌。
"""

import random

import zhajinhua as zj

MIN_PLAYERS = 2
MAX_PLAYERS = 6
DEFAULT_PLAYERS = 6
DEFAULT_HANDS = 5
MAX_HANDS = 50
DEFAULT_SB = 5
DEFAULT_BB = 10
DEFAULT_CHIPS = 1000
SB_CHOICES = (1, 2, 5, 10, 25)
LIMIT_MAX_LAYERS = 4

NAMES = ["阿德", "阿州", "阿扑", "阿克", "阿河", "阿牌"]
SUITS = zj.SUITS
RANK_LABEL = zj.RANK_LABEL
card_text = zj.card_text


def hand_text(cards):
    return " ".join(card_text(c) for c in cards)


CAT_NAMES = {8: "同花顺", 7: "四条", 6: "葫芦", 5: "同花", 4: "顺子",
             3: "三条", 2: "两对", 1: "一对", 0: "高牌"}


# ---------- 配置 ----------

def validate_config(cfg):
    """校验德州配置。返回 (规范化配置 dict, 错误列表)。

    配置：{players: 2–6（默认 6）, hands: 局数 1–50（默认 5）,
    small_blind: 1/2/5/10/25（默认 5）, big_blind: 必须 = 2×小盲,
    start_chips: 100–100000（默认 1000，须 ≥ 20 个大盲）,
    betting: "nolimit"（默认）/ "limit",
    seat_models: 可选 [{model: str}] 按座位覆盖模型,
    anim_speed: "normal"/"fast"/"off"（前端动画速度，仅透传）}。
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
        sb = int(cfg.get("small_blind", DEFAULT_SB))
    except (TypeError, ValueError):
        errors.append("小盲必须是数字")
        sb = DEFAULT_SB
    if sb not in SB_CHOICES:
        errors.append(f"小盲须是 {'/'.join(str(x) for x in SB_CHOICES)} 之一")
    bb_given = cfg.get("big_blind")
    if bb_given is None:
        bb = sb * 2
    else:
        try:
            bb = int(bb_given)
        except (TypeError, ValueError):
            errors.append("大盲必须是数字")
            bb = sb * 2
        if bb != sb * 2:
            errors.append("大盲必须等于 2 倍小盲")
    try:
        chips = int(cfg.get("start_chips", DEFAULT_CHIPS))
    except (TypeError, ValueError):
        errors.append("起始筹码必须是数字")
        chips = DEFAULT_CHIPS
    if not (100 <= chips <= 100000):
        errors.append("起始筹码须在 100–100000 之间")
    elif chips < 20 * bb:
        errors.append(f"起始筹码须至少为 20 个大盲（{20 * bb}）")
    betting = cfg.get("betting", "nolimit")
    if betting not in ("nolimit", "limit"):
        errors.append("下注结构须是 nolimit 或 limit")
        betting = "nolimit"
    anim = cfg.get("anim_speed", "normal")
    if anim not in ("normal", "fast", "off"):
        anim = "normal"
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
    out = {"players": n, "hands": hands, "small_blind": sb,
           "big_blind": bb, "start_chips": chips, "betting": betting,
           "seat_models": seat_models, "anim_speed": anim}
    return out, errors


def build_config_yaml(cfg):
    """把房间配置落成 YAML 文本（只做记录，不走剧本引擎）。"""
    import yaml
    return yaml.safe_dump(
        {"meta": {"game_type": "texas", "mode": "auto",
                  "texas_config": cfg}},
        allow_unicode=True, sort_keys=False)


# ---------- 牌型评估（5–7 张选 5） ----------

def _straight_high(ranks):
    """点集合里最高顺子的高点（A2345 记 5）；无顺子返回 None。"""
    rs = set(ranks)
    if 14 in rs:
        rs.add(1)
    for high in range(14, 4, -1):
        if all(high - i in rs for i in range(5)):
            return high
    return None


def evaluate_best(cards):
    """5–7 张牌 → 可比较牌力键 (类别, 比点元组)，越大越强。

    类别：8 同花顺 / 7 四条 / 6 葫芦 / 5 同花 / 4 顺子 / 3 三条 /
    2 两对 / 1 一对 / 0 高牌。
    """
    ranks = [r for _, r in cards]
    suits = [s for s, _ in cards]
    flush_suit = None
    for s in range(4):
        if suits.count(s) >= 5:
            flush_suit = s
            break
    if flush_suit is not None:
        sh = _straight_high([r for (s, r) in cards if s == flush_suit])
        if sh is not None:
            return (8, (sh,))
    counts = {}
    for r in ranks:
        counts[r] = counts.get(r, 0) + 1
    groups = sorted(counts.items(), key=lambda kv: (kv[1], kv[0]),
                    reverse=True)          # [(点, 张数)] 按张数、点降序
    if groups[0][1] == 4:
        quad = groups[0][0]
        kicker = max(r for r in ranks if r != quad)
        return (7, (quad, kicker))
    trips = [r for r, c in groups if c == 3]
    if trips:
        pair_cands = [r for r, c in counts.items() if c >= 2 and r != trips[0]]
        if pair_cands:
            return (6, (trips[0], max(pair_cands)))
    if flush_suit is not None:
        top = sorted((r for (s, r) in cards if s == flush_suit),
                     reverse=True)[:5]
        return (5, tuple(top))
    sh = _straight_high(ranks)
    if sh is not None:
        return (4, (sh,))
    if trips:
        trip = trips[0]
        kickers = sorted((r for r in ranks if r != trip), reverse=True)[:2]
        return (3, tuple([trip] + kickers))
    pair_ranks = sorted((r for r, c in counts.items() if c == 2),
                        reverse=True)
    if len(pair_ranks) >= 2:
        p1, p2 = pair_ranks[:2]
        kicker = max(r for r in ranks if r != p1 and r != p2)
        return (2, (p1, p2, kicker))
    if len(pair_ranks) == 1:
        p = pair_ranks[0]
        kickers = sorted((r for r in ranks if r != p), reverse=True)[:3]
        return (1, tuple([p] + kickers))
    return (0, tuple(sorted(ranks, reverse=True)[:5]))


def hand_name_of(cards):
    """5–7 张牌的牌型名（皇家同花顺单独命名）。"""
    key = evaluate_best(cards)
    if key[0] == 8 and key[1][0] == 14:
        return "皇家同花顺"
    return CAT_NAMES[key[0]]


def compare7(a, b):
    ka, kb = evaluate_best(a), evaluate_best(b)
    return (ka > kb) - (ka < kb)


# ---------- 边池构建（纯函数，单测重点） ----------

def build_pots(total_contrib, folded, keys=None):
    """按总投入分层建池。返回 (pots, refunds)。

    pots: [{amount, eligible:[seat], winners:[seat]}]（keys 给了才定 winners；
    keys 是每座位的可比较牌力键）。refunds: {seat: 退还额}——顶层无人
    有资格赢的切片（未跟注的超额下注）退回给出注者。
    分池规则：同池赢家均分，余数从 winners 按座位序逐个 +1（调用方若
    需要「从按钮下家起」可传 order 参数调整 winners 顺序后再分）。
    """
    n = len(total_contrib)
    levels = sorted({c for c in total_contrib if c > 0})
    pots = []
    refunds = {}
    prev = 0
    for lv in levels:
        amount = sum(min(c, lv) - min(c, prev)
                     for c in total_contrib if c > prev)
        eligible = [s for s in range(n)
                    if total_contrib[s] >= lv and not folded[s]]
        contributors = [s for s in range(n) if total_contrib[s] > prev]
        if amount > 0:
            if len(contributors) == 1:
                # 单人投入的切片 = 未被跟注的超额下注，直接退还出注者
                s = contributors[0]
                refunds[s] = refunds.get(s, 0) + amount
            elif eligible:
                pots.append({"amount": amount, "eligible": eligible,
                             "level": lv})
            else:
                # 多人投入但全部弃牌（理论不可达）：按投入退回
                for s in contributors:
                    share = min(total_contrib[s], lv) - min(total_contrib[s], prev)
                    if share > 0:
                        refunds[s] = refunds.get(s, 0) + share
        prev = lv
    if keys is not None:
        for pot in pots:
            best = max(keys[s] for s in pot["eligible"])
            pot["winners"] = [s for s in pot["eligible"] if keys[s] == best]
    return pots, refunds


def split_amount(amount, winners, order):
    """把 amount 均分给 winners，余数按 order 的先后逐个 +1。

    order 是座位优先级序列（按钮位下家起的座位环序）。返回 {seat: 额}。
    """
    winners = list(winners)
    share = amount // len(winners)
    rem = amount % len(winners)
    out = {w: share for w in winners}
    for s in order:
        if rem <= 0:
            break
        if s in out:
            out[s] += 1
            rem -= 1
    return out


# ---------- 单局状态机 ----------

STREETS = ["preflop", "flop", "turn", "river"]
STREET_NAMES = {"preflop": "翻牌前", "flop": "翻牌圈", "turn": "转牌圈",
                "river": "河牌圈", "showdown": "摊牌"}


class HandState:
    """一局德州。引擎写死管状态：外部只能通过 legal_actions/apply 推进。

    apply 返回的事件 dict 里带 events 列表：本步引发的附加事件
    （street 发公共牌 / showdown 摊牌 / fold_end），跑局层按序 emit。
    """

    def __init__(self, n, stacks, button, cfg, rng):
        self.n = n
        self.cfg = cfg
        self.sb = cfg["small_blind"]
        self.bb = cfg["big_blind"]
        self.betting = cfg.get("betting", "nolimit")
        self.button = button
        self.stacks = list(stacks)
        deck = zj.new_deck()
        rng.shuffle(deck)
        # 从按钮下家起逐张发两轮（顺序只影响牌的归属记录，不影响规则）
        self.hole = [[] for _ in range(n)]
        order = [(button + 1 + i) % n for i in range(n)]
        for _ in range(2):
            for s in order:
                self.hole[s].append(deck.pop())
        self._deck = deck
        self.board = []
        self.folded = [False] * n
        self.total_contrib = [0] * n
        self.street_contrib = [0] * n
        self.street = "preflop"
        self.current_bet = 0
        self.min_raise = self.bb
        self.layers = 1            # 本轮注额层数（限注封顶用；盲注算 1 层）
        self.acted = set()
        self.over = False
        self.results = None
        self.log = []
        if n == 2:
            self.sb_seat, self.bb_seat = button, (button + 1) % n
        else:
            self.sb_seat = (button + 1) % n
            self.bb_seat = (button + 2) % n
        self._post(self.sb_seat, self.sb)
        self._post(self.bb_seat, self.bb)
        self.current_bet = max(self.street_contrib)
        first = self.sb_seat if n == 2 else (button + 3) % n
        self.current = self._next_to_act(first, include_start=True)
        if self.current is None:
            self._close_street()

    # ----- 基础 -----
    def _post(self, seat, amount):
        paid = min(amount, self.stacks[seat])
        self.stacks[seat] -= paid
        self.street_contrib[seat] += paid
        self.total_contrib[seat] += paid
        return paid

    def _pay(self, seat, amount):
        paid = min(amount, self.stacks[seat])
        self.stacks[seat] -= paid
        self.street_contrib[seat] += paid
        self.total_contrib[seat] += paid
        return paid

    @property
    def pot(self):
        return sum(self.total_contrib)

    def active(self):
        return [s for s in range(self.n) if not self.folded[s]]

    def _can_act(self, seat):
        return not self.folded[seat] and self.stacks[seat] > 0

    def _needs_action(self, seat):
        if not self._can_act(seat):
            return False
        return (self.street_contrib[seat] < self.current_bet
                or seat not in self.acted)

    def _next_to_act(self, start, include_start=False):
        for i in range(self.n):
            s = (start + i) % self.n if include_start else \
                (start + 1 + i) % self.n
            if self._needs_action(s):
                return s
        return None

    def to_call(self, seat):
        return max(0, self.current_bet - self.street_contrib[seat])

    def _limit_incr(self):
        return self.bb if self.street in ("preflop", "flop") else 2 * self.bb

    # ----- 合法动作 -----
    def legal_actions(self, seat):
        if self.over or seat != self.current or not self._can_act(seat):
            return []
        acts = []
        tc = self.to_call(seat)
        stack = self.stacks[seat]
        my_street = self.street_contrib[seat]
        if tc > 0:
            acts.append({"kind": "fold", "label": "弃牌"})
            call_cost = min(tc, stack)
            acts.append({"kind": "call", "cost": call_cost,
                         "label": f"跟注 {call_cost}"})
        else:
            acts.append({"kind": "check", "label": "让牌"})
        max_to = my_street + stack
        if self.betting == "limit":
            incr = self._limit_incr()
            raise_to = self.current_bet + incr if self.current_bet > 0 \
                else incr
            if stack > tc and self.layers < LIMIT_MAX_LAYERS:
                if raise_to < max_to:
                    verb = "加注" if self.current_bet > 0 else "下注"
                    acts.append({"kind": "raise", "to": raise_to,
                                 "cost": raise_to - my_street,
                                 "label": f"{verb}到 {raise_to}（限注固定额）"})
                elif max_to > self.current_bet:
                    acts.append({"kind": "allin", "to": max_to,
                                 "cost": stack,
                                 "label": f"全下 {max_to}（筹码不足固定额）"})
        else:
            if stack > tc:
                cand = {}
                if self.current_bet == 0:
                    min_to = self.bb
                    pot_to = self.pot + self.bb
                    cand[min_to] = "最小下注"
                    cand[pot_to] = "底池下注"
                else:
                    min_to = self.current_bet + self.min_raise
                    pot_to = self.current_bet + (self.pot + tc)
                    cand[min_to] = "最小加注"
                    cand[pot_to] = "底池加注"
                for to in sorted(cand):
                    if self.current_bet < to < max_to:
                        verb = "加注" if self.current_bet > 0 else "下注"
                        acts.append({"kind": "raise", "to": to,
                                     "cost": to - my_street,
                                     "label": f"{verb}到 {to}（{cand[to]}）"})
                if max_to > self.current_bet and max_to not in cand:
                    acts.append({"kind": "allin", "to": max_to,
                                 "cost": stack,
                                 "label": f"全下 {max_to}"})
        return acts

    # ----- 推进 -----
    def apply(self, seat, action):
        if self.over or seat != self.current:
            raise ValueError("没轮到该座位或本局已结束")
        kind = action["kind"]
        ev = {"seat": seat, "kind": kind, "street": self.street,
              "events": []}
        name = NAMES[seat]
        if kind == "fold":
            self.folded[seat] = True
            ev["text"] = f"{name} 弃牌"
        elif kind == "check":
            if self.to_call(seat) != 0:
                raise ValueError("有注要跟，不能让牌")
            ev["text"] = f"{name} 让牌"
        elif kind == "call":
            paid = self._pay(seat, action["cost"])
            ev["paid"] = paid
            ev["text"] = f"{name} 跟注 {paid}（底池 {self.pot}）"
        elif kind in ("raise", "allin"):
            to = action["to"]
            if to <= self.current_bet:
                raise ValueError("加注额必须高于当前注额")
            prev_bet = self.current_bet
            paid = self._pay(seat, to - self.street_contrib[seat])
            ev["paid"] = paid
            ev["to"] = self.street_contrib[seat]
            increment = self.street_contrib[seat] - prev_bet
            if increment >= self.min_raise:
                self.min_raise = increment
            self.current_bet = self.street_contrib[seat]
            self.layers += 1
            self.acted = set()
            verb = "全下" if kind == "allin" or self.stacks[seat] == 0 \
                else ("加注" if prev_bet > 0 else "下注")
            ev["text"] = (f"{name} {verb}到 {self.current_bet}"
                          f"（付 {paid}，底池 {self.pot}）")
        else:
            raise ValueError(f"未知动作 {kind}")
        self.acted.add(seat)
        self.log.append(ev["text"])
        ev["pot_after"] = self.pot
        self._after_action(ev)
        ev["current"] = None if self.over else self.current
        ev["board"] = hand_text(self.board)
        return ev

    def _after_action(self, ev):
        if len(self.active()) <= 1:
            self._finish_fold(ev)
            return
        nxt = self._next_to_act(self.current)
        if nxt is not None:
            self.current = nxt
            return
        self._close_street(ev)

    def _close_street(self, ev=None):
        # 本轮下注结束：推进街道（全下跑完剩余公共牌直到摊牌）
        while True:
            if self.street == "river":
                self._finish_showdown(ev)
                return
            idx = STREETS.index(self.street)
            self.street = STREETS[idx + 1]
            self.street_contrib = [0] * self.n
            self.current_bet = 0
            self.min_raise = self.bb
            self.layers = 0
            self.acted = set()
            deal_n = 3 if self.street == "flop" else 1
            for _ in range(deal_n):
                self.board.append(self._deck.pop())
            sev = {"type": "street", "street": self.street,
                   "current": self.current,
                   "board": hand_text(self.board),
                   "text": f"—— {STREET_NAMES[self.street]}："
                           f"公共牌 {hand_text(self.board)} ——"}
            self.log.append(sev["text"])
            if ev is not None:
                ev["events"].append(sev)
            if len(self.active()) <= 1:
                self._finish_fold(ev)
                return
            # 翻牌后从小盲位起行动；双人局小盲是按钮位、由大盲先行
            start = self.bb_seat if self.n == 2 else self.sb_seat
            first = self._next_to_act(start, include_start=True)
            if first is not None:
                self.current = first
                return
            # 无人能行动（全下）：继续发下一条街
            if ev is None:
                # 初始化阶段的连环推进没有事件载体，单独成事件挂 log
                pass

    def _finish_fold(self, ev=None):
        winner = self.active()[0]
        gains = {winner: self.pot}
        self.stacks[winner] += self.pot
        self.over = True
        self.street = "showdown"
        self.results = {"by_fold": True, "winners": [winner],
                        "gains": gains, "pots": [], "refunds": {},
                        "revealed": {}}
        fev = {"type": "fold_end", "winner": winner,
               "text": f"🏆 {NAMES[winner]} 赢得底池 {self.pot}"
                       f"（其余玩家全部弃牌）"}
        self.log.append(fev["text"])
        if ev is not None:
            ev["events"].append(fev)

    def _finish_showdown(self, ev=None):
        keys = {}
        revealed = {}
        for s in self.active():
            keys[s] = evaluate_best(self.hole[s] + self.board)
            revealed[s] = hand_name_of(self.hole[s] + self.board)
        pots, refunds = build_pots(self.total_contrib, self.folded, keys)
        order = [(self.button + 1 + i) % self.n for i in range(self.n)]
        gains = {}
        for s, amt in refunds.items():
            gains[s] = gains.get(s, 0) + amt
            self.stacks[s] += amt
        pot_details = []
        for pot in pots:
            shares = split_amount(pot["amount"], pot["winners"], order)
            for s, amt in shares.items():
                gains[s] = gains.get(s, 0) + amt
                self.stacks[s] += amt
            pot_details.append({**pot, "shares": shares})
        assert sum(gains.values()) == self.pot, "边池结算对账失败"
        self.over = True
        winners = sorted({w for p in pot_details for w in p["winners"]})
        self.results = {"by_fold": False, "winners": winners,
                        "gains": gains, "pots": pot_details,
                        "refunds": refunds, "revealed": revealed}
        lines = ["🂡 摊牌："]
        for s in self.active():
            lines.append(f"{NAMES[s]} {hand_text(self.hole[s])}"
                         f" → {revealed[s]}")
        for i, p in enumerate(pot_details):
            label = "主池" if i == 0 else f"边池{i}"
            wn = "、".join(f"{NAMES[w]} 得 {p['shares'][w]}"
                           for w in p["winners"])
            lines.append(f"{label} {p['amount']}：{wn}")
        for s, amt in refunds.items():
            lines.append(f"{NAMES[s]} 未跟注超额退还 {amt}")
        sev = {"type": "showdown", "winners": winners, "gains": gains,
               "pots": pot_details, "refunds": refunds,
               "revealed": revealed, "text": "\n".join(lines)}
        self.log.append(sev["text"])
        if ev is not None:
            ev["events"].append(sev)


# ---------- 系列（多局 + 跨局筹码账） ----------

class Series:
    """一个系列 = 一次建房的多局。筹码跨局结转，输光下局开局自动补仓。"""

    def __init__(self, cfg, rng=None):
        self.cfg = cfg
        self.n = cfg["players"]
        self.total_hands = cfg["hands"]
        self.rng = rng or random.Random()
        self.chips = [cfg["start_chips"]] * self.n
        self.rebuys = [0] * self.n
        self.hands_won = [0] * self.n
        self.results = []

    def maybe_rebuy(self):
        out = []
        for s in range(self.n):
            if self.chips[s] <= 0:
                self.chips[s] = self.cfg["start_chips"]
                self.rebuys[s] += 1
                out.append(s)
        return out

    def settlement(self):
        start = self.cfg["start_chips"]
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
    emit(event_dict) 收全程事件。返回系列账 dict。"""
    import asyncio
    series = Series(cfg)
    n = series.n
    emit({"type": "series_start", "players": n, "hands": series.total_hands,
          "names": NAMES[:n], "start_chips": series.chips[0],
          "small_blind": cfg["small_blind"], "big_blind": cfg["big_blind"],
          "betting": cfg["betting"]})
    for hand_no in range(1, series.total_hands + 1):
        for s in series.maybe_rebuy():
            emit({"type": "rebuy", "hand_no": hand_no, "seat": s,
                  "text": f"💰 {NAMES[s]} 筹码输光，自动补仓到 "
                          f"{series.chips[s]}（第 {series.rebuys[s]} 次补仓）"})
        button = (hand_no - 1) % n
        hand = HandState(n, series.chips, button, cfg, series.rng)
        emit({"type": "hand_start", "hand_no": hand_no, "button": button,
              "current": hand.current,
              "sb_seat": hand.sb_seat, "bb_seat": hand.bb_seat,
              "hands": {s: hand_text(hand.hole[s]) for s in range(n)},
              "stacks": list(hand.stacks), "pot": hand.pot,
              "text": f"🂡 第 {hand_no}/{series.total_hands} 局开始："
                      f"按钮 {NAMES[button]}，小盲 {NAMES[hand.sb_seat]} "
                      f"{cfg['small_blind']} / 大盲 {NAMES[hand.bb_seat]} "
                      f"{cfg['big_blind']}"})
        steps = 0
        while not hand.over:
            steps += 1
            if steps > 3000:
                raise RuntimeError("单局步数超过 3000，疑似死循环")
            if hand.current is None:
                # 无人能行动但局未结束（初始化连环推进的极端情形）
                hand._close_street()
                continue
            seat = hand.current
            actions = hand.legal_actions(seat)
            if not actions:
                hand._close_street()
                continue
            view = hand.view_text(seat, hand_no, series.total_hands)
            idx = await decide(seat, view, actions)
            ev = hand.apply(seat, actions[idx])
            emit({"type": "action", "hand_no": hand_no, **ev})
            for sev in ev.get("events") or []:
                emit({"type": sev["type"], "hand_no": hand_no, **sev})
            if delay:
                await asyncio.sleep(delay)
        res = hand.results or {}
        gains = res.get("gains") or {}
        series.chips = list(hand.stacks)
        for w in (res.get("winners") or []):
            series.hands_won[w] += 1
        net = {s: gains.get(s, 0) - hand.total_contrib[s] for s in range(n)}
        rec = {"hand_no": hand_no, "button": button,
               "winners": res.get("winners") or [],
               "by_fold": bool(res.get("by_fold")),
               "net": net, "chips_after": list(series.chips),
               "board": hand_text(hand.board),
               "revealed": res.get("revealed") or {}}
        series.results.append(rec)
        win_txt = "、".join(
            f"{NAMES[w]} 净{net[w]:+d}" for w in (res.get("winners") or []))
        emit({"type": "hand_end", **rec,
              "text": f"🏆 第 {hand_no} 局结束：{win_txt}；当前筹码 " +
                      "，".join(f"{NAMES[s]} {series.chips[s]}"
                                for s in range(n))})
    settle = series.settlement()
    emit({"type": "series_end", "settlement": settle,
          "results": series.results, "rebuys": list(series.rebuys)})
    return {"settlement": settle, "results": series.results,
            "rebuys": list(series.rebuys), "chips": list(series.chips)}


def _view_text(self, seat, hand_no, total_hands):
    lines = [f"第 {hand_no}/{total_hands} 局，{STREET_NAMES[self.street]}，"
             f"底池 {self.pot}，按钮 {NAMES[self.button]}。"]
    if self.board:
        mine = evaluate_best(self.hole[seat] + self.board)
        lines.append(f"公共牌：{hand_text(self.board)}；你的底牌 "
                     f"{hand_text(self.hole[seat])}，当前成牌 "
                     f"{hand_name_of(self.hole[seat] + self.board)}。")
    else:
        lines.append(f"你的底牌：{hand_text(self.hole[seat])}。")
    tc = self.to_call(seat)
    lines.append(f"当前注额 {self.current_bet}，你已投入本轮 "
                 f"{self.street_contrib[seat]}，跟注需 {tc}，"
                 f"你的剩余筹码 {self.stacks[seat]}。")
    table = []
    for s in range(self.n):
        tag = []
        if s == self.button:
            tag.append("按钮")
        if s == self.sb_seat:
            tag.append("小盲")
        if s == self.bb_seat:
            tag.append("大盲")
        if self.folded[s]:
            st = "已弃牌"
        elif self.stacks[s] == 0:
            st = "全下"
        else:
            st = f"筹码 {self.stacks[s]}"
        table.append(f"{NAMES[s]}{'(' + '/'.join(tag) + ')' if tag else ''}"
                     f"：{st}，本局共投入 {self.total_contrib[s]}")
    lines.append("牌桌：" + "；".join(table))
    if self.log:
        lines.append("最近动作：" + "；".join(self.log[-10:]))
    return "\n".join(lines)


HandState.view_text = _view_text


# ---------- AI 决策（模型只在合法动作里选编号） ----------

def fallback_index(actions, bb):
    """安全兜底：能让牌就让牌；否则小额跟注（≤1 个大盲）就跟；再否则弃牌。"""
    for i, a in enumerate(actions):
        if a["kind"] == "check":
            return i
    for i, a in enumerate(actions):
        if a["kind"] == "call" and a.get("cost", 0) <= bb:
            return i
    for i, a in enumerate(actions):
        if a["kind"] == "fold":
            return i
    return 0


def make_llm_decider(cfg, emit):
    """按座位模型配置生成 decide 函数（模式同 zhajinhua）。

    座位模型：cfg['seat_models'][i]['model'] 优先；否则走 model_settings
    的玩家行。只读 settings，不写回。非法编号 → 带纠正提示重试 1 次 →
    安全兜底。每次决策都 emit 一条 decision 事件供转录对账。
    """
    import llm
    from pydantic import BaseModel

    class TxChoice(BaseModel):
        action: int
        reason: str = ""

    seat_models = cfg.get("seat_models") or []
    bb = cfg["big_blind"]

    async def decide(seat, view, actions):
        model = None
        if seat < len(seat_models) and seat_models[seat]:
            model = seat_models[seat].get("model")
        if not model:
            model = llm.model_for("answer", category="player", slot=seat)
        listing = "\n".join(f"{i}. {a['label']}" for i, a in enumerate(actions))
        sys_prompt = (
            "你在玩德州扑克（无限/限注由牌局标注）。牌力：同花顺>四条>"
            "葫芦>同花>顺子>三条>两对>一对>高牌，7 张选 5。"
            "翻牌前底牌越强越积极；翻牌后结合公共牌判断成牌与听牌，"
            "注意底池赔率和自己的位置（按钮位最有利）。"
            "只能从给定的合法动作里选一个编号，不要发明动作。"
            "输出 JSON：{\"action\": 编号, \"reason\": \"一句话理由\"}。")
        user = f"{view}\n\n合法动作：\n{listing}\n\n你选哪个编号？"
        last_err = ""
        for attempt in range(2):
            try:
                prompt = user if attempt == 0 else (
                    user + f"\n\n⚠️ 上次输出不合法（{last_err}）。"
                    f"action 必须是 0–{len(actions) - 1} 的整数编号，重新选。")
                r = await llm.call_json(model, sys_prompt, prompt, TxChoice,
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
        idx = fallback_index(actions, bb)
        emit({"type": "decision", "seat": seat, "model": model,
              "action": idx, "reason": f"（兜底：{last_err}）",
              "fallback": True, "attempt": 2})
        return idx

    return decide
