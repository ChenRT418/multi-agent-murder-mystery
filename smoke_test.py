"""不调 API 的逻辑冒烟测试：剧本载入、阶段机、分幕解锁、搜证/背包、裁判、投票结局、
图谱权限、私聊隔离、DM 播报、schema 解析。

跑法：python smoke_test.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="mm_referee_smoke_"))
os.environ.setdefault("MM_REFEREE_RULES", str(TMP / "rules.yaml"))
os.environ.setdefault("MM_REFEREE_CASES", str(TMP / "cases.jsonl"))
os.environ.setdefault("MM_REFEREE_SKILL_PROJECT", str(TMP / "skill" / "SKILL.md"))
os.environ.setdefault("MM_REFEREE_SKILL", str(TMP / "user_skill" / "SKILL.md"))
os.environ.setdefault("MM_MEDIA_DIR", str(TMP / "media"))
sys.path.insert(0, str(BASE))

from memory_store import WorldState, PHASES                      # noqa: E402
from agents import JudgeAgent, DMAgent, CharacterAgent           # noqa: E402
import script_check                                             # noqa: E402
from main import new_game, Game                                 # noqa: E402
from schema_def import (                                         # noqa: E402
    ReflectResult, JudgeResult, GraphNode, GraphEdge, GraphExtractResult,
    MemorySummaryResult, PlayerAction, ActionCheck,
)

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def fresh() -> WorldState:
    ws = WorldState()
    ws.load_yaml_script(BASE / "sample_script.yaml")
    return ws


# ---------- 1. 剧本载入 ----------
ws = fresh()
check("角色数=3", len(ws.agents) == 3, str(list(ws.agents)))
check("线索数=5", len(ws.clues) == 5)
check("分幕数=5", len(ws.acts) == 5)
check("初始阶段=read", ws.phase == "read", ws.phase)
check("识别出 AI 凶手", ws.killer_id() == "killer_01", str(ws.killer_id()))
check("phase_lines 已载入", len(ws.phase_lines) == 5, str(len(ws.phase_lines)))

# ---------- 2. 阶段机 ----------
ws = fresh()
seq = [ws.next_phase() for _ in range(6)]
check("read→…→end 且 end 不越界",
      seq == ["search", "public_chat", "private_chat", "vote", "end", "end"], str(seq))
check("进入 public_chat 时轮次+1", ws.round == 2, str(ws.round))

# ---------- 3. 分幕解锁 ----------
ws = fresh()
a1 = ws.unlock_acts()
check("read 阶段只下发第一幕", [a["act_id"] for a in a1] == ["act1"], str([a["act_id"] for a in a1]))
check("重复调用不重复下发", ws.unlock_acts() == [])
check("已下发记录写入 state", ws.player_unlocked_acts == ["act1"])
ws.next_phase()
a2 = ws.unlock_acts()
check("进入 search 下发第二幕", [a["act_id"] for a in a2] == ["act2"], str([a["act_id"] for a in a2]))
check("第三幕条件未满足（需公示线索）", "act3" not in ws.player_unlocked_acts)

# 事件触发：act5 需要 npc_02 被质询 2 次
ws = fresh()
ws.phase = "public_chat"
ws.unlock_acts()
check("事件未满足时不下发 act5", "act5" not in ws.player_unlocked_acts)
ws.record_ask("npc_02", "你半夜出过房门吗")
ws.unlock_acts()
check("质询 1 次仍不下发", "act5" not in ws.player_unlocked_acts)
ws.record_ask("npc_02", "你几点下的楼")
new = ws.unlock_acts()
check("质询 2 次后解锁 act5", [a["act_id"] for a in new] == ["act5"],
      str([a["act_id"] for a in new]))
check("事件解锁后不重复下发", ws.unlock_acts() == [])

# on_unlock：解锁即改写角色状态
check("act5 给 npc_02 注入私有事实",
      any("承认半夜下过楼" in f for f in ws.facts_for("npc_02")), str(ws.facts_for("npc_02")))
check("act5 把事实广播给全场",
      any("周谨已经承认" in f for f in ws.facts_for("npc_01")), str(ws.facts_for("npc_01")))
check("世界事实表非空", len(ws.world_facts) == 1, str(ws.world_facts))
before = len(ws.facts_for("npc_02"))
act5 = next(a for a in ws.acts if a["act_id"] == "act5")
ws._apply_on_unlock(act5)
check("重复注入不会翻倍", len(ws.facts_for("npc_02")) == before, str(len(ws.facts_for("npc_02"))))

# 事件计数
ws = fresh()
check("初始事件计数为 0", ws.event_count("asked", "npc_02") == 0)
ws.record_ask("npc_02", "q")
check("asked 计数", ws.event_count("asked", "npc_02") == 1)
ws.player_bag.append("c001")
ws.show_clue("c001")
check("clue_shown 计数", ws.event_count("clue_shown", "c001") == 1)
ws.whisper("player", "npc_02", "玩家", "悄悄话")
check("whispered 记到被私聊方", ws.event_count("whispered", "npc_02") == 1)
check("按 target 过滤生效", ws.event_count("asked", "npc_01") == 0)
check("事件带轮次", ws.events[0]["round"] == ws.round)

# ---------- 4. 搜证 → 背包（私有） ----------
ws = fresh()
check("DM 计划内的场景线索不靠搜证流出", ws.search_clue("书房") is None)
got = ws.search_clue("走廊")
check("走廊可搜到雨靴", got and got[0] == "c004", str(got[0]) if got else "None")
check("搜到的线索进背包", ws.player_bag == ["c004"], str(ws.player_bag))
check("搜证不自动公示", ws.public_clues == [], str(ws.public_clues))
check("重复搜不会给同一条", len(set(ws.player_bag)) == len(ws.player_bag))
check("搜不到东西返回 None", ws.search_clue("走廊") is None)

# 抽空行为用一份没有 DM 计划的合成剧本验证
ws_plain = WorldState()
ws_plain.clues = {f"c{i}": {"name": f"线索{i}", "desc": "d", "place": "书房"}
                  for i in range(1, 6)}
for _ in range(5):
    ws_plain.search_clue("书房")
check("5 条全部进背包", len(ws_plain.player_bag) == 5, str(len(ws_plain.player_bag)))
check("抽空后返回 None", ws_plain.search_clue("书房") is None)

# ---------- 5. 出示线索 ----------
ws = fresh()
cid, _ = ws.search_clue("走廊")
check("背包里的线索可出示", ws.show_clue(cid) is True)
check("出示后进公池", ws.public_clues == [cid], str(ws.public_clues))
check("出示后离开背包", cid not in ws.player_bag)
check("重复出示返回 False", ws.show_clue(cid) is False)
check("公示文本可用于提示词", len(ws.public_clue_lines()) == 1)

# ---------- 6. 裁判：阶段权限 / 越权拦截 ----------
# 真人动作（发言/质询/私聊/搜证/投票/出示/问 DM）已随网站清理删除；
# 裁判只剩 next / request_clue / bag 三个引擎动作，未知动作一律拒绝。
ws = fresh()
j = JudgeAgent()
check("已删动作被拒（发言）", not j.check("chat", ws, content="hi").allowed)
check("已删动作被拒（搜证）", not j.check("search", ws).allowed)
check("已删动作被拒（投票）", not j.check("vote", ws, target="npc_01").allowed)
check("已删动作被拒（出示）", not j.check("show", ws, clue_id="c001").allowed)
check("已删动作被拒（私聊）", not j.check("whisper", ws, target="npc_01", content="x").allowed)
check("已删动作被拒（质询）", not j.check("ask", ws, target="npc_02", content="x").allowed)
check("已删动作被拒（问 DM）", not j.check("ask_dm", ws, content="现在第几轮").allowed)
check("read 阶段允许 next", j.check("next", ws).allowed)
check("read 阶段不能问 DM 要线索", not j.check("request_clue", ws, actor="p1").allowed)
ws.next_phase()  # search
check("search 阶段允许 next", j.check("next", ws).allowed)
check("search 阶段可以问 DM 要线索", j.check("request_clue", ws, actor="p1").allowed)
ws.phase = "end"
check("end 阶段禁止 next", not j.check("next", ws).allowed)
r = j.check("request_clue", ws, actor="p1")
check("end 阶段禁止问 DM 要线索", not r.allowed, r.reason)
check("拒绝理由带出当前阶段", "end" in r.reason, r.reason)

# ---------- 7. 投票与结局 ----------
ws = fresh()
ws.vote("p1", "killer_01")
ws.vote("p2", "npc_01")
top, counts = ws.tally()
check("平票判定为无效", top is None and counts == {"killer_01": 1, "npc_01": 1}, str(counts))

ws = fresh()
ws.vote("p1", "killer_01")
ws.vote("p2", "killer_01")
top, _ = ws.tally()
check("多数票选出目标", top == "killer_01")
res = ws.reveal()
check("投中凶手 → catch_killer", res["caught"] and res["ending_key"] == "catch_killer", res["ending_key"])
check("结局文本来自剧本", "林木工" in res["text"], res["text"][:20])
check("结算幂等", ws.reveal() is res)

ws = fresh()
ws.vote("p1", "npc_02")
res = ws.reveal()
check("投错 → miss_killer", not res["caught"] and res["ending_key"] == "miss_killer")

# 复盘要把"背包没公开"和"没人找到"分开
ws = fresh()
ws.public_clues.append("c001")
ws.player_bag.append("c002")
ws.vote("p1", "killer_01")
recap = DMAgent(ws).recap()
bag_part = recap.split("有人握着没公开的：")[1].split("\n")[0]
never_part = recap.split("始终没被找到的：")[1].split("\n")[0]
check("复盘区分背包线索", "欠条" in bag_part and "台灯电线" not in bag_part, bag_part)
check("复盘区分无人找到的", "账本残页" in never_part and "欠条" not in never_part, never_part)

# ---------- 7b. 质询压力 ----------
ws = fresh()
check("初始压力为 0", ws.pressure("killer_01") == 0)
ws.record_ask("killer_01", "昨晚在哪")
ws.record_ask("killer_01", "几点回的")
ws.record_ask("npc_02", "你认识老板吗")
check("压力累加", ws.pressure("killer_01") == 2, str(ws.pressure("killer_01")))
check("压力榜按次数排序",
      list(ws.pressure_board().items())[0] == ("killer_01", 2), str(ws.pressure_board()))
check("质询记录带轮次", ws.asks[0]["round"] == ws.round)
check("未点名的人压力为 0", ws.pressure("npc_01") == 0)

# ---------- 8. 私聊隔离 ----------
ws = fresh()
ws.whisper("player", "npc_01", "玩家", "你昨晚在哪")
check("私聊 key 双向一致",
      len(ws.private_history("npc_01", "player")) == 1
      and len(ws.private_history("player", "npc_01")) == 1)
check("第三方看不到私聊", ws.private_history("killer_01", "player") == [])
check("私聊不进公聊", ws.global_chat_history == [])

# ---------- 9. 图谱 ----------
ws = fresh()
res = GraphExtractResult(
    nodes=[
        GraphNode(node_id="p_linwen", node_type="person", name="林木工", desc="木工"),
        GraphNode(node_id="c_c001", node_type="clue", name="台灯电线", desc="新鲜勒痕"),
    ],
    edges=[GraphEdge(source="p_linwen", target="c_c001", rel_type="持有")],
)
first = ws.add_graph(res)
check("首次入图 2节点1边", first == (2, 1), str(first))
check("重复入图去重", ws.add_graph(res) == (0, 0))
nodes, edges = ws.graph_view("npc_01")
check("未公示的线索节点隐藏", len(nodes) == 1 and len(edges) == 0, f"{len(nodes)}/{len(edges)}")
ws.public_clues.append("c001")
nodes, edges = ws.graph_view("npc_01")
check("公示后节点可见", len(nodes) == 2 and len(edges) == 1, f"{len(nodes)}/{len(edges)}")
nodes, edges = ws.graph_view("killer_01", secret_allow=True)
check("secret_allow 看全图", len(nodes) == 2 and len(edges) == 1)

# ---------- 10. DM 播报 ----------
ws = fresh()
dm = DMAgent(ws)
n1 = dm.phase_narration()
check("开场播报含第一幕", "第一幕" in n1 and "DM" in n1, n1[:30].replace("\n", " "))
check("播报不重复下发（阶段旁白可重播，剧本片段不行）", "剧本下发" not in dm.phase_narration())
ws.next_phase()
check("换阶段后有第二幕", "第二幕" in dm.phase_narration())
ws.public_clues.append("c001")
check("线索播报带地点", "书房" in dm.announce_clue("c001"), dm.announce_clue("c001"))

# ---------- 11. schema ----------
r = ReflectResult.model_validate_json('{"score":3,"suggestion":"含糊点","revised_content":null}')
check("ReflectResult 接受 null", r.revised_content is None and r.score == 3)
j2 = JudgeResult.model_validate_json('{"pass_check": false, "reason": "泄露"}')
check("JudgeResult 解析 bool", j2.pass_check is False)
s = MemorySummaryResult.model_validate_json('{"summary_text":"摘要","key_points":["a"]}')
check("MemorySummaryResult 解析", s.key_points == ["a"])
pa = PlayerAction(action="vote", target="killer_01")
check("PlayerAction 结构", pa.action == "vote" and pa.target == "killer_01")
check("ActionCheck 结构", ActionCheck(allowed=False, reason="x").allowed is False)
try:
    PlayerAction(action="dance")
    bad = False
except Exception:
    bad = True
check("PlayerAction 拒绝非法动作", bad)

# ---------- 12. 剧本校验 ----------
issues = script_check.check_file(BASE / "sample_script.yaml")
errs = [str(i) for i in issues if i.level == "error"]
check("示例剧本无 error", not errs, "; ".join(errs))

BAD = {
    "meta": {"name": "坏剧本", "phase_lines": {"act1": "x"}},
    "characters": {
        "a": {"name": "甲", "identity": "npc", "secret": "s", "background": "b"},
        "b": {"name": "乙", "identity": "npc", "secret": "s", "background": "b"},
    },
    "clues": {"c1": {"name": "线", "desc": "d", "place": "书房"}},
    "acts": [
        {"act_id": "x", "text": "t", "unlock": {"phase": "search"}},
        {"act_id": "x", "text": "", "unlock": {
            "phase": "不存在的阶段",
            "requires_clue": "c999",
            "events": [{"type": "dance", "target": "a"},
                       {"type": "asked", "target": "ghost"},
                       {"type": "clue_shown", "target": "c777"}],
        }, "on_unlock": [{"target": "ghost", "say": "x"}]},
    ],
    "endings": {},
}
bad_issues = script_check.validate_script(BAD)
bad_text = " ".join(i.msg for i in bad_issues if i.level == "error")
check("零凶手被拦", "至少要有一个凶手" in bad_text, bad_text[:60])
check("act_id 重复被拦", "act_id 重复" in bad_text)
check("未知阶段被拦", "未知阶段" in bad_text)
check("未知事件类型被拦", "asked" in bad_text)
check("事件角色不存在被拦", "ghost" in bad_text)
check("事件线索不存在被拦", "c777" in bad_text)
check("requires_clue 不存在被拦", "c999" in bad_text)
check("on_unlock 角色不存在被拦", "on_unlock" in bad_text or "ghost" in bad_text)
check("phase_lines 阶段名被拦", "未知阶段" in bad_text)
check("缺结局只报警告", not any("endings" in i.msg and i.level == "error" for i in bad_issues))

# ---------- 13. 存档读档 ----------
ws = fresh()
ws.phase = "public_chat"
cid, _ = ws.search_clue("走廊")
ws.show_clue(cid)
ws.record_ask("npc_02", "你下楼了吗")
ws.emit("custom", "npc_01")
ws.world_facts.append("全场都知道的事")
ws.agent_facts["npc_02"] = ["你的私事"]
ws.add_graph(GraphExtractResult(
    nodes=[GraphNode(node_id="p_a", node_type="person", name="甲", desc="d")],
    edges=[],
))
ws.say("玩家", "测试一句")
raw = ws.to_dict()
blob = json.dumps(raw, ensure_ascii=False)      # 必须能进 JSON，否则 Web 存不了
ws2 = WorldState.from_dict(json.loads(blob))
check("存档可 JSON 序列化", isinstance(blob, str) and len(blob) > 100)
check("阶段/轮次恢复", ws2.phase == ws.phase and ws2.round == ws.round)
check("背包与公池恢复", ws2.player_bag == ws.player_bag and ws2.public_clues == ws.public_clues)
check("公聊恢复", ws2.global_chat_history == ws.global_chat_history)
check("质询与事件恢复", len(ws2.asks) == len(ws.asks) and len(ws2.events) == len(ws.events))
check("事实恢复", ws2.world_facts == ws.world_facts and ws2.agent_facts == ws.agent_facts)
check("图谱节点恢复", set(ws2.graph_nodes) == set(ws.graph_nodes))
check("图谱仍可查询", len(ws2.graph_view("player")) == 2)
check("读档后剧本仍可用", ws2.clues[cid]["name"] in ws2.public_clue_lines()[0])

# ---------- 14. 多人角色分配 ----------
g = new_game(BASE / "sample_script.yaml")
check("初始三个角色都由 AI 扮演", len(g.ai_roles) == 3, str(g.ai_roles))
ok, why = g.claim("p1", "npc_01")
check("可以认领 NPC 角色", ok, why)
check("认领后不再由 AI 扮演", "npc_01" not in g.ai_roles)
check("本人能查到角色", g.role_of("p1") == "npc_01")
check("能反查扮演者", g.player_of("npc_01") == "p1")
ok2, why2 = g.claim("p2", "npc_01")
check("同一角色不能被重复认领", not ok2, why2)
ok3, why3 = g.claim("p3", "killer_01")
check("凶手不开放给玩家", not ok3, why3)
ok4, _ = g.claim("p2", "npc_02")
check("第二个人认领另一个角色", ok4 and g.role_of("p2") == "npc_02")
check("AI 只剩凶手", g.ai_roles == ["killer_01"], str(g.ai_roles))

# 背包按玩家隔离
ws = fresh()
ws.search_clue("走廊", "p1")
check("线索进 p1 背包", len(ws.bag_of("p1")) == 1)
check("p2 背包仍为空", ws.bag_of("p2") == [])
cid2 = ws.bag_of("p1")[0]
check("p2 不能出示 p1 的线索", ws.show_clue(cid2, "p2") is False)
check("p1 可以出示自己的线索", ws.show_clue(cid2, "p1") is True)
check("出示后进公池", cid2 in ws.public_clues)

# 存档保留座位与各自背包
g.ws.bags["p1"] = ["c001"]
mp = g.save("saves/_mp_test.json")
g2 = Game.load(mp)
check("读档保留角色分配", g2.assign == g.assign, str(g2.assign))
check("读档保留各自背包", g2.ws.bags["p1"] == ["c001"])
check("读档后 AI 仍是凶手", g2.ai_roles == ["killer_01"], str(g2.ai_roles))
mp.unlink(missing_ok=True)

# ---------- 15. 线索分配 / DM 发放 / 隐藏规则 ----------
ws = WorldState()
ws.load_yaml_script(BASE / "sample_auto.yaml")
check("规则读入剧本", ws.rules["max_private_clues"] == 3 and ws.rules["hide_rounds"] == 1,
      str(ws.rules))
check("开局预分配三条", sum(len(v) for v in ws.role_clues.values()) == 3,
      str(ws.role_clues))
check("药瓶在白露手里", "c001" in ws.bag_of("bailu"))
check("私密线索默认 private", ws.vis_of("c004") == "private")
ws.clues["_tmp_scene"] = {"name": "临时物证", "desc": "d", "place": "走廊"}
check("没写 vis 的场景线索默认 must_public", ws.vis_of("_tmp_scene") == "must_public")
ws.clues["_tmp_secret"] = {"name": "临时私事", "desc": "d", "holder": "bailu"}
check("没写 vis 但指定了 holder 默认 private", ws.vis_of("_tmp_secret") == "private")
check("read 阶段没有到点线索", ws.due_clues() == [], str(ws.due_clues()))

ws.phase = "search"
check("进搜证后 DM 到点两条", set(ws.due_clues()) == {"c003", "c007"}, str(ws.due_clues()))
check("DM 公示进公池", ws.release_clue("c003", "all") and "c003" in ws.public_clues)
check("同一条不重复发", ws.release_clue("c003", "all") is False)
check("DM 私下递给角色", ws.release_clue("c008", "linke") and "c008" in ws.bag_of("linke"))
check("递出后不再出现在待发列表", "c008" not in ws.due_clues())

ws2 = WorldState()
ws2.load_yaml_script(BASE / "sample_auto.yaml")
ws2.phase = "search"
cid_req, _ = ws2.request_clue("p1", "厨房")
check("按地点索要到厨房线索", cid_req == "c009", str(cid_req))
check("索要记录留档", ws2.clue_requests[-1]["cid"] == "c009")
cid_none, why = ws2.request_clue("p1", "前台")
check("超出每轮配额被拒", cid_none is None and why == "quota", str(why))

ws3 = WorldState()
ws3.load_yaml_script(BASE / "sample_auto.yaml")
ws3.round = 2
forced = {x["cid"] for x in ws3.force_publish_expired()}
check("压不住的线索第二轮被强制公开", {"c001", "c006"} <= forced, str(forced))
check("可私藏的线索不被强制", "c004" not in forced, str(forced))
check("强制公开后进公池", "c001" in ws3.public_clues)

ws4 = WorldState()
ws4.clues = {f"x{i}": {"name": f"X{i}", "desc": "d", "vis": "private"} for i in range(5)}
ws4.rules["max_private_clues"] = 2
for i in range(5):
    ws4.give_clue(f"x{i}", "p1")
out = ws4.force_publish_expired()
check("私藏超量强制公开三条", len(out) == 3, str(len(out)))
check("最老的先进公池", "x0" in ws4.public_clues and "x4" not in ws4.public_clues)

jj2 = JudgeAgent()
ws5 = WorldState()
ws5.load_yaml_script(BASE / "sample_auto.yaml")
check("read 阶段不能问 DM", not jj2.check("request_clue", ws5).allowed)
ws5.phase = "search"
check("搜证阶段可以问 DM", jj2.check("request_clue", ws5, actor="p1").allowed)
ws5.clue_requests.append({"round": ws5.round, "actor": "p1", "text": "", "cid": None})
check("配额用完被裁判拦", not jj2.check("request_clue", ws5, actor="p1").allowed)

ws6 = WorldState.from_dict(json.loads(json.dumps(ws3.to_dict(), ensure_ascii=False)))
check("存档保留 DM 发放记录", ws6.dm_released == ws3.dm_released)
check("存档保留线索到手轮次", ws6.clue_holds == ws3.clue_holds)
check("存档保留规则", ws6.rules == ws3.rules)

g3 = new_game(BASE / "sample_auto.yaml")
check("认领前药瓶在白露背包", "c001" in g3.ws.bag_of("bailu"))
g3.claim("p1", "bailu")
check("认领后线索跟着转给玩家", "c001" in g3.ws.bag_of("p1"))
check("原角色背包被清空", "bailu" not in g3.ws.bags)

# 剧本校验能挡住错误的分配字段
bad_script = {
    "meta": {"name": "坏本", "mode": "auto", "rules": {"max_private_clues": -1}},
    "characters": {"a": {"name": "甲", "identity": "killer", "secret": "s", "background": "b"}},
    "clues": {"c1": {"name": "线索", "desc": "d", "place": "书房",
                     "vis": "secret", "holder": "nobody",
                     "dm": {"round": 1, "phase": "nowhere", "to": "ghost"}}},
    "acts": [{"act_id": "a1", "text": "x", "unlock": {"phase": "read"}}],
}
issues_text = "\n".join(str(i) for i in script_check.validate_script(bad_script))
check("非法 vis 被校验拦下", "vis" in issues_text)
check("不存在的 holder 被拦下", "holder" in issues_text)
check("不存在的 dm.to 被拦下", "dm.to" in issues_text)
check("非法 dm.phase 被拦下", "dm.phase" in issues_text)
check("负数规则被拦下", "rules.max_private_clues" in issues_text)

print("\n" + "=" * 44)
if FAILS:
    print(f"{len(FAILS)} 项失败：{FAILS}")
    sys.exit(1)
print("全部通过（未调用任何 API）")
