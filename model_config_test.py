"""模型配置 + token 预算回归测试（假模型，不联网）。

覆盖：build_kwargs 的 top_p（<1 传、=1 不传）、model_for 优先级
（角色 > 模块 > 默认）、_coerce float 钳制、registry 含 model 与 budget
两个模块、configure_from_settings 往返、token 预算超限降级。

跑法：python model_config_test.py
"""
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_modelcfg_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "modelcfg.db")

sys.path.insert(0, str(Path(__file__).parent))
import llm
import modules
import script_db

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


# ==================== 1. build_kwargs 的 top_p ====================
kw = llm.build_kwargs("qwen3.7-plus", [], 0.8, False, False, top_p=0.9)
check("top_p<1 会传", kw.get("top_p") == 0.9, kw)
kw = llm.build_kwargs("qwen3.7-plus", [], 0.8, False, False, top_p=1.0)
check("top_p=1 不传", "top_p" not in kw, kw)
kw = llm.build_kwargs("qwen3.7-plus", [], 0.8, False, False, top_p=None)
check("top_p=None 不传", "top_p" not in kw, kw)
kw = llm.build_kwargs("qwen3.7-plus", [], 0.8, False, False)
check("默认不传 top_p", "top_p" not in kw, kw)

# ==================== 2. model_for 优先级 ====================
llm.reset_usage()
llm.configure(answer_model="qwen3.7-plus", fast_model="qwen3.8-flash",
              answer_temperature=0.8, fast_temperature=0.1, top_p=1.0,
              role_models={"killer": "qwen-max"},
              module_models={"chat": "qwen-plus"})
check("默认作答模型", llm.model_for("answer") == "qwen3.7-plus")
check("默认快问模型", llm.model_for("fast") == "qwen3.8-flash")
check("非 answer purpose 走 fast",
      llm.model_for("reflect") == "qwen3.8-flash")
check("模块覆盖生效",
      llm.model_for("answer", module="chat") == "qwen-plus")
check("角色覆盖优先于模块",
      llm.model_for("answer", module="chat", role="killer") == "qwen-max")
check("角色覆盖生效",
      llm.model_for("answer", role="killer") == "qwen-max")
check("未知角色不覆盖",
      llm.model_for("answer", role="nobody") == "qwen3.7-plus")

# ==================== 3. _coerce float 钳制 ====================
spec = {"key": "answer_temperature", "type": "float", "default": 0.8,
        "min": 0, "max": 2}
check("float 正常值", modules._coerce(spec, 1.25) == 1.25)
check("float 字符串转", modules._coerce(spec, "1.5") == 1.5)
check("float 超上限钳到 max", modules._coerce(spec, 9.9) == 2)
check("float 负数钳到 min", modules._coerce(spec, -1) == 0)
check("float 非法回退默认", modules._coerce(spec, "abc") == 0.8)

# ==================== 4. registry 含 model 与 budget ====================
reg = modules.registry()
ids = [m["id"] for m in reg]
check("registry 含 model 模块", "model" in ids, ids)
check("registry 含 budget 模块", "budget" in ids, ids)
d = modules.defaults()
check("默认作答温度 0.8", d.get("answer_temperature") == 0.8, d)
check("默认快问温度 0.1", d.get("fast_temperature") == 0.1, d)
check("默认 top_p 1.0", d.get("top_p") == 1.0, d)
check("默认 token 预算 0（不限）", d.get("token_budget") == 0, d)
check("默认超限降级开", d.get("downgrade_on_exceed") is True, d)
check("默认 role_models 为空串", d.get("role_models") == "", d)

# model 模块参数经 save 钳制 + 落库
db = script_db.ScriptDB(Path(os.environ["MM_SCRIPT_DB"]))
db.upsert_script("m1", "测试本")
modules.save(db, "m1", "model", params={"answer_temperature": 9.9, "top_p": 0.7})
mods = modules.resolve(db, "m1")
check("温度保存时钳制", mods["model"]["params"]["answer_temperature"] == 2,
      mods["model"]["params"])
check("top_p 保存小数", mods["model"]["params"]["top_p"] == 0.7,
      mods["model"]["params"])
modules.save(db, "m1", "model", params={"answer_model": "不存在的模型"})
check("非法模型回退默认",
      modules.resolve(db, "m1")["model"]["params"]["answer_model"] == "qwen3.7-plus")
modules.save(db, "m1", "budget", params={"token_budget": 5000})
check("预算保存生效",
      modules.settings(db, "m1")["token_budget"] == 5000)

# 每模块模型：save(model=...) 落库，settings() 透出 model_overrides
modules.save(db, "m1", "chat", model="qwen-plus")
check("模块模型落库",
      modules.resolve(db, "m1")["chat"]["model"] == "qwen-plus")
check("settings 透出 model_overrides",
      modules.settings(db, "m1")["model_overrides"] == {"chat": "qwen-plus"},
      modules.settings(db, "m1")["model_overrides"])
modules.save(db, "m1", "chat", params={"chat_rounds": 3})
check("不传 model 时保留已配模型",
      modules.resolve(db, "m1")["chat"]["model"] == "qwen-plus")
modules.save(db, "m1", "chat", model="")
check("传空串清除模块模型",
      modules.resolve(db, "m1")["chat"]["model"] is None)

# ==================== 5. configure_from_settings 往返 ====================
llm.configure_from_settings({
    "answer_model": "qwen-max", "fast_model": "qwen-turbo",
    "answer_temperature": 0.5, "fast_temperature": 0.2, "top_p": 0.9,
    "role_models_json": '{"killer": "qwen-max"}',
    "model_overrides": {"chat": "qwen-plus"},
})
check("configure_from_settings 改作答模型",
      llm.CONFIG.answer_model == "qwen-max")
check("configure_from_settings 改快问模型",
      llm.CONFIG.fast_model == "qwen-turbo")
check("configure_from_settings 改温度",
      llm.CONFIG.answer_temperature == 0.5
      and llm.CONFIG.fast_temperature == 0.2)
check("configure_from_settings 改 top_p", llm.CONFIG.top_p == 0.9)
check("configure_from_settings 读 role_models_json",
      llm.CONFIG.role_models == {"killer": "qwen-max"})
check("configure_from_settings 读 model_overrides",
      llm.CONFIG.module_models == {"chat": "qwen-plus"})
check("往返后 model_for 走新配置",
      llm.model_for("answer") == "qwen-max"
      and llm.model_for("answer", role="killer") == "qwen-max")
# role_models 用扁平 str 键也能读
llm.configure_from_settings({"role_models": '{"a": "qwen-plus"}'})
check("configure_from_settings 读 role_models 扁平键",
      llm.CONFIG.role_models == {"a": "qwen-plus"})
# 非法 JSON 不炸，角色覆盖清空
llm.configure_from_settings({"role_models": "{不是 json"})
check("非法 role_models JSON 不炸", llm.CONFIG.role_models == {})
# 空 settings 不动配置
llm.configure_from_settings({})
check("空 settings 不动配置", llm.CONFIG.answer_model == "qwen-max")

# ==================== 6. token 预算与超限降级 ====================
llm.configure(answer_model="qwen3.7-plus", fast_model="qwen3.8-flash",
              role_models={}, module_models={})
llm.reset_usage()
check("没设预算不超限", llm.BUDGET.exceeded() is False)
check("没设预算 remaining 为 None", llm.BUDGET.remaining() is None)
check("没设预算 budget_status 为空", llm.budget_status() == "")
llm.set_token_budget(100, downgrade=True)
check("未消耗时不超限", llm.BUDGET.exceeded() is False)
check("remaining 正确", llm.BUDGET.remaining() == 100)
# 直接改 USAGE 模拟消耗
llm.USAGE["total_tokens"] = 60
check("消耗 60 后 remaining 40", llm.BUDGET.remaining() == 40)
check("消耗 60 未超限", llm.BUDGET.exceeded() is False)
check("未超限作答仍用 answer 模型",
      llm.model_for("answer") == "qwen3.7-plus")
llm.USAGE["total_tokens"] = 100
check("消耗到预算即超限", llm.BUDGET.exceeded() is True)
check("超限 remaining 为 0", llm.BUDGET.remaining() == 0)
check("超限作答降级为 fast 模型",
      llm.model_for("answer") == "qwen3.8-flash")
check("超限不影响快问模型",
      llm.model_for("fast") == "qwen3.8-flash")
check("budget_status 有内容", "100" in llm.budget_status()
      and "降级" in llm.budget_status(), llm.budget_status())
# 降级关掉就不降
llm.set_token_budget(100, downgrade=False)
check("downgrade 关时超限不降级",
      llm.model_for("answer") == "qwen3.7-plus")
# reset_usage 清零
llm.reset_usage()
check("reset_usage 清 USAGE", llm.USAGE["total_tokens"] == 0
      and llm.USAGE["calls"] == 0)
check("reset_usage 清预算", llm.BUDGET.token_budget == 0)
check("reset 后作答恢复", llm.model_for("answer") == "qwen3.7-plus")

# 恢复默认配置，避免影响同进程后续测试
llm.configure(answer_model="qwen3.7-plus", fast_model="qwen3.8-flash",
              answer_temperature=0.8, fast_temperature=0.1, top_p=1.0,
              role_models={}, module_models={})

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
