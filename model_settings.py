"""多模型配置：结构、默认值、建议值、校验、落盘。

落盘文件 model_settings.json（项目根目录，.gitignore 忽略）只存：
厂家名、模型 id、采样参数。不存 key——key 只走服务端环境变量。

四类 agent：
- referee 裁判：结算判定、图谱、压缩摘要等裁判侧调用
- player 玩家：全部角色发言/投票/私聊等玩家侧调用，可按出场顺序逐行配
- compile 编译：AI 整理 YAML（do_compose）+ 视觉 OCR（VL 模型）
- admin 管理：评分扮演等管理侧调用（admin loop 本身走 Muse 子代理，不走这里）

玩家行：按出场顺序把房间角色映射到 player_rows[slot]；超出个数的玩家
回落到 player 默认。slot = 角色 id 在 ws.agents 里的顺序。
"""
import copy
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = BASE_DIR / "model_settings.json"

CATEGORIES = ["referee", "player", "compile", "admin"]

CATEGORY_NAMES = {
    "referee": "裁判",
    "player": "玩家",
    "compile": "编译",
    "admin": "管理",
}

CATEGORY_DESCS = {
    "referee": "结算判定、图谱、历史压缩等裁判侧调用",
    "player": "角色发言、投票、私聊等玩家侧调用（可逐行配）",
    "compile": "AI 整理 YAML + 视觉 OCR（线索卡/角色本识别）",
    "admin": "评分扮演等管理侧调用",
}

# 各类 agent 的建议默认值（也是配置缺省时的回落值）。
# temperature / top_p 的建议区间写在 SUGGESTIONS 里，前端直接展示。
DEFAULT_AGENTS: Dict[str, Dict] = {
    "referee": {
        "provider": "dashscope", "model": "glm-5.3",
        "fast_model": "glm-5.3-prime",
        "temperature": 0.25, "fast_temperature": 0.1, "top_p": 0.9,
        "max_tokens": 2000, "timeout": 120, "retries": 1,
    },
    "player": {
        "provider": "dashscope", "model": "glm-5.3",
        "fast_model": "glm-5.3-prime",
        "temperature": 0.8, "fast_temperature": 0.1, "top_p": 1.0,
        "max_tokens": 2000, "timeout": 120, "retries": 1,
    },
    "compile": {
        "provider": "dashscope", "model": "glm-5.3",
        "fast_model": "glm-5.3-prime",
        "temperature": 0.2, "fast_temperature": 0.1, "top_p": 1.0,
        "max_tokens": 4000, "timeout": 180, "retries": 1,
        "vl_model": "qwen3-vl-plus", "vl_temperature": 0.05,
    },
    "admin": {
        "provider": "dashscope", "model": "glm-5.3-prime",
        "fast_model": "glm-5.3-prime",
        "temperature": 0.3, "fast_temperature": 0.1, "top_p": 0.9,
        "max_tokens": 1200, "timeout": 120, "retries": 1,
    },
}

# 每类 agent 每个参数旁边的建议值（前端直接显示）。
SUGGESTIONS: Dict[str, Dict[str, str]] = {
    "referee": {
        "model": "建议用较强的模型，如 glm-5.3",
        "temperature": "建议 0.2–0.3：判定要稳，太高会乱判",
        "fast_temperature": "建议 0.1：结构化判定越稳越好",
        "top_p": "建议 0.9",
        "max_tokens": "建议 2000",
    },
    "player": {
        "model": "建议 glm-5.3；想省 token 可用 glm-5.3-prime",
        "temperature": "建议 0.7–0.9：太低像背书，太高容易出戏",
        "fast_temperature": "建议 0.1：反思/校验是快问，越稳越好",
        "top_p": "建议 1.0（不限制）",
        "max_tokens": "建议 2000",
    },
    "compile": {
        "model": "建议 glm-5.3：整理 YAML 要准",
        "temperature": "建议 0.2：整理类任务要稳",
        "vl_model": "建议 qwen3-vl-plus：OCR 专用视觉模型",
        "vl_temperature": "建议 0.05：OCR 越稳越好",
        "top_p": "建议 1.0（不限制）",
        "max_tokens": "建议 4000：整理输出比较长",
    },
    "admin": {
        "model": "建议 glm-5.3-prime：评分是轻量活，没必要用大模型",
        "temperature": "建议 0.3：打分要稳，但别太死板",
        "fast_temperature": "建议 0.1",
        "top_p": "建议 0.9",
        "max_tokens": "建议 1200",
    },
}

# 参数校验范围：超范围直接拒绝保存（不做静默钳制，避免用户以为生效了）。
RANGES = {
    "temperature": (0.0, 2.0),
    "fast_temperature": (0.0, 2.0),
    "vl_temperature": (0.0, 2.0),
    "top_p": (0.0, 1.0),          # 0 不允许（top_p=0 无意义），校验时单独处理
    "max_tokens": (1, 32768),
    "timeout": (5, 600),
    "retries": (0, 5),
}
INT_FIELDS = {"max_tokens", "retries"}
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/]*$")
PROFILE_FIELDS = ("provider", "model", "fast_model", "temperature",
                  "fast_temperature", "top_p", "max_tokens", "timeout",
                  "retries", "vl_model", "vl_temperature")
MAX_PLAYER_ROWS = 12
MAX_PLAYER_COUNT = 12


def default_settings() -> Dict:
    """一份全新的默认配置（深拷贝，调用方随便改）。"""
    return {
        "version": 1,
        "providers": [],          # 自定义厂家；内置百炼不放这里
        "agents": copy.deepcopy(DEFAULT_AGENTS),
        "player_count": 5,
        # 玩家行默认 = 玩家默认配置的独立拷贝，逐行可改
        "player_rows": [copy.deepcopy(DEFAULT_AGENTS["player"])
                        for _ in range(5)],
    }


def _clean_model(value, field: str, where: str, errors: List[str]) -> str:
    v = "" if value is None else str(value).strip()
    if not v:
        return ""
    if len(v) > 128 or not _MODEL_RE.match(v):
        errors.append(f"{where} 的 {field} 非法：{v!r}（模型名只允许字母/数字/._-/，不超过 128 字）")
        return ""
    return v


def _clean_number(value, field: str, where: str, errors: List[str],
                  default) -> object:
    if value is None or value == "":
        return default
    lo, hi = RANGES[field]
    try:
        v = int(value) if field in INT_FIELDS else float(value)
    except (TypeError, ValueError):
        errors.append(f"{where} 的 {field} 不是数字：{value!r}")
        return default
    if field == "top_p" and v <= 0:
        errors.append(f"{where} 的 top_p 必须大于 0（1.0 = 不限制）")
        return default
    if v < lo or v > hi:
        errors.append(f"{where} 的 {field} 超出范围：{v}（允许 {lo}–{hi}）")
        return default
    return v


def clean_profile(raw, where: str, provider_ids, errors: List[str]) -> Dict:
    """清洗一行 agent 配置；非法字段记 errors，返回清洗后的行。"""
    raw = raw if isinstance(raw, dict) else {}
    out: Dict = {}
    provider = str(raw.get("provider") or "dashscope").strip()
    if provider not in provider_ids:
        errors.append(f"{where} 的厂家 {provider!r} 不存在（先在厂家管理里添加）")
        provider = "dashscope"
    out["provider"] = provider
    for f in ("model", "fast_model", "vl_model"):
        out[f] = _clean_model(raw.get(f), f, where, errors)
    for f in ("temperature", "fast_temperature", "vl_temperature",
              "top_p", "max_tokens", "timeout", "retries"):
        out[f] = _clean_number(raw.get(f), f, where, errors,
                               DEFAULT_AGENTS["player"].get(f)
                               if f not in ("vl_model", "vl_temperature")
                               else DEFAULT_AGENTS["compile"].get(f))
    # vl 字段只在编译行有意义，其它行去掉，保持配置干净
    if "编译" not in where:
        out.pop("vl_model", None)
        out.pop("vl_temperature", None)
    return out


def validate_settings(data) -> Tuple[Optional[Dict], List[str]]:
    """校验整份配置。返回 (清洗后的配置, 错误列表)；有错时配置为 None。"""
    errors: List[str] = []
    if not isinstance(data, dict):
        return None, ["配置必须是对象"]
    # ---- 厂家 ----
    providers: List[Dict] = []
    provider_ids = {"dashscope"}
    for i, p in enumerate(data.get("providers") or []):
        try:
            from providers import validate_provider
            rec = validate_provider(p)
        except ValueError as e:
            errors.append(f"厂家 #{i + 1}：{e}")
            continue
        if rec["id"] in provider_ids:
            errors.append(f"厂家 #{i + 1}：id {rec['id']!r} 与已有厂家重复")
            continue
        provider_ids.add(rec["id"])
        providers.append(rec)
    # ---- 四类 agent ----
    agents: Dict[str, Dict] = {}
    raw_agents = data.get("agents") or {}
    for cat in CATEGORIES:
        where = CATEGORY_NAMES[cat]
        # clean_profile 按 where 判断：只有编译行保留 vl_model/vl_temperature
        agents[cat] = clean_profile(raw_agents.get(cat), where,
                                    provider_ids, errors)
    # ---- 玩家行 ----
    try:
        # 注意：0 是合法输入（要报错），不能用 `or 5` 把 0 吞成默认 5
        count = 5 if data.get("player_count") is None else int(data.get("player_count"))
    except (TypeError, ValueError):
        errors.append("玩家个数必须是数字")
        count = 5
    if count < 1 or count > MAX_PLAYER_COUNT:
        errors.append(f"玩家个数超出范围：{count}（允许 1–{MAX_PLAYER_COUNT}）")
        count = max(1, min(MAX_PLAYER_COUNT, count))
    raw_rows = data.get("player_rows") or []
    if not isinstance(raw_rows, list):
        errors.append("玩家行必须是数组")
        raw_rows = []
    if len(raw_rows) > MAX_PLAYER_ROWS:
        errors.append(f"玩家行太多：{len(raw_rows)} 行（最多 {MAX_PLAYER_ROWS} 行）")
        raw_rows = raw_rows[:MAX_PLAYER_ROWS]
    rows: List[Dict] = []
    for i, r in enumerate(raw_rows):
        rows.append(clean_profile(r, f"玩家行 {chr(65 + i)}",
                                  provider_ids, errors))
    # 行数不足 player_count 时用玩家默认补齐；多余的行保留（开局只取前 N 行）
    while len(rows) < count:
        rows.append(copy.deepcopy(agents["player"]))
    if errors:
        return None, errors
    return {
        "version": 1,
        "providers": providers,
        "agents": agents,
        "player_count": count,
        "player_rows": rows,
    }, []


def load_settings() -> Dict:
    """读盘；文件不存在/损坏时返回默认配置（不抛错，服务不能因此起不来）。"""
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        cleaned, errors = validate_settings(raw)
        if cleaned is not None:
            return cleaned
        print(f"⚠️ model_settings.json 校验失败（{errors[:2]}），用默认配置")
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"⚠️ model_settings.json 读盘失败（{type(e).__name__}: {e}），用默认配置")
    return default_settings()


def save_settings(data: Dict) -> Dict:
    """校验 + 原子落盘；校验不过抛 ValueError（带全部错误）。"""
    cleaned, errors = validate_settings(data)
    if cleaned is None:
        raise ValueError("；".join(errors))
    tmp = SETTINGS_PATH.with_name(f".{SETTINGS_PATH.name}.tmp")
    tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(SETTINGS_PATH)
    return cleaned


def public_settings(settings: Dict) -> Dict:
    """给前端的配置视图：补建议值、厂家列表（带 key 是否已配，不含 key）。"""
    from providers import BUILTIN_PROVIDERS, key_configured, COMMON_MODELS
    provs = [dict(BUILTIN_PROVIDERS["dashscope"])]
    for p in settings.get("providers") or []:
        provs.append(dict(p))
    for p in provs:
        # key_configured 只表示服务端有没有配 key；key_env 是变量名不是 key 本身，可以公开
        p["key_configured"] = key_configured(p)
    return {
        "settings": settings,
        "suggestions": SUGGESTIONS,
        "category_names": CATEGORY_NAMES,
        "category_descs": CATEGORY_DESCS,
        "providers": provs,
        "common_models": COMMON_MODELS,
    }
