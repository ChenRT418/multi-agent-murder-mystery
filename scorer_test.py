"""评分模块回归测试（纯规则，零模型调用）。"""
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_score_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "s.db")
os.environ["MM_MEDIA_DIR"] = os.path.join(_TMP, "media")

sys.path.insert(0, str(Path(__file__).parent))
import scorer
import memory_store
import script_db

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


def make_ws():
    ws = memory_store.WorldState()
    ws.load_yaml_script(Path(__file__).parent / "剧本1.yaml")
    return ws


# ---------- 基础：真凶被投出 ----------
ws = make_ws()
names = {c: ws.agents[c]["name"] for c in ws.agents}
ws.public_clues = ["clue_01", "clue_02"]
ws.global_chat_history = [
    {"speaker": names["hikari"], "content": "黏土寺庙的裂缝很可疑"},
    {"speaker": names["hikari"], "content": "带血的鞭子是谁的"},
]
ws.asks = [{"asker": "hikari", "target": "kinta", "question": "q"}]
ws.votes = {"hikari": "shimizu", "kinta": "hikari", "shimizu": "hikari",
            "tsuchimikado": "shimizu", "kuchiki": "shimizu"}
ws.goal_results = [{"character": "hikari", "goal": "g1", "done": True},
                   {"character": "hikari", "goal": "g2", "done": False}]
res = ws.reveal()

cards = scorer.rule_scores(ws, res)
check("每角色一张卡", len(cards) == len(ws.agents), len(cards))
by = {c["role_id"]: c for c in cards}
check("投票命中真凶得满分", by["hikari"]["dims"]["推理"] == 100.0,
      by["hikari"]["dims"]["推理"])
check("线索引用有分", by["hikari"]["dims"]["线索"] > 0, by["hikari"]["dims"]["线索"])
check("任务达成1/2=50", by["hikari"]["dims"]["任务"] == 50.0, by["hikari"]["dims"]["任务"])
check("无任务数据时为None", by["kinta"]["dims"]["任务"] is None, by["kinta"]["dims"]["任务"])
check("判据含线索条数", "公开线索" in by["hikari"]["reasons"]["线索"])
check("总分在0-100", all(0 <= c["total"] <= 100 for c in cards))
check("加权忽略未评维度",
      by["kinta"]["total"] == scorer._weighted_total(by["kinta"]["dims"]))
check("rule_scores 自带名次(1..n)",
      sorted(c["rank"] for c in cards) == list(range(1, len(cards) + 1)),
      [c.get("rank") for c in cards])

# ---------- 真凶视角：成功隐藏 ----------
ws2 = make_ws()
ws2.votes = {"hikari": "shimizu", "kinta": "hikari", "shimizu": "hikari",
             "tsuchimikado": "hikari", "kuchiki": "hikari"}
res2 = ws2.reveal()
cards2 = {c["role_id"]: c for c in scorer.rule_scores(ws2, res2)}
check("真凶逃脱结局", res2["ending_key"] == "miss_killer", res2["ending_key"])
check("凶手隐藏得高分", cards2["shimizu"]["dims"]["推理"] >= 80,
      cards2["shimizu"]["dims"]["推理"])
check("凶手判据说明隐藏", "隐藏" in cards2["shimizu"]["reasons"]["推理"],
      cards2["shimizu"]["reasons"]["推理"])

# ---------- 真凶被投出 ----------
ws3 = make_ws()
ws3.votes = {"hikari": "shimizu", "kinta": "shimizu", "shimizu": "hikari",
             "tsuchimikado": "shimizu", "kuchiki": "shimizu"}
res3 = ws3.reveal()
cards3 = {c["role_id"]: c for c in scorer.rule_scores(ws3, res3)}
check("真凶被投出低分", cards3["shimizu"]["dims"]["推理"] <= 25,
      cards3["shimizu"]["dims"]["推理"])
check("真凶被投出判据", "被投出" in cards3["shimizu"]["reasons"]["推理"])

# ---------- 排名 ----------
ranked = scorer.rank(scorer.rule_scores(ws, res))
check("排名从1开始", ranked[0]["rank"] == 1)
check("排名按总分降序",
      all(ranked[i]["total"] >= ranked[i + 1]["total"] for i in range(len(ranked) - 1)))

# ---------- 存储与读取 ----------
db = script_db.ScriptDB(Path(os.environ["MM_SCRIPT_DB"]))
n = db.save_scores("room1", ranked, script_id="s1", llm_used=False)
check("保存评分卡", n == len(ranked), n)
got = db.scores_of("room1")
check("读回相同数量", len(got) == len(ranked))
check("读回含维度明细", isinstance(got[0].get("dims"), dict) and got[0]["dims"])
check("读回含判据", isinstance(got[0].get("reasons"), dict))
check("读回按名次排序", [g["rank"] for g in got] == sorted(g["rank"] for g in got))
db.save_scores("room1", ranked[:2])
check("重复保存覆盖不累加", len(db.scores_of("room1")) == 2, len(db.scores_of("room1")))

# ---------- 空数据不崩 ----------
ws4 = make_ws()
cards4 = scorer.rule_scores(ws4, {})
check("无投票也能评分", len(cards4) == len(ws4.agents))
killers4 = set(ws4.killer_ids())
check("无投票时非凶手推理为0",
      all(c["dims"]["推理"] == 0 for c in cards4 if c["role_id"] not in killers4))
check("无投票时真凶按未被投出计", all(
    c["dims"]["推理"] == 100 for c in cards4 if c["role_id"] in killers4))

# ---------- 凶手卡加权（警察 2 票）----------
ws5 = make_ws()
ws5.vote_weights = {"hikari": 2}
ws5.ballots = {
    "shimizu": {"hikari": True, "kinta": False, "tsuchimikado": False,
                "kuchiki": False},
    "kinta": {"hikari": True, "shimizu": True, "tsuchimikado": True,
              "kuchiki": False},
}
ws5.votes = {"hikari": "shimizu", "kinta": "kinta", "shimizu": "kinta",
             "tsuchimikado": "kinta", "kuchiki": "shimizu"}
ws5.nominees = ["shimizu", "kinta"]
res5 = ws5.reveal()
cards5 = scorer.rule_scores(ws5, res5)
by5 = {c["role_id"]: c for c in cards5}
# 凶手 shimizu 未被投出（kinta 4 票加权胜出）；加权：2/5 票 -> 100-24=76；
# 人头：1/4 人 -> 100-15=85；加权分 76 证明按权重算
check("凶手卡按加权票算分（2/5 -> 76）",
      by5["shimizu"]["dims"]["推理"] == 76.0, by5["shimizu"]["dims"]["推理"])
check("凶手卡保留人头数 yes_heads=1",
      by5["shimizu"]["raw"].get("yes_heads") == 1,
      by5["shimizu"]["raw"])
check("加权后 kinta 被投出",
      res5.get("voted_list") == ["kinta"], res5.get("voted_list"))

print(f"\n{ok}/{total} passed")
raise SystemExit(0 if ok == total else 1)