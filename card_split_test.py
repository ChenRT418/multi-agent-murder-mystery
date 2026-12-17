"""线索卡拼图分割回归测试（默认不调用大模型）。

跑法：python card_split_test.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="mm_cards_"))
os.environ["MM_MEDIA_DIR"] = str(TMP / "media")
os.environ.setdefault("MM_REFEREE_RULES", str(TMP / "rules.yaml"))
os.environ.setdefault("MM_REFEREE_CASES", str(TMP / "cases.jsonl"))
os.environ.setdefault("MM_REFEREE_SKILL_PROJECT", str(TMP / "skill" / "SKILL.md"))
os.environ.setdefault("MM_REFEREE_SKILL", str(TMP / "user_skill" / "SKILL.md"))
sys.path.insert(0, str(BASE))

import cv2                                                            # noqa: E402
import yaml                                                           # noqa: E402
import card_split as cs                                                # noqa: E402
import media_store                                                     # noqa: E402

FAILS = []
SHEET = BASE / "fixtures" / "card_sheet.jpg"


def check(name, cond, extra=""):
    if cond:
        print(f"PASS {name}")
    else:
        print(f"FAIL {name}  [{extra}]")
        FAILS.append(name)


data = SHEET.read_bytes()
check("测试拼图存在", SHEET.exists() and len(data) > 10000)

# ---------- 1. 外框检测与阅读顺序 ----------
img = cs.decode_image(data)
boxes = cs.detect_boxes(img)
check("切出 8 张卡", len(boxes) == 8, str(len(boxes)))
check("按先行后列排序", boxes[0][0] < boxes[1][0] and boxes[2][1] < boxes[5][1],
      str(boxes))
widths = [b[2] for b in boxes]
check("框尺寸基本一致（无碎块）", min(widths) > 300 and max(widths) < 620,
      str(widths))
check("没有整页大框", all(b[2] < img.shape[1] * 0.9 for b in boxes))

# ---------- 2. 自动摆正 ----------
local = cs.split_sync(data, use_vl=False)
rots = [c["rotated"] for c in local["cards"]]
check("横放卡顺时针转正", rots[:2] == ["cw90", "cw90"], str(rots))
check("竖卡不乱转", rots[2:] == ["none"] * 6, str(rots[2:]))
for c in local["cards"]:
    h, w = c["image"].shape[:2]
    check(f"第 {c['index']} 张摆正后为竖版", h > w, f"{w}x{h}")
    check(f"第 {c['index']} 张可编码 JPEG", len(c["jpeg"]) > 2000)

# ---------- 3. 等分网格兜底 ----------
grid = cs.detect_boxes(img, grid=(3, 3))
check("无边框时可等分 3x3", len(grid) == 9, str(len(grid)))
check("等分框都在图内", all(0 <= b[0] and b[0] + b[2] <= img.shape[1] and
                       0 <= b[1] and b[1] + b[3] <= img.shape[0] for b in grid))

# ---------- 4. 分类与 DM 发放计划 ----------
ocrs = [
    {"number": "7", "name": "铁锯", "desc": "阵营转换：你成为鬼阵营玩家",
     "kind": "internal", "place": "后院"},
] + [{"number": str(i), "name": f"线索{i}", "desc": "卡面内容",
      "kind": "clue", "place": "书房"} for i in range(1, 8)]
assets = [f"m{i:010d}" for i in range(8)]
clues = cs.build_clues(local["cards"], ocrs, assets,
                       holder_ids=["bailu", "ahai"])
check("每卡一条线索", len(clues) == 8, str(len(clues)))
check("内部卡被封存", clues["cs01"]["sealed"] is True and
      clues["cs01"]["internal"] is True and clues["cs01"]["vis"] == "private")
check("内部卡不排 DM 发放", "dm" not in clues["cs01"])
check("内部卡不进索要池", clues["cs01"]["requestable"] is False)
check("内部卡有 holder", clues["cs01"]["holder"] in ("bailu", "ahai"))
check("普通卡都有 DM 计划", all("dm" in c for k, c in clues.items() if k != "cs01"))
check("发放轮次覆盖 1/2/按需", {c["dm"].get("round") for k, c in clues.items()
                          if k != "cs01"} >= {1, 2, None},
      str([c["dm"] for k, c in clues.items() if k != "cs01"]))
check("每张卡只挂自己的图", all(len(c["media"]) == 1 for c in clues.values()))
check("素材 id 互不重复", len({c["media"][0] for c in clues.values()}) == 8)

# ---------- 5. YAML 生成与合并 ----------
y = cs.clues_yaml(clues)
parsed = yaml.safe_load(y)
check("生成合法 YAML", isinstance(parsed, dict) and len(parsed["clues"]) == 8)
base = """meta:\n  name: 测试本\n  mode: auto\nclues:\n  cs01:\n    name: 原有线索\ncharacters:\n  bailu:\n    name: 白露\n"""
merged = yaml.safe_load(cs.merge_yaml(base, clues))
check("合并保留原有字段", merged["meta"]["name"] == "测试本" and
      "bailu" in merged["characters"])
check("合并保留旧线索", merged["clues"]["cs01"]["name"] == "原有线索")
check("新线索换 id 不覆盖", len(merged["clues"]) == 9, str(len(merged["clues"])))
check("空编辑框直接给 clues", yaml.safe_load(cs.merge_yaml("", clues))["clues"])
check("非 YAML 文本追加不炸", "clues:" in cs.merge_yaml("一段杂乱素材文字", clues))


# ---------- 6. 假 VL 客户端：JSON 解析 ----------
class FakeCompletions:
    async def create(self, **kw):
        class R:
            choices = [type("C", (), {"message": type("M", (), {
                "content": "```json\n{\"number\":\"4\",\"name\":\"蓝颜料\",\"desc\":\"颜料少了\",\"kind\":\"clue\",\"place\":\"后院\"}\n```"})()})()]
        return R()


class FakeClient:
    chat = type("Chat", (), {"completions": FakeCompletions()})()


async def t_ocr():
    d = await cs.read_card(local["cards"][0]["image"], llm_client=FakeClient())
    check("VL 输出 JSON 可解析", d.get("number") == "4" and d.get("name") == "蓝颜料", str(d))
    check("VL kind 归类", d.get("kind") == "clue")

    result = await cs.split_sheet(data, name="寺庙线索卡.jpg", use_vl=False,
                                  register=True, holder_ids=["bailu", "ahai"])
    check("不调模型也能制卡", result["count"] == 8 and result["vl_used"] is False)
    check("8 张卡各自入库", len(result["assets"]) == 8)
    check("素材文件真实存在", all((media_store.MEDIA_DIR / media_store.get(a["id"])["file"]).exists()
                            for a in result["assets"]))
    check("返回 YAML 可解析", len(yaml.safe_load(result["yaml"])["clues"]) == 8)
    check("结果含封存统计", result["internal_count"] == 0)


asyncio.run(t_ocr())

print()
if FAILS:
    print(f"{len(FAILS)} 项失败：{FAILS}")
    sys.exit(1)
print("全部通过（拼图分割 / 摆正 / 分类 / 发放计划 / YAML / 素材入库）")
