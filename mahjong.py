"""麻将·四川血战到底（AI 棋牌对局）：配置校验 + 规则引擎 + AI 决策跑局。

与德州同一套模式：独立规则引擎 + 独立房间（server.MahjongRoom），
规则引擎写死管状态，模型只在引擎枚举的合法动作里选编号，选错重试、
再错走托管兜底；逐座位模型走 seat_models 覆盖（只影响本房间）。

【规则版本 v1（四川麻将·血战到底，定死，改规则先改这里和开始页说明）】
- 4 人固定；筒/条/万三门 108 张（每门 1–9 点 ×4 张），无字牌无花。
- 定缺（设置可关）：开局发牌后每家选一门作缺门，整局手牌留有缺门
  牌就不能胡（胡牌判定硬约束）；缺门牌不能碰/杠（引擎不给选项）。
- 不吃，只碰/杠/胡。一炮多响：同一张打出牌可多家胡（胡优先于碰杠）。
- 血战到底（默认）：一家胡牌后停手（不再摸打、不参与后续收支），
  其余人继续，直到 3 家胡牌或牌墙摸完。设置可改「打完一局即止」：
  第一家胡牌整局立即结束。
- 杠与即时结算（刮风下雨，只在未胡玩家之间转移）：
  * 直杠（杠别人打出的牌）：打出者付 2 分给杠者。
  * 巴杠（已有碰牌再补一张，又叫弯杠）：其余未胡玩家各付 1 分；
    补杠的牌可被抢杠——别人能用这张牌胡牌时可抢，抢成则杠作废、
    抢杠者按点炮结算（杠者付），番型加「抢杠」。
  * 暗杠（手里四张同牌自杠）：其余未胡玩家各付 2 分，不能被抢。
  杠完从牌墙补摸一张再打（补摸自摸算杠上花）。
- 番型与计分（简化版，番数相加后按封顶番截断，默认封顶 3 番；
  得分单位 = 2^(番-1)）：
  平胡 1 番；碰碰胡 +1；七对 +1（有四张同牌算龙七对再 +1）；
  清一色 +2；杠上花 +1；抢杠 +1。
  自摸：其余未胡玩家各付 单位分 + 1（加底）。点炮：点炮者付单位分。
- 流局（牌墙摸完仍未打完）：查叫——未胡且听牌者为赢家，未听者赔
  听牌者封顶番单位分；手里还留缺门牌的是花猪，花猪赔双倍。
  （定缺关时无花猪。）
- 庄家每局顺时针轮转，庄家先摸先打。
- AI 托管兜底：摸打时先打缺门、否则打最孤张（同牌/邻牌最少者）；
  自摸可胡时兜底直接胡；响应（碰/杠/胡）兜底：能胡则胡、否则过；
  定缺兜底选手里张数最少的一门。
"""

import random

PLAYERS = 4
DEFAULT_HANDS = 3
MAX_HANDS = 50

NAMES = ["阿万", "阿条", "阿筒", "阿椒"]
SUIT_NAMES = ["万", "条", "筒"]
CAP_CHOICES = (0, 3, 5)          # 0 = 不封顶
DEFAULT_CAP = 3


def tile_text(t):
    s, r = t
    return f"{r}{SUIT_NAMES[s]}"


def tiles_text(tiles):
    return " ".join(tile_text(t) for t in tiles)


def sort_tiles(tiles):
    return sorted(tiles, key=lambda t: (t[0], t[1]))


def _counts(tiles):
    c = {}
    for t in tiles:
        c[t] = c.get(t, 0) + 1
    return c


# ---------- 配置 ----------

def validate_config(cfg):
    """校验麻将配置。返回 (规范化配置 dict, 错误列表)。

    配置：{players: 固定 4, hands: 局数 1–50（默认 3）,
    dingque: 定缺开关（默认开）, cap_fan: 封顶番 3（默认）/5/0=不封顶,
    mode: "xuezhan" 血战到底（默认）/ "one" 第一家胡即止,
    seat_models: 可选 [{model: str}] 按座位覆盖模型,
    anim_speed: "normal"/"fast"/"off"（前端动画速度，仅透传）}。
    """
    cfg = dict(cfg or {})
    errors = []
    if cfg.get("players") is not None:
        try:
            if int(cfg["players"]) != PLAYERS:
                errors.append(f"麻将固定 {PLAYERS} 人")
        except (TypeError, ValueError):
            errors.append("人数必须是数字")
    try:
        hands = int(cfg.get("hands", DEFAULT_HANDS))
    except (TypeError, ValueError):
        errors.append("局数必须是数字")
        hands = DEFAULT_HANDS
    if not (1 <= hands <= MAX_HANDS):
        errors.append(f"局数须在 1–{MAX_HANDS} 之间")
    dingque = cfg.get("dingque", True)
    if not isinstance(dingque, bool):
        dingque = bool(dingque)
    try:
        cap = int(cfg.get("cap_fan", DEFAULT_CAP))
    except (TypeError, ValueError):
        errors.append("封顶番必须是数字")
        cap = DEFAULT_CAP
    if cap not in CAP_CHOICES:
        errors.append("封顶番须是 3 / 5 / 0（不封顶）之一")
    mode = cfg.get("mode", "xuezhan")
    if mode not in ("xuezhan", "one"):
        errors.append("模式须是 xuezhan 或 one")
        mode = "xuezhan"
    anim = cfg.get("anim_speed", "normal")
    if anim not in ("normal", "fast", "off"):
        anim = "normal"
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
    out = {"players": PLAYERS, "hands": hands, "dingque": dingque,
           "cap_fan": cap, "mode": mode, "seat_models": seat_models,
           "anim_speed": anim}
    return out, errors


def build_config_yaml(cfg):
    """把房间配置落成 YAML 文本（只做记录，不走剧本引擎）。"""
    import yaml
    return yaml.safe_dump(
        {"meta": {"game_type": "mahjong", "mode": "auto",
                  "mahjong_config": cfg}},
        allow_unicode=True, sort_keys=False)


# ---------- 胡牌判定（纯函数，单测重点） ----------

def _decompose(counts, allow_seq=True):
    """counts 剩余牌能否全拆成刻子/顺子（counts 会被改，调用方传副本）。"""
    tile = None
    for t in sorted(counts):
        if counts[t] > 0:
            tile = t
            break
    if tile is None:
        return True
    s, r = tile
    if counts[tile] >= 3:
        counts[tile] -= 3
        if _decompose(counts, allow_seq):
            return True
        counts[tile] += 3
    if allow_seq and r <= 7:
        t2, t3 = (s, r + 1), (s, r + 2)
        if counts.get(t2, 0) > 0 and counts.get(t3, 0) > 0:
            counts[tile] -= 1
            counts[t2] -= 1
            counts[t3] -= 1
            if _decompose(counts, allow_seq):
                return True
            counts[tile] += 1
            counts[t2] += 1
            counts[t3] += 1
    return False


def _is_seven_pairs(tiles):
    if len(tiles) != 14:
        return False
    c = _counts(tiles)
    return all(v in (2, 4) for v in c.values()) and \
        sum(v // 2 for v in c.values()) == 7


def can_win(tiles, meld_count=0, missing=None):
    """tiles（手牌，含刚摸/刚 claim 的牌）能否胡。

    约束：手牌张数须 = 3*(4-meld_count)+2；有缺门时手里不能留缺门牌。
    七对只在无副露（meld_count==0）时成立。
    """
    tiles = list(tiles)
    if missing is not None and any(s == missing for s, _ in tiles):
        return False
    n = len(tiles)
    if n % 3 != 2 or (n - 2) // 3 + meld_count != 4:
        return False
    if meld_count == 0 and _is_seven_pairs(tiles):
        return True
    counts = _counts(tiles)
    for t in sorted(counts):
        if counts[t] >= 2:
            c2 = dict(counts)
            c2[t] -= 2
            if _decompose(c2):
                return True
    return False


def winning_tiles(tiles, meld_count=0, missing=None):
    """听牌判定：返回能让 tiles 胡牌的所有牌（tiles 为 3k+1 张）。"""
    out = []
    have = _counts(tiles)
    for s in range(3):
        if missing is not None and s == missing:
            continue
        for r in range(1, 10):
            t = (s, r)
            if have.get(t, 0) >= 4:
                continue
            if can_win(list(tiles) + [t], meld_count, missing):
                out.append(t)
    return out


def is_ting(tiles, meld_count=0, missing=None):
    return bool(winning_tiles(tiles, meld_count, missing))


# ---------- 番型计分（纯函数） ----------

def _is_pengpeng(tiles, melds):
    """碰碰胡：副露全是碰/杠，且手牌能纯刻子拆分（配一对将）。"""
    counts = _counts(tiles)
    for t in sorted(counts):
        if counts[t] >= 2:
            c2 = dict(counts)
            c2[t] -= 2
            if _decompose(c2, allow_seq=False):
                return True
    return False


def calc_fan(tiles, melds, missing=None, zimo=False, rob=False,
             gang_hua=False, cap=DEFAULT_CAP):
    """算番。tiles 是胡牌后的完整手牌，melds 是副露列表。

    返回 {fan（封顶后）, raw_fan, names:[番型名], unit: 得分单位}。
    """
    names = ["平胡"]
    fan = 1
    if melds == [] and _is_seven_pairs(tiles):
        names.append("七对")
        fan += 1
        if any(v == 4 for v in _counts(tiles).values()):
            names.append("龙七对")
            fan += 1
    elif _is_pengpeng(tiles, melds):
        names.append("碰碰胡")
        fan += 1
    all_tiles = list(tiles)
    for m in melds:
        all_tiles += [m["tile"]] * (4 if m["kind"].startswith("gang") else 3)
    if len({s for s, _ in all_tiles}) == 1:
        names.append("清一色")
        fan += 2
    if gang_hua:
        names.append("杠上花")
        fan += 1
    if rob:
        names.append("抢杠")
        fan += 1
    raw = fan
    if cap and cap > 0:
        fan = min(fan, cap)
    return {"fan": fan, "raw_fan": raw, "names": names,
            "unit": 2 ** (fan - 1)}


# ---------- 单局状态 ----------

class HandState:
    """一局四川麻将。状态由跑局层按引擎给的选项推进（见 play_series）。

    scores 是本局实时分数（杠的即时转移 + 胡牌结算都记在这里），
    系列层把每局 scores 累加到总分。
    """

    def __init__(self, cfg, dealer, rng):
        self.cfg = cfg
        wall = [(s, r) for s in range(3) for r in range(1, 10)
                for _ in range(4)]
        rng.shuffle(wall)
        self.wall = wall
        self.hands = []
        for _ in range(PLAYERS):
            hand = [self.wall.pop() for _ in range(13)]
            self.hands.append(sort_tiles(hand))
        self.melds = [[] for _ in range(PLAYERS)]
        self.rivers = [[] for _ in range(PLAYERS)]
        self.missing = [None] * PLAYERS
        self.hu = [False] * PLAYERS
        self.hu_info = [None] * PLAYERS
        self.scores = [0] * PLAYERS
        self.gang_count = [0] * PLAYERS
        self.dealer = dealer
        self.over = False
        self.end_reason = None
        self.last_discard = None          # (seat, tile)
        self.log = []

    # ----- 基础 -----
    def hu_count(self):
        return sum(1 for h in self.hu if h)

    def next_active(self, seat):
        """seat 之后下一个未胡座位（循环）。全胡返回 seat 本人。"""
        for i in range(1, PLAYERS + 1):
            s = (seat + i) % PLAYERS
            if not self.hu[s]:
                return s
        return seat

    def order_after(self, seat):
        """seat 之后按顺序的其余座位（claim 询问顺序）。"""
        return [(seat + i) % PLAYERS for i in range(1, PLAYERS)]

    def _transfer(self, frm, to, amount, why):
        if amount <= 0 or frm == to:
            return None
        self.scores[frm] -= amount
        self.scores[to] += amount
        return {"from": frm, "to": to, "amount": amount, "why": why}

    def hand_text_of(self, seat):
        """按门分组的手牌文本（缺门标注），给模型和旁观用。"""
        parts = []
        for s in range(3):
            ts = [t for t in self.hands[seat] if t[0] == s]
            if ts:
                tag = "（缺门）" if self.missing[seat] == s else ""
                parts.append(f"{SUIT_NAMES[s]}：{tiles_text(ts)}{tag}")
        return " ｜ ".join(parts) if parts else "（无手牌）"

    def melds_text_of(self, seat):
        names = {"pong": "碰", "gang_zhi": "直杠", "gang_ba": "巴杠",
                 "gang_an": "暗杠"}
        out = []
        for m in self.melds[seat]:
            k = 4 if m["kind"].startswith("gang") else 3
            out.append(f"{names[m['kind']]} {tile_text(m['tile'])}×{k}")
        return "，".join(out)

    # ----- 定缺 -----
    def dingque_options(self, seat):
        c = _counts(self.hands[seat])
        opts = []
        for s in range(3):
            cnt = sum(v for (ss, _), v in c.items() if ss == s)
            opts.append({"kind": "dingque", "suit": s,
                         "label": f"缺{SUIT_NAMES[s]}（手里 {cnt} 张）"})
        return opts

    # ----- 摸打选项 -----
    def turn_options(self, seat, discard_only=False):
        """seat 当前回合的合法动作（手里应有 3k+2 张，或碰后 3k+2-3 张）。

        discard_only=True（碰牌后打牌）时只给打牌选项。
        """
        hand = self.hands[seat]
        meld_n = len(self.melds[seat])
        miss = self.missing[seat]
        opts = []
        if not discard_only:
            if can_win(hand, meld_n, miss):
                opts.append({"kind": "zimo", "label": "自摸胡牌"})
            c = _counts(hand)
            for t in sorted(c):
                if c[t] == 4 and (miss is None or t[0] != miss):
                    opts.append({"kind": "gang_an", "tile": t,
                                 "label": f"暗杠 {tile_text(t)}"
                                          f"（其余未胡各付 2 分）"})
            for m in self.melds[seat]:
                t = m["tile"]
                if m["kind"] == "pong" and c.get(t, 0) >= 1 and \
                        (miss is None or t[0] != miss):
                    opts.append({"kind": "gang_ba", "tile": t,
                                 "label": f"巴杠 {tile_text(t)}"
                                          f"（其余未胡各付 1 分，可被抢杠）"})
        seen = set()
        for t in hand:
            if t in seen:
                continue
            seen.add(t)
            tag = "（缺门，先打）" if miss is not None and t[0] == miss \
                else ""
            opts.append({"kind": "discard", "tile": t,
                         "label": f"打 {tile_text(t)}{tag}"})
        return opts

    # ----- 响应选项（对别人打出的牌） -----
    def claim_options(self, seat, tile):
        """seat 对 tile 的响应选项：胡 > 杠 > 碰 > 过（胡在胡询问阶段
        单独问，这里也一并给出，调用方按阶段取用）。"""
        miss = self.missing[seat]
        opts = []
        if miss is not None and tile[0] == miss:
            return [{"kind": "pass", "label": "过"}]
        hand = self.hands[seat]
        if can_win(hand + [tile], len(self.melds[seat]), miss):
            opts.append({"kind": "hu",
                         "label": f"胡牌（{tile_text(tile)}）"})
        c = _counts(hand).get(tile, 0)
        if c >= 3:
            opts.append({"kind": "gang", "tile": tile,
                         "label": f"直杠 {tile_text(tile)}（点杠者付 2 分）"})
        if c >= 2:
            opts.append({"kind": "pong", "tile": tile,
                         "label": f"碰 {tile_text(tile)}"})
        opts.append({"kind": "pass", "label": "过"})
        return opts

    # ----- 动作落子 -----
    def do_discard(self, seat, tile):
        self.hands[seat].remove(tile)
        self.hands[seat] = sort_tiles(self.hands[seat])
        self.rivers[seat].append(tile)
        self.last_discard = (seat, tile)

    def complete_gang(self, seat, kind, tile, from_seat=None):
        """完成一次杠（直杠/巴杠/暗杠）：动牌、记副露、即时结算。

        返回 transfers 列表。抢杠判定在调用方（巴杠完成前问）。
        """
        transfers = []
        if kind == "gang_zhi":
            for _ in range(3):
                self.hands[seat].remove(tile)
            self.melds[seat].append({"kind": "gang_zhi", "tile": tile})
            tr = self._transfer(from_seat, seat, 2, "直杠")
            if tr:
                transfers.append(tr)
        elif kind == "gang_ba":
            self.hands[seat].remove(tile)
            for m in self.melds[seat]:
                if m["kind"] == "pong" and m["tile"] == tile:
                    m["kind"] = "gang_ba"
                    break
            for s in range(PLAYERS):
                if s != seat and not self.hu[s]:
                    tr = self._transfer(s, seat, 1, "巴杠")
                    if tr:
                        transfers.append(tr)
        elif kind == "gang_an":
            for _ in range(4):
                self.hands[seat].remove(tile)
            self.melds[seat].append({"kind": "gang_an", "tile": tile})
            for s in range(PLAYERS):
                if s != seat and not self.hu[s]:
                    tr = self._transfer(s, seat, 2, "暗杠")
                    if tr:
                        transfers.append(tr)
        else:
            raise ValueError(f"未知杠型 {kind}")
        self.hands[seat] = sort_tiles(self.hands[seat])
        self.gang_count[seat] += 1
        return transfers

    def complete_pong(self, seat, tile):
        for _ in range(2):
            self.hands[seat].remove(tile)
        self.melds[seat].append({"kind": "pong", "tile": tile})
        self.hands[seat] = sort_tiles(self.hands[seat])

    # ----- 胡牌结算 -----
    def process_win(self, seat, source, payer=None, win_tile=None,
                    gang_hua=False):
        """记一笔胡牌：source ∈ zimo/dianpao/rob。返回事件 dict。

        zimo：其余未胡各付 unit+1（加底）；dianpao：payer 付 unit；
        rob：payer（补杠者）付 unit。win_tile 非空时并入赢家手牌展示。
        """
        if win_tile is not None:
            self.hands[seat] = sort_tiles(self.hands[seat] + [win_tile])
        fan = calc_fan(self.hands[seat], self.melds[seat],
                       self.missing[seat], zimo=(source == "zimo"),
                       rob=(source == "rob"), gang_hua=gang_hua,
                       cap=self.cfg["cap_fan"])
        transfers = []
        if source == "zimo":
            for s in range(PLAYERS):
                if s != seat and not self.hu[s]:
                    tr = self._transfer(s, seat, fan["unit"] + 1,
                                        "自摸（单位分+加底）")
                    if tr:
                        transfers.append(tr)
        else:
            why = "抢杠" if source == "rob" else "点炮"
            tr = self._transfer(payer, seat, fan["unit"], why)
            if tr:
                transfers.append(tr)
        self.hu[seat] = True
        self.hu_info[seat] = {"source": source, **fan}
        gained = sum(t["amount"] for t in transfers if t["to"] == seat)
        src_txt = {"zimo": "自摸", "dianpao": "胡牌（点炮）",
                   "rob": "抢杠胡"}[source]
        ev = {"type": "win", "seat": seat, "source": source,
              "fan": fan["fan"], "fan_names": fan["names"],
              "unit": fan["unit"], "gained": gained,
              "transfers": transfers,
              "text": f"🀄 {NAMES[seat]} {src_txt}："
                      f"{'·'.join(fan['names'])} {fan['fan']} 番"
                      f"（单位 {fan['unit']} 分），本笔 +{gained} 分"
                      + (f"，点炮者 {NAMES[payer]}" if payer is not None
                         and source != "zimo" else "")}
        self.log.append(ev["text"])
        return ev

    def check_over(self):
        """血战/一胡即止的终止判定（胡牌后调用）。"""
        if self.cfg["mode"] == "one" and self.hu_count() >= 1:
            self.over = True
            self.end_reason = "first_hu"
        elif self.hu_count() >= 3:
            self.over = True
            self.end_reason = "three_hu"
        return self.over

    # ----- 流局查叫 -----
    def liuju_settle(self):
        """牌墙摸完结算：未听赔听牌者封顶单位分，花猪赔双倍。"""
        cap = self.cfg["cap_fan"]
        cap_unit = 2 ** (cap - 1) if cap and cap > 0 else 16
        ting = []
        huazhu = []
        for s in range(PLAYERS):
            if self.hu[s]:
                continue
            if is_ting(self.hands[s], len(self.melds[s]),
                       self.missing[s]):
                ting.append(s)
            if self.missing[s] is not None and any(
                    t[0] == self.missing[s] for t in self.hands[s]):
                huazhu.append(s)
        transfers = []
        for s in range(PLAYERS):
            if self.hu[s] or s in ting:
                continue
            mult = 2 if s in huazhu else 1
            for t in ting:
                tr = self._transfer(s, t, cap_unit * mult,
                                    "流局查叫" + ("（花猪双倍）"
                                                 if mult == 2 else ""))
                if tr:
                    transfers.append(tr)
        self.over = True
        self.end_reason = "liuju"
        txt = "牌墙摸完，流局查叫："
        txt += ("听牌者 " + "、".join(NAMES[s] for s in ting)) if ting \
            else "无人听牌"
        if huazhu:
            txt += "；花猪 " + "、".join(NAMES[s] for s in huazhu)
        ev = {"type": "liuju", "ting": ting, "huazhu": huazhu,
              "transfers": transfers, "text": txt}
        self.log.append(txt)
        return ev


# ---------- 给模型的局面描述 ----------

def _totals_note(totals, hand_scores=None):
    base = "系列总分：" + "，".join(
        f"{NAMES[s]} {totals[s]}" for s in range(PLAYERS))
    if hand_scores is not None:
        base += "；本局分数：" + "，".join(
            f"{NAMES[s]} {hand_scores[s]:+d}" for s in range(PLAYERS))
    return base


def dingque_view(hand, seat, hand_no, total):
    c = _counts(hand.hands[seat])
    cnt = {s: sum(v for (ss, _), v in c.items() if ss == s)
           for s in range(3)}
    return (f"第 {hand_no}/{total} 局，定缺阶段。你是 {NAMES[seat]}。\n"
            f"你的手牌：{hand.hand_text_of(seat)}\n"
            f"三门张数：万 {cnt[0]}、条 {cnt[1]}、筒 {cnt[2]}。"
            f"选一门作缺门：整局要把缺门牌全部打光，手里留缺门牌不能胡。"
            f"一般选张数最少、搭子最弱的一门。")


def turn_view(hand, seat, hand_no, total, totals):
    lines = [f"第 {hand_no}/{total} 局，庄家 {NAMES[hand.dealer]}。"
             f"你是 {NAMES[seat]}"
             + (f"，缺{SUIT_NAMES[hand.missing[seat]]}"
                if hand.missing[seat] is not None else "，无定缺") + "。"]
    lines.append(f"你的手牌：{hand.hand_text_of(seat)}")
    if hand.melds[seat]:
        lines.append(f"你的副露：{hand.melds_text_of(seat)}")
    lines.append(f"牌墙还剩 {len(hand.wall)} 张。"
                 + _totals_note(totals, hand.scores))
    table = []
    for s in range(PLAYERS):
        if hand.hu[s]:
            info = hand.hu_info[s]
            table.append(f"{NAMES[s]} 已胡"
                         f"（{'·'.join(info['names'])} {info['fan']} 番）")
        else:
            rv = hand.rivers[s][-6:]
            table.append(f"{NAMES[s]} 手牌 {len(hand.hands[s])} 张，"
                         f"副露 {len(hand.melds[s])} 组，"
                         f"近出 {' '.join(tile_text(t) for t in rv) or '—'}")
    lines.append("各家：" + "；".join(table))
    if hand.log:
        lines.append("最近动态：" + "；".join(hand.log[-6:]))
    return "\n".join(lines)


def response_view(hand, seat, from_seat, tile, hand_no, total, totals,
                  rob=False):
    what = (f"{NAMES[from_seat]} 补杠 {tile_text(tile)}，你可以抢杠胡牌"
            if rob else
            f"{NAMES[from_seat]} 打出了 {tile_text(tile)}")
    lines = [f"第 {hand_no}/{total} 局。{what}。"
             f"你是 {NAMES[seat]}"
             + (f"，缺{SUIT_NAMES[hand.missing[seat]]}"
                if hand.missing[seat] is not None else "") + "。"]
    lines.append(f"你的手牌：{hand.hand_text_of(seat)}")
    if hand.melds[seat]:
        lines.append(f"你的副露：{hand.melds_text_of(seat)}")
    lines.append(_totals_note(totals, hand.scores))
    return "\n".join(lines)


# ---------- 跑局编排 ----------

async def _emit_draw(emit, hand, seat, hand_no, tile, replacement=False):
    emit({"type": "draw", "hand_no": hand_no, "seat": seat,
          "tile": tile_text(tile), "replacement": replacement,
          "wall": len(hand.wall),
          "text": f"{NAMES[seat]} {'杠后补摸' if replacement else '摸牌'}"
                  f" {tile_text(tile)}（牌墙剩 {len(hand.wall)}）"})


async def _rob_check(hand, ganger, tile, decide, emit, hand_no, total,
                     totals, delay):
    """巴杠抢杠询问：返回抢杠成功的座位或 None。"""
    import asyncio
    for s in hand.order_after(ganger):
        if hand.hu[s]:
            continue
        if not can_win(hand.hands[s] + [tile], len(hand.melds[s]),
                       hand.missing[s]):
            continue
        opts = [{"kind": "hu", "label": f"抢杠胡牌（{tile_text(tile)}）"},
                {"kind": "pass", "label": "过（不抢）"}]
        view = response_view(hand, s, ganger, tile, hand_no, total,
                             totals, rob=True)
        idx = await decide(s, view, opts, "response")
        if opts[idx]["kind"] == "hu":
            hand.hands[ganger].remove(tile)
            ev = hand.process_win(s, "rob", payer=ganger, win_tile=tile)
            emit({**ev, "hand_no": hand_no})
            hand.check_over()
            if delay:
                await asyncio.sleep(delay)
            return s
    return None


async def _play_turn(hand, seat, decide, emit, hand_no, total, totals,
                     delay, full, gang_hua_start=False):
    """完成 seat 的一次打牌。返回 ("hu", 赢家) / ("discard", seat, tile)
    / ("end",)（杠后无牌流局）。full=False 是碰后打牌（只给打牌选项）；
    seat 进入本函数时应已摸好牌（主循环/补摸负责）。"""
    import asyncio
    gang_hua = gang_hua_start
    while True:
        opts = hand.turn_options(seat, discard_only=not full)
        view = turn_view(hand, seat, hand_no, total, totals)
        idx = await decide(seat, view, opts, "turn")
        opt = opts[idx]
        kind = opt["kind"]
        if kind == "zimo":
            ev = hand.process_win(seat, "zimo", gang_hua=gang_hua)
            emit({**ev, "hand_no": hand_no})
            hand.check_over()
            if delay:
                await asyncio.sleep(delay)
            return ("hu", seat)
        if kind in ("gang_an", "gang_ba"):
            tile = opt["tile"]
            if kind == "gang_ba":
                robber = await _rob_check(hand, seat, tile, decide, emit,
                                          hand_no, total, totals, delay)
                if robber is not None:
                    return ("hu", robber)
            transfers = hand.complete_gang(seat, kind, tile)
            gname = "暗杠" if kind == "gang_an" else "巴杠"
            emit({"type": "gang", "hand_no": hand_no, "seat": seat,
                  "gang_kind": kind, "tile": tile_text(tile),
                  "transfers": transfers,
                  "text": f"{NAMES[seat]} {gname} {tile_text(tile)}"
                          f"（即时结算 "
                          + "，".join(f"{NAMES[t['from']]}→{NAMES[seat]} "
                                      f"{t['amount']}"
                                      for t in transfers) + "）"})
            hand.log.append(f"{NAMES[seat]} {gname} {tile_text(tile)}")
            gang_hua = True
            full = True
            if delay:
                await asyncio.sleep(delay)
            if not hand.wall:
                ev = hand.liuju_settle()
                emit({**ev, "hand_no": hand_no})
                return ("end",)
            tile2 = hand.wall.pop()
            hand.hands[seat] = sort_tiles(hand.hands[seat] + [tile2])
            await _emit_draw(emit, hand, seat, hand_no, tile2,
                             replacement=True)
            continue
        # discard
        tile = opt["tile"]
        hand.do_discard(seat, tile)
        emit({"type": "discard", "hand_no": hand_no, "seat": seat,
              "tile": tile_text(tile),
              "text": f"{NAMES[seat]} 打 {tile_text(tile)}"})
        hand.log.append(f"{NAMES[seat]} 打 {tile_text(tile)}")
        if delay:
            await asyncio.sleep(delay)
        return ("discard", seat, tile)


async def _after_discard(hand, from_seat, tile, decide, emit, hand_no,
                         total, totals, delay):
    """处理一张打出牌的全部 claim（一炮多响 → 碰/杠 → 链式续打）。
    返回下一个摸牌座位；本局结束返回 None。"""
    import asyncio
    while True:
        # 1) 胡询问（一炮多响，胡优先）
        hu_seats = []
        for s in hand.order_after(from_seat):
            if hand.hu[s]:
                continue
            if not can_win(hand.hands[s] + [tile],
                           len(hand.melds[s]), hand.missing[s]):
                continue
            opts = [{"kind": "hu", "label": f"胡牌（{tile_text(tile)}）"},
                    {"kind": "pass", "label": "过（放弃胡牌）"}]
            view = response_view(hand, s, from_seat, tile, hand_no,
                                 total, totals)
            idx = await decide(s, view, opts, "response")
            if opts[idx]["kind"] == "hu":
                hu_seats.append(s)
        if hu_seats:
            hand.rivers[from_seat].pop()
            for s in hu_seats:
                ev = hand.process_win(s, "dianpao", payer=from_seat,
                                      win_tile=tile)
                emit({**ev, "hand_no": hand_no})
            hand.check_over()
            if delay:
                await asyncio.sleep(delay)
            if hand.over:
                return None
            return hand.next_active(from_seat)
        # 2) 碰/杠询问（先到先得，按座位顺序）
        claimed = None
        for s in hand.order_after(from_seat):
            if hand.hu[s]:
                continue
            opts = [o for o in hand.claim_options(s, tile)
                    if o["kind"] in ("gang", "pong", "pass")]
            if not any(o["kind"] in ("gang", "pong") for o in opts):
                continue
            view = response_view(hand, s, from_seat, tile, hand_no,
                                 total, totals)
            idx = await decide(s, view, opts, "response")
            if opts[idx]["kind"] in ("gang", "pong"):
                claimed = (s, opts[idx])
                break
        if claimed is None:
            return hand.next_active(from_seat)
        s, opt = claimed
        hand.rivers[from_seat].pop()
        if opt["kind"] == "gang":
            transfers = hand.complete_gang(s, "gang_zhi", tile,
                                           from_seat=from_seat)
            emit({"type": "gang", "hand_no": hand_no, "seat": s,
                  "gang_kind": "gang_zhi", "tile": tile_text(tile),
                  "transfers": transfers,
                  "text": f"{NAMES[s]} 直杠 {tile_text(tile)}"
                          f"（{NAMES[from_seat]} 付 2 分）"})
            hand.log.append(f"{NAMES[s]} 直杠 {tile_text(tile)}")
            if delay:
                await asyncio.sleep(delay)
            if not hand.wall:
                ev = hand.liuju_settle()
                emit({**ev, "hand_no": hand_no})
                return None
            tile2 = hand.wall.pop()
            hand.hands[s] = sort_tiles(hand.hands[s] + [tile2])
            await _emit_draw(emit, hand, s, hand_no, tile2,
                             replacement=True)
            res = await _play_turn(hand, s, decide, emit, hand_no, total,
                                   totals, delay, full=True,
                                   gang_hua_start=True)
        else:
            hand.complete_pong(s, tile)
            emit({"type": "pong", "hand_no": hand_no, "seat": s,
                  "tile": tile_text(tile),
                  "text": f"{NAMES[s]} 碰 {tile_text(tile)}"})
            hand.log.append(f"{NAMES[s]} 碰 {tile_text(tile)}")
            if delay:
                await asyncio.sleep(delay)
            res = await _play_turn(hand, s, decide, emit, hand_no, total,
                                   totals, delay, full=False)
        if hand.over:
            return None
        if res[0] == "hu":
            return hand.next_active(res[1])
        if res[0] == "end":
            return None
        from_seat, tile = res[1], res[2]


async def play_series(cfg, decide, emit, delay=0.0, rng=None):
    """跑完整个系列。decide(seat, view, options, ctx) -> 选项下标
    （async，ctx ∈ dingque/turn/response）；emit(event) 收全程事件。
    返回系列账 dict。"""
    import asyncio
    rng = rng or random.Random()
    total_hands = cfg["hands"]
    totals = [0] * PLAYERS
    hu_counts = [0] * PLAYERS
    gang_counts = [0] * PLAYERS
    results = []
    dealer = 0
    emit({"type": "series_start", "players": PLAYERS, "hands": total_hands,
          "names": NAMES, "dingque": cfg["dingque"],
          "cap_fan": cfg["cap_fan"], "mode": cfg["mode"]})
    for hand_no in range(1, total_hands + 1):
        hand = HandState(cfg, dealer, rng)
        setter = getattr(decide, "set_state", None)
        if setter is not None:
            setter(hand)
        if cfg["dingque"]:
            for s in range(PLAYERS):
                opts = hand.dingque_options(s)
                view = dingque_view(hand, s, hand_no, total_hands)
                idx = await decide(s, view, opts, "dingque")
                hand.missing[s] = opts[idx]["suit"]
                emit({"type": "dingque", "hand_no": hand_no, "seat": s,
                      "suit": opts[idx]["suit"],
                      "text": f"{NAMES[s]} 定缺"
                              f"{SUIT_NAMES[opts[idx]['suit']]}"})
        emit({"type": "hand_start", "hand_no": hand_no, "dealer": dealer,
              "missing": list(hand.missing), "wall": len(hand.wall),
              "counts": {s: len(hand.hands[s]) for s in range(PLAYERS)},
              "hands": {s: tiles_text(hand.hands[s]) for s in range(PLAYERS)},
              "text": f"🀄 第 {hand_no}/{total_hands} 局开始："
                      f"庄家 {NAMES[dealer]}"
                      + ("，定缺 " + "，".join(
                          f"{NAMES[s]} 缺{SUIT_NAMES[hand.missing[s]]}"
                          for s in range(PLAYERS)) if cfg["dingque"]
                         else "，本系列不定缺")})
        current = dealer
        guard = 0
        while not hand.over:
            guard += 1
            if guard > 2000:
                raise RuntimeError("单局步数超过 2000，疑似死循环")
            seat = current
            if hand.hu[seat]:
                current = hand.next_active(seat)
                continue
            if not hand.wall:
                ev = hand.liuju_settle()
                emit({**ev, "hand_no": hand_no})
                break
            tile = hand.wall.pop()
            hand.hands[seat] = sort_tiles(hand.hands[seat] + [tile])
            await _emit_draw(emit, hand, seat, hand_no, tile)
            res = await _play_turn(hand, seat, decide, emit, hand_no,
                                   total_hands, totals, delay, full=True)
            if hand.over:
                break
            if res[0] == "hu":
                current = hand.next_active(res[1])
                continue
            if res[0] == "end":
                break
            nxt = await _after_discard(hand, res[1], res[2], decide, emit,
                                       hand_no, total_hands, totals, delay)
            if hand.over or nxt is None:
                break
            current = nxt
        for s in range(PLAYERS):
            totals[s] += hand.scores[s]
            if hand.hu[s]:
                hu_counts[s] += 1
            gang_counts[s] += hand.gang_count[s]
        rec = {"hand_no": hand_no, "dealer": dealer,
               "scores": list(hand.scores), "totals_after": list(totals),
               "hu": [s for s in range(PLAYERS) if hand.hu[s]],
               "end_reason": hand.end_reason}
        results.append(rec)
        hu_txt = ("胡牌：" + "、".join(
            f"{NAMES[s]}（{'·'.join(hand.hu_info[s]['names'])} "
            f"{hand.hu_info[s]['fan']} 番）"
            for s in rec["hu"])) if rec["hu"] else "无人胡牌"
        emit({"type": "hand_end", **rec,
              "text": f"🏆 第 {hand_no} 局结束（{hand.end_reason}）：{hu_txt}；"
                      f"本局分数 " +
                      "，".join(f"{NAMES[s]} {hand.scores[s]:+d}"
                                for s in range(PLAYERS)) +
                      f"；总分 " +
                      "，".join(f"{NAMES[s]} {totals[s]}"
                                for s in range(PLAYERS))})
        dealer = (dealer + 1) % PLAYERS
    settle = [{"seat": s, "name": NAMES[s], "score": totals[s],
               "hands_won": hu_counts[s], "gangs": gang_counts[s]}
              for s in range(PLAYERS)]
    settle.sort(key=lambda r: -r["score"])
    emit({"type": "series_end", "settlement": settle, "results": results})
    return {"settlement": settle, "results": results, "totals": totals}


# ---------- AI 决策（模型只在合法选项里选编号） ----------

def _usefulness(hand, tile):
    """孤张度：同牌/邻牌越少越孤（兜底打牌用）。"""
    c = _counts(hand)
    s, r = tile
    u = c.get(tile, 0) * 3
    for d in (-2, -1, 1, 2):
        if (s, r + d) in c:
            u += 1
    return u


def fallback_index(hand, seat, options, ctx):
    """托管兜底（见模块头注口径）。

    dingque：选手里张数最少的一门；turn：有自摸先胡，否则先打缺门、
    再打最孤张；response：能胡则胡、否则过。
    """
    if ctx == "dingque":
        best, best_cnt = 0, None
        c = _counts(hand.hands[seat])
        for i, o in enumerate(options):
            cnt = sum(v for (ss, _), v in c.items() if ss == o["suit"])
            if best_cnt is None or cnt < best_cnt:
                best, best_cnt = i, cnt
        return best
    if ctx == "response":
        for i, o in enumerate(options):
            if o["kind"] == "hu":
                return i
        for i, o in enumerate(options):
            if o["kind"] == "pass":
                return i
        return 0
    # turn
    for i, o in enumerate(options):
        if o["kind"] == "zimo":
            return i
    miss = hand.missing[seat]
    discards = [(i, o["tile"]) for i, o in enumerate(options)
                if o["kind"] == "discard"]
    if not discards:
        return 0
    pool = [(i, t) for i, t in discards
            if miss is not None and t[0] == miss] or discards
    return min(pool, key=lambda it: (_usefulness(hand.hands[seat], it[1]),
                                     -abs(it[1][1] - 5)))[0]


def make_llm_decider(cfg, emit):
    """按座位模型配置生成 decide 函数（模式同其他棋牌）。

    decide(seat, view, options, ctx)：ctx ∈ dingque/turn/response。
    座位模型优先 cfg['seat_models']，否则走 model_settings 玩家行。
    非法编号 → 带纠正提示重试 1 次 → 托管兜底（fallback_index 需要
    局面，所以 decider 闭包里要能拿到当前 HandState——由 play_series
    调用方通过 holder 注入：decide 前 set_state(hand)）。
    """
    import llm
    from pydantic import BaseModel

    class MjChoice(BaseModel):
        action: int
        reason: str = ""

    seat_models = cfg.get("seat_models") or []
    holder = {"hand": None}

    def set_state(hand):
        holder["hand"] = hand

    SYS = {
        "dingque": (
            "你在玩四川麻将（血战到底），现在选定缺门。定缺规则：选定"
            "一门花色为缺门，整局必须把这门牌打光，手里留有缺门牌"
            "不能胡牌。一般选自己张数最少、搭子最弱的一门。"
            "只能从给定选项里选一个编号。"
            "输出 JSON：{\"action\": 编号, \"reason\": \"一句话理由\"}。"),
        "turn": (
            "你在玩四川麻将（血战到底）：108 张只有万/条/筒，不吃、"
            "只碰杠胡；定缺门必须打光、留缺门不能胡。胡了的人停手，"
            "其余人继续打到 3 家胡或摸完牌。杠有即时分：直杠点杠者"
            "付 2、巴杠其余各付 1、暗杠其余各付 2。番型：平胡 1 番，"
            "碰碰胡/七对 +1，清一色 +2，杠上花/抢杠 +1，封顶番见局内"
            "说明；自摸每家付单位分+1。打牌优先打缺门，其次拆孤张，"
            "成搭子的牌别乱拆。"
            "只能从给定合法动作里选一个编号，不要发明动作。"
            "输出 JSON：{\"action\": 编号, \"reason\": \"一句话理由\"}。"),
        "response": (
            "你在玩四川麻将（血战到底）。现在要决定对别人打出的牌"
            "（或补杠的牌）是否胡/碰/杠。胡牌机会难得，一般能胡就胡；"
            "碰杠会亮出副露并改变摸打顺序，按自己牌型决定。"
            "只能从给定选项里选一个编号。"
            "输出 JSON：{\"action\": 编号, \"reason\": \"一句话理由\"}。"),
    }

    async def decide(seat, view, options, ctx):
        model = None
        if seat < len(seat_models) and seat_models[seat]:
            model = seat_models[seat].get("model")
        if not model:
            model = llm.model_for("answer", category="player", slot=seat)
        listing = "\n".join(f"{i}. {o['label']}" for i, o in enumerate(options))
        user = f"{view}\n\n合法选项：\n{listing}\n\n你选哪个编号？"
        last_err = ""
        for attempt in range(2):
            try:
                prompt = user if attempt == 0 else (
                    user + f"\n\n⚠️ 上次输出不合法（{last_err}）。"
                    f"action 必须是 0–{len(options) - 1} 的整数编号，重新选。")
                r = await llm.call_json(model, SYS[ctx], prompt, MjChoice,
                                        retries=1, category="player",
                                        slot=seat)
                if isinstance(r.action, int) and 0 <= r.action < len(options):
                    emit({"type": "decision", "ctx": ctx, "seat": seat,
                          "model": model, "action": r.action,
                          "reason": r.reason, "fallback": False,
                          "attempt": attempt})
                    return r.action
                last_err = f"编号 {r.action!r} 越界"
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
        hand = holder["hand"]
        idx = fallback_index(hand, seat, options, ctx) if hand is not None \
            else 0
        emit({"type": "decision", "ctx": ctx, "seat": seat, "model": model,
              "action": idx, "reason": f"（托管兜底：{last_err}）",
              "fallback": True, "attempt": 2})
        return idx

    decide.set_state = set_state
    return decide, set_state
