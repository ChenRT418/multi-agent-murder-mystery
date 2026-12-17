"""公开决策（持有人 agent 自主决定）回归测试（假模型，不联网）。

覆盖：
- vis=public 必公开，不经过 agent 决策；
- internal/sealed 永不公开，不经过 agent 决策；
- agent 说公开 -> 公开、说藏 -> 不公开；
- 决策调用失败 -> 默认藏着（fail-closed），不抛错；
- 决策调用失败重试一次（P12）：第一次失败重试成功按重试结果办且计数仍为 1，
  两次都失败才藏着、计数 1、理由仍含“决策不可用”；硬规则不受重试影响；
- 批量并行：多条线索一次决策完，调用次数与线索数一致；
- 同一条线索只决策一次（缓存）；
- 决策提示词不含任何剧本专有词；
- 决策记录 kind="publish"，只进监督记录，不进公开对话；
- publish_ratio 参数已彻底移除（AutoPlay / run_autoplay 均无此参数）。
- 新提示词五档行为（P11）：中性物品/能洗清嫌疑/仅“可能引来注意”-> 公开；
  直接暴露作案行为/秘密身份 -> 藏；用“按提示词办事”的模拟决策验证，
  提示词改回旧版时对照用例变红。
"""
import asyncio
import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import llm
from main import new_game
from schema_def import PublishDecision

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


BASE = Path(__file__).parent
FORBIDDEN = ("太极", "真鸩", "珍珠草", "艾司唑仑", "消防楼梯", "水管", "正下方")


def _pick(ws):
    pub = inter = priv = None
    for cid, c in ws.clues.items():
        if c.get("internal") or c.get("sealed"):
            inter = inter or cid
        elif ws.vis_of(cid) == "public":
            pub = pub or cid
        else:
            priv = priv or cid
    return pub, inter, priv


# ---------- 决策打桩：可控的 publish / hold / 抛错 ----------
_calls = []
_captured = []
_mode = {"kind": "publish"}  # publish | hold | error


async def _fake_decide(sys_p, user_text, **_kw):
    _calls.append(1)
    _captured.append((sys_p, user_text))
    if _mode["kind"] == "error":
        raise RuntimeError("测试用决策失败")
    return PublishDecision(publish=_mode["kind"] == "publish",
                           reason="测试理由：公开对我有利" if _mode["kind"] == "publish"
                           else "测试理由：会暴露我的秘密")


_orig_decide = llm.do_publish_decision
llm.do_publish_decision = _fake_decide


def _fresh():
    msgs = []
    game = new_game(BASE / "sample_auto.yaml", out=msgs.append)
    ap = autoplay.AutoPlay(game, rounds=1, delay=0)
    return game, ap, msgs


async def _run_all():
    # P0：publish_ratio 已彻底移除
    sig = inspect.signature(autoplay.AutoPlay.__init__)
    check("P0a AutoPlay 无 publish_ratio 参数", "publish_ratio" not in sig.parameters)
    sig2 = inspect.signature(autoplay.run_autoplay)
    check("P0b run_autoplay 无 publish_ratio 参数", "publish_ratio" not in sig2.parameters)

    # P1：vis=public 必公开，不经过 agent
    game, ap, msgs = _fresh()
    pub, inter, priv = _pick(game.ws)
    assert pub and priv, (pub, inter, priv)
    if not inter:
        # 样本剧本没有内部卡：注入一张内部卡做夹具
        inter = "c_test_internal"
        game.ws.clues[inter] = {"name": "测试内部卡", "internal": True,
                                "desc": "阵营/身份卡", "text": "阵营/身份卡"}
    _calls.clear()
    r = await ap._decide_one(game.ws.agents and ap.actors[0], pub)
    check("P1a public vis 必公开", r is True)
    check("P1b public vis 不经过 agent 决策", len(_calls) == 0, len(_calls))

    # P2：internal 永不公开，不经过 agent
    _calls.clear()
    r = await ap._decide_one(ap.actors[0], inter)
    check("P2a internal 永不公开", r is False)
    check("P2b internal 不经过 agent 决策", len(_calls) == 0, len(_calls))

    # P3：agent 说公开 -> 公开；P4：说藏 -> 不公开
    _mode["kind"] = "publish"
    _calls.clear()
    r = await ap._decide_one(ap.actors[0], priv)
    check("P3 agent 说公开则公开", r is True)
    check("P3b 决策恰好调用一次", len(_calls) == 1, len(_calls))
    _mode["kind"] = "hold"
    game2, ap2, msgs2 = _fresh()
    _calls.clear()
    r = await ap2._decide_one(ap2.actors[0], priv)
    check("P4 agent 说藏则不公开", r is False)

    # P5：决策失败 -> 默认藏着，不抛错
    _mode["kind"] = "error"
    game3, ap3, msgs3 = _fresh()
    r = await ap3._decide_one(ap3.actors[0], priv)
    check("P5 决策失败默认藏着", r is False)

    # P12：决策失败重试一次（publish_unavailable 报修：第一次失败要记一次
    # 并重试，不能直接按藏着算；只重试一次，两次都失败才 fail-closed）
    orig_fake12 = llm.do_publish_decision
    seq12 = {"n": 0}

    async def _flaky_publish(sys_p, _text, **_kw):
        seq12["n"] += 1
        _calls.append(1)
        if seq12["n"] == 1:
            raise RuntimeError("测试用第一次决策失败")
        return PublishDecision(publish=True, reason="重试后：公开有利")

    game9, ap9, msgs9 = _fresh()
    _calls.clear()
    llm.do_publish_decision = _flaky_publish
    r = await ap9._decide_one(ap9.actors[0], priv)
    check("P12a 第一次失败重试成功则公开", r is True)
    check("P12b 重试只调一次（共 2 次）", len(_calls) == 2, len(_calls))
    check("P12c 重试成功仍记一次 publish_unavailable",
          ap9._mistake_stats["publish_unavailable"] == 1, ap9._mistake_stats)
    recs9 = [m for m in msgs9 if m.get("kind") == "publish"]
    check("P12d 重试成功理由原样记录（不改写模型正文）",
          bool(recs9) and (recs9[-1].get("data") or {}).get("reason") == "重试后：公开有利",
          recs9)
    # P12e/f：第一次失败、重试成功说藏 -> 藏着，计数仍为 1
    seq12b = {"n": 0}

    async def _flaky_hold(sys_p, _text, **_kw):
        seq12b["n"] += 1
        _calls.append(1)
        if seq12b["n"] == 1:
            raise RuntimeError("测试用第一次决策失败")
        return PublishDecision(publish=False, reason="重试后：藏着有利")

    game10, ap10, msgs10 = _fresh()
    _calls.clear()
    llm.do_publish_decision = _flaky_hold
    r = await ap10._decide_one(ap10.actors[0], priv)
    check("P12e 第一次失败重试成功说藏则藏着", r is False)
    check("P12f 重试成功说藏仍记一次",
          ap10._mistake_stats["publish_unavailable"] == 1, ap10._mistake_stats)
    # P12g-i：两次都失败 -> 藏着、计数恰好 1、理由仍含“决策不可用”
    async def _always_fail(sys_p, _text, **_kw):
        _calls.append(1)
        raise RuntimeError("测试用持续决策失败")

    game11, ap11, msgs11 = _fresh()
    _calls.clear()
    llm.do_publish_decision = _always_fail
    r = await ap11._decide_one(ap11.actors[0], priv)
    check("P12g 两次都失败仍默认藏着", r is False)
    check("P12h 两次都失败只调 2 次（不再重试）", len(_calls) == 2, len(_calls))
    check("P12i 两次都失败计数恰好 1",
          ap11._mistake_stats["publish_unavailable"] == 1, ap11._mistake_stats)
    recs11 = [m for m in msgs11 if m.get("kind") == "publish"]
    check("P12j 两次都失败理由仍含“决策不可用”",
          bool(recs11) and "决策不可用" in ((recs11[-1].get("data") or {}).get("reason") or ""),
          recs11)
    llm.do_publish_decision = orig_fake12
    # P12k-m：硬规则不受重试影响——决策全失败时 public 仍必公开、
    # internal 仍永不公开，且都不经过 agent。注意 inter 若是 P1 注入的
    # 测试内部卡，只存在于第一个 game 的 ws 里，这里给 game11 也注入一张。
    if inter not in game11.ws.clues:
        game11.ws.clues[inter] = {"name": "测试内部卡", "internal": True,
                                  "desc": "阵营/身份卡", "text": "阵营/身份卡"}
    _mode["kind"] = "error"
    _calls.clear()
    r = await ap11._decide_one(ap11.actors[0], pub)
    check("P12k 决策全失败时 public 仍必公开", r is True)
    r = await ap11._decide_one(ap11.actors[0], inter)
    check("P12l 决策全失败时 internal 仍永不公开", r is False)
    check("P12m 硬规则不经过 agent（无调用）", len(_calls) == 0, len(_calls))
    _mode["kind"] = "publish"

    # P6：批量并行——3 条私密线索，2 公开 1 藏
    _mode["kind"] = "publish"
    game4, ap4, msgs4 = _fresh()
    _, _, _ = _pick(game4.ws)
    privs = [cid for cid, c in game4.ws.clues.items()
             if ws_pub(game4, cid) is False][:3]
    assert len(privs) == 3, privs
    for c in privs:
        game4.ws.give_clue(c, ap4.actors[0])
    # 让第 3 条的决策返回 hold：按调用顺序切模式
    orig_fake = llm.do_publish_decision
    seq = {"n": 0}

    async def _seq_decide(sys_p, user_text, **_kw):
        seq["n"] += 1
        _calls.append(1)
        if seq["n"] == 3:
            return PublishDecision(publish=False, reason="第三条藏着")
        return PublishDecision(publish=True, reason="公开有利")
    llm.do_publish_decision = _seq_decide
    _calls.clear()
    await ap4._publish_batch([(ap4.actors[0], c) for c in privs])
    check("P6a 批量：公开 2 条", sum(1 for c in privs if c in game4.ws.public_clues) == 2,
          list(game4.ws.public_clues))
    check("P6b 批量：藏起 1 条", sum(1 for c in privs if c not in game4.ws.public_clues) == 1)
    check("P6c 批量：决策调用 3 次", len(_calls) == 3, len(_calls))
    llm.do_publish_decision = orig_fake

    # P7：同一条线索只决策一次（缓存）
    _mode["kind"] = "publish"
    game5, ap5, msgs5 = _fresh()
    game5.ws.give_clue(priv, ap5.actors[0])
    _calls.clear()
    await ap5._publish_batch([(ap5.actors[0], priv), (ap5.actors[0], priv)])
    check("P7 同一条线索只决策一次", len(_calls) == 1, len(_calls))

    # P8：决策提示词不含剧本专有词
    _captured.clear()
    game6, ap6, msgs6 = _fresh()
    await ap6._decide_one(ap6.actors[0], priv)
    assert _captured, "决策未被调用"
    bad = [w for w in FORBIDDEN if w in _captured[-1][1]]
    check("P8 决策提示词无剧本专有词", not bad, bad)

    # P9：决策记录 kind="publish"，只进监督记录，不进公开对话
    recs = [m for m in msgs6 if m.get("kind") == "publish"]
    check("P9a 决策记录已发出", len(recs) >= 1, len(recs))
    check("P9b 决策记录带 decision/reason",
          all((m.get("data") or {}).get("decision") and (m.get("data") or {}).get("reason")
              for m in recs))
    leaked = [h for h in game6.ws.global_chat_history
              if "决定把线索" in (h.get("content") or "")]
    check("P9c 决策记录不进公开对话", len(leaked) == 0, leaked)

    # P10：_do_search 异步 wiring——搜到的线索走批量决策，不抛错
    _mode["kind"] = "publish"
    game7, ap7, msgs7 = _fresh()
    await ap7._do_search(times=1)
    check("P10 _do_search 异步跑通", True)

    # P11：新提示词五档行为（按提示词办事的模拟决策）
    prev_fake = llm.do_publish_decision
    llm.do_publish_decision = _rule_decide
    try:
        game8, ap8, msgs8 = _fresh()
        actor = ap8.actors[0]
        for cid_fix, text, want, name in _FIXTURES:
            game8.ws.clues[cid_fix] = {"name": cid_fix, "text": text}
            d = await game8.agent(actor).decide_publish(cid_fix)
            check(name, d.publish is want,
                  f"got publish={d.publish} reason={d.reason}")
        # P11f-h：提示词写明两档区分、收益算法、默认公开
        last_prompt = _captured[-1][1]
        check("P11f 提示词含两档区分",
              "直接暴露" in last_prompt and "仅有关联" in last_prompt)
        check("P11g 提示词含收益算法", "只算风险不算好处" in last_prompt)
        check("P11h 提示词含中性默认公开", "默认公开" in last_prompt)
        # P11i：对照——旧提示词措辞下，同一条中性线索会被藏（证明模拟按提示词办事）
        old_prompt = ("你刚拿到一条线索，现在要决定：公开它，还是藏着不公开。\n"
                      "这条线索：一张旧毕业证，上面印着我的名字和毕业年份。\n"
                      "判断标准：公开对你有利就公开；公开会暴露你的秘密就藏着。")
        d_old = await _rule_decide("", old_prompt)
        check("P11i 旧提示词下中性线索仍被藏（对照）", d_old.publish is False)
    finally:
        llm.do_publish_decision = prev_fake


# ---------- P11：按提示词办事的模拟决策 ----------
# _rule_decide 模拟一个“严格按提示词办事”的持有人：它先读提示词——
# 只有提示词里写明了两档区分 + 默认公开，才按新规则判；否则按旧提示词下
# 观察到的过度谨慎判（沾边的都藏，只放明确洗清嫌疑的）。这样五档用例
# 的通过与否直接取决于生产提示词的措辞：提示词一旦改回旧版，P11a/c/f
# 立即变红，而非只测打桩返回值。
_RULE_MARKERS = ("仅有关联", "默认公开")


async def _rule_decide(sys_p, user_text, **_kw):
    _captured.append((sys_p, user_text))
    clue_line = next((ln for ln in user_text.splitlines()
                      if ln.startswith("这条线索：")), "")
    clue = clue_line[len("这条线索："):]
    new_prompt = all(m in user_text for m in _RULE_MARKERS)
    if not new_prompt:
        # 旧提示词下的过度谨慎：只有明确洗清嫌疑的才公开
        return PublishDecision(publish="不在场证明" in clue,
                               reason="旧规则：沾边就藏")
    if "亲手" in clue or "秘密身份" in clue:
        return PublishDecision(publish=False, reason="新规则：直接暴露，藏着")
    return PublishDecision(publish=True, reason="新规则：仅有关联或中性，公开")


_FIXTURES = [
    ("c_fix_neutral", "一张旧毕业证，上面印着我的名字和毕业年份。", True,
     "P11a 中性物品默认公开"),
    ("c_fix_clear", "一张当晚的签到表，证明案发时我在外地出差，有完整的不在场证明。",
     True, "P11b 能洗清嫌疑的线索公开"),
    ("c_fix_worry", "一张我和死者的合影，照片本身没有异常，只是可能有人追问我们为什么认识。",
     True, "P11c 仅“可能引来注意”仍公开"),
    ("c_fix_act", "一张纸条，上面写着我亲手把药下进死者的茶里。", False,
     "P11d 直接暴露作案行为藏着"),
    ("c_fix_identity", "一封信，写明我的秘密身份是潜伏在组织里的内线，绝不能让人知道。",
     False, "P11e 暴露秘密身份藏着"),
]


def ws_pub(game, cid):
    c = game.ws.clues.get(cid) or {}
    if c.get("internal") or c.get("sealed"):
        return None
    return game.ws.vis_of(cid) == "public"


try:
    asyncio.run(_run_all())
finally:
    llm.do_publish_decision = _orig_decide

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
