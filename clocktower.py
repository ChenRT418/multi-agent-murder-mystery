"""血染钟楼 Trouble Brewing：配置校验 + 角色分配 + 信息结算纯函数 + 剧本生成。

新游戏模式，与角色23杀/剧本杀流程分开：阶段是 夜晚 → 公聊 → 私聊 → 提名处决。
说书人由裁判 agent 担任，不占玩家位；Grimoire（隐藏账本）由引擎维护。

关键规则（按 docs/clocktower_assessment.md，官方 Trouble Brewing）：
- 人数 7–12，分布表见 DISTRIBUTION；男爵在场时村民 −2、外来者 +2。
- 角色随机分配；22 个角色全部实现。
- 夜晚两张叫醒顺序表；首夜角色21不杀人。
- 中毒：毒药师每夜第一个行动；中毒者当晚领到的信息是假的、次日白天技能失效。
  酒鬼：拿到的村民技能不生效，领到的信息是说书人编的假信息。
- 白天：提名→辩护→投票处决；活人过半赞成则处决；被提名者不能投自己；
  死人全场一张幽灵票；一天最多处决一人；得票最高者处决，平票无人处决。
- 胜负：角色21被处决好人胜；只剩 2 名活人坏人胜；圣徒被处决好人立即输；
  市长 3 人规则；市长夜死可能替死；猩红角色22继任；Imp 自杀换人。

信息结算的设计（最容易崩的地方）：
- 说书人的“判断型选择”（洗衣妇给哪对人、红鲱鱼是谁、伪装牌、市长替死选谁）
  不走 LLM：纯函数按规则算出合法答案，随机处只用 rng 挑一个合法选项。
  这样信息保证合法（洗衣妇那对里一定有一个是该角色），绝不即兴编造。
  玩家的选择（毒谁、守谁、验哪两个、刀谁、提名谁）才走结构化 LLM 决策。
- 中毒的信息造假 = 按规则造一个合法但错误的答案（对调/换一对/换个数）；
  酒鬼的信息 = 随机编一个看起来合法的答案。两者都由纯函数算，单测覆盖。
"""

import random

import yaml

MIN_PLAYERS = 7
MAX_PLAYERS = 12
MAX_ROUNDS = 10  # 安全上限；血染钟楼没有轮次上限，引擎到 10 轮仍无胜负判坏人胜
MAX_NOMINATIONS_PER_DAY = 3  # v1：每天最多 3 次提名（控制调用量；手册不限）

# ---------- 角色 ----------

ROLE_WASHERWOMAN = "washerwoman"    # 洗衣妇（村民）
ROLE_LIBRARIAN = "librarian"        # 图书管理员（村民）
ROLE_INVESTIGATOR = "investigator"  # 调查员（村民）
ROLE_CHEF = "chef"                  # 厨师（村民）
ROLE_EMPATH = "empath"              # 共情者（村民）
ROLE_FORTUNE_TELLER = "fortune_teller"  # 占卜师（村民）
ROLE_UNDERTAKER = "undertaker"      # 掘墓人（村民）
ROLE_MONK = "monk"                  # 僧侣（村民）
ROLE_RAVENKEEPER = "ravenkeeper"    # 守鸦人（村民）
ROLE_VIRGIN = "virgin"              # 处女（村民）
ROLE_SLAYER = "slayer"              # 杀手（村民）
ROLE_SOLDIER = "soldier"            # 士兵（村民）
ROLE_MAYOR = "mayor"                # 市长（村民）
ROLE_BUTLER = "butler"              # 管家（外来者）
ROLE_DRUNK = "drunk"                # 酒鬼（外来者）
ROLE_RECLUSE = "recluse"            # 隐士（外来者）
ROLE_SAINT = "saint"                # 圣徒（外来者）
ROLE_POISONER = "poisoner"          # 毒药师（爪牙）
ROLE_SPY = "spy"                    # 间谍（爪牙）
ROLE_SCARLET_WOMAN = "scarlet_woman"  # 猩红角色22（爪牙）
ROLE_BARON = "baron"                # 男爵（爪牙）
ROLE_IMP = "imp"                    # 角色21 Imp

TOWNSFOLK = [ROLE_WASHERWOMAN, ROLE_LIBRARIAN, ROLE_INVESTIGATOR, ROLE_CHEF,
             ROLE_EMPATH, ROLE_FORTUNE_TELLER, ROLE_UNDERTAKER, ROLE_MONK,
             ROLE_RAVENKEEPER, ROLE_VIRGIN, ROLE_SLAYER, ROLE_SOLDIER, ROLE_MAYOR]
OUTSIDERS = [ROLE_BUTLER, ROLE_DRUNK, ROLE_RECLUSE, ROLE_SAINT]
MINIONS = [ROLE_POISONER, ROLE_SPY, ROLE_SCARLET_WOMAN, ROLE_BARON]
DEMON = ROLE_IMP
ALL_ROLES = TOWNSFOLK + OUTSIDERS + MINIONS + [DEMON]

ROLE_NAMES = {
    ROLE_WASHERWOMAN: "洗衣妇", ROLE_LIBRARIAN: "图书管理员",
    ROLE_INVESTIGATOR: "调查员", ROLE_CHEF: "厨师", ROLE_EMPATH: "共情者",
    ROLE_FORTUNE_TELLER: "占卜师", ROLE_UNDERTAKER: "掘墓人", ROLE_MONK: "僧侣",
    ROLE_RAVENKEEPER: "守鸦人", ROLE_VIRGIN: "处女", ROLE_SLAYER: "杀手",
    ROLE_SOLDIER: "士兵", ROLE_MAYOR: "市长", ROLE_BUTLER: "管家",
    ROLE_DRUNK: "酒鬼", ROLE_RECLUSE: "隐士", ROLE_SAINT: "圣徒",
    ROLE_POISONER: "毒药师", ROLE_SPY: "间谍", ROLE_SCARLET_WOMAN: "猩红角色22",
    ROLE_BARON: "男爵", ROLE_IMP: "角色21",
}
ROLE_TEAM = {}
for _r in TOWNSFOLK:
    ROLE_TEAM[_r] = "townsfolk"
for _r in OUTSIDERS:
    ROLE_TEAM[_r] = "outsider"
for _r in MINIONS:
    ROLE_TEAM[_r] = "minion"
ROLE_TEAM[DEMON] = "demon"

# 人数 → (村民, 外来者, 爪牙)；角色21恒为 1。男爵在场时村民 −2、外来者 +2。
DISTRIBUTION = {
    7: (5, 0, 1), 8: (5, 1, 1), 9: (5, 2, 1),
    10: (7, 0, 2), 11: (7, 1, 2), 12: (7, 2, 2),
}

# 夜晚叫醒顺序（官方 Trouble Brewing）
FIRST_NIGHT_ORDER = [ROLE_POISONER, ROLE_WASHERWOMAN, ROLE_LIBRARIAN,
                     ROLE_INVESTIGATOR, ROLE_CHEF, ROLE_EMPATH,
                     ROLE_FORTUNE_TELLER, ROLE_BUTLER, ROLE_SPY]
OTHER_NIGHT_ORDER = [ROLE_POISONER, ROLE_MONK, ROLE_SPY, ROLE_SCARLET_WOMAN,
                     ROLE_IMP, ROLE_RAVENKEEPER, ROLE_EMPATH,
                     ROLE_FORTUNE_TELLER, ROLE_UNDERTAKER, ROLE_BUTLER]


def distribution_for(n):
    """人数 → (村民, 外来者, 爪牙, 角色21)。"""
    t, o, m = DISTRIBUTION[n]
    return t, o, m, 1


def validate_config(cfg):
    """校验血染钟楼配置。返回 (规范化配置 dict, 错误列表)。

    配置：{players: 总人数}，7–12，默认 9。角色按分布表随机分配，
    不接受指定角色（随机是规则的一部分）；测试用 build 时直接传 roster。
    """
    cfg = dict(cfg or {})
    errors = []
    try:
        n = int(cfg.get("players", 9))
    except (TypeError, ValueError):
        errors.append("总人数必须是数字")
        n = 9
    if n < MIN_PLAYERS or n > MAX_PLAYERS:
        errors.append(f"总人数超出范围：{n}（允许 {MIN_PLAYERS}–{MAX_PLAYERS}）")
        n = max(MIN_PLAYERS, min(MAX_PLAYERS, n))
    t, o, m, d = distribution_for(n)
    norm = {"players": n, "townsfolk": t, "outsiders": o, "minions": m,
            "demon": d}
    return norm, errors


def draw_roster(n, rng=None):
    """按分布表随机抽角色，返回角色 id 列表（顺序即座位顺序）。

    先抽爪牙：抽到男爵时村民 −2、外来者 +2（外来者最多 4 个，全抽完为止）。
    """
    rng = rng or random.Random()
    t, o, m, _d = distribution_for(n)
    minions = rng.sample(MINIONS, m)
    if ROLE_BARON in minions:
        t = max(0, t - 2)
        o = o + 2
    townsfolk = rng.sample(TOWNSFOLK, t)
    outsiders = rng.sample(OUTSIDERS, o) if o else []
    roster = townsfolk + outsiders + minions + [DEMON]
    rng.shuffle(roster)
    assert len(roster) == n, f"角色表 {len(roster)} 人与总人数 {n} 不符"
    return roster


def setup_grimoire(roles, rng=None):
    """开局建 Grimoire（隐藏账本）：红鲱鱼、隐士/间谍登记旗标、酒鬼假角色、伪装牌。

    roles: {cid: role}（cid 即角色 id，角色唯一）。返回 grimoire dict，
    随 ct_config 进快照，局内只读（继任/换人时 roles 与 demon 字段会变，
    其余字段不变）。
    """
    rng = rng or random.Random()
    good = [cid for cid, r in roles.items()
            if ROLE_TEAM[r] in ("townsfolk", "outsider")]
    fortune = next((cid for cid, r in roles.items()
                    if r == ROLE_FORTUNE_TELLER), None)
    # 红鲱鱼：一名好人，占卜师看他是角色21；占卜师本人不当红鲱鱼（否则永不生效）。
    candidates = [c for c in good if c != fortune] or list(good)
    red_herring = rng.choice(candidates) if candidates else None
    in_play = set(roles.values())
    not_in_play = [r for r in TOWNSFOLK if r not in in_play]
    drunk_role = None
    if ROLE_DRUNK in in_play:
        drunk_role = rng.choice(not_in_play) if not_in_play else None
    bluff_pool = [r for r in not_in_play if r != drunk_role]
    bluffs = rng.sample(bluff_pool, min(3, len(bluff_pool)))
    return {
        "roles": dict(roles),
        "demon": DEMON,
        "red_herring": red_herring,
        # 隐士登记为坏人吗 / 间谍登记为好人吗（各 50%，说书人开局定好）：
        # 只在对应角色在场时有意义。
        "recluse_evil": bool(rng.getrandbits(1)) if ROLE_RECLUSE in in_play else False,
        "spy_good": bool(rng.getrandbits(1)) if ROLE_SPY in in_play else False,
        "drunk_role": drunk_role,
        "bluffs": bluffs,
    }


# ---------- 阵营判定 ----------

def is_evil_role(role, grimoire):
    """该角色登记为坏人吗（隐士/间谍的登记旗标算在内；酒鬼是好人）。"""
    if role == DEMON or role in MINIONS:
        return True
    if role == ROLE_RECLUSE and (grimoire or {}).get("recluse_evil"):
        return True
    if role == ROLE_SPY and (grimoire or {}).get("spy_good"):
        return False
    return False


def player_is_evil(cid, roles, grimoire):
    """该玩家登记为坏人吗。"""
    return is_evil_role((roles or {}).get(cid), grimoire)


def evil_cids(roles, grimoire, alive=None):
    """登记为坏人的玩家 id（默认只算活人）。"""
    pool = alive if alive is not None else list(roles)
    return [c for c in pool if player_is_evil(c, roles, grimoire)]


def _wrong_int(truth, lo, hi, rng):
    """造一个与 truth 不同的整数（lo..hi 闭区间；造不出时返回 truth）。"""
    choices = [v for v in range(lo, hi + 1) if v != truth]
    return rng.choice(choices) if choices else truth


def _wrong_role(truth, rng):
    """造一个与 truth 不同的角色 id（从全部 22 个角色里挑）。

    毒死后的掘墓人/守鸦人信息造假用：给一个错的角色名，看起来合法。
    """
    choices = [r for r in ALL_ROLES if r != truth]
    return rng.choice(choices) if choices else truth


# ---------- 信息结算（纯函数） ----------
#
# 每个函数返回 {"fake": bool, ...}：fake=True 表示这条信息是假的
# （中毒造假或酒鬼编造）。调用方按 poisoned / drunk 决定模式：
#   drunk=True → 随机编一个看起来合法的答案；
#   poisoned=True → 按规则造一个合法但错误的答案；
#   否则 → 真实答案。
# roles: {cid: role}（当前 Grimoire 的角色表，继任/换人后会变）；
# alive: 存活 cid 列表（座位顺序）；rng: random.Random。

def _holder_of(role, roles, alive=None):
    """持有该角色的玩家（默认只找活人；没有返回 None）。"""
    pool = alive if alive is not None else list(roles)
    for cid in pool:
        if roles.get(cid) == role:
            return cid
    return None


def _other_alive(alive, exclude, rng, k=1):
    """从 alive 里随机挑 k 个不在 exclude 里的玩家（不够时返回能挑的）。

    exclude 是 cid 集合；返回列表。"""
    pool = [c for c in alive if c not in exclude]
    rng.shuffle(pool)
    return pool[:k]


def info_washerwoman(roles, grimoire, alive, poisoned=False, drunk=False,
                     rng=None):
    """洗衣妇：得知 2 人 + 1 个村民角色，二者之一是该角色。

    真：挑一个在场的村民角色，pair = [持有者, 另一名活人]。
    假（中毒）：挑一个在场的村民角色，pair 里两人都不持有它。
    编（酒鬼）：随机村民角色 + 随机两人。
    """
    rng = rng or random.Random()
    in_play = [r for r in TOWNSFOLK if r in set(roles.values())]
    if drunk:
        role = rng.choice(TOWNSFOLK)
        pair = _other_alive(alive, set(), rng, 2)
        return {"pair": pair, "role": role, "fake": True}
    role = rng.choice(in_play)
    holder = _holder_of(role, roles, alive)
    if poisoned:
        pair = _other_alive(alive, {holder} if holder else set(), rng, 2)
        if len(pair) < 2:
            pair = _other_alive(alive, set(), rng, 2)
        return {"pair": pair, "role": role, "fake": True}
    pair = [holder] + _other_alive(alive, {holder}, rng, 1)
    rng.shuffle(pair)
    return {"pair": pair, "role": role, "fake": False}


def info_librarian(roles, grimoire, alive, poisoned=False, drunk=False,
                   rng=None):
    """图书管理员：得知 2 人 + 1 个外来者角色，或无人是外来者。

    真：有外来者在场 → pair 含持有者；无外来者 → {"none": True}。
    假（中毒）：有外来者时 pair 不含持有者；无外来者时谎称有一个
    （随机外来者角色 + 随机两人）。
    编（酒鬼）：随机外来者角色 + 随机两人。
    """
    rng = rng or random.Random()
    in_play = [r for r in OUTSIDERS if r in set(roles.values())]
    if drunk:
        role = rng.choice(OUTSIDERS)
        pair = _other_alive(alive, set(), rng, 2)
        return {"pair": pair, "role": role, "fake": True, "none": False}
    if not in_play:
        if poisoned:
            role = rng.choice(OUTSIDERS)
            pair = _other_alive(alive, set(), rng, 2)
            return {"pair": pair, "role": role, "fake": True, "none": False}
        return {"pair": [], "role": None, "fake": False, "none": True}
    role = rng.choice(in_play)
    holder = _holder_of(role, roles, alive)
    if poisoned:
        pair = _other_alive(alive, {holder} if holder else set(), rng, 2)
        if len(pair) < 2:
            pair = _other_alive(alive, set(), rng, 2)
        return {"pair": pair, "role": role, "fake": True, "none": False}
    pair = [holder] + _other_alive(alive, {holder}, rng, 1)
    rng.shuffle(pair)
    return {"pair": pair, "role": role, "fake": False, "none": False}


def info_investigator(roles, grimoire, alive, poisoned=False, drunk=False,
                      rng=None):
    """调查员：得知 2 人 + 1 个爪牙角色（本剧本恒有爪牙在场）。

    真：pair 含爪牙持有者。假（中毒）：pair 不含持有者。
    编（酒鬼）：随机爪牙角色 + 随机两人。
    """
    rng = rng or random.Random()
    in_play = [r for r in MINIONS if r in set(roles.values())]
    if drunk:
        role = rng.choice(MINIONS)
        pair = _other_alive(alive, set(), rng, 2)
        return {"pair": pair, "role": role, "fake": True}
    role = rng.choice(in_play)
    holder = _holder_of(role, roles, alive)
    if poisoned:
        pair = _other_alive(alive, {holder} if holder else set(), rng, 2)
        if len(pair) < 2:
            pair = _other_alive(alive, set(), rng, 2)
        return {"pair": pair, "role": role, "fake": True}
    pair = [holder] + _other_alive(alive, {holder}, rng, 1)
    rng.shuffle(pair)
    return {"pair": pair, "role": role, "fake": False}


def info_chef(roles, grimoire, alive, poisoned=False, drunk=False, rng=None):
    """厨师：得知相邻的坏人对子数（首夜全体存活时结算）。

    对子 = 座位圆圈上相邻（活人之间）的两个坏人；一对相邻坏人计 1。
    假（中毒）：换一个不同的数。编（酒鬼）：随机数。
    """
    rng = rng or random.Random()
    n = len(alive)
    truth = 0
    for i in range(n):
        a, b = alive[i], alive[(i + 1) % n]
        if player_is_evil(a, roles, grimoire) and player_is_evil(b, roles, grimoire):
            truth += 1
    if drunk:
        return {"count": rng.randint(0, n), "fake": True}
    if poisoned:
        return {"count": _wrong_int(truth, 0, n, rng), "fake": True}
    return {"count": truth, "fake": False}


def _nearest_alive_neighbours(cid, alive):
    """座位圆圈上 cid 左右最近的两个活人（顺时针/逆时针各一个）。

    alive 是座位顺序的存活列表；只剩 1 名活人时返回 [自己]（不出现）。
    """
    if len(alive) < 2:
        return list(alive)
    order = list(alive)
    i = order.index(cid)
    return [order[(i - 1) % len(order)], order[(i + 1) % len(order)]]


def info_empath(roles, grimoire, alive, cid, poisoned=False, drunk=False,
                rng=None):
    """共情者：每夜得知 2 名存活邻居中有几个坏人（0–2）。

    假（中毒）：换一个不同的数。编（酒鬼）：随机数。
    """
    rng = rng or random.Random()
    neighbours = _nearest_alive_neighbours(cid, alive)
    truth = sum(1 for c in neighbours if player_is_evil(c, roles, grimoire))
    if drunk:
        return {"count": rng.randint(0, 2), "fake": True}
    if poisoned:
        return {"count": _wrong_int(truth, 0, 2, rng), "fake": True}
    return {"count": truth, "fake": False}


def info_fortune_teller(roles, grimoire, pair, poisoned=False, drunk=False,
                        rng=None):
    """占卜师：选 2 人，得知其中是否有角色21。

    真：角色21在 pair 里，或红鲱鱼在 pair 里（红鲱鱼登记为角色21）。
    假（中毒）：反过来。编（酒鬼）：随机。
    """
    rng = rng or random.Random()
    demon = (grimoire or {}).get("demon") or DEMON
    red = (grimoire or {}).get("red_herring")
    truth = demon in pair or (red is not None and red in pair)
    if drunk:
        return {"demon": bool(rng.getrandbits(1)), "fake": True}
    if poisoned:
        return {"demon": not truth, "fake": True}
    return {"demon": truth, "fake": False}


def info_undertaker(roles, grimoire, executed_cid, poisoned=False, drunk=False,
                    rng=None):
    """掘墓人：除首夜外每夜得知今天被处决者的角色。

    假（中毒）：换一个错的角色。编（酒鬼）：随机角色。
    """
    rng = rng or random.Random()
    truth = (roles or {}).get(executed_cid)
    if drunk:
        return {"role": rng.choice(ALL_ROLES), "fake": True}
    if poisoned:
        return {"role": _wrong_role(truth, rng), "fake": True}
    return {"role": truth, "fake": False}


def info_ravenkeeper(roles, grimoire, target_cid, poisoned=False, drunk=False,
                     rng=None):
    """守鸦人：夜里死时被叫醒，选一人得知其角色。

    假（中毒）：换一个错的角色。编（酒鬼）：随机角色。
    （酒鬼当不了守鸦人——守鸦人是村民，酒鬼的假角色若是守鸦人，
    触发的是酒鬼的编造分支；此处 drunk 参数即为此意。）
    """
    rng = rng or random.Random()
    truth = (roles or {}).get(target_cid)
    if drunk:
        return {"role": rng.choice(ALL_ROLES), "fake": True}
    if poisoned:
        return {"role": _wrong_role(truth, rng), "fake": True}
    return {"role": truth, "fake": False}


# ---------- 夜晚死亡结算 ----------

def resolve_demon_kill(kill_target, monk_target, roles, alive, rng=None):
    """角色21刀口结算 → (deaths, substituted)。

    kill_target: Imp 的刀口（None = 不杀）；monk_target: 僧侣守护目标；
    alive: 结算前存活列表（座位顺序）。
    - 刀口 = 僧侣守护目标 → 免死；
    - 刀口是士兵 → 免死（士兵免于角色21夜杀）；
    - 刀口是市长 → 50% 由另一名活人替死（随机挑，市长本人除外），
      否则市长死；
    - 其余 → 刀口死。
    毒药师不杀人；Imp 自杀（刀口是自己）由调用方先处理，不进这里。
    """
    rng = rng or random.Random()
    if not kill_target or kill_target not in alive:
        return [], None
    if monk_target is not None and kill_target == monk_target:
        return [], None
    if (roles or {}).get(kill_target) == ROLE_SOLDIER:
        return [], None
    if (roles or {}).get(kill_target) == ROLE_MAYOR:
        if rng.random() < 0.5:
            others = [c for c in alive if c != kill_target]
            if others:
                sub = rng.choice(others)
                return [sub], sub
        return [kill_target], None
    return [kill_target], None


def clocktower_winner(alive, demon_cid):
    """胜负判定（纯函数）：角色21已死 → 好人胜；只剩 2 名活人 → 坏人胜；
    否则 None（未分胜负）。猩红角色22继任与圣徒/市长规则由引擎先处理。"""
    if demon_cid not in alive:
        return "good"
    if len(alive) <= 2:
        return "evil"
    return None


def mayor_day_win(alive_count, executed_today, mayor_alive=True):
    """市长 3 人规则：市长活着、只剩 3 名活人且当天无人被处决 → 好人胜。"""
    return bool(mayor_alive) and alive_count == 3 and not executed_today


# ---------- 角色书 ----------

def _book(background, script, goals, appearance):
    return {"background": background, "script": script, "goals": goals,
            "appearance": appearance,
            "alibi": "昨晚一直在自己房间睡觉，什么都没听见。"}

_ROLE_BOOKS = {
    ROLE_WASHERWOMAN: _book(
        "洗衣妇，首夜就能听到一点风声。",
        "你是洗衣妇。\n\n首夜说书人会私下告诉你两个人，和一个村民角色：这两个人里有一个就是那个角色。\n"
        "白天把这条信息用好：直接报出来可能暴露你，也可能被坏人利用，自己把握节奏。\n"
        "好人获胜条件：找出并处决角色21。",
        ["把首夜的信息用好，帮好人锁定角色21", "活到最后"],
        "围裙，提着洗衣篮"),
    ROLE_LIBRARIAN: _book(
        "图书管理员，首夜就能查到镇上谁是外来者。",
        "你是图书管理员。\n\n首夜说书人会私下告诉你两个人，和一个外来者角色：这两个人里有一个就是那个角色；"
        "如果镇上没有外来者，会直接告诉你没有。\n"
        "好人获胜条件：找出并处决角色21。",
        ["把首夜的信息用好，帮好人锁定角色21", "活到最后"],
        "戴眼镜，手里一本借书登记簿"),
    ROLE_INVESTIGATOR: _book(
        "调查员，首夜就能闻到爪牙的味道。",
        "你是调查员。\n\n首夜说书人会私下告诉你两个人，和一个爪牙角色：这两个人里有一个就是那个角色。\n"
        "好人获胜条件：找出并处决角色21。",
        ["把首夜的信息用好，帮好人锁定角色21", "活到最后"],
        "风衣，笔记本不离手"),
    ROLE_CHEF: _book(
        "厨师，首夜就知道镇上有几对坏人挨着坐。",
        "你是厨师。\n\n首夜说书人会私下告诉你：座位圆圈上有几对相邻的坏人。\n"
        "好人获胜条件：找出并处决角色21。",
        ["把首夜的信息用好，帮好人锁定角色21", "活到最后"],
        "白围裙，厨师帽"),
    ROLE_EMPATH: _book(
        "共情者，每夜都能感觉到邻座的善恶。",
        "你是共情者。\n\n每夜说书人会私下告诉你：你左右两边还活着的邻居里，有几个是坏人（0、1 或 2 个）。\n"
        "好人获胜条件：找出并处决角色21。",
        ["每夜把邻居的信息用好，帮好人锁定角色21", "活到最后"],
        "安静温和，善于倾听"),
    ROLE_FORTUNE_TELLER: _book(
        "占卜师，每夜能测两个人里有没有角色21。",
        "你是占卜师。\n\n每夜你选两个人，说书人会私下告诉你其中有没有角色21。\n"
        "注意：总有一名好人对你显示为角色21（红鲱鱼），所以一次测中有角色21不等于其中一定有真角色21。\n"
        "好人获胜条件：找出并处决角色21。",
        ["多测几组人，缩小角色21的范围", "活到最后"],
        "水晶球，神神秘秘"),
    ROLE_UNDERTAKER: _book(
        "掘墓人，每天夜里知道今天被处决者是谁。",
        "你是掘墓人。\n\n除首夜外，每夜说书人会私下告诉你今天白天被处决的那个人的真实角色。\n"
        "好人获胜条件：找出并处决角色21。",
        ["把处决者的真实角色告诉大家，帮好人判断", "活到最后"],
        "黑衣，提着一盏灯"),
    ROLE_MONK: _book(
        "僧侣，每夜能保一个人免于角色21伤害。",
        "你是僧侣。\n\n除首夜外，每夜你选一个人（不能选自己）：当晚角色21杀不死他。\n"
        "好人获胜条件：找出并处决角色21。",
        ["每夜保护最可能被刀的人", "活到最后"],
        "袈裟，手捻佛珠"),
    ROLE_RAVENKEEPER: _book(
        "守鸦人，夜里死时会醒来，最后看一眼真相。",
        "你是守鸦人。\n\n如果你在夜里死了，当晚说书人会叫醒你，你可以选一个人，得知他的真实角色。\n"
        "好人获胜条件：找出并处决角色21。",
        ["若夜里死去，临死前看清一个人的角色", "活到最后"],
        "肩上停着一只乌鸦"),
    ROLE_VIRGIN: _book(
        "处女，第一次被提名时，提名你的村民会当场被处决。",
        "你是处女。\n\n第一次有人提名你时，如果提名你的人是村民，他会立即被处决。\n"
        "好人获胜条件：找出并处决角色21。",
        ["让想投你的坏人付出代价", "活到最后"],
        "白衣，干净利落"),
    ROLE_SLAYER: _book(
        "杀手，白天有一次公开点名角色21的机会。",
        "你是杀手。\n\n整局一次，白天你可以公开点名一个人：如果他真是角色21，他立即死亡。\n"
        "点错了没有惩罚，但机会只有一次，别浪费。\n"
        "好人获胜条件：找出并处决角色21。",
        ["找准一次机会，公开点名角色21", "活到最后"],
        "弩挂在腰间，眼神很稳"),
    ROLE_SOLDIER: _book(
        "士兵，角色21夜里杀不死你。",
        "你是士兵。\n\n角色21夜里杀不死你（白天被投票处决还是会死）。\n"
        "好人获胜条件：找出并处决角色21。",
        ["利用夜里不死，帮好人挡刀、带节奏", "活到最后"],
        "盔甲，站得笔直"),
    ROLE_MAYOR: _book(
        "市长，镇上的主心骨，死法都有讲究。",
        "你是市长。\n\n如果你夜里会被杀死，可能由另一名玩家替你死；"
        "如果只剩 3 名活人且当天无人被处决，好人立即获胜。\n"
        "好人获胜条件：找出并处决角色21。",
        ["活到最后，撑到 3 人规则", "活到最后"],
        "市长徽章，派头十足"),
    ROLE_BUTLER: _book(
        "管家，每夜选一位主人，第二天只有主人投票时你才能投票。",
        "你是管家（外来者，好人阵营，但带一点麻烦）。\n\n"
        "每夜你选一个人当主人：第二天白天，只有他投票赞成时，你的赞成票才算数。\n"
        "好人获胜条件：找出并处决角色21。",
        ["跟着主人投票，别投错人", "活到最后"],
        "燕尾服，托盘不离手"),
    ROLE_DRUNK: _book(
        "酒鬼，自以为是某个村民，技能全是幻觉。",
        "你是酒鬼（外来者，好人阵营）。\n\n"
        "你以为自己是某个村民，但你的技能其实不生效：夜里领到的信息是假的。\n"
        "你自己不知道这一点——按你以为的角色认真玩。\n"
        "好人获胜条件：找出并处决角色21。",
        ["按你以为的角色认真玩，找出角色21", "活到最后"],
        "酒气熏天，摇摇晃晃"),
    ROLE_RECLUSE: _book(
        "隐士，可能被登记为坏人，连死后也如此。",
        "你是隐士（外来者，好人阵营）。\n\n"
        "你可能被某些角色的信息登记为坏人、爪牙甚至角色21——死后也如此。\n"
        "这会害好人误判你，发言时自己想办法澄清。\n"
        "好人获胜条件：找出并处决角色21。",
        ["别让好人把票浪费在你身上", "活到最后"],
        "独来独往，住在镇边"),
    ROLE_SAINT: _book(
        "圣徒，被处决的话好人当场输掉整局。",
        "你是圣徒（外来者，好人阵营）。\n\n"
        "如果你白天被投票处决，好人立即输掉整局——所以千万别让大家投你。\n"
        "好人获胜条件：找出并处决角色21。",
        ["绝不能被投票处决", "活到最后"],
        "一身白袍，圣洁端庄"),
    ROLE_POISONER: _book(
        "毒药师，每夜第一个行动，毒倒一个人。",
        "你是毒药师（爪牙，坏人阵营）。\n\n"
        "每夜你第一个行动：选一个人下毒，他当晚领到的信息是假的、"
        "第二天白天技能失效。\n"
        "坏人获胜条件：只剩 2 名活人，或圣徒被处决。\n"
        "注意：你的同伙是爪牙，角色21是 Imp；别在白天暴露身份。",
        ["每夜毒倒最关键的好人角色", "和角色21配合，活到最后"],
        "黑袍，袖口藏着毒药瓶"),
    ROLE_SPY: _book(
        "间谍，每夜都能看到说书人的账本。",
        "你是间谍（爪牙，坏人阵营）。\n\n"
        "每夜你能看到说书人的账本：所有人的真实角色。\n"
        "你登记时可能被当作好人、村民甚至外来者——死后也如此，"
        "可以利用这一点误导好人。\n"
        "坏人获胜条件：只剩 2 名活人，或圣徒被处决。",
        ["用账本信息误导好人，保护角色21", "活到最后"],
        "不起眼，最会装无辜"),
    ROLE_SCARLET_WOMAN: _book(
        "猩红角色22，角色21死了就由你继任。",
        "你是猩红角色22（爪牙，坏人阵营）。\n\n"
        "如果角色21死了，且当时活人不少于 5 个，你会变成新的角色21。\n"
        "坏人获胜条件：只剩 2 名活人，或圣徒被处决。",
        ["保护角色21；角色21死后接过他的位置", "活到最后"],
        "红裙，笑得很危险"),
    ROLE_BARON: _book(
        "男爵，你在场时外来者多两个。",
        "你是男爵（爪牙，坏人阵营）。\n\n"
        "你在场时，镇上的外来者多两个、村民少两个——好人更难凑齐信息。\n"
        "坏人获胜条件：只剩 2 名活人，或圣徒被处决。",
        ["利用外来者多、信息乱的局面，保护角色21", "活到最后"],
        "贵族打扮，高高在上"),
    ROLE_IMP: _book(
        "角色21 Imp，每夜杀一个人；杀死自己就换一名爪牙当角色21。",
        "你是角色21 Imp（坏人阵营的首领）。\n\n"
        "除首夜外，每夜选一个人杀死。你的爪牙会配合你。\n"
        "如果你杀死自己，一名爪牙会变成新的角色21。\n"
        "坏人获胜条件：只剩 2 名活人，或圣徒被处决。\n"
        "注意：白天千万别被处决——被处决且无人继任时，好人立即获胜。",
        ["每夜杀掉最危险的好人，白天装成好人", "活到最后"],
        "小角色21，犄角，夜里行动"),
}


def _minion_secret(cid, roles, grimoire):
    """爪牙的秘密：角色21 + 同伙名单 + 各自技能提示。"""
    demon = next((c for c, r in roles.items() if r == DEMON), None)
    mates = [c for c, r in roles.items()
             if r in MINIONS and c != cid]
    demon_name = ROLE_NAMES.get(DEMON, "角色21")
    mate_names = "、".join(ROLE_NAMES.get(roles.get(m), m) for m in mates) or "无"
    return (f"你是{ROLE_NAMES.get(roles.get(cid), '')}（爪牙，坏人阵营）。"
            f"角色21是「{demon_name}」；你的爪牙同伙是：{mate_names}。"
            "夜里按叫醒顺序行动，白天装成好人，保护角色21，绝不能暴露身份。")


def _demon_secret(roles, grimoire):
    """角色21的秘密：爪牙名单 + 3 张伪装牌。"""
    mates = [c for c, r in roles.items() if r in MINIONS]
    mate_names = "、".join(ROLE_NAMES.get(roles.get(m), m) for m in mates) or "无"
    bluffs = [ROLE_NAMES.get(b, b) for b in (grimoire or {}).get("bluffs") or []]
    bluff_txt = "、".join(bluffs) if bluffs else "无"
    return (f"你是角色21 Imp。你的爪牙是：{mate_names}。"
            f"你的伪装牌（未入场的好人角色，白天可以冒充）：{bluff_txt}。"
            "除首夜外每夜选一人杀死；若杀死自己，一名爪牙会变成新的角色21。"
            "白天千万别被处决——被处决且无人继任时，好人立即获胜。")


def build_clocktower_yaml(cfg, roster=None, seed=None):
    """按配置生成血染钟楼剧本 YAML 文本（角色书 + 播报 + 结局）。

    cfg: {players: 7–12}；roster: 显式角色列表（测试用，不走 API）；
    seed: 随机种子（测试用）。角色随机分配，Grimoire 开局建好，
    一起写进 meta.clocktower_config（引擎按它认身份，快照也带）。
    酒鬼的角色书按他以为的假角色写（他自己不知道自己是酒鬼）。
    """
    cfg, errors = validate_config(cfg)
    if errors:
        raise ValueError("血染钟楼配置不合法：" + "；".join(errors))
    rng = random.Random(seed)
    n = cfg["players"]
    if roster is not None:
        if len(roster) != n:
            raise ValueError(f"角色表 {len(roster)} 人与总人数 {n} 不符")
        roster = list(roster)
    else:
        roster = draw_roster(n, rng)
    # cid 即角色 id（角色唯一）；座位顺序 = roster 顺序。
    roles = dict(zip(roster, roster))
    grimoire = setup_grimoire(roles, rng)
    cfg["roles"] = dict(roles)
    cfg["grimoire"] = grimoire
    cfg["demon"] = DEMON
    characters = {}
    for cid in roster:
        role = roles[cid]
        book = _ROLE_BOOKS[role]
        display_role = role
        display_book = book
        secret = book["script"]
        if role == ROLE_DRUNK:
            # 酒鬼按假角色写角色书：他以为自己是那个村民。
            fake = grimoire.get("drunk_role") or ROLE_CHEF
            display_role = fake
            display_book = _ROLE_BOOKS[fake]
            secret = display_book["script"]
        elif role == DEMON:
            secret = _demon_secret(roles, grimoire)
        elif role in MINIONS:
            secret = _minion_secret(cid, roles, grimoire)
        characters[cid] = {
            "name": ROLE_NAMES[display_role],
            "identity": ("ai_killer" if ROLE_TEAM[role] in ("minion", "demon")
                         else "civilian"),
            "background": display_book["background"],
            "secret": secret,
            "alibi": display_book["alibi"],
            "script": display_book["script"],
            "goals": list(display_book["goals"]),
            "appearance": display_book["appearance"],
        }
    data = {
        "meta": {
            "name": f"血染钟楼 Trouble Brewing（{n}人局）",
            "mode": "auto",
            "game_type": "clocktower",
            "rounds": MAX_ROUNDS,
            "vote_hint": "none",
            "clocktower_config": dict(cfg),
            "phase_lines": {
                "read": (f"欢迎来到血染钟楼。{n} 位玩家围坐一桌，其中藏着 1 名角色21。"
                         "说书人手握秘密账本，夜里逐个叫醒角色；白天讨论、提名、投票处决。"
                         "死人不离场：死后仍可发言，全场只有一张幽灵票。"),
                "public_chat": "天亮了。请大家公开讨论：昨晚发生了什么，谁最可疑。",
                "private_chat": "私聊时间：可以找人单独聊聊，交换信息或试探身份。",
                "vote": "现在开始提名处决：提名一人，辩护后全体投票；活人过半赞成则处决，一天最多处决一人。",
                "report": "对局结束，请每位玩家向说书人汇报你的结论。",
            },
        },
        "characters": characters,
        "clues": {},
        "endings": {
            "evil_win": {
                "title": "坏人获胜",
                "text": ("只剩 2 名活人，镇子落入坏人之手。"
                         "角色21还在暗处笑着，天黑了。"),
            },
            "good_win": {
                "title": "好人获胜",
                "text": ("角色21被找出来了，镇子恢复了平静。"
                         "天亮了，大家终于可以安心睡个好觉。"),
            },
        },
    }
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
