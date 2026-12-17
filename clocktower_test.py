"""血染钟楼 回归测试（mock，不联网）。

覆盖：
C1. 配置校验：合法 7/9/12；人数越界/非整数报错；分布表。
C2. 角色分配：唯一性/分布恒定/男爵在场村民-2 外来者+2/种子可复现。
C3. Grimoire：红鲱鱼/伪装牌/酒鬼假角色合法；无人时旗标 False。
C4. 首夜信息（真）：洗衣妇/图书管理员/调查员/厨师/共情者/占卜师。
C5. 中毒/酒鬼造假：六个信息角色中毒必假；酒鬼必假；占卜师中毒反转。
C6. 其他夜信息：掘墓人/守鸦人；共情者邻座死后找最近活人。
C7. 角色21杀人结算：正常杀/僧侣守护/士兵免疫/市长替死（50%）/杀爪牙。
C8. 胜负判定：角色21死好人胜；剩 2 活人坏人胜；市长 3 人规则。
C9. 白天集成（mock）：提名处决阈值/平票/幽灵票/管家/处女/杀手/圣徒。
C10. YAML 生成：script_check 0 error；身份；酒鬼拿假角色书。
C11. 夜晚集成（mock）：首夜信息发放/其他夜结算/猩红角色22继任/Imp 自杀换人/快照往返。
C12. resume_start：血染钟楼各阶段续跑起点。
C13. 目标规则：活到最后/找出角色21/杀手点名/处女。
C14. 整局（mock）：夜晚→公聊→私聊（跳过）→提名处决→汇报→结算。

跑法：python clocktower_test.py
"""
import asyncio
import random
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import clocktower
import memory_store
import script_check
import yaml
from main import new_game
from schema_def import (BallotDecision, CTGhostChoice, CTKillChoice,
                        CTNominateChoice, CTPairChoice, CTPickChoice,
                        CTPoisonChoice, CTSlayerChoice, ReportFindings,
                        ThoughtResult, VoteDecision)

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


# ---------- 固定角色表（测试用，不走随机分配） ----------
# 9 人标准局：5 村民 + 2 外来者 + 1 爪牙 + 1 角色21
ROSTER9 = ["washerwoman", "librarian", "investigator", "chef", "empath",
           "butler", "drunk", "poisoner", "imp"]
VIRGIN_ROSTER = ["virgin", "washerwoman", "librarian", "chef", "empath",
                 "butler", "drunk", "poisoner", "imp"]
SLAYER_ROSTER = ["slayer", "washerwoman", "librarian", "chef", "empath",
                 "butler", "drunk", "poisoner", "imp"]
SAINT_ROSTER = ["washerwoman", "librarian", "investigator", "chef", "empath",
                "saint", "drunk", "poisoner", "imp"]
MONK_ROSTER = ["monk", "soldier", "mayor", "washerwoman", "chef",
               "butler", "drunk", "poisoner", "imp"]
SCARLET_ROSTER = ["washerwoman", "librarian", "investigator", "chef", "empath",
                  "butler", "drunk", "scarlet_woman", "imp"]


def _roles9():
    return {r: r for r in ROSTER9}


def _grimoire9():
    return {"demon": "imp", "red_herring": "chef",
            "recluse_evil": False, "spy_good": False,
            "drunk_role": "soldier",
            "bluffs": ["ravenkeeper", "mayor", "monk"]}


def _alive9():
    return list(ROSTER9)


class _StubRng:
    """可控随机：random() 固定值；choice 取首个；sample 取前 k 个。"""

    def __init__(self, rv=0.5):
        self._rv = rv

    def random(self):
        return self._rv

    def choice(self, seq):
        return seq[0]

    def sample(self, pop, k):
        return list(pop)[:k]

    def randint(self, a, b):
        return a


class _CTAgent:
    """mock agent：夜晚/白天按预设回答。"""

    def __init__(self, cid, poison=None, pick=None, pair=None, kill=None,
                 nominate=None, slayer=None, ghost=(False, False),
                 speak_text="我觉得他很可疑。", ballot=True, vote=None):
        self._cid = cid
        self._poison = poison
        self._pick = pick
        self._pair = pair
        self._kill = kill
        self._nominate = nominate
        self._slayer = slayer
        self._ghost = ghost
        self.lines_by_channel = {"public": [], "private": []}
        self._speak = speak_text
        self._ballot = ballot
        self._vote = vote

    async def speak(self, extra=None, channel="public"):
        return self._speak

    async def think(self):
        return ThoughtResult(thought="（想想）")

    async def answer(self, question):
        return "我不知道，你问别人吧。"

    async def decide_ct_poison(self, candidates):
        return CTPoisonChoice(target=self._poison or candidates[0]["id"],
                              reason="test")

    async def decide_ct_pick(self, candidates, skill):
        return CTPickChoice(target=self._pick or "", reason="test")

    async def decide_ct_pair(self, candidates):
        p = self._pair or (candidates[0]["id"], candidates[1]["id"])
        return CTPairChoice(target1=p[0], target2=p[1], reason="test")

    async def decide_ct_kill(self, candidates):
        return CTKillChoice(target=self._kill or candidates[0]["id"],
                            reason="test")

    async def decide_ct_nominate(self, candidates):
        return CTNominateChoice(target=self._nominate or "", reason="test")

    async def decide_ct_slayer(self, candidates):
        return CTSlayerChoice(target=self._slayer or "", reason="test")

    async def decide_ct_ghost(self, nominee_name):
        u, y = self._ghost
        return CTGhostChoice(use_vote=u, vote_yes=y, reason="test")

    async def decide_ballot(self, nominee, nominator_name="",
                            nominator_reason="", tally_so_far="",
                            vote_weight=1, ballot_kind="killer"):
        return BallotDecision(vote=self._ballot, reason="test", fallback=False)

    async def decide_vote(self, candidates, ballot_kind="killer", revote=False):
        return VoteDecision(suspect=self._vote or candidates[0]["id"],
                            reason="test", confidence=3)

    async def report_findings(self, vote_summary="", want_method=False):
        return ReportFindings(suspects=[], key_points=[], text="汇报。",
                              fallback=False)


def _write_yaml(cfg, roster=None, seed=1):
    p = Path(tempfile.mktemp(prefix="ct_", suffix=".yaml"))
    p.write_text(clocktower.build_clocktower_yaml(cfg, roster=roster, seed=seed),
                 encoding="utf-8")
    return p


def fresh_game(roster=None, seed=1, players=9):
    msgs = []
    p = _write_yaml({"players": players}, roster=roster, seed=seed)
    g = new_game(p, out=msgs.append)
    full = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get(
        "meta", {}).get("clocktower_config") or {}
    g.ws.ct_config = dict(full)
    g.ws.ct_demon = (full.get("grimoire") or {}).get("demon") or "imp"
    ap = autoplay.AutoPlay(g, rounds=3, delay=0, private_time_limit=0,
                           chat_rounds=1, ask_times=0)
    return g, msgs, ap


def _mock_all(g, **kw):
    """给全场换上 mock agent；kw 按角色 id 覆盖预设。"""
    mocks = {}
    for cid in list(g.ws.agents):
        mocks[cid] = _CTAgent(cid, **kw.get(cid, {}))
        g.agents[cid] = mocks[cid]
    return mocks


# ---------- C1：配置校验 ----------
cfg, errs = clocktower.validate_config({"players": 9})
check("C1a 合法 9 人，分布 5/2/1/1",
      not errs and (cfg["townsfolk"], cfg["outsiders"], cfg["minions"], cfg["demon"]) == (5, 2, 1, 1),
      str(errs))
cfg, errs = clocktower.validate_config({"players": 7})
check("C1b 合法 7 人，分布 5/0/1/1",
      not errs and (cfg["townsfolk"], cfg["outsiders"], cfg["minions"], cfg["demon"]) == (5, 0, 1, 1),
      str(errs))
cfg, errs = clocktower.validate_config({"players": 12})
check("C1c 合法 12 人，分布 7/2/2/1",
      not errs and (cfg["townsfolk"], cfg["outsiders"], cfg["minions"], cfg["demon"]) == (7, 2, 2, 1),
      str(errs))
_, errs = clocktower.validate_config({"players": 6})
check("C1d 6 人越界报错", any("7–12" in e for e in errs), str(errs))
_, errs = clocktower.validate_config({"players": 13})
check("C1e 13 人越界报错", any("7–12" in e for e in errs), str(errs))
_, errs = clocktower.validate_config({"players": "nine"})
check("C1f 非整数报错", any("数字" in e for e in errs), str(errs))
check("C1g 分布表 8 人 5/1/1/1",
      clocktower.distribution_for(8) == (5, 1, 1, 1))
check("C1h 分布表 10 人 7/0/2/1",
      clocktower.distribution_for(10) == (7, 0, 2, 1))
check("C1i 分布表 11 人 7/1/2/1",
      clocktower.distribution_for(11) == (7, 1, 2, 1))

# ---------- C2：角色分配 ----------
r9 = clocktower.draw_roster(9, random.Random(42))
check("C2a 9 人角色唯一且 1 角色21",
      len(r9) == 9 and len(set(r9)) == 9 and r9.count("imp") == 1, str(r9))
ok_dist = True
for seed in range(100):
    rr = clocktower.draw_roster(9, random.Random(seed))
    t = sum(1 for x in rr if x in clocktower.TOWNSFOLK)
    o = sum(1 for x in rr if x in clocktower.OUTSIDERS)
    m = sum(1 for x in rr if x in clocktower.MINIONS)
    if (t, o, m) not in ((5, 2, 1), (3, 4, 1)):
        ok_dist = False
        break
    if ("baron" in rr) != ((t, o, m) == (3, 4, 1)):
        ok_dist = False
        break
check("C2b 100 次 9 人分配恒为 5/2/1（男爵在场时 3/4/1）", ok_dist)
check("C2c 同种子两次分配相同",
      clocktower.draw_roster(9, random.Random(7)) == clocktower.draw_roster(9, random.Random(7)))


class _BaronRng:
    """强制男爵在场：爪牙抽男爵，村民抽前 3，外来者抽前 4。"""

    def sample(self, pop, k):
        if set(pop) == set(clocktower.MINIONS):
            return ["baron"]
        if set(pop) == set(clocktower.TOWNSFOLK):
            return list(pop)[:3]
        if set(pop) == set(clocktower.OUTSIDERS):
            return list(pop)[:4]
        return list(pop)[:k]

    def shuffle(self, x):
        pass


rb = clocktower.draw_roster(9, _BaronRng())
check("C2d 男爵在场：村民 3、外来者 4、爪牙 1",
      "baron" in rb
      and sum(1 for x in rb if x in clocktower.TOWNSFOLK) == 3
      and sum(1 for x in rb if x in clocktower.OUTSIDERS) == 4
      and sum(1 for x in rb if x in clocktower.MINIONS) == 1, str(rb))

# ---------- C3：Grimoire ----------
gr = clocktower.setup_grimoire(_roles9(), random.Random(11))
check("C3a 红鲱鱼是好人且不是占卜师",
      gr["red_herring"] in _roles9()
      and _roles9()[gr["red_herring"]] not in ("imp", "poisoner", "fortune_teller"),
      str(gr))
check("C3b 伪装牌 3 张村民、未入场、不含酒鬼假角色",
      len(gr["bluffs"]) == 3 and len(set(gr["bluffs"])) == 3
      and all(b in clocktower.TOWNSFOLK and b not in _roles9()
              and b != gr["drunk_role"] for b in gr["bluffs"]), str(gr))
check("C3c 酒鬼假角色是未入场的村民",
      gr["drunk_role"] in clocktower.TOWNSFOLK and gr["drunk_role"] not in _roles9(),
      str(gr))
check("C3d 无隐士/间谍时旗标 False",
      gr["recluse_evil"] is False and gr["spy_good"] is False, str(gr))

# ---------- C4：首夜信息（真） ----------
rng = random.Random(3)
info = clocktower.info_washerwoman(_roles9(), _grimoire9(), _alive9(), rng=rng)
check("C4a 洗衣妇：两人中有一人真是该角色",
      len(info["pair"]) == 2 and len(set(info["pair"])) == 2
      and any(_roles9()[p] == info["role"] for p in info["pair"])
      and info["fake"] is False, str(info))
info = clocktower.info_librarian(_roles9(), _grimoire9(), _alive9(), rng=rng)
check("C4b 图书管理员：两人中有一人真是外来者",
      len(info["pair"]) == 2
      and any(_roles9()[p] == info["role"] for p in info["pair"])
      and info["role"] in clocktower.OUTSIDERS and info["fake"] is False,
      str(info))
roles_no_out = {k: v for k, v in _roles9().items()
                if v not in clocktower.OUTSIDERS}
info = clocktower.info_librarian(roles_no_out, _grimoire9(),
                                 list(roles_no_out), rng=rng)
check("C4c 图书管理员：无外来者时直接说没有",
      info.get("none") is True and info["fake"] is False, str(info))
info = clocktower.info_investigator(_roles9(), _grimoire9(), _alive9(), rng=rng)
check("C4d 调查员：两人中有一人真是爪牙",
      any(_roles9()[p] == info["role"] for p in info["pair"])
      and info["role"] in clocktower.MINIONS and info["fake"] is False,
      str(info))
info = clocktower.info_chef(_roles9(), _grimoire9(), _alive9(), rng=rng)
check("C4e 厨师：相邻坏人对数是 1（毒药师+Imp 相邻）",
      info["count"] == 1 and info["fake"] is False, str(info))
info = clocktower.info_empath(_roles9(), _grimoire9(), _alive9(), "empath", rng=rng)
check("C4f 共情者：邻座坏人 0 个（厨师+管家都是好人）",
      info["count"] == 0 and info["fake"] is False, str(info))
info = clocktower.info_fortune_teller(_roles9(), _grimoire9(),
                                      pair=["imp", "chef"], rng=rng)
check("C4g 占卜师：测到角色21",
      info["demon"] is True and info["fake"] is False, str(info))
info = clocktower.info_fortune_teller(_roles9(), _grimoire9(),
                                      pair=["librarian", "empath"], rng=rng)
check("C4h 占卜师：两人里无角色21无红鲱鱼",
      info["demon"] is False and info["fake"] is False, str(info))
info = clocktower.info_fortune_teller(_roles9(), _grimoire9(),
                                      pair=["chef", "librarian"], rng=rng)
check("C4i 占卜师：测到红鲱鱼也显示有角色21",
      info["demon"] is True and info["fake"] is False, str(info))

# ---------- C5：中毒/酒鬼造假 ----------
rng = random.Random(5)
info = clocktower.info_washerwoman(_roles9(), _grimoire9(), _alive9(),
                                   poisoned=True, rng=rng)
check("C5a 洗衣妇中毒：假信息，两人里没人是该角色",
      info["fake"] is True
      and not any(_roles9()[p] == info["role"] for p in info["pair"]), str(info))
info = clocktower.info_librarian(roles_no_out, _grimoire9(),
                                 list(roles_no_out), poisoned=True, rng=rng)
check("C5b 图书管理员中毒且无外来者：谎称有外来者",
      info["fake"] is True and info.get("none") is not True
      and info["role"] in clocktower.OUTSIDERS, str(info))
info = clocktower.info_empath(_roles9(), _grimoire9(), _alive9(), "empath",
                              poisoned=True, rng=rng)
check("C5c 共情者中毒：假信息，数字不是真值 0",
      info["fake"] is True and info["count"] != 0, str(info))
info = clocktower.info_washerwoman(_roles9(), _grimoire9(), _alive9(),
                                   drunk=True, rng=rng)
check("C5d 酒鬼洗衣妇：假信息，声称的角色根本没入场",
      info["fake"] is True and info["role"] not in _roles9().values(), str(info))
info = clocktower.info_chef(_roles9(), _grimoire9(), _alive9(),
                            drunk=True, rng=rng)
check("C5e 酒鬼厨师：假信息（编造的数可能撞上真值，只断言 fake）",
      info["fake"] is True, str(info))
info = clocktower.info_fortune_teller(_roles9(), _grimoire9(),
                                      pair=["imp", "chef"], drunk=True, rng=rng)
check("C5f 酒鬼占卜师：假信息",
      info["fake"] is True, str(info))
info = clocktower.info_fortune_teller(_roles9(), _grimoire9(),
                                      pair=["imp", "chef"], poisoned=True, rng=rng)
check("C5g 占卜师中毒：结果反转（测到角色21却说没有）",
      info["fake"] is True and info["demon"] is False, str(info))

# ---------- C6：其他夜信息 ----------
info = clocktower.info_undertaker(_roles9(), _grimoire9(), "imp")
check("C6a 掘墓人：被处决者真实角色是 Imp",
      info["role"] == "imp" and info["fake"] is False, str(info))
info = clocktower.info_undertaker(_roles9(), _grimoire9(), "imp", poisoned=True)
check("C6b 掘墓人中毒：假角色，不是 Imp",
      info["fake"] is True and info["role"] != "imp", str(info))
info = clocktower.info_ravenkeeper(_roles9(), _grimoire9(), "washerwoman")
check("C6c 守鸦人：临死前看到洗衣妇",
      info["role"] == "washerwoman" and info["fake"] is False, str(info))
roles_e = {"imp": "imp", "washerwoman": "washerwoman", "empath": "empath",
           "poisoner": "poisoner", "chef": "chef"}
alive_e = list(roles_e)
info = clocktower.info_empath(roles_e, _grimoire9(), alive_e, "empath",
                              rng=random.Random(1))
check("C6d 共情者：邻座 1 坏（洗衣妇好、毒药师坏）",
      info["count"] == 1, str(info))
alive_e2 = [c for c in alive_e if c != "washerwoman"]
info = clocktower.info_empath(roles_e, _grimoire9(), alive_e2, "empath",
                              rng=random.Random(1))
check("C6e 共情者：左边邻座死后找最近活人（Imp），坏人变 2",
      info["count"] == 2, str(info))

# ---------- C7：角色21杀人结算 ----------
deaths, sub = clocktower.resolve_demon_kill("chef", None, _roles9(), _alive9(),
                                            random.Random(1))
check("C7a 正常杀：厨师死",
      deaths == ["chef"] and sub is None, str((deaths, sub)))
deaths, sub = clocktower.resolve_demon_kill("chef", "chef", _roles9(), _alive9(),
                                            random.Random(1))
check("C7b 僧侣守护：没人死",
      deaths == [] and sub is None, str((deaths, sub)))
roles_s = dict(_roles9())
roles_s["soldier"] = "soldier"
alive_s = _alive9() + ["soldier"]
deaths, sub = clocktower.resolve_demon_kill("soldier", None, roles_s, alive_s,
                                            random.Random(1))
check("C7c 士兵免疫：没人死",
      deaths == [] and sub is None, str((deaths, sub)))
roles_m = dict(_roles9())
roles_m["mayor"] = "mayor"
alive_m = _alive9() + ["mayor"]
deaths, sub = clocktower.resolve_demon_kill("mayor", None, roles_m, alive_m,
                                            _StubRng(rv=0.3))
check("C7d 市长替死（随机 <0.5）：替死者死，市长活着",
      len(deaths) == 1 and deaths[0] != "mayor" and deaths[0] in alive_m
      and sub == deaths[0], str((deaths, sub)))
deaths, sub = clocktower.resolve_demon_kill("mayor", None, roles_m, alive_m,
                                            _StubRng(rv=0.7))
check("C7e 市长替死（随机 >=0.5）：市长自己死",
      deaths == ["mayor"] and sub is None, str((deaths, sub)))
deaths, sub = clocktower.resolve_demon_kill("poisoner", None, _roles9(), _alive9(),
                                            random.Random(1))
check("C7f 杀爪牙：爪牙正常死",
      deaths == ["poisoner"] and sub is None, str((deaths, sub)))

# ---------- C8：胜负判定 ----------
ws = memory_store.WorldState()
ws.script_meta = {"game_type": "clocktower"}
ws.agents = {c: {"name": c} for c in _roles9()}
ws.ct_demon = "imp"
check("C8a 9 活人角色21活着：未分胜负", ws.clocktower_winner() is None)
ws.deaths = ["washerwoman", "librarian", "investigator", "chef", "empath",
             "butler", "drunk"]
check("C8b 只剩 2 活人：坏人胜", ws.clocktower_winner() == "evil")
ws.deaths = ["imp"]
check("C8c 角色21死了：好人胜", ws.clocktower_winner() == "good")
check("C8d 市长 3 人规则：3 活人+当天无人处决+市长活着 → 好人胜",
      clocktower.mayor_day_win(3, False, mayor_alive=True) is True)
check("C8e 市长 3 人规则：当天有人被处决 → 不触发",
      clocktower.mayor_day_win(3, True, mayor_alive=True) is False)
check("C8f 市长 3 人规则：市长死了 → 不触发",
      clocktower.mayor_day_win(3, False, mayor_alive=False) is False)
check("C8g 市长 3 人规则：4 活人 → 不触发",
      clocktower.mayor_day_win(4, False, mayor_alive=True) is False)

# ---------- C9：白天集成（mock） ----------
# C9a：全赞成 → 处决角色21 → 好人胜
g, msgs, ap = fresh_game(ROSTER9)
_mock_all(g, washerwoman=dict(nominate="imp"))
res = asyncio.run(ap._clocktower_nominations())
nom = g.ws.ct_nominations[0]
check("C9a 全赞成处决角色21：9 活人阈值 5，8 票赞成",
      res is True and nom["nominee"] == "imp" and nom["yes"] == 8
      and nom["threshold"] == 5 and nom["executed"] is True
      and "imp" in g.ws.deaths and g.ws.result.get("ending_key") == "good_win",
      str((res, nom, g.ws.result)))
# C9b：全反对 → 不处决
g, msgs, ap = fresh_game(ROSTER9)
_mock_all(g, washerwoman=dict(nominate="imp", ballot=False),
          librarian=dict(ballot=False), investigator=dict(ballot=False),
          chef=dict(ballot=False), empath=dict(ballot=False),
          butler=dict(ballot=False), drunk=dict(ballot=False),
          poisoner=dict(ballot=False), imp=dict(ballot=False))
res = asyncio.run(ap._clocktower_nominations())
check("C9b 全反对：不处决，好人没赢",
      res is False and len(g.ws.ct_nominations) == 1
      and g.ws.ct_nominations[0]["executed"] is False
      and "imp" not in g.ws.deaths, str(g.ws.ct_nominations))
# C9c：活人票差一票，幽灵票顶上 → 处决
g, msgs, ap = fresh_game(ROSTER9)
g.ws.deaths = ["chef"]
_mock_all(g, washerwoman=dict(nominate="imp", ballot=True),
          librarian=dict(ballot=True), investigator=dict(ballot=True),
          empath=dict(ballot=True),
          butler=dict(ballot=False), drunk=dict(ballot=False),
          poisoner=dict(ballot=False),
          chef=dict(ghost=(True, True)))
res = asyncio.run(ap._clocktower_nominations())
nom = g.ws.ct_nominations[0]
check("C9c 幽灵票：活人 4 票差 1 票，死人用票顶到 5 票 → 处决",
      res is True and nom["yes"] == 5 and nom["executed"] is True
      and nom["ghost_votes"] == {"chef": True}
      and g.ws.ct_ghost_used == ["chef"], str(nom))
# C9c2：幽灵票已用过 → 不再问
g, msgs, ap = fresh_game(ROSTER9)
g.ws.deaths = ["chef"]
g.ws.ct_ghost_used = ["chef"]
_mock_all(g, washerwoman=dict(nominate="imp", ballot=True),
          librarian=dict(ballot=True), investigator=dict(ballot=True),
          empath=dict(ballot=True),
          butler=dict(ballot=False), drunk=dict(ballot=False),
          poisoner=dict(ballot=False),
          chef=dict(ghost=(True, True)))
res = asyncio.run(ap._clocktower_nominations())
check("C9c2 幽灵票已用过：不再问，4 票不够 → 不处决",
      res is False and g.ws.ct_nominations[0]["yes"] == 4
      and g.ws.ct_nominations[0]["ghost_votes"] == {}, str(g.ws.ct_nominations))
# C9d：管家主人没投赞成 → 管家赞成票不算
g, msgs, ap = fresh_game(ROSTER9)
g.ws.ct_nights = [{"round": 1, "butler_master": "chef"}]
_mock_all(g, washerwoman=dict(nominate="imp", ballot=True),
          librarian=dict(ballot=True), investigator=dict(ballot=True),
          empath=dict(ballot=True), butler=dict(ballot=True),
          chef=dict(ballot=False), drunk=dict(ballot=False),
          poisoner=dict(ballot=False))
res = asyncio.run(ap._clocktower_nominations())
nom = g.ws.ct_nominations[0]
check("C9d 管家：主人厨师投反对，管家赞成票不算 → 4 票不处决",
      res is False and nom["ballots"]["butler"] is False
      and nom["yes"] == 4, str(nom))
# C9d2：管家中毒 → 投票不算（主人投赞成也没用）
g, msgs, ap = fresh_game(ROSTER9)
g.ws.ct_nights = [{"round": 1, "butler_master": "washerwoman"}]
g.ws.ct_poisoned_today = "butler"
_mock_all(g, washerwoman=dict(nominate="imp", ballot=True),
          librarian=dict(ballot=True), investigator=dict(ballot=True),
          empath=dict(ballot=True), butler=dict(ballot=True),
          chef=dict(ballot=False), drunk=dict(ballot=False),
          poisoner=dict(ballot=False))
res = asyncio.run(ap._clocktower_nominations())
nom = g.ws.ct_nominations[0]
check("C9d2 管家中毒：赞成票不算 → 4 票不处决",
      res is False and nom["ballots"]["butler"] is False
      and nom["yes"] == 4, str(nom))
# C9e：村民提名处女 → 提名者被立即处决
g, msgs, ap = fresh_game(VIRGIN_ROSTER)
_mock_all(g, virgin=dict(nominate=""),
          washerwoman=dict(nominate="virgin"))
res = asyncio.run(ap._clocktower_nominations())
check("C9e 处女触发：村民提名处女，提名者被处决",
      res is False and g.ws.ct_virgin_triggered is True
      and g.ws.ct_virgin_record["nominator"] == "washerwoman"
      and "washerwoman" in g.ws.deaths and "virgin" not in g.ws.deaths
      and g.ws.ct_executed_today is True, str(g.ws.ct_virgin_record))
# C9f：爪牙提名处女 → 不触发
g, msgs, ap = fresh_game(VIRGIN_ROSTER)
_mock_all(g, poisoner=dict(nominate="virgin"),
          washerwoman=dict(ballot=False), librarian=dict(ballot=False),
          chef=dict(ballot=False), empath=dict(ballot=False),
          butler=dict(ballot=False), drunk=dict(ballot=False),
          virgin=dict(ballot=False), imp=dict(ballot=False))
res = asyncio.run(ap._clocktower_nominations())
check("C9f 处女：爪牙提名不触发，提名者活着",
      res is False and g.ws.ct_virgin_triggered is False
      and "poisoner" not in g.ws.deaths, str(g.ws.ct_virgin_record))
# C9g：杀手点中角色21 / 点错
g, msgs, ap = fresh_game(SLAYER_ROSTER)
_mock_all(g, slayer=dict(slayer="imp"))
res = asyncio.run(ap._clocktower_slayer())
check("C9g 杀手点中角色21：角色21死，好人胜",
      res is True and g.ws.ct_slayer_used is True
      and g.ws.ct_slayer_pick["hit"] is True
      and "imp" in g.ws.deaths
      and g.ws.result.get("ending_key") == "good_win",
      str(g.ws.ct_slayer_pick))
g, msgs, ap = fresh_game(SLAYER_ROSTER)
_mock_all(g, slayer=dict(slayer="chef"))
res = asyncio.run(ap._clocktower_slayer())
check("C9g2 杀手点错：没人死，机会用掉",
      res is False and g.ws.ct_slayer_used is True
      and g.ws.ct_slayer_pick["hit"] is False
      and "chef" not in g.ws.deaths, str(g.ws.ct_slayer_pick))
# C9h：圣徒被处决 → 坏人立即胜
g, msgs, ap = fresh_game(SAINT_ROSTER)
_mock_all(g, washerwoman=dict(nominate="saint"))
res = asyncio.run(ap._clocktower_nominations())
check("C9h 圣徒被处决：坏人立即获胜",
      res is True and "saint" in g.ws.deaths
      and g.ws.result.get("ending_key") == "evil_win",
      str(g.ws.result))

# ---------- C10：YAML 生成 ----------
for n, roster in ((9, ROSTER9), (7, None), (12, None)):
    p = _write_yaml({"players": n}, roster=roster, seed=2)
    issues = script_check.check_file(p)
    check(f"C10a {n} 人 YAML 校验 0 error",
          not [i for i in issues if i.level == "error"], str(issues))
    g = new_game(p)
    check(f"C10b {n} 人角色数", len(g.ws.agents) == n, str(len(g.ws.agents)))
    check(f"C10c {n} 人 game_type=clocktower",
          g.ws.script_meta.get("game_type") == "clocktower",
          str(g.ws.script_meta))
    check(f"C10d {n} 人 vote_hint=none",
          (g.ws.script_meta or {}).get("vote_hint") == "none")
p = _write_yaml({"players": 9}, roster=ROSTER9, seed=2)
g = new_game(p)
check("C10e 角色21 identity ai_killer",
      g.ws.agents["imp"].get("identity") == "ai_killer")
check("C10f 爪牙 identity ai_killer",
      g.ws.agents["poisoner"].get("identity") == "ai_killer")
check("C10g 其余 civilian",
      all(g.ws.agents[c].get("identity") == "civilian"
          for c in g.ws.agents if c not in ("imp", "poisoner")))
gr = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get(
    "meta", {}).get("clocktower_config", {}).get("grimoire") or {}
fake = gr.get("drunk_role")
check("C10h 酒鬼拿假角色书：名字是假角色，秘密里没有“酒鬼”",
      g.ws.agents["drunk"]["name"] == clocktower.ROLE_NAMES[fake]
      and "酒鬼" not in (g.ws.agents["drunk"].get("secret") or ""),
      str((fake, g.ws.agents["drunk"]["name"])))
check("C10i 轮次上限 10",
      (g.ws.script_meta or {}).get("rounds") == 10,
      str(g.ws.script_meta.get("rounds")))

# ---------- C11：夜晚集成（mock） ----------
# C11a：首夜信息发放
g, msgs, ap = fresh_game(ROSTER9)
_mock_all(g, poisoner=dict(poison="chef"))
over = asyncio.run(ap._clocktower_night(first_night=True))
night = g.ws.ct_nights[0]
info_roles = {i["role"] for i in night["info"]}
chef_info = next(i for i in night["info"] if i["role"] == "chef")
priv = g.ws.agent_private_memory.get("washerwoman") or []
check("C11a 首夜：毒药师毒厨师，5 个信息角色都拿到信息，角色21不杀人",
      over is False and night["poison_target"] == "chef"
      and night["deaths"] == []
      and info_roles == {"washerwoman", "librarian", "investigator", "chef", "empath"}
      and g.ws.ct_poisoned_tonight == "chef"
      and any("说书人私下告诉你" in m.get("content", "") for m in priv),
      str(night))
check("C11a2 首夜：中毒的厨师拿到的是假信息",
      chef_info["fake"] is True, str(chef_info))
# C11b：其他夜僧侣守护 / 杀中 / 市长替死
g, msgs, ap = fresh_game(MONK_ROSTER)
_mock_all(g, poisoner=dict(poison="washerwoman"),
          monk=dict(pick="soldier"), imp=dict(kill="soldier"))
over = asyncio.run(ap._clocktower_night(first_night=False))
night = g.ws.ct_nights[0]
check("C11b 僧侣守护士兵：角色21刀士兵被挡住，平安夜",
      over is False and night["kill_target"] == "soldier"
      and night["monk_target"] == "soldier" and night["deaths"] == [],
      str(night))
g, msgs, ap = fresh_game(MONK_ROSTER)
_mock_all(g, poisoner=dict(poison="washerwoman"),
          monk=dict(pick=""), imp=dict(kill="chef"))
over = asyncio.run(ap._clocktower_night(first_night=False))
night = g.ws.ct_nights[0]
check("C11b2 无守护：角色21杀中厨师",
      over is False and night["deaths"] == ["chef"], str(night))
g, msgs, ap = fresh_game(MONK_ROSTER)
_mock_all(g, poisoner=dict(poison="washerwoman"),
          monk=dict(pick=""), imp=dict(kill="mayor"))
over = asyncio.run(ap._clocktower_night(first_night=False))
night = g.ws.ct_nights[0]
check("C11b3 市长被刀：恰好死 1 人（市长自己或替死者）",
      len(night["deaths"]) == 1
      and (night["deaths"] == ["mayor"]
           or night["substituted"] == night["deaths"][0]), str(night))
# C11c：猩红角色22继任
g, msgs, ap = fresh_game(SCARLET_ROSTER)
asyncio.run(ap._ct_execute("imp", "vote"))
check("C11c 角色21被处决且活人 >=5：猩红角色22继任成新角色21",
      g.ws.ct_demon == "scarlet_woman"
      and g.ws.ct_roles().get("scarlet_woman") == "imp", str(g.ws.ct_demon))
g, msgs, ap = fresh_game(SCARLET_ROSTER)
g.ws.deaths = ["washerwoman", "librarian", "investigator", "chef", "empath"]
asyncio.run(ap._ct_execute("imp", "vote"))
check("C11c2 角色21被处决但活人 <5：无人继任",
      g.ws.ct_demon == "imp", str(g.ws.ct_demon))
# C11d：Imp 自杀换人
g, msgs, ap = fresh_game(ROSTER9)
_mock_all(g, imp=dict(kill="imp"))
over = asyncio.run(ap._clocktower_night(first_night=False))
check("C11d Imp 自杀：旧角色21死，唯一爪牙毒药师成新角色21",
      "imp" in g.ws.deaths and g.ws.ct_demon == "poisoner"
      and g.ws.ct_roles().get("poisoner") == "imp", str(g.ws.ct_demon))
# C11e：快照往返不丢血染钟楼状态
g, msgs, ap = fresh_game(ROSTER9)
_mock_all(g, poisoner=dict(poison="chef"))
asyncio.run(ap._clocktower_night(first_night=True))
ws2 = memory_store.WorldState.from_dict(g.ws.to_dict())
check("C11e 快照往返：ct_config/ct_nights/ct_demon/中毒状态都在",
      ws2.ct_config.get("roles") == g.ws.ct_config.get("roles")
      and ws2.ct_nights == g.ws.ct_nights
      and ws2.ct_demon == g.ws.ct_demon
      and ws2.ct_poisoned_tonight == "chef", str(ws2.ct_demon))

# ---------- C12：resume_start ----------
ws = memory_store.WorldState()
ws.script_meta = {"game_type": "clocktower"}
ws.round = 1
for phase, expected in (("read", (1, "night")),
                        ("night", (1, "public_chat")),
                        ("public_chat", (1, "private_chat")),
                        ("private_chat", (1, "nominate")),
                        ("nominate", (2, "night"))):
    ws.phase = phase
    got = autoplay.AutoPlay.resume_start(ws, 10)
    check(f"C12 {phase} -> {expected}", got == expected, str(got))
ws.round = 10
ws.phase = "nominate"
check("C12 末轮 nominate -> report",
      autoplay.AutoPlay.resume_start(ws, 10) == (10, "report"))

# ---------- C13：目标规则 ----------
g, msgs, ap = fresh_game(ROSTER9)
g.ws.ct_nominations = [{"round": 1, "nominator": "washerwoman", "nominee": "imp",
                        "yes": 8, "threshold": 5, "executed": True,
                        "ballots": {"washerwoman": True}, "ghost_votes": {}}]
g.ws.result = {"ending_key": "good_win", "caught": True}
check("C13a 活到最后：活着达成",
      ap._clocktower_goal_verdict("washerwoman", "活到最后", set(), ["imp"], "good_win")[0] is True)
g.ws.deaths = ["chef"]
check("C13a2 活到最后：死了未达成",
      ap._clocktower_goal_verdict("chef", "活到最后", set(), ["imp"], "good_win")[0] is False)
check("C13b 找出角色21：提名过角色21且好人胜 → 达成",
      ap._clocktower_goal_verdict("washerwoman", "找出角色21", set(), ["imp"], "good_win")[0] is True)
check("C13b2 找出角色21：好人没赢 → 未达成",
      ap._clocktower_goal_verdict("washerwoman", "找出角色21", set(), ["imp"], "evil_win")[0] is False)
g.ws.ct_slayer_pick = {"round": 1, "target": "imp", "hit": True}
check("C13c 杀手点名：点中角色21达成",
      ap._clocktower_goal_verdict("slayer", "公开点名角色21", set(), ["imp"], "good_win")[0] is True)
g.ws.ct_slayer_pick = {"round": 1, "target": "chef", "hit": False}
check("C13c2 杀手点名：没点中未达成",
      ap._clocktower_goal_verdict("slayer", "公开点名角色21", set(), ["imp"], "good_win")[0] is False)
g.ws.ct_slayer_pick = None
check("C13c3 杀手点名：从未点名留给模型",
      ap._clocktower_goal_verdict("slayer", "公开点名角色21", set(), ["imp"], "good_win") is None)
g, msgs, ap = fresh_game(VIRGIN_ROSTER)
g.ws.ct_virgin_triggered = True
check("C13d 处女：触发过达成",
      ap._clocktower_goal_verdict("virgin", "处女被提名", set(), ["imp"], "good_win")[0] is True)
g.ws.ct_virgin_triggered = False
check("C13d2 处女：从未触发留给模型",
      ap._clocktower_goal_verdict("virgin", "处女被提名", set(), ["imp"], "good_win") is None)

# ---------- C14：整局（mock） ----------
g, msgs, ap = fresh_game(ROSTER9)
for c in g.ws.agents.values():
    c["goals"] = []  # 目标复盘走真模型调用；mock 局清空目标，跳过这一步
_mock_all(g, washerwoman=dict(nominate="imp"))
result = asyncio.run(ap._run_clocktower())
check("C14a 整局跑到好人胜（第 1 轮处决角色21）",
      result.get("ending_key") == "good_win", str(result.get("ending_key")))
check("C14b 终局 phase=end", g.ws.phase == "end", g.ws.phase)
check("C14c 汇报阶段跑了", len(g.ws.reports or []) > 0, str(len(g.ws.reports or [])))
check("C14d 只有 1 个夜晚记录（第 1 夜后即分胜负）",
      len(g.ws.ct_nights) == 1, str(len(g.ws.ct_nights)))

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
