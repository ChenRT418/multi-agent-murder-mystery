"""模型设置 + 厂家拉取 + 快照回归测试（假客户端，不联网）。

覆盖：
- 默认配置是 GLM（glm-5.3 / glm-5.3-prime），VL 仍为 qwen3-vl-plus
  （百炼上没有 GLM 视觉模型，2026-11-23 实测）
- 参数范围校验：temperature 0-2、top_p (0,1]，超范围拒绝保存
- resolve 优先级：玩家行 > 玩家默认 > 类别建议默认 > 全局默认
- 房间快照只读：改快照不影响进程配置；apply 可恢复
- 厂家拉取/试调用：假客户端解析；save/load 落盘往返

跑法：python model_settings_test.py
"""
import asyncio
import copy
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_modelset_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "modelset.db")

sys.path.insert(0, str(Path(__file__).parent))
import llm
import model_settings
import providers

# 落盘测试写临时文件，不碰真正的 model_settings.json
model_settings.SETTINGS_PATH = Path(_TMP) / "model_settings.json"

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


def base_settings():
    return copy.deepcopy(model_settings.default_settings())


# ==================== 1. 默认配置是 GLM ====================
d = model_settings.default_settings()
check("默认裁判模型 glm-5.3", d["agents"]["referee"]["model"] == "glm-5.3")
check("默认玩家模型 glm-5.3", d["agents"]["player"]["model"] == "glm-5.3")
check("默认编译模型 glm-5.3", d["agents"]["compile"]["model"] == "glm-5.3")
check("默认快问模型 glm-5.3-prime",
      d["agents"]["referee"]["fast_model"] == "glm-5.3-prime"
      and d["agents"]["player"]["fast_model"] == "glm-5.3-prime"
      and d["agents"]["admin"]["model"] == "glm-5.3-prime")
check("默认 VL 仍是 qwen3-vl-plus（百炼无 GLM 视觉模型）",
      d["agents"]["compile"]["vl_model"] == "qwen3-vl-plus")
check("默认配置校验通过", model_settings.validate_settings(d)[0] is not None)
check("常用模型列表 GLM 在前",
      providers.COMMON_MODELS[:2] == ["glm-5.3", "glm-5.3-prime"])

# ==================== 2. 参数范围校验 ====================
bad = base_settings()
bad["agents"]["referee"]["temperature"] = 2.5
cleaned, errors = model_settings.validate_settings(bad)
check("temperature 2.5 被拒绝", cleaned is None and any("temperature" in e for e in errors), errors)

bad = base_settings()
bad["agents"]["player"]["top_p"] = 1.5
cleaned, errors = model_settings.validate_settings(bad)
check("top_p 1.5 被拒绝", cleaned is None and any("top_p" in e for e in errors), errors)

bad = base_settings()
bad["agents"]["player"]["top_p"] = 0
cleaned, errors = model_settings.validate_settings(bad)
check("top_p 0 被拒绝", cleaned is None and any("top_p" in e for e in errors), errors)

bad = base_settings()
bad["agents"]["compile"]["max_tokens"] = 0
cleaned, errors = model_settings.validate_settings(bad)
check("max_tokens 0 被拒绝", cleaned is None and any("max_tokens" in e for e in errors), errors)

bad = base_settings()
bad["agents"]["admin"]["timeout"] = 601
cleaned, errors = model_settings.validate_settings(bad)
check("timeout 601 被拒绝", cleaned is None and any("timeout" in e for e in errors), errors)

bad = base_settings()
bad["player_count"] = 0
cleaned, errors = model_settings.validate_settings(bad)
check("玩家个数 0 被拒绝", cleaned is None, errors)

bad = base_settings()
bad["agents"]["referee"]["provider"] = "no-such-provider"
cleaned, errors = model_settings.validate_settings(bad)
check("不存在的厂家被拒绝", cleaned is None and any("厂家" in e for e in errors), errors)

good = base_settings()
good["agents"]["referee"]["temperature"] = 0.2
good["agents"]["player"]["top_p"] = 0.95
cleaned, errors = model_settings.validate_settings(good)
check("边界内合法配置通过", cleaned is not None and not errors, errors)
check("合法配置 temperature 保留 0.2",
      cleaned is not None and cleaned["agents"]["referee"]["temperature"] == 0.2)

# ==================== 3. resolve 优先级 ====================
s = base_settings()
s["agents"]["player"]["model"] = "glm-5.3"
s["agents"]["player"]["temperature"] = 0.8
s["player_rows"][0]["model"] = "glm-5.2"
s["player_rows"][0]["temperature"] = 0.9
s["player_rows"][1]["model"] = ""  # 空行 -> 回落玩家默认
s["agents"]["referee"]["model"] = "glm-5.3-prime"
llm.configure_agents(s)
check("玩家行 0 优先于玩家默认",
      llm.resolve_agent("player", 0).model == "glm-5.2")
check("玩家行 0 温度取行里 0.9",
      llm.resolve_agent("player", 0).temperature == 0.9)
check("玩家行 1 为空回落玩家默认",
      llm.resolve_agent("player", 1).model == "glm-5.3")
check("超出玩家行数回落玩家默认",
      llm.resolve_agent("player", 99).model == "glm-5.3")
check("裁判行取裁判模型",
      llm.resolve_agent("referee").model == "glm-5.3-prime")
check("编译 VL 模型取编译行",
      llm.resolve_agent("compile").vl_model == "qwen3-vl-plus")
check("model_for 玩家类别走玩家默认",
      llm.model_for("answer", category="player") == "glm-5.3")

# ==================== 4. 房间快照只读 ====================
snap = llm.snapshot_agent_config()
check("快照里玩家行 0 是 glm-5.2",
      snap["player_rows"][0]["model"] == "glm-5.2")
# 改快照的拷贝，不动快照本身：进程配置不受影响
tampered = copy.deepcopy(snap)
tampered["agents"]["player"]["model"] = "被篡改的模型"
tampered["player_rows"][0]["model"] = "被篡改的模型"
check("改快照拷贝不影响进程配置",
      llm.resolve_agent("player").model == "glm-5.3"
      and llm.resolve_agent("player", 0).model == "glm-5.2")
check("快照本身未被改",
      snap["agents"]["player"]["model"] == "glm-5.3"
      and snap["player_rows"][0]["model"] == "glm-5.2")
# 换一份配置，再用快照恢复
s2 = base_settings()
s2["agents"]["player"]["model"] = "glm-5.1"
s2["player_rows"][0]["model"] = "glm-5.1"
llm.configure_agents(s2)
check("换配置后玩家模型变了",
      llm.resolve_agent("player").model == "glm-5.1")
llm.apply_agent_snapshot(snap)
check("apply 快照恢复后玩家模型回来",
      llm.resolve_agent("player").model == "glm-5.3"
      and llm.resolve_agent("player", 0).model == "glm-5.2")
llm.apply_agent_snapshot(None)
check("apply 空快照不动配置",
      llm.resolve_agent("player").model == "glm-5.3")

# ==================== 5. 厂家拉取/试调用（假客户端） ====================
class _FakeModels:
    def __init__(self, ids):
        self.data = [type("M", (), {"id": i})() for i in ids]


class _FakeClient:
    def __init__(self, ids, reply="正常"):
        self._ids = ids
        self._reply = reply

    @property
    def models(self):
        client = self

        class _M:
            async def list(self):
                return _FakeModels(client._ids)
        return _M()

    @property
    def chat(self):
        client = self

        class _C:
            class _Completions:
                async def create(self, **kwargs):
                    msg = type("Msg", (), {"content": client._reply})()
                    choice = type("Ch", (), {"message": msg})()
                    return type("Resp", (), {"choices": [choice]})()
            completions = _Completions()
        return _C()


async def _fake_checks():
    got = await providers.fetch_models(
        providers.BUILTIN_PROVIDERS["dashscope"],
        client_factory=lambda p: _FakeClient(["glm-5.3", "glm-5.2", "glm-5.3-prime"]))
    check("假客户端拉取列表去重排序",
          got == ["glm-5.2", "glm-5.3", "glm-5.3-prime"], got)
    r = await providers.test_model(
        providers.BUILTIN_PROVIDERS["dashscope"], "glm-5.3",
        client_factory=lambda p: _FakeClient([], reply="正常"))
    check("假客户端试调用 ok", r.get("ok") is True and r.get("reply") == "正常", r)
    try:
        await providers.fetch_models(
            providers.BUILTIN_PROVIDERS["dashscope"],
            client_factory=lambda p: _FakeClient([]))
        check("空列表拉取应抛错", False)
    except providers.ProviderError:
        check("空列表拉取应抛错", True)
    try:
        providers.validate_provider({"name": "", "base_url": "http://x",
                                     "key_env": "K"})
        check("空厂家名应拒绝", False)
    except ValueError:
        check("空厂家名应拒绝", True)
    try:
        providers.validate_provider({"name": "X", "base_url": "http://x",
                                     "key_env": "K"})
        check("非 https base_url 应拒绝", False)
    except ValueError:
        check("非 https base_url 应拒绝", True)
    rec = providers.validate_provider(
        {"name": "DeepSeek", "base_url": "https://api.deepseek.com/v1",
         "key_env": "DEEPSEEK_API_KEY"})
    check("合法自定义厂家通过", rec["id"] == "deepseek" and rec["builtin"] is False, rec)


asyncio.run(_fake_checks())

# ==================== 6. save/load 落盘往返 ====================
saved = model_settings.save_settings(base_settings())
check("save_settings 返回清洗后配置",
      saved["agents"]["referee"]["model"] == "glm-5.3")
loaded = model_settings.load_settings()
check("load_settings 读回一致",
      loaded["agents"]["referee"]["model"] == "glm-5.3"
      and len(loaded["player_rows"]) == 5)
try:
    model_settings.save_settings({"agents": {"referee": {"temperature": 9}}})
    check("非法配置 save 应抛错", False)
except ValueError:
    check("非法配置 save 应抛错", True)
check("非法 save 后磁盘仍是旧配置",
      model_settings.load_settings()["agents"]["referee"]["model"] == "glm-5.3")

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
