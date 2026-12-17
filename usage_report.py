"""Token/费用看板的数据层：读 saves/*_stats.json 与房间存档，组装
对局列表与单局详情；进行中的局由 server 传 live 条目进来。

只做纯数据组装，不碰 server、不调模型，方便单测。
"""

import json
import time
from pathlib import Path

import pricing

BASE_DIR = Path(__file__).resolve().parent
SAVES_DIR = BASE_DIR / "saves"

ROLE_LABELS = {
    "referee": "裁判",
    "compile": "编译",
    "admin": "管理",
    "other": "其他",
}


def read_stats_usage(stats_dir, room_id):
    """读已有 stats 文件里的 model_usage（续跑合并用；没有返回 None）。"""
    try:
        p = Path(stats_dir) / f"{room_id}_stats.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        usage = data.get("model_usage")
        return usage if isinstance(usage, dict) else None
    except Exception:
        return None


def load_stats(saves_dir=None):
    """读全部 saves/*_stats.json（写坏的跳过），按 ts 倒序。"""
    d = Path(saves_dir) if saves_dir else SAVES_DIR
    if not d.exists():
        return []
    rows = []
    for p in sorted(d.glob("*_stats.json"),
                    key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or not data.get("room"):
            continue
        rows.append(data)
    return rows


def load_room_save(saves_dir, room_id):
    """读房间存档（拿模型快照与角色名；没有返回 None）。"""
    try:
        p = Path(saves_dir) / f"{room_id}.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def game_type_of(script_id, save=None):
    if (script_id or "") == "werewolf":
        return "werewolf"
    if save and ((save.get("world") or {}).get("script_meta") or {}).get(
            "game_type") == "werewolf":
        return "werewolf"
    return "murder"


def role_label(role_key, save=None):
    """用量里的角色键 -> 展示名。player:A:wolf_1 -> “A · 角色231号”。"""
    if role_key in ROLE_LABELS:
        return ROLE_LABELS[role_key]
    if isinstance(role_key, str) and role_key.startswith("player:"):
        parts = role_key.split(":", 2)
        letter = parts[1] if len(parts) > 1 else "?"
        agent_id = parts[2] if len(parts) > 2 else ""
        name = agent_id
        try:
            agents = ((save or {}).get("world") or {}).get("agents") or {}
            if agent_id in agents:
                name = agents[agent_id].get("name") or agent_id
        except Exception:
            pass
        return f"{letter} · {name}"
    return role_key or "其他"


def summarize(usage, cost=None):
    """用量 + 费用汇总成一行摘要（列表用）。"""
    import llm
    norm = llm.normalize_usage(usage)
    est = cost if isinstance(cost, dict) else pricing.estimate_cost(norm)
    total = int(norm.get("total_tokens") or 0)
    calls = int(norm.get("calls") or 0)
    has_usage = bool(calls or total)
    has_split = bool(est.get("has_split")) and total > 0
    models = [{"model": m, "tokens": int((norm.get("by_model") or {})[m].get("total_tokens") or 0)}
              for m in sorted(norm.get("by_model") or {},
                              key=lambda k: (norm["by_model"][k].get("total_tokens") or 0),
                              reverse=True)]
    return {
        "calls": calls,
        "total_tokens": total,
        "prompt_tokens": int(norm.get("prompt_tokens") or 0),
        "completion_tokens": int(norm.get("completion_tokens") or 0),
        # 没有用量数据的历史局：费用不写 0，写 None，页面显示“无数据”。
        "cost_cny": est.get("cost_cny") if has_usage else None,
        "cost_complete": bool(est.get("complete")),
        "has_usage": has_usage,
        "has_split": has_split,
        "estimated_split": bool(est.get("estimated_split")),
        "unknown_models": est.get("unknown_models") or [],
        "models": models,
        "image_count": int((norm.get("images") or {}).get("count") or 0),
        "image_cost_cny": (est.get("images") or {}).get("cost_cny", 0.0),
    }


def _row_from_stats(data, saves_dir):
    usage = data.get("model_usage") or {}
    cost = data.get("cost_estimate")
    save = load_room_save(saves_dir, data.get("room") or "")
    s = summarize(usage, cost)
    return {
        "room": data.get("room") or "",
        "script_id": data.get("script_id") or "",
        "game_type": game_type_of(data.get("script_id"), save),
        "ts": data.get("ts") or "",
        "ending_key": data.get("ending_key") or "",
        "status": "finished",
        **s,
    }


def _row_from_live(entry):
    usage = (entry or {}).get("usage") or {}
    s = summarize(usage)
    return {
        "room": entry.get("room") or "",
        "script_id": entry.get("script_id") or "",
        "game_type": entry.get("game_type") or "murder",
        "ts": entry.get("ts") or "",
        "ending_key": "",
        "status": "running",
        **s,
    }


def list_games(saves_dir=None, live=()):
    """对局列表：已结束的（stats 文件）+ 进行中的（live 条目）。

    live 条目由 server 组装：{room, script_id, game_type, ts, usage}。
    进行中的排前面，按 ts 倒序。
    """
    d = Path(saves_dir) if saves_dir else SAVES_DIR
    rows = [_row_from_stats(data, d) for data in load_stats(d)]
    live_rows = [_row_from_live(e) for e in (live or [])]
    rows.sort(key=lambda r: (r.get("ts") or ""), reverse=True)
    live_rows.sort(key=lambda r: (r.get("ts") or ""), reverse=True)
    return live_rows + rows


def game_detail(saves_dir=None, room_id="", live=None):
    """单局详情：按模型表、按角色表、模型快照、生图用量、费用明细。

    优先读 stats（已结束）；没有 stats 时读 live（进行中）；都没有返回 None。
    """
    import llm
    d = Path(saves_dir) if saves_dir else SAVES_DIR
    stats = None
    try:
        p = d / f"{room_id}_stats.json"
        stats = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        stats = None
    save = load_room_save(d, room_id)
    if stats is not None:
        usage = stats.get("model_usage") or {}
        cost = stats.get("cost_estimate")
        status = "finished"
        script_id = stats.get("script_id") or ""
        ts = stats.get("ts") or ""
        ending_key = stats.get("ending_key") or ""
    elif live is not None:
        usage = (live or {}).get("usage") or {}
        cost = None
        status = "running"
        script_id = (live or {}).get("script_id") or ""
        ts = (live or {}).get("ts") or ""
        ending_key = ""
    else:
        return None
    norm = llm.normalize_usage(usage)
    est = cost if isinstance(cost, dict) else pricing.estimate_cost(norm)
    by_model = []
    for model in sorted(norm["by_model"],
                        key=lambda m: norm["by_model"][m]["total_tokens"],
                        reverse=True):
        e = norm["by_model"][model]
        ce = (est.get("by_model") or {}).get(model) or {}
        by_model.append({
            "model": model,
            "calls": e["calls"],
            "prompt_tokens": e["prompt_tokens"],
            "completion_tokens": e["completion_tokens"],
            "total_tokens": e["total_tokens"],
            "cost_cny": ce.get("cost_cny"),
            "estimated_split": bool(ce.get("estimated_split")),
            "priced": bool(ce.get("priced")),
        })
    by_role = []
    for key in sorted(norm["by_role"],
                      key=lambda r: norm["by_role"][r]["total_tokens"],
                      reverse=True):
        e = norm["by_role"][key]
        rcost = 0.0
        rpriced = True
        sub = []
        for model in sorted(e["by_model"],
                            key=lambda m: e["by_model"][m]["total_tokens"],
                            reverse=True):
            se = e["by_model"][model]
            ce = (est.get("by_model") or {}).get(model) or {}
            mc = ce.get("cost_cny")
            if mc is None:
                rpriced = False
            else:
                # 角色内按输入/输出占比分摊该模型的费用（拆分缺失时按总量比）
                pt = se["prompt_tokens"] or 0
                ct = se["completion_tokens"] or 0
                tt = se["total_tokens"] or 0
                tot_pt = norm["by_model"][model]["prompt_tokens"]
                tot_ct = norm["by_model"][model]["completion_tokens"]
                tot_tt = norm["by_model"][model]["total_tokens"]
                if (pt or ct) and (tot_pt or tot_ct):
                    share = ((pt * (pricing.TEXT_PRICES.get(model) or {})
                              .get("input", 0)
                              + ct * (pricing.TEXT_PRICES.get(model) or {})
                              .get("output", 0)) / 1_000_000)
                elif tot_tt:
                    share = (mc or 0.0) * tt / tot_tt
                else:
                    share = 0.0
                rcost += share
            sub.append({
                "model": model,
                "calls": se["calls"],
                "prompt_tokens": se["prompt_tokens"],
                "completion_tokens": se["completion_tokens"],
                "total_tokens": se["total_tokens"],
                "cost_cny": (round(share, 4)
                             if mc is not None else None),
            })
        by_role.append({
            "key": key,
            "label": role_label(key, save),
            "calls": e["calls"],
            "prompt_tokens": e["prompt_tokens"],
            "completion_tokens": e["completion_tokens"],
            "total_tokens": e["total_tokens"],
            "cost_cny": round(rcost, 4) if rpriced else None,
            "by_model": sub,
        })
    snapshot = None
    if save:
        snapshot = save.get("model_snapshot")
    return {
        "room": room_id,
        "script_id": script_id,
        "game_type": game_type_of(script_id, save),
        "ts": ts,
        "ending_key": ending_key,
        "status": status,
        "calls": norm["calls"],
        "total_tokens": norm["total_tokens"],
        "prompt_tokens": norm["prompt_tokens"],
        "completion_tokens": norm["completion_tokens"],
        "has_usage": bool(norm["calls"] or norm["total_tokens"]),
        "has_split": bool(est.get("has_split")) and norm["total_tokens"] > 0,
        "estimated_split": bool(est.get("estimated_split")),
        "cost_cny": (est.get("cost_cny")
                     if (norm["calls"] or norm["total_tokens"]) else None),
        "cost_complete": bool(est.get("complete")),
        "unknown_models": est.get("unknown_models") or [],
        "by_model": by_model,
        "by_role": by_role,
        "images": est.get("images") or {"count": 0, "cost_cny": 0.0,
                                         "by_model": {}},
        "model_snapshot": snapshot,
        "price_note": pricing.PRICE_NOTE,
        "price_source": pricing.PRICE_SOURCE,
        "price_checked": pricing.PRICE_CHECKED,
    }


def fmt_ts(epoch):
    """epoch 秒 -> 本地时间串（进行中的局用）。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(epoch)))
    except Exception:
        return ""
