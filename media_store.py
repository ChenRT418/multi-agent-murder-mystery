"""媒体资产库：图片 / 音频 / 文档统一落盘，剧本里只写短 id。

    clues:
      c001:
        media: [m1a2b3c4d5]
        doc: |
          法医报告全文……

设计要点：
- 文件写到 web/media/，由 FastAPI 的 /assets 静态目录直接提供，不用再写流式接口。
- index.json 只存元数据；文本类文档额外内联一份正文（<=20000 字），前端可直接展开，
  不必再请求一次。
- 单个文件上传默认不设上限；需要时用环境变量 MM_MAX_UPLOAD_MB 收紧（0=不限制）。
- id 由内容哈希决定：同一张图重复粘贴不会产生两份文件。
"""
import base64
import hashlib
import json
import mimetypes
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
# 测试可以把素材目录指到临时路径，避免污染真实素材库
MEDIA_DIR = Path(os.getenv("MM_MEDIA_DIR") or (BASE_DIR / "web" / "media"))
INDEX = MEDIA_DIR / "index.json"

# 单个文件上传上限（MB）。默认 0 = 不限制（解开上传上限）；
# 需要时设环境变量 MM_MAX_UPLOAD_MB（如 512）即可重新收紧。
MAX_UPLOAD_MB = float(os.getenv("MM_MAX_UPLOAD_MB", "0"))
MAX_BYTES = int(MAX_UPLOAD_MB * 1024 * 1024) if MAX_UPLOAD_MB > 0 else 0
INLINE_TEXT_LIMIT = 20000             # 正文内联上限（字符）

KIND_BY_EXT = {
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image",
    ".bmp": "image", ".svg": "image",
    ".mp3": "audio", ".wav": "audio", ".m4a": "audio", ".ogg": "audio", ".flac": "audio",
    ".aac": "audio", ".opus": "audio",
    ".mp4": "video", ".webm": "video", ".mov": "video",
    ".pdf": "doc", ".doc": "doc", ".docx": "doc", ".ppt": "doc", ".pptx": "doc",
    ".txt": "doc", ".md": "doc", ".csv": "doc", ".json": "doc", ".rtf": "doc",
}
TEXT_EXT = {".txt", ".md", ".csv", ".json"}
EXCERPT_CHARS = 2000                  # 给模型看的摘要长度


def _extract_text(path: Path, ext: str) -> str:
    """把 docx / pdf / 纯文本抽成字符串，供 AI 整理剧本时阅读。"""
    try:
        if ext in TEXT_EXT:
            return path.read_text(encoding="utf-8", errors="replace")
        if ext == ".docx":
            import docx
            doc = docx.Document(str(path))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
            return "\n".join(parts)
        if ext == ".pdf":
            import fitz                      # pymupdf
            out = []
            with fitz.open(str(path)) as pdf:
                for page in pdf[:40]:        # 只读前 40 页，避免超大 PDF 拖死
                    out.append(page.get_text())
            return "\n".join(out)
    except Exception as e:
        print(f"⚠️ 文档解析失败（{path.name}）：{type(e).__name__}: {e}")
    return ""


def _load() -> Dict[str, Dict]:
    if not INDEX.exists():
        return {}
    try:
        data = json.loads(INDEX.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(index: Dict[str, Dict]) -> None:
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(INDEX)


def _safe_ext(name: str, mime: Optional[str]) -> str:
    ext = Path(name or "").suffix.lower()
    if ext and re.fullmatch(r"\.[a-z0-9]{1,6}", ext):
        return ext
    if mime:
        guess = mimetypes.guess_extension(mime.split(";")[0].strip()) or ""
        if guess == ".jpe":
            guess = ".jpg"
        if guess:
            return guess
    return ".bin"


def _kind(ext: str, mime: Optional[str]) -> str:
    if ext in KIND_BY_EXT:
        return KIND_BY_EXT[ext]
    m = (mime or "").split("/")[0].lower()
    return m if m in ("image", "audio", "video") else "doc"


def _meta(aid: str, name: str, ext: str, mime: Optional[str],
          size: int, filename: str) -> Dict:
    return {
        "id": aid,
        "name": name or filename,
        "kind": _kind(ext, mime),
        "ext": ext,
        "mime": mime or (mimetypes.guess_type(filename)[0] or "application/octet-stream"),
        "size": size,
        "file": filename,
        "url": f"/assets/media/{filename}",
        "created": int(time.time()),
    }


def add_bytes(name: str, data: bytes, mime: Optional[str] = None) -> Dict:
    """存二进制。返回元数据；同内容重复上传会复用同一份。"""
    if not data:
        raise ValueError("空文件")
    if MAX_BYTES and len(data) > MAX_BYTES:
        raise ValueError(f"文件太大（{len(data) / 1024 / 1024:.1f}MB），上限 {MAX_UPLOAD_MB:g}MB")

    ext = _safe_ext(name, mime)
    aid = "m" + hashlib.sha1(data).hexdigest()[:10]
    filename = f"{aid}{ext}"
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    path = MEDIA_DIR / filename
    if not path.exists():
        path.write_bytes(data)

    index = _load()
    meta = index.get(aid)
    if not meta:
        meta = _meta(aid, name, ext, mime, len(data), filename)
        index[aid] = meta
    # 文档抽正文：AI 整理剧本时要读得到内容，而不能只看到文件名
    if meta["kind"] == "doc" and not meta.get("excerpt"):
        text = _extract_text(path, ext)
        if text.strip():
            meta["chars"] = len(text)
            meta["excerpt"] = text.strip()[:EXCERPT_CHARS]
            if len(text) <= INLINE_TEXT_LIMIT:
                meta["text"] = text
    _save(index)
    return meta


def add_text(name: str, text: str) -> Dict:
    """把一段正文存成文档资产（.txt），正文内联进元数据。"""
    body = (text or "").strip()
    if not body:
        raise ValueError("正文为空")
    ext = Path(name or "").suffix.lower()
    if ext not in TEXT_EXT:
        name = (Path(name or "document").stem or "document") + ".txt"
        ext = ".txt"
    meta = add_bytes(name, body.encode("utf-8"), "text/plain; charset=utf-8")
    index = _load()
    item = index.get(meta["id"], meta)
    if len(body) <= INLINE_TEXT_LIMIT:
        item["text"] = body
        index[item["id"]] = item
        _save(index)
    return item


def add_data_url(name: str, data_url: str) -> Dict:
    """从剪贴板粘贴进来的 data:image/png;base64,... 直接入库。"""
    m = re.match(r"^data:([^;,]+)?(;base64)?,(.*)$", (data_url or "").strip(), re.S)
    if not m:
        raise ValueError("不是合法的 data URL")
    mime, is_b64, payload = m.group(1), m.group(2), m.group(3)
    if is_b64:
        raw = base64.b64decode(payload, validate=False)
    else:
        from urllib.parse import unquote_to_bytes
        raw = unquote_to_bytes(payload)
    return add_bytes(name or "pasted", raw, mime)


def get(aid: str) -> Optional[Dict]:
    return _load().get(aid)


def read_bytes(aid: str) -> Optional[bytes]:
    """读素材原始字节（OCR / 切卡等需要原图时用）。"""
    meta = get(aid)
    if not meta:
        return None
    fn = meta.get("file")
    if not fn:
        return None
    path = MEDIA_DIR / fn
    if not path.exists():
        return None
    return path.read_bytes()


def all() -> List[Dict]:
    items = list(_load().values())
    return sorted(items, key=lambda m: -m.get("created", 0))


def resolve(ids: Optional[List[str]]) -> List[Dict]:
    """把线索里的 id 列表变成前端能直接用的卡片数据。"""
    out: List[Dict] = []
    index = _load()
    for aid in ids or []:
        m = index.get(aid)
        if not m:
            out.append({"id": aid, "name": f"（素材 {aid} 不存在）", "kind": "doc",
                        "url": "", "missing": True})
            continue
        item = dict(m)
        # 老索引没存 url / excerpt 时补上
        item.setdefault("url", f"/assets/media/{item.get('file', '')}")
        if item.get("kind") == "doc" and not item.get("excerpt") and item.get("text"):
            item["excerpt"] = item["text"][:EXCERPT_CHARS]
        out.append(item)
    return out


def delete(aid: str) -> bool:
    index = _load()
    meta = index.pop(aid, None)
    if not meta:
        return False
    _save(index)
    path = MEDIA_DIR / meta.get("file", "")
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass
    return True
