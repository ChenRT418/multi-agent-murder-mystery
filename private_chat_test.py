"""计时制自由配对私聊回归测试（假模型，不联网）。

覆盖：
- T0 旧 private_pairs 参数彻底移除（AutoPlay / run_autoplay / AutoIn / 模块注册表）；
- T1 private_time_limit<=0 跳过私聊；
- T2 按时间跑：到时停（短时限实测），不是聊完 N 对停；
- T3 自由配对：同一玩家一轮里找 2 个以上不同目标；所有玩家都参与；
- T4 一对多轮来回：同一 directed pair 出现多次；
- T5 同一对连续 2 次后强制换目标（提示 + 代码兜底）；
- T6 可见性：观战者 drain/_visible 拿到全部私聊；坐席玩家只拿到自己参与的 pair；
- T7 角色隔离：第三方角色的 _context() 里不含其他 pair 的私聊文本，
  而参与双方的 _context() 里有；全量 ws.private_chat 里有（证明隔离是上下文层做的）；
- T8 私聊不依赖本轮时钟：round_time_limit 已到时，整局 run() 里私聊照样跑；
- T9 模块：whisper 参数是 private_time_limit（默认 120），关断值是 0。
- T10 回复侧知道提问者是谁：收到的私聊进记忆时带 speaker=提问者名字，
  _context 私聊块按名字显示；mock 按看到的名字称呼时，回复开头叫的是提问者本人。
"""
import asyncio
import inspect
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import agents
import autoplay
import llm
import modules
from main import new_game
from schema_def import GoalReview, JudgeResult, PublishDecision, ReflectResult, VoteDecision, WhisperChoice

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
ACTORS = ["zhoumu", "suman", "laochen", "linke", "bailu", "ahai"]


# ---------- 假模型层 ----------
async def _fake_answer(sys_p, history, **kw):
    return "测试回复：我当时在客厅，没去过现场。"


async def _fake_reflect(draft, secret):
    return ReflectResult(score=1, suggestion="", revised_content=None)


async def _fake_validate(text, secret, public_clues, clues, **kw):
    return JudgeResult(pass_check=True, reason="ok")


async def _fake_vote(sys_p, ctx, **kw):
    return VoteDecision(suspect="suman", reason="测试投票", confidence=3)


async def _fake_goals(sys_p, user_text):
    return GoalReview(items=[])


async def _fake_publish(sys_p, user_text):
    return PublishDecision(publish=False, reason="测试：藏着")


llm.do_answer = _fake_answer
llm.do_reflect = _fake_reflect
llm.do_validate = _fake_validate
llm.do_vote = _fake_vote
llm.do_goal_review = _fake_goals
llm.do_publish_decision = _fake_publish


# ---------- choose_whisper 打桩：按发言者给剧本 ----------
_script = {}   # speaker -> [(target, content), ...] 循环取
_calls = []    # (speaker, avoid_target, chatted)


async def _fake_choose(self, candidates, chatted, avoid_target=None,
                       address_name=None):
    _calls.append((self.agent_id, avoid_target, list(chatted)))
    q = _script.get(self.agent_id)
    if q:
        tgt, content = q[len(_calls) % len(q)] if False else q.pop(0)
        q.append((tgt, content))
        return WhisperChoice(target=tgt, content=content)
    others = [c["id"] for c in candidates]
    return WhisperChoice(target=others[0], content=f"默认私聊暗号-{self.agent_id}-{others[0]}")


_orig_choose = agents.CharacterAgent.choose_whisper
agents.CharacterAgent.choose_whisper = _fake_choose


def _fresh(private_time_limit=0.6, **kw):
    msgs = []
    game = new_game(BASE / "sample_auto.yaml", out=msgs.append)
    ap = autoplay.AutoPlay(game, rounds=1, delay=0,
                           chat_rounds=0, search_times=0, ask_times=0,
                           private_time_limit=private_time_limit,
                           round_time_limit=180.0, **kw)
    return game, ap, msgs


def _questions(msgs):
    """发起记录：(frm, to, text)。"""
    out = []
    for m in msgs:
        if m.get("kind") == "whisper" and "私下问" in (m.get("text") or ""):
            d = m.get("data") or {}
            out.append((d.get("frm"), d.get("to"), m.get("text") or ""))
    return out


def _qcontent(text):
    """发起记录文本里真正说的话（去掉“🔒 A 私下问 B：”前缀）。"""
    return text.split("：", 1)[1].strip()


async def _run_all():
    # T0：旧参数彻底移除
    sig = inspect.signature(autoplay.AutoPlay.__init__)
    check("T0a AutoPlay 无 private_pairs 参数", "private_pairs" not in sig.parameters)
    check("T0b AutoPlay 有 private_time_limit 参数（默认 120）",
          sig.parameters["private_time_limit"].default == 120.0,
          sig.parameters["private_time_limit"].default)
    sig2 = inspect.signature(autoplay.run_autoplay)
    check("T0c run_autoplay 无 private_pairs 参数", "private_pairs" not in sig2.parameters)
    check("T0d run_autoplay 有 private_time_limit 参数（默认 120）",
          sig2.parameters["private_time_limit"].default == 120.0)
    import server as _srv
    check("T0e AutoIn 无 private_pairs 字段", "private_pairs" not in _srv.AutoIn.model_fields)
    check("T0f AutoIn private_time_limit 默认 120",
          _srv.AutoIn.model_fields["private_time_limit"].default == 120)

    # T1：时限<=0 跳过私聊
    game, ap, msgs = _fresh(private_time_limit=0)
    await ap._private_chat()
    kinds = [m.get("kind") for m in msgs]
    check("T1a 时限 0 不产生 whisper", "whisper" not in kinds, kinds)
    check("T1b 时限 0 不产生私聊统计", ap.private_stats == [], ap.private_stats)
    game2, ap2, msgs2 = _fresh(private_time_limit=-5)
    await ap2._private_chat()
    check("T1c 时限负数不产生 whisper",
          "whisper" not in [m.get("kind") for m in msgs2])

    # T2：按时间跑（短时限实测）
    _script.clear()
    _calls.clear()
    game, ap, msgs = _fresh(private_time_limit=0.6)
    t0 = time.monotonic()
    await ap._private_chat()
    el = time.monotonic() - t0
    qs = _questions(msgs)
    check("T2a 到时才停（耗时>=时限)", el >= 0.55, round(el, 2))
    check("T2b 到时停（不拖太久）", el < 2.0, round(el, 2))
    check("T2c 时限内多次来回", len(qs) >= 3, len(qs))
    check("T2d 统计秒数≈时限", abs((ap.private_stats[0]["seconds"] if ap.private_stats else -1) - 0.6) < 0.4,
          ap.private_stats)

    # T3+T4：自由配对 + 多轮来回 + 全员参与
    _script.clear()
    _calls.clear()
    _script["zhoumu"] = [("suman", "暗号-ZS-1：你十点半到底在哪？"),
                         ("laochen", "暗号-ZL-1：厨房那会儿你看见谁了？"),
                         ("bailu", "暗号-ZB-1：药瓶的事你怎么解释？")]
    game, ap, msgs = _fresh(private_time_limit=0.6)
    await ap._private_chat()
    qs = _questions(msgs)
    zhoumu_targets = {to for frm, to, _ in qs if frm == "zhoumu"}
    check("T3a 同一玩家找 2 个以上不同目标", len(zhoumu_targets) >= 2, zhoumu_targets)
    check("T3b 剧本里的两个目标都被找过",
          {"suman", "laochen"} <= zhoumu_targets, zhoumu_targets)
    parts = set(ap.private_stats[0]["participants"]) if ap.private_stats else set()
    check("T3c 所有玩家都参与了私聊", parts == set(ACTORS), parts)
    pairs = ap.private_stats[0]["pairs"] if ap.private_stats else {}
    check("T4 一对多轮来回（有 pair 出现>=2 次）",
          any(n >= 2 for n in pairs.values()), pairs)

    # T5：同一对连续 2 次后强制换目标
    _script.clear()
    _calls.clear()
    for sp in ACTORS:
        _script[sp] = [("suman" if sp != "suman" else "zhoumu",
                        f"暗号-钉子-{sp}：就问你这一个问题")]
    game, ap, msgs = _fresh(private_time_limit=0.6)
    await ap._private_chat()
    qs = _questions(msgs)
    # 发起方 zhoumu 的目标序列：不允许连续 3 次同一目标
    seq = [to for frm, to, _ in qs if frm == "zhoumu"]
    bad = any(seq[i] == seq[i + 1] == seq[i + 2] for i in range(len(seq) - 2))
    check("T5a 同一对连续不超过 2 次（第 3 次强制换人）", not bad, seq)
    check("T5b 钉子户最终还是换了目标", len(set(seq)) >= 2, seq)
    # 提示里确实传了 avoid（上一次目标）
    check("T5c choose_whisper 收到 avoid_target 提示",
          any(a is not None for _, a, _ in _calls), _calls[:2])
    # T5d：强制换目标后，写给旧目标的话不许原样发给新目标。
    # 钉子剧本里每个发言者只认一个目标，内容带“暗号-钉子”；凡是发给
    # 别人的，一定是重问的新话或通用兜底，不可能是钉子原文。
    bad_redirect = [(f, t, _qcontent(x)[:14]) for f, t, x in qs
                    if "暗号-钉子" in _qcontent(x)
                    and t != ("zhoumu" if f == "suman" else "suman")]
    check("T5d 强制换目标后旧内容不改发给新目标", not bad_redirect, bad_redirect[:3])
    # T5e：只要出现“连聊 2 次后换人”，就一定经过一次重问——同一发言者
    # 连续两次调 choose_whisper（循环里发言者每轮都换人，不重问不可能
    # 出现同一发言者连续两次调用）。
    switched = False
    for sp in ACTORS:
        seq_sp = [to for frm, to, _ in qs if frm == sp]
        if any(seq_sp[i] == seq_sp[i + 1] != seq_sp[i + 2]
               for i in range(len(seq_sp) - 2)):
            switched = True
    reasked = any(_calls[i][0] == _calls[i + 1][0]
                  for i in range(len(_calls) - 1))
    check("T5e 连聊 2 次后换人时经过一次重问", (not switched) or reasked,
          (switched, reasked, len(_calls), len(qs)))

    # T6：可见性（观战者全看 / 坐席玩家只看自己参与的）
    _script.clear()
    game, ap, msgs = _fresh(private_time_limit=0.5)
    await ap._private_chat()
    whispers = [m for m in msgs if m.get("kind") == "whisper"]
    check("T6a 私聊记录确实产生了", len(whispers) > 0, len(whispers))
    spec = game.drain(0, "旁观者-记录员")
    spec_wh = [m for m in spec if m.get("kind") == "whisper"]
    check("T6b 观战者 drain 拿到全部私聊", len(spec_wh) == len(whispers),
          (len(spec_wh), len(whispers)))
    game.assign["p-seat"] = "zhoumu"   # p-seat 坐周牧的席
    seat = game.drain(0, "p-seat")
    seat_wh = [m for m in seat if m.get("kind") == "whisper"]
    check("T6c 坐席玩家 drain 只拿到自己参与的 pair",
          0 < len(seat_wh) < len(whispers)
          and all((m.get("data") or {}).get("to") == "zhoumu"
                  or (m.get("data") or {}).get("frm") == "zhoumu" for m in seat_wh),
          (len(seat_wh), len(whispers)))
    check("T6d 坐席玩家看不到别人的 pair",
          not any((m.get("data") or {}).get("to") not in ("zhoumu",)
                  and (m.get("data") or {}).get("frm") not in ("zhoumu",)
                  for m in seat_wh))
    # Room._visible 与 drain 一致（live _pump 用它）
    room = _srv.Room.__new__(_srv.Room)
    room.game = game
    check("T6e Room._visible：观战者收到私聊",
          all(room._visible(m, "旁观者-记录员") for m in whispers))
    check("T6f Room._visible：坐席玩家只收到自己参与的私聊",
          all(room._visible(m, "p-seat") ==
              ((m.get("data") or {}).get("to") == "zhoumu"
               or (m.get("data") or {}).get("frm") == "zhoumu") for m in whispers))

    # T7：角色隔离
    # 旧断言的问题：它假设“内容字符串唯一标识一对”，但这在两处不成立——
    # (1) 强制换目标时旧代码不改内容就改发给另一个人，同一串会合法地进
    # 第三方记忆；(2) 通用兜底台词是所有人共用的同一串。
    # 新断言按记录的 (frm, to) 逐条核对：只对“成对专属”内容（剧本暗号 /
    # 默认暗号）要求第三方记忆里没有；兜底台词只要求它本身不带人名、
    # 不带具体所指（它是通用句，本来就可能出现在多人的记忆里）。
    _script.clear()
    _script["zhoumu"] = [("suman", "暗号-隔离甲：只有周牧和苏曼知道的这句话"),
                         ("laochen", "暗号-隔离乙：周牧问老陈的第二句")]
    game, ap, msgs = _fresh(private_time_limit=0.5)
    await ap._private_chat()
    qs7 = _questions(msgs)
    assert qs7, "没找到隔离测试用的私聊文本"

    def _priv_text(cid):
        return "\n".join(m.get("content") or ""
                          for m in game.ws.agent_private_memory.get(cid, []))

    fallback = autoplay.AutoPlay._WHISPER_FALLBACK
    pair_specific = [(f, t, _qcontent(x)) for f, t, x in qs7
                     if _qcontent(x) != fallback]
    assert pair_specific, "没有成对专属内容的私聊可供核对"
    # T7a：逐条核对——每条成对专属内容，只许出现在它自己那一对双方的
    # 私有记忆里，任何第三方的全量私有记忆里都没有。
    leak = []
    for frm, to, content in pair_specific:
        for third in ACTORS:
            if third in (frm, to):
                continue
            if content in _priv_text(third):
                leak.append((frm, to, third, content[:12]))
    check("T7a 第三方记忆不含其他 pair 的私聊文本（逐条核对）", not leak, leak[:3])
    # T7b/T7c/T7d：取最后一条成对专属私聊核对收发双方与全量存档。
    # （双方用全量私有记忆核对：_context 只读最近 6 条，尾部若有多次
    # 兜底来回会把 probe 顶出窗口，那是窗口行为不是隔离问题。）
    frm7, to7, target_text = pair_specific[-1]
    third7 = next(c for c in ACTORS if c not in (frm7, to7))
    check("T7a2 第三方 _context 不含这条私聊文本",
          target_text not in game.agent(third7)._context())
    check("T7b 发起方私有记忆里有自己说过的私聊", target_text in _priv_text(frm7))
    check("T7c 回复方私有记忆里有收到的私聊", target_text in _priv_text(to7))
    check("T7d 全量 ws.private_chat 里有这条（隔离是上下文层做的，不是没存）",
          any(target_text in (e.get("content") or "")
              for v in game.ws.private_chat.values() for e in v))
    # T7e：兜底台词本身是通用句——不带任何玩家名、不含暗号标记。
    names7 = [game.ws.agents.get(c, {}).get("name", c) for c in ACTORS]
    fb_bad = [n for n in names7 if n and n in fallback] + (
        ["暗号"] if "暗号" in fallback else [])
    check("T7e 兜底台词不带人名/不带具体所指", not fb_bad, fallback)

    # T8：私聊不依赖本轮时钟（round_time_limit 已到时，整局 run 里私聊照样跑）
    _script.clear()
    msgs = []
    game = new_game(BASE / "sample_auto.yaml", out=msgs.append)
    ap = autoplay.AutoPlay(game, rounds=1, delay=0,
                           chat_rounds=0, search_times=0, ask_times=0,
                           private_time_limit=0.4, round_time_limit=0.01,
                           do_graph=False)
    res = await ap.run()
    kinds = {}
    for m in msgs:
        kinds[m.get("kind")] = kinds.get(m.get("kind"), 0) + 1
    check("T8a 本轮时钟已到时整局仍结算", bool(res.get("ending_key")), res.get("ending_key"))
    check("T8b 本轮时钟已到时私聊照样跑", kinds.get("whisper", 0) > 0, kinds)

    # T9：模块注册表
    reg = {m["id"]: m for m in modules.registry()}
    wp = (reg["whisper"]["params"] or [{}])[0]
    check("T9a whisper 模块参数是 private_time_limit", wp.get("key") == "private_time_limit", wp)
    check("T9b whisper 默认 120 秒", wp.get("default") == 120, wp)
    check("T9c whisper 关断值是 private_time_limit=0",
          modules._OFF_VALUES.get("whisper") == {"private_time_limit": 0},
          modules._OFF_VALUES.get("whisper"))

    # T10：回复侧知道提问者是谁（称呼错位的主因在回复侧）
    # 新行为：收到的私聊进记忆时带 speaker=提问者名字；_context 私聊块
    # 按 speaker 显示名字，不再一律写“对方”。发起方收到的回复同理。
    game10, ap10, msgs10 = _fresh()
    ag_suman = game10.agent("suman")
    await ag_suman.reply_whisper("暗号-T10：你昨晚到底在哪？", from_name="周牧")
    mem10 = game10.ws.agent_private_memory.get("suman", [])
    inc10 = [m for m in mem10 if m.get("role") == "user"]
    check("T10a reply_whisper 记忆条目带 speaker=提问者名字",
          bool(inc10) and inc10[-1].get("speaker") == "周牧", inc10)
    ctx10 = ag_suman._context()
    check("T10b 回复方 _context 私聊块显示提问者名字",
          "周牧：暗号-T10" in ctx10, ctx10)
    check("T10c 回复方 _context 不再用通用“对方”指代这条私聊",
          "对方：（玩家私下对你说）暗号-T10" not in ctx10, ctx10)
    # 无 from_name 的旧调用回退通用写法（另一角色、无 speaker）。
    ag_laochen = game10.agent("laochen")
    await ag_laochen.reply_whisper("暗号-T10b：通用写法测试")
    mem10b = game10.ws.agent_private_memory.get("laochen", [])
    inc10b = [m for m in mem10b if m.get("role") == "user"]
    check("T10d 无 from_name 时回退通用写法（无 speaker，内容带“玩家私下对你说”）",
          bool(inc10b) and "speaker" not in inc10b[-1]
          and "（玩家私下对你说）" in (inc10b[-1].get("content") or ""), inc10b)
    # 发起方收到的回复：note_whisper_reply 同样记 speaker。
    ag_zhoumu = game10.agent("zhoumu")
    ag_zhoumu.note_whisper_reply("苏曼", "暗号-T10e：我回你了")
    mem_z = game10.ws.agent_private_memory.get("zhoumu", [])
    rep_z = [m for m in mem_z if m.get("role") == "user"]
    check("T10e note_whisper_reply 记忆条目带 speaker=回复者名字",
          bool(rep_z) and rep_z[-1].get("speaker") == "苏曼", rep_z)
    ctx_z = ag_zhoumu._context()
    check("T10f 发起方 _context 回复行显示回复者名字",
          "苏曼：暗号-T10e" in ctx_z, ctx_z)
    # T10g：场景模拟——mock 模型按私聊块里看到的名字称呼对方时，
    # 每条回复开头 12 字内叫的都是提问者本人（不是第三人）。
    async def _fake_answer_named(sys_p, history, **kw):
        ctx_txt = ""
        if history:
            ctx_txt = (history[0] or {}).get("content", "") or ""
        name = "对方"
        if "【只有你知道的私聊】" in ctx_txt:
            block = ctx_txt.split("【只有你知道的私聊】", 1)[1].split("\n\n", 1)[0]
            lines = [ln for ln in block.splitlines() if "：" in ln]
            if lines:
                name = lines[-1].split("：", 1)[0].strip()
        return f"{name}，你问得好，我当时在客厅，没去过现场。"
    _orig_answer = llm.do_answer
    llm.do_answer = _fake_answer_named
    try:
        _script.clear()
        _calls.clear()
        _script["zhoumu"] = [("suman", "暗号-T10g：你昨晚到底在哪？")]
        game10g, ap10g, msgs10g = _fresh(private_time_limit=0.5)
        await ap10g._private_chat()
    finally:
        llm.do_answer = _orig_answer
    replies10 = [((m.get("data") or {}).get("frm"), (m.get("data") or {}).get("to"),
                  m.get("text") or "")
                 for m in msgs10g
                 if m.get("kind") == "whisper" and "私下答" in (m.get("text") or "")]
    bad10 = []
    for frm, to, text in replies10:
        asker_name = game10g.ws.agents.get(to, {}).get("name", to)
        head = text.split("：", 1)[1].strip()[:12] if "：" in text else text[:12]
        if asker_name not in head:
            bad10.append((frm, to, head))
    check("T10g 回复开头 12 字内叫的是提问者本人（mock 按看到的名字称呼）",
          bool(replies10) and not bad10, (len(replies10), bad10[:3]))



asyncio.run(_run_all())
print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
