"""A2 私聊称呼错位“检测+重问”测试（假模型，不联网）。

A. 离线复现：vocative_mismatch 在 run 3（heian run 3，房间 08677360）的 92 条
   私聊上复现提问 8/46、回复 23/46 错位，正确称呼 0 误触（frm/to 做 ground truth）。
B. mock 重问路径（_private_chat + 剧本化模型）：命中错位重问一次、不命中
   不重问、重问后仍错位只记一次数、不改写正文、重问失败/换目标保留原内容；
   A3 改投：重问仍错位时把目标改成正文实际称呼的人，正文不动。
C. extract_mistakes 读到三个重问计数（R4 证据）+ 提问侧终态数与改投数。
D. 离线复现 run 4：提问错位 5/29、回复 0/29；改投能修好 5/5。
E. 计数持久化：write_whisper_stats 写 saves/{room}_stats.json。
"""
import asyncio
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import agents
import autoplay
import experience as exp
import llm
from main import new_game
from schema_def import JudgeResult, ReflectResult, WhisperChoice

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


# ---------- A. 离线复现 run 3 ----------
def _load_run3():
    save = json.loads((BASE / "saves/08677360.json").read_text(encoding="utf-8"))
    agent_names = {cid: (a or {}).get("name", cid)
                   for cid, a in save["world"]["agents"].items()}
    recs = [json.loads(l) for l in
            (BASE / "run_heian3_transcript_transcript.jsonl").read_text(
                encoding="utf-8").splitlines() if l.strip()]
    asks, replies = [], []
    for r in recs:
        if r.get("kind") != "whisper":
            continue
        text = r.get("text") or ""
        d = r.get("data") or {}
        content = text.split("：", 1)[1] if "：" in text else ""
        if re.match(r"^🔒 .+? 私下问 .+?：", text):
            asks.append((d.get("frm"), d.get("to"), content))
        elif re.match(r"^🔒 .+? 私下答：", text):
            replies.append((d.get("frm"), d.get("to"), content))
    return agent_names, asks, replies


def _head_name(text, names):
    """开头 12 字内以“名字，”点名的人（None 表示开头无称呼）。"""
    head = (text or "")[:12]
    for n in names:
        if head.startswith(n) and len(head) > len(n) and head[len(n)] == "，":
            return n
    return None


def _section_a():
    agent_names, asks, replies = _load_run3()
    all_names = [n for n in agent_names.values() if n]

    def _split(records):
        # 期望被称呼的人：提问是收件人、回复是提问者——两种记录里都是 data.to。
        mm = correct = plain = 0
        for frm, to, content in records:
            pair = {agent_names.get(frm, frm), agent_names.get(to, to)}
            wrong = exp.vocative_mismatch(content, pair, all_names)
            head = _head_name(content, all_names)
            expect = agent_names.get(to, to)
            if wrong:
                mm += 1
            elif head == expect:
                correct += 1
            else:
                plain += 1
        return mm, correct, plain

    ask_mm, ask_ok, ask_plain = _split(asks)
    rep_mm, rep_ok, rep_plain = _split(replies)
    check("A1 run 3 私聊共 92 条（提问 46 + 回复 46）",
          len(asks) == 46 and len(replies) == 46, (len(asks), len(replies)))
    check("A2 提问错位 8/46", ask_mm == 8, ask_mm)
    check("A3 回复错位 23/46", rep_mm == 23, rep_mm)
    check("A4 正确称呼 0 误触（提问 4 条、回复 14 条都没被标错位）",
          ask_ok == 4 and rep_ok == 14, (ask_ok, rep_ok))
    check("A5 无称呼条目：提问 34、回复 9",
          ask_plain == 34 and rep_plain == 9, (ask_plain, rep_plain))


# ---------- B. mock 重问路径 ----------
_answer_script = []   # do_answer 按顺序返回的回复；空了取默认固定回复
_choose_script = []   # choose_whisper 按顺序返回的 (target, content)/None/"RAISE"；空了取默认
_choose_calls = []    # (speaker, address_name)


async def _fake_answer(sys_p, history, **kw):
    if _answer_script:
        return _answer_script.pop(0)
    return "固定回复：我当时在客厅，没去过现场。"


async def _fake_reflect(draft, secret):
    return ReflectResult(score=1, suggestion="", revised_content=None)


async def _fake_validate(text, secret, public_clues, clues, **kw):
    return JudgeResult(pass_check=True, reason="ok")


llm.do_answer = _fake_answer
llm.do_reflect = _fake_reflect
llm.do_validate = _fake_validate


async def _fake_choose(self, candidates, chatted, avoid_target=None, address_name=None):
    _choose_calls.append((self.agent_id, address_name))
    if _choose_script:
        ent = _choose_script.pop(0)
        if ent is None:
            return None
        if ent == "RAISE":
            raise RuntimeError("测试：重问抛异常")
        tgt, content = ent
        return WhisperChoice(target=tgt, content=content)
    others = [c["id"] for c in candidates]
    return WhisperChoice(target=others[0], content="默认内容")


agents.CharacterAgent.choose_whisper = _fake_choose


def _fresh(private_time_limit=0.6):
    msgs = []
    game = new_game(BASE / "sample_auto.yaml", out=msgs.append)
    ap = autoplay.AutoPlay(game, rounds=1, delay=0,
                           chat_rounds=0, search_times=0, ask_times=0,
                           private_time_limit=private_time_limit,
                           round_time_limit=180.0)
    return game, ap, msgs


def _split_msgs(msgs, pattern):
    out = []
    for m in msgs:
        text = m.get("text") or ""
        if m.get("kind") == "whisper" and re.match(pattern, text):
            d = m.get("data") or {}
            out.append((d.get("frm"), d.get("to"),
                        text.split("：", 1)[1] if "：" in text else ""))
    return out


def _asks(msgs):
    # “🔒 A 私下问 B：内容”——私下问后面是目标名字（有空格）
    return _split_msgs(msgs, r"^🔒 .+? 私下问 .+?：")


def _replies(msgs):
    # “🔒 B 私下答：内容”——私下答后面直接是冒号（无空格），别用 "私下答 " 匹配
    return _split_msgs(msgs, r"^🔒 .+? 私下答：")


def _stats(ap):
    s = ap._mistake_stats
    return (s["mismatch_detected"], s["reask_done"], s["reask_still_mismatch"],
            s["ask_retargeted"])


async def _run_b():
    # B1：提问错位 → 重问一次，修好；记录的是重问内容（原文照录，不改写）
    game, ap, msgs = _fresh()
    names = {cid: game.ws.agents[cid]["name"] for cid in game.ws.agents}
    ns, nl = names["suman"], names["laochen"]
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    _choose_script.extend([
        ("suman", f"{nl}，你昨晚到底在哪？"),   # 首问：错位（叫了第三方老陈）
        ("suman", f"{ns}，你昨晚到底在哪？"),   # 重问：修好（叫目标苏曼本人）
    ])
    await ap._private_chat()
    asks = _asks(msgs)
    check("B1a 提问错位触发重问，记录的是重问内容",
          bool(asks) and asks[0][2] == f"{ns}，你昨晚到底在哪？", asks[:1])
    check("B1b 重问带了正确目标（address_name=目标名字）",
          any(a == ns for _, a in _choose_calls), _choose_calls[:3])
    check("B1c 计数：检测 1、重问 1、仍错位 0、改投 0", _stats(ap) == (1, 1, 0, 0), _stats(ap))

    # B2：回复错位 → 重问一次，修好；废弃草稿不进记忆、不进记录
    game, ap, msgs = _fresh()
    names = {cid: game.ws.agents[cid]["name"] for cid in game.ws.agents}
    nz, nl = names["zhoumu"], names["laochen"]
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    _answer_script.extend([
        f"{nl}，你问得好，我当时在客厅。",   # 首答：错位（叫了第三方老陈）
        f"{nz}，你问得好，我当时在客厅。",   # 重问：修好（叫提问者周牧本人）
    ])
    await ap._private_chat()
    replies = _replies(msgs)
    check("B2a 回复错位触发重问，记录的是重问内容",
          bool(replies) and replies[0][2] == f"{nz}，你问得好，我当时在客厅。",
          replies[:1])
    check("B2b 废弃草稿不在任何记录里",
          not any("老陈，你问得好" in (m.get("text") or "") for m in msgs),
          [m.get("text") for m in msgs][:3])
    mem = game.ws.agent_private_memory.get("suman", [])
    check("B2c 废弃草稿不在回复方私有记忆里（重问内容恰好出现一次）",
          not any("老陈，你问得好" in (m.get("content") or "") for m in mem)
          and sum(1 for m in mem
                  if m.get("content") == f"{nz}，你问得好，我当时在客厅。") == 1,
          mem)
    check("B2d 计数：检测 1、重问 1、仍错位 0、改投 0", _stats(ap) == (1, 1, 0, 0), _stats(ap))

    # B3：无错位 → 不重问
    game, ap, msgs = _fresh()
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    await ap._private_chat()
    check("B3a 无错位时不重问（choose 调用都不带 address_name）",
          bool(_choose_calls) and all(a is None for _, a in _choose_calls),
          _choose_calls[:3])
    check("B3b 计数全 0", _stats(ap) == (0, 0, 0, 0), _stats(ap))

    # B4：重问后仍错位 → 保留重问结果，不再重问
    game, ap, msgs = _fresh()
    names = {cid: game.ws.agents[cid]["name"] for cid in game.ws.agents}
    nl = names["laochen"]
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    _answer_script.extend([
        f"{nl}，你问得好，我当时在客厅。",    # 首答：错位
        f"{nl}，还是那句话，我当时在客厅。",  # 重问：仍错位（还是叫老陈）
    ])
    await ap._private_chat()
    replies = _replies(msgs)
    check("B4a 重问后仍错位，保留重问结果",
          bool(replies) and replies[0][2] == f"{nl}，还是那句话，我当时在客厅。",
          replies[:1])
    check("B4b 计数：检测 1、重问 1、仍错位 1、改投 0（只记一次，不循环）",
          _stats(ap) == (1, 1, 1, 0), _stats(ap))

    # B5：重问换了目标 → 保留原内容（目标不变）
    game, ap, msgs = _fresh()
    names = {cid: game.ws.agents[cid]["name"] for cid in game.ws.agents}
    ns, nl = names["suman"], names["laochen"]
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    _choose_script.extend([
        ("suman", f"{nl}，你昨晚到底在哪？"),   # 首问：错位
        ("laochen", f"{nl}，你昨晚到底在哪？"),  # 重问：换了目标 → 不用
    ])
    await ap._private_chat()
    asks = _asks(msgs)
    check("B5a 重问换目标，保留原提问内容、改投给被叫的人",
          bool(asks) and asks[0][2] == f"{nl}，你昨晚到底在哪？"
          and asks[0][1] == "laochen", asks[:1])
    check("B5b 计数：检测 1、重问 0、仍错位 0、改投 1（没产出可用结果）",
          _stats(ap) == (1, 0, 0, 1), _stats(ap))

    # B6：重问失败（返回 None）→ 保留原内容
    game, ap, msgs = _fresh()
    names = {cid: game.ws.agents[cid]["name"] for cid in game.ws.agents}
    ns, nl = names["suman"], names["laochen"]
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    _choose_script.extend([
        ("suman", f"{nl}，你昨晚到底在哪？"),   # 首问：错位
        None,                                  # 重问：模型失败
    ])
    await ap._private_chat()
    asks = _asks(msgs)
    check("B6a 重问失败，保留原提问内容、改投给被叫的人",
          bool(asks) and asks[0][2] == f"{nl}，你昨晚到底在哪？"
          and asks[0][1] == "laochen", asks[:1])
    check("B6b 计数：检测 1、重问 0、仍错位 0、改投 1", _stats(ap) == (1, 0, 0, 1), _stats(ap))

    # B7：重问抛异常 → 保留原内容，对局继续跑完
    game, ap, msgs = _fresh()
    names = {cid: game.ws.agents[cid]["name"] for cid in game.ws.agents}
    ns, nl = names["suman"], names["laochen"]
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    _choose_script.extend([
        ("suman", f"{nl}，你昨晚到底在哪？"),   # 首问：错位
        "RAISE",                               # 重问：抛异常
    ])
    await ap._private_chat()
    asks = _asks(msgs)
    check("B7a 重问抛异常，保留原提问内容、改投给被叫的人且对局跑完",
          bool(asks) and asks[0][2] == f"{nl}，你昨晚到底在哪？"
          and asks[0][1] == "laochen", asks[:1])
    check("B7b 计数：检测 1、重问 0、仍错位 0、改投 1", _stats(ap) == (1, 0, 0, 1), _stats(ap))

    # B8：重问后仍错位 → 改投给正文实际称呼的人，正文不动；回复由被叫的人回
    game, ap, msgs = _fresh()
    names = {cid: game.ws.agents[cid]["name"] for cid in game.ws.agents}
    ns, nl = names["suman"], names["laochen"]
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    _choose_script.extend([
        ("suman", f"{nl}，你昨晚到底在哪？"),      # 首问：错位（叫了第三方老陈）
        ("suman", f"{nl}，还是那句话，你昨晚到底在哪？"),  # 重问：仍错位
    ])
    await ap._private_chat()
    asks = _asks(msgs)
    check("B8a 重问仍错位，改投给被叫的人，正文是重问内容原样",
          bool(asks) and asks[0][1] == "laochen"
          and asks[0][2] == f"{nl}，还是那句话，你昨晚到底在哪？", asks[:1])
    replies = _replies(msgs)
    check("B8b 回复由改投后的人（老陈）回",
          bool(replies) and replies[0][0] == "laochen", replies[:1])
    check("B8c 计数：检测 1、重问 1、仍错位 1、改投 1",
          _stats(ap) == (1, 1, 1, 1), _stats(ap))

    # B9：正文开头无称呼 → 不检测、不改投，目标不变
    game, ap, msgs = _fresh()
    _answer_script.clear(); _choose_script.clear(); _choose_calls.clear()
    _choose_script.extend([
        ("suman", "昨晚到底在哪？"),   # 首问：无称呼，不算错位
    ])
    await ap._private_chat()
    asks = _asks(msgs)
    check("B9a 无称呼时不改投，目标仍是首问目标",
          bool(asks) and asks[0][1] == "suman", asks[:1])
    check("B9b 计数全 0", _stats(ap) == (0, 0, 0, 0), _stats(ap))


# ---------- C. extract_mistakes 读重问计数 ----------
def _section_c():
    summary = {
        "script_id": "general", "room": "t", "ending_key": "catch_killer",
        "killer_votes": 5, "total_votes": 6, "has_majority": True,
        "speech_texts": [], "goal_items": [], "vote_hint": "route",
        "whisper_mismatch": 2, "whisper_replies": 46,
        "mismatch_detected": 3, "reask_done": 2, "reask_still_mismatch": 1,
        "whisper_asks": 29, "whisper_ask_mismatch": 2, "ask_retargeted": 2,
    }
    _player, referee = exp.extract_mistakes(summary)
    wm = [e for e in referee if e.get("text") == exp.MISTAKE_TEXTS["whisper_mismatch"]]
    check("C1 R4 证据里带三个重问计数 + 提问侧终态数与改投数",
          len(wm) == 1
          and wm[0].get("evidence", {}).get("mismatch_detected") == 3
          and wm[0]["evidence"].get("reask_done") == 2
          and wm[0]["evidence"].get("reask_still_mismatch") == 1
          and wm[0]["evidence"].get("whisper_asks") == 29
          and wm[0]["evidence"].get("whisper_ask_mismatch") == 2
          and wm[0]["evidence"].get("ask_retargeted") == 2,
          wm[0].get("evidence") if wm else referee)
    ask = [e for e in referee
           if e.get("text") == exp.MISTAKE_TEXTS["whisper_ask_mismatch"]]
    check("C2 提问侧错位触发提问侧教训，证据含终态数与改投数",
          len(ask) == 1
          and ask[0].get("evidence", {}) == {"whisper_ask_mismatch": 2,
                                             "whisper_asks": 29,
                                             "ask_retargeted": 2},
          ask[0].get("evidence") if ask else referee)
    summary0 = dict(summary, whisper_ask_mismatch=0, ask_retargeted=0)
    _p0, r0 = exp.extract_mistakes(summary0)
    check("C3 提问侧 0 错位时不触发提问侧教训",
          exp.MISTAKE_TEXTS["whisper_ask_mismatch"]
          not in [e["text"] for e in r0], [e["text"] for e in r0])


# ---------- D. 离线复现 run 4：改投能修好 5/5 ----------
def _section_d():
    save = json.loads((BASE / "saves/f3810cd9.json").read_text(encoding="utf-8"))
    agent_names = {cid: (a or {}).get("name", cid)
                   for cid, a in save["world"]["agents"].items()}
    all_names = [n for n in agent_names.values() if n]
    by_name = {n: cid for cid, n in agent_names.items()}
    recs = [json.loads(l) for l in
            (BASE / "run_heian4_transcript.jsonl").read_text(
                encoding="utf-8").splitlines() if l.strip()]
    asks, replies = [], []
    for r in recs:
        if r.get("kind") != "whisper":
            continue
        text = r.get("text") or ""
        d = r.get("data") or {}
        content = text.split("：", 1)[1] if "：" in text else ""
        if re.match(r"^🔒 .+? 私下问 .+?：", text):
            asks.append((d.get("frm"), d.get("to"), content))
        elif re.match(r"^🔒 .+? 私下答：", text):
            replies.append((d.get("frm"), d.get("to"), content))

    def _mm(records):
        n = 0
        bad = []
        for frm, to, content in records:
            pair = {agent_names.get(frm, frm), agent_names.get(to, to)}
            wrong = exp.vocative_mismatch(content, pair, all_names)
            if wrong:
                n += 1
                bad.append((frm, to, wrong))
        return n, bad

    ask_mm, ask_bad = _mm(asks)
    rep_mm, _rep_bad = _mm(replies)
    check("D1 run 4 私聊共 58 条（提问 29 + 回复 29）",
          len(asks) == 29 and len(replies) == 29, (len(asks), len(replies)))
    check("D2 提问错位 5/29、回复错位 0/29", ask_mm == 5 and rep_mm == 0,
          (ask_mm, rep_mm))
    # 改投模拟：每条错位提问，被叫的人是否可做有效目标（是其他玩家、不是发起方）
    fixed = 0
    for frm, to, wrong in ask_bad:
        new_to = by_name.get(wrong)
        if new_to is not None and new_to != frm and new_to in agent_names:
            fixed += 1
    check("D3 改投能修好 5/5 条错位提问", fixed == 5 and ask_mm == 5,
          (fixed, ask_mm))
    check("D4 被叫错的名字是瑟西×3、莉莉丝×2",
          sorted(w for _f, _t, w in ask_bad)
          == ["瑟西", "瑟西", "瑟西", "莉莉丝", "莉莉丝"],  # 按码点排，瑟 < 莉
          [w for _f, _t, w in ask_bad])
    # summary_from_ws 的提问侧计数与记录口径一致
    import memory_store
    ws4 = memory_store.WorldState.from_dict(save["world"])
    s4 = exp.summary_from_ws(ws4, "sample-a", "f3810cd9")
    check("D5 summary_from_ws 提问 29、提问错位 5、回复 29、回复错位 0",
          s4["whisper_asks"] == 29 and s4["whisper_ask_mismatch"] == 5
          and s4["whisper_replies"] == 29 and s4["whisper_mismatch"] == 0,
          (s4["whisper_asks"], s4["whisper_ask_mismatch"],
           s4["whisper_replies"], s4["whisper_mismatch"]))


# ---------- E. 计数持久化：write_whisper_stats ----------
def _section_e():
    import tempfile
    d = Path(tempfile.mkdtemp(prefix="mm_stats_"))
    summary = {
        "script_id": "sample-a", "room": "f3810cd9",
        "ending_key": "miss_killer",
        "whisper_asks": 29, "whisper_ask_mismatch": 0,
        "whisper_replies": 29, "whisper_mismatch": 0,
        "mismatch_detected": 5, "reask_done": 5, "reask_still_mismatch": 5,
        "ask_retargeted": 5,
    }
    p = autoplay.write_whisper_stats(d, "f3810cd9", summary)
    check("E1 回复错位为 0 的局也能写出 stats 文件",
          p is not None and p.exists(), str(p))
    data = json.loads(p.read_text(encoding="utf-8"))
    check("E2 stats 文件含三个重问计数与终态数",
          data.get("mismatch_detected") == 5 and data.get("reask_done") == 5
          and data.get("reask_still_mismatch") == 5
          and data.get("ask_retargeted") == 5
          and data.get("whisper_asks") == 29
          and data.get("whisper_ask_mismatch") == 0
          and data.get("whisper_replies") == 29
          and data.get("whisper_mismatch") == 0, data)
    check("E3 无房间号时不写文件、返回 None",
          autoplay.write_whisper_stats(d, "", summary) is None
          and autoplay.write_whisper_stats(d, None, summary) is None, "")


async def _run_all():
    _section_a()
    await _run_b()
    _section_c()
    _section_d()
    _section_e()


asyncio.run(_run_all())
print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
