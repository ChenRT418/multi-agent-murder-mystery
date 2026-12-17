"""Word / 纯文本 → 逐条线索裁切。

和 card_split.py（图片拼图 → 视觉切卡 + OCR）互补：
本模块面向"线索本来就 written in 文字"的文档（如主持人手册），
直接按编号/批次标记把正文切成独立线索，不经过 OCR，准确率高。

典型输入（主持人手册·线索表）：
    第一批次
    1、你来到寺庙后院……
    2、你来到二层平台……
    （阵营转换——……成为鬼阵营的玩家）
    第二批次
    11、……

解析产物与 card_split.build_clues 同构，可直接喂给 clues_yaml / merge_yaml。
"""
import re
from typing import Dict, List, Optional

import yaml

# 「第一批次 / 第二批次 / 第三批次 / 第四批次 / 批次一 …」→ 轮次
_BATCH_RE = re.compile(r"^\s*第?\s*([一二三四五六七八九十\d]+)\s*批次\s*[:：]?\s*$")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# 线索编号行：「1、xxx」「2. xxx」「（3）xxx」「3 xxx」——取最稳的前两种 + 全角括号
_ITEM_RE = re.compile(r"^\s*(?:[（(])?\s*(\d{1,3})\s*[、.．)）]\s*(.+)$")

# 阵营转换提示：可能单独成行（附在上一条线索后），也可能并进正文
_CAMP_RE = re.compile(r"[（(]?\s*阵营转换\s*[—–-]+\s*([\s\S]*?)[）)]?\s*$")


def _batch_no(token: str) -> Optional[int]:
    token = (token or "").strip()
    if token.isdigit():
        return int(token)
    if token in _CN_NUM:
        return _CN_NUM[token]
    # 十一、十二……简单处理
    if token.startswith("十"):
        return 10 + (_CN_NUM.get(token[1:], 0) if len(token) > 1 else 0)
    return None


def _camp_from(text: str) -> Optional[Dict]:
    """从线索正文里识别阵营转换提示，生成 camp_change。

    两种写法都认：
      ① 独立提示「（阵营转换——……）」；
      ② 正文直接写「成为鬼阵营玩家」「重新成为人阵营玩家」。
    """
    text = text or ""
    m = _CAMP_RE.search(text)
    body = m.group(1) if m else ""
    # 回退：正文里出现明确的「成为…阵营」转换动词
    if not body:
        if re.search(r"(重新)?成为\s*人阵营", text):
            body = text
        elif re.search(r"成为\s*鬼阵营", text):
            body = text
    if not body:
        return None
    # 手册：转人卡对真凶无效（exempt_killer=True），转鬼卡不受限
    if "人阵营" in body and ("重新" in body or "成为" in body):
        return {"to": "human", "exempt_killer": True, "hint": body.strip()}
    if "鬼阵营" in body:
        return {"to": "ghost", "exempt_killer": False, "hint": body.strip()}
    return None


def _strip_camp(text: str) -> str:
    """把阵营转换提示从正文里摘掉，避免正文和 camp_change 重复。"""
    m = _CAMP_RE.search(text or "")
    if not m:
        return (text or "").strip()
    return (text[:m.start()]).strip()


def split_doc(text: str, id_prefix: str = "clue") -> Dict[str, Dict]:
    """把手册文本按批次 + 编号切成线索字典。

    返回 {cid: clue}；cid 用手册里的原始编号（clue07 = 第7条）。
    批次决定 dm.round；阵营转换提示生成 camp_change + internal 标记。
    """
    lines = (text or "").splitlines()
    out: Dict[str, Dict] = {}
    current_batch: Optional[int] = None
    last_cid: Optional[str] = None
    # 缓冲：编号行开启一条线索，后续非编号/非批次行作为它的续行
    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            continue

        bm = _BATCH_RE.match(stripped)
        if bm:
            current_batch = _batch_no(bm.group(1))
            last_cid = None
            continue

        im = _ITEM_RE.match(stripped)
        if im:
            num = int(im.group(1))
            body = im.group(2).strip()
            cid = f"{id_prefix}{num:02d}"
            camp = _camp_from(body)
            item: Dict = {
                "name": f"线索 {num}",
                "place": "调查",
                "desc": _strip_camp(body)[:60] or f"第 {num} 条线索",
                "doc": _strip_camp(body),
            }
            if current_batch:
                item["dm"] = {"round": current_batch, "phase": "search", "to": "all"}
                item["vis"] = "public"
            if camp:
                # 阵营卡是玩家私下信息：internal + private，走私下发放
                item.update({"vis": "private", "internal": True, "sealed": False,
                             "camp_change": {"to": camp["to"],
                                             "exempt_killer": camp["exempt_killer"]},
                             "note": "阵营转换卡：DM 私下发放，仅持卡人可见"})
                item["dm"] = {"round": current_batch or 1, "phase": "search", "to": "all"}
            out[cid] = item
            last_cid = cid
            continue

        # 非编号行：若命中阵营转换提示且上一条存在，补进上一条
        camp = _camp_from(stripped)
        if camp and last_cid and last_cid in out:
            out[last_cid]["camp_change"] = {"to": camp["to"],
                                            "exempt_killer": camp["exempt_killer"]}
            out[last_cid].update({"vis": "private", "internal": True, "sealed": False,
                                  "note": "阵营转换卡：DM 私下发放，仅持卡人可见"})
            continue

        # 普通续行（换行断句）：并进上一条线索正文
        if last_cid and last_cid in out and out[last_cid].get("doc") is not None:
            # 跳过手册说明性段落（共25条、推荐时间、行动力、注意事项等）
            if _is_noise(stripped):
                continue
            out[last_cid]["doc"] += "\n" + stripped
            out[last_cid]["desc"] = out[last_cid]["doc"][:60]
    return out


def _is_noise(line: str) -> bool:
    """手册里夹在编号之间的规则说明，不当作线索正文。"""
    noise_starts = ("共 25", "共25", "线索分批次", "初始开放", "推荐", "每名玩家",
                    "（**注意", "(**注意", "主持人", "游戏内共", "调查期间",
                    "玩家将被分为", "游戏开始时", "二、", "三、", "一、")
    return any(line.startswith(s) for s in noise_starts)


def clues_yaml(clues: Dict[str, Dict]) -> str:
    return yaml.safe_dump({"clues": clues}, allow_unicode=True, sort_keys=False,
                          default_flow_style=False)


def merge_yaml(base_text: str, clues: Dict[str, Dict], replace: bool = False) -> str:
    """把裁出的线索并入剧本 YAML。

    replace=False：追加/覆盖同名线索（默认，保留剧本其他部分）。
    replace=True ：整段替换 clues。
    """
    base_text = (base_text or "").strip()
    if not base_text:
        return clues_yaml(clues)
    try:
        data = yaml.safe_load(base_text) or {}
    except Exception:
        return base_text.rstrip() + "\n\n" + clues_yaml(clues)
    if not isinstance(data, dict):
        return base_text.rstrip() + "\n\n" + clues_yaml(clues)
    if replace or not data.get("clues"):
        data["clues"] = clues
    else:
        merged = dict(data["clues"])
        merged.update(clues)
        data["clues"] = merged
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False,
                          default_flow_style=False)


# ================================================================
# 格式二：「第N阶段来源: 线索正文（解析提示）」——常见于盒装本组织者手册
# 例：第一阶段陈杰办公室:玉湖村洪灾前...（指向曾有人施展邪术）
#    第四阶段多嘴的高猫:王晶离开当天...
# ================================================================
# 行首可能有 PDF 页眉（如「爱幼妇产医院」）粘连，先剥掉常见页眉再匹配
_STAGE_RE = re.compile(r"^第\s*([一二三四五六七八九十\d]+)\s*阶段\s*(.*?)\s*[:：]\s*(.+)$")
_SOURCE_HINT_RE = re.compile(r"[（(]([^）)]{2,80})[）)]\s*$")


def _stage_no(token: str) -> Optional[int]:
    token = (token or "").strip()
    if token.isdigit():
        return int(token)
    return _CN_NUM.get(token)


def _strip_header(line: str, header: Optional[str]) -> str:
    """剥掉 PDF 提取时粘在行首的页眉（如「爱幼妇产医院第一阶段…」）。"""
    s = line.strip()
    if header and s.startswith(header):
        s = s[len(header):].lstrip()
    # 兜底：行首「第N阶段」前若有 2~12 个汉字，视为页眉剥掉
    m = re.match(r"^[\u4e00-\u9fa5]{2,12}(第\s*[一二三四五六七八九十\d]+\s*阶段)", s)
    if m:
        s = s[m.start(1):]
    return s


def split_by_stage(text: str, id_prefix: str = "clue",
                   header: Optional[str] = None,
                   skip_flow: bool = True) -> Dict[str, Dict]:
    """解析「第N阶段来源:内容（提示）」格式，逐条切成线索。

    阶段 → dm.round；来源（地点/高猫）→ place；括号内提示 → note；
    正文里若出现「成为鬼/人阵营」→ camp_change。
    skip_flow: 跳过主持人的流程说明（环节解释/道具准备），只留真线索。
    """
    out: Dict[str, Dict] = {}
    seq = 0
    for raw in (text or "").splitlines():
        s = _strip_header(raw, header)
        if not s:
            continue
        m = _STAGE_RE.match(s)
        if not m:
            continue
        stage = _stage_no(m.group(1))
        if stage is None:
            continue
        source = (m.group(2) or "").strip()
        body = (m.group(3) or "").strip()
        if skip_flow and _is_flow_line(source, body):
            continue
        hint = ""
        hm = _SOURCE_HINT_RE.search(body)
        if hm:
            hint = hm.group(1).strip()
            body = body[:hm.start()].strip()
        if not body:
            continue
        # PDF 断行会产生极短碎片（如「女NPC。」），视为噪声丢弃
        if len(body) < 10:
            continue
        seq += 1
        cid = f"{id_prefix}{seq:02d}"
        camp = _camp_from(body + (" " + hint if hint else ""))
        item: Dict = {
            "name": f"{source or '线索'}·{seq}",
            "place": source or "现场",
            "desc": body[:60],
            "doc": body,
            "dm": {"round": stage, "phase": "search", "to": "all"},
            "vis": "public",
        }
        if hint:
            item["note"] = f"解析提示：{hint}"
        if camp:
            item.update({"vis": "private", "internal": True, "sealed": False,
                         "camp_change": {"to": camp["to"],
                                         "exempt_killer": camp["exempt_killer"]},
                         "note": (item.get("note", "") + " 阵营转换卡，私下发放").strip()})
        out[cid] = item
    return out


def _is_flow_line(source: str, body: str) -> bool:
    """主持人流程说明（非线索卡）：环节解释、道具准备、阶段流程。"""
    if "环节解释" in source or "环节解释" in body[:30]:
        return True
    if re.search(r"本阶段每人\s*\d|共计\s*\d+\s*条线索|玩家单人搜证|玩家原地等待", body):
        return True
    # 道具清单行：以顿号分隔的道具名结尾，且无完整句意
    if re.match(r"^(男性尸体|假发|婴儿|木斧|木葫芦|木剑|眼罩|绳索|白色长裙)", body) \
       and len(body) < 60:
        return True
    return False


def detect_format(text: str) -> str:
    """自动识别线索文本格式：numbered（批次+编号）/ stage（阶段:来源）/ unknown。"""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    if any(_BATCH_RE.match(l) for l in lines) and \
       sum(1 for l in lines if _ITEM_RE.match(l)) >= 2:
        return "numbered"
    stage_hits = sum(1 for l in lines
                     if _STAGE_RE.match(_strip_header(l, None)))
    if stage_hits >= 2:
        return "stage"
    return "unknown"


def split_doc_auto(text: str, id_prefix: str = "clue",
                   header: Optional[str] = None) -> tuple:
    """自动检测格式并裁切。返回 (fmt, clues)。"""
    fmt = detect_format(text)
    if fmt == "stage":
        return fmt, split_by_stage(text, id_prefix=id_prefix, header=header)
    if fmt == "numbered":
        return fmt, split_doc(text, id_prefix=id_prefix)
    return fmt, {}
