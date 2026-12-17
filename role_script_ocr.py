"""角色剧本图片 → Markdown（裁判 Agent 专用写入通道）。

为什么单独一个模块
------------------
很多盒装本的角色剧本只有图片（截图/长图）。裁判需要把它转成 Markdown 存进
`role_scripts` 表，再按轮发放。这条链路**只有裁判能触发**，DM 只读。

链路
----
图片 bytes → qwen3-vl-plus 识别 → Markdown（含剧情 + 任务）
          → parse_rounds() 按「第N轮」标记切分
          → 写入 role_scripts（status=draft，等人工确认）

如果图片里没有"第N轮"标记（用户场景 C：每轮一张图），
由调用方按图片顺序指定轮次，不做语义猜测，避免切错。
"""
import base64
import json
import re
from typing import Dict, List, Optional

VL_MODEL = "qwen3-vl-plus"

OCR_SYS = """你在把一张「剧本杀角色剧本」的图片原样转成 Markdown。

要求：
1. 逐字转录剧情正文，不要改写、不要总结、不要编造；
2. 保留分段和顺序；人名、数字、特殊名词必须准确；
3. 图片里如果有「任务 / 你的目标 / 本轮任务」这类段落，单独用 `## 任务` 起一段；
4. 如果图片里出现「第一轮 / 第二轮 / 第2幕」这类章节标记，**原样保留该标记行**；
5. 只输出 Markdown 正文，不要任何解释性前后缀。

输出 JSON：{"markdown": "...", "role_name": "角色名或空", "has_round_marks": true/false}"""

# 「第一轮 / 第2轮 / 第三轮」章节标记
_ROUND_RE = re.compile(r"^\s*第\s*([一二三四五六七八九十\d]+)\s*[轮幕章]\s*[:：]?\s*(.*)$")
_CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
       "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_TASK_RE = re.compile(r"^\s*#*\s*(任务|你的目标|本轮任务|目标)\s*[:：]?\s*(.*)$")


def _round_no(tok: str) -> Optional[int]:
    tok = (tok or "").strip()
    if tok.isdigit():
        return int(tok)
    return _CN.get(tok)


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


def _data_url(data: bytes, mime: str = "image/jpeg") -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode()


async def ocr_role_script(image: bytes, role_hint: str = "",
                          llm_client=None, mime: str = "image/jpeg") -> Dict:
    """单张角色剧本图片 → Markdown。

    返回 {ok, markdown, role_name, has_round_marks, error?}；失败不抛，返回 ok=False。
    """
    try:
        if llm_client is None:
            import llm
            llm_client = llm.client
        try:
            import llm as _llm
            _prof = _llm.resolve_agent("compile")
            vl_model = _prof.vl_model or VL_MODEL
            vl_temp = _prof.vl_temperature if _prof.vl_temperature is not None else 0.05
        except Exception:
            vl_model, vl_temp = VL_MODEL, 0.05
        payload = [{"type": "text", "text": OCR_SYS},
                   {"type": "image_url", "image_url": {"url": _data_url(image, mime)}}]
        r = await llm_client.chat.completions.create(
            model=vl_model,
            messages=[{"role": "user", "content": payload}],
            temperature=vl_temp, max_tokens=3000)
        d = _parse_json(r.choices[0].message.content or "")
        md = (d.get("markdown") or "").strip()
        return {
            "ok": bool(md),
            "markdown": md,
            "role_name": (d.get("role_name") or role_hint or "").strip(),
            "has_round_marks": bool(d.get("has_round_marks")) or bool(_ROUND_RE.search(md)),
            "error": None if md else "模型返回空内容",
        }
    except Exception as e:
        return {"ok": False, "markdown": "", "role_name": role_hint,
                "has_round_marks": False, "error": f"{type(e).__name__}: {e}"}


def parse_rounds(markdown: str, default_round: int = 1) -> List[Dict]:
    """把一段 Markdown 按「第N轮」标记切成 [{round, content_md, tasks_md}]。

    没有轮次标记时，整段归到 default_round（对应"每轮一张图"的场景）。
    """
    lines = (markdown or "").splitlines()
    blocks: List[Dict] = []
    cur: Optional[Dict] = None
    in_tasks = False
    for ln in lines:
        rm = _ROUND_RE.match(ln)
        if rm:
            n = _round_no(rm.group(1)) or default_round
            rest = (rm.group(2) or "").strip()
            cur = {"round": n, "content": [rest] if rest else [], "tasks": []}
            blocks.append(cur)
            in_tasks = False
            continue
        tm = _TASK_RE.match(ln)
        if tm:
            if cur is None:
                cur = {"round": default_round, "content": [], "tasks": []}
                blocks.append(cur)
            body = (tm.group(2) or "").strip()
            if body:
                cur["tasks"].append(body)
            in_tasks = True          # 后续行归入任务，直到下一个章节标记
            continue
        if cur is None:
            cur = {"round": default_round, "content": [], "tasks": []}
            blocks.append(cur)
        if in_tasks:
            if ln.strip():
                cur["tasks"].append(ln)
        else:
            cur["content"].append(ln)

    out: List[Dict] = []
    for b in blocks:
        content = "\n".join(b["content"]).strip()
        tasks = "\n".join(b["tasks"]).strip()
        if not content and not tasks:
            continue
        out.append({"round": b["round"], "content_md": content, "tasks_md": tasks})
    # 同轮合并
    merged: Dict[int, Dict] = {}
    for b in out:
        r = b["round"]
        if r in merged:
            merged[r]["content_md"] = (merged[r]["content_md"] + "\n" + b["content_md"]).strip()
            merged[r]["tasks_md"] = (merged[r]["tasks_md"] + "\n" + b["tasks_md"]).strip()
        else:
            merged[r] = dict(b)
    return [merged[k] for k in sorted(merged)]


def store_role_scripts(db, script_id: str, role_id: str, markdown: str,
                       start_round: int = 1, source_asset_id: Optional[str] = None,
                       status: str = "draft") -> Dict:
    """把 Markdown 切轮后写入 role_scripts（裁判专用写通道）。"""
    blocks = parse_rounds(markdown, default_round=start_round)
    if not blocks:
        return {"ok": False, "reason": "没有可写入的内容"}
    for b in blocks:
        db.add_role_script(script_id, role_id, b["round"],
                           content_md=b["content_md"], tasks_md=b["tasks_md"],
                           source_asset_id=source_asset_id, status=status)
    return {"ok": True, "role_id": role_id,
            "rounds": [b["round"] for b in blocks], "count": len(blocks)}


async def import_role_image(db, script_id: str, role_id: str, image: bytes,
                            round_hint: int = 1, llm_client=None,
                            source_asset_id: Optional[str] = None) -> Dict:
    """一步到位：图片 → OCR → 切轮 → 入库（draft）。"""
    ocr = await ocr_role_script(image, role_hint=role_id, llm_client=llm_client)
    if not ocr.get("ok"):
        return {"ok": False, "stage": "ocr", "error": ocr.get("error")}
    stored = store_role_scripts(db, script_id, role_id, ocr["markdown"],
                               start_round=round_hint,
                               source_asset_id=source_asset_id)
    return {"ok": stored.get("ok"), "stage": "stored", "ocr": {
        "role_name": ocr.get("role_name"),
        "has_round_marks": ocr.get("has_round_marks"),
        "markdown_len": len(ocr["markdown"]),
    }, **stored}