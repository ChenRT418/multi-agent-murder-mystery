"""Word/文本 → 逐条线索裁切 回归测试（纯本地，不调模型、不联网）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import doc_clue_split as dcs

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


SAMPLE = """二、线索表
共 25 条线索，顺序固定
第一批次
1、你来到寺庙后院，工人对你露出诡异的笑
2、你来到二层平台，发现一滩蓝紫液体
7、你从后院找到一把铁锹
（阵营转换——你觉得他死有余辜，成为鬼阵营的玩家）
第二批次
11、红蚂蚁围聚在液体周围
第三批次
17、一封未烧尽的家信
（阵营转换——你决定放弃指认，成为鬼阵营玩家）
第四批次
23、你决定将真凶指认出局，重新成为人阵营玩家。注意：真凶即使抽到也依然是鬼阵营
25、你再次质问罢工工人
三、故事真相
……这里的内容不应被裁成线索
"""

clues = dcs.split_doc(SAMPLE)

check("裁出条数=7（编号1/2/7/11/17/23/25）", len(clues) == 7, len(clues))
check("编号取手册原号（clue07存在）", "clue07" in clues)
check("故事真相段没被裁进来", all("故事真相" not in (c.get("doc") or "") for c in clues.values()))
check("批次1=3条", sum(1 for c in clues.values() if (c.get("dm") or {}).get("round") == 1) == 3)
check("批次4=2条", sum(1 for c in clues.values() if (c.get("dm") or {}).get("round") == 4) == 2)

camps = {cid: c for cid, c in clues.items() if c.get("camp_change")}
check("识别3张阵营卡", len(camps) == 3, list(camps))
check("线索7转鬼", camps.get("clue07", {}).get("camp_change", {}).get("to") == "ghost")
check("线索17转鬼", camps.get("clue17", {}).get("camp_change", {}).get("to") == "ghost")
check("线索23转人且真凶免疫",
      camps.get("clue23", {}).get("camp_change", {}).get("to") == "human"
      and camps.get("clue23", {}).get("camp_change", {}).get("exempt_killer") is True)
check("阵营卡标为内部", all(c.get("internal") for c in camps.values()))
check("阵营提示不残留在正文",
      all("阵营转换" not in (c.get("doc") or "") for c in camps.values()))

merged = dcs.merge_yaml("meta:\n  name: 测试本\n  rounds: 4\ncharacters: {}\n", clues, replace=True)
check("merge_yaml 保留原 meta", "测试本" in merged)
check("merge_yaml 含 clues", "clues:" in merged)

# ---- 格式二：PDF 组织者手册「第N阶段来源:内容（提示）」----
STAGE_SAMPLE = """爱幼妇产医院第一阶段陈杰办公室:玉湖村洪灾前发生灵异事件,疑似有人作怪。
(指向曾有人施展邪术)
爱幼妇产医院第一阶段陈杰办公室:村民受人蛊惑抓出女人活活烧死祭祀。
(指向陈小倩被祭祀)
爱幼妇产医院第二阶段多嘴的高猫:王晶离开当天护士换输液瓶。(指向下药)
爱幼妇产医院第一阶段陈杰办公室:幻颜术只有女子可学,修炼需吸取精血。
"""
fmt2, c2 = dcs.split_doc_auto(STAGE_SAMPLE, header="爱幼妇产医院")
check("自动识别 stage 格式", fmt2 == "stage", fmt2)
check("stage 裁出4条", len(c2) == 4, len(c2))
check("阶段→轮次", all((c.get("dm") or {}).get("round") == 1
                     for cid, c in c2.items() if cid in ("clue01", "clue02", "clue04")))
check("来源→place", c2["clue01"]["place"] == "陈杰办公室")
check("阶段格式跳过流程行", "环节解释" not in str(c2))
# 极短碎片被过滤
fmt3, c3 = dcs.split_doc_auto("第一阶段甲:短。\n第一阶段乙:这是一条足够长的正常线索正文内容。", header=None)
check("过滤极短断行碎片", len(c3) == 1, len(c3))

print(f"\n{ok}/{total} passed")
raise SystemExit(0 if ok == total else 1)
