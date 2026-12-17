"""Token/费用看板测试（不联网，不起服务，不调模型）。

覆盖：
P1 价格计算：输入/输出拆分精确算、prime、图片按张；
P2 未知模型不编价、缺拆分回退（总量混合估算 + 标记）；
P3 用量结构：旧计数器规整、续跑合并、按角色归属、usage_role_for；
P4 call_json / do_vote 把角色打标传进用量（猴子补丁 _chat 捕获）；
P5 落盘：write_whisper_stats 写 model_usage + cost_estimate，读档对得上；
P6 接口：/api/admin/usage/games 与详情（直接调 server 的端点函数，
   saves 目录指到临时目录）。
P7 中断续跑用量不丢：diff_usage 减法、分段落盘（_flush_usage）与
   续跑结算（_usage_total）——跑一段→落盘→进程丢内存→新实例续跑→
   结算，总量不重不漏。

跑法：python usage_test.py
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))

import llm
import pricing
import usage_report
from autoplay import AutoPlay, write_usage_stats, write_whisper_stats

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


def _resp(pt, ct):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=pt, completion_tokens=ct,
                              total_tokens=pt + ct),
        choices=[SimpleNamespace(message=SimpleNamespace(content=""))])


# ---------- P1 价格计算 ----------
est = pricing.estimate_cost({"by_model": {
    "glm-5.3": {"calls": 1, "prompt_tokens": 1_000_000,
                "completion_tokens": 500_000, "total_tokens": 1_500_000}}})
check("P1 glm-5.3 拆分精确算 8+14=22", est["cost_cny"] == 22.0, est)
check("P1 有拆分不标记估算",
      est["has_split"] and not est["estimated_split"], est)

est = pricing.estimate_cost({"by_model": {
    "glm-5.3-prime": {"calls": 1, "prompt_tokens": 1_000_000,
                      "completion_tokens": 1_000_000,
                      "total_tokens": 2_000_000}}})
check("P1 prime 16+56=72", est["cost_cny"] == 72.0, est)

est = pricing.estimate_cost({"by_model": {
    "glm-5.3": {"calls": 2, "prompt_tokens": 100_000,
                "completion_tokens": 50_000, "total_tokens": 150_000}},
    "images": {"count": 3, "by_model": {"wan2.7-image": {"count": 3}}}})
check("P1 生图 3 张 x 0.2 = 0.6",
      est["images"]["cost_cny"] == 0.6 and est["images"]["count"] == 3, est)
check("P1 文本+生图合计",
      est["cost_cny"] == round(100_000 * 8 / 1e6 + 50_000 * 28 / 1e6 + 0.6, 4),
      est)

# ---------- P2 未知模型 / 缺拆分 ----------
est = pricing.estimate_cost({"by_model": {
    "some-new-model": {"calls": 1, "prompt_tokens": 100,
                       "completion_tokens": 100, "total_tokens": 200}}})
check("P2 未知模型不编价", est["by_model"]["some-new-model"]["cost_cny"] is None
      and est["unknown_models"] == ["some-new-model"]
      and not est["complete"], est)

est = pricing.estimate_cost({"by_model": {
    "glm-5.3": {"calls": 1, "total_tokens": 1_000_000}}})
check("P2 无拆分按 (8+28)/2 混合估算 18.0",
      est["cost_cny"] == 18.0 and est["estimated_split"]
      and not est["has_split"], est)

est = pricing.estimate_cost({})
check("P2 空用量费用 0", est["cost_cny"] == 0.0 and est["complete"], est)

# ---------- P3 用量结构 ----------
old = {"calls": 5, "by_model": {"glm-5.3": {"calls": 5, "tokens": 1000}}}
norm = llm.normalize_usage(old)
check("P3 旧计数器规整：总量 1000、拆分 0",
      norm["total_tokens"] == 1000 and norm["prompt_tokens"] == 0
      and norm["by_model"]["glm-5.3"]["total_tokens"] == 1000, norm)
check("P3 旧计数器无 by_role", norm["by_role"] == {}, norm)

def _mk_usage(calls, pt, ct, models, roles):
    u = {"calls": calls, "prompt_tokens": pt, "completion_tokens": ct,
         "total_tokens": pt + ct, "by_model": {}, "by_role": {}}
    for model, (mc, mpt, mct) in models.items():
        u["by_model"][model] = {"calls": mc, "prompt_tokens": mpt,
                                "completion_tokens": mct,
                                "total_tokens": mpt + mct}
    for role, (rc, rpt, rct, rmodels) in roles.items():
        sub = {}
        for model, (mc, mpt, mct) in rmodels.items():
            sub[model] = {"calls": mc, "prompt_tokens": mpt,
                          "completion_tokens": mct, "total_tokens": mpt + mct}
        u["by_role"][role] = {"calls": rc, "prompt_tokens": rpt,
                              "completion_tokens": rct, "total_tokens": rpt + rct,
                              "by_model": sub}
    return llm.normalize_usage(u)


a = _mk_usage(2, 100, 50, {"glm-5.3": (2, 100, 50)},
              {"player:A:wolf_1": (2, 100, 50, {"glm-5.3": (2, 100, 50)})})
b = _mk_usage(1, 10, 5, {"glm-5.2": (1, 10, 5)},
              {"player:A:wolf_1": (1, 10, 5, {"glm-5.2": (1, 10, 5)})})
m = llm.merge_usage(a, b)
check("P3 续跑合并总量 165",
      m["calls"] == 3 and m["total_tokens"] == 165, m)
check("P3 续跑合并按模型分",
      m["by_model"]["glm-5.3"]["total_tokens"] == 150
      and m["by_model"]["glm-5.2"]["total_tokens"] == 15, m)
check("P3 续跑合并按角色分",
      m["by_role"]["player:A:wolf_1"]["total_tokens"] == 165
      and m["by_role"]["player:A:wolf_1"]["by_model"]["glm-5.2"]["calls"] == 1, m)

check("P3 usage_role_for 玩家 A",
      llm.usage_role_for("player", 0, "wolf_1") == "player:A:wolf_1")
check("P3 usage_role_for 玩家 C",
      llm.usage_role_for("player", 2, "wolf_3") == "player:C:wolf_3")
check("P3 usage_role_for 裁判/编译",
      llm.usage_role_for("referee") == "referee"
      and llm.usage_role_for("compile") == "compile")
check("P3 usage_role_for 无类别",
      llm.usage_role_for(None, None, None) == "other"
      and llm.usage_role_for(None, None, "x") == "x")

llm.reset_usage()
counter = {"calls": 0}
with llm.room_usage(counter):
    llm._record_usage("glm-5.2", _resp(100, 50), "player:B:seer")
    llm._record_usage("glm-5.3-prime", _resp(200, 100), "player:B:seer")
    llm._record_usage("glm-5.3", _resp(1000, 200), "referee")
norm = llm.normalize_usage(counter)
check("P3 按角色归属：预言家 450 token",
      norm["by_role"]["player:B:seer"]["total_tokens"] == 450
      and norm["by_role"]["player:B:seer"]["calls"] == 2, norm)
check("P3 按角色归属：裁判 1200 token",
      norm["by_role"]["referee"]["total_tokens"] == 1200, norm)
check("P3 按模型拆分输入/输出",
      norm["by_model"]["glm-5.2"]["prompt_tokens"] == 100
      and norm["by_model"]["glm-5.2"]["completion_tokens"] == 50
      and norm["total_tokens"] == 1650, norm)
check("P3 旧 tokens 字段仍等于总量",
      norm["by_model"]["glm-5.2"]["tokens"] == 150, norm)
check("P3 全局 USAGE 也按角色记",
      llm.USAGE["by_role"]["player:B:seer"]["total_tokens"] == 450, llm.USAGE)
llm.reset_usage()

llm.record_image("wan2.7-image", 2)
check("P3 生图记数口子",
      llm.USAGE["images"]["count"] == 2
      and llm.USAGE["images"]["by_model"]["wan2.7-image"]["count"] == 2,
      llm.USAGE["images"])
llm.reset_usage()

# ---------- P4 调用处打标 ----------
captured = {}


async def _fake_chat(model, messages, temperature, json_mode=False,
                     thinking=True, top_p=None, max_tokens=None,
                     timeout=None, usage_role=None):
    captured["usage_role"] = usage_role
    captured["model"] = model
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5,
                              total_tokens=15),
        choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"x": 1}'))])


async def _fake_chat_vote(model, messages, temperature, json_mode=False,
                          thinking=True, top_p=None, max_tokens=None,
                          timeout=None, usage_role=None):
    captured["usage_role"] = usage_role
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5,
                              total_tokens=15),
        choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"suspect": "wolf_1", "reason": "测试", "confidence": 3}'))])


from pydantic import BaseModel


class _Tiny(BaseModel):
    x: int = 0


orig_chat = llm._chat
try:
    llm._chat = _fake_chat
    asyncio.run(llm.call_json(None, "sys", "{}", _Tiny,
                              category="player", slot=1, role="seer"))
    check("P4 call_json 把玩家 B 打标进用量",
          captured.get("usage_role") == "player:B:seer", captured)
    llm._chat = _fake_chat_vote
    asyncio.run(llm.do_vote("sys", "ctx", category="player", slot=0,
                            role="wolf_1"))
    check("P4 do_vote 把玩家 A 打标进用量",
          captured.get("usage_role") == "player:A:wolf_1", captured)
    llm._chat = _fake_chat
    asyncio.run(llm.do_answer("sys", [{"role": "user", "content": "hi"}],
                              category="referee"))
    check("P4 do_answer 把裁判打标进用量",
          captured.get("usage_role") == "referee", captured)
finally:
    llm._chat = orig_chat

# ---------- P5 落盘 ----------
tmp = Path(tempfile.mkdtemp(prefix="mm_usage_"))
usage = _mk_usage(
    3, 1300, 350,
    {"glm-5.2": (1, 100, 50), "glm-5.3-prime": (1, 200, 100),
     "glm-5.3": (1, 1000, 200)},
    {"player:B:seer": (2, 300, 150, {"glm-5.2": (1, 100, 50),
                                     "glm-5.3-prime": (1, 200, 100)}),
     "referee": (1, 1000, 200, {"glm-5.3": (1, 1000, 200)})})
summary = {"script_id": "werewolf", "ending_key": "good_win",
           "whisper_asks": 1, "model_usage": usage,
           "cost_estimate": pricing.estimate_cost(usage)}
out = write_whisper_stats(tmp, "testroom1", summary)
check("P5 stats 文件写出", out is not None and out.exists(), str(out))
saved = json.loads(out.read_text(encoding="utf-8"))
check("P5 stats 里有 model_usage",
      saved["model_usage"]["total_tokens"] == 1650
      and saved["model_usage"]["by_role"]["player:B:seer"]["total_tokens"] == 450,
      saved.get("model_usage"))
check("P5 stats 里有 cost_estimate",
      abs(saved["cost_estimate"]["cost_cny"]
          - (100 * 8 / 1e6 + 50 * 28 / 1e6
             + 200 * 16 / 1e6 + 100 * 56 / 1e6
             + 1000 * 8 / 1e6 + 200 * 28 / 1e6)) < 1e-6,
      saved.get("cost_estimate"))
check("P5 读已有 stats 的用量（续跑合并用）",
      (usage_report.read_stats_usage(tmp, "testroom1") or {}).get("total_tokens") == 1650)

rows = usage_report.list_games(saves_dir=tmp)
check("P5 列表读到该局",
      len(rows) == 1 and rows[0]["room"] == "testroom1"
      and rows[0]["total_tokens"] == 1650 and rows[0]["has_split"]
      and rows[0]["game_type"] == "werewolf", rows)
detail = usage_report.game_detail(saves_dir=tmp, room_id="testroom1")
check("P5 详情按模型拆分",
      detail is not None and len(detail["by_model"]) == 3
      and detail["by_model"][0]["model"] == "glm-5.3", detail)
check("P5 详情按角色拆分",
      detail is not None and len(detail["by_role"]) == 2
      and {r["label"] for r in detail["by_role"]} == {"裁判", "B · seer"}
      and {r["total_tokens"] for r in detail["by_role"]} == {1200, 450},
      detail)
check("P5 详情生图为 0",
      detail is not None and detail["images"]["count"] == 0, detail)
check("P5 无 stats 的局详情为 None",
      usage_report.game_detail(saves_dir=tmp, room_id="nope") is None)

# ---------- P6 接口 ----------
usage_report.SAVES_DIR = tmp
import server
try:
    games = asyncio.run(server.admin_usage_games())
    check("P6 列表接口读到该局",
          len(games) == 1 and games[0]["room"] == "testroom1", games)
    d = asyncio.run(server.admin_usage_game("testroom1"))
    check("P6 详情接口按角色拆分",
          d["by_role"][0]["total_tokens"] == 1200, d)
    try:
        asyncio.run(server.admin_usage_game("nope"))
        check("P6 未知房间 404", False, "没有抛错")
    except Exception as e:
        check("P6 未知房间 404", getattr(e, "status_code", None) == 404, str(e))
    pr = asyncio.run(server.admin_usage_pricing())
    check("P6 价格表接口",
          pr["text"]["glm-5.3"]["input_per_1m"] == 8.0
          and pr["image"]["wan2.7-image"]["per_image"] == 0.20, pr)
finally:
    usage_report.SAVES_DIR = usage_report.BASE_DIR / "saves"


# ---------- P7 中断续跑用量不丢（分段落盘） ----------
# diff_usage：与 merge_usage 对称的减法，算自上次落盘以来的新增量
_a = _mk_usage(3, 1000, 500,
               {"glm-5.3": (2, 800, 400), "glm-5.2": (1, 200, 100)},
               {"player:A:wolf_1": (3, 1000, 500,
                                    {"glm-5.3": (2, 800, 400),
                                     "glm-5.2": (1, 200, 100)})})
_b = _mk_usage(2, 600, 300,
               {"glm-5.3": (1, 500, 250), "glm-5.2": (1, 100, 50)},
               {"player:A:wolf_1": (2, 600, 300,
                                    {"glm-5.3": (1, 500, 250),
                                     "glm-5.2": (1, 100, 50)})})
_d = llm.diff_usage(_a, _b)
check("P7 diff 总量 600", _d["calls"] == 1 and _d["total_tokens"] == 600, _d)
check("P7 diff 按模型分",
      _d["by_model"]["glm-5.3"]["total_tokens"] == 450
      and _d["by_model"]["glm-5.2"]["total_tokens"] == 150, _d["by_model"])
check("P7 diff 按角色分",
      _d["by_role"]["player:A:wolf_1"]["total_tokens"] == 600
      and _d["by_role"]["player:A:wolf_1"]["by_model"]["glm-5.3"]["calls"] == 1,
      _d["by_role"])
check("P7 diff 下限 0（b 比 a 大不倒扣）",
      llm.diff_usage(_b, _a)["total_tokens"] == 0
      and llm.diff_usage(_b, _a)["by_model"]["glm-5.3"]["total_tokens"] == 0)
check("P7 diff 空 b 等于 a", llm.diff_usage(_a, None)["total_tokens"] == 1500)
check("P7 merge(diff(a,b), b) == a",
      llm.merge_usage(llm.diff_usage(_a, _b), _b)["total_tokens"] == 1500
      and llm.merge_usage(llm.diff_usage(_a, _b), _b)["calls"] == 3)

# write_usage_stats：只更新用量 + 费用，保留其它字段
tmp7 = Path(tempfile.mkdtemp(prefix="mm_usage_flush_"))
_u7 = _mk_usage(3, 1300, 350,
                {"glm-5.2": (1, 100, 50), "glm-5.3-prime": (1, 200, 100),
                 "glm-5.3": (1, 1000, 200)},
                {"player:B:seer": (2, 300, 150, {"glm-5.2": (1, 100, 50),
                                                 "glm-5.3-prime": (1, 200, 100)}),
                 "referee": (1, 1000, 200, {"glm-5.3": (1, 1000, 200)})})
write_whisper_stats(tmp7, "room7", {"script_id": "werewolf",
                                    "ending_key": "good_win",
                                    "whisper_asks": 7, "model_usage": _u7,
                                    "cost_estimate": pricing.estimate_cost(_u7)})
_u7b = _mk_usage(1, 100, 50, {"glm-5.2": (1, 100, 50)},
                 {"player:A:wolf_1": (1, 100, 50, {"glm-5.2": (1, 100, 50)})})
write_usage_stats(tmp7, "room7", _u7b, pricing.estimate_cost(_u7b))
_s7 = json.loads((tmp7 / "room7_stats.json").read_text(encoding="utf-8"))
check("P7 只更新用量保留私聊计数与结局",
      _s7["whisper_asks"] == 7 and _s7["ending_key"] == "good_win", _s7)
check("P7 只更新用量换上新用量",
      _s7["model_usage"]["total_tokens"] == 150
      and _s7["model_usage"]["by_model"]["glm-5.2"]["calls"] == 1, _s7)

# 完整模拟：跑一段→落盘→进程丢内存→新实例续跑→结算，总量不重不漏
tmp7b = Path(tempfile.mkdtemp(prefix="mm_usage_flush2_"))
_ws_stub = SimpleNamespace(script_meta={"game_type": "werewolf"},
                          agents={"a": 1, "b": 1})
_game_stub = SimpleNamespace(ws=_ws_stub)
ap1 = AutoPlay(_game_stub, rounds=3, room_id="room7", script_id="werewolf",
               whisper_stats_dir=tmp7b)
with llm.room_usage(ap1._room_usage):
    llm._record_usage("glm-5.2", _resp(100, 50), "player:A:wolf_1")
    llm._record_usage("glm-5.2", _resp(100, 50), "player:A:wolf_1")
    llm._record_usage("glm-5.3-prime", _resp(200, 100), "player:B:wolf_2")
ap1._snapshot()
_s1 = json.loads((tmp7b / "room7_stats.json").read_text(encoding="utf-8"))
check("P7 第 1 段落盘总量 600",
      _s1["model_usage"]["total_tokens"] == 600, _s1["model_usage"])
check("P7 第 1 段落盘分模型",
      _s1["model_usage"]["by_model"]["glm-5.2"]["calls"] == 2
      and _s1["model_usage"]["by_model"]["glm-5.3-prime"]["calls"] == 1,
      _s1["model_usage"]["by_model"])
check("P7 第 1 段落盘分角色",
      _s1["model_usage"]["by_role"]["player:A:wolf_1"]["total_tokens"] == 300
      and _s1["model_usage"]["by_role"]["player:B:wolf_2"]["total_tokens"] == 300,
      _s1["model_usage"]["by_role"])
ap1._snapshot()
_s1b = json.loads((tmp7b / "room7_stats.json").read_text(encoding="utf-8"))
check("P7 无增量快照不重复计", _s1b["model_usage"]["total_tokens"] == 600)
# 模拟进程被杀：新实例计数器从 0 起，再跑 2 次调用
ap2 = AutoPlay(_game_stub, rounds=3, room_id="room7", script_id="werewolf",
               whisper_stats_dir=tmp7b)
with llm.room_usage(ap2._room_usage):
    llm._record_usage("glm-5.3", _resp(1000, 200), "referee")
    llm._record_usage("glm-5.2", _resp(100, 50), "player:A:wolf_1")
_total = ap2._usage_total()
check("P7 续跑结算总量 1950", _total["total_tokens"] == 1950, _total)
check("P7 续跑结算分模型",
      _total["by_model"]["glm-5.2"]["calls"] == 3
      and _total["by_model"]["glm-5.2"]["total_tokens"] == 450
      and _total["by_model"]["glm-5.3"]["total_tokens"] == 1200
      and _total["by_model"]["glm-5.3-prime"]["total_tokens"] == 300,
      _total["by_model"])
check("P7 续跑结算分角色",
      _total["by_role"]["player:A:wolf_1"]["total_tokens"] == 450
      and _total["by_role"]["player:B:wolf_2"]["total_tokens"] == 300
      and _total["by_role"]["referee"]["total_tokens"] == 1200,
      _total["by_role"])
write_whisper_stats(tmp7b, "room7",
                    {"script_id": "werewolf", "ending_key": "good_win",
                     "model_usage": _total,
                     "cost_estimate": pricing.estimate_cost(_total)})
_s2 = json.loads((tmp7b / "room7_stats.json").read_text(encoding="utf-8"))
check("P7 最终落盘总量 1950", _s2["model_usage"]["total_tokens"] == 1950)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
