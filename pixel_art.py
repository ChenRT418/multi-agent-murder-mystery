"""像素立绘生成器：把剧本里的 appearance 描述转成 48×64 的半身像素图。

不调任何模型，纯规则 + 哈希：
    parse_appearance("34 岁女性，齐肩黑发挽在耳后，细框眼镜，米色针织衫")
    -> {"skin":..., "hair":..., "style":"bob", "top":..., "glasses":True}
    render(seed, spec) -> PNG bytes

前端用 image-rendering: pixelated 放大到 96 高，边缘保持硬像素。
"""
import hashlib
import re
import struct
import zlib
from typing import Dict, Tuple

W, H = 48, 64
Color = Tuple[int, int, int, int]
CLEAR: Color = (0, 0, 0, 0)

SKINS = [(232, 195, 158, 255), (217, 169, 124, 255), (198, 139, 95, 255), (166, 111, 74, 255)]
HAIRS = [(27, 27, 31, 255), (58, 42, 34, 255), (92, 64, 51, 255),
         (120, 120, 128, 255), (201, 194, 184, 255)]
TOPS = {
    "黑": (34, 37, 43, 255), "米": (203, 177, 138, 255), "深蓝": (44, 63, 92, 255),
    "卡其": (185, 155, 110, 255), "灰": (74, 79, 87, 255), "深色": (47, 58, 63, 255),
    "白": (222, 222, 214, 255), "棕": (110, 78, 56, 255),
}
PANTS = (48, 52, 60, 255)
EYE = (32, 30, 34, 255)
MOUTH = (150, 96, 88, 255)
SHADOW = (0, 0, 0, 46)


def _seed(s: str) -> int:
    return int(hashlib.md5(s.encode("utf-8")).hexdigest()[:8], 16)


def parse_appearance(text: str, seed: str = "") -> Dict:
    """从中文描述里抽颜色与发型。抽不到就用 seed 稳定兜底。"""
    t = text or ""
    h = _seed(seed or t)

    if "黝黑" in t or "黑" in t and "皮肤" in t:
        skin = SKINS[3]
    elif "白" in t and ("皮肤" in t or "苍白" in t):
        skin = SKINS[0]
    else:
        skin = SKINS[h % 2]

    if "花白" in t or "白头发" in t:
        hair = (201, 194, 184, 255)
    elif "黑发" in t or "黑" in t:
        hair = HAIRS[0]
    elif "棕" in t:
        hair = HAIRS[2]
    else:
        hair = HAIRS[h % 3]

    if "马尾" in t:
        style = "ponytail"
    elif "齐肩" in t:
        style = "bob"
    elif "寸头" in t:
        style = "buzz"
    elif "短发" in t:
        style = "short"
    else:
        style = "short" if h % 2 else "bob"

    # 只认"颜色 + 衣物"，否则"齐肩黑发"里的"黑"会被当成黑衣服
    top = (58, 62, 72, 255)
    m = re.search(r"(深蓝|卡其|黑|米|灰|白|棕)色?(衬衫|针织衫|围裙|风衣|夹克|外套|上衣|毛衣)", t)
    if m:
        top = TOPS.get(m.group(1), top)

    return {
        "skin": skin, "hair": hair, "style": style, "top": top,
        "glasses": ("眼镜" in t),
        "apron": ("围裙" in t),
        "scarf": ("领" in t and "衣领" not in t) or ("风衣" in t),
        "female": ("女性" in t or "女" in t),
    }


# ---------------- 画布 ----------------
class Canvas:
    def __init__(self):
        self.px = [[CLEAR for _ in range(W)] for _ in range(H)]

    def rect(self, x0, y0, x1, y1, c):
        for y in range(max(0, y0), min(H, y1)):
            for x in range(max(0, x0), min(W, x1)):
                self.px[y][x] = c

    def px_set(self, x, y, c):
        if 0 <= x < W and 0 <= y < H:
            self.px[y][x] = c

    def blend(self, x0, y0, x1, y1, c):
        """半透明叠加，用来做阴影。"""
        for y in range(max(0, y0), min(H, y1)):
            for x in range(max(0, x0), min(W, x1)):
                if self.px[y][x][3] == 0:
                    continue
                a = c[3] / 255
                r, g, b, _ = self.px[y][x]
                self.px[y][x] = (int(r * (1 - a) + c[0] * a),
                                 int(g * (1 - a) + c[1] * a),
                                 int(b * (1 - a) + c[2] * a), 255)


def draw(seed: str, spec: Dict) -> "Canvas":
    c = Canvas()
    skin, hair, top = spec["skin"], spec["hair"], spec["top"]
    style = spec["style"]
    dark = (max(0, top[0] - 22), max(0, top[1] - 22), max(0, top[2] - 22), 255)
    light = (min(255, top[0] + 26), min(255, top[1] + 26), min(255, top[2] + 26), 255)

    # ---- 身体：肩宽收腰 ----
    for i, y in enumerate(range(34, H)):
        half = 13 + min(i // 4, 5)
        c.rect(24 - half, y, 24 + half, y + 1, top)
    c.blend(9, 34, 39, 36, (0, 0, 0, 55))          # 肩线阴影

    # ---- 手臂：略深一档，和躯干分开 ----
    c.rect(8, 37, 14, 59, dark)
    c.rect(34, 37, 40, 59, dark)
    c.rect(8, 37, 14, 39, top)
    c.rect(34, 37, 40, 39, top)

    # ---- 脖子 ----
    c.rect(21, 29, 27, 35, skin)
    c.blend(21, 31, 27, 35, (0, 0, 0, 45))

    # ---- 头：收窄一点，别是方块脸 ----
    c.rect(16, 9, 32, 30, skin)
    c.rect(17, 8, 31, 31, skin)
    c.rect(15, 11, 16, 28, skin)                   # 左耳
    c.rect(32, 11, 33, 28, skin)
    c.blend(15, 22, 18, 31, SHADOW)                # 颧骨
    c.blend(30, 22, 33, 31, SHADOW)

    # ---- 头发 ----
    if style == "bob":
        c.rect(14, 7, 34, 15, hair)
        c.rect(14, 15, 18, 27, hair)
        c.rect(30, 15, 34, 27, hair)
        c.rect(17, 14, 20, 18, hair)               # 侧刘海
        c.rect(28, 14, 31, 18, hair)
    elif style == "ponytail":
        c.rect(15, 7, 33, 14, hair)
        c.rect(15, 14, 18, 20, hair)
        c.rect(30, 14, 33, 20, hair)
        c.rect(33, 13, 37, 18, hair)
        c.rect(35, 18, 40, 33, hair)
        c.rect(38, 33, 41, 38, hair)
    elif style == "buzz":
        c.rect(16, 8, 32, 13, hair)
        c.rect(15, 12, 17, 17, hair)
        c.rect(31, 12, 33, 17, hair)
    else:  # short
        c.rect(15, 7, 33, 14, hair)
        c.rect(15, 12, 17, 19, hair)
        c.rect(31, 12, 33, 19, hair)
        c.rect(20, 6, 24, 9, hair)                 # 碎发
        c.rect(27, 6, 30, 8, hair)

    # ---- 五官 ----
    c.rect(18, 17, 22, 18, hair)                   # 眉
    c.rect(26, 17, 30, 18, hair)
    c.rect(18, 19, 21, 22, (250, 250, 250, 255))   # 眼白
    c.rect(26, 19, 29, 22, (250, 250, 250, 255))
    c.rect(19, 19, 21, 22, EYE)
    c.rect(27, 19, 29, 22, EYE)
    c.rect(24, 21, 25, 25, (0, 0, 0, 26))          # 鼻影
    c.rect(21, 28, 27, 29, MOUTH)
    c.px_set(24, 29, (120, 70, 66, 255))

    if spec["glasses"]:
        frame = (28, 28, 32, 255)
        c.rect(17, 18, 22, 23, frame)
        c.rect(18, 19, 21, 22, (200, 220, 235, 70))
        c.rect(26, 18, 31, 23, frame)
        c.rect(27, 19, 30, 22, (200, 220, 235, 70))
        c.rect(22, 19, 26, 20, frame)

    # ---- 衣领：小 V 领，只露一点脖子 ----
    for i in range(4):
        y = 33 + i
        w = 1 + i // 3
        c.rect(24 - w, y, 25 + w, y + 1, skin)
    c.rect(23, 36, 26, 37, (0, 0, 0, 45))          # 领口阴影

    if spec["apron"]:
        c.rect(15, 36, 33, H, (38, 48, 62, 255))
        c.rect(21, 36, 22, 44, (28, 36, 48, 255))
        c.rect(27, 36, 28, 44, (28, 36, 48, 255))
    elif spec["scarf"]:
        c.rect(17, 33, 31, 37, (156, 146, 132, 255))
        c.rect(22, 36, 26, 50, (146, 136, 122, 255))
    else:
        c.rect(17, 33, 19, 44, light)              # 门襟线
        c.rect(30, 33, 32, 44, dark)

    # ---- 描边：把透明邻居填成深色，边缘才立得住 ----
    outline = (16, 18, 22, 255)
    src = [row[:] for row in c.px]
    for y in range(H):
        for x in range(W):
            if src[y][x][3] == 0:
                continue
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < W and 0 <= ny < H and src[ny][nx][3] == 0:
                    c.px[ny][nx] = outline
    return c


def render(seed: str, spec: Dict) -> bytes:
    return _png(draw(seed, spec).px)


def _png(rows) -> bytes:
    raw = bytearray()
    for y in range(H):
        raw.append(0)
        for x in range(W):
            raw.extend(rows[y][x])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + chunk(b"IEND", b""))


def render_character(cid: str, appearance: str) -> bytes:
    return render(cid, parse_appearance(appearance, cid))
