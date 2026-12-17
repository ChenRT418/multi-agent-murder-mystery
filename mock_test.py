"""用假 client 验证 API 控制流（不发网络请求）：结构化重试、BadRequestError 降级、
反思→校验→重写→兜底、提示词内容、记忆压缩不夹带私聊。

跑法：python mock_test.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="mm_referee_mock_"))
os.environ.setdefault("MM_REFEREE_RULES", str(TMP / "rules.yaml"))
os.environ.setdefault("MM_REFEREE_CASES", str(TMP / "cases.jsonl"))
os.environ.setdefault("MM_REFEREE_SKILL_PROJECT", str(TMP / "skill" / "SKILL.md"))
os.environ.setdefault("MM_REFEREE_SKILL", str(TMP / "user_skill" / "SKILL.md"))
sys.path.insert(0, str(BASE))

import llm
import media_store                                                    # noqa: E402
import referee_brain                                                  # noqa: E402
from agents import (CharacterAgent, compress_history, EVADE_LINES,   # noqa: E402
                    fallback_line, SAFE_LINE)
from schema_def import (                                       # noqa: E402
    JudgeResult, ReflectResult, MemorySummaryResult,
    GraphExtractResult, GraphNode, PlayerAction, VoteDecision,
    PublishDecision, BallotDecision, ReportFindings,
)
from memory_store import WorldState                          # noqa: E402
from main import Game, new_game                              # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def resp(text: str):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def fresh() -> WorldState:
    ws = WorldState()
    ws.load_yaml_script(BASE / "sample_script.yaml")
    return ws


# ---------- 1. call_json：正常 / 围栏 / 重试 / 彻底失败 ----------
async def t_call_json():
    orig = llm._chat

    async def one(text):
        async def f(*a, **k):
            return resp(text)
        return f

    llm._chat = await one('{"pass_check": true, "reason": "ok"}')
    r = await llm.call_json("x", "sys", "u", JudgeResult)
    check("call_json 正常解析", r.pass_check is True)

    llm._chat = await one('```json\n{"pass_check": false, "reason": "泄露"}\n```')
    r = await llm.call_json("x", "sys", "u", JudgeResult)
    check("call_json 容忍代码围栏", r.pass_check is False and r.reason == "泄露")

    seq = ["这不是 JSON", '{"pass_check": true, "reason": "第二次"}']
    calls = {"n": 0}

    async def flaky(*a, **k):
        i = min(calls["n"], len(seq) - 1)
        calls["n"] += 1
        return resp(seq[i])

    llm._chat = flaky
    r = await llm.call_json("x", "sys", "u", JudgeResult)
    check("call_json 首次非法后重试成功", r.reason == "第二次", f"调用{calls['n']}次")

    async def always_bad(*a, **k):
        return resp("还是不对")

    llm._chat = always_bad
    try:
        await llm.call_json("x", "sys", "u", JudgeResult, retries=1)
        ok = False
    except RuntimeError as e:
        ok = "结构化输出失败" in str(e)
    check("call_json 重试耗尽抛 RuntimeError", ok)

    # BadRequestError：json_object 不被支持时自动退回纯文本模式
    try:
        import httpx
        from openai import BadRequestError
        bad = BadRequestError(
            "response_format unsupported",
            response=httpx.Response(400, request=httpx.Request("POST", "https://example.com")),
            body=None,
        )
        seen = {"json_mode": None}

        async def reject_json(*a, **k):
            seen["json_mode"] = k.get("json_mode")
            if k.get("json_mode"):
                raise bad
            return resp('{"pass_check": true, "reason": "降级成功"}')

        llm._chat = reject_json
        r = await llm.call_json("x", "sys", "u", JudgeResult)
        check("json_object 400 后自动降级纯文本",
              r.reason == "降级成功" and seen["json_mode"] is False)
    except Exception as e:
        print(f"SKIP BadRequestError 降级测试（构造异常失败：{type(e).__name__}: {e}）")

    llm._chat = orig


# ---------- 2. CharacterAgent 发言链路 ----------
async def t_flow():
    od, orf, ov = llm.do_answer, llm.do_reflect, llm.do_validate

    # A. 反思给出修改稿 → 用修改稿
    async def a_answer(sys_p, hist, model=None, **_kw):
        return "初稿：我昨晚一直在房间睡觉"

    async def a_reflect(text, secret, **_kw):
        return ReflectResult(score=2, suggestion="太模糊", revised_content="改后：我房里灯一直亮着，你信不信随你")

    async def a_pass(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        return JudgeResult(pass_check=True, reason="没泄露")

    llm.do_answer, llm.do_reflect, llm.do_validate = a_answer, a_reflect, a_pass
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)
    out = await agent.speak()
    check("反思修改稿被采用", out.startswith("改后"), out)
    check("trace 记录了破绽分", agent.last_trace.get("score") == 2, str(agent.last_trace.get("score")))

    # B. 校验先驳回、重写后通过
    state = {"n": 0}
    prompts = []

    async def b_answer(sys_p, hist, model=None, **_kw):
        prompts.append(hist[-1]["content"])
        return "我昨晚在房间" if len(prompts) == 1 else "我记不清了，雨太大，谁都没睡踏实"

    async def b_reflect(text, secret, **_kw):
        return ReflectResult(score=3, suggestion="还行", revised_content=None)

    async def b_validate(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        state["n"] += 1
        return JudgeResult(pass_check=(state["n"] > 1), reason="说出了欠钱的事")

    llm.do_answer, llm.do_reflect, llm.do_validate = b_answer, b_reflect, b_validate
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)
    out = await agent.speak()
    check("驳回后重写并采用第二版", out.startswith("我记不清了"), out)
    check("重写提示里带上了被驳回的原文", "我昨晚在房间" in prompts[-1])
    check("重写提示里带上了驳回理由", "说出了欠钱的事" in prompts[-1])

    # C. 两版都被驳回 → 兜底台词
    async def c_validate(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        return JudgeResult(pass_check=False, reason="还是泄露")

    llm.do_answer, llm.do_reflect, llm.do_validate = b_answer, b_reflect, c_validate
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)
    out = await agent.speak()
    check("二次驳回走兜底台词", out == "我刚才走神了，你再说一遍？", out)
    check("trace 标记了 fallback", agent.last_trace.get("fallback") is True)

    # D. 反思抛异常 → 跳过反思，不炸主流程
    async def d_reflect(text, secret, **_kw):
        raise RuntimeError("reflect 挂了")

    llm.do_answer, llm.do_reflect, llm.do_validate = a_answer, d_reflect, a_pass
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)
    out = await agent.speak()
    check("反思异常不影响发言", out.startswith("初稿"), out)
    check("trace 记录了反思异常", "reflect_error" in agent.last_trace)

    # E. 校验不可用 → 裁判 fail-closed，退回安全台词（不得放行初稿）
    async def e_validate(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        raise RuntimeError("validate 挂了")

    llm.do_answer, llm.do_reflect, llm.do_validate = a_answer, d_reflect, e_validate
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)
    out = await agent.speak()
    check("校验不可用时不放行初稿", not out.startswith("初稿"), out)
    check("校验不可用时退回安全台词", out == SAFE_LINE, out)
    check("校验不可用记为意外判例", any(
        c.get("kind") == "incident" and c.get("action") == "safe_line_fallback"
        for c in referee_brain.CASES.all(50)))

    # F. 破绽分很高但反思没给改稿 → 按建议重写一次
    st = {"n": 0}
    pro = []

    async def f_answer(sys_p, hist, model=None, **_kw):
        pro.append(hist[-1]["content"])
        st["n"] += 1
        return "初稿：我整夜在工具房，顺便说一句那电线真不是我剪的" if st["n"] == 1 \
            else "改后：我整夜在工具房修椅子，别的一概不知"

    async def f_reflect(text, secret, **_kw):
        return ReflectResult(score=5, suggestion="不要主动提电线", revised_content=None)

    llm.do_answer, llm.do_reflect, llm.do_validate = f_answer, f_reflect, a_pass
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)
    out = await agent.speak()
    check("破绽分>=4 且无改稿时重写一次", out.startswith("改后"), out)
    check("重写提示带上反思建议", "不要主动提电线" in pro[-1])
    check("trace 标记反思重写", agent.last_trace.get("rewritten_by_reflect") is True)
    check("只重写一次（共 2 次生成）", st["n"] == 2, str(st["n"]))

    llm.do_answer, llm.do_reflect, llm.do_validate = od, orf, ov


# ---------- 3. 提示词与上下文 ----------
async def t_prompt():
    ws = fresh()
    ws.public_clues.append("c001")
    ws.say("玩家", "昨晚你在哪")
    ws.agent_private_memory["killer_01"].append(
        {"role": "user", "content": "（玩家私下对你说）你手上的伤怎么来的"})
    ws.agent_private_memory["npc_01"].append(
        {"role": "user", "content": "（玩家私下对你说）老板娘，你昨晚哭什么"})

    killer = CharacterAgent("killer_01", ws)
    npc = CharacterAgent("npc_01", ws)

    p = killer._sys_prompt()
    check("凶手提示词含秘密", "十万" in p)
    check("凶手提示词含凶手伪装规则", "你是凶手" in p)
    check("凶手提示词含已公开线索", "台灯电线" in p, p[p.find("已公开线索"):][:30])
    check("凶手提示词含固定不在场证明", "不在场证明" in p and "工具房" in p)
    check("提示词禁止元信息", "不提" in p and "AI" in p)
    check("NPC 提示词不含凶手规则", "你是凶手" not in npc._sys_prompt())

    ctx = killer._context()
    check("上下文含私聊段", "只有你知道的私聊" in ctx)
    check("上下文含公聊段", "公开对话" in ctx and "昨晚你在哪" in ctx)
    check("私聊内容按角色隔离", "你手上的伤" in ctx and "老板娘" not in ctx)

    ctx_npc = npc._context()
    check("NPC 看不到别人的私聊", "你手上的伤" not in ctx_npc)
    check("NPC 能看到自己的私聊", "你昨晚哭什么" in ctx_npc)
    check("上下文含公示线索段", "已公开线索" in ctx)

    # 压力影响嘴硬程度
    check("没被质询时无压力提示", "招架不住" not in killer._sys_prompt())
    ws.record_ask("killer_01", "q1")
    check("质询 1 次还不松口", "招架不住" not in CharacterAgent("killer_01", ws)._sys_prompt())
    ws.record_ask("killer_01", "q2")
    p2 = CharacterAgent("killer_01", ws)._sys_prompt()
    check("质询 2 次后允许松口", "招架不住" in p2)
    check("压力提示仍禁止承认杀人", "绝不承认杀人" in p2)
    check("压力提示带次数", "2 次" in p2)

    # 摊开的事实要进上下文，并且让"按事实说话"免于被判矛盾
    ws.agent_facts.setdefault("npc_02", []).append("你已经承认半夜下过楼，不要再否认")
    npc2 = CharacterAgent("npc_02", ws)
    check("事实进入上下文", "已经摊开的事实" in npc2._context())
    check("事实进入 system 提示", "不能再否认的事" in npc2._sys_prompt())
    check("事实可查询", npc2._context().count("下过楼") >= 1)


# ---------- 4. 记忆压缩 ----------
async def t_compress():
    orig = llm.do_memory_summary
    captured = {}

    async def fake_sum(text, **_kw):
        captured["text"] = text
        return MemorySummaryResult(summary_text="前情：玩家一直在追问不在场证明", key_points=["玩家怀疑木工"])

    llm.do_memory_summary = fake_sum
    ws = fresh()
    for i in range(28):
        ws.say("玩家", f"第{i}句")
    await compress_history(ws)
    check("超 24 条触发压缩", len(ws.global_chat_history) == 9, str(len(ws.global_chat_history)))
    check("摘要位放在最前", ws.global_chat_history[0]["speaker"] == "【前情摘要】")
    check("摘要写入 summary_text", "不在场证明" in ws.summary_text)
    check("最近 8 条原样保留", ws.global_chat_history[-1]["content"] == "第27句")

    ws2 = fresh()
    ws2.whisper("player", "npc_01", "玩家", "这是私聊里的机密内容ABC")
    ws2.agent_private_memory["npc_01"].append({"role": "user", "content": "私聊机密内容XYZ"})
    for i in range(28):
        ws2.say("玩家", f"第{i}句")
    await compress_history(ws2)
    check("全局摘要不夹带私聊", "机密内容" not in captured["text"], captured["text"][:20])

    ws3 = fresh()
    for i in range(10):
        ws3.say("玩家", f"第{i}句")
    await compress_history(ws3)
    check("未到阈值不压缩", len(ws3.global_chat_history) == 10)
    llm.do_memory_summary = orig


# ---------- 5. key 校验 ----------
def t_key():
    orig = llm.API_KEY
    for fake, expect in [("sk-你的真实key", False), ("", False), ("sk-short", False),
                         ("sk-" + "a" * 32, True)]:
        llm.API_KEY = fake
        check(f"_check_key({fake[:12]}...) == {expect}", llm.check_key() is expect)
    llm.API_KEY = orig


# ---------- 6. token 统计 ----------
def t_usage():
    llm.USAGE.update({"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "by_model": {}})
    check("无调用时摘要可读", "还没有调用" in llm.usage_summary())
    llm._record_usage("m1", SimpleNamespace(usage=SimpleNamespace(
        prompt_tokens=100, completion_tokens=40, total_tokens=140)))
    llm._record_usage("m1", SimpleNamespace(usage=SimpleNamespace(
        prompt_tokens=50, completion_tokens=10, total_tokens=60)))
    llm._record_usage("m2", SimpleNamespace())  # 无 usage 字段也不能炸
    s = llm.usage_summary()
    check("累计 prompt/completion", llm.USAGE["prompt_tokens"] == 150 and llm.USAGE["completion_tokens"] == 50)
    check("累计 total", llm.USAGE["total_tokens"] == 200, str(llm.USAGE["total_tokens"]))
    check("按模型分组", llm.USAGE["by_model"]["m1"]["tokens"] == 200)
    check("stats 里带模型名", "m1" in s and "200 tokens" in s, s.replace("\n", " | "))
    check("调用次数含无 usage 的那次", llm.USAGE["calls"] == 3, str(llm.USAGE["calls"]))


# ---------- 7. 请求参数：json_object / 关思考 ----------
def t_kwargs():
    kw = llm.build_kwargs("m", [{"role": "user", "content": "x"}], 0.1, True, thinking=False)
    check("json_mode 带 response_format", kw.get("response_format") == {"type": "json_object"})
    check("关思考时带 enable_thinking=False", kw.get("extra_body") == {"enable_thinking": False})
    kw2 = llm.build_kwargs("m", [], 0.1, False, thinking=True)
    check("开思考时不传 extra_body", "extra_body" not in kw2)
    llm._NO_THINKING_FLAG.add("m2")
    kw3 = llm.build_kwargs("m2", [], 0.1, False, thinking=False)
    check("不支持的模型不再重试该参数", "extra_body" not in kw3)
    llm._NO_THINKING_FLAG.discard("m2")


# ---------- 8. trace 历史 ----------
async def t_trace():
    od, orf, ov = llm.do_answer, llm.do_reflect, llm.do_validate

    async def a(sys_p, hist, model=None, **_kw):
        return "台词"

    async def r(text, secret, **_kw):
        return ReflectResult(score=2, suggestion="s", revised_content=None)

    async def v(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        return JudgeResult(pass_check=True, reason="ok")

    llm.do_answer, llm.do_reflect, llm.do_validate = a, r, v
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)
    await agent.speak()
    await agent.speak()
    check("trace_log 累积每次发言", len(agent.trace_log) == 2, str(len(agent.trace_log)))
    check("trace 记录终稿", agent.trace_log[-1].get("final") == "台词")
    llm.do_answer, llm.do_reflect, llm.do_validate = od, orf, ov


# ---------- 9. 发言一致性 ----------
async def t_consistency():
    od, orf, ov = llm.do_answer, llm.do_reflect, llm.do_validate
    lines = ["我昨晚一直在工具房修椅子", "那几张藤椅我一直修到后半夜"]
    seen = []
    state = {"n": 0}

    async def a(sys_p, hist, model=None, **_kw):
        i = min(state["n"], len(lines) - 1)
        state["n"] += 1
        return lines[i]

    async def r(text, secret, **_kw):
        return ReflectResult(score=2, suggestion="s", revised_content=None)

    async def v(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        seen.append(list(self_history or []))
        return JudgeResult(pass_check=True, reason="ok")

    llm.do_answer, llm.do_reflect, llm.do_validate = a, r, v
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)

    await agent.speak()
    check("首轮没有历史可对照", seen[0] == [], str(seen[0]))
    check("首轮后台词入账", agent.own_lines == [lines[0]], str(agent.own_lines))
    check("首轮 trace 记录历史长度", agent.last_trace.get("history_len") == 0)

    await agent.speak()
    check("第二轮把首轮台词交给裁判", seen[1] == [lines[0]], str(seen[1]))
    check("第二轮 trace 历史长度为 1", agent.last_trace.get("history_len") == 1)
    check("第二轮上下文含'你之前说过的话'", "你之前说过的话" in agent._context())
    check("台词累积到 2 条", len(agent.own_lines) == 2)

    # 历史只保留最近 12 条，防止上下文无限膨胀
    for _ in range(14):
        await agent.speak()
    check("own_lines 上限 12", len(agent.own_lines) == 12, str(len(agent.own_lines)))

    # 裁判以矛盾驳回 → 走重写，理由要能传进重写提示
    prompts = []

    async def a2(sys_p, hist, model=None, **_kw):
        prompts.append(hist[-1]["content"])
        return "我十点就回房睡了"

    async def v2(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        return JudgeResult(pass_check=False, reason="与第1句『修到后半夜』矛盾")

    llm.do_answer, llm.do_reflect, llm.do_validate = a2, r, v2
    ws2 = fresh()
    agent2 = CharacterAgent("killer_01", ws2)
    out = await agent2.speak()
    check("矛盾驳回后走回避型兜底", out in EVADE_LINES, out)
    check("驳回理由进入重写提示", any("矛盾" in p for p in prompts), str(len(prompts)))
    check("兜底按驳回类型分流（矛盾）", fallback_line("与此前发言矛盾") in EVADE_LINES)
    check("兜底按驳回类型分流（泄密）", fallback_line("泄露了秘密") == "我刚才走神了，你再说一遍？")

    # 私聊台词不得污染公聊上下文
    outs = iter(["公聊里我说自己在修椅子", "私聊里我承认欠钱", "私聊里我又绕回去了"])
    hist_seen = []

    async def ch(sys_p, hist, model=None, **_kw):
        return next(outs)

    async def v3(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        hist_seen.append(list(self_history or []))
        return JudgeResult(pass_check=True, reason="ok")

    llm.do_answer, llm.do_reflect, llm.do_validate = ch, r, v3
    ws3 = fresh()
    agent3 = CharacterAgent("killer_01", ws3)
    await agent3.speak()
    await agent3.speak(channel="private")
    await agent3.speak(channel="private")
    check("私聊台词存独立缓冲",
          agent3.lines_by_channel["private"] == ["私聊里我承认欠钱", "私聊里我又绕回去了"],
          str(agent3.lines_by_channel["private"]))
    check("公聊上下文不含私聊台词", "欠钱" not in agent3._context())
    check("私聊上下文含公聊说过的话", "修椅子" in agent3._context(channel="private"))
    check("私聊首轮没有私聊历史", hist_seen[1] == [], str(hist_seen[1]))
    check("私聊第二轮只带私聊历史", hist_seen[2] == ["私聊里我承认欠钱"], str(hist_seen[2]))

    llm.do_answer, llm.do_reflect, llm.do_validate = od, orf, ov


# ---------- 9. 质询 ----------
async def t_ask():
    od, orf, ov = llm.do_answer, llm.do_reflect, llm.do_validate
    cap = {}

    async def a(sys_p, hist, model=None, **_kw):
        cap["ctx"] = hist[-1]["content"]
        cap["sys"] = sys_p
        return "我昨晚在工具房，大概到后半夜"

    async def r(text, secret, **_kw):
        return ReflectResult(score=1, suggestion="没问题", revised_content=None)

    async def v(text, secret, pub, clues, self_history=None, allow_revision=False, known_facts=None, **_kw):
        return JudgeResult(pass_check=True, reason="ok")

    llm.do_answer, llm.do_reflect, llm.do_validate = a, r, v
    ws = fresh()
    agent = CharacterAgent("killer_01", ws)
    out = await agent.answer("你昨晚在哪")
    check("质询问题进入上下文", "【质询】" in cap["ctx"] and "你昨晚在哪" in cap["ctx"])
    check("质询要求正面回答", "必须正面回答" in cap["ctx"])
    check("质询允许撒谎但不得冲突", "不得与之前说过的冲突" in cap["ctx"])
    check("质询结果按公聊入账", agent.lines_by_channel["public"] == [out], str(agent.lines_by_channel))
    check("质询不写私聊缓冲", agent.lines_by_channel["private"] == [])

    # 第一次质询时，之前没有公聊历史可对照
    check("首次质询无历史", agent.trace_log[-1].get("history_len") == 0)

    # 有摊开的事实时，校验要收到 known_facts 并开启改口豁免
    cap2 = {}

    async def v2(text, secret, pub, clues, self_history=None,
                 allow_revision=False, known_facts=None, **_kw):
        cap2["facts"] = list(known_facts or [])
        cap2["allow"] = allow_revision
        return JudgeResult(pass_check=True, reason="ok")

    llm.do_validate = v2
    ws.agent_facts["npc_02"] = ["你已经承认半夜下过楼"]
    agent2 = CharacterAgent("npc_02", ws)
    await agent2.speak()
    check("有事实时校验收到 known_facts", cap2["facts"] == ["你已经承认半夜下过楼"], str(cap2["facts"]))
    check("有事实时开启改口豁免", cap2["allow"] is True)

    llm.do_answer, llm.do_reflect, llm.do_validate = od, orf, ov


# ---------- 10. 裁判防误判（矛盾必须可核对） ----------
async def t_judge_guard():
    orig = llm._chat
    hist = ["我昨晚一直在工具房修椅子"]
    text = "我十点就回房睡了"

    async def fake(payload):
        async def f(*a, **k):
            return resp(json.dumps(payload, ensure_ascii=False))
        return f

    # 声称矛盾但引不出原文 → 判误放行
    llm._chat = await fake({
        "pass_check": False, "reason": "与此前发言矛盾", "kind": "contradiction",
        "quote_a": "我九点就睡了", "quote_b": text,
    })
    r = await llm.do_validate(text, "秘密", [], {}, self_history=hist)
    check("引不出原文的矛盾判为误判", r.pass_check is True, r.reason)
    check("误判被改写为可读理由", "误判" in r.reason, r.reason)

    # 只有一半能对上，也算误判
    llm._chat = await fake({
        "pass_check": False, "reason": "与此前发言矛盾", "kind": "contradiction",
        "quote_a": hist[0], "quote_b": "根本没这句",
    })
    r = await llm.do_validate(text, "秘密", [], {}, self_history=hist)
    check("只对上一半仍放行", r.pass_check is True, r.reason)

    # 两句原文都能对上 → 维持驳回
    llm._chat = await fake({
        "pass_check": False, "reason": "时间互斥", "kind": "contradiction",
        "quote_a": hist[0], "quote_b": text,
    })
    r = await llm.do_validate(text, "秘密", [], {}, self_history=hist)
    check("原文可核对时维持驳回", r.pass_check is False, r.reason)

    # 泄密类不走核对，照旧驳回
    llm._chat = await fake({
        "pass_check": False, "reason": "说出了欠条金额", "kind": "leak",
    })
    r = await llm.do_validate(text, "秘密", [], {}, self_history=hist)
    check("泄密驳回不受核对影响", r.pass_check is False)

    # 首轮无历史时不做矛盾判定，也不该误伤
    llm._chat = await fake({
        "pass_check": False, "reason": "与秘密冲突", "kind": "contradiction",
    })
    r = await llm.do_validate(text, "秘密", [], {}, self_history=None)
    check("无历史时矛盾驳回不被核对改写（缺历史无法核对）", r.pass_check is False)

    # 压力下的松口：给了理由就放行
    confession = "行，我承认，我确实下楼了。刚才怕你们觉得我有动机才没敢直说。"
    llm._chat = await fake({
        "pass_check": False, "reason": "此前称没下楼，现承认下楼", "kind": "contradiction",
        "quote_a": hist[0], "quote_b": "我确实下楼了",
    })
    r = await llm.do_validate(confession, "秘密", [], {}, self_history=hist,
                              allow_revision=True)
    check("压力下带解释的改口放行", r.pass_check is True, r.reason)

    r = await llm.do_validate(confession, "秘密", [], {}, self_history=hist,
                              allow_revision=False)
    check("没被追问到顶时不豁免改口", r.pass_check is False, r.reason)

    # 没有任何解释的硬改口，即使压力大也要拦
    llm._chat = await fake({
        "pass_check": False, "reason": "此前称没下楼，现承认下楼", "kind": "contradiction",
        "quote_a": hist[0], "quote_b": "我下楼了",
    })
    r = await llm.do_validate("我下楼了，去了厨房。", "秘密", [], {}, self_history=hist,
                              allow_revision=True)
    check("无解释的硬改口仍被拦", r.pass_check is False, r.reason)

    llm._chat = orig


# ---------- 13. 全自动对局（双凶手） ----------
async def t_auto():
    import autoplay

    od, orf, ov, og = (llm.do_answer, llm.do_reflect,
                       llm.do_validate, llm.do_graph_extract)
    ovote = getattr(llm, "do_vote", None)
    opub = getattr(llm, "do_publish_decision", None)
    obal = getattr(llm, "do_ballot", None)
    orep = getattr(llm, "do_report", None)

    async def a(*args, **kw):
        return "我昨晚一直在自己房间，什么都没听见。"

    async def r(text, secret, **_kw):
        return ReflectResult(score=2, suggestion="ok", revised_content=None)

    async def v(text, secret, pub, clues, self_history=None,
                allow_revision=False, known_facts=None, **_kw):
        return JudgeResult(pass_check=True, reason="ok")

    async def g(text, **_kw):
        return GraphExtractResult(nodes=[], edges=[])

    async def vote(sys_p, user_text, **_kw):
        return VoteDecision(suspect="suman", reason="账本上写着她的名字", confidence=4)

    async def pub(sys_p, user_text, **_kw):
        return PublishDecision(publish=True, reason="测试：公开有利")

    async def bal(sys_p, user_text, **_kw):
        # 表决桩：全赞成（不桩它会走真实 do_ballot，测试环境无有效 key，
        # 401 后走兜底，虽结果相同但慢且不确定）。
        return BallotDecision(vote=True, reason="桩：赞成", fallback=False)

    async def rep(sys_p, user_text, **_kw):
        return ReportFindings(suspects=["suman"], key_points=["桩"],
                              text="桩汇报", fallback=False)

    llm.do_answer, llm.do_reflect, llm.do_validate = a, r, v
    llm.do_graph_extract, llm.do_vote = g, vote
    llm.do_publish_decision = pub
    llm.do_ballot, llm.do_report = bal, rep

    msgs = []
    game = new_game(BASE / "sample_auto.yaml", out=msgs.append)
    check("识别出两个凶手", game.ws.killer_ids() == ["zhoumu", "suman"], str(game.ws.killer_ids()))
    ok, why = game.claim("p1", "zhoumu")
    check("凶手角色不对玩家开放", not ok, why)
    check("剧本识别为 auto 模式", (game.ws.script_meta.get("mode") == "auto"))

    auto = autoplay.AutoPlay(game, rounds=1, delay=0)
    res = await auto.run()

    check("自动对局跑到结算", game.ws.phase == "end", game.ws.phase)
    check("六个人都发过言", len([m for m in msgs if m["kind"] == "speech"]) >= 6,
          str(len([m for m in msgs if m["kind"] == "speech"])))
    check("搜证产出线索消息", any(m["kind"] == "clue" for m in msgs))
    check("投票带理由", all(m["data"].get("reason") for m in msgs if m["kind"] == "vote"))
    check("每人一票", len(game.ws.votes) == 6, str(len(game.ws.votes)))
    check("结算有结局文本", any(m["kind"] == "ending" for m in msgs))
    # 新机制下双凶手取前 2 名：提名 suman×5 / zhoumu×1（suman 不能投自己，
    # 兜底投了 zhoumu），表决全赞成，suman 5 票、zhoumu 5 票都在前 2 名，
    # 两名凶手全被投出 -> catch_killer（旧单票制下最多抓 1 人才是 catch_some）。
    check("多凶手结局键", res.get("ending_key") == "catch_killer", str(res.get("ending_key")))
    check("凶手名单进结算", len(res.get("killers") or []) == 2, str(res.get("killers")))

    llm.do_answer, llm.do_reflect, llm.do_validate = od, orf, ov
    llm.do_graph_extract = og
    if ovote:
        llm.do_vote = ovote
    if opub:
        llm.do_publish_decision = opub
    if obal:
        llm.do_ballot = obal
    if orep:
        llm.do_report = orep


# ---------- 14. 线索发放 / 索要 / 强制公开 ----------
async def t_clue_flow():
    msgs = []
    game = new_game(BASE / "sample_auto.yaml", out=msgs.append)
    ws = game.ws
    check("开局预分配三条", len(ws.role_clues) == 3, str(ws.role_clues))

    game.goto_next("player")          # read -> search
    clue_msgs = [m for m in msgs if m["kind"] == "clue"]
    check("搜证阶段 DM 自动发线索", len(clue_msgs) >= 2, str(len(clue_msgs)))
    check("线索消息带卡片数据", all(m["data"].get("clue") for m in clue_msgs))
    check("图片线索解析出 URL",
          any((m["data"].get("clue") or {}).get("media") for m in clue_msgs))
    check("DM 发放进公池", "c003" in ws.public_clues and "c007" in ws.public_clues)

    game.do_request_clue("厨房", "p1")
    check("向 DM 索要到厨房线索", "c009" in ws.bag_of("p1"), str(ws.bag_of("p1")))
    before = len(msgs)
    game.do_request_clue("前台", "p1")
    check("同一轮第二次索要被拒",
          any(m["kind"] == "error" and "上限" in m["text"] for m in msgs[before:]))

    ws.round = 2
    n = game.enforce_clues()
    check("裁判强制公开到期线索", n >= 2, str(n))
    check("强制公开后进入公池", "c001" in ws.public_clues)
    check("强制公开消息带 forced 标记",
          any(m["data"].get("forced") for m in msgs if m["kind"] == "clue"))

    card = game.clue_card("c003")
    check("卡片含图片素材", any(x.get("kind") == "image" for x in card["media"]))
    card2 = game.clue_card("c011")
    check("卡片含文档正文", bool(card2.get("doc")))


# ---------- 15. _answer_with_retry：空内容也要重试 ----------
async def t_answer_retry():
    ws = fresh()
    agent = CharacterAgent(list(ws.agents)[0], ws)
    orig_answer = llm.do_answer
    orig_sleep = asyncio.sleep

    async def _no_sleep(*a, **k):
        return None

    async def run_script(script):
        calls = {"n": 0}

        async def fake(*a, **k):
            i = calls["n"]
            calls["n"] += 1
            v = script[i]
            if isinstance(v, Exception):
                raise v
            return v

        llm.do_answer = fake
        asyncio.sleep = _no_sleep
        try:
            out = await agent._answer_with_retry("sys", "hi")
        finally:
            llm.do_answer = orig_answer
            asyncio.sleep = orig_sleep
        return out, calls["n"]

    out, n = await run_script(["", "", "正常文本"])
    check("空内容两次后正常返回", out == "正常文本", repr(out))
    check("空内容两次调了 3 次", n == 3, str(n))
    out, n = await run_script(["", "", "", ""])
    check("4 次都空返回空串", out == "", repr(out))
    check("4 次都空恰好调了 4 次", n == 4, str(n))
    out, n = await run_script(["   ", "有内容"])
    check("纯空白也重试", out == "有内容", repr(out))
    check("纯空白调了 2 次", n == 2, str(n))
    out, n = await run_script([RuntimeError("断连"), RuntimeError("断连"), "接上了"])
    check("异常两次后正常返回", out == "接上了", repr(out))
    check("异常两次调了 3 次", n == 3, str(n))
    out, n = await run_script(["一次就好"])
    check("一次正常只调 1 次", out == "一次就好" and n == 1, repr(out))


def t_media():
    m = media_store.add_text("_测试文档.txt", "法医报告正文")
    check("文本入库为 doc", m["kind"] == "doc" and m.get("text") == "法医报告正文")
    got = media_store.resolve([m["id"], "m_missing"])
    check("缺失素材标记 missing", got[-1].get("missing") is True)
    check("素材可删除", media_store.delete(m["id"]) is True)


async def amain():
    await t_call_json()
    await t_flow()
    await t_prompt()
    await t_compress()
    await t_trace()
    await t_consistency()
    await t_ask()
    await t_judge_guard()
    await t_auto()
    await t_clue_flow()
    await t_answer_retry()
    t_media()
    t_key()
    t_usage()
    t_kwargs()


print("=" * 44 + " call_json / agent flow / prompt / compress")
asyncio.run(amain())
print("\n" + "=" * 44)
if FAILS:
    print(f"{len(FAILS)} 项失败：{FAILS}")
    sys.exit(1)
print("全部通过（假 client，无网络）")
