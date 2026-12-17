"""厂家注册表：模型供应商的接入定义 + 服务端拉取模型列表 / 试调用。

设计约束：
- key 只从服务端环境变量读（key_env），绝不经浏览器、绝不落盘、绝不记日志。
  厂家记录里只存名字、base_url、key_env 名，不存 key 本身。
- 所有对外请求都在服务端发起（浏览器直连会被跨域挡住，key 也会泄露）。
- 拉取失败不致命：前端留手动输入模型名 + 常用模型快捷添加。
- 百炼 DashScope 走 OpenAI 兼容模式；其它厂家同样走 OpenAI 兼容协议
  （GET /v1/models、POST /v1/chat/completions）。不兼容的厂家要单独写适配器。

实测记录（2026-11-23）：用新鲜 surrogate key 调 DashScope 兼容模式
GET /v1/models 返回 191 个模型（含 qwen3.7-plus / qwen3.8-flash /
qwen-plus / qwen-max / qwen-flash / qwen3-vl-plus / deepseek-v4.1-flash /
glm-5.3）；旧的 .env key 会 401，拉取失败时按下面的错误提示处理。
"""
import os
import re
import time
from typing import Dict, List, Optional

from openai import AsyncOpenAI

# 内置厂家：id -> 定义。key_env 是服务端环境变量名，运行时的 key 从那里读。
BUILTIN_PROVIDERS: Dict[str, Dict] = {
    "dashscope": {
        "id": "dashscope",
        "name": "百炼 DashScope",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "key_env": "BAILIAN_API_KEY",
        "builtin": True,
        "note": "OpenAI 兼容模式；key 走服务端环境变量",
    },
}

# 常用模型快捷添加（百炼实测在列表里的模型；不在列表里时走手动输入）。
# 只列实测开通可用的模型（2026-11-23 实测：ZHIPU/* 命名空间与 cmaas-glm-5.3
# 在该百炼账号上未开通，调会 400/403；用户仍可手动输入其它模型名）。
COMMON_MODELS: List[str] = [
    "glm-5.3", "glm-5.3-prime", "glm-5.2", "glm-5.1",
    "qwen3.7-plus", "qwen3.8-flash", "qwen-plus", "qwen-max", "qwen-flash",
    "qwen3-vl-plus", "qwen3.7-flash", "qwen3.7-max",
    "deepseek-v4.1-flash",
]

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_URL_RE = re.compile(r"^https://[A-Za-z0-9.\-:/]+$")


class ProviderError(Exception):
    """厂家调用失败：key 缺失、拉取失败、试调用失败都用这个往上抛。"""


def key_configured(provider: Dict) -> bool:
    """该厂家在服务端有没有配 key（只判断有无，不读值、不打印值）。"""
    return bool(os.environ.get(provider.get("key_env") or "", ""))


def get_key(provider: Dict) -> str:
    """读 key；没配就报清楚错（告诉用户去服务端 .env 配哪个变量）。"""
    key = os.environ.get(provider.get("key_env") or "", "")
    if not key:
        raise ProviderError(
            f"厂家 {provider.get('name') or provider.get('id')} 未配置 key："
            f"请在服务端 .env 里设置 {provider.get('key_env') or '对应的环境变量'}，"
            "然后重启服务（key 不会保存在设置文件里）")
    return key


def make_client(provider: Dict, api_key: Optional[str] = None) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=api_key if api_key is not None else get_key(provider),
        base_url=provider["base_url"],
        timeout=60.0,
        max_retries=0,
    )


async def fetch_models(provider: Dict, client_factory=None) -> List[str]:
    """服务端实时拉取该厂家的模型列表。失败抛 ProviderError（带原因）。"""
    try:
        client = (client_factory(provider) if client_factory
                  else make_client(provider))
        data = (await client.models.list()).data
        ids = sorted({str(m.id) for m in (data or []) if getattr(m, "id", None)})
        if not ids:
            raise ProviderError(
                f"厂家 {provider.get('name')} 的 /v1/models 返回空列表，"
                "请用手动输入模型名")
        return ids
    except ProviderError:
        raise
    except Exception as e:
        raise ProviderError(
            f"拉取 {provider.get('name')} 模型列表失败：{type(e).__name__}: {e}。"
            "可能原因：key 不对/过期、该厂家没开 /v1/models、网络不通。"
            "可以改用手动输入模型名") from e


async def test_model(provider: Dict, model: str,
                     client_factory=None) -> Dict:
    """用选定模型做一次真实小调用验证。返回 {ok, reply, latency_ms}；
    失败抛 ProviderError。"""
    if not model or not str(model).strip():
        raise ProviderError("模型名为空，先选一个模型")
    t0 = time.monotonic()
    try:
        client = (client_factory(provider) if client_factory
                  else make_client(provider))
        resp = await client.chat.completions.create(
            model=str(model).strip(),
            messages=[{"role": "user", "content": "只回复两个字：正常"}],
            temperature=0, max_tokens=16, timeout=60,
        )
        reply = ((resp.choices[0].message.content or "").strip()
                 if resp.choices else "")
        return {"ok": True, "reply": reply,
                "latency_ms": int((time.monotonic() - t0) * 1000)}
    except ProviderError:
        raise
    except Exception as e:
        raise ProviderError(
            f"模型 {model} 试调用失败：{type(e).__name__}: {e}。"
            "可能原因：模型名不在该厂家列表里、key 权限不足") from e


def validate_provider(data: Dict) -> Dict:
    """校验一个自定义厂家记录；返回清洗后的记录，非法抛 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError("厂家记录必须是对象")
    name = str(data.get("name") or "").strip()
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    key_env = str(data.get("key_env") or "").strip()
    if not name or len(name) > 40:
        raise ValueError("厂家名不能为空且不超过 40 字")
    if not _URL_RE.match(base_url):
        raise ValueError("base_url 必须是 https:// 开头的地址")
    if not _ENV_NAME_RE.match(key_env):
        raise ValueError("key_env 必须是环境变量名（大写字母/数字/下划线，如 DEEPSEEK_API_KEY）")
    pid = str(data.get("id") or "").strip()
    if not pid:
        pid = re.sub(r"[^a-z0-9]+", "-",
                     name.lower().replace(" ", "-")).strip("-") or "custom"
    return {"id": pid, "name": name, "base_url": base_url,
            "key_env": key_env, "builtin": False}
