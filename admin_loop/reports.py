"""结构化报修：裁判侧教训收成机器可读的报修记录。

口径复用 experience.py（MISTAKE_TEXTS / referee_experience.json），不另起
一套判定。同一问题（kind + script_id）多局出现只记一次：occurrences 累加、
rooms 累加，状态记在 reports_state.json 里（本模块只累加出现记录，状态由
驱动器改）。
"""
import json
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
LOOP_DIR = Path(__file__).resolve().parent
REFEREE_PATH = BASE / "referee_experience.json"
STATE_PATH = LOOP_DIR / "reports_state.json"

# kind -> 严重程度（固定映射，确定性）。
SEVERITY = {
    "vote_fallback": "high",
    "whisper_mismatch": "high",
    "whisper_ask_mismatch": "high",
    "wrong_hint": "medium",
    "publish_unavailable": "medium",
    "safe_line": "low",
    "zero_vote": "high",
}

# kind -> 该教训对应的指标键（关卡用：修后这项指标应下降）。
KIND_METRIC = {
    "vote_fallback": "fallback_votes",
    "whisper_mismatch": "whisper_mismatch",
    "whisper_ask_mismatch": "whisper_ask_mismatch",
    "wrong_hint": "wrong_hint_count",
    "publish_unavailable": "publish_unavailable",
    "safe_line": "safe_lines",
    "zero_vote": "votes_cast",
}

STATUSES = ("open", "in_progress", "fixed", "needs_human", "rolled_back")


def lesson_kind(text):
    """按 experience.MISTAKE_TEXTS 的口径把教训文本映射回 kind。"""
    from experience import MISTAKE_TEXTS
    for kind, template in MISTAKE_TEXTS.items():
        if text == template:
            return kind
    return "unknown"


def report_id(kind, script_id):
    return f"{kind}:{script_id or 'general'}"


def _load_state(state_path=None):
    if state_path is None:
        state_path = STATE_PATH
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state, state_path=None):
    if state_path is None:
        state_path = STATE_PATH
    Path(state_path).write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _now_ts():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def collect_reports(referee_path=REFEREE_PATH, state_path=None,
                    save_state=True):
    if state_path is None:
        state_path = STATE_PATH
    """收报修：裁判教训按 (kind, script_id) 去重，occurrences/rooms 累加。

    referee_experience.json 本身按 (script_id, text) 去重、只留最新一条，
    所以同一问题在新局里再犯时，本函数靠 state 文件里的 rooms 列表认出
    “新房间 = 又犯一次”，occurrences +1。返回按严重程度、再按 occurrences
    降序排好的报修列表。
    """
    try:
        raw = json.loads(Path(referee_path).read_text(encoding="utf-8"))
        entries = raw.get("entries", []) if isinstance(raw, dict) else raw
    except Exception:
        entries = []
    state = _load_state(state_path)
    changed = False
    reports = {}
    for ent in entries or []:
        text = (ent or {}).get("text") or ""
        kind = lesson_kind(text)
        script_id = (ent or {}).get("script_id") or "general"
        rid = report_id(kind, script_id)
        room = (ent or {}).get("room") or ""
        ts = (ent or {}).get("ts") or ""
        st = state.setdefault(rid, {"status": "open", "occurrences": 0,
                                    "rooms": [], "first_seen": ts,
                                    "last_seen": ts, "history": []})
        if room and room not in st.get("rooms", []):
            st.setdefault("rooms", []).append(room)
            st["occurrences"] = st.get("occurrences", 0) + 1
            st["last_seen"] = ts or st.get("last_seen") or ""
            if not st.get("first_seen"):
                st["first_seen"] = ts or ""
            changed = True
        if rid not in reports:
            reports[rid] = {
                "report_id": rid, "kind": kind, "text": text,
                "severity": SEVERITY.get(kind, "low"),
                "metric": KIND_METRIC.get(kind),
                "script_id": script_id,
                "status": st.get("status", "open"),
                "occurrences": st.get("occurrences", 0),
                "rooms": list(st.get("rooms", [])),
                "first_seen": st.get("first_seen", ""),
                "last_seen": st.get("last_seen", ""),
                "evidence": (ent or {}).get("evidence") or {},
                "source_ids": [],
            }
        reports[rid]["source_ids"].append((ent or {}).get("id") or "")
    if changed and save_state:
        _save_state(state, state_path)
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(reports.values(),
                  key=lambda r: (order.get(r["severity"], 2),
                                 -r["occurrences"], r["report_id"]))


def set_status(rid, status, detail="", state_path=None):
    if state_path is None:
        state_path = STATE_PATH
    """改一条报修的状态（驱动器/修复流程调用），记 history。"""
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")
    state = _load_state(state_path)
    st = state.setdefault(rid, {"status": "open", "occurrences": 0,
                                "rooms": [], "first_seen": "",
                                "last_seen": "", "history": []})
    st["status"] = status
    st.setdefault("history", []).append(
        {"ts": _now_ts(), "event": status, "detail": detail})
    _save_state(state, state_path)
    return st
