"""角色23杀 回归测试（mock，不联网）。

覆盖：
W1. 配置校验：合法 9/3/1/1/1；狼数 >= 一半报错；平民 0 报错；总人数越界报错。
W2. YAML 生成：script_check 0 error；角色数 = N；狼 identity ai_killer、其余 civilian；
    vote_hint=none、game_type=werewolf。
W3. 夜晚结算纯函数：刀+救抵消；刀中；毒杀；毒与刀同目标去重。
W4. 胜负判定纯函数：狼归零好人胜；狼>=好人狼胜；否则未分胜负。
W5. WorldState：alive_ids / werewolf_winner / werewolf_result；快照往返不丢夜晚状态。
W6. _night（mock agent）：W6a 多数刀口+角色22救+毒+预言家验；W6b 猎人夜死开枪；
    W6c 单狼不商量直接定刀。
W7. 存活过滤：死者不提名、不表决（_vote）。
W8. 目标规则：活到最后/隐藏/找出角色23/猎人开枪。
W9. _exile_top：有票放逐、0 票无人出局。
W10. 平票重投：角色23杀只看第 1 名处（n_override=1）；不传时 n=狼数不触发。
W12. 夜晚走 Game.agent 懒创建：agents 字典为空时狼商量/刀/验/救仍发生（回归 592c5899 第 1 夜）。
W13. 末轮票据：夜里结束的对局，结算 counts 与复盘 find 目标读清票前存下的票。
W16c4/c5、W16a6、W17a5：recap 行角色名去重（骑士名字即“骑士”，不写“骑士（骑士）”；
狼王名字是“角色231号”，保留“角色231号（狼王）”标签）。

跑法：python werewolf_test.py
"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import memory_store
import script_check
import werewolf
from main import Game, new_game
from schema_def import (BallotDecision, NightCheckChoice, NightHunterChoice,
                        NightKillChoice, NightWitchChoice, NightGuardChoice,
                        NightKnightChoice, NightWolfKingChoice, ReportFindings,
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


CFG9 = {"players": 9, "wolves": 3, "seer": 1, "witch": 1, "hunter": 1}
CFG6 = {"players": 6, "wolves": 1, "seer": 0, "witch": 0, "hunter": 0}


def _write_yaml(cfg):
    p = Path(tempfile.mktemp(prefix="wolf_", suffix=".yaml"))
    p.write_text(werewolf.build_werewolf_yaml(cfg), encoding="utf-8")
    return p


def fresh_game(cfg=CFG9):
    msgs = []
    g = new_game(_write_yaml(cfg), out=msgs.append)
    cfg_norm, _ = werewolf.validate_config(cfg)
    cfg_norm["roles"] = {cid: role for cid, role, _ in werewolf.role_roster(cfg_norm)}
    g.ws.wolf_config = cfg_norm
    ap = autoplay.AutoPlay(g, rounds=3, delay=0)
    return g, msgs, ap


class _WolfAgent:
    """mock agent：夜晚/投票按预设回答。"""

    def __init__(self, cid, kill=None, check=None, witch=(False, ""),
                 hunter=None, guard=None, knight=None, king=None,
                 speak_text="刀他。", vote=None, ballot=True):
        self._cid = cid
        self._kill = kill
        self._check = check
        self._witch = witch
        self._hunter = hunter
        self._guard = guard
        self._knight = knight
        self._king = king
        self.calls = {"guard": 0, "knight": 0, "king": 0}
        # Game.save() 会读它（W19b 快照往返用 mock 局）
        self.lines_by_channel = {"public": [], "private": []}
        self._speak = speak_text
        self._vote = vote
        self._ballot = ballot

    async def speak(self, extra=None, channel="public"):
        return self._speak

    async def decide_night_kill(self, candidates):
        return NightKillChoice(target=self._kill or candidates[0]["id"], reason="test")

    async def decide_night_check(self, candidates):
        return NightCheckChoice(target=self._check or candidates[0]["id"], reason="test")

    async def decide_night_witch(self, kill_target_name, can_save, can_poison,
                                 candidates):
        save, poison = self._witch
        return NightWitchChoice(save=save, poison_target=poison or "", reason="test")

    async def decide_hunter_shot(self, candidates):
        return NightHunterChoice(target=self._hunter or candidates[0]["id"],
                                 reason="test")

    async def decide_night_guard(self, candidates, last_target=None):
        self.calls["guard"] += 1
        g = self._guard
        if isinstance(g, list):
            t = g.pop(0) if g else ""
        else:
            t = g
        return NightGuardChoice(target=t or "", reason="test")

    async def decide_knight_challenge(self, candidates):
        self.calls["knight"] += 1
        return NightKnightChoice(target=self._knight or "", reason="test")

    async def decide_wolf_king_shot(self, candidates):
        self.calls["king"] += 1
        return NightWolfKingChoice(target=self._king or candidates[0]["id"],
                                   reason="test")

    async def decide_vote(self, candidates, ballot_kind="killer", revote=False):
        return VoteDecision(suspect=self._vote or candidates[0]["id"],
                            reason="test", confidence=3)

    async def decide_ballot(self, nominee, nominator_name="",
                            nominator_reason="", tally_so_far="",
                            vote_weight=1, ballot_kind="killer"):
        return BallotDecision(vote=self._ballot, reason="test", fallback=False)

    async def answer(self, question):
        return "我不知道，你问别人吧。"

    async def think(self):
        return ThoughtResult(thought="（想想）")

    async def report_findings(self, vote_summary=""):
        return ReportFindings(suspects=[], key_points=[], text="汇报。",
                              fallback=False)


def _mock_all(g, **kw):
    """给全场换上 mock agent；kw 按角色 id 覆盖预设（如 wolf_1=dict(kill='x')）。
    注意 g.agents 是懒加载的（Game.agent 才建），必须按 g.ws.agents 的键装 mock。
    返回 {cid: mock}，供调用计数类断言用。"""
    mocks = {}
    for cid in list(g.ws.agents):
        mocks[cid] = _WolfAgent(cid, **kw.get(cid, {}))
        g.agents[cid] = mocks[cid]
    return mocks


# ---------- W1：配置校验 ----------
cfg, errs = werewolf.validate_config(CFG9)
check("W1a 合法 9/3/1/1/1", not errs and cfg["villagers"] == 3, str(errs))
_, errs = werewolf.validate_config({"players": 9, "wolves": 5, "seer": 1, "witch": 1, "hunter": 1})
check("W1b 狼 >= 一半报错", any("少于总人数一半" in e for e in errs), str(errs))
_, errs = werewolf.validate_config({"players": 6, "wolves": 3, "seer": 1, "witch": 1, "hunter": 1})
check("W1c 平民 0 报错", any("平民至少 1 个" in e for e in errs), str(errs))
_, errs = werewolf.validate_config({"players": 5, "wolves": 1})
check("W1d 总人数 5 越界报错", any("总人数超出范围" in e for e in errs), str(errs))
_, errs = werewolf.validate_config({"players": 6, "wolves": 1, "seer": 2})
check("W1e 神职只能 0/1", any("只能是 0" in e for e in errs), str(errs))

# ---------- W2：YAML 生成 ----------
for cfgx, n in ((CFG9, 9), (CFG6, 6)):
    p = _write_yaml(cfgx)
    issues = script_check.check_file(p)
    check(f"W2a {n}人 YAML 校验 0 error",
          not [i for i in issues if i.level == "error"], str(issues))
    g = new_game(p)
    check(f"W2b {n}人角色数", len(g.ws.agents) == n, str(len(g.ws.agents)))
    check(f"W2c {n}人 game_type", g.ws.is_werewolf(), str(g.ws.script_meta))
    check(f"W2d {n}人 vote_hint=none",
          (g.ws.script_meta or {}).get("vote_hint") == "none")
    wolves = g.ws.killer_ids()
    check(f"W2e {n}人狼数", len(wolves) == cfgx["wolves"], str(wolves))
    check(f"W2f {n}人非狼 civilian",
          all((g.ws.agents[c].get("identity")) == "civilian"
              for c in g.ws.agents if c not in wolves))

# ---------- W3：夜晚结算 ----------
check("W3a 刀+救抵消", werewolf.resolve_night_deaths("a", True, None) == [])
check("W3b 刀中", werewolf.resolve_night_deaths("a", False, None) == ["a"])
check("W3c 毒杀", werewolf.resolve_night_deaths(None, False, "b") == ["b"])
check("W3d 毒与刀同目标去重",
      werewolf.resolve_night_deaths("a", False, "a") == ["a"])
check("W3e 刀救+毒两个人",
      werewolf.resolve_night_deaths("a", True, "b") == ["b"])

# ---------- W4：胜负判定 ----------
check("W4a 狼归零好人胜", werewolf.werewolf_winner(0, 5) == "good")
check("W4b 狼=好人狼胜", werewolf.werewolf_winner(2, 2) == "wolves")
check("W4c 狼<好人未分胜负", werewolf.werewolf_winner(1, 5) is None)
check("W4d 狼>好人狼胜", werewolf.werewolf_winner(3, 2) == "wolves")

# ---------- W5：WorldState + 快照往返 ----------
g, msgs, ap = fresh_game()
check("W5a alive_ids 初始全活", len(g.ws.alive_ids()) == 9)
g.ws.deaths = ["villager_1", "wolf_3"]
check("W5b alive_ids 扣死者", g.ws.alive_ids() == [
    c for c in g.ws.agents if c not in ("villager_1", "wolf_3")])
check("W5c winner 未分胜负", g.ws.werewolf_winner() is None)
g.ws.deaths = ["wolf_1", "wolf_2", "wolf_3"]
check("W5d winner 狼归零", g.ws.werewolf_winner() == "good")
r = g.ws.werewolf_result("good")
check("W5e result ending_key", r["ending_key"] == "good_win")
check("W5f result caught", r["caught"] is True)
check("W5g result killers", r["killers"] == ["wolf_1", "wolf_2", "wolf_3"])
g.ws.deaths = ["villager_1"]
g.ws.wolf_nights = [{"round": 1, "kill_target": "villager_1", "saved": False,
                     "poison_target": None, "checked": "wolf_1",
                     "check_is_wolf": True, "hunter_shot": False,
                     "hunter_target": None, "deaths": ["villager_1"]}]
g.ws.witch_save_used = True
tmp = Path(tempfile.mktemp(prefix="wolf_save_", suffix=".json"))
g.save(str(tmp))
g2 = Game.load(tmp)
check("W5h 快照 wolf_nights", g2.ws.wolf_nights == g.ws.wolf_nights,
      str(g2.ws.wolf_nights))
check("W5i 快照 witch_save_used", g2.ws.witch_save_used is True)
check("W5j 快照 wolf_config roles",
      (g2.ws.wolf_config.get("roles") or {}).get("wolf_1") == "wolf")
check("W5k 快照 deaths", g2.ws.deaths == ["villager_1"])

# ---------- W6a：夜晚：多数刀口 + 角色22救 + 毒 + 预言家验 ----------
g, msgs, ap = fresh_game()
_mock_all(g, wolf_1=dict(kill="villager_1", speak_text="刀平民1号，他最能带队。"),
          wolf_2=dict(kill="villager_1", speak_text="同意，刀平民1号。"),
          wolf_3=dict(kill="villager_2", speak_text="我想刀平民2号。"),
          seer=dict(check="wolf_1"),
          witch=dict(witch=(True, "villager_2")))
over = asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W6a1 多数刀口 villager_1", night["kill_target"] == "villager_1",
      str(night))
check("W6a2 角色22救了刀口", night["saved"] is True)
check("W6a3 角色22毒 villager_2", night["poison_target"] == "villager_2")
check("W6a4 死亡只有 villager_2", night["deaths"] == ["villager_2"],
      str(night["deaths"]))
check("W6a5 预言家验 wolf_1 是狼", night["checked"] == "wolf_1"
      and night["check_is_wolf"] is True)
seer_mem = g.ws.agent_private_memory.get("seer", [])
check("W6a6 验人结果只进预言家私有记忆",
      any("他是角色23" in (m.get("content") or "") for m in seer_mem), str(seer_mem))
check("W6a7 验人结果不在公聊",
      not any("他是角色23" in (h.get("content") or "")
              for h in g.ws.global_chat_history))
check("W6a8 两瓶药都用了",
      g.ws.witch_save_used is True and g.ws.witch_poison_used is True)
check("W6a9 夜里未分胜负", over is False)
check("W6a10 狼商量进了狼队私有记忆",
      any("刀平民1号" in (m.get("content") or "")
          for m in g.ws.agent_private_memory.get("wolf_2", [])))

# ---------- W6b：猎人夜死开枪 ----------
g, msgs, ap = fresh_game()
_mock_all(g, wolf_1=dict(kill="hunter"), wolf_2=dict(kill="hunter"),
          wolf_3=dict(kill="hunter"), seer=dict(check="villager_1"),
          witch=dict(witch=(False, "")), hunter=dict(hunter="wolf_1"))
over = asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W6b1 猎人被刀", "hunter" in night["deaths"], str(night["deaths"]))
check("W6b2 猎人开枪带走 wolf_1", night["hunter_shot"] is True
      and night["hunter_target"] == "wolf_1")
check("W6b3 死亡含猎人+狼", set(night["deaths"]) == {"hunter", "wolf_1"})
check("W6b4 夜里未分胜负", over is False)

# ---------- W6c：单狼不商量直接定刀 ----------
g, msgs, ap = fresh_game(CFG6)
_mock_all(g, wolf_1=dict(kill="villager_1"))
over = asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W6c1 单狼刀口", night["kill_target"] == "villager_1", str(night))
check("W6c2 单狼死亡 1 人", night["deaths"] == ["villager_1"])
check("W6c3 夜里未分胜负", over is False)

# ---------- W7：存活过滤（投票） ----------
g, msgs, ap = fresh_game()
_mock_all(g, **{cid: dict(vote="wolf_1", ballot=True) for cid in g.ws.agents})
g.ws.deaths = ["villager_1"]
asyncio.run(ap._vote())
check("W7a 死者没提名", "villager_1" not in (g.ws.votes or {}),
      str(g.ws.votes))
check("W7b 死者没表决",
      "villager_1" not in (g.ws.ballots.get("wolf_1") or {}),
      str(g.ws.ballots))
check("W7c 提名只有 wolf_1", g.ws.nominees == ["wolf_1"], str(g.ws.nominees))
check("W7d wolf_1 得 7 票赞成",
      g.ws.ballot_counts().get("wolf_1") == 7, str(g.ws.ballot_counts()))

# ---------- W8：目标规则 ----------
g, msgs, ap = fresh_game()
g.ws.deaths = ["villager_2", "wolf_3"]
g.ws.wolf_nights = [{"round": 1, "kill_target": "villager_2", "saved": False,
                     "poison_target": None, "checked": None,
                     "check_is_wolf": None, "hunter_shot": False,
                     "hunter_target": None, "deaths": ["villager_2"]}]
done, _ = ap._werewolf_goal_verdict("villager_1", "活到最后", set(), g.ws.killer_ids(), "good_win")
check("W8a 活着的活到最后达成", done is True)
done, _ = ap._werewolf_goal_verdict("villager_2", "活到最后", set(), g.ws.killer_ids(), "good_win")
check("W8b 死了的活到最后未达成", done is False)
done, _ = ap._werewolf_goal_verdict("wolf_1", "不要被人发现你是角色23", set(), g.ws.killer_ids(), "good_win")
check("W8c 活狼隐藏达成", done is True)
done, _ = ap._werewolf_goal_verdict("wolf_3", "不要被人发现你是角色23", set(), g.ws.killer_ids(), "good_win")
check("W8d 死狼隐藏未达成", done is False)
done, _ = ap._werewolf_goal_verdict("villager_1", "找出所有角色23", {"wolf_1"}, g.ws.killer_ids(), "good_win")
check("W8e 投中狼+好人胜找出达成", done is True)
done, _ = ap._werewolf_goal_verdict("villager_1", "找出所有角色23", {"wolf_1"}, g.ws.killer_ids(), "wolf_win")
check("W8f 狼胜时找出未达成", done is False)
done, _ = ap._werewolf_goal_verdict("villager_1", "找出所有角色23", {"villager_3"}, g.ws.killer_ids(), "good_win")
check("W8g 没投中狼找出未达成", done is False)
done, rs = ap._werewolf_goal_verdict("hunter", "如果死了，开枪带走一名角色23", set(), g.ws.killer_ids(), "good_win")
check("W8h 猎人活着开枪未触发", done is False, rs)
g.ws.wolf_nights = [{"round": 1, "kill_target": "hunter", "saved": False,
                     "poison_target": None, "checked": None,
                     "check_is_wolf": None, "hunter_shot": True,
                     "hunter_target": "wolf_1", "deaths": ["hunter", "wolf_1"]}]
g.ws.deaths = ["hunter", "wolf_1"]
done, _ = ap._werewolf_goal_verdict("hunter", "如果死了，开枪带走一名角色23", set(), g.ws.killer_ids(), "good_win")
check("W8i 猎人带走狼达成", done is True)
g.ws.wolf_nights[-1]["hunter_target"] = "villager_1"
done, _ = ap._werewolf_goal_verdict("hunter", "如果死了，开枪带走一名角色23", set(), g.ws.killer_ids(), "good_win")
check("W8j 猎人带走好人未达成", done is False)
check("W8k 角色22用药目标走模型",
      ap._werewolf_goal_verdict("witch", "合理使用解药和毒药，帮助好人获胜",
                                set(), g.ws.killer_ids(), "good_win") is None)

# ---------- W9：_exile_top ----------
g, msgs, ap = fresh_game()
g.ws.ballots = {"wolf_1": {"seer": True, "witch": True},
                "wolf_2": {"seer": False}}
g.ws.nominees = ["wolf_1", "wolf_2"]
ex = ap._exile_top()
check("W9a 有票放逐 wolf_1", ex == "wolf_1" and "wolf_1" in g.ws.deaths
      and g.ws.wolf_exiled == ["wolf_1"], str(ex))
g2, _, ap2 = fresh_game()
g2.ws.ballots = {"wolf_1": {"seer": False, "witch": False}}
g2.ws.nominees = ["wolf_1"]
check("W9b 全 0 票无人出局", ap2._exile_top() is None
      and g2.ws.deaths == [])

# ---------- W10：平票重投只看第 1 名 ----------
g, msgs, ap = fresh_game()
_mock_all(g, **{cid: dict(vote="wolf_1") for cid in g.ws.agents})
g.ws.ballots = {"wolf_1": {"wolf_1": True, "wolf_2": True},
                "wolf_2": {"seer": True, "witch": True}}
g.ws.nominees = ["wolf_1", "wolf_2"]
asyncio.run(ap._tie_revote("killer", ["wolf_1", "wolf_2", "wolf_3"],
                           n_override=1))
check("W10a n=1 时第 1 名平票触发重投",
      (g.ws.tie_revote.get("killer") or {}).get("resolved_by") == "revote",
      str(g.ws.tie_revote))
g2, _, ap2 = fresh_game()
_mock_all(g2, **{cid: dict(vote="wolf_1") for cid in g2.ws.agents})
g2.ws.ballots = {"wolf_1": {"wolf_1": True, "wolf_2": True},
                 "wolf_2": {"seer": True, "witch": True}}
g2.ws.nominees = ["wolf_1", "wolf_2"]
asyncio.run(ap2._tie_revote("killer", ["wolf_1", "wolf_2", "wolf_3"]))
check("W10b n=狼数时不触发（第 3 名处无平票）",
      "killer" not in (g2.ws.tie_revote or {}), str(g2.ws.tie_revote))

# ---------- W11：整局（mock）：wolf_config 缺 roles 时从剧本 meta 兜底 ----------
# 模拟建房旧路径：Room 收到的 cfg 没有 roles；_run_werewolf 必须从
# script_meta 里补上，否则预言家/角色22/猎人全认不出来（夜里 checked 全空）。
g, msgs, ap = fresh_game()
g.ws.wolf_config = {k: v for k, v in g.ws.wolf_config.items() if k != "roles"}
_mock_all(g)  # 默认 mock：刀/投都选候选第 1 个
result = asyncio.run(ap._run_werewolf())
check("W11a 整局跑到结局", result.get("ending_key") in ("wolf_win", "good_win"),
      str(result.get("ending_key")))
check("W11b 每轮都有夜晚记录", len(g.ws.wolf_nights) == 3,
      str(len(g.ws.wolf_nights)))
# mock 狼每夜刀候选第 1 个非角色23：第 1 夜就刀了预言家，所以第 2 夜起验人为空是正确的；
# 关键是第 1 夜验了 wolf_1（roles 兜底生效），且第 3 夜猎人被刀后开枪带走了 wolf_1。
check("W11c 预言家验人发生了（roles 兜底生效）",
      g.ws.wolf_nights[0].get("checked") == "wolf_1"
      and g.ws.wolf_nights[0].get("check_is_wolf") is True,
      str(g.ws.wolf_nights))
check("W11f 猎人夜死开枪带走狼",
      g.ws.wolf_nights[2].get("hunter_shot") is True
      and g.ws.wolf_nights[2].get("hunter_target") == "wolf_1",
      str(g.ws.wolf_nights))
check("W11d 汇报阶段跑了", len(g.ws.reports or []) > 0,
      str(len(g.ws.reports or [])))
check("W11e 终局 phase=end", g.ws.phase == "end", g.ws.phase)

# ---------- W12：夜晚必须走 Game.agent 懒创建（回归 592c5899 第 1 夜） ----------
# 592c5899 的第 1 夜：Game.agents 还是空 dict（公聊还没建 agent），
# _night 若用 agents.get(cid) 会全取到 None——狼不商量、刀口走 fallback、
# 预言家不验、角色22不动。必须用 Game.agent(cid) 懒创建。
g, msgs, ap = fresh_game()
mocks = {cid: _WolfAgent(cid, kill="villager_1", check="wolf_1",
                         witch=(True, "")) for cid in g.ws.agents}
g.agent = lambda cid: mocks[cid]  # 只经 agent() 取，agents 字典保持空
g.agents.clear()
assert g.agents == {}, "W12 前置：agents 字典必须为空"
over = asyncio.run(ap._night())
n0 = g.ws.wolf_nights[0]
check("W12a 空 agents 字典时狼仍商量（私有记忆非空）",
      len(g.ws.agent_private_memory.get("wolf_1", [])) > 0,
      str(g.ws.agent_private_memory.get("wolf_1")))
check("W12b 空 agents 字典时刀口是 mock 选的 villager_1（不是 fallback）",
      n0.get("kill_target") == "villager_1", str(n0))
check("W12c 空 agents 字典时预言家验了 wolf_1",
      n0.get("checked") == "wolf_1" and n0.get("check_is_wolf") is True,
      str(n0))
check("W12d 空 agents 字典时角色22救了刀口（无人死亡）",
      n0.get("saved") is True and n0.get("deaths") == [], str(n0))

# ---------- W13：末轮票据（夜里结束的对局，结算与复盘不丢票） ----------
# 592c5899 夜里结束：末轮票已在轮间清掉，结果 counts 为空、预言家/平民的
# “找出角色23”全被判成“指认了无人”。清票前存下的末轮票据要被结算与复盘用上。
g, msgs, ap = fresh_game()
g.ws.ballots = {}
g.ws.last_vote_ballots = {"wolf_2": {"villager_1": True, "seer": True,
                                     "wolf_1": False},
                          "villager_2": {"wolf_3": True}}
g.ws.last_vote_votes = {"seer": "wolf_2", "villager_1": "wolf_2"}
g.ws.vote_weights = {}
res = g.ws.werewolf_result("good")
check("W13a 结算 counts 用末轮票据（本轮票已清）",
      res.get("counts") == {"wolf_2": 2, "villager_2": 1},
      str(res.get("counts")))
# 平民 1 号末轮赞成放逐 wolf_2（真狼）且好人胜 → “找出角色23”应判达成
done, reason = ap._rule_goal_verdict(
    "villager_1", "找出角色23并投票放逐他们", {}, ["wolf_1", "wolf_2", "wolf_3"],
    "good_win")
check("W13b 复盘 find 目标读末轮票据（投中狼+好人胜=达成）",
      done is True, str((done, reason)))
# 没投中狼的平民仍判未达成（不是一律放水）
done2, _ = ap._rule_goal_verdict(
    "villager_2", "找出角色23并投票放逐他们", {}, ["wolf_1", "wolf_2", "wolf_3"],
    "good_win")
check("W13c 没投中狼仍判未达成", done2 is False, str(done2))
# 有本轮票时优先用本轮票（不被末轮票据覆盖）
g.ws.ballots = {"wolf_1": {"villager_1": True}}
done3, _ = ap._rule_goal_verdict(
    "villager_1", "找出角色23并投票放逐他们", {}, ["wolf_1", "wolf_2", "wolf_3"],
    "good_win")
check("W13d 有本轮票时优先本轮票", done3 is True, str(done3))


# ---------- W14：守卫（含奶穿与连守禁令） ----------
CFG_GUARD = {"players": 9, "wolves": 3, "seer": 1, "witch": 1, "hunter": 1,
             "guard": 1}
check("W14a1 刀+守抵消",
      werewolf.resolve_night_deaths("a", False, None, "a") == [])
check("W14a2 刀+救抵消",
      werewolf.resolve_night_deaths("a", True, None, None) == [])
check("W14a3 守+救同目标奶穿致死",
      werewolf.resolve_night_deaths("a", True, None, "a") == ["a"])
check("W14a4 守错人不挡刀",
      werewolf.resolve_night_deaths("a", False, None, "b") == ["a"])
check("W14a5 守不住毒药",
      werewolf.resolve_night_deaths("a", False, "b", "a") == ["b"])
check("W14a6 无守卫时旧行为不变",
      werewolf.resolve_night_deaths("a", False, None) == ["a"])
# 夜里：守卫挡刀
g, msgs, ap = fresh_game(CFG_GUARD)
_mock_all(g, wolf_1=dict(kill="villager_1"), wolf_2=dict(kill="villager_1"),
          wolf_3=dict(kill="villager_1"), seer=dict(check="wolf_1"),
          witch=dict(witch=(False, "")), guard=dict(guard="villager_1"))
over = asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W14b1 守卫挡刀无人死", night["deaths"] == [], str(night))
check("W14b2 夜记录 guard_target",
      night.get("guard_target") == "villager_1", str(night))
check("W14b3 last_guard_target 已记",
      g.ws.last_guard_target == "villager_1")
check("W14b4 守住刀口夜里未分胜负", over is False)
# 夜里：奶穿（守+救同目标 → 死）
g, msgs, ap = fresh_game(CFG_GUARD)
_mock_all(g, wolf_1=dict(kill="villager_1"), wolf_2=dict(kill="villager_1"),
          wolf_3=dict(kill="villager_1"), seer=dict(check="wolf_1"),
          witch=dict(witch=(True, "")), guard=dict(guard="villager_1"))
asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W14c1 奶穿：守+救同目标照样死",
      night["deaths"] == ["villager_1"], str(night))
check("W14c2 奶穿时 saved 仍记 True", night["saved"] is True)
# 连守禁令：上夜守过的人，模型再选他也无效
g, msgs, ap = fresh_game(CFG_GUARD)
g.ws.last_guard_target = "villager_1"
_mock_all(g, wolf_1=dict(kill="villager_1"), wolf_2=dict(kill="villager_1"),
          wolf_3=dict(kill="villager_1"), seer=dict(check="wolf_1"),
          witch=dict(witch=(False, "")), guard=dict(guard="villager_1"))
asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W14d1 连守禁令：守上夜目标无效",
      night.get("guard_target") is None, str(night))
check("W14d2 连守禁令：刀口无人挡，照样死",
      night["deaths"] == ["villager_1"], str(night))

# ---------- W15：白痴翻牌留场 + 失投票权 ----------
CFG_IDIOT = {"players": 9, "wolves": 3, "seer": 1, "witch": 1, "hunter": 1,
             "idiot": 1}
g, msgs, ap = fresh_game(CFG_IDIOT)
g.ws.ballots = {"idiot": {"seer": True, "witch": True, "wolf_1": True},
                "wolf_1": {"seer": False}}
g.ws.nominees = ["idiot", "wolf_1"]
ex = ap._exile_top()
check("W15a1 白痴首次被投出翻牌免死", ex is None)
check("W15a2 白痴翻牌已记", g.ws.idiot_revealed is True)
check("W15a3 白痴不在 deaths 里", "idiot" not in g.ws.deaths)
check("W15a4 白痴不在放逐名单里", g.ws.wolf_exiled == [])
check("W15a5 白痴失去投票权", "idiot" in (g.ws.disqualified or []))
# 翻牌后：白痴不提名、不表决
_mock_all(g, **{cid: dict(vote="idiot", ballot=True) for cid in g.ws.agents})
asyncio.run(ap._vote())
check("W15b1 翻牌后白痴不提名", "idiot" not in (g.ws.votes or {}),
      str(g.ws.votes))
check("W15b2 翻牌后白痴不表决",
      "idiot" not in (g.ws.ballots.get("idiot") or {}), str(g.ws.ballots))
check("W15b3 其余人照常投出白痴 8 票",
      g.ws.ballot_counts().get("idiot") == 8, str(g.ws.ballot_counts()))
# 再被投出：翻牌已用过，正常出局
g.ws.ballots = {"idiot": {"seer": True, "witch": True, "wolf_1": True}}
g.ws.nominees = ["idiot"]
ex = ap._exile_top()
check("W15c1 翻过牌再被投出正常出局", ex == "idiot" and "idiot" in g.ws.deaths,
      str(ex))

# ---------- W16：骑士决斗 ----------
CFG_KNIGHT = {"players": 9, "wolves": 3, "seer": 1, "witch": 1, "hunter": 1,
              "knight": 1}
g, msgs, ap = fresh_game(CFG_KNIGHT)
_mock_all(g, knight=dict(knight="wolf_2"))
decided = asyncio.run(ap._knight_duel())
check("W16a1 骑士决斗角色23：狼死", "wolf_2" in g.ws.deaths)
check("W16a2 骑士决斗角色23：骑士活着", "knight" not in g.ws.deaths)
check("W16a3 骑士决斗用掉一次", g.ws.knight_used is True)
check("W16a4 决斗记录 killed=wolf",
      (g.ws.knight_duel or {}).get("killed") == "wolf", str(g.ws.knight_duel))
check("W16a5 决斗角色23未分胜负", decided is False)
_texts = [m.get("text", "") for m in msgs]
check("W16a6 决斗行文不重复角色名",
      not any("骑士（骑士）" in t for t in _texts)
      and any("⚔️ 骑士决斗角色232号" in t for t in _texts), str(_texts))
g, msgs, ap = fresh_game(CFG_KNIGHT)
_mock_all(g, knight=dict(knight="villager_1"))
decided = asyncio.run(ap._knight_duel())
check("W16b1 骑士决斗好人：自己死", "knight" in g.ws.deaths)
check("W16b2 骑士决斗好人：对方活着", "villager_1" not in g.ws.deaths)
check("W16b3 决斗记录 killed=knight",
      (g.ws.knight_duel or {}).get("killed") == "knight", str(g.ws.knight_duel))
check("W16b4 决斗好人未分胜负", decided is False)
g, msgs, ap = fresh_game(CFG_KNIGHT)
_mock_all(g, knight=dict(knight=""))
decided = asyncio.run(ap._knight_duel())
check("W16c1 骑士跳过：无人死", g.ws.deaths == [])
check("W16c2 骑士跳过不消耗机会", g.ws.knight_used is False)
check("W16c3 骑士跳过未分胜负", decided is False)
_texts = [m.get("text", "") for m in msgs]
check("W16c4 骑士跳过不重复角色名",
      not any("骑士（骑士）" in t for t in _texts), str(_texts))
check("W16c5 骑士跳过行文",
      any("⚔️ 骑士没有发起决斗。" in t for t in _texts), str(_texts))
# 决斗最后的狼 → 好人胜
g, msgs, ap = fresh_game(CFG_KNIGHT)
g.ws.deaths = ["wolf_2", "wolf_3", "seer", "witch"]
_mock_all(g, knight=dict(knight="wolf_1"))
decided = asyncio.run(ap._knight_duel())
check("W16d1 决斗最后的狼：狼死", "wolf_1" in g.ws.deaths)
check("W16d2 决斗最后的狼：分出胜负", decided is True)
check("W16d3 决斗最后的狼：好人胜",
      (g.ws.result or {}).get("ending_key") == "good_win", str(g.ws.result))
# 骑士目标规则：决斗杀死狼达成，决斗好人未达成
g, msgs, ap = fresh_game(CFG_KNIGHT)
g.ws.knight_duel = {"round": 1, "target": "wolf_2", "killed": "wolf",
                    "knight_died": False}
done, _ = ap._werewolf_goal_verdict("knight", "白天决斗一次，杀死一名角色23",
                                    set(), g.ws.killer_ids(), "good_win")
check("W16e1 决斗杀死狼目标达成", done is True)
g.ws.knight_duel = {"round": 1, "target": "villager_1", "killed": "knight",
                    "knight_died": True}
done, _ = ap._werewolf_goal_verdict("knight", "白天决斗一次，杀死一名角色23",
                                    set(), g.ws.killer_ids(), "good_win")
check("W16e2 决斗好人目标未达成", done is False)

# ---------- W17：狼王开枪 ----------
CFG_KING = {"players": 9, "wolves": 3, "seer": 1, "witch": 1, "hunter": 1,
            "wolf_king": 1}
# 投票放逐狼王（场上还有别的狼）→ 开枪
g, msgs, ap = fresh_game(CFG_KING)
mocks = _mock_all(g, wolf_1=dict(king="seer"))
g.ws.ballots = {"wolf_1": {"seer": True, "witch": True, "wolf_2": True},
                "wolf_2": {"seer": False}}
g.ws.nominees = ["wolf_1", "wolf_2"]
ex = ap._exile_top()
check("W17a1 狼王被投票放逐", ex == "wolf_1")
asyncio.run(ap._apply_exile(ex))
check("W17a2 狼王开枪带走预言家", "seer" in g.ws.deaths, str(g.ws.deaths))
check("W17a3 狼王开枪已记",
      (g.ws.wolf_king_shot or {}).get("target") == "seer",
      str(g.ws.wolf_king_shot))
check("W17a4 狼王开枪只调一次", mocks["wolf_1"].calls["king"] == 1)
_texts = [m.get("text", "") for m in msgs]
check("W17a5 狼王开枪保留角色标签",
      any("🔫 角色231号（狼王）临死前开枪" in t for t in _texts), str(_texts))
# 狼王被毒死 → 不开枪
g, msgs, ap = fresh_game(CFG_KING)
mocks = _mock_all(g, wolf_1=dict(kill="villager_1", king="seer"),
                  wolf_2=dict(kill="villager_1"),
                  wolf_3=dict(kill="villager_1"),
                  seer=dict(check="villager_2"),
                  witch=dict(witch=(False, "wolf_1")))
asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W17b1 狼王被毒死", "wolf_1" in night["deaths"], str(night))
check("W17b2 毒死狼王不开枪", g.ws.wolf_king_shot is None)
check("W17b3 毒死狼王没调开枪", mocks["wolf_1"].calls["king"] == 0)
# 狼王是最后存活的狼 → 放逐也不开枪
g, msgs, ap = fresh_game(CFG_KING)
mocks = _mock_all(g, wolf_1=dict(king="seer"))
g.ws.deaths = ["wolf_2", "wolf_3"]
g.ws.ballots = {"wolf_1": {"seer": True, "witch": True}}
g.ws.nominees = ["wolf_1"]
ex = ap._exile_top()
check("W17c1 最后的狼王被放逐", ex == "wolf_1")
asyncio.run(ap._apply_exile(ex))
check("W17c2 最后的狼王不开枪", g.ws.wolf_king_shot is None)
check("W17c3 最后的狼王没调开枪", mocks["wolf_1"].calls["king"] == 0)
check("W17c4 最后的狼王放逐后预言家活着", "seer" not in g.ws.deaths)
# 猎人开枪带走狼王 → 不开枪
g, msgs, ap = fresh_game(CFG_KING)
mocks = _mock_all(g, wolf_1=dict(kill="hunter", king="seer"),
                  wolf_2=dict(kill="hunter"),
                  wolf_3=dict(kill="hunter"),
                  seer=dict(check="villager_1"),
                  witch=dict(witch=(False, "")),
                  hunter=dict(hunter="wolf_1"))
asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W17d1 猎人夜死开枪带走狼王",
      night.get("hunter_target") == "wolf_1", str(night))
check("W17d2 猎人带走狼王不开枪", g.ws.wolf_king_shot is None)
check("W17d3 猎人带走狼王没调开枪", mocks["wolf_1"].calls["king"] == 0)

# ---------- W18：新配置校验 ----------
cfg, errs = werewolf.validate_config(
    {"players": 12, "wolves": 4, "seer": 1, "witch": 1, "hunter": 1,
     "guard": 1, "idiot": 1, "knight": 1, "wolf_king": 1})
check("W18a 12 人全神职合法", not errs and cfg["villagers"] == 2, str(errs))
check("W18a2 12 人全神职角色表 12 人",
      len(werewolf.role_roster(cfg)) == 12)
_, errs = werewolf.validate_config({"players": 9, "wolves": 3, "guard": 2})
check("W18b1 guard=2 报错", any("只能是 0" in e for e in errs), str(errs))
_, errs = werewolf.validate_config({"players": 9, "wolves": 3, "knight": -1})
check("W18b2 knight=-1 报错", any("只能是 0" in e for e in errs), str(errs))
_, errs = werewolf.validate_config({"players": 9, "wolves": 3, "wolf_king": 2})
check("W18b3 wolf_king=2 报错", any("只能是 0" in e for e in errs), str(errs))
cfg, errs = werewolf.validate_config(
    {"players": 6, "wolves": 1, "seer": 1, "witch": 0, "hunter": 0,
     "wolf_king": 1})
check("W18c 1 狼 + 狼王合法", not errs and cfg["villagers"] == 4, str(errs))
cfg, errs = werewolf.validate_config(CFG9)
check("W18d1 旧配置新开关默认全 0",
      not errs and cfg["guard"] == 0 and cfg["idiot"] == 0
      and cfg["knight"] == 0 and cfg["wolf_king"] == 0, str(errs))
check("W18d2 旧配置角色表无新角色",
      all(r not in ("guard", "idiot", "knight")
          for _, r, _ in werewolf.role_roster(cfg)))
_, errs = werewolf.validate_config(
    {"players": 9, "wolves": 3, "seer": 1, "witch": 1, "hunter": 1,
     "guard": 1, "idiot": 1, "knight": 1})
check("W18e 9 人 6 神职平民 0 报错", any("平民至少 1 个" in e for e in errs),
      str(errs))

# ---------- W19：夜结算综合 + 快照 ----------
CFG12 = {"players": 12, "wolves": 4, "seer": 1, "witch": 1, "hunter": 1,
         "guard": 1, "idiot": 1, "knight": 1, "wolf_king": 1}
g, msgs, ap = fresh_game(CFG12)
_mock_all(g, wolf_1=dict(kill="villager_1"), wolf_2=dict(kill="villager_1"),
          wolf_3=dict(kill="villager_1"), wolf_4=dict(kill="villager_1"),
          seer=dict(check="wolf_1"),
          witch=dict(witch=(True, "wolf_2")),
          guard=dict(guard="villager_1"))
asyncio.run(ap._night())
night = g.ws.wolf_nights[-1]
check("W19a1 奶穿+毒：死亡为刀口与毒口",
      night["deaths"] == ["villager_1", "wolf_2"], str(night))
check("W19a2 奶穿夜 guard_target 已记",
      night.get("guard_target") == "villager_1", str(night))
check("W19a3 奶穿夜 saved 已记", night["saved"] is True)
# 快照往返：新字段不丢
g.ws.guard_target = "villager_2"
g.ws.last_guard_target = "villager_1"
g.ws.idiot_revealed = True
g.ws.knight_used = True
g.ws.knight_duel = {"round": 2, "target": "wolf_2", "killed": "wolf",
                    "knight_died": False}
g.ws.wolf_king_shot = {"round": 3, "target": "seer"}
tmp = Path(tempfile.mktemp(prefix="wolf_save2_", suffix=".json"))
g.save(str(tmp))
g2 = Game.load(tmp)
check("W19b1 快照 guard_target", g2.ws.guard_target == "villager_2")
check("W19b2 快照 last_guard_target", g2.ws.last_guard_target == "villager_1")
check("W19b3 快照 idiot_revealed", g2.ws.idiot_revealed is True)
check("W19b4 快照 knight_used/knight_duel",
      g2.ws.knight_used is True
      and g2.ws.knight_duel == {"round": 2, "target": "wolf_2",
                                "killed": "wolf", "knight_died": False})
check("W19b5 快照 wolf_king_shot",
      g2.ws.wolf_king_shot == {"round": 3, "target": "seer"})
# 连守禁令跨夜：第一夜守住，第二夜再守同一人无效，刀口落地
g, msgs, ap = fresh_game(CFG_GUARD)
_mock_all(g, wolf_1=dict(kill="villager_1"), wolf_2=dict(kill="villager_1"),
          wolf_3=dict(kill="villager_1"), seer=dict(check="wolf_1"),
          witch=dict(witch=(False, "")), guard=dict(guard="villager_1"))
asyncio.run(ap._night())
n1 = g.ws.wolf_nights[-1]
asyncio.run(ap._night())
n2 = g.ws.wolf_nights[-1]
check("W19c1 第一夜守住刀口", n1["deaths"] == [], str(n1))
check("W19c2 第二夜连守无效", n2.get("guard_target") is None, str(n2))
check("W19c3 第二夜刀口落地", n2["deaths"] == ["villager_1"], str(n2))


print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
