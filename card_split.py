"""线索卡拼图分割：一张图里的多张卡 → 独立素材 + 独立线索 + DM 发放计划。

流程（裁判制卡 SOP，见 referee_skill/SKILL.md 第 7 节）：
    检测外框 → 阅读顺序排序 → 自动摆正（含横放/倒置卡） → 逐卡 OCR
    → 分类（普通线索 / 玩家内部卡） → 生成 clues YAML 片段

不依赖大模型也能切：VL 只负责读卡面文字；模型不可用时退化成占位线索名，
分割、旋转、入库、分配计划全部本地完成。
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

import cv2
import numpy as np
import yaml

import media_store

BASE_DIR = Path(__file__).resolve().parent
VL_MODEL = "qwen3-vl-plus"
MAX_OCR_SIDE = 900
INTERNAL_KEYWORDS = ("阵营转换", "阵营变更", "身份变更", "秘密任务", "个人任务",
                     "隐藏目标", "内心独白", "你是凶手", "不要告诉", "只对你可见")

OCR_SYS = """你是剧本杀裁判的制卡助手。仔细读这张线索卡，输出严格 JSON（不要 markdown 代码块、不要解释）：
{"number":"卡面上的大数字，没有就填空字符串","name":"不超过 12 字的线索名","desc":"卡面正文完整转写，60 字以内","kind":"clue 或 internal","place":"卡面提到的地点或物品归属，没有就写 现场"}
kind 判定：如果卡面是「阵营转换 / 身份变更 / 个人任务 / 隐藏目标 / 角色内心 / 只给某玩家的私下指示」，填 internal；其余线索卡填 clue。
只转写卡面看得到的字，不要推测剧情、不要补充答案。"""


# ---------------------------------------------------------------- 图像工具
def decode_image(data: bytes) -> np.ndarray:
    arr = np.frombuffer(data, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("不是可识别的图片（支持 jpg/png/webp）")
    return img


def encode_jpeg(img: np.ndarray, quality: int = 88) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError("JPEG 编码失败")
    return buf.tobytes()


def _iou(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> float:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    inter = (x2 - x1) * (y2 - y1)
    return inter / (a[2] * a[3] + b[2] * b[3] - inter)


def _dark_mask(gray: np.ndarray, th: int = 190) -> np.ndarray:
    return (gray < th).astype(np.uint8)


def _edge_support(dark: np.ndarray, b: Tuple[int, int, int, int]) -> float:
    """四条边命中暗色边框的比例；用来在多组阈值里挑最贴合的一组。"""
    x, y, w, h = b
    x2, y2 = x + w, y + h
    H, W = dark.shape
    x, y = max(0, x), max(0, y)
    x2, y2 = min(W, x2), min(H, y2)
    if x2 - x < 20 or y2 - y < 20:
        return 0.0

    def frac(a: np.ndarray, axis: int) -> float:
        return float(a.max(axis=axis).mean()) if a.size else 0.0

    top = frac(dark[max(0, y - 2):y + 3, x:x2], 0)
    bot = frac(dark[max(0, y2 - 2):y2 + 3, x:x2], 0)
    lef = frac(dark[y:y2, max(0, x - 2):x + 3], 1)
    rig = frac(dark[y:y2, max(0, x2 - 2):x2 + 3], 1)
    return (top + bot + lef + rig) / 4


def _refine(dark: np.ndarray, b: Tuple[int, int, int, int],
            span: int = 10) -> Tuple[int, int, int, int]:
    """把框吸附到最近的暗色直线上，容忍照片里的 1~10px 偏移。"""
    H, W = dark.shape
    x, y, w, h = b
    x2, y2 = x + w, y + h

    def best_v(pos: int, yy1: int, yy2: int) -> int:
        lo, hi = max(1, pos - span), min(W - 2, pos + span)
        if hi <= lo or yy2 - yy1 < 10:
            return pos
        if yy1 >= yy2:
            return pos
        scores = [float(dark[yy1:yy2, max(0, c - 2):c + 3].max(axis=1).mean())
                  for c in range(lo, hi)]
        return lo + int(np.argmax(scores))

    def best_h(pos: int, xx1: int, xx2: int) -> int:
        lo, hi = max(1, pos - span), min(H - 2, pos + span)
        if hi <= lo or xx2 - xx1 < 10:
            return pos
        if xx1 >= xx2:
            return pos
        scores = [float(dark[max(0, c - 2):c + 3, xx1:xx2].max(axis=0).mean())
                  for c in range(lo, hi)]
        return lo + int(np.argmax(scores))

    x = best_v(x, y + 8, y2 - 8)
    x2 = best_v(x2, y + 8, y2 - 8)
    y = best_h(y, x + 8, x2 - 8)
    y2 = best_h(y2, x + 8, x2 - 8)
    if x2 - x < 40 or y2 - y < 40:
        return b
    return (x, y, x2 - x, y2 - y)


def _boxes_at_threshold(gray: np.ndarray, th: int) -> List[Tuple[int, int, int, int]]:
    H, W = gray.shape
    k = max(60, int(min(H, W) / 11))
    bw = cv2.threshold(gray, th, 255, cv2.THRESH_BINARY_INV)[1]
    vert = cv2.morphologyEx(bw, cv2.MORPH_OPEN,
                            cv2.getStructuringElement(cv2.MORPH_RECT, (1, k)))
    horiz = cv2.morphologyEx(bw, cv2.MORPH_OPEN,
                             cv2.getStructuringElement(cv2.MORPH_RECT, (k, 1)))
    grid = cv2.morphologyEx(cv2.bitwise_or(vert, horiz), cv2.MORPH_CLOSE,
                            np.ones((7, 7), np.uint8), iterations=2)
    cnts, _ = cv2.findContours(grid, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes: List[Tuple[int, int, int, int]] = []
    for c in cnts or []:
        x, y, w, h = cv2.boundingRect(c)
        area = w * h
        if area < H * W * 0.012 or area > H * W * 0.60:
            continue
        if w > 0.94 * W and h > 0.45 * H:      # 整页大框
            continue
        if not (0.35 < w / h < 3.0):
            continue
        boxes.append((x, y, w, h))
    # 去重叠
    keep: List[Tuple[int, int, int, int]] = []
    for b in sorted(boxes, key=lambda z: -z[2] * z[3]):
        if all(_iou(b, q) < 0.5 for q in keep):
            keep.append(b)
    # 去掉明显小于主体的碎块（插画、印章被误检）
    if len(keep) >= 3:
        med = float(np.median([b[2] * b[3] for b in keep]))
        keep = [b for b in keep if b[2] * b[3] >= 0.42 * med]
    return keep


def _grid_boxes(H: int, W: int, rows: int, cols: int) -> List[Tuple[int, int, int, int]]:
    """兜底：无边框拼图按人工给定行列等分。"""
    rows, cols = max(1, rows), max(1, cols)
    cw, ch = W / cols, H / rows
    pad = int(min(cw, ch) * 0.02)
    return [(int(c * cw) + pad, int(r * ch) + pad,
             int(cw) - 2 * pad, int(ch) - 2 * pad)
            for r in range(rows) for c in range(cols)]


def detect_boxes(img: np.ndarray,
                 grid: Optional[Tuple[int, int]] = None) -> List[Tuple[int, int, int, int]]:
    """返回按阅读顺序排好的卡片外框 (x, y, w, h)。"""
    H, W = img.shape[:2]
    if grid:
        return _grid_boxes(H, W, grid[0], grid[1])
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    dark = _dark_mask(gray)
    best: List[Tuple[int, int, int, int]] = []
    best_score = -1e9
    for th in (150, 165, 175, 190, 205):
        try:
            raw = _boxes_at_threshold(gray, th)
            if len(raw) < 2:
                continue
            refined = [_refine(dark, b) for b in raw]
            support = float(np.mean([_edge_support(dark, b) for b in refined]))
            overlap = sum(1 for i, a in enumerate(refined)
                          for b in refined[i + 1:] if _iou(a, b) > 0.15)
            # 同一版式的卡片尺寸应当高度一致；混入装订线/相邻卡边框时尺寸会发散
            dims = np.array([sorted((b[2], b[3])) for b in refined], dtype=float)
            cv = float(dims.std(axis=0).sum() / max(1.0, dims.mean()))
            score = (support * 100 + min(len(refined), 12) * 1.5
                     - overlap * 8 - cv * 400)
            if score > best_score:
                best_score, best = score, refined
        except Exception:
            continue
    if not best:
        return []
    # 阅读顺序：按行分组（同一行 y 中心差不超过中位高度的 40%），行内按 x
    med_h = float(np.median([b[3] for b in best])) or 1.0
    best = sorted(best, key=lambda b: b[1])
    rows: List[List[Tuple[int, int, int, int]]] = []
    for b in best:
        cy = b[1] + b[3] / 2
        if rows and abs(cy - np.mean([q[1] + q[3] / 2 for q in rows[-1]])) < med_h * 0.4:
            rows[-1].append(b)
        else:
            rows.append([b])
    return [b for row in rows for b in sorted(row, key=lambda z: z[0])]


# ---------------------------------------------------------------- 朝向
def _number_disc(img: np.ndarray) -> Optional[Tuple[float, float, float]]:
    """找卡面上代表编号的灰色圆盘，返回 (面积分, 中心 y 比例, 中心 x 比例)。"""
    h, w = img.shape[:2]
    mx = img.max(axis=2).astype(np.int16)
    mn = img.min(axis=2).astype(np.int16)
    mean = img.mean(axis=2)
    mask = ((mx - mn) < 34) & (mean > 75) & (mean < 195)
    mask = cv2.morphologyEx(mask.astype(np.uint8) * 255, cv2.MORPH_OPEN,
                            np.ones((5, 5), np.uint8))
    n, _, stats, cents = cv2.connectedComponentsWithStats(mask, 8)
    best: Optional[Tuple[float, float, float]] = None
    short = min(h, w)
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        # 编号圆盘：约占卡面 0.6%~1.8%，边长接近、居中偏上；
        # 太窄的尺寸能排除插画（锯子、木桶、信封）被误认成圆盘
        if area < h * w * 0.006 or area > h * w * 0.018:
            continue
        if bw < short * 0.10 or bh < short * 0.10:
            continue
        if not (0.65 < bw / bh < 1.55):
            continue
        circ = area / (bw * bh)
        if not (0.60 < circ < 0.95):
            continue
        cx, cy = cents[i][0] / w, cents[i][1] / h
        if not (0.18 < cx < 0.82):
            continue
        if best is None or area > best[0]:
            best = (float(area), float(cy), float(cx))
    return best


def auto_orient(crop: np.ndarray, force: str = "auto") -> Tuple[np.ndarray, str]:
    """摆正卡片：优先找编号圆盘，正立卡在上方 (~0.15)，倒置在下方 (~0.85)。"""
    h, w = crop.shape[:2]
    variants = {
        "none": crop,
        "cw90": cv2.rotate(crop, cv2.ROTATE_90_CLOCKWISE),
        "ccw90": cv2.rotate(crop, cv2.ROTATE_90_COUNTERCLOCKWISE),
        "180": cv2.rotate(crop, cv2.ROTATE_180),
    }
    if force != "auto":
        return variants.get(force, crop), force
    landscape = w / h > 1.2
    if not landscape:
        # 竖卡：编号圆盘在上方就正立，在下方就 180°；找不到就不乱转
        d = _number_disc(crop)
        if d and d[1] < 0.4:
            return crop, "none"
        d180 = _number_disc(variants["180"])
        if d180 and d180[1] < 0.4:
            return variants["180"], "180"
        return crop, "none"
    # 横卡：两种 90° 里挑编号圆盘更靠上的那个
    cw, ccw = _number_disc(variants["cw90"]), _number_disc(variants["ccw90"])
    if cw and (not ccw or cw[1] < ccw[1]):
        return variants["cw90"], "cw90"
    if ccw:
        return variants["ccw90"], "ccw90"
    return variants["cw90"], "cw90"


def crop_cards(img: np.ndarray,
               boxes: List[Tuple[int, int, int, int]],
               margin: int = 4,
               orientation: str = "auto") -> List[Dict]:
    """返回 [{index, box, rotated, image(np.ndarray)}]。"""
    H, W = img.shape[:2]
    out = []
    for i, (x, y, w, h) in enumerate(boxes, 1):
        x1, y1 = max(0, x - margin), max(0, y - margin)
        x2, y2 = min(W, x + w + margin), min(H, y + h + margin)
        c = img[y1:y2, x1:x2]
        if c.size == 0:
            continue
        c, rot = auto_orient(c, orientation)
        out.append({"index": i, "box": [int(v) for v in (x, y, w, h)],
                    "rotated": rot, "image": c})
    return out


# ---------------------------------------------------------------- OCR
def _parse_json(text: str) -> Dict:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    m = re.search(r"\{[\s\S]*\}", t)
    if not m:
        return {}
    try:
        d = json.loads(m.group(0))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _ocr_ready(card_img: np.ndarray) -> str:
    h, w = card_img.shape[:2]
    if max(h, w) > MAX_OCR_SIDE:
        s = MAX_OCR_SIDE / max(h, w)
        card_img = cv2.resize(card_img, (int(w * s), int(h * s)))
    ok, buf = cv2.imencode(".jpg", card_img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode()


async def read_card(card_img: np.ndarray, llm_client=None,
                    sem: Optional[asyncio.Semaphore] = None) -> Dict:
    """单卡视觉 OCR；失败返回空 dict，绝不阻断分割流程。"""
    url = _ocr_ready(card_img)
    try:
        if llm_client is None:
            import llm
            llm_client = llm.client
        try:
            import llm as _llm
            _prof = _llm.resolve_agent("compile")
            vl_model = _prof.vl_model or VL_MODEL
            vl_temp = _prof.vl_temperature if _prof.vl_temperature is not None else 0.1
        except Exception:
            vl_model, vl_temp = VL_MODEL, 0.1
        payload = [{"type": "text", "text": OCR_SYS},
                   {"type": "image_url", "image_url": {"url": url}}]
        if sem:
            async with sem:
                r = await llm_client.chat.completions.create(
                    model=vl_model,
                    messages=[{"role": "user", "content": payload}],
                    temperature=vl_temp, max_tokens=320)
        else:
            r = await llm_client.chat.completions.create(
                model=vl_model,
                messages=[{"role": "user", "content": payload}],
                temperature=vl_temp, max_tokens=320)
        d = _parse_json(r.choices[0].message.content or "")
        return {
            "number": str(d.get("number") or "").strip(),
            "name": str(d.get("name") or "").strip(),
            "desc": str(d.get("desc") or "").strip(),
            "kind": "internal" if str(d.get("kind") or "").strip() == "internal" else "clue",
            "place": str(d.get("place") or "").strip() or "现场",
        }
    except Exception:
        return {}


async def read_cards(cards: List[Dict], use_vl: bool = True,
                     llm_client=None, limit: int = 3) -> List[Dict]:
    sem = asyncio.Semaphore(limit)
    if not use_vl:
        return [{} for _ in cards]
    return await asyncio.gather(*[read_card(c["image"], llm_client, sem) for c in cards])


# ---------------------------------------------------------------- 分配计划
def _is_internal(ocr: Dict, index: int) -> bool:
    if (ocr.get("kind") or "") == "internal":
        return True
    blob = f"{ocr.get('name','')}{ocr.get('desc','')}"
    return any(k in blob for k in INTERNAL_KEYWORDS)


def build_clues(cards: List[Dict], ocrs: List[Dict], asset_ids: List[str],
                holder_ids: Optional[List[str]] = None,
                id_prefix: str = "cs") -> Dict[str, Dict]:
    """逐卡生成线索：普通卡排 DM 发放计划；内部卡封存、只给 holder。"""
    holders = [h for h in (holder_ids or []) if h]
    out: Dict[str, Dict] = {}
    normal_i = 0
    for card, ocr, aid in zip(cards, ocrs, asset_ids):
        i = card["index"]
        cid = f"{id_prefix}{i:02d}"
        number = (ocr.get("number") or str(i)).strip()
        name = (ocr.get("name") or f"线索卡 {number}").strip()
        desc = (ocr.get("desc") or "").strip()
        place = (ocr.get("place") or "现场").strip()
        internal = _is_internal(ocr, i)
        item: Dict[str, Any] = {
            "name": name[:40],
            "place": place,
            "desc": desc or f"卡面编号 {number}，正文待补",
            "media": [aid] if aid else [],
        }
        if internal:
            item.update({"vis": "private", "internal": True, "sealed": True,
                         "requestable": False,
                         "note": "玩家内部信息：裁判不可见正文，DM 不得发放或复述"})
            if holders:
                item["holder"] = holders[(i - 1) % len(holders)]
        else:
            slot = normal_i % 3
            if slot == 0:
                item.update({"vis": "public", "dm": {"round": 1, "phase": "search", "to": "all"}})
            elif slot == 1:
                item.update({"vis": "must_public",
                             "dm": {"round": 2, "phase": "search", "to": "all"}})
            else:
                item.update({"vis": "must_public", "dm": {"on_request": True},
                             "requestable": True})
            normal_i += 1
        out[cid] = item
    return out


def clues_yaml(clues: Dict[str, Dict]) -> str:
    return yaml.safe_dump({"clues": clues}, allow_unicode=True, sort_keys=False,
                          default_flow_style=False)


def merge_yaml(base_text: str, clues: Dict[str, Dict]) -> str:
    """把新线索合并进编辑框里的剧本 YAML；已存在 clues 时只追加不覆盖。"""
    base_text = (base_text or "").strip()
    if not base_text:
        return clues_yaml(clues)
    try:
        data = yaml.safe_load(base_text) or {}
    except Exception:
        return base_text.rstrip() + "\n\n" + clues_yaml(clues)
    if not isinstance(data, dict):
        return base_text.rstrip() + "\n\n" + clues_yaml(clues)
    existing = data.get("clues") or {}
    if not isinstance(existing, dict):
        existing = {}
    prefix = "cs"
    n = 1
    while any(f"{prefix}{k:02d}" in existing for k in range(1, len(clues) + 1)):
        prefix = "cs" + str(n)
        n += 1
    for k, v in clues.items():
        new_key = prefix + k[2:] if k.startswith("cs") else k
        existing[new_key] = v
    data["clues"] = existing
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False,
                          default_flow_style=False)


# ---------------------------------------------------------------- 主流程
def split_sync(data: bytes, use_vl: bool = False,
               grid: Optional[Tuple[int, int]] = None,
               orientation: str = "auto", margin: int = 4) -> Dict:
    """纯本地部分：解码、检测、裁切、摆正、编码。"""
    img = decode_image(data)
    boxes = detect_boxes(img, grid=grid)
    if not boxes:
        raise ValueError("没检测到卡片边框；可以指定 rows/cols 用等分网格再试")
    cards = crop_cards(img, boxes, margin=margin, orientation=orientation)
    for c in cards:
        c["jpeg"] = encode_jpeg(c["image"])
    return {"image_size": [img.shape[1], img.shape[0]], "cards": cards}


async def split_sheet(data: bytes, name: str = "card_sheet.jpg",
                      use_vl: bool = True, grid: Optional[Tuple[int, int]] = None,
                      orientation: str = "auto", register: bool = True,
                      base_yaml: str = "", holder_ids: Optional[List[str]] = None,
                      llm_client=None) -> Dict:
    """完整制卡：分割 → OCR → 素材入库 → clues YAML → （可选）合并进剧本。"""
    local = await asyncio.to_thread(split_sync, data, False, grid, orientation)
    cards = local["cards"]
    ocrs = await read_cards(cards, use_vl=use_vl, llm_client=llm_client)

    prefix = Path(name).stem or "card"
    assets: List[Dict] = []
    if register:
        for c in cards:
            meta = await asyncio.to_thread(
                media_store.add_bytes, f"{prefix}_卡{c['index']:02d}.jpg",
                c["jpeg"], "image/jpeg")
            assets.append({"id": meta["id"], "name": meta["name"], "url": meta["url"]})
    asset_ids = [a["id"] for a in assets] or ["" for _ in cards]
    clues = build_clues(cards, ocrs, asset_ids, holder_ids=holder_ids)

    out_cards = []
    for c, o, a in zip(cards, ocrs, assets or [{} for _ in cards]):
        n = (o.get("number") or str(c["index"])).strip()
        out_cards.append({
            "index": c["index"], "number": n,
            "name": o.get("name") or f"线索卡 {n}",
            "desc": o.get("desc") or "", "place": o.get("place") or "现场",
            "kind": "internal" if _is_internal(o, c["index"]) else "clue",
            "rotated": c["rotated"], "box": c["box"],
            "ocr_ok": bool(o), "asset": a,
        })
    y = clues_yaml(clues)
    return {
        "ok": True, "count": len(cards),
        "image_size": local["image_size"],
        "cards": out_cards, "assets": assets, "clues": clues,
        "yaml": y, "merged_yaml": merge_yaml(base_yaml, clues) if base_yaml else y,
        "internal_count": sum(1 for c in out_cards if c["kind"] == "internal"),
        "vl_used": bool(use_vl and any(c["ocr_ok"] for c in out_cards)),
    }


def read_asset_sheet(asset_id: str) -> Tuple[bytes, str]:
    meta = media_store.get(asset_id)
    if not meta:
        raise ValueError(f"素材 {asset_id} 不存在")
    path = media_store.MEDIA_DIR / meta.get("file", "")
    if not path.exists():
        raise ValueError(f"素材文件缺失：{path}")
    return path.read_bytes(), meta.get("name") or f"{asset_id}.jpg"
