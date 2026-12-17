"""每局指标：从 saves/{room}.json（快照 log）+ saves/{room}_stats.json 提炼。

指标（关卡用）：
- fallback_votes（投票兜底张数，越低越好）
- misjudgments（误判数 = fallback_votes + safe_lines，越低越好）
- safe_lines（兜底台词次数，越低越好）
- whisper_mismatch / whisper_ask_mismatch（私聊称呼错位终态数，越低越好）
- public_clues（公开线索数，越高越好）
- llm_errors（kind=error 的记录数，越低越好；240 秒轮时上限是 warn，
  属于正常收尾，不算报错）
- goal_done / goal_total（目标复盘，只作参考，不进关卡）
- ending_key（结局，只作参考，不进关卡——单局输赢不能作为修好/修坏的判据）
私聊计数优先读 stats 文件（A3 持久化）；老局没有 stats 文件时对应项为
None（关卡跳过该项，不算退化也不算通过）。
"""
import json
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SAVES_DIR = BASE / "saves"

# 兜底台词原文（与 experience.SAFE_LINE_TEXTS 同步；只用于计数）。
from experience import SAFE_LINE_TEXTS

_WHISPER_KEYS = ("whisper_asks", "whisper_ask_mismatch", "whisper_replies",
                 "whisper_mismatch", "mismatch_detected", "reask_done",
                 "reask_still_mismatch", "ask_retargeted")


def _count_safe_lines(log):
    n = 0
    for e in log or []:
        if e.get("kind") in ("speech", "whisper"):
            text = e.get("text") or ""
            for t in SAFE_LINE_TEXTS:
                n += text.count(t)
    return n


def game_metrics(room_id, base_dir=BASE):
    """提炼一局的指标。room_id 为 saves/{room}.json 的房间号。"""
    base = Path(base_dir)
    save = json.loads((base / "saves" / f"{room_id}.json").read_text(
        encoding="utf-8"))
    world = save.get("world") or {}
    log = save.get("log") or []
    script_meta = world.get("script_meta") or {}
    source = script_meta.get("source") or ""
    script_id = source[3:] if source.startswith("db:") else source
    votes = [e for e in log if e.get("kind") == "vote"]
    fallback_votes = sum(
        1 for v in votes if ((v.get("data") or {}).get("fallback")))
    safe_lines = _count_safe_lines(log)
    public_clues = len(world.get("public_clues") or [])
    total_clues = len(world.get("clues") or {})
    llm_errors = sum(1 for e in log if e.get("kind") == "error")
    goals = [e for e in log if e.get("kind") == "goals"]
    goal_done = goal_total = 0
    if goals:
        items = (goals[-1].get("data") or {}).get("items") or []
        goal_total = len(items)
        goal_done = sum(1 for it in items if it.get("done"))
    ending = None
    for e in log:
        if e.get("kind") == "ending":
            ending = (e.get("data") or {}).get("ending_key")
    stats = {}
    stats_available = False
    stats_path = base / "saves" / f"{room_id}_stats.json"
    if stats_path.exists():
        try:
            stats = json.loads(stats_path.read_text(encoding="utf-8"))
            stats_available = True
        except Exception:
            stats = {}
    out = {
        "room": room_id,
        "script_id": script_id,
        "ending_key": ending,
        "total_votes": len(votes),
        "fallback_votes": fallback_votes,
        "misjudgments": fallback_votes + safe_lines,
        "safe_lines": safe_lines,
        "public_clues": public_clues,
        "total_clues": total_clues,
        "llm_errors": llm_errors,
        "goal_done": goal_done,
        "goal_total": goal_total,
        "whisper_total": sum(1 for e in log if e.get("kind") == "whisper"),
        "stats_available": stats_available,
    }
    for k in _WHISPER_KEYS:
        out[k] = int(stats.get(k) or 0) if stats_available else None
    return out


def list_games(base_dir=BASE):
    """列出 saves/ 里所有房间的指标（按 save 文件 mtime 倒序）。"""
    base = Path(base_dir)
    saves = base / "saves"
    if not saves.exists():
        return []
    rooms = []
    for p in sorted(saves.glob("*.json"), key=lambda x: x.stat().st_mtime,
                    reverse=True):
        if p.name.endswith("_stats.json"):
            continue
        try:
            m = game_metrics(p.stem, base)
        except Exception:
            continue
        # 没有剧本来源的是测试产生的快照（persistence_test 等），不是对局。
        if not m.get("script_id"):
            continue
        rooms.append(m)
    return rooms
