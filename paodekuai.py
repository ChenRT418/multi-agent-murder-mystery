"""跑得快（AI 棋牌对局）：配置校验 + 规则引擎 + AI 决策跑局。

与炸金花同一套模式：独立规则引擎 + 独立房间（server.PaodekuaiRoom），
牌型识别/比较/枚举全部走共享引擎 card_combos.py（斗地主后续复用）。
规则引擎写死管状态，模型只在引擎枚举的合法出牌里选编号，选错重试、
再错走安全兜底；逐座位模型走 seat_models 覆盖（只影响本房间）。

【规则版本 v1（定死湖南常见版，改规则先改这里和开始页说明）】
- 3 人，48 张牌：52 张去掉大小王，再去掉三张 2（只留 ♠2）、去掉一张
  A（♣A），每人 16 张。座位名按 NAMES 池顺序。
- 先出：默认持黑桃 3（♠3）者先出，且本局第一手必须包含 ♠3。
  设置 first_mode 可改：winner=上局赢家先出（首局仍 ♠3 先出）、
  random=随机座位先出；这两种模式第一手不要求含 ♠3。
- 出牌：必须管上上家（同型同长比主值，见 card_combos），或过牌。
  本版定死「可过版」：有牌能管也可以选择过牌。首出（新一轮领出）
  不能过牌。一轮中其余两家都过，最后出牌者重新首出。
- 牌型：单张/对子/三张/三带一/三带二/顺子（≥5）/连对（≥3 对）/
  飞机（可带翅膀）/炸弹（四张同点），细则见 card_combos。
- 炸弹：可管任意非炸弹，炸弹之间比点数。默认炸弹不计分、仅作管牌
  手段；设置 bomb_score 开启时，本局每个炸弹使两名负者各多扣 2 分
  给胜者（零和不变）。
- 报张：任一玩家出牌后只剩最后 1 张时，公开报张（事件标注 report）；
  设置 report 可关闭。
- 胜负计分（定死简单版）：先出完者胜，本局立即结束；其余两家按各自
  剩余张数每张扣 1 分，胜者得两家所扣分之和（零和）。系列多局累计
  总分，打满配置局数出总分榜。
- AI 呈现裁剪：合法出牌集超过 MAX_PRESENT(40) 时，按「最小管上优先」
  裁剪——非炸弹按主值/张数升序取前若干，炸弹永远全保留，过牌选项
  永远保留（裁剪只动出牌集，不动过牌）。
- AI 兜底：模型输出非法编号重试 1 次（带纠正提示）；仍非法或调用
  失败时按局面兜底——跟牌时有能管的牌出最小可管牌、管不上则过牌；
  首出时出最小单张（本局第一手改为出含 ♠3 的最小组合）。
"""

import random

import card_combos as cc

PLAYERS = 3
DEFAULT_HANDS = 5
MAX_HANDS = 50
HAND_SIZE = 16
MAX_PRESENT = 40
SPADE3 = (0, 3)

NAMES = ["阿快", "阿跑", "阿飞"]
card_text = cc.card_text
cards_text = cc.cards_text


# ---------- 配置 ----------

def validate_config(cfg):
    """校验跑得快配置。返回 (规范化配置 dict, 错误列表)。

    配置：{hands: 局数 1–50（默认 5）, players: 固定 3（给别的值报错）,
    first_mode: 先出方式 spade3（默认）/winner/random,
    bomb_score: 炸弹计分开关（默认关）, report: 报张开关（默认开）,
    seat_models: 可选 [{model: str}] 按座位覆盖模型（只影响本房间）}。
    """
    cfg = dict(cfg or {})
    errors = []
    if cfg.get("players") is not None:
        try:
            if int(cfg["players"]) != PLAYERS:
                errors.append(f"跑得快固定 {PLAYERS} 人")
        except (TypeError, ValueError):
            errors.append("人数必须是数字")
    try:
        hands = int(cfg.get("hands", DEFAULT_HANDS))
    except (TypeError, ValueError):
        errors.append("局数必须是数字")
        hands = DEFAULT_HANDS
    if not (1 <= hands <= MAX_HANDS):
        errors.append(f"局数须在 1–{MAX_HANDS} 之间")
    first_mode = cfg.get("first_mode", "spade3")
    if first_mode not in ("spade3", "winner", "random"):
        errors.append("first_mode（先出方式）只能是 spade3/winner/random")
        first_mode = "spade3"
    bomb_score = bool(cfg.get("bomb_score", False))
    report = cfg.get("report", True)
    report = report if isinstance(report, bool) else bool(report)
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
           "first_mode": first_mode, "bomb_score": bomb_score,
           "report": report,
           "anim_speed": anim if anim in ("normal", "fast", "off")
           else "normal"}
    return out, errors


def build_config_yaml(cfg):
    """把房间配置落成 YAML 文本（只做记录，不走剧本引擎）。"""
    import yaml
    return yaml.safe_dump(
        {"meta": {"game_type": "paodekuai", "mode": "auto",
                  "paodekuai_config": cfg}},
        allow_unicode=True, sort_keys=False)


# ---------- 牌库 ----------

def new_deck():
    """48 张：点 3–15 × 4 花色，去掉三张 2（留 ♠2）、去掉 ♣A。"""
    deck = [(s, r) for s in range(4) for r in range(3, 16)]
    deck = [c for c in deck if not (c[1] == 15 and c[0] != 0)]
    deck = [c for c in deck if c != (3, 14)]
    assert len(deck) == 48
    return deck


def sort_hand(cards):
    return sorted(cards, key=lambda c: (c[1], c[0]))


# ---------- 单局状态机 ----------

class HandState:
    """一局跑得快。引擎写死管状态：外部只能通过 legal_options/apply 推进。

    轮转口径：last_play/last_seat 记当前这一轮的桌面牌；passes 记自
    last_play 以来连续过牌数，passes == 2 时轮到 last_seat 重新首出
    （在 current 推进到 last_seat 时清空 last_play）。
    """

    def __init__(self, hands, first_player=None, require_spade3=True,
                 report_enabled=True, bomb_score=False):
        self.hands = [sort_hand(list(h)) for h in hands]
        assert all(len(h) == HAND_SIZE for h in self.hands)
        if first_player is None:
            self.current = next(s for s in range(PLAYERS)
                                if SPADE3 in self.hands[s])
            require_spade3 = True
        else:
            self.current = first_player
        self.first_player = self.current
        self.opening = require_spade3  # 第一手必须含 ♠3（仅 spade3 模式）
        self.report_enabled = report_enabled
        self.bomb_score = bomb_score
        self.bombs_played = 0          # 本局已出的炸弹数（计分设置用）
        self.last_play = None          # card_combos.Play 或 None（首出态）
        self.last_seat = None
        self.passes = 0
        self.over = False
        self.winner = None
        self.played_count = [0] * PLAYERS   # 每人已出张数（守恒对账）
        self.log = []

    # ----- 合法选项 -----
    def _lead_plays(self, seat):
        last = None if (self.last_seat is None or self.last_seat == seat) \
            else self.last_play
        plays = cc.enumerate_plays(self.hands[seat], last)
        if self.opening:
            plays = [p for p in plays if SPADE3 in p.cards]
        return plays, last

    def legal_options(self, seat):
        """枚举某座位当前合法选项 [{kind: play/pass, cards?, label}]。

        出牌集超过 MAX_PRESENT 时按「最小管上优先」裁剪：炸弹全保留，
        非炸弹按枚举序（主值/张数升序）取前面，过牌选项不受裁剪影响。
        """
        if self.over or seat != self.current:
            return []
        plays, last = self._lead_plays(seat)
        if len(plays) > MAX_PRESENT:
            bombs = [p for p in plays if p.is_bomb]
            rest = [p for p in plays if not p.is_bomb]
            plays = rest[:max(0, MAX_PRESENT - len(bombs))] + bombs
        opts = [{"kind": "play", "cards": list(p.cards), "play": p,
                 "label": p.label()} for p in plays]
        if last is not None:
            opts.append({"kind": "pass", "label": "过牌（不要）"})
        return opts

    def can_pass(self, seat):
        plays, last = self._lead_plays(seat)
        return last is not None

    # ----- 推进 -----
    def apply(self, seat, option):
        """执行一个合法选项。返回事件 dict。非法直接抛 ValueError。"""
        if self.over or seat != self.current:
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
        play = cc.classify(cards)
        if play is None:
            raise ValueError(f"不是合法牌型：{cards_text(cards)}")
        _, last = self._lead_plays(seat)
        if not cc.can_beat(play, last):
            raise ValueError(f"管不上：{play.label()}")
        if self.opening and SPADE3 not in cards:
            raise ValueError("第一手必须包含黑桃3")
        self.hands[seat] = sort_hand(rest)
        self.played_count[seat] += len(cards)
        if play.is_bomb:
            self.bombs_played += 1
        self.opening = False
        self.last_play = play
        self.last_seat = seat
        self.passes = 0
        ev["cards"] = cards_text(cards)
        ev["play_type"] = play.type
        ev["remaining"] = len(rest)
        ev["text"] = (f"{NAMES[seat]} 出 {play.name} {cards_text(cards)}"
                      f"（剩 {len(rest)} 张）")
        if len(rest) == 1 and self.report_enabled:
            ev["report"] = True
            ev["text"] += f" ⚠️ {NAMES[seat]} 报张：只剩 1 张！"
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
            # 其余两家都过：最后出牌者重新首出
            self.last_play = None
            self.passes = 0

    def remaining(self):
        return [len(h) for h in self.hands]

    def scores(self):
        """本局得分（胜者 +其余两家剩余张数之和，负者 -各自剩余张数）。
        bomb_score 开时每个炸弹使两名负者各多扣 2 分给胜者（零和）。"""
        if not self.over:
            return None
        rem = self.remaining()
        out = [0] * PLAYERS
        for s in range(PLAYERS):
            if s != self.winner:
                out[s] = -rem[s]
        if self.bomb_score and self.bombs_played:
            for s in range(PLAYERS):
                if s != self.winner:
                    out[s] -= 2 * self.bombs_played
        out[self.winner] = -sum(out)
        return out

    # ----- 给模型的局面描述 -----
    def view_text(self, seat, hand_no, total_hands, totals_note=""):
        lines = [f"第 {hand_no}/{total_hands} 局。你是 {NAMES[seat]}。"]
        lines.append(f"你的手牌（{len(self.hands[seat])} 张）："
                     f"{cards_text(self.hands[seat])}")
        _, last = self._lead_plays(seat)
        if last is None:
            if self.opening:
                lines.append("你是本局首出（持有黑桃3），第一手必须包含 ♠3。")
            else:
                lines.append("轮到你领出（新一轮首出），可出任意合法牌型，不能过牌。")
        else:
            lines.append(f"桌面上是 {NAMES[self.last_seat]} 的 "
                         f"{self.last_play.label()}，你必须管上或过牌"
                         f"（有牌能管也可以过）。")
        table = []
        for s in range(PLAYERS):
            note = "（⚠️只剩 1 张）" if len(self.hands[s]) == 1 else ""
            table.append(f"{NAMES[s]} 剩 {len(self.hands[s])} 张{note}")
        lines.append("各家余牌：" + "；".join(table) + f"。{totals_note}")
        if self.log:
            lines.append("最近动作：" + "；".join(self.log[-8:]))
        return "\n".join(lines)


def deal(rng):
    """洗牌发牌：返回 3 手各 16 张。"""
    deck = new_deck()
    rng.shuffle(deck)
    return [deck[i * HAND_SIZE:(i + 1) * HAND_SIZE] for i in range(PLAYERS)]


# ---------- 系列（多局 + 累计总分） ----------

async def play_series(cfg, decide, emit, delay=0.0, rng=None):
    """跑完整个系列。decide(seat, view_text, options) -> 选项下标（async）；
    emit(event_dict) 收全程事件。返回系列账 dict。"""
    import asyncio
    rng = rng or random.Random()
    total_hands = cfg["hands"]
    totals = [0] * PLAYERS
    wins = [0] * PLAYERS
    results = []
    first_mode = cfg.get("first_mode", "spade3")
    prev_winner = None
    emit({"type": "series_start", "players": PLAYERS, "hands": total_hands,
          "names": NAMES, "first_mode": first_mode,
          "bomb_score": bool(cfg.get("bomb_score")),
          "report": bool(cfg.get("report", True))})
    for hand_no in range(1, total_hands + 1):
        dealt = deal(rng)
        if first_mode == "winner" and prev_winner is not None:
            hand = HandState(dealt, first_player=prev_winner,
                             require_spade3=False,
                             report_enabled=cfg.get("report", True),
                             bomb_score=cfg.get("bomb_score", False))
            first_txt = f"{NAMES[hand.first_player]}（上局赢家）先出"
        elif first_mode == "random":
            hand = HandState(dealt, first_player=rng.randrange(PLAYERS),
                             require_spade3=False,
                             report_enabled=cfg.get("report", True),
                             bomb_score=cfg.get("bomb_score", False))
            first_txt = f"随机由 {NAMES[hand.first_player]} 先出"
        else:
            hand = HandState(dealt,
                             report_enabled=cfg.get("report", True),
                             bomb_score=cfg.get("bomb_score", False))
            first_txt = f"{NAMES[hand.first_player]} 持黑桃3 先出"
        emit({"type": "hand_start", "hand_no": hand_no,
              "first_player": hand.first_player, "first_mode": first_mode,
              "hands": {s: cards_text(hand.hands[s]) for s in range(PLAYERS)},
              "text": f"🏃 第 {hand_no}/{total_hands} 局开始：{first_txt}"})
        steps = 0
        while not hand.over:
            steps += 1
            if steps > 2000:
                raise RuntimeError("单局步数超过 2000，疑似死循环")
            seat = hand.current
            options = hand.legal_options(seat)
            totals_note = "当前总分：" + "，".join(
                f"{NAMES[s]} {totals[s]}" for s in range(PLAYERS))
            view = hand.view_text(seat, hand_no, total_hands, totals_note)
            idx = await decide(seat, view, options)
            ev = hand.apply(seat, options[idx])
            emit({"type": "action", "hand_no": hand_no, **ev})
            if delay:
                await asyncio.sleep(delay)
        sc = hand.scores()
        prev_winner = hand.winner
        for s in range(PLAYERS):
            totals[s] += sc[s]
        wins[hand.winner] += 1
        rec = {"hand_no": hand_no, "winner": hand.winner, "scores": sc,
               "remaining": hand.remaining(), "totals_after": list(totals)}
        results.append(rec)
        emit({"type": "hand_end", **rec,
              "text": f"🏆 第 {hand_no} 局结束：{NAMES[hand.winner]} 先出完胜出，"
                      f"本局得分 " +
                      "，".join(f"{NAMES[s]} {sc[s]:+d}" for s in range(PLAYERS)) +
                      f"；总分 " +
                      "，".join(f"{NAMES[s]} {totals[s]}" for s in range(PLAYERS))})
    settle = [{"seat": s, "name": NAMES[s], "score": totals[s],
               "hands_won": wins[s]} for s in range(PLAYERS)]
    settle.sort(key=lambda r: -r["score"])
    emit({"type": "series_end", "settlement": settle, "results": results})
    return {"settlement": settle, "results": results, "totals": totals}


# ---------- AI 决策（模型只在合法选项里选编号） ----------

def fallback_index(state, seat, options):
    """安全兜底（见模块头注口径）。

    跟牌：有出牌选项就出第一个（选项已按主值升序、最小在前；炸弹排在
    最后，不会误烧炸弹），没有就过牌。首出：出第一个选项（枚举序即
    最小单张在前；本局第一手选项已过滤为含 ♠3 的组合，第一项即含
    ♠3 的最小组合）。
    """
    for i, o in enumerate(options):
        if o["kind"] == "play":
            return i
    for i, o in enumerate(options):
        if o["kind"] == "pass":
            return i
    return 0


def make_llm_decider(cfg, emit):
    """按座位模型配置生成 decide 函数（模式同 zhajinhua.make_llm_decider）。

    兜底不需要额外局面：legal_options 已按局面过滤/排序（首出含 ♠3、
    跟牌只剩可管牌 + 过牌），fallback_index 只看选项即可。座位模型：
    cfg['seat_models'][i]['model'] 优先；否则走 model_settings 的玩家行。
    只读 settings，不写回。非法编号 → 带纠正提示重试 1 次 → 安全兜底。
    """
    import llm
    from pydantic import BaseModel

    class PdkChoice(BaseModel):
        action: int
        reason: str = ""

    seat_models = cfg.get("seat_models") or []

    async def decide(seat, view, options):
        model = None
        if seat < len(seat_models) and seat_models[seat]:
            model = seat_models[seat].get("model")
        if not model:
            model = llm.model_for("answer", category="player", slot=seat)
        listing = "\n".join(f"{i}. {o['label']}" for i, o in enumerate(options))
        sys_prompt = (
            "你在玩跑得快（3 人出牌游戏，先出完手牌者胜，其余按剩余张数扣分）。"
            "牌型：单张/对子/三张/三带一/三带二/顺子（≥5）/连对（≥3对）/"
            "飞机/炸弹（四张同点，管一切）。跟牌必须同型同长比主值大，"
            "管不上或不想管可以过牌；领出不能过牌。"
            "只能从给定的合法选项里选一个编号，不要发明出法。"
            "输出 JSON：{\"action\": 编号, \"reason\": \"一句话理由\"}。")
        user = f"{view}\n\n合法选项：\n{listing}\n\n你选哪个编号？"
        last_err = ""
        for attempt in range(2):
            try:
                prompt = user if attempt == 0 else (
                    user + f"\n\n⚠️ 上次输出不合法（{last_err}）。"
                    f"action 必须是 0–{len(options) - 1} 的整数编号，重新选。")
                r = await llm.call_json(model, sys_prompt, prompt, PdkChoice,
                                        retries=1, category="player",
                                        slot=seat)
                if isinstance(r.action, int) and 0 <= r.action < len(options):
                    emit({"type": "decision", "seat": seat, "model": model,
                          "action": r.action, "reason": r.reason,
                          "fallback": False, "attempt": attempt})
                    return r.action
                last_err = f"编号 {r.action!r} 越界"
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
        idx = fallback_index(None, seat, options)
        emit({"type": "decision", "seat": seat, "model": model,
              "action": idx, "reason": f"（兜底：{last_err}）",
              "fallback": True, "attempt": 2})
        return idx

    return decide
