"""剧本分类 tag + 编译确认批量通过 回归测试（假模型，不联网）。

覆盖：upsert/get/list 的 tag 存取与过滤、suggest_tags 的 LLM 路径与
关键词规则兜底（mock _ask_json 返回 {} 时仍能打标）、YAML 编译的离线
规则打标、compile_log 的按 id / 全部 resolve 与剩余计数。

跑法：python tags_test.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_tags_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "tags.db")

sys.path.insert(0, str(Path(__file__).parent))
import manual_compiler as mc
import referee_director as rdir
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


BASE = Path(__file__).parent
db = script_db.ScriptDB(Path(os.environ["MM_SCRIPT_DB"]))

# ==================== 1. tags 存取与过滤 ====================
db.upsert_script("t1", "推理本", tags=["推理", "悬疑"])
db.upsert_script("t2", "情感本", tags=["情感"])
db.upsert_script("t3", "无标签本")
check("get_script 返回 tags",
      db.get_script("t1")["tags"] == ["推理", "悬疑"],
      db.get_script("t1"))
check("没打标的 tags 为空", db.get_script("t3")["tags"] == [])
check("list 不过滤返回全部", len(db.list_scripts()) == 3)
check("按 tag 过滤",
      [s["id"] for s in db.list_scripts(tag="推理")] == ["t1"],
      db.list_scripts(tag="推理"))
check("按 tag 过滤（情感）",
      [s["id"] for s in db.list_scripts(tag="情感")] == ["t2"])
check("不存在的 tag 返回空", db.list_scripts(tag="恐怖") == [])
check("list 返回每条都带 tags",
      all("tags" in s for s in db.list_scripts()))
# 更新 tags（update 分支）
db.upsert_script("t3", "无标签本", tags=["欢乐"])
check("upsert 更新 tags", db.get_script("t3")["tags"] == ["欢乐"])
# 老库迁移：建一个没有 tags_json 列的旧库，打开后应自动补列
old_path = Path(_TMP) / "old.db"
import sqlite3
c = sqlite3.connect(str(old_path))
c.execute("CREATE TABLE scripts (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
          " status TEXT DEFAULT 'draft', created_at REAL)")
c.execute("INSERT INTO scripts(id,name) VALUES('o1','旧库本')")
c.execute("CREATE TABLE compile_log (id INTEGER PRIMARY KEY AUTOINCREMENT,"
          " script_id TEXT NOT NULL, level TEXT DEFAULT 'info',"
          " message TEXT NOT NULL, created_at REAL)")
c.execute("INSERT INTO compile_log(script_id,level,message) "
          "VALUES('o1','confirm','旧日志')")
c.commit()
c.close()
old_db = script_db.ScriptDB(old_path)
check("老库自动补 tags_json 列",
      old_db.get_script("o1")["tags"] == [])
check("老库自动补 resolved 列",
      old_db.unresolved_confirm_count("o1") == 1)

# ==================== 2. suggest_tags ====================
async def _empty_ask(*a, **k):
    return {}


async def _llm_ask(llm_client, sys_prompt, user, model=None):
    return {"tags": ["情感", "欢乐", "词表外"]}


orig_ask = mc._ask_json
mc._ask_json = _empty_ask
check("规则兜底：凶手/密室→推理",
      asyncio.run(mc.suggest_tags("凶手在密室里行凶，这是一场推理")) == ["推理"])
check("规则兜底：情感词→情感",
      asyncio.run(mc.suggest_tags("一段关于亲情与爱情的情感故事")) == ["情感"])
check("规则兜底：多命中按词表顺序取前 3",
      asyncio.run(mc.suggest_tags("恐怖悬疑推理，阵营内鬼角色23机制还原欢乐搞笑"))
      == ["推理", "欢乐", "恐怖"])
check("规则兜底：无关键词返回空",
      asyncio.run(mc.suggest_tags("今天天气不错")) == [])
check("rule_tags 与 suggest_tags 兜底一致",
      mc.rule_tags("角色23内鬼阵营战") == ["阵营"])
mc._ask_json = _llm_ask
check("LLM 路径返回词表内 tag",
      asyncio.run(mc.suggest_tags("随便什么文本")) == ["情感", "欢乐"])
mc._ask_json = orig_ask

# ==================== 3. YAML 编译离线打标 ====================
yaml_text = """meta:
  name: 推理情感测试本
  mode: auto
  desc: 一本关于爱情与亲情的推理剧本，凶手就藏在众人之中。
  rounds: 2
characters:
  a:
    name: 阿推理
    identity: killer
    background: 推理爱好者
    secret: 他就是凶手
    alibi: 在家
    script: 你是凶手。
  b:
    name: 小情感
    identity: civilian
    background: 普通人
    secret: ""
    alibi: 在家
    script: 你是路人。
clues:
  c1:
    name: 密室血迹
    place: 书房
    desc: 血迹
    vis: public
    dm: {round: 1, to: all}
acts:
  - act_id: act1
    title: 第一幕
    unlock: {phase: read}
    text: 开场。
endings:
  catch_killer: {title: 抓到, text: 赢了}
  miss_killer: {title: 没抓到, text: 输了}
"""
ypath = Path(_TMP) / "tag_test.yaml"
ypath.write_text(yaml_text, encoding="utf-8")
ref = rdir.RefereeDirector(db, "ty1")
ref.compile_from_yaml(ypath)
tags = db.get_script("ty1")["tags"]
check("YAML 编译打上规则 tag", "推理" in tags and "情感" in tags, tags)
check("YAML 编译 tag 不超过 3 个", len(tags) <= 3, tags)

# ==================== 4. compile_log 批量通过 ====================
db.log("t1", "确认项一", "confirm")
db.log("t1", "确认项二", "confirm")
db.log("t1", "确认项三", "confirm")
db.log("t1", "只是警告", "warn")
db.log("t1", "普通信息", "info")
check("初始剩余未确认 3",
      db.unresolved_confirm_count("t1") == 3)
logs = [l for l in db.logs("t1") if l["level"] == "confirm"]
ids = [l["id"] for l in logs]
check("取到 3 条 confirm 日志", len(ids) == 3, ids)
n = db.resolve_logs("t1", log_ids=ids[:2])
check("按 id resolve 2 条", n == 2, n)
check("按 id 后剩余 1", db.unresolved_confirm_count("t1") == 1)
n = db.resolve_logs("t1", log_ids=ids[:2])
check("重复 resolve 不重复计数", n == 0, n)
n = db.resolve_logs("t1", all_confirm=True)
check("全部 resolve 剩下的 1 条", n == 1, n)
check("全部 resolve 后剩余 0",
      db.unresolved_confirm_count("t1") == 0)
# all_confirm 只处理 confirm 级：warn 不受影响
warn_ids = [l["id"] for l in db.logs("t1") if l["level"] == "warn"]
n = db.resolve_logs("t1", all_confirm=True)
check("all_confirm 不动 warn", n == 0, n)
n = db.resolve_logs("t1", log_ids=warn_ids)
check("按 id 可以处理 warn", n == 1, n)
check("空调用返回 0", db.resolve_logs("t1") == 0)
check("不存在的剧本剩余 0",
      db.unresolved_confirm_count("nope") == 0)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
