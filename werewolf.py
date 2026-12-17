"""角色23杀：配置校验 + 剧本生成 + 夜晚结算纯函数。

新游戏模式，与剧本杀流程分开：阶段是 夜晚 → 公聊 → 投票，没有搜证、
没有线索卡。角色按配置动态发牌，剧本 YAML 按配置生成（不写死 9 人）。

角色出场顺序（玩家行按这个顺序映射）：角色23先（wolf_1..W），再预言家、
角色22、猎人，最后平民。验证局里狼位用不同模型时，狼就是玩家行 A/B/C…。
"""

import yaml

MIN_PLAYERS = 6
MAX_PLAYERS = 12
MAX_ROUNDS = 10  # 安全上限：一般 9 人局 4~5 轮打完；打满 10 轮仍无胜负判好人胜

# 身份名（前端/存档里用）
ROLE_WOLF = "wolf"
ROLE_SEER = "seer"
ROLE_WITCH = "witch"
ROLE_HUNTER = "hunter"
ROLE_GUARD = "guard"
ROLE_IDIOT = "idiot"
ROLE_KNIGHT = "knight"
ROLE_VILLAGER = "villager"


def wolf_king_id(cfg):
    """狼王的角色 id：开启时为 wolf_1（占一个狼位，不额外加狼），否则 None。"""
    return "wolf_1" if (cfg or {}).get("wolf_king") else None


def validate_config(cfg):
    """校验角色23杀配置。返回 (规范化配置 dict, 错误列表)。

    配置：{players: 总人数, wolves: 角色23数,
    seer/witch/hunter/guard/idiot/knight: 0 或 1（默认全 0；老配置不传即全关），
    wolf_king: 0 或 1（默认 0；开启时 wolf_1 即为狼王，占一个狼位）}，
    平民自动补齐。校验：6<=N<=12；1<=W 且 2*W<N（狼少于一半）；
    神职各 0/1；平民 >= 1；wolf_king=1 时狼数 >= 1。
    """
    cfg = dict(cfg or {})
    errors = []
    try:
        n = int(cfg.get("players", 9))
    except (TypeError, ValueError):
        errors.append("总人数必须是数字")
        n = 9
    try:
        w = int(cfg.get("wolves", 3))
    except (TypeError, ValueError):
        errors.append("角色23数必须是数字")
        w = 3
    gods = {}
    for key, default in (("seer", 1), ("witch", 1), ("hunter", 1),
                         ("guard", 0), ("idiot", 0), ("knight", 0)):
        try:
            gods[key] = int(cfg.get(key, default))
        except (TypeError, ValueError):
            errors.append(f"{key} 必须是数字（0 或 1）")
            gods[key] = default
        if gods[key] not in (0, 1):
            errors.append(f"{key} 只能是 0（关闭）或 1（开启），当前 {gods[key]}")
            gods[key] = 1 if gods[key] else 0
    # 狼王：占一个狼位，不额外加人；开启时至少要有 1 个角色23。
    try:
        wolf_king = int(cfg.get("wolf_king", 0))
    except (TypeError, ValueError):
        errors.append("wolf_king 必须是数字（0 或 1）")
        wolf_king = 0
    if wolf_king not in (0, 1):
        errors.append(f"wolf_king 只能是 0（关闭）或 1（开启），当前 {wolf_king}")
        wolf_king = 1 if wolf_king else 0
    if n < MIN_PLAYERS or n > MAX_PLAYERS:
        errors.append(f"总人数超出范围：{n}（允许 {MIN_PLAYERS}–{MAX_PLAYERS}）")
    if w < 1:
        errors.append("角色23至少 1 个")
    if wolf_king and w < 1:
        errors.append("狼王需要至少 1 个角色23（wolf_king=1 时 wolves 不能为 0）")
    if 2 * w >= n:
        errors.append(f"角色23太多：{w} 狼 / {n} 人，角色23必须少于总人数一半")
    villagers = n - w - sum(gods.values())
    if villagers < 1:
        errors.append(f"平民至少 1 个（当前配置算出 {villagers} 个）")
    norm = {"players": n, "wolves": w, "seer": gods["seer"],
            "witch": gods["witch"], "hunter": gods["hunter"],
            "guard": gods["guard"], "idiot": gods["idiot"],
            "knight": gods["knight"], "wolf_king": wolf_king,
            "villagers": max(0, villagers)}
    return norm, errors


def role_roster(cfg):
    """按配置算出角色表：[(角色 id, 身份, 名字)]，顺序即出场顺序。"""
    n, w = cfg["players"], cfg["wolves"]
    roster = []
    for i in range(1, w + 1):
        roster.append((f"wolf_{i}", ROLE_WOLF, f"角色23{i}号"))
    if cfg.get("seer"):
        roster.append(("seer", ROLE_SEER, "预言家"))
    if cfg.get("witch"):
        roster.append(("witch", ROLE_WITCH, "角色22"))
    if cfg.get("hunter"):
        roster.append(("hunter", ROLE_HUNTER, "猎人"))
    if cfg.get("guard"):
        roster.append(("guard", ROLE_GUARD, "守卫"))
    if cfg.get("idiot"):
        roster.append(("idiot", ROLE_IDIOT, "白痴"))
    if cfg.get("knight"):
        roster.append(("knight", ROLE_KNIGHT, "骑士"))
    for i in range(1, cfg["villagers"] + 1):
        roster.append((f"villager_{i}", ROLE_VILLAGER, f"平民{i}号"))
    assert len(roster) == n, f"角色表 {len(roster)} 人与总人数 {n} 不符"
    return roster


def werewolf_winner(wolves_alive, good_alive):
    """胜负判定（纯函数）：狼归零 → 好人胜；狼数 >= 好人 → 角色23胜；否则未分胜负。"""
    if wolves_alive <= 0:
        return "good"
    if wolves_alive >= good_alive:
        return "wolves"
    return None


def resolve_night_deaths(kill_target, saved, poison_target, guard_target=None):
    """夜晚结算（纯函数）：刀口 + 守卫 + 角色22救/毒 → 当晚死亡名单（去重保序）。

    kill_target: 角色23刀口（角色 id 或空）；saved: 角色22是否救了刀口；
    poison_target: 角色22毒口（角色 id 或空）；guard_target: 守卫守护目标（或空）。
    刀口死亡规则（守卫挡刀，奶穿致死）：
    - 只守不救 → 活；只救不守 → 活；都不守不救 → 死；
    - 守 + 救同目标（奶穿）→ 死。守卫挡不住毒药。
    """
    deaths = []
    if kill_target:
        guarded = guard_target is not None and kill_target == guard_target
        # 守与救恰好一个生效时活；两个都不生效或两个都生效时死。
        if guarded == bool(saved):
            deaths.append(kill_target)
    if poison_target and poison_target not in deaths:
        deaths.append(poison_target)
    return deaths


# ---------- 角色书 ----------

def _wolf_secret(teammates):
    if not teammates:
        return ("你是角色23，今晚独自行动。白天装成好人，跟着大家投票，"
                "绝不能让人知道你是角色23。")
    names = "、".join(teammates)
    return (f"你是角色23。你的狼队友是：{names}。夜里你们一起商量刀谁，"
            "多数意见为准；白天装成好人，跟着大家投票，绝不能让人知道你是角色23。")


_ROLE_BOOKS = {
    ROLE_WOLF: {
        "background": "夜幕下的猎手，白天混在好人中间。",
        "script": ("你是角色23。\n\n每晚天黑后，你和狼队友商量，选一名好人刀掉。\n"
                   "白天你必须装成好人：跟着大家讨论、投票，怀疑别人，绝不能暴露身份。\n"
                   "角色23获胜条件：活着的角色23数量 >= 活着的好人数量。\n"
                   "注意：预言家每晚会验一个人；角色22手里有解药和毒药；猎人死时会开枪。"),
        "goals": ["不要被人发现你是角色23", "和狼队友配合，淘汰所有好人，活到最后"],
        "appearance": "黑斗篷，红眼睛，夜里行动",
        "alibi": "昨晚一直在自己房间睡觉，什么都没听见。",
    },
    ROLE_SEER: {
        "background": "每晚能看穿一个人的真实身份。",
        "script": ("你是预言家。\n\n每晚天黑后，你可以验一名玩家，主持人会私下告诉你他是角色23还是好人。\n"
                   "白天你要把验到的信息用好：直接跳出来容易被角色23当晚刀掉，藏着不说又帮不上好人，"
                   "自己把握节奏。\n好人获胜条件：找出并放逐所有角色23。"),
        "goals": ["找出所有角色23", "活到最后"],
        "appearance": "白胡子老者，手持水晶球",
        "alibi": "昨晚一直在自己房间睡觉，什么都没听见。",
    },
    ROLE_WITCH: {
        "background": "手握解药与毒药，夜里能救人也能杀人。",
        "script": ("你是角色22。你有解药和毒药各一瓶，整局各只能用一次。\n\n"
                   "每晚主持人会告诉你角色23刀了谁：你可以选择用解药救他（救与刀同目标时人活下来），"
                   "也可以用毒药毒死任意一名玩家（不用知道他是不是角色23，但毒错了会害死好人）。\n"
                   "两瓶药可以同一晚都用，也可以留着以后用；用完就没有了。"),
        "goals": ["合理使用解药和毒药，帮助好人获胜", "活到最后"],
        "appearance": "紫袍角色22，手握药瓶",
        "alibi": "昨晚一直在自己房间睡觉，什么都没听见。",
    },
    ROLE_HUNTER: {
        "background": "手里有枪，死也要拉一个垫背。",
        "script": ("你是猎人。你有一把枪，只能在死的时候开。\n\n"
                   "无论你是夜里被刀、被毒，还是白天被投票放逐，死的那一刻你都可以开枪带走任意一名玩家。\n"
                   "所以角色23一般不敢轻易刀你——你死前那一枪，很可能带走的就是角色23。"),
        "goals": ["活到最后", "如果死了，开枪带走一名角色23"],
        "appearance": "猎装，腰间一把猎枪",
        "alibi": "昨晚一直在自己房间睡觉，什么都没听见。",
    },
    ROLE_GUARD: {
        "background": "每晚能守护一个人，挡住角色23的刀。",
        "script": ("你是守卫。\n\n"
                   "每晚天黑后，你可以守护一名玩家（可以守护自己）：当晚角色23刀他无效。\n"
                   "限制：不能连续两夜守护同一人；守护与角色22解药同时作用于同一名被刀玩家时，"
                   "会触发“奶穿”——该玩家反而会死。\n"
                   "你挡不住角色22毒药、猎人开枪和骑士决斗。"),
        "goals": ["每晚守护最可能被刀的人，挡住角色23的刀", "活到最后"],
        "appearance": "守夜人，提一盏灯",
        "alibi": "昨晚一直在自己房间睡觉，什么都没听见。",
    },
    ROLE_IDIOT: {
        "background": "被放逐时翻牌自证的白痴，死里逃生后失去投票权。",
        "script": ("你是白痴。\n\n"
                   "白天投票如果把你放逐出局，你可以立即翻牌自证身份，免于出局，"
                   "继续留在场上发言，但从此失去投票权（之后各轮投票不再计入你的票）。\n"
                   "翻牌只能救你一次：之后若再被投票放逐，你会正常出局；"
                   "夜里被刀、被毒一样会死。"),
        "goals": ["被投票放逐时翻牌自证，继续留在场上", "活到最后"],
        "appearance": "憨厚的村民，总是笑呵呵的",
        "alibi": "昨晚一直在自己房间睡觉，什么都没听见。",
    },
    ROLE_KNIGHT: {
        "background": "白天能向一人发起决斗的骑士，整局限用一次。",
        "script": ("你是骑士。整局有一次决斗机会。\n\n"
                   "白天公聊结束后、放逐投票开始前，你可以向一名存活玩家发起决斗：\n"
                   "- 对方是角色23 → 角色23死，你活着（狼王被决斗杀死也不能开枪）；\n"
                   "- 对方是好人 → 你自己死。\n"
                   "也可以选择不决斗，留着机会以后用；但整局只能决斗一次，用过就没有了。"),
        "goals": ["白天决斗一次，杀死一名角色23", "活到最后"],
        "appearance": "骑士，腰悬长剑",
        "alibi": "昨晚一直在自己房间睡觉，什么都没听见。",
    },
    ROLE_VILLAGER: {
        "background": "普通村民，靠发言和投票找出角色23。",
        "script": ("你是平民，没有特殊能力。\n\n"
                   "你的武器只有白天的发言和投票：听每个人说话，找逻辑漏洞，"
                   "把最可疑的人投出去。角色23会装成好人混在你们中间，别被带偏。\n"
                   "好人获胜条件：找出并放逐所有角色23。"),
        "goals": ["找出角色23并投票放逐他们", "活到最后"],
        "appearance": "普通村民，粗布衣服",
        "alibi": "昨晚一直在自己房间睡觉，什么都没听见。",
    },
}


def build_werewolf_yaml(cfg):
    """按配置生成角色23杀剧本 YAML 文本（角色书 + 播报 + 结局）。

    注意：phase_lines 不写 night——校验器只认标准阶段名（read/search/
    public_chat/private_chat/vote/report/end），夜晚播报由引擎直接发。
    """
    cfg, errors = validate_config(cfg)
    if errors:
        raise ValueError("角色23杀配置不合法：" + "；".join(errors))
    roster = role_roster(cfg)
    # 角色映射进配置：引擎按它认预言家/角色22/猎人（存进 ws.wolf_config，快照也带）。
    cfg["roles"] = {cid: role for cid, role, _ in roster}
    wolf_names = [name for _, role, name in roster if role == ROLE_WOLF]
    n, w = cfg["players"], cfg["wolves"]
    god_bits = []
    if cfg.get("seer"):
        god_bits.append("预言家")
    if cfg.get("witch"):
        god_bits.append("角色22")
    if cfg.get("hunter"):
        god_bits.append("猎人")
    if cfg.get("guard"):
        god_bits.append("守卫")
    if cfg.get("idiot"):
        god_bits.append("白痴")
    if cfg.get("knight"):
        god_bits.append("骑士")
    god_txt = "、".join(god_bits) if god_bits else "无神职"
    king_txt = "，其中 1 名是狼王" if cfg.get("wolf_king") else ""
    characters = {}
    for cid, role, name in roster:
        book = _ROLE_BOOKS[role]
        secret = book["script"] if role != ROLE_WOLF else None
        if role == ROLE_WOLF:
            mates = [nm for _, r2, nm in roster
                     if r2 == ROLE_WOLF and nm != name]
            secret = _wolf_secret(mates)
        elif role == ROLE_SEER:
            secret = "你是预言家，每晚可以验一名玩家是角色23还是好人。"
        elif role == ROLE_WITCH:
            secret = "你是角色22，解药和毒药各一瓶，整局各只能用一次。"
        elif role == ROLE_HUNTER:
            secret = "你是猎人，死时可以开枪带走任意一名玩家。"
        elif role == ROLE_GUARD:
            secret = "你是守卫，每晚守护一名玩家，挡住角色23的刀；不能连续两夜守护同一人。"
        elif role == ROLE_IDIOT:
            secret = "你是白痴，被投票放逐时翻牌自证，免于出局，但失去投票权。"
        elif role == ROLE_KNIGHT:
            secret = "你是骑士，整局有一次决斗机会：白天公聊后可决斗一名玩家，刀狼则狼死，刀好人则自己死。"
        else:
            secret = "你是平民，没有特殊能力，靠发言和投票找出角色23。"
        if role == ROLE_WOLF and cfg.get("wolf_king") and cid == "wolf_1":
            # 狼王：被投票放逐时可开枪带走一人；被毒死/猎人带走/决斗杀死时不能开枪。
            secret = ("你是狼王（狼 1 号）。被投票放逐时，你可以开枪带走任意一名玩家；"
                      "但被角色22毒死、被猎人带走、被骑士决斗杀死时，均不能开枪。")
            book = _ROLE_BOOKS[role]
            book = dict(book)
            book["script"] = book["script"] + (
                "\n你是狼王：被投票放逐时可以开枪带走一名玩家；"
                "被毒死、被猎人带走、被骑士决斗杀死时不能开枪。")
        characters[cid] = {
            "name": name,
            "identity": "ai_killer" if role == ROLE_WOLF else "civilian",
            "background": book["background"],
            "secret": secret,
            "alibi": book["alibi"],
            "script": book["script"],
            "goals": list(book["goals"]),
            "appearance": book["appearance"],
        }
    data = {
        "meta": {
            "name": f"角色23杀（{n}人局，{w}狼）",
            "mode": "auto",
            "game_type": "werewolf",
            "rounds": MAX_ROUNDS,
            "vote_hint": "none",
            "werewolf_config": dict(cfg),
            "phase_lines": {
                "read": (f"欢迎来到角色23杀之夜。{n} 位玩家围坐一桌，其中藏着 {w} 名角色23"
                         f"{king_txt}（{god_txt}）。好人要找出所有角色23，角色23要活到人数占优。"),
                "public_chat": "天亮了。请大家公开讨论：昨晚发生了什么，谁最可疑。",
                "vote": "现在开始放逐投票：逐个提名，逐个表决，得票最高者出局。",
                "report": "对局结束，请每位玩家向主持人汇报你的结论。",
            },
        },
        "characters": characters,
        "clues": {},
        "endings": {
            "wolf_win": {
                "title": "角色23获胜",
                "text": ("活着的角色23已经不比好人少，村庄落入角色23之手。"
                         "好人没能找出所有角色23，夜幕再次降临。"),
            },
            "good_win": {
                "title": "好人获胜",
                "text": ("所有角色23都被找出来了，村庄恢复了平静。"
                         "天亮了，大家终于可以安心睡个好觉。"),
            },
        },
    }
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
