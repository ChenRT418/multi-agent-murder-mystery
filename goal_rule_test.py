"""目标复盘规则判定 回归测试（假模型，不联网）。

覆盖：
A. classify_rule_goal 纯函数：4 个历史误判案例 + 边界。
B. 集成：DB 剧本建房 + 故意判错的假模型 -> _review_goals 必须按规则覆盖，
   且非三类目标保持模型结论。
"""
import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import autoplay
import llm
import script_db
from main import new_game_from_db

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


C = autoplay.AutoPlay.classify_rule_goal

# ---------- A. 纯函数：历史案例 ----------
# 《示例剧本 C》run3/run4：miss_killer，角色15终局 human，阵营胜目标曾被误判通过
check("A1 角色15阵营胜 miss_killer/human -> False",
      C("在投票指认环节使你所在的阵营获胜", "you_wei_men", ["lei_yin"],
        "miss_killer", "human", True) == ("camp", False))
# 雷音：miss_killer，鬼，阵营胜目标应通过
check("A2 雷音阵营胜 miss_killer/ghost -> True",
      C("在投票指认环节带领鬼阵营取得胜利", "fang_ren", ["lei_yin"],
        "miss_killer", "ghost", True) == ("camp", True))
# 同一目标 catch_killer 时人阵营通过、鬼不通过
check("A3 阵营胜 catch_killer/human -> True",
      C("在投票指认环节使你所在的阵营获胜", "lei_yin", ["lei_yin"],
        "catch_killer", "human", True) == ("camp", True))
check("A4 阵营胜 catch_killer/ghost -> False",
      C("在投票指认环节带领鬼阵营取得胜利", "fang_ren", ["lei_yin"],
        "catch_killer", "ghost", True) == ("camp", False))
# 《示例剧本 D》run1：角色06投对角色04，发现真凶应通过（曾被误判不通过）
check("A5 角色06发现真凶 投对 -> True",
      C("发现杀死钱业的真凶", "liang_zhi", ["liang_zhi"],
        "miss_killer", "human", False) == ("find", True))
check("A6 发现真凶 投错 -> False",
      C("发现杀死钱业的真凶", "gu_dong", ["liang_zhi"],
        "catch_killer", "human", False) == ("find", False))
# 动词缺口：find 规则只认“发现”，“找到/查明”开头的同类目标曾走模型误判
check("A6a 找到真凶 投对 -> True",
      C("找到杀死钱业的真凶", "liang_zhi", ["liang_zhi"],
        "miss_killer", "human", False) == ("find", True))
check("A6b 查明凶手是谁 投错 -> False",
      C("查明杀死钱业的凶手是谁", "gu_dong", ["liang_zhi"],
        "catch_killer", "human", False) == ("find", False))
# 《示例剧本 C》发现真相类（含“凶手”）：没人投过雷音 -> 全部 False
check("A7 发现真相 投错凶手 -> False",
      C("发现火神太兵卫死亡事件的真相，如果是意外，是因为什么原因，如果是人为，凶手是谁，动机和手法分别是什么",
        "you_wei_men", ["lei_yin"], "miss_killer", "human", True) == ("find", False))
# 《示例剧本 D》run2：角色07投错（角色06），投票胜利应不通过（曾被误判通过）
check("A8 角色07投票胜利 投错 -> False",
      C("在投票指认环节取得胜利", "gu_dong", ["liang_zhi"],
        "catch_killer", "human", False) == ("vote", False))
# 黑议会拆票：卧底票投中/投错卧底（find_undercover 类）
check("A9a 找到卧底 卧底票投对 -> True",
      C("找到卧底", set(), ["角色01"], "catch_killer", "human", False,
        undercover_targets={"角色20"}, undercover_ids={"角色20"})
      == ("find_undercover", True))
check("A9b 找到卧底 卧底票投错 -> False",
      C("找到卧底", set(), ["角色01"], "catch_killer", "human", False,
        undercover_targets={"角色21"}, undercover_ids={"角色20"})
      == ("find_undercover", False))
check("A9c 查明卧底 未投卧底票 -> False",
      C("查明谁是卧底", set(), ["角色01"], "catch_killer", "human", False,
        undercover_targets=set(), undercover_ids={"角色20"})
      == ("find_undercover", False))
# 《示例剧本 D》run2：角色06投对且抓到，投票胜利应通过
check("A9 角色06投票胜利 投对+抓到 -> True",
      C("在投票指认环节取得胜利", "liang_zhi", ["liang_zhi"],
        "catch_killer", "human", False) == ("vote", True))
# 《示例剧本 D》run1：角色06投对但没抓到，投票胜利应不通过
check("A10 投票胜利 投对但没抓到 -> False",
      C("在投票指认环节取得胜利", "liang_zhi", ["liang_zhi"],
        "miss_killer", "human", False) == ("vote", False))
# 边界：没投票
check("A11 没投票 -> find False",
      C("发现杀死钱业的真凶", None, ["liang_zhi"],
        "catch_killer", "human", False) == ("find", False))
check("A12 没投票 -> vote False",
      C("在投票指认环节取得胜利", None, ["liang_zhi"],
        "catch_killer", "human", False) == ("vote", False))
# 边界：不属于三类 -> None（走模型）
check("A13 隐藏真凶身份 -> None",
      C("隐藏你的真凶身份", "fang_ren", ["lei_yin"],
        "miss_killer", "ghost", True) is None)
check("A14 找到另一个人 -> None",
      C("找到当年害死赵明煜的另一个人", "gu_dong", ["liang_zhi"],
        "catch_killer", "human", False) is None)
check("A15 隐瞒下毒 -> None",
      C("隐瞒你今天下毒的事", "liang_zhi", ["liang_zhi"],
        "catch_killer", "human", False) is None)
# 边界：无阵营剧本，(a) 阵营类不适用；但该目标仍含“投票+获胜”，按 (c) 投票胜利类算
check("A16 无阵营时阵营目标按投票类算 miss_killer -> False",
      C("在投票指认环节使你所在的阵营获胜", "lei_yin", ["lei_yin"],
        "miss_killer", "human", False) == ("vote", False))
# P1（《示例剧本 D》run3）：角色04隐藏目标曾被"发现真凶"规则误判不通过
# "不要被人发现你是杀死钱业的凶手"含"发现"+"凶手"，旧规则按投错凶手判 False；
# 凶手不可能投自己，他只得 1 票、未被识破，隐藏目标应判 True
check("A19 角色04隐藏目标 未被投出 -> hide True",
      C("不要被人发现你是杀死钱业的凶手", "gu_dong", ["liang_zhi"],
        "miss_killer", "human", False, is_killer=True, voted_out=False) == ("hide", True))
check("A20 角色04隐藏目标 被多数票投出 -> hide False",
      C("不要被人发现你是杀死钱业的凶手", "gu_dong", ["liang_zhi"],
        "catch_killer", "human", False, is_killer=True, voted_out=True) == ("hide", False))
check("A21 非凶手同款文字 -> None（仍走模型）",
      C("不要被人发现你是杀死钱业的凶手", "gu_dong", ["liang_zhi"],
        "miss_killer", "human", False, is_killer=False) is None)
# 《示例剧本 C》雷音"隐藏你的真凶身份"：凶手、未被投出 -> hide True
check("A22 雷音隐藏身份 未被投出 -> hide True",
      C("隐藏你的真凶身份", "fang_ren", ["lei_yin"],
        "miss_killer", "ghost", True, is_killer=True, voted_out=False) == ("hide", True))
# 角色04另一条隐藏目标"隐瞒你今天做的事以及你的计划"：凶手、未被投出 -> hide True
check("A23 角色04隐瞒计划 未被投出 -> hide True",
      C("隐瞒你今天做的事以及你的计划", "gu_dong", ["liang_zhi"],
        "miss_killer", "human", False, is_killer=True, voted_out=False) == ("hide", True))
# 第二处修复（《示例剧本 B》run1）：调查类目标不能匹配隐藏分类
# 角色05“查明秦沧海临死前隐藏的秘密”含“隐藏”，旧规则按隐藏类判 True；
# 它是调查目标（查明……秘密），应回 None 走模型
check("A24 查明隐藏的秘密 -> None（调查类，不匹配隐藏）",
      C("查明秦沧海临死前隐藏的秘密", "han_yulian", ["zhang_lan"],
        "miss_killer", "human", False, is_killer=True, voted_out=False) is None)
check("A25 找出隐藏的秘密 -> None",
      C("找出秦沧海隐藏的秘密", "han_yulian", ["zhang_lan"],
        "miss_killer", "human", False, is_killer=True, voted_out=False) is None)
check("A26 调查隐藏的真相 -> None",
      C("调查死者隐藏的真相", "han_yulian", ["zhang_lan"],
        "miss_killer", "human", False, is_killer=True, voted_out=False) is None)
# 强信号优先于调查开头：既含“隐藏你”又以查明开头的，仍是隐藏类
check("A27 查明真相同时隐藏你的身份 -> hide True",
      C("查明真相，同时隐藏你的身份", "han_yulian", ["zhang_lan"],
        "miss_killer", "human", False, is_killer=True, voted_out=False) == ("hide", True))
# 回归锁：旧的三条隐藏目标仍被认出（不要被人发现 / 隐藏你 / 隐瞒你）
check("A28 隐藏你仍认 hide",
      C("隐藏你的真凶身份", "fang_ren", ["lei_yin"],
        "miss_killer", "ghost", True, is_killer=True, voted_out=False) == ("hide", True))
check("A29 隐瞒你仍认 hide",
      C("隐瞒你今天做的事以及你的计划", "gu_dong", ["liang_zhi"],
        "miss_killer", "human", False, is_killer=True, voted_out=False) == ("hide", True))

# 边界：结局未知 -> 阵营/投票类不适用规则
check("A17 结局未知 -> camp None",
      C("在投票指认环节使你所在的阵营获胜", "lei_yin", ["lei_yin"],
        None, "human", True) is None)
check("A18 结局未知 -> vote False（合取条件不满足）",
      C("在投票指认环节取得胜利", "liang_zhi", ["liang_zhi"],
        None, "human", False) == ("vote", False))


# ---------- B. 集成 ----------
class _Item:
    def __init__(self, character, goal, done, reason):
        self.character, self.goal, self.done, self.reason = character, goal, done, reason

    def model_dump(self):
        return {"character": self.character, "goal": self.goal,
                "done": self.done, "reason": self.reason}


def _mock_goals(wrong):
    """wrong: {(cid, goal): (done, reason)}，故意判错的假模型；其余一律 done=True。"""
    async def _goals(sys_prompt, user_text, **_kw):
        items = []
        return type("G", (), {"items": items})()
    return _goals


async def _review_with_mock(game, votes, wrong):
    """设好投票 + 结算，用故意判错的假模型跑 _review_goals，返回 goal_results。"""
    game.ws.votes = dict(votes)
    game.ws.result = {}
    res = game.ws.reveal()
    ap = autoplay.AutoPlay(game, rounds=3, delay=0, director=None)
    # 构造假模型返回：每个目标一条，wrong 里的按错值，其余 done=True
    items = []
    for cid, c in game.ws.agents.items():
        for g in (c.get("goals") or []):
            done, reason = wrong.get((cid, g), (True, "模型：达成"))
            items.append(_Item(cid, g, done, reason))

    async def _goals(sys_prompt, user_text, **_kw):
        return type("G", (), {"items": items})()

    old = llm.do_goal_review
    llm.do_goal_review = _goals
    try:
        await ap._review_goals()
    finally:
        llm.do_goal_review = old
    return game.ws.goal_results, res


def _find(results, cid, goal_sub):
    for it in results:
        if it.get("character") == cid and goal_sub in (it.get("goal") or ""):
            return it
    return None


_tmp = tempfile.mkdtemp(prefix="mm_goalrule_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

# B1. 《示例剧本 D》run2 票型：角色04×3 / 角色06×2，catch_killer
msgs = []
game = new_game_from_db(db, "ju", out=msgs.append)
wrong_ju = {
    ("gu_dong", "发现杀死钱业的真凶"): (False, "模型：没发现"),
    ("ji_chunyan", "在投票指认环节取得胜利"): (True, "模型：角色04（4票）"),
}
results, res = asyncio.run(_review_with_mock(
    game,
    {"gu_dong": "liang_zhi", "lu_yu": "liang_zhi", "song_liaoran": "liang_zhi",
     "ji_chunyan": "gu_dong", "liang_zhi": "gu_dong"},
    wrong_ju))
check("B1 结算 catch_killer", res.get("ending_key") == "catch_killer", res)
it = _find(results, "gu_dong", "发现杀死钱业的真凶")
check("B1 角色06发现真凶被规则纠为 True",
      it and it["done"] is True and "规则判定" in it["reason"], it)
it = _find(results, "ji_chunyan", "在投票指认环节取得胜利")
check("B1 角色07投票胜利被规则纠为 False",
      it and it["done"] is False and "规则判定" in it["reason"], it)
it = _find(results, "gu_dong", "在投票指认环节取得胜利")
check("B1 角色06投票胜利规则保持 True 且理由被规则重写",
      it and it["done"] is True and "规则判定" in it["reason"]
      and "4票" not in it["reason"], it)
it = _find(results, "gu_dong", "隐瞒你今天下毒的事")
check("B1 非三类目标保持模型结论",
      it and it["done"] is True and "模型：" in it["reason"], it)

# B2. 《示例剧本 C》run3 票型：右卫门×3 / 角色15×2，miss_killer
msgs2 = []
game2 = new_game_from_db(db, "sample-c", out=msgs2.append)
wrong_xs = {
    ("fang_ren", "在投票指认环节使你所在的阵营获胜"): (True, "模型：阵营胜"),
    ("fang_ren", "发现火神太兵卫死亡事件的真相"): (True, "模型：发现了"),
}
results2, res2 = asyncio.run(_review_with_mock(
    game2,
    {"fang_ren": "you_wei_men", "zhi_hu": "you_wei_men", "zheng_ze": "you_wei_men",
     "you_wei_men": "fang_ren", "lei_yin": "fang_ren"},
    wrong_xs))
check("B2 结算 miss_killer", res2.get("ending_key") == "miss_killer", res2)
check("B2 角色15终局 human", game2.ws.camp_of("fang_ren") == "human",
      game2.ws.camps)
it = _find(results2, "fang_ren", "阵营获胜")
check("B2 角色15阵营胜被规则纠为 False",
      it and it["done"] is False and "规则判定" in it["reason"], it)
it = _find(results2, "fang_ren", "发现火神太兵卫死亡事件的真相")
check("B2 角色15发现真相被规则纠为 False（投错凶手）",
      it and it["done"] is False and "规则判定" in it["reason"], it)
it = _find(results2, "lei_yin", "带领鬼阵营取得胜利")
check("B2 雷音阵营胜规则判为 True（鬼胜）",
      it and it["done"] is True and "规则判定" in it["reason"], it)

# B3. 《示例剧本 D》run3 票型：角色06×3 / 路遇×1 / 角色04×1，miss_killer
# 角色04两条隐藏目标曾被误判：一条被"发现真凶"规则判 False，一条靠模型才判对
msgs3 = []
game3 = new_game_from_db(db, "ju", out=msgs3.append)
wrong_ju3 = {
    ("liang_zhi", "不要被人发现你是杀死钱业的凶手"): (False, "模型：被发现了"),
    ("liang_zhi", "隐瞒你今天做的事以及你的计划"): (False, "模型：没瞒住"),
}
results3, res3 = asyncio.run(_review_with_mock(
    game3,
    {"ji_chunyan": "gu_dong", "liang_zhi": "gu_dong", "song_liaoran": "gu_dong",
     "gu_dong": "lu_yu", "lu_yu": "liang_zhi"},
    wrong_ju3))
check("B3 结算 miss_killer", res3.get("ending_key") == "miss_killer", res3)
check("B3 角色04未被投出", res3.get("voted") == "gu_dong", res3)
it = _find(results3, "liang_zhi", "不要被人发现你是杀死钱业的凶手")
check("B3 角色04隐藏凶手身份被规则纠为 True",
      it and it["done"] is True and "规则判定" in it["reason"] and "未被识破" in it["reason"], it)
it = _find(results3, "liang_zhi", "隐瞒你今天做的事以及你的计划")
check("B3 角色04隐瞒计划被规则纠为 True",
      it and it["done"] is True and "规则判定" in it["reason"], it)
it = _find(results3, "lu_yu", "不要被人发现今晚你做的事情")
check("B3 路遇隐藏目标（非凶手）保持模型结论",
      it and it["done"] is True and "模型：" in it["reason"], it)
it = _find(results3, "liang_zhi", "在投票指认环节取得胜利")
check("B3 角色04投票胜利规则判 False（投错且未抓到）",
      it and it["done"] is False and "规则判定" in it["reason"], it)

# B4. 《示例剧本 C》run5 票型：角色15×3 / 右卫门×2，miss_killer
# 雷音 0 票、未被投出，隐藏身份目标应判 True；角色15阵营胜仍判 False
msgs4 = []
game4 = new_game_from_db(db, "sample-c", out=msgs4.append)
wrong_xs5 = {
    ("lei_yin", "隐藏你的真凶身份"): (False, "模型：暴露了"),
    ("fang_ren", "在投票指认环节使你所在的阵营获胜"): (True, "模型：阵营胜"),
}
results4, res4 = asyncio.run(_review_with_mock(
    game4,
    {"fang_ren": "you_wei_men", "zhi_hu": "you_wei_men", "zheng_ze": "you_wei_men",
     "you_wei_men": "fang_ren", "lei_yin": "fang_ren"},
    wrong_xs5))
check("B4 结算 miss_killer", res4.get("ending_key") == "miss_killer", res4)
it = _find(results4, "lei_yin", "隐藏你的真凶身份")
check("B4 雷音隐藏身份被规则纠为 True",
      it and it["done"] is True and "规则判定" in it["reason"], it)
it = _find(results4, "fang_ren", "阵营获胜")
check("B4 角色15阵营胜被规则纠为 False",
      it and it["done"] is False and "规则判定" in it["reason"], it)

# B5. 《示例剧本 A》run1：模型返回的 character 是名字（角色02/瑟西），不是 id；
# 规则判定必须先把名字映射回 id 再查 votes，否则写“指认了无人”。
# 票型用真实意图：角色02×5 / 卢仕安×1，catch_killer
async def _review_with_mock_names(game, votes, wrong):
    """与 _review_with_mock 相同，但假模型返回的 character 是名字。"""
    game.ws.votes = dict(votes)
    game.ws.result = {}
    res = game.ws.reveal()
    ap = autoplay.AutoPlay(game, rounds=4, delay=0, director=None)
    items = []
    for cid, c in game.ws.agents.items():
        name = c.get("name") or cid
        for g in (c.get("goals") or []):
            done, reason = wrong.get((name, g), (True, "模型：达成"))
            items.append(_Item(name, g, done, reason))

    async def _goals(sys_prompt, user_text, **_kw):
        return type("G", (), {"items": items})()

    old = llm.do_goal_review
    llm.do_goal_review = _goals
    try:
        await ap._review_goals()
    finally:
        llm.do_goal_review = old
    return game.ws.goal_results, res


msgs5 = []
game5 = new_game_from_db(db, "sample-a", out=msgs5.append)
wrong_heian = {
    ("瑟西", "在投票指认环节取得胜利"): (False, "模型：没投中"),
    ("角色02", "在投票指认环节取得胜利"): (True, "模型：胜利了"),
    ("该隐", "在投票指认环节取得胜利"): (False, "模型：没投中"),
}
results5, res5 = asyncio.run(_review_with_mock_names(
    game5,
    {"角色19": "角色01", "角色01": "角色23", "角色22": "角色01",
     "角色21": "角色01", "角色23": "角色01", "角色20": "角色01"},
    wrong_heian))
check("B5 结算 catch_killer", res5.get("ending_key") == "catch_killer", res5)
check("B5 投出角色01", res5.get("voted") == "角色01", res5)
it = _find(results5, "瑟西", "在投票指认环节取得胜利")
check("B5 瑟西（名字）投票胜利被规则纠为 True，且理由写指认了角色02",
      it and it["done"] is True and "规则判定" in it["reason"]
      and "瑟西指认了角色02" in it["reason"] and "指认了无人" not in it["reason"], it)
it = _find(results5, "角色02", "在投票指认环节取得胜利")
check("B5 角色02（名字）投票胜利被规则纠为 False，且理由写指认了卢仕安",
      it and it["done"] is False and "规则判定" in it["reason"]
      and "角色02指认了卢仕安" in it["reason"] and "指认了无人" not in it["reason"], it)
it = _find(results5, "该隐", "在投票指认环节取得胜利")
check("B5 该隐（名字）投票胜利被规则纠为 True",
      it and it["done"] is True and "规则判定" in it["reason"]
      and "该隐指认了角色02" in it["reason"], it)

# ---------- C. 多票制：vote_target 集合 ----------
check("C1 集合含凶手 -> find True",
      C("发现杀死钱业的真凶", {"liang_zhi"}, ["liang_zhi"],
        "miss_killer", "human", False) == ("find", True))
check("C2 集合不含凶手 -> find False",
      C("发现杀死钱业的真凶", {"gu_dong"}, ["liang_zhi"],
        "miss_killer", "human", False) == ("find", False))
check("C3 空集合 -> find False",
      C("发现杀死钱业的真凶", set(), ["liang_zhi"],
        "miss_killer", "human", False) == ("find", False))
check("C4 旧的字符串调用仍兼容",
      C("发现杀死钱业的真凶", "liang_zhi", ["liang_zhi"],
        "miss_killer", "human", False) == ("find", True))
check("C5 集合含凶手 + catch_some -> vote True",
      C("在投票指认环节取得胜利", {"gu_dong", "liang_zhi"}, ["liang_zhi"],
        "catch_some", "human", False) == ("vote", True))
check("C6 集合含凶手但结局 miss_all -> vote False",
      C("在投票指认环节取得胜利", {"liang_zhi"}, ["liang_zhi"],
        "miss_all", "human", False) == ("vote", False))


async def _review_with_mock_ballots(game, votes, ballots, wrong):
    """同 _review_with_mock，但先把 ballots 装进 ws：提名投错、表决投对时，
    规则判定应以表决（赞成集合）为准。"""
    game.ws.votes = dict(votes)
    game.ws.ballots = {k: dict(v) for k, v in ballots.items()}
    game.ws.result = {}
    res = game.ws.reveal()
    ap = autoplay.AutoPlay(game, rounds=3, delay=0, director=None)
    items = []
    for cid, c in game.ws.agents.items():
        for g in (c.get("goals") or []):
            done, reason = wrong.get((cid, g), (True, "模型：达成"))
            items.append(_Item(cid, g, done, reason))

    async def _goals(sys_prompt, user_text, **_kw):
        return type("G", (), {"items": items})()

    old = llm.do_goal_review
    llm.do_goal_review = _goals
    try:
        await ap._review_goals()
    finally:
        llm.do_goal_review = old
    return game.ws.goal_results, res


msgs6 = []
game6 = new_game_from_db(db, "ju", out=msgs6.append)
# 角色06提名路遇（错），但表决赞成角色04（对）；模型判“发现真凶”未达成 -> 规则应纠为 True
wrong6 = {("gu_dong", "发现杀死钱业的真凶"): (False, "模型：没投中")}
results6, res6 = asyncio.run(_review_with_mock_ballots(
    game6,
    {"gu_dong": "lu_yu", "ji_chunyan": "liang_zhi", "liang_zhi": "gu_dong",
     "lu_yu": "liang_zhi", "song_liaoran": "lu_yu"},
    {"liang_zhi": {"gu_dong": True, "ji_chunyan": True, "lu_yu": True,
                   "song_liaoran": False},
     "lu_yu": {"gu_dong": False, "ji_chunyan": False, "liang_zhi": False,
               "song_liaoran": False}},
    wrong6))
it = _find(results6, "gu_dong", "发现杀死钱业的真凶")
check("C7 提名投错但表决赞成凶手 -> 规则纠为 True",
      it and it["done"] is True and "规则判定" in it["reason"]
      and "角色06指认了角色04" in it["reason"], it)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
