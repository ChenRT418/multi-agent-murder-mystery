"""斗地主（AI 棋牌对局）：配置校验 + 规则引擎 + AI 决策跑局。

与跑得快同一套模式：独立规则引擎 + 独立房间（server.DoudizhuRoom），
牌型识别/比较/枚举全部走共享引擎 card_combos.py 的斗地主口径
（mode="doudizhu"），不另写牌型逻辑。规则引擎写死管状态，模型只在
引擎枚举的合法选项里选编号（叫分、出牌两段都是），选错重试、再错
走安全兜底；逐座位模型走 seat_models 覆盖（只影响本房间）。

【规则版本 v1（经典 3 人场，定死，改规则先改这里、card_combos.py
斗地主口径注释和开始页说明，三处保持一致）】
- 54 张全副（52 张 + 大小王）：每人 17 张，留 3 张底牌。定地主后
  底牌归地主并公开亮出（事件记录底牌；旁观上帝视角全可见）。
- 定地主阶段（设置 landlord_mode 四选一，默认 bid 叫分）：
  * bid 叫分：首叫者由发牌随机定（rng），顺时针每人恰好叫一次。
    合法选项 = 不叫（0 分）或高于当前最高分的 1/2/3 分；有人叫 3 分
    立即定地主（后面的人不再叫）。叫分最高者为地主。
  * grab 抢地主：从随机座位起依次问抢/不抢，每人恰好一次，后问的
    人可以抢走先前抢到的人；最后抢的人为地主，基础分 1 分，
    每多发生一次抢夺结算倍数 ×2（抢夺次数进倍数明细）。
  * random 随机指定：随机一名玩家为地主，基础分 1 分，不叫分。
  * rotate 轮流坐庄：按局号轮转（第 1 局座位 0、第 2 局座位 1……），
    基础分 1 分，不叫分。
  地主拿底牌并入其手牌（20 张），地主先出。叫分/抢地主全员不参与
  → 重新发牌（同一局内重发，每局的重发次数单独记录进转录）；
  同一局重发满 5 次仍无人，则不再重发，随机指定一名地主、基础
  按 1 分计（防死循环兜底，事件标注）。
- 洗牌开关（设置 shuffle，默认开）：关 = 不洗牌模式——系列首局用
  有序牌组（按 new_deck 构造顺序）发牌，之后每局用上一局回收的
  牌序发牌（回收顺序定死：本局全部已出牌按出牌顺序 + 各家余牌按
  座位序 + 未并入的底牌），牌序完全可复现；界面与事件标注「不洗牌」。
- 牌型（card_combos 斗地主口径）：单张/对子/三张/三带一/三带二
  （带一对）/顺子（≥5）/连对（≥3 对）/飞机不带/飞机带翅膀（每组
  三张带 2 张翅膀，可单可对混搭、每点至多占 2 张翅膀位）/四带二
  （四张同点带 2 张，或带 2 对共 8 张；不是炸弹）/炸弹（四张同点）/
  王炸（双王）。管上关系：王炸管一切，王炸无牌可管；炸弹管除王炸
  外的一切；其余同型同长同组数比主值。
- 出牌阶段同跑得快流程：地主先出，可过版（有牌能管也可过），其余
  两家都过后最后出牌者重新领出，领出不能过。报张：任一玩家出牌后
  剩 2 张或 1 张时公开报张（本版定死剩 2 张起提示）。
- 结算翻倍（定死口径）：基础分 = 叫分档（1/2/3），抢地主/随机/
  轮庄模式为 1；倍数 = 2 的（炸弹数 + 王炸数 + 春天 1 + 抢夺次数-1）
  次方——即每个炸弹 ×2、王炸 ×2、春天 ×2。设置 bomb_double 关时
  炸弹与王炸都不翻倍；设置 spring 关时春天不翻倍。单份 = 基础分
  × 倍数。地主胜：地主 +2 份、两名农民
  各 -1 份；农民胜：地主 -2 份、两名农民各 +1 份（农民同队、
  零和）。春天判定：地主胜且两名农民全程一张牌都没出过，或农民
  胜且地主全程只出过一手牌（即开局领出的那一手）。系列多局累计
  总分出总分榜；每局结算事件带倍数构成明细（基础/炸弹/王炸/
  春天/倍数/单份）。
- AI 呈现裁剪：同跑得快，合法出牌集超过 MAX_PRESENT(40) 时按
  「最小管上优先」裁剪——非炸弹按主值/张数升序取前若干，炸弹与
  王炸永远全保留，过牌选项永远保留。
- AI 兜底：模型输出非法编号重试 1 次（带纠正提示）；仍非法或
  调用失败时——叫分兜底不叫；出牌兜底同跑得快（跟牌出最小可管、
  管不上过牌、首出出最小组合）。
"""

import random

import card_combos as cc

PLAYERS = 3
DEFAULT_HANDS = 5
MAX_HANDS = 50
HAND_SIZE = 17
BOTTOM_SIZE = 3
MAX_PRESENT = 40
MAX_REDEAL = 5          # 同一局全员不叫的重发上限，超过强制指定地主

NAMES = ["阿斗", "阿地", "阿主"]
MODE = "doudizhu"
card_text = cc.card_text
cards_text = cc.cards_text


# ---------- 配置 ----------

def validate_config(cfg):
    """校验斗地主配置。返回 (规范化配置 dict, 错误列表)。

    配置：{hands: 局数 1–50（默认 5）, players: 固定 3（给别的值报错）,
    shuffle: 洗牌开关（默认开）, landlord_mode: 定地主方式
    bid（默认叫分）/grab/random/rotate, bomb_double: 炸弹翻倍开关
    （默认开）, spring: 春天翻倍开关（默认开）,
    seat_models: 可选 [{model: str}] 按座位覆盖模型（只影响本房间）}。
    """
    cfg = dict(cfg or {})
    errors = []
    if cfg.get("players") is not None:
        try:
            if int(cfg["players"]) != PLAYERS:
                errors.append(f"斗地主固定 {PLAYERS} 人")
        except (TypeError, ValueError):
            errors.append("人数必须是数字")
    try:
        hands = int(cfg.get("hands", DEFAULT_HANDS))
    except (TypeError, ValueError):
        errors.append("局数必须是数字")
        hands = DEFAULT_HANDS
    if not (1 <= hands <= MAX_HANDS):
        errors.append(f"局数须在 1–{MAX_HANDS} 之间")
    shuffle = cfg.get("shuffle", True)
    shuffle = shuffle if isinstance(shuffle, bool) else bool(shuffle)
    landlord_mode = cfg.get("landlord_mode", "bid")
    if landlord_mode not in ("bid", "grab", "random", "rotate"):
        errors.append("landlord_mode（定地主方式）只能是 "
                      "bid/grab/random/rotate")
        landlord_mode = "bid"
    bomb_double = cfg.get("bomb_double", True)
    bomb_double = bomb_double if isinstance(bomb_double, bool) \
        else bool(bomb_double)
    spring = cfg.get("spring", True)
    spring = spring if isinstance(spring, bool) else bool(spring)
    seat_models = []
    raw_sm = cfg.get("seat_models") or []
    if not isinstance(raw_sm, list):
        errors.append("seat_models 必须是列表")
        raw_sm = []
    for i in range(PLAYERS):
        item = raw_sm[i] if i < len(raw_sm) else None
        model = None
        if isinstance(item, dict):
            model = item.get("model") or None
        elif isinstance(item, str):
            model = item or None
        seat_models.append({"model": model} if model else None)
    anim = cfg.get("anim_speed", "normal")
    out = {"players": PLAYERS, "hands": hands, "seat_models": seat_models,
           "shuffle": shuffle, "landlord_mode": landlord_mode,
           "bomb_double": bomb_double, "spring": spring,
           "anim_speed": anim if anim in ("normal", "fast", "off")
           else "normal"}
    return out, errors


def build_config_yaml(cfg):
    """把房间配置落成 YAML 文本（只做记录，不走剧本引擎）。"""
    import yaml
    return yaml.safe_dump(
        {"meta": {"game_type": "doudizhu", "mode": "auto",
                  "doudizhu_config": cfg}},
        allow_unicode=True, sort_keys=False)


# ---------- 牌库 ----------

def new_deck():
    """54 张：点 3–15 × 4 花色（52 张）+ 小王 + 大王。"""
    deck = [(s, r) for s in range(4) for r in range(3, 16)]
    deck += [cc.SMALL_JOKER, cc.BIG_JOKER]
    assert len(deck) == 54
    return deck


def sort_hand(cards):
    return sorted(cards, key=lambda c: (c[1], c[0]))


def deal(rng):
    """洗牌发牌：返回 (3 手各 17 张, 底牌 3 张)。"""
    deck = new_deck()
    rng.shuffle(deck)
    return deal_from(deck)


def deal_from(deck):
    """按给定牌序发牌（不洗牌模式用）：前 51 张依次给三家，余 3 张底牌。"""
    assert len(deck) == 54
    hands = [deck[i * HAND_SIZE:(i + 1) * HAND_SIZE] for i in range(PLAYERS)]
    bottom = deck[PLAYERS * HAND_SIZE:]
    assert len(bottom) == BOTTOM_SIZE
    return [sort_hand(h) for h in hands], sort_hand(bottom)


# ---------- 单局状态机（叫分 + 出牌两段） ----------

class HandState:
    """一局斗地主。引擎写死管状态：叫分走 legal_bid_options/apply_bid，
    出牌走 legal_options/apply，两段都只能按引擎枚举推进。

    阶段流转：bidding（叫分）→ playing（出牌）→ over。
    叫分全员不叫时 bidding_failed=True，本局作废，由系列层重发。
    """

    def __init__(self, hands, bottom, first_bidder, cfg=None):
        cfg = cfg or {}
        self.bomb_double = bool(cfg.get("bomb_double", True))
        self.spring_on = bool(cfg.get("spring", True))
        self.grabs = 0                     # 抢地主模式的抢夺次数
        self.grab_votes = [None] * PLAYERS
        self.played_cards = []             # 全部已出牌（不洗牌回收用）
        self._bottom_merged = False
        self.hands = [sort_hand(list(h)) for h in hands]
        assert all(len(h) == HAND_SIZE for h in self.hands)
        self.bottom = sort_hand(list(bottom))
        assert len(self.bottom) == BOTTOM_SIZE
        self.first_bidder = first_bidder
        self.bid_order = [(first_bidder + i) % PLAYERS for i in range(PLAYERS)]
        self.bid_idx = 0
        self.bids = [None] * PLAYERS       # 每人叫分（None=还没叫）
        self.highest = 0
        self.highest_bidder = None
        self.phase = "bidding"
        self.bidding_failed = False
        self.forced_landlord = False
        self.landlord = None
        self.bid_value = 0
        # 出牌段状态（定地主后才有意义）
        self.current = None
        self.last_play = None
        self.last_seat = None
        self.passes = 0
        self.over = False
        self.winner = None
        self.played_count = [0] * PLAYERS   # 每人已出张数（守恒对账）
        self.plays_made = [0] * PLAYERS     # 每人出牌手数（春天判定）
        self.bomb_count = 0
        self.rocket_count = 0
        self.log = []

    # ----- 叫分段 -----
    @property
    def current_bidder(self):
        if self.phase != "bidding":
            return None
        return self.bid_order[self.bid_idx]

    def legal_bid_options(self, seat):
        """枚举某座位当前合法叫分选项 [{kind: bid, bid, label}]。"""
        if self.phase != "bidding" or seat != self.current_bidder:
            return []
        opts = [{"kind": "bid", "bid": 0, "label": "不叫"}]
        for v in range(self.highest + 1, 4):
            opts.append({"kind": "bid", "bid": v, "label": f"叫 {v} 分"})
        return opts

    def apply_bid(self, seat, option):
        """执行一个合法叫分选项。返回事件 dict。非法直接抛 ValueError。"""
        if self.phase != "bidding" or seat != self.current_bidder:
            raise ValueError("没轮到该座位叫分或叫分已结束")
        if option.get("kind") != "bid":
            raise ValueError("叫分阶段只能选叫分选项")
        v = option["bid"]
        if v != 0 and not (self.highest < v <= 3):
            raise ValueError(f"叫分 {v} 不合法：必须高于当前最高 {self.highest} 或不叫")
        self.bids[seat] = v
        ev = {"seat": seat, "kind": "bid", "bid": v}
        if v > self.highest:
            self.highest = v
            self.highest_bidder = seat
        ev["text"] = (f"{NAMES[seat]} {'不叫' if v == 0 else f'叫 {v} 分'}"
                      f"（当前最高 {self.highest} 分）")
        self.log.append(ev["text"])
        if v == 3:
            self._finish_bidding()
        else:
            self.bid_idx += 1
            if self.bid_idx >= PLAYERS:
                self._finish_bidding()
        ev["landlord"] = self.landlord
        ev["bidding_done"] = self.phase != "bidding"
        return ev

    def _finish_bidding(self):
        if self.highest_bidder is None:
            self.phase = "bidding_done"
            self.bidding_failed = True
            return
        self.landlord = self.highest_bidder
        self.bid_value = self.highest
        self._assign_landlord()

    def force_landlord(self, seat):
        """重发上限兜底：随机指定地主、叫分按 1 分计（见模块头注）。"""
        assert self.bidding_failed or self.phase == "bidding_done"
        self.landlord = seat
        self.bid_value = 1
        self.forced_landlord = True
        self.bidding_failed = False
        self._assign_landlord()

    def designate_landlord(self, seat):
        """random/rotate 模式：直接指定地主，基础分 1 分，不叫分。"""
        assert self.phase == "bidding"
        self.landlord = seat
        self.bid_value = 1
        self._assign_landlord()

    # ----- 抢地主段（与叫分共用 bidding 阶段与 bid_order） -----
    def legal_grab_options(self, seat):
        """枚举某座位当前合法抢地主选项 [{kind: grab, grab, label}]。"""
        if self.phase != "bidding" or seat != self.current_bidder:
            return []
        return [{"kind": "grab", "grab": False, "label": "不抢"},
                {"kind": "grab", "grab": True, "label": "抢地主"}]

    def apply_grab(self, seat, option):
        """执行一个抢地主选项。最后抢到的人为地主；全员不抢则
        bidding_failed（系列层重发）。返回事件 dict。"""
        if self.phase != "bidding" or seat != self.current_bidder:
            raise ValueError("没轮到该座位抢地主或已结束")
        if option.get("kind") != "grab":
            raise ValueError("抢地主阶段只能选抢/不抢")
        grab = bool(option["grab"])
        self.grab_votes[seat] = grab
        if grab:
            self.grabs += 1
            self.highest_bidder = seat
        ev = {"seat": seat, "kind": "grab", "grab": grab,
              "text": f"{NAMES[seat]} {'抢地主' if grab else '不抢'}"
                      f"（已抢 {self.grabs} 次）"}
        self.log.append(ev["text"])
        self.bid_idx += 1
        if self.bid_idx >= PLAYERS:
            if self.highest_bidder is None:
                self.phase = "bidding_done"
                self.bidding_failed = True
            else:
                self.landlord = self.highest_bidder
                self.bid_value = 1
                self._assign_landlord()
        ev["landlord"] = self.landlord
        ev["bidding_done"] = self.phase != "bidding"
        return ev

    def _assign_landlord(self):
        self.hands[self.landlord] = sort_hand(
            self.hands[self.landlord] + self.bottom)
        self._bottom_merged = True
        self.phase = "playing"
        self.current = self.landlord

    def collect_cards(self):
        """不洗牌模式的回收牌序（定死）：已出牌（出牌顺序）+ 各家
        余牌（座位序）+ 底牌（仅当底牌未并入地主手牌时）。共 54 张。"""
        out = list(self.played_cards)
        for s in range(PLAYERS):
            out.extend(self.hands[s])
        if not self._bottom_merged:
            out.extend(self.bottom)
        assert len(out) == 54, f"回收牌数 {len(out)} != 54"
        return out

    def bid_view_text(self, seat, hand_no, total_hands):
        lines = [f"第 {hand_no}/{total_hands} 局，叫分阶段。"
                 f"你是 {NAMES[seat]}。"]
        lines.append(f"你的手牌（{len(self.hands[seat])} 张）："
                     f"{cards_text(self.hands[seat])}")
        if self.highest:
            lines.append(f"当前最高叫分：{self.highest} 分"
                         f"（{NAMES[self.highest_bidder]}），"
                         f"你只能叫更高的分或不叫。")
        else:
            lines.append("还没人叫分，你可以叫 1/2/3 分或不叫。")
        lines.append("叫分最高者当地主，拿 3 张底牌（共 20 张）先出；"
                     "地主对两名农民（同队）。基础分 = 叫分档，"
                     "炸弹/王炸/春天都会让结算翻倍。手牌越强越值得叫高分。")
        if self.log:
            lines.append("叫分记录：" + "；".join(self.log))
        return "\n".join(lines)

    # ----- 出牌段 -----
    def _lead_plays(self, seat):
        last = None if (self.last_seat is None or self.last_seat == seat) \
            else self.last_play
        plays = cc.enumerate_plays(self.hands[seat], last, mode=MODE)
        return plays, last

    def legal_options(self, seat):
        """枚举某座位当前合法出牌选项（裁剪口径同跑得快：炸弹/王炸
        与过牌永不裁）。"""
        if self.phase != "playing" or self.over or seat != self.current:
            return []
        plays, last = self._lead_plays(seat)
        if len(plays) > MAX_PRESENT:
            bombs = [p for p in plays if p.is_bomb_like]
            rest = [p for p in plays if not p.is_bomb_like]
            plays = rest[:max(0, MAX_PRESENT - len(bombs))] + bombs
        opts = [{"kind": "play", "cards": list(p.cards), "play": p,
                 "label": p.label()} for p in plays]
        if last is not None:
            opts.append({"kind": "pass", "label": "过牌（不要）"})
        return opts

    def apply(self, seat, option):
        """执行一个合法出牌选项。返回事件 dict。非法直接抛 ValueError。"""
        if self.phase != "playing" or self.over or seat != self.current:
            raise ValueError("没轮到该座位或本局已结束")
        kind = option["kind"]
        ev = {"seat": seat, "kind": kind}
        if kind == "pass":
            _, last = self._lead_plays(seat)
            if last is None:
                raise ValueError("首出不能过牌")
            self.passes += 1
            ev["text"] = f"{NAMES[seat]} 过牌"
            self.log.append(ev["text"])
            self._advance()
            return ev
        cards = list(option["cards"])
        hand = self.hands[seat]
        rest = list(hand)
        for c in cards:
            if c not in rest:
                raise ValueError(f"手里没有这张牌：{card_text(c)}")
            rest.remove(c)
        play = cc.classify(cards, mode=MODE)
        if play is None:
            raise ValueError(f"不是合法牌型：{cards_text(cards)}")
        _, last = self._lead_plays(seat)
        if not cc.can_beat(play, last):
            raise ValueError(f"管不上：{play.label()}")
        self.hands[seat] = sort_hand(rest)
        self.played_count[seat] += len(cards)
        self.played_cards.extend(cards)
        self.plays_made[seat] += 1
        self.last_play = play
        self.last_seat = seat
        self.passes = 0
        if play.is_bomb:
            self.bomb_count += 1
            ev["bomb"] = True
        if play.is_rocket:
            self.rocket_count += 1
            ev["rocket"] = True
        ev["cards"] = cards_text(cards)
        ev["play_type"] = play.type
        ev["remaining"] = len(rest)
        ev["text"] = (f"{NAMES[seat]} 出 {play.name} {cards_text(cards)}"
                      f"（剩 {len(rest)} 张）")
        if play.is_bomb:
            ev["text"] += " 💣 炸弹（结算 ×2）"
        if play.is_rocket:
            ev["text"] += " 🚀 王炸（结算 ×2）"
        if len(rest) in (1, 2):
            ev["report"] = True
            ev["report_count"] = len(rest)
            ev["text"] += f" ⚠️ {NAMES[seat]} 报张：只剩 {len(rest)} 张！"
        self.log.append(ev["text"])
        if not rest:
            self.over = True
            self.winner = seat
            ev["winner"] = seat
            return ev
        self._advance()
        return ev

    def _advance(self):
        self.current = (self.current + 1) % PLAYERS
        if self.passes >= PLAYERS - 1 and self.current == self.last_seat:
            self.last_play = None
            self.passes = 0

    def remaining(self):
        return [len(h) for h in self.hands]

    # ----- 结算 -----
    def is_spring(self):
        """春天：地主胜且农民全程零出牌，或农民胜且地主只出过一手。"""
        if not self.over:
            return False
        if self.winner == self.landlord:
            return all(self.played_count[s] == 0
                       for s in range(PLAYERS) if s != self.landlord)
        return self.plays_made[self.landlord] == 1

    def breakdown(self):
        """倍数构成明细（结算面板/日志对账用）。未结束返回 None。
        bomb_double 关时炸弹/王炸不计入倍数；spring 关时春天不计；
        抢地主每多抢一次 ×2（grabs-1 次方）。"""
        if not self.over:
            return None
        spring = self.is_spring() and self.spring_on
        bomb_term = (self.bomb_count + self.rocket_count) \
            if self.bomb_double else 0
        mult = 2 ** (bomb_term + (1 if spring else 0)
                     + max(0, self.grabs - 1))
        return {"base": self.bid_value, "bombs": self.bomb_count,
                "rockets": self.rocket_count, "spring": spring,
                "grabs": self.grabs, "bomb_double": self.bomb_double,
                "multiplier": mult, "unit": self.bid_value * mult}

    def scores(self):
        """本局得分（零和，农民同队）：单份 = 叫分 × 倍数；地主胜
        +2 份/农民各 -1 份，农民胜反之。"""
        if not self.over:
            return None
        unit = self.breakdown()["unit"]
        out = [0] * PLAYERS
        if self.winner == self.landlord:
            out[self.landlord] = 2 * unit
            for s in range(PLAYERS):
                if s != self.landlord:
                    out[s] = -unit
        else:
            out[self.landlord] = -2 * unit
            for s in range(PLAYERS):
                if s != self.landlord:
                    out[s] = unit
        return out

    # ----- 给模型的局面描述 -----
    def view_text(self, seat, hand_no, total_hands, totals_note=""):
        role = "地主" if seat == self.landlord else "农民"
        lines = [f"第 {hand_no}/{total_hands} 局。你是 {NAMES[seat]}"
                 f"（{role}），地主是 {NAMES[self.landlord]}"
                 f"（叫分 {self.bid_value} 分）。"]
        lines.append(f"底牌（公开）：{cards_text(self.bottom)}")
        lines.append(f"你的手牌（{len(self.hands[seat])} 张）："
                     f"{cards_text(self.hands[seat])}")
        _, last = self._lead_plays(seat)
        if last is None:
            lines.append("轮到你领出（新一轮首出），可出任意合法牌型，不能过牌。")
        else:
            lines.append(f"桌面上是 {NAMES[self.last_seat]} 的 "
                         f"{self.last_play.label()}，你必须管上或过牌"
                         f"（有牌能管也可以过）。")
        if self.bomb_count or self.rocket_count:
            lines.append(f"本局已出炸弹 {self.bomb_count} 个、王炸 "
                         f"{self.rocket_count} 个（每个让结算 ×2）。")
        table = []
        for s in range(PLAYERS):
            tag = "地主" if s == self.landlord else "农民"
            note = (f"（⚠️只剩 {len(self.hands[s])} 张）"
                    if len(self.hands[s]) in (1, 2) else "")
            table.append(f"{NAMES[s]}（{tag}）剩 {len(self.hands[s])} 张{note}")
        lines.append("各家余牌：" + "；".join(table) + f"。{totals_note}")
        if role == "农民":
            lines.append("你是农民：与另一名农民同队，先出完任意一人即农民方胜，"
                         "注意配合队友、拦地主。")
        if self.log:
            lines.append("最近动作：" + "；".join(self.log[-8:]))
        return "\n".join(lines)


# ---------- 系列（多局 + 累计总分） ----------

async def play_series(cfg, decide_bid, decide_play, emit, delay=0.0, rng=None):
    """跑完整个系列。decide_bid/decide_play(seat, view_text, options)
    -> 选项下标（async）；emit(event_dict) 收全程事件。
    返回系列账 dict。"""
    import asyncio
    rng = rng or random.Random()
    total_hands = cfg["hands"]
    totals = [0] * PLAYERS
    team_wins = [0] * PLAYERS
    landlord_hands = [0] * PLAYERS
    landlord_wins = [0] * PLAYERS
    results = []
    shuffle_on = cfg.get("shuffle", True)
    landlord_mode = cfg.get("landlord_mode", "bid")
    shoe = None        # 不洗牌模式的当前牌序（54 张，跨局回收）
    emit({"type": "series_start", "players": PLAYERS, "hands": total_hands,
          "names": NAMES, "shuffle": shuffle_on,
          "landlord_mode": landlord_mode,
          "bomb_double": bool(cfg.get("bomb_double", True)),
          "spring": bool(cfg.get("spring", True))})
    for hand_no in range(1, total_hands + 1):
        # 发牌 + 定地主；叫分/抢地主全员不参与则重发（上限兜底）
        redeals = 0
        while True:
            if shuffle_on:
                hands, bottom = deal(rng)
            else:
                if shoe is None:
                    shoe = new_deck()
                hands, bottom = deal_from(shoe)
            first_bidder = rng.randrange(PLAYERS)
            hand = HandState(hands, bottom, first_bidder, cfg)
            mode_txt = {"bid": f"{NAMES[first_bidder]} 先叫分",
                        "grab": f"{NAMES[first_bidder]} 先抢地主",
                        "random": "随机指定地主",
                        "rotate": "本局轮庄定地主"}[landlord_mode]
            emit({"type": "deal", "hand_no": hand_no, "redeal": redeals,
                  "first_bidder": first_bidder, "shuffle": shuffle_on,
                  "landlord_mode": landlord_mode,
                  "hands": {s: cards_text(hand.hands[s])
                            for s in range(PLAYERS)},
                  "bottom": cards_text(bottom),
                  "text": f"🎴 第 {hand_no}/{total_hands} 局发牌"
                          + ("（不洗牌）" if not shuffle_on else "")
                          + (f"（第 {redeals} 次重发）" if redeals else "")
                          + f"：每人 17 张，底牌 {cards_text(bottom)}，"
                          + mode_txt})
            if landlord_mode == "random":
                hand.designate_landlord(rng.randrange(PLAYERS))
            elif landlord_mode == "rotate":
                hand.designate_landlord((hand_no - 1) % PLAYERS)
            elif landlord_mode == "grab":
                while hand.phase == "bidding":
                    seat = hand.current_bidder
                    options = hand.legal_grab_options(seat)
                    view = hand.bid_view_text(seat, hand_no, total_hands)
                    idx = await decide_bid(seat, view, options)
                    ev = hand.apply_grab(seat, options[idx])
                    emit({"type": "bid_action", "hand_no": hand_no, **ev})
                    if delay:
                        await asyncio.sleep(delay)
            else:
                while hand.phase == "bidding":
                    seat = hand.current_bidder
                    options = hand.legal_bid_options(seat)
                    view = hand.bid_view_text(seat, hand_no, total_hands)
                    idx = await decide_bid(seat, view, options)
                    ev = hand.apply_bid(seat, options[idx])
                    emit({"type": "bid_action", "hand_no": hand_no, **ev})
                    if delay:
                        await asyncio.sleep(delay)
            if not hand.bidding_failed:
                break
            if not shuffle_on:
                shoe = hand.collect_cards()
            redeals += 1
            if redeals > MAX_REDEAL:
                forced = rng.randrange(PLAYERS)
                hand.force_landlord(forced)
                emit({"type": "forced_landlord", "hand_no": hand_no,
                      "landlord": forced,
                      "text": f"⚠️ 第 {hand_no} 局无人定地主且重发已达上限"
                              f"（{MAX_REDEAL} 次），随机指定 "
                              f"{NAMES[forced]} 为地主（按 1 分计）"})
                break
            emit({"type": "redeal", "hand_no": hand_no, "redeal": redeals,
                  "text": f"🔄 第 {hand_no} 局无人定地主，重新发牌"
                          f"（重发 {redeals}/{MAX_REDEAL}）"})
        landlord_hands[hand.landlord] += 1
        mode_note = {"bid": f"以 {hand.bid_value} 分叫分",
                     "grab": f"抢得地主（共 {hand.grabs} 次抢夺，"
                             f"基础 1 分）",
                     "random": "随机指定（基础 1 分）",
                     "rotate": "轮流坐庄（基础 1 分）"}[landlord_mode]
        emit({"type": "landlord", "hand_no": hand_no,
              "landlord": hand.landlord, "bid": hand.bid_value,
              "mode": landlord_mode, "grabs": hand.grabs,
              "bottom": cards_text(hand.bottom), "redeal": redeals,
              "forced": hand.forced_landlord,
              "hands": {s: cards_text(hand.hands[s]) for s in range(PLAYERS)},
              "text": f"👑 {NAMES[hand.landlord]} {mode_note}"
                      f"成为地主，底牌 {cards_text(hand.bottom)} 并入其手牌"
                      f"（20 张），地主先出"})
        steps = 0
        while not hand.over:
            steps += 1
            if steps > 3000:
                raise RuntimeError("单局步数超过 3000，疑似死循环")
            seat = hand.current
            options = hand.legal_options(seat)
            totals_note = "当前总分：" + "，".join(
                f"{NAMES[s]} {totals[s]}" for s in range(PLAYERS))
            view = hand.view_text(seat, hand_no, total_hands, totals_note)
            idx = await decide_play(seat, view, options)
            ev = hand.apply(seat, options[idx])
            emit({"type": "action", "hand_no": hand_no, **ev})
            if delay:
                await asyncio.sleep(delay)
        sc = hand.scores()
        bd = hand.breakdown()
        if not shuffle_on:
            shoe = hand.collect_cards()
        for s in range(PLAYERS):
            totals[s] += sc[s]
        if hand.winner == hand.landlord:
            team_wins[hand.landlord] += 1
            landlord_wins[hand.landlord] += 1
        else:
            for s in range(PLAYERS):
                if s != hand.landlord:
                    team_wins[s] += 1
        rec = {"hand_no": hand_no, "landlord": hand.landlord,
               "bid": hand.bid_value, "winner": hand.winner,
               "landlord_win": hand.winner == hand.landlord,
               "scores": sc, "breakdown": bd, "redeal": redeals,
               "remaining": hand.remaining(), "totals_after": list(totals)}
        results.append(rec)
        mult_note = (f"基础 {bd['base']} 分 × 倍数 {bd['multiplier']}"
                     f"（炸弹 {bd['bombs']}、王炸 {bd['rockets']}"
                     + ("、春天" if bd["spring"] else "")
                     + (f"、抢夺 {bd['grabs']} 次" if bd["grabs"] > 1
                        else "")
                     + ("、炸弹翻倍关" if not bd["bomb_double"] else "")
                     + "）"
                     f"，单份 {bd['unit']}")
        emit({"type": "hand_end", **rec,
              "text": f"🏆 第 {hand_no} 局结束："
                      f"{NAMES[hand.winner]} 先出完，"
                      f"{'地主' if hand.winner == hand.landlord else '农民'}方胜；"
                      f"{mult_note}；本局得分 " +
                      "，".join(f"{NAMES[s]} {sc[s]:+d}" for s in range(PLAYERS)) +
                      f"；总分 " +
                      "，".join(f"{NAMES[s]} {totals[s]}" for s in range(PLAYERS))})
    settle = [{"seat": s, "name": NAMES[s], "score": totals[s],
               "hands_won": team_wins[s],
               "landlord_hands": landlord_hands[s],
               "landlord_wins": landlord_wins[s]} for s in range(PLAYERS)]
    settle.sort(key=lambda r: -r["score"])
    emit({"type": "series_end", "settlement": settle, "results": results})
    return {"settlement": settle, "results": results, "totals": totals}


# ---------- AI 决策（模型只在合法选项里选编号） ----------

def fallback_bid_index(options):
    """叫分兜底：不叫。"""
    for i, o in enumerate(options):
        if o.get("bid") == 0:
            return i
    return 0


def fallback_index(state, seat, options):
    """出牌兜底（同跑得快）：跟牌出最小可管（选项已按主值升序、
    炸弹/王炸排最后，不会误烧），管不上过牌；首出出第一个选项。"""
    for i, o in enumerate(options):
        if o["kind"] == "play":
            return i
    for i, o in enumerate(options):
        if o["kind"] == "pass":
            return i
    return 0


def make_llm_decider(cfg, emit):
    """按座位模型配置生成 (decide_bid, decide_play, stats)。

    座位模型：cfg['seat_models'][i]['model'] 优先；否则走
    model_settings 的玩家行。只读 settings，不写回。非法编号 →
    带纠正提示重试 1 次 → 安全兜底（叫分不叫 / 出牌同跑得快）。
    stats 按叫分/出牌分开记真实调用量（以 llm.USAGE 前后差分计，
    含 call_json 内部重试的调用）。
    """
    import llm
    from pydantic import BaseModel

    class DdzChoice(BaseModel):
        action: int
        reason: str = ""

    seat_models = cfg.get("seat_models") or []
    stats = {ph: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                  "total_tokens": 0} for ph in ("bid", "play")}

    def _model_for_seat(seat):
        model = None
        if seat < len(seat_models) and seat_models[seat]:
            model = seat_models[seat].get("model")
        if not model:
            model = llm.model_for("answer", category="player", slot=seat)
        return model

    def _usage_snapshot():
        u = llm.USAGE
        return (u["calls"], u["prompt_tokens"], u["completion_tokens"],
                u["total_tokens"])

    async def _choose(seat, view, options, phase, sys_prompt):
        model = _model_for_seat(seat)
        before = _usage_snapshot()
        try:
            listing = "\n".join(
                f"{i}. {o['label']}" for i, o in enumerate(options))
            user = f"{view}\n\n合法选项：\n{listing}\n\n你选哪个编号？"
            last_err = ""
            for attempt in range(2):
                try:
                    prompt = user if attempt == 0 else (
                        user + f"\n\n⚠️ 上次输出不合法（{last_err}）。"
                        f"action 必须是 0–{len(options) - 1} 的整数编号，重新选。")
                    r = await llm.call_json(
                        model, sys_prompt, prompt, DdzChoice,
                        retries=1, category="player", slot=seat)
                    if isinstance(r.action, int) and 0 <= r.action < len(options):
                        emit({"type": "decision", "phase": phase,
                              "seat": seat, "model": model,
                              "action": r.action, "reason": r.reason,
                              "fallback": False, "attempt": attempt})
                        return r.action
                    last_err = f"编号 {r.action!r} 越界"
                except Exception as e:
                    last_err = f"{type(e).__name__}: {e}"
            idx = (fallback_bid_index(options) if phase == "bid"
                   else fallback_index(None, seat, options))
            emit({"type": "decision", "phase": phase, "seat": seat,
                  "model": model, "action": idx,
                  "reason": f"（兜底：{last_err}）",
                  "fallback": True, "attempt": 2})
            return idx
        finally:
            after = _usage_snapshot()
            st = stats[phase]
            st["calls"] += after[0] - before[0]
            st["prompt_tokens"] += after[1] - before[1]
            st["completion_tokens"] += after[2] - before[2]
            st["total_tokens"] += after[3] - before[3]

    async def decide_bid(seat, view, options):
        sys_prompt = (
            "你在玩斗地主（3 人，54 张牌每人 17 张，3 张底牌）。"
            "现在是叫分阶段：叫分最高者当地主，拿底牌凑 20 张先出，"
            "独自对两名农民（同队）。基础分 = 叫分档（1/2/3），"
            "炸弹、王炸、春天都会让结算翻倍，叫分越高赢输越大。"
            "牌强（有炸弹/王炸/大牌多）就敢叫高分，牌弱就不要勉强。"
            "只能从给定的合法选项里选一个编号，不要发明选项。"
            "输出 JSON：{\"action\": 编号, \"reason\": \"一句话理由\"}。")
        return await _choose(seat, view, options, "bid", sys_prompt)

    async def decide_play(seat, view, options):
        sys_prompt = (
            "你在玩斗地主（3 人）：地主独自对两名农民（同队），"
            "任意一方先出完手牌即该方胜。牌型：单张/对子/三张/"
            "三带一/三带二/顺子（≥5）/连对（≥3对）/飞机（可带翅膀）/"
            "四带二/炸弹（四张同点）/王炸（双王，最大）。"
            "跟牌必须同型同长比主值大，管不上或不想管可以过牌；"
            "领出不能过牌。炸弹和王炸会让本局结算翻倍，慎用。"
            "农民之间要配合：队友快出完时帮他让路，拦住地主。"
            "只能从给定的合法选项里选一个编号，不要发明出法。"
            "输出 JSON：{\"action\": 编号, \"reason\": \"一句话理由\"}。")
        return await _choose(seat, view, options, "play", sys_prompt)

    return decide_bid, decide_play, stats
