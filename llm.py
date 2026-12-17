"""底层 LLM 模块：5 个固定出口，所有 Agent 共用同一个百炼 Key。

DoAnswer   —— 角色发言（qwen3.7-plus）
DoReflect  —— 单轮反思、破绽打分（qwen3.8-flash）
DoValidate —— 泄密 / 剧透 / OOC 校验（qwen3.8-flash）
Memory     —— 记忆摘要（qwen3.8-flash）
Graph      —— 实体关系抽取（qwen3.8-flash）

设计约束：
- 反思只跑一轮，校验失败只重写一次，禁止循环——防止 token 空耗和看不见的推理劫持。
- 本文件只负责"调模型拿结构"，不做任何状态变更。
"""
import asyncio
import contextvars
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from dotenv import load_dotenv
from openai import AsyncOpenAI, BadRequestError

import model_settings

from schema_def import (
    ReflectResult, JudgeResult, GraphExtractResult, MemorySummaryResult,
    VoteDecision, ThoughtResult, GoalReview, PublishDecision, WhisperChoice,
    BallotDecision, ReportFindings, TrustVoteDecision,
    InterrogationQuestion, InterrogationAnswer,
    CapturePlan, CaptureJudgment,
    FloorChoice, KillAttempt,
    NightCheckChoice, NightHunterChoice, NightKillChoice, NightWitchChoice,
    NightGuardChoice, NightKnightChoice, NightWolfKingChoice,
    CTPoisonChoice, CTPickChoice, CTPairChoice, CTKillChoice,
    CTNominateChoice, CTSlayerChoice, CTGhostChoice,
)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

API_KEY = os.getenv("BAILIAN_API_KEY", "")
BASE_URL = os.getenv("BAILIAN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
MAX_SEM = int(os.getenv("MAX_SEM", "3"))
MODEL_ANSWER = os.getenv("MODEL_ANSWER", "qwen3.7-plus")
MODEL_FAST = os.getenv("MODEL_FAST", "qwen3.8-flash")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


@dataclass
class AgentProfile:
    """一行 agent 的模型 + 采样配置。字段为 None/空串表示“没配，走下级回落”。

    回落链（resolve_agent）：玩家行 > 玩家默认 > 类别默认 > 全局默认。
    vl_model / vl_temperature 只在 compile 行有意义。
    """
    provider: str = "dashscope"
    model: Optional[str] = None
    fast_model: Optional[str] = None
    temperature: Optional[float] = None
    fast_temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: Optional[int] = None
    timeout: Optional[float] = None
    retries: Optional[int] = None
    vl_model: Optional[str] = None
    vl_temperature: Optional[float] = None

    def to_dict(self) -> Dict:
        return {k: v for k, v in self.__dict__.items()}

    @classmethod
    def from_dict(cls, raw) -> "AgentProfile":
        raw = raw if isinstance(raw, dict) else {}
        kw = {}
        for f in ("provider", "model", "fast_model", "temperature",
                  "fast_temperature", "top_p", "max_tokens", "timeout",
                  "retries", "vl_model", "vl_temperature"):
            if raw.get(f) is not None and raw.get(f) != "":
                kw[f] = raw[f]
        return cls(**kw)


@dataclass
class ModelConfig:
    """模型与采样配置（进程级全局，见 configure_from_settings 的注释）。"""
    answer_model: str = "qwen3.7-plus"
    fast_model: str = "qwen3.8-flash"
    answer_temperature: float = 0.8
    fast_temperature: float = 0.1
    top_p: float = 1.0  # 1.0 = 不限制（不传给模型）
    role_models: Dict[str, str] = field(default_factory=dict)
    module_models: Dict[str, str] = field(default_factory=dict)
    # 按 agent 类别配的模型 + 参数（referee/player/compile/admin）
    agents: Dict[str, AgentProfile] = field(default_factory=dict)
    # 玩家逐行配置：slot = 角色 id 在 ws.agents 里的顺序；超出个数的玩家回落 player 默认
    player_rows: List[AgentProfile] = field(default_factory=list)
    player_count: int = 5


CONFIG = ModelConfig(
    answer_model=MODEL_ANSWER,
    fast_model=MODEL_FAST,
    answer_temperature=_env_float("ANSWER_TEMPERATURE", 0.8),
    fast_temperature=_env_float("FAST_TEMPERATURE", 0.1),
    top_p=_env_float("TOP_P", 1.0),
)


def _default_agents() -> Dict[str, AgentProfile]:
    return {cat: AgentProfile.from_dict(prof)
            for cat, prof in model_settings.DEFAULT_AGENTS.items()}


CONFIG.agents = _default_agents()
CONFIG.player_rows = [AgentProfile.from_dict(
    model_settings.DEFAULT_AGENTS["player"]) for _ in range(5)]


def configure(answer_model: Optional[str] = None, fast_model: Optional[str] = None,
              answer_temperature: Optional[float] = None,
              fast_temperature: Optional[float] = None,
              top_p: Optional[float] = None,
              role_models: Optional[Dict[str, str]] = None,
              module_models: Optional[Dict[str, str]] = None,
              agents: Optional[Dict] = None,
              player_rows: Optional[List] = None,
              player_count: Optional[int] = None) -> ModelConfig:
    """只更新给出的字段；同步 MODEL_ANSWER/MODEL_FAST，让仍直接用它们的
    快问出口（do_reflect/do_validate 等）也跟随配置。"""
    global MODEL_ANSWER, MODEL_FAST
    if answer_model:
        CONFIG.answer_model = answer_model
        MODEL_ANSWER = answer_model
    if fast_model:
        CONFIG.fast_model = fast_model
        MODEL_FAST = fast_model
    if answer_temperature is not None:
        CONFIG.answer_temperature = float(answer_temperature)
    if fast_temperature is not None:
        CONFIG.fast_temperature = float(fast_temperature)
    if top_p is not None:
        CONFIG.top_p = float(top_p)
    if role_models is not None:
        CONFIG.role_models = dict(role_models)
    if module_models is not None:
        CONFIG.module_models = dict(module_models)
    if agents is not None:
        for cat, prof in dict(agents).items():
            CONFIG.agents[cat] = (prof if isinstance(prof, AgentProfile)
                                  else AgentProfile.from_dict(prof))
        _sync_legacy_globals()
    if player_rows is not None:
        CONFIG.player_rows = [
            (r if isinstance(r, AgentProfile) else AgentProfile.from_dict(r))
            for r in list(player_rows)]
    if player_count is not None:
        CONFIG.player_count = max(1, int(player_count))
    return CONFIG


def _sync_legacy_globals() -> None:
    """玩家默认行的模型/温度同步回全局字段：老代码直接读 MODEL_ANSWER /
    MODEL_FAST / CONFIG.answer_temperature 的路径也能跟上新配置。"""
    global MODEL_ANSWER, MODEL_FAST
    prof = resolve_agent("player")
    if prof.model:
        CONFIG.answer_model = prof.model
        MODEL_ANSWER = prof.model
    if prof.fast_model:
        CONFIG.fast_model = prof.fast_model
        MODEL_FAST = prof.fast_model
    if prof.temperature is not None:
        CONFIG.answer_temperature = prof.temperature
    if prof.fast_temperature is not None:
        CONFIG.fast_temperature = prof.fast_temperature
    if prof.top_p is not None:
        CONFIG.top_p = prof.top_p


def configure_from_settings(settings: Optional[Dict] = None) -> ModelConfig:
    """从模块 settings（扁平键）更新 CONFIG；没给的键不动。"""
    s = settings or {}
    role_models: Dict[str, str] = {}
    raw_roles = s.get("role_models_json", s.get("role_models", ""))
    if isinstance(raw_roles, dict):
        role_models = {str(k): str(v) for k, v in raw_roles.items() if v}
    elif isinstance(raw_roles, str) and raw_roles.strip():
        try:
            parsed = json.loads(raw_roles)
            if isinstance(parsed, dict):
                role_models = {str(k): str(v) for k, v in parsed.items() if v}
        except Exception:
            role_models = {}
    module_models = s.get("model_overrides") or s.get("module_models") or None
    if isinstance(module_models, dict):
        module_models = {str(k): str(v) for k, v in module_models.items() if v}
    else:
        module_models = None
    agents = s.get("agents") if isinstance(s.get("agents"), dict) else None
    player_rows = s.get("player_rows") if isinstance(s.get("player_rows"), list) else None
    player_count = s.get("player_count")
    return configure(
        answer_model=s.get("answer_model") or None,
        fast_model=s.get("fast_model") or None,
        answer_temperature=s.get("answer_temperature"),
        fast_temperature=s.get("fast_temperature"),
        top_p=s.get("top_p"),
        role_models=role_models if raw_roles else None,
        module_models=module_models,
        agents=agents,
        player_rows=player_rows,
        player_count=player_count,
    )


def configure_agents(data: Optional[Dict] = None) -> ModelConfig:
    """从 model_settings.json 的整份配置应用 agent 层（启动时 + 保存设置后调）。"""
    d = data or {}
    return configure(
        agents=d.get("agents") if isinstance(d.get("agents"), dict) else None,
        player_rows=d.get("player_rows")
        if isinstance(d.get("player_rows"), list) else None,
        player_count=d.get("player_count"),
    )


def snapshot_agent_config() -> Dict:
    """当前 agent 层配置的深拷贝快照：建房时写进房间（room meta / saves），局内只读。"""
    return {
        "version": 1,
        "agents": {cat: prof.to_dict()
                   for cat, prof in CONFIG.agents.items()},
        "player_rows": [r.to_dict() for r in CONFIG.player_rows],
        "player_count": CONFIG.player_count,
        "answer_model": CONFIG.answer_model,
        "fast_model": CONFIG.fast_model,
        "answer_temperature": CONFIG.answer_temperature,
        "fast_temperature": CONFIG.fast_temperature,
        "top_p": CONFIG.top_p,
    }


def apply_agent_snapshot(snap: Optional[Dict]) -> None:
    """把房间快照应用回进程配置（启动恢复房间时调）。快照缺失时不动。"""
    if not isinstance(snap, dict) or not snap.get("agents"):
        return
    configure_agents(snap)


def resolve_agent(category: Optional[str] = None,
                  slot: Optional[int] = None) -> AgentProfile:
    """解析一行 agent 的完整配置（所有字段都已填实）。

    回落链：玩家行（slot）> 玩家默认 > 类别建议默认 > 全局默认。
    category 为 None 时按玩家默认走；slot 只在 category == "player" 时生效。
    """
    cat = category or "player"
    chain: List[AgentProfile] = []
    if cat == "player" and slot is not None:
        try:
            idx = int(slot)
        except (TypeError, ValueError):
            idx = -1
        if 0 <= idx < len(CONFIG.player_rows):
            chain.append(CONFIG.player_rows[idx])
    if CONFIG.agents.get(cat) is not None:
        chain.append(CONFIG.agents[cat])
    suggested = model_settings.DEFAULT_AGENTS.get(cat) or {}
    chain.append(AgentProfile.from_dict(suggested))
    out = AgentProfile()
    for field in ("provider", "model", "fast_model", "temperature",
                  "fast_temperature", "top_p", "max_tokens", "timeout",
                  "retries", "vl_model", "vl_temperature"):
        for prof in chain:
            v = getattr(prof, field, None)
            if v is not None and v != "":
                setattr(out, field, v)
                break
    # 最后一道回落：全局默认
    if not out.model:
        out.model = CONFIG.answer_model
    if not out.fast_model:
        out.fast_model = CONFIG.fast_model
    if out.temperature is None:
        out.temperature = CONFIG.answer_temperature
    if out.fast_temperature is None:
        out.fast_temperature = CONFIG.fast_temperature
    if out.top_p is None:
        out.top_p = CONFIG.top_p
    if out.max_tokens is None:
        out.max_tokens = 2000
    if out.timeout is None:
        out.timeout = 120.0
    if out.retries is None:
        out.retries = 1
    if not out.vl_model:
        out.vl_model = "qwen3-vl-plus"
    if out.vl_temperature is None:
        out.vl_temperature = 0.05
    return out


def model_for(purpose: str = "answer", module: Optional[str] = None,
              role: Optional[str] = None,
              category: Optional[str] = None,
              slot: Optional[int] = None) -> str:
    """选模型。优先级：角色覆盖 > 模块覆盖 > agent 类别/玩家行 > 按 purpose 的默认。
    预算超限且允许降级时，默认作答模型降级为 fast 模型（显式覆盖不降级，
    agent 行/类别配置属于显式覆盖）。"""
    if role and CONFIG.role_models.get(role):
        return CONFIG.role_models[role]
    if module and CONFIG.module_models.get(module):
        return CONFIG.module_models[module]
    if category is not None:
        prof = resolve_agent(category, slot)
        return prof.model if purpose == "answer" else prof.fast_model
    if purpose == "answer":
        if BUDGET.exceeded() and BUDGET.downgrade:
            return CONFIG.fast_model
        return CONFIG.answer_model
    return CONFIG.fast_model

# 思考链开关：实测 qwen3.x 默认带思考，单次 completion 多花 3~20 倍 token。
# 剧本杀靠 反思+校验 兜质量，不需要模型自己想一遍，默认全关。
def _flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


ANSWER_THINKING = _flag("ANSWER_THINKING")
FAST_THINKING = _flag("FAST_THINKING")

# 某些模型不认 enable_thinking 参数，400 一次后记下来不再重试
# GLM 系只认 enable_thinking=True，传 False 会 400；这类模型改走 reasoning_effort low
_REASONING_EFFORT_FLAG: set = set()
_NO_THINKING_FLAG: set = set()

# 松口时常见的"解释性改口"标记，命中即视为给了理由
REVISION_MARKERS = (
    "刚才没敢", "没说实话", "之前没说", "我承认", "我说谎", "瞒了",
    "怕你们", "不敢说", "没敢直说", "索性直说",
)

# 模型名 404 时的降级候选
MODEL_FALLBACK = {
    "MODEL_ANSWER": ["qwen3.7-plus", "qwen-plus", "qwen-plus-latest", "qwen-max"],
    "MODEL_FAST": ["qwen3.8-flash", "qwen-flash", "qwen-turbo", "qwen-turbo-latest"],
}

# key 为空时 AsyncOpenAI 会在 import 阶段直接抛 OpenAIError，挡住后面的友好提示
client = AsyncOpenAI(
    api_key=API_KEY or "sk-not-configured",
    base_url=BASE_URL,
    timeout=120.0,
    max_retries=1,
)

_SEM: Optional[asyncio.Semaphore] = None


def sem() -> asyncio.Semaphore:
    global _SEM
    if _SEM is None:
        _SEM = asyncio.Semaphore(MAX_SEM)
    return _SEM


def check_key() -> bool:
    # hsurr: 是 本地代理凭证占位符，
    # 与 sk- 开头的百炼 key 同等有效；其余格式校验不变。
    if API_KEY.startswith("hsurr:"):
        return len(API_KEY) >= 20
    if not API_KEY.startswith("sk-") or "你的" in API_KEY or len(API_KEY) < 20:
        print("❌ .env 里 BAILIAN_API_KEY 没填对（当前是占位符或长度不对）")
        return False
    return True


# ---------------- 底层：文本 / 结构化 ----------------
USAGE = {
    "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
    "by_model": {},
    "by_role": {},
    "images": {"count": 0, "by_model": {}},
}


# 每个自动对局跑在自己的 asyncio 任务里：用 contextvar 给当前房间记调用数，
# 这样多房间并发时各自的预算互不干扰（全局 USAGE 仍是全服务累计）。
_ROOM_CALLS: "contextvars.ContextVar[Optional[Dict[str, int]]]" = \
    contextvars.ContextVar("mm_room_calls", default=None)


@contextmanager
def room_usage(counter: Dict[str, int]):
    """把 counter 装进当前任务的上下文：期间所有模型调用都计入它。"""
    token = _ROOM_CALLS.set(counter)
    try:
        yield
    finally:
        _ROOM_CALLS.reset(token)


def usage_role_for(category: Optional[str] = None,
                   slot: Optional[int] = None,
                   role: Optional[str] = None) -> str:
    """本次调用记到哪个角色名下（token/费用看板的按角色拆分）。

    玩家：player:<行字母>:<角色id>，如 player:A:wolf_1（行字母对应
    设置里的玩家行 A/B/C…）；裁判/编译/管理直接用类别名；都没给
    时用 role，没有 role 就是 other。
    """
    if category == "player":
        try:
            letter = chr(ord("A") + int(slot)) if slot is not None else "?"
        except (TypeError, ValueError):
            letter = "?"
        agent = role or (f"slot{slot}" if slot is not None else "unknown")
        return f"player:{letter}:{agent}"
    if category in ("referee", "compile", "admin"):
        return category
    if role:
        return role
    return "other"


def _bump_model_slot(by_model: Dict, model: str,
                     pt: int, ct: int, tt: int) -> None:
    slot = by_model.setdefault(model, {"calls": 0, "prompt_tokens": 0,
                                       "completion_tokens": 0,
                                       "total_tokens": 0, "tokens": 0})
    slot["calls"] += 1
    slot["prompt_tokens"] += pt
    slot["completion_tokens"] += ct
    slot["total_tokens"] += tt
    slot["tokens"] = slot["total_tokens"]  # 旧字段保留：仍等于总量


def _bump_role(by_role: Dict, role: str, model: str,
               pt: int, ct: int, tt: int) -> None:
    entry = by_role.setdefault(role, {"calls": 0, "prompt_tokens": 0,
                                      "completion_tokens": 0,
                                      "total_tokens": 0, "tokens": 0,
                                      "by_model": {}})
    entry["calls"] += 1
    entry["prompt_tokens"] += pt
    entry["completion_tokens"] += ct
    entry["total_tokens"] += tt
    entry["tokens"] = entry["total_tokens"]
    _bump_model_slot(entry["by_model"], model, pt, ct, tt)


def normalize_usage(counter: Optional[Dict]) -> Dict:
    """把房间用量计数器规整成看板结构（缺字段的旧计数器也吃得下）。

    返回：calls / prompt_tokens / completion_tokens / total_tokens /
    by_model{模型: {calls, prompt_tokens, completion_tokens,
    total_tokens, tokens}} / by_role{角色: {同上 + by_model}} /
    images{count, by_model{模型: {count}}}。
    """
    counter = counter or {}
    by_model: Dict = {}
    for model, e in (counter.get("by_model") or {}).items():
        e = e or {}
        tt = int(e.get("total_tokens") or e.get("tokens") or 0)
        by_model[model] = {
            "calls": int(e.get("calls") or 0),
            "prompt_tokens": int(e.get("prompt_tokens") or 0),
            "completion_tokens": int(e.get("completion_tokens") or 0),
            "total_tokens": tt,
            "tokens": tt,
        }
    by_role: Dict = {}
    for role, e in (counter.get("by_role") or {}).items():
        e = e or {}
        tt = int(e.get("total_tokens") or e.get("tokens") or 0)
        sub: Dict = {}
        for model, se in (e.get("by_model") or {}).items():
            se = se or {}
            stt = int(se.get("total_tokens") or se.get("tokens") or 0)
            sub[model] = {
                "calls": int(se.get("calls") or 0),
                "prompt_tokens": int(se.get("prompt_tokens") or 0),
                "completion_tokens": int(se.get("completion_tokens") or 0),
                "total_tokens": stt,
                "tokens": stt,
            }
        by_role[role] = {
            "calls": int(e.get("calls") or 0),
            "prompt_tokens": int(e.get("prompt_tokens") or 0),
            "completion_tokens": int(e.get("completion_tokens") or 0),
            "total_tokens": tt,
            "tokens": tt,
            "by_model": sub,
        }
    images = counter.get("images") or {}
    img_by_model = {}
    for model, e in (images.get("by_model") or {}).items():
        img_by_model[model] = {"count": int((e or {}).get("count") or 0)}
    calls = int(counter.get("calls") or 0)
    total = int(counter.get("total_tokens") or 0)
    if not total:
        total = sum(v["total_tokens"] for v in by_model.values())
    return {
        "calls": calls,
        "prompt_tokens": int(counter.get("prompt_tokens") or 0),
        "completion_tokens": int(counter.get("completion_tokens") or 0),
        "total_tokens": total,
        "by_model": by_model,
        "by_role": by_role,
        "images": {"count": int(images.get("count") or 0),
                   "by_model": img_by_model},
    }


def merge_usage(a: Optional[Dict], b: Optional[Dict]) -> Dict:
    """两个用量相加（续跑时把上一段的用量并进来，不丢数）。"""
    na, nb = normalize_usage(a), normalize_usage(b)
    out = normalize_usage(None)
    out["calls"] = na["calls"] + nb["calls"]
    out["prompt_tokens"] = na["prompt_tokens"] + nb["prompt_tokens"]
    out["completion_tokens"] = na["completion_tokens"] + nb["completion_tokens"]
    out["total_tokens"] = na["total_tokens"] + nb["total_tokens"]
    for key in ("by_model",):
        for model in set(na[key]) | set(nb[key]):
            ea, eb = na[key].get(model) or {}, nb[key].get(model) or {}
            tt = (int(ea.get("total_tokens") or 0)
                  + int(eb.get("total_tokens") or 0))
            out[key][model] = {
                "calls": int(ea.get("calls") or 0) + int(eb.get("calls") or 0),
                "prompt_tokens": int(ea.get("prompt_tokens") or 0)
                               + int(eb.get("prompt_tokens") or 0),
                "completion_tokens": int(ea.get("completion_tokens") or 0)
                                   + int(eb.get("completion_tokens") or 0),
                "total_tokens": tt,
                "tokens": tt,
            }
    for role in set(na["by_role"]) | set(nb["by_role"]):
        ea, eb = na["by_role"].get(role) or {}, nb["by_role"].get(role) or {}
        sub = merge_usage({"by_model": ea.get("by_model") or {}},
                          {"by_model": eb.get("by_model") or {}})["by_model"]
        tt = (int(ea.get("total_tokens") or 0)
              + int(eb.get("total_tokens") or 0))
        out["by_role"][role] = {
            "calls": int(ea.get("calls") or 0) + int(eb.get("calls") or 0),
            "prompt_tokens": int(ea.get("prompt_tokens") or 0)
                           + int(eb.get("prompt_tokens") or 0),
            "completion_tokens": int(ea.get("completion_tokens") or 0)
                               + int(eb.get("completion_tokens") or 0),
            "total_tokens": tt,
            "tokens": tt,
            "by_model": sub,
        }
    ia, ib = na["images"], nb["images"]
    img: Dict = {}
    for model in set(ia["by_model"]) | set(ib["by_model"]):
        img[model] = {"count": int(ia["by_model"].get(model, {}).get("count") or 0)
                      + int(ib["by_model"].get(model, {}).get("count") or 0)}
    out["images"] = {"count": ia["count"] + ib["count"], "by_model": img}
    return out


def diff_usage(a: Optional[Dict], b: Optional[Dict]) -> Dict:
    """用量相减（a − b，分段落盘用：算出自上次落盘以来的新增量）。

    与 merge_usage 对称；计数器只增不减，每项下限 0（口径不一致
    导致负值时钳到 0，不倒扣）。"""
    na, nb = normalize_usage(a), normalize_usage(b)

    def _sub(x, y):
        return max(0, int(x or 0) - int(y or 0))

    out = normalize_usage(None)
    out["calls"] = _sub(na["calls"], nb["calls"])
    out["prompt_tokens"] = _sub(na["prompt_tokens"], nb["prompt_tokens"])
    out["completion_tokens"] = _sub(na["completion_tokens"], nb["completion_tokens"])
    out["total_tokens"] = _sub(na["total_tokens"], nb["total_tokens"])
    for model in set(na["by_model"]) | set(nb["by_model"]):
        ea, eb = na["by_model"].get(model) or {}, nb["by_model"].get(model) or {}
        tt = _sub(ea.get("total_tokens"), eb.get("total_tokens"))
        out["by_model"][model] = {
            "calls": _sub(ea.get("calls"), eb.get("calls")),
            "prompt_tokens": _sub(ea.get("prompt_tokens"), eb.get("prompt_tokens")),
            "completion_tokens": _sub(ea.get("completion_tokens"),
                                      eb.get("completion_tokens")),
            "total_tokens": tt,
            "tokens": tt,
        }
    for role in set(na["by_role"]) | set(nb["by_role"]):
        ea, eb = na["by_role"].get(role) or {}, nb["by_role"].get(role) or {}
        sub = diff_usage({"by_model": ea.get("by_model") or {}},
                         {"by_model": eb.get("by_model") or {}})["by_model"]
        tt = _sub(ea.get("total_tokens"), eb.get("total_tokens"))
        out["by_role"][role] = {
            "calls": _sub(ea.get("calls"), eb.get("calls")),
            "prompt_tokens": _sub(ea.get("prompt_tokens"), eb.get("prompt_tokens")),
            "completion_tokens": _sub(ea.get("completion_tokens"),
                                      eb.get("completion_tokens")),
            "total_tokens": tt,
            "tokens": tt,
            "by_model": sub,
        }
    ia, ib = na["images"], nb["images"]
    img: Dict = {}
    for model in set(ia["by_model"]) | set(ib["by_model"]):
        img[model] = {"count": _sub(ia["by_model"].get(model, {}).get("count"),
                                    ib["by_model"].get(model, {}).get("count"))}
    out["images"] = {"count": _sub(ia["count"], ib["count"]), "by_model": img}
    return out


def record_image(model: str, count: int = 1) -> None:
    """生图调用记数（按张，不按 token）。现在还没有运行时生图调用，
    统计口子先留好：调了就有数，没调就是 0，不编造。"""
    slot = USAGE["images"]["by_model"].setdefault(model, {"count": 0})
    slot["count"] += int(count)
    USAGE["images"]["count"] += int(count)
    room = _ROOM_CALLS.get()
    if room is not None:
        imgs = room.setdefault("images", {"count": 0, "by_model": {}})
        rslot = imgs["by_model"].setdefault(model, {"count": 0})
        rslot["count"] += int(count)
        imgs["count"] += int(count)


def _record_usage(model: str, resp, usage_role: Optional[str] = None) -> None:
    USAGE["calls"] += 1
    u = getattr(resp, "usage", None)
    if u:
        pt = getattr(u, "prompt_tokens", 0) or 0
        ct = getattr(u, "completion_tokens", 0) or 0
        tt = getattr(u, "total_tokens", None) or (pt + ct)
    else:
        pt = ct = tt = 0
    role = usage_role or "other"
    _bump_model_slot(USAGE["by_model"], model, pt, ct, tt)
    _bump_role(USAGE["by_role"], role, model, pt, ct, tt)
    USAGE["prompt_tokens"] += pt
    USAGE["completion_tokens"] += ct
    USAGE["total_tokens"] += tt
    # 房间级也按模型记：验证“不同 agent 用了不同模型”的证据就从这里来
    _room = _ROOM_CALLS.get()
    if _room is not None:
        _room["calls"] = _room.get("calls", 0) + 1
        _room["prompt_tokens"] = _room.get("prompt_tokens", 0) + pt
        _room["completion_tokens"] = _room.get("completion_tokens", 0) + ct
        _room["total_tokens"] = _room.get("total_tokens", 0) + tt
        _bump_model_slot(_room.setdefault("by_model", {}), model, pt, ct, tt)
        _bump_role(_room.setdefault("by_role", {}), role, model, pt, ct, tt)


def usage_summary() -> str:
    if not USAGE["calls"]:
        return "本局还没有调用模型"
    lines = [
        f"模型调用 {USAGE['calls']} 次 | "
        f"prompt {USAGE['prompt_tokens']} + completion {USAGE['completion_tokens']} "
        f"= {USAGE['total_tokens']} tokens"
    ]
    for model, d in USAGE["by_model"].items():
        lines.append(f"  {model}: {d['calls']} 次 / {d['tokens']} tokens")
    return "\n".join(lines)


# ---------------- 单局 token 预算 ----------------
class Budget:
    """单局 token 预算（进程级全局，与 USAGE 同理）。

    token_budget=0 表示不限。超限时作答自动降级为 fast 模型（见 model_for），
    但不停止对局——硬上限仍由 AutoPlay 的 max_calls 负责。
    """

    def __init__(self, token_budget: int = 0, downgrade: bool = True):
        self.token_budget = int(token_budget)
        self.downgrade = bool(downgrade)

    def set(self, n: int, downgrade: bool = True) -> None:
        self.token_budget = max(0, int(n))
        self.downgrade = bool(downgrade)

    def exceeded(self) -> bool:
        return self.token_budget > 0 and USAGE["total_tokens"] >= self.token_budget

    def remaining(self) -> Optional[int]:
        if self.token_budget <= 0:
            return None
        return max(0, self.token_budget - USAGE["total_tokens"])


BUDGET = Budget()


def set_token_budget(n: int, downgrade: bool = True) -> None:
    BUDGET.set(n, downgrade)


def reset_usage() -> None:
    """显式重置 USAGE 与预算（供测试用，不要自动调用）。"""
    USAGE.update({"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                  "total_tokens": 0})
    USAGE["by_model"].clear()
    USAGE["by_role"].clear()
    USAGE["images"] = {"count": 0, "by_model": {}}
    BUDGET.set(0, True)


def budget_status() -> str:
    """一行预算状态；没设预算时返回空串（调用方只在设了预算时显示）。"""
    if BUDGET.token_budget <= 0:
        return ""
    rem = BUDGET.remaining()
    return (f"token 预算 {USAGE['total_tokens']}/{BUDGET.token_budget}，"
            f"剩余 {rem}，超限降级 {'开' if BUDGET.downgrade else '关'}"
            f"{'（已超限，作答降级为 flash）' if BUDGET.exceeded() else ''}")


def build_kwargs(model: str, messages: List[Dict], temperature: float,
                 json_mode: bool, thinking: bool,
                 top_p: Optional[float] = None,
                 max_tokens: Optional[int] = None) -> Dict:
    # 百炼不保证 top_k，统一用 top_p；top_p 为 None 或 1.0 时不传（=不限制）。
    kw: Dict = {"model": model, "messages": messages, "temperature": temperature}
    if top_p is not None and top_p < 1.0:
        kw["top_p"] = top_p
    if max_tokens is not None and int(max_tokens) > 0:
        kw["max_tokens"] = int(max_tokens)
    if json_mode:
        kw["response_format"] = {"type": "json_object"}
    if not thinking:
        if model in _REASONING_EFFORT_FLAG:
            # GLM 系：enable_thinking 只允许 True，False 会 400；
            # reasoning_effort low 直接关掉隐藏推理（实测 reasoning_tokens=0）
            kw["extra_body"] = {"reasoning_effort": "low"}
        elif model not in _NO_THINKING_FLAG:
            kw["extra_body"] = {"enable_thinking": False}
    return kw


async def _chat(model: str, messages: List[Dict], temperature: float,
                json_mode: bool, thinking: bool = True,
                top_p: Optional[float] = None,
                max_tokens: Optional[int] = None,
                timeout: Optional[float] = None,
                usage_role: Optional[str] = None):
    kwargs = build_kwargs(model, messages, temperature, json_mode, thinking,
                          top_p, max_tokens)
    if timeout is not None and float(timeout) > 0:
        kwargs["timeout"] = float(timeout)
    async with sem():
        try:
            resp = await client.chat.completions.create(**kwargs)
        except BadRequestError as e:
            # 模型不认 enable_thinking：去掉该参数重试，并记住别再传
            if "extra_body" not in kwargs:
                raise
            if "enable_thinking" in str(e):
                # GLM 系：enable_thinking 只允许 True；改用 reasoning_effort low
                # 关推理（实测 reasoning_tokens=0，输出不再被隐藏推理挤占）；
                # 若该参数也不认，再退回不带 extra_body 重试
                _REASONING_EFFORT_FLAG.add(model)
                kwargs["extra_body"] = {"reasoning_effort": "low"}
                try:
                    resp = await client.chat.completions.create(**kwargs)
                except BadRequestError:
                    kwargs.pop("extra_body")
                    resp = await client.chat.completions.create(**kwargs)
            else:
                _NO_THINKING_FLAG.add(model)
                kwargs.pop("extra_body")
                resp = await client.chat.completions.create(**kwargs)
    _record_usage(model, resp, usage_role)
    return resp


def _strip_json(raw: str) -> str:
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
    i, j = raw.find("{"), raw.rfind("}")
    if i != -1 and j > i:
        raw = raw[i:j + 1]
    return raw.strip()


async def call_json(model: Optional[str], sys_prompt: str, user_text: str,
                    schema_model, retries: Optional[int] = None,
                    thinking: bool = False,
                    temperature: Optional[float] = None,
                    top_p: Optional[float] = None,
                    category: Optional[str] = None,
                    slot: Optional[int] = None,
                    role: Optional[str] = None,
                    module: Optional[str] = None,
                    max_tokens: Optional[int] = None,
                    timeout: Optional[float] = None):
    """统一结构化出口：json_object + Pydantic 校验 + 一次重试。
    没显式给的模型/温度/top_p/重试次数走 agent 配置解析
    （category/slot 没给时按快问默认：CONFIG.fast_*）。"""
    prof = resolve_agent(category, slot)
    if model is None:
        model = model_for("fast", role=role, module=module,
                        category=category, slot=slot)
    if temperature is None:
        temperature = prof.fast_temperature
    if top_p is None:
        top_p = prof.top_p
    if retries is None:
        retries = prof.retries
    if max_tokens is None:
        max_tokens = prof.max_tokens
    if timeout is None:
        timeout = prof.timeout
    urole = usage_role_for(category, slot, role)
    sys_full = sys_prompt.strip() + "\n\n严格只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释。"
    messages = [
        {"role": "system", "content": sys_full},
        {"role": "user", "content": user_text},
    ]
    last_err = None
    for _ in range(retries + 1):
        try:
            try:
                resp = await _chat(model, messages, temperature, json_mode=True,
                                   thinking=thinking, top_p=top_p,
                                   max_tokens=max_tokens, timeout=timeout,
                                   usage_role=urole)
            except BadRequestError:
                # 部分模型/版本不认 response_format，降级成纯文本 + 本地清洗
                resp = await _chat(model, messages, temperature, json_mode=False,
                                   thinking=thinking, top_p=top_p,
                                   max_tokens=max_tokens, timeout=timeout,
                                   usage_role=urole)
            content = resp.choices[0].message.content or ""
            return schema_model.model_validate_json(_strip_json(content))
        except Exception as e:
            last_err = e
            messages.append({
                "role": "user",
                "content": f"上次输出不合法（{e}）。请严格按 schema 重新输出 JSON。",
            })
    raise RuntimeError(f"结构化输出失败：{last_err}")


async def do_answer(sys_prompt: str, history: List[Dict], model: Optional[str] = None,
                    temperature: Optional[float] = None,
                    top_p: Optional[float] = None,
                    role: Optional[str] = None,
                    module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> str:
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.temperature if temperature is None else temperature
    top_p = prof.top_p if top_p is None else top_p
    messages = [{"role": "system", "content": sys_prompt}] + history
    resp = await _chat(model, messages, temperature,
                       json_mode=False, thinking=ANSWER_THINKING, top_p=top_p,
                       max_tokens=prof.max_tokens, timeout=prof.timeout,
                       usage_role=usage_role_for(category, slot, role))
    return (resp.choices[0].message.content or "").strip()


async def do_compose(sys_prompt: str, user_text: str, model: Optional[str] = None,
                     temperature: Optional[float] = None,
                     top_p: Optional[float] = None,
                     role: Optional[str] = None,
                     module: Optional[str] = None,
                category: Optional[str] = "compile",
                slot: Optional[int] = None) -> str:
    """长文本结构化：把杂乱素材整理成 YAML/大纲。温度低，只要结果（默认 0.2，保持原有行为）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.temperature if temperature is None else temperature
    top_p = prof.top_p if top_p is None else top_p
    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_text},
    ]
    resp = await _chat(model, messages, temperature,
                       json_mode=False, thinking=ANSWER_THINKING, top_p=top_p,
                       max_tokens=prof.max_tokens, timeout=prof.timeout,
                       usage_role=usage_role_for(category, slot, role))
    return (resp.choices[0].message.content or "").strip()


async def do_reflect(text: str, secret: str,
                     category: Optional[str] = None,
                     slot: Optional[int] = None,
                     role: Optional[str] = None,
                     module: Optional[str] = None) -> ReflectResult:
    sys_prompt = """你是台词反思器。判断这段台词是否直接泄露了角色秘密、破绽是否过大。
只反思一次，不要编造新秘密。
输出 JSON：{"score": 1-5, "suggestion": "...", "revised_content": "..." 或 null}"""
    return await call_json(None, sys_prompt, f"角色秘密：{secret}\n待检查台词：{text}",
                           ReflectResult, thinking=FAST_THINKING,
                           category=category, slot=slot, role=role, module=module)


async def do_validate(text: str, secret: str, public_clues: List[str], clues: Dict,
                      self_history: Optional[List[str]] = None,
                      allow_revision: bool = False,
                      known_facts: Optional[List[str]] = None,
                      category: Optional[str] = None,
                      slot: Optional[int] = None,
                      role: Optional[str] = None,
                      module: Optional[str] = None) -> JudgeResult:
    pub = [
        f"{cid} {clues[cid].get('name')}（{clues[cid].get('desc')}）"
        for cid in public_clues if cid in clues
    ]
    base = """你是剧本杀裁判。判断下面这几件事，任一条成立即 pass_check=false：
1) 是否直接泄露该角色秘密。**判得很严的是"泄密"，不是"提相关话题"**：
   只有说出秘密里的具体金额、作案手段、同谋姓名、关键时间点，才算泄露。
   谈论相关话题（钱、船、旧事、恩怨、怀疑）、含糊暗示、否认、反问、装傻，都不算泄露。
2) 是否引用了尚未公开的线索（剧透）；
3) 是否 OOC（提到剧本、AI、游戏机制、出戏）。"""

    consistency = """
4) 是否与此前发言存在【事实级】冲突——同一件事的时间、地点、在场人、做过的事不能同时成立。

第 4 条务必严格：
- 只和"此前发言"比，不要和"角色秘密"比。秘密是角色要隐瞒和否认的东西，
  角色否认它、淡化它、说"跟我没关系"，都是正常表演，绝不能据此判矛盾。
- 不算矛盾：换种说法重复同一件事、语气不同、补充细节、情绪化表达、被逼问时改口并给出理由。
- 算矛盾：两次给出互斥的时间（"修到后半夜" vs "十点就回屋睡了"）、
  互斥的地点（"整夜在工具房" vs "从书房出来"）、互斥的行为（"整夜在修椅子" vs "早早就躺下休息"）。
- 确属改口但台词里给了理由（记错了、之前没说全），算通过。
- 被当众追问到招架不住、转而承认之前没说实话（"刚才没敢说""怕你们误会"），
  属于正常松口，算通过，不要判矛盾。
- 【已摊开的事实】优先于此前的旧发言：台词与事实一致、只与旧发言冲突时，以事实为准，算通过。
- 台词否认【已摊开的事实】，属于矛盾。
- 说不清是哪两句互斥，一律判 true。

reason 只写一句结论，30 字内，不要写推理过程、不要自我辩论。"""

    sys_prompt = base + (consistency if self_history else "")
    sys_prompt += """
输出 JSON：{"pass_check": true/false, "reason": "一句话理由（30 字内）",
  "kind": "leak|spoil|ooc|contradiction|none",
  "quote_a": "此前发言里互斥的原句（仅 contradiction 时必填）",
  "quote_b": "待判定台词里互斥的原句（仅 contradiction 时必填）"}
判 contradiction 时，quote_a / quote_b 必须逐字摘自原文；摘不出来就说明不是矛盾，应判 true。"""

    hist = "\n".join(f"{i}. {t}" for i, t in enumerate(self_history or [], 1)) or "（本轮是首次发言，无历史）"
    facts = "\n".join(f"- {f}" for f in (known_facts or [])) or "（无）"
    user_text = (
        f"角色秘密：{secret}\n已公开线索：{pub or '无'}\n"
        f"该角色此前发言：\n{hist}\n"
        f"已摊开的事实（不得否认）：\n{facts}\n待判定台词：{text}"
    )
    r = await call_json(None, sys_prompt, user_text, JudgeResult,
                        thinking=FAST_THINKING, category=category, slot=slot,
                        role=role, module=module)
    if len(r.reason) > 60:
        # 关思考后模型偶尔把推理塞进 reason，截断避免污染重写提示
        r.reason = r.reason[:60].rstrip("，,。;； ") + "…"

    # 矛盾判定必须可核对：引不出两句原文，就按误判放行。
    # 单纯靠 prompt 拦不住模型拿"角色秘密"当事实基准去判矛盾。
    looks_like_contradiction = (
        r.kind == "contradiction"
        or any(k in (r.reason or "") for k in ("矛盾", "冲突", "改口", "不一致"))
    )
    if not r.pass_check and looks_like_contradiction and self_history:
        a = (r.quote_a or "").strip()
        b = (r.quote_b or "").strip()
        basis = list(self_history) + list(known_facts or [])
        a_ok = bool(a) and any(a in h for h in basis)
        b_ok = bool(b) and b in text
        if not (a_ok and b_ok):
            r.pass_check = True
            r.kind = "none"
            r.reason = "矛盾判定缺少可核对原文，按误判放行"

    # 被追问到顶不住后的松口：给了理由就放行，否则会把正常剧情推进卡死
    if not r.pass_check and r.kind == "contradiction" and allow_revision:
        if any(k in text for k in REVISION_MARKERS):
            r.pass_check = True
            r.reason = "改口已给出解释，放行"
    return r


async def do_think(sys_prompt: str, context: str,
                   category: Optional[str] = None,
                   slot: Optional[int] = None,
                   role: Optional[str] = None,
                   module: Optional[str] = None) -> ThoughtResult:
    """角色的内心推理。便宜的 fast 模型，只输出一小段。"""
    return await call_json(None, sys_prompt, context, ThoughtResult,
                           retries=1, thinking=FAST_THINKING,
                           category=category, slot=slot, role=role, module=module)


async def do_goal_review(sys_prompt: str, user_text: str,
                       category: Optional[str] = None,
                       slot: Optional[int] = None,
                       role: Optional[str] = None,
                       module: Optional[str] = None) -> GoalReview:
    """结算时批量判定每个角色的任务是否达成。"""
    return await call_json(None, sys_prompt, user_text, GoalReview,
                           retries=1, thinking=FAST_THINKING,
                           category=category, slot=slot, role=role, module=module)


async def do_vote(sys_prompt: str, user_text: str, model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> VoteDecision:
    """让角色给出投票决定与理由。这条链路只跑一次，不反思不校验。
    温度默认走 CONFIG.fast_temperature（与原来 call_json 的 0.1 一致）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, VoteDecision,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_ballot(sys_prompt: str, user_text: str, model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> BallotDecision:
    """逐个表决：对某个被提名人投赞成 / 不赞成。只跑一次，不反思不校验
    （与 do_vote 同档：answer 模型 + fast 温度）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, BallotDecision,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_night_kill(sys_prompt: str, user_text: str, model: Optional[str] = None,
                      temperature: Optional[float] = None,
                      top_p: Optional[float] = None,
                      role: Optional[str] = None,
                      module: Optional[str] = None,
                      category: Optional[str] = None,
                      slot: Optional[int] = None) -> NightKillChoice:
    """角色23杀夜里：角色23定刀口（与 do_vote 同档：answer 模型 + fast 温度，只跑一次）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, NightKillChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_night_check(sys_prompt: str, user_text: str, model: Optional[str] = None,
                         temperature: Optional[float] = None,
                         top_p: Optional[float] = None,
                         role: Optional[str] = None,
                         module: Optional[str] = None,
                         category: Optional[str] = None,
                         slot: Optional[int] = None) -> NightCheckChoice:
    """角色23杀夜里：预言家验人（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, NightCheckChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_night_witch(sys_prompt: str, user_text: str, model: Optional[str] = None,
                         temperature: Optional[float] = None,
                         top_p: Optional[float] = None,
                         role: Optional[str] = None,
                         module: Optional[str] = None,
                         category: Optional[str] = None,
                         slot: Optional[int] = None) -> NightWitchChoice:
    """角色23杀夜里：角色22用药（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, NightWitchChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_night_hunter(sys_prompt: str, user_text: str, model: Optional[str] = None,
                          temperature: Optional[float] = None,
                          top_p: Optional[float] = None,
                          role: Optional[str] = None,
                          module: Optional[str] = None,
                          category: Optional[str] = None,
                          slot: Optional[int] = None) -> NightHunterChoice:
    """角色23杀：猎人死时开枪（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, NightHunterChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_night_guard(sys_prompt: str, user_text: str, model: Optional[str] = None,
                       temperature: Optional[float] = None,
                       top_p: Optional[float] = None,
                       role: Optional[str] = None,
                       module: Optional[str] = None,
                       category: Optional[str] = None,
                       slot: Optional[int] = None) -> NightGuardChoice:
    """角色23杀夜里：守卫守护目标（与 do_night_kill 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, NightGuardChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_knight_challenge(sys_prompt: str, user_text: str, model: Optional[str] = None,
                              temperature: Optional[float] = None,
                              top_p: Optional[float] = None,
                              role: Optional[str] = None,
                              module: Optional[str] = None,
                              category: Optional[str] = None,
                              slot: Optional[int] = None) -> NightKnightChoice:
    """角色23杀白天：骑士决斗（与 do_night_kill 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, NightKnightChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_wolf_king_shot(sys_prompt: str, user_text: str, model: Optional[str] = None,
                            temperature: Optional[float] = None,
                            top_p: Optional[float] = None,
                            role: Optional[str] = None,
                            module: Optional[str] = None,
                            category: Optional[str] = None,
                            slot: Optional[int] = None) -> NightWolfKingChoice:
    """角色23杀：狼王被投票放逐时开枪（与 do_night_kill 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, NightWolfKingChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_report(sys_prompt: str, user_text: str, model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> ReportFindings:
    """结束向 DM 汇报调查结果。只跑一次，不反思不校验（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, ReportFindings,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_trust_vote(sys_prompt: str, user_text: str, model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> TrustVoteDecision:
    """东方之星号 R1 信任/怀疑票：每人一票信任票 + 一票怀疑票（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, TrustVoteDecision,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_interrogate_question(sys_prompt: str, user_text: str,
                model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> InterrogationQuestion:
    """示例剧本 B侦探逼供：侦探向凶手提一个问题（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, InterrogationQuestion,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_interrogate_answer(sys_prompt: str, user_text: str,
                model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> InterrogationAnswer:
    """示例剧本 B侦探逼供：凶手如实回答（只能用剧本里的内容，不能说谎；与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, InterrogationAnswer,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_capture_plan(sys_prompt: str, user_text: str,
                model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> CapturePlan:
    """青龙山抓疯子：每位玩家提交一个抓捕方案（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CapturePlan,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_capture_judgment(sys_prompt: str, user_text: str,
                model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> CaptureJudgment:
    """青龙山抓疯子：DM 裁决是否抓住（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CaptureJudgment,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_floor_choice(sys_prompt: str, user_text: str,
                model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> FloorChoice:
    """局骰子杀人：本轮搜证选哪张地图（楼层；与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, FloorChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_kill_attempt(sys_prompt: str, user_text: str,
                model: Optional[str] = None,
                temperature: Optional[float] = None,
                top_p: Optional[float] = None,
                role: Optional[str] = None,
                module: Optional[str] = None,
                category: Optional[str] = None,
                slot: Optional[int] = None) -> KillAttempt:
    """局骰子杀人：是否动手、目标是谁、用什么凶器（与 do_vote 同档）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, KillAttempt,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_publish_decision(sys_prompt: str, user_text: str,
                            category: Optional[str] = None,
                            slot: Optional[int] = None,
                            role: Optional[str] = None,
                            module: Optional[str] = None) -> PublishDecision:
    """持有人决定是否公开一条线索。小额结构化判断，走 fast 模型（与 do_think 同档）；
    调用方负责 fail-closed（出错默认藏着）。"""
    return await call_json(None, sys_prompt, user_text, PublishDecision,
                           retries=1, thinking=FAST_THINKING,
                           category=category, slot=slot, role=role, module=module)


async def do_whisper_choice(sys_prompt: str, user_text: str,
                          category: Optional[str] = None,
                          slot: Optional[int] = None,
                          role: Optional[str] = None,
                          module: Optional[str] = None) -> WhisperChoice:
    """私聊发言者选目标+内容：找谁私聊、私下说什么。小额结构化判断，
    走 fast 模型（与 do_publish_decision 同档）；调用方负责校验目标合法、
    内容为空时兜底（出错不阻塞私聊推进）。"""
    return await call_json(None, sys_prompt, user_text, WhisperChoice,
                           retries=1, thinking=FAST_THINKING,
                           category=category, slot=slot, role=role, module=module)


async def do_graph_extract(text: str,
                         category: Optional[str] = None,
                         slot: Optional[int] = None,
                         role: Optional[str] = None,
                         module: Optional[str] = None) -> GraphExtractResult:
    sys_prompt = """从对话中抽取实体与关系。
nodes: node_id(唯一短标识)、node_type(person/clue/place/motive)、name、desc
edges: source、target、rel_type(持有/去过/杀害/知晓/动机为)
节点 id 统一用前缀：人物 p_、线索 c_、地点 pl_、动机 m_。
只抽取对话中明确出现的，不要臆测。输出 JSON：{"nodes": [...], "edges": [...]}"""
    return await call_json(None, sys_prompt, text, GraphExtractResult,
                           thinking=FAST_THINKING, category=category, slot=slot,
                           role=role, module=module)


async def do_memory_summary(history_text: str,
                          category: Optional[str] = None,
                          slot: Optional[int] = None,
                          role: Optional[str] = None,
                          module: Optional[str] = None) -> MemorySummaryResult:
    sys_prompt = """把剧本杀公聊记录压缩成摘要，保留人证、时间线、指控、关键反驳。
不要编造没出现过的信息。输出 JSON：{"summary_text": "...", "key_points": ["...", "..."]}"""
    return await call_json(None, sys_prompt, history_text, MemorySummaryResult,
                           thinking=FAST_THINKING, category=category, slot=slot,
                           role=role, module=module)


# ---------------- 自检 ----------------
async def print_models() -> None:
    try:
        data = (await client.models.list()).data
        if not data:
            print("（/models 返回空列表，改用 ping 确认）")
        for m in data:
            print(" -", m.id)
    except Exception as e:
        print(f"⚠️ /models 不可用（{type(e).__name__}: {e}）")
        print("兼容模式不一定开放 /models，直接用 --ping 验证，或从下面挑：")
        for tag, names in MODEL_FALLBACK.items():
            print(f"  {tag}: " + " / ".join(names))


async def ping_models() -> bool:
    ok_all = True
    for tag, m in (("MODEL_ANSWER", MODEL_ANSWER), ("MODEL_FAST", MODEL_FAST)):
        try:
            r = await _chat(m, [{"role": "user", "content": "只回复 ok"}], 0.0, False)
            print(f"✅ {tag}={m} 可用 → {(r.choices[0].message.content or '').strip()[:20]}")
        except Exception as e:
            ok_all = False
            print(f"❌ {tag}={m} 失败 → {type(e).__name__}: {e}")
            print(f"   换一个试：{' / '.join(MODEL_FALLBACK[tag])}")
    return ok_all


if __name__ == "__main__":
    if "--ping" in sys.argv:
        if check_key():
            asyncio.run(ping_models())
    elif "--list-models" in sys.argv:
        if check_key():
            asyncio.run(print_models())
    else:
        print(f"MODEL_ANSWER={MODEL_ANSWER}（thinking={ANSWER_THINKING}）")
        print(f"MODEL_FAST={MODEL_FAST}（thinking={FAST_THINKING}）")
        print(f"MAX_SEM={MAX_SEM}")


# ---------- 血染钟楼结构化决策（与 do_night_kill 同档） ----------

async def do_ct_poison(sys_prompt: str, user_text: str, model: Optional[str] = None,
                       temperature: Optional[float] = None,
                       top_p: Optional[float] = None,
                       role: Optional[str] = None,
                       module: Optional[str] = None,
                       category: Optional[str] = None,
                       slot: Optional[int] = None) -> CTPoisonChoice:
    """血染钟楼夜里：毒药师下毒。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CTPoisonChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_ct_pick(sys_prompt: str, user_text: str, model: Optional[str] = None,
                     temperature: Optional[float] = None,
                     top_p: Optional[float] = None,
                     role: Optional[str] = None,
                     module: Optional[str] = None,
                     category: Optional[str] = None,
                     slot: Optional[int] = None) -> CTPickChoice:
    """血染钟楼夜里：僧侣守护 / 管家选主人 / 守鸦人选人（单选）。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CTPickChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_ct_pair(sys_prompt: str, user_text: str, model: Optional[str] = None,
                     temperature: Optional[float] = None,
                     top_p: Optional[float] = None,
                     role: Optional[str] = None,
                     module: Optional[str] = None,
                     category: Optional[str] = None,
                     slot: Optional[int] = None) -> CTPairChoice:
    """血染钟楼夜里：占卜师选两个人。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CTPairChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_ct_kill(sys_prompt: str, user_text: str, model: Optional[str] = None,
                     temperature: Optional[float] = None,
                     top_p: Optional[float] = None,
                     role: Optional[str] = None,
                     module: Optional[str] = None,
                     category: Optional[str] = None,
                     slot: Optional[int] = None) -> CTKillChoice:
    """血染钟楼夜里：角色21 Imp 杀人。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CTKillChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_ct_nominate(sys_prompt: str, user_text: str, model: Optional[str] = None,
                         temperature: Optional[float] = None,
                         top_p: Optional[float] = None,
                         role: Optional[str] = None,
                         module: Optional[str] = None,
                         category: Optional[str] = None,
                         slot: Optional[int] = None) -> CTNominateChoice:
    """血染钟楼白天：提名处决。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CTNominateChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_ct_slayer(sys_prompt: str, user_text: str, model: Optional[str] = None,
                       temperature: Optional[float] = None,
                       top_p: Optional[float] = None,
                       role: Optional[str] = None,
                       module: Optional[str] = None,
                       category: Optional[str] = None,
                       slot: Optional[int] = None) -> CTSlayerChoice:
    """血染钟楼白天：杀手公开点名。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CTSlayerChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)


async def do_ct_ghost(sys_prompt: str, user_text: str, model: Optional[str] = None,
                      temperature: Optional[float] = None,
                      top_p: Optional[float] = None,
                      role: Optional[str] = None,
                      module: Optional[str] = None,
                      category: Optional[str] = None,
                      slot: Optional[int] = None) -> CTGhostChoice:
    """血染钟楼白天：死人幽灵票。"""
    prof = resolve_agent(category, slot)
    model = model or model_for("answer", module=module, role=role,
                               category=category, slot=slot)
    temperature = prof.fast_temperature if temperature is None else temperature
    return await call_json(model, sys_prompt, user_text, CTGhostChoice,
                           retries=1, thinking=ANSWER_THINKING,
                           temperature=temperature, top_p=top_p,
                           max_tokens=prof.max_tokens, timeout=prof.timeout,
                           category=category, slot=slot, role=role, module=module)
