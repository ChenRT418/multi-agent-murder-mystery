"""裁判编排层回归测试（纯本地：SQLite 临时库 + 假模型，不联网）。"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_dir_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "test.db")
os.environ["MM_MEDIA_DIR"] = os.path.join(_TMP, "media")

sys.path.insert(0, str(Path(__file__).parent))
import script_db
import referee_director as rdir
import role_script_ocr as rso
import memory_store
import media_store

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
ref = rdir.RefereeDirector(db, "s1", room_id="r1")

# ---------- 编译 ----------
st = ref.compile_from_yaml(BASE / "剧本1.yaml")
check("编译出步骤", st["steps"] > 0, st)
check("编译出线索", st["clues"] == 26, st["clues"])
check("编译出角色剧本", st["role_scripts"] == 5, st["role_scripts"])
check("编译出角色身份", st["characters"] == 5, st["characters"])
check("初始状态draft", st["script"]["status"] == "draft")

# 幂等：重复编译不应累加步骤/线索
st2 = ref.compile_from_yaml(BASE / "剧本1.yaml")
check("重复编译步骤不累加", st2["steps"] == st["steps"], (st["steps"], st2["steps"]))
check("重复编译线索不累加", st2["clues"] == st["clues"], (st["clues"], st2["clues"]))

# ---------- 未确认不能发放 ----------
r = ref.command_grant("hikari", 1)
check("未确认拒绝发放", not r["ok"] and "未确认" in r["reason"], r)

# ---------- 人工确认 ----------
check("confirm成功", ref.confirm())
check("确认后脚本confirmed", db.get_script("s1")["status"] == "confirmed")
check("确认后角色剧本confirmed",
      db.role_script("s1", "hikari", 1)["status"] == "confirmed")

# ---------- 发放与审计 ----------
g = ref.command_grant("hikari", 1)
check("确认后可发放", g["ok"], g)
check("审计有记录", len(ref.grants()) == 1)
check("重复发放仍记录", ref.command_grant("hikari", 1)["ok"])

# ---------- 权限：DM 只读 ----------
dm = ref.dm_view()
check("DM读已发放轮", bool(dm.role_script("hikari", 1)))
check("DM读未发放轮=None", dm.role_script("hikari", 2) is None)
check("DM能读线索", len(dm.clues()) == 26)
try:
    dm.script_info = lambda: None
    check("DM写被拦截", False, "未拦截")
except rdir.PermissionError_:
    check("DM写被拦截", True)

# ---------- 权限：玩家只见自己已发放 ----------
pv = ref.player_view("hikari")
check("玩家读自己已发放", bool(pv.my_script(1)))
check("玩家读自己未发放=None", pv.my_script(2) is None)
check("玩家不能读别人", ref.player_view("kinta").my_script(1) is None)
try:
    pv.role_id = "kinta"
    check("玩家改身份被拦截", False, "未拦截")
except rdir.PermissionError_:
    check("玩家改身份被拦截", True)

# ---------- OCR 切轮 ----------
md = """第一轮
你是毕月，环卫工。
## 任务
找出凶手。
第二轮
你怀疑陈炎浩。
任务：确认他的伤
"""
blocks = rso.parse_rounds(md)
check("OCR切出2轮", len(blocks) == 2, blocks)
check("轮1任务正确", "找出凶手" in blocks[0]["tasks_md"], blocks[0])
check("轮2任务正确", "确认他的伤" in blocks[1]["tasks_md"], blocks[1])
check("无标记退回指定轮",
      rso.parse_rounds("单段剧情\n任务：A", default_round=3)[0]["round"] == 3)

# ---------- OCR 入库 + 发放 ----------
res = rso.store_role_scripts(db, "s1", "kinta", md)
check("OCR入库2轮", res["ok"] and res["count"] == 2, res)
db.confirm_role_scripts("s1", "kinta")
check("kinta第2轮可发放", ref.command_grant("kinta", 2)["ok"])
dm2 = ref.dm_view()
check("DM读kinta第2轮", bool(dm2.role_script("kinta", 2)))

# ---------- WorldState 按轮注入 ----------
ws = memory_store.WorldState()
ws.load_yaml_script(BASE / "剧本1.yaml")
check("无发放回退整段", len(ws.role_script_text("hikari")) > 0)
ws.grant_role_script("hikari", 1, "第一轮内容", "任务X")
t1 = ws.role_script_text("hikari")
check("发放后只含已发放轮", "第 1 轮剧本" in t1 and "第一轮内容" in t1)
check("未发放轮不出现", "第 2 轮剧本" not in t1)
ws.grant_role_script("hikari", 2, "第二轮内容", "")
check("发放2轮后都出现", "第 2 轮剧本" in ws.role_script_text("hikari"))
ws2 = memory_store.WorldState.from_dict(json.loads(json.dumps(ws.to_dict())))
check("存档往返保留发放", ws2.granted_rounds_of("hikari") == [1, 2])

# ---------- 执行编排步骤 ----------
class FakeGame:
    def __init__(self):
        self.ws = ws
        self.log = []
        self.dm = type("D", (), {"announce_clue": lambda s, c: f"线索{c}",
                                 "hand_clue": lambda s, c, w: f"递{c}"})()
    def out(self, text, kind="info", **data):
        self.log.append((kind, text))
    def agent(self, cid):
        return None


async def run_steps():
    g = FakeGame()
    ref2 = rdir.RefereeDirector(db, "s1", room_id="r2", game=g)
    return await ref2.run_phase(1, "read"), g


res_phase, g = asyncio.run(run_steps())
check("执行阶段有步骤", len(res_phase["executed"]) > 0, res_phase)
check("阶段产出DM消息", any(k == "dm" for k, _ in g.log), g.log[:3])

print(f"\n{ok}/{total} passed")
raise SystemExit(0 if ok == total else 1)