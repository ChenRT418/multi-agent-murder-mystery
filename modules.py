"""模块注册表：把网站的「轮数 / 每轮时长 / 线索池 / 互动密度 / 投票 / 评分」变成模块。

设计原则
--------
1. **注册表是唯一的真相**：前端渲染配置表单、后端校验、运行时解析都读这里，
   避免"前端一个默认值、后端一个默认值"的漂移。
2. **数据在 `module_config` 表**（每个剧本一套）：裁判是唯一写者。
3. **解析结果分两路注入**：
   - 规则类（行动力/轮数）→ `WorldState.rules` 与 `script_meta`
   - 行为类（时长/密度/投票/评分）→ `AutoPlay` 与 `Room`
4. **关闭 = 有明确语义**，不是"参数变 0 后崩掉"：
   - `clock` 关 → 不限时（round_time_limit=0）
   - `search`/`chat`/`whisper`/`ask` 关 → 该环节 0 次，AutoPlay 必须能安全跳过
   - `vote` 关 → 只在最后一轮投票（否则永远结算不了）
   - `score` 关 → 对局结束不生成评分

不做什么：模块不是"插件系统"，不能热加载任意代码；它只调参数与开关。
"""
from typing import Any, Dict, List, Optional

# 参数类型：int / bool / str
# `key` 是运行时 settings 里的扁平字段名
DEFAULT_MODULES: List[Dict] = [
    {
        "id": "round", "name": "游戏轮数", "desc": "推进几轮后结算",
        "params": [
            {"key": "rounds", "label": "轮数", "type": "int",
             "default": 4, "min": 1, "max": 30},
        ],
    },
    {
        "id": "clock", "name": "每轮时间上限", "desc": "单轮对话超时即熔断进入投票",
        "params": [
            {"key": "round_time_limit", "label": "秒（0=不限）", "type": "int",
             "default": 180, "min": 0, "max": 3600},
        ],
    },
    {
        "id": "clue_pool", "name": "线索池抽取", "desc": "按手册发 / 随机发 / 只能索要",
        "params": [
            {"key": "clue_pool_mode", "label": "模式", "type": "str",
             "default": "manual", "options": ["manual", "random", "request"],
             "hint": "manual=按 dm_steps 指定对象；random=该轮随机给某人；request=不主动发、只能索要"},
        ],
    },
    {
        "id": "search", "name": "搜证与行动力", "desc": "每人每轮搜证次数、行动力上限",
        "params": [
            {"key": "search_times", "label": "每人搜证次数", "type": "int",
             "default": 3, "min": 0, "max": 8},
            {"key": "action_points", "label": "行动力（0=不限）", "type": "int",
             "default": 0, "min": 0, "max": 20},
        ],
    },
    {
        "id": "chat", "name": "公聊", "desc": "每轮让所有角色依次说几遍",
        "params": [
            {"key": "chat_rounds", "label": "公聊轮数", "type": "int",
             "default": 2, "min": 0, "max": 6},
        ],
    },
    {
        "id": "whisper", "name": "私聊", "desc": "每轮私聊计时（秒），自由配对",
        "params": [
            {"key": "private_time_limit", "label": "私聊时长（秒，0=不私聊）", "type": "int",
             "default": 120, "min": 0, "max": 3600},
        ],
    },
    {
        "id": "ask", "name": "质询", "desc": "每轮点名质询次数",
        "params": [
            {"key": "ask_times", "label": "质询次数", "type": "int",
             "default": 2, "min": 0, "max": 6},
        ],
    },
    {
        "id": "vote", "name": "投票环节", "desc": "哪些轮投票（手册里有些轮不投）",
        "params": [
            {"key": "vote_every_round", "label": "每轮都投", "type": "bool",
             "default": True},
            {"key": "vote_final_always", "label": "最后一轮必投", "type": "bool",
             "default": True, "hint": "关闭后可能整局没有结算，慎用"},
        ],
    },
    {
        "id": "script_grant", "name": "角色剧本发放", "desc": "裁判命令 DM 逐轮发放",
        "params": [
            {"key": "auto_grant", "label": "轮开始时自动发本轮剧本", "type": "bool",
             "default": True},
        ],
    },
    {
        "id": "score", "name": "评分", "desc": "对局结束给 AI 角色打分（仅主持人可见）",
        "params": [
            {"key": "score_enabled", "label": "对局结束自动评分", "type": "bool",
             "default": True},
            {"key": "score_use_llm", "label": "加评角色扮演（耗模型）", "type": "bool",
             "default": False},
        ],
    },
    {
        "id": "model", "name": "模型与采样", "desc": "作答/快问模型、温度与 top_p",
        "params": [
            {"key": "answer_model", "label": "作答模型", "type": "str",
             "default": "qwen3.7-plus",
             "options": ["qwen3.7-plus", "qwen-plus", "qwen-max"]},
            {"key": "fast_model", "label": "快问模型", "type": "str",
             "default": "qwen3.8-flash",
             "options": ["qwen3.8-flash", "qwen-flash", "qwen-turbo"]},
            {"key": "answer_temperature", "label": "作答温度", "type": "float",
             "default": 0.8, "min": 0, "max": 2},
            {"key": "fast_temperature", "label": "快问温度", "type": "float",
             "default": 0.1, "min": 0, "max": 2},
            {"key": "top_p", "label": "top_p", "type": "float",
             "default": 1.0, "min": 0, "max": 1,
             "hint": "1.0=不限制；百炼不保证 top_k，统一用 top_p"},
            {"key": "role_models", "label": "按角色覆盖作答模型", "type": "str",
             "default": "",
             "hint": 'JSON 示例 {"killer": "qwen-max"}，按角色 id 覆盖作答模型'},
        ],
    },
    {
        "id": "budget", "name": "token 预算", "desc": "单局 token 上限，超了自动降级",
        "params": [
            {"key": "token_budget", "label": "token 预算（0=不限）", "type": "int",
             "default": 0, "min": 0, "max": 10000000, "hint": "0=不限"},
            {"key": "downgrade_on_exceed", "label": "超限后降级为 flash", "type": "bool",
             "default": True},
        ],
    },
]

_BY_ID = {m["id"]: m for m in DEFAULT_MODULES}

# 关闭模块时把参数压成这个值（保证"关掉=不执行"，而不是留旧值）
_OFF_VALUES = {
    "round": {},
    "clock": {"round_time_limit": 0},
    "clue_pool": {"clue_pool_mode": "manual"},
    "search": {"search_times": 0, "action_points": 0},
    "chat": {"chat_rounds": 0},
    "whisper": {"private_time_limit": 0},
    "ask": {"ask_times": 0},
    "vote": {"vote_every_round": False, "vote_final_always": True},
    "script_grant": {"auto_grant": False},
    "score": {"score_enabled": False, "score_use_llm": False},
    "model": {},
    "budget": {"token_budget": 0},
}


def registry() -> List[Dict]:
    """给前端渲染用的模块定义（深拷贝，避免调用方改到注册表）。"""
    out = []
    for m in DEFAULT_MODULES:
        out.append({
            "id": m["id"], "name": m["name"], "desc": m["desc"],
            "params": [dict(p) for p in m["params"]],
        })
    return out


def defaults() -> Dict[str, Any]:
    """所有参数的默认值（扁平）。"""
    out: Dict[str, Any] = {}
    for m in DEFAULT_MODULES:
        for p in m["params"]:
            out[p["key"]] = p["default"]
    return out


def _coerce(spec: Dict, value: Any) -> Any:
    """按参数定义把值转成正确类型；不合法就回退默认值。"""
    t = spec.get("type")
    try:
        if t == "int":
            v = int(value)
            v = max(int(spec.get("min", v)), min(int(spec.get("max", v)), v))
            return v
        if t == "float":
            v = float(value)
            v = max(float(spec.get("min", v)), min(float(spec.get("max", v)), v))
            return v
        if t == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on", "是")
            return bool(value)
        if t == "str":
            v = str(value)
            opts = spec.get("options")
            if opts and v not in opts:
                return spec.get("default")
            return v
    except (TypeError, ValueError):
        pass
    return spec.get("default")


def resolve(db, script_id: Optional[str]) -> Dict[str, Dict]:
    """读库里的模块配置，补全默认值。返回 {module_id: {enabled, params, params_spec}}。"""
    stored: Dict[str, Dict] = {}
    if db is not None and script_id:
        stored = db.modules(script_id) or {}

    out: Dict[str, Dict] = {}
    for m in DEFAULT_MODULES:
        mid = m["id"]
        cur = stored.get(mid) or {}
        enabled = bool(cur.get("enabled", True))
        params = {}
        given = cur.get("params") or {}
        for p in m["params"]:
            raw = given.get(p["key"], p["default"])
            params[p["key"]] = _coerce(p, raw) if enabled else p["default"]
        if not enabled:
            params.update(_OFF_VALUES.get(mid, {}))
        out[mid] = {
            "enabled": enabled,
            "params": params,
            "model": cur.get("model"),
            "name": m["name"],
            "desc": m["desc"],
            "spec": [dict(p) for p in m["params"]],
        }
    return out


def settings(db, script_id: Optional[str],
             meta: Optional[Dict] = None) -> Dict[str, Any]:
    """解析成运行时扁平设置。meta 用于"模块没配过时"回落到剧本元数据。"""
    mods = resolve(db, script_id)
    s: Dict[str, Any] = {"modules": {k: v["enabled"] for k, v in mods.items()}}
    for mid, m in mods.items():
        s.update(m["params"])
    # 每模块单独配的模型（只含配了 model 的模块），供 llm.model_for 按模块覆盖
    s["model_overrides"] = {mid: m["model"] for mid, m in mods.items()
                            if m.get("model")}

    # 轮数：模块没单独配时就按剧本 meta
    meta = meta or {}
    if not (mods.get("round") or {}).get("enabled"):
        s["rounds"] = int(meta.get("rounds") or s.get("rounds") or 4)
    return s


def apply_to_ws(ws, s: Dict[str, Any]) -> None:
    """规则类设置写进 WorldState（行动力、轮数、原样带回的规则）。

    注意：`action_points = 0` 在模块里表示"不限/不由模块管"，此时**不能**去覆盖
    WorldState 里来自剧本 rules 的值（否则会把手册的「5 点行动力」洗掉）。
    """
    try:
        if "rounds" in s:
            ws.script_meta["rounds"] = int(s["rounds"])
        ap = s.get("action_points")
        if ap is not None and int(ap) > 0:
            ws.rules["action_points"] = int(ap)
    except Exception:
        pass


def save(db, script_id: str, module_id: str, enabled: Optional[bool] = None,
         params: Optional[Dict] = None, model: Optional[str] = None) -> Dict:
    """校验后写入。只接受注册表里有的模块与参数，其它一律忽略（防脏数据）。
    model 不给时保留库里已有的（避免把已配的模型洗掉）；传 "" 表示清除。"""
    m = _BY_ID.get(module_id)
    if not m:
        raise KeyError(f"未知模块：{module_id}")
    cur = resolve(db, script_id).get(module_id) or {"enabled": True, "params": {}}
    new_enabled = cur["enabled"] if enabled is None else bool(enabled)
    merged = dict(cur.get("params") or {})
    for p in m["params"]:
        if params and p["key"] in params:
            merged[p["key"]] = _coerce(p, params[p["key"]])
    new_model = cur.get("model") if model is None else (model or None)
    db.set_module(script_id, module_id, new_enabled, merged, model=new_model)
    return {"module_id": module_id, "enabled": new_enabled, "params": merged,
            "model": new_model}