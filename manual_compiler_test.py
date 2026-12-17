"""手册编译器回归测试（假模型，不联网）。"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_mc_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "mc.db")

sys.path.insert(0, str(Path(__file__).parent))
import script_db
import manual_compiler as mc

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


# ---------------- 假 LLM ----------------
FLOW_REPLY = {
    "name": "测试手册本",
    "rounds": 4,
    "player_count": 8,
    "killer_count": 2,
    "steps": [
        {"round": 1, "phase": "read", "action_type": "speak",
         "payload": {"text": "欢迎来到爱幼妇产医院。"}},
        {"round": 1, "phase": "search", "action_type": "show_asset",
         "payload": {"name": "法荣寺地图", "type": "map"}},
        {"round": 2, "phase": "search", "action_type": "public_task",
         "payload": {"text": "找出变态淫魔"}},
        {"round": 4, "phase": "vote", "action_type": "vote", "payload": {}},
    ],
    "assets": [{"type": "audio", "round": 1, "name": "找到你了", "trigger": "phase_start"}],
    "vote_rounds": [4],
    "notes": ["第3阶段「若玩家盘出X则展示Y」需人工确认"],
}

ROLE_REPLY = {
    "characters": [
        {"id": "biyue", "name": "毕月", "identity": "civilian",
         "secret": "她是陈小倩", "script": "你是毕月，环卫工人，今晚回到医院。"},
        {"id": "chenyehao", "name": "陈炎浩", "identity": "killer",
         "secret": "他杀了王晶", "script": "你是陈炎浩，交通局职员，手上有伤。"},
    ]
}


class _Msg:
    def __init__(self, c):
        self.content = c


class _Choice:
    def __init__(self, c):
        self.message = _Msg(c)


class _Resp:
    def __init__(self, c):
        self.choices = [_Choice(c)]


class _Completions:
    async def create(self, **kw):
        sys_prompt = kw["messages"][0]["content"]
        if "角色清单" in sys_prompt:
            return _Resp(json.dumps(ROLE_REPLY, ensure_ascii=False))
        return _Resp(json.dumps(FLOW_REPLY, ensure_ascii=False))


class FakeClient:
    def __init__(self):
        self.chat = type("C", (), {"completions": _Completions()})()


MANUAL = """爱幼妇产医院组织者手册
本场游戏参与人数为 8 人，共 4 个批次。

第一批次
1、你来到寺庙后院，工人对你露出诡异的笑。
2、你来到二层平台，发现一滩蓝紫色液体。
第二批次
11、红蚂蚁围聚在液体周围。

角色：毕月（女，环卫工人）、陈炎浩（男，交通局职员）。
"""

db = script_db.ScriptDB(Path(os.environ["MM_SCRIPT_DB"]))
res = asyncio.run(mc.compile_manual(MANUAL, "m1", db, llm_client=FakeClient(),
                                    source_file="manual.txt"))

# ---------------- 断言 ----------------
check("编译成功", res["ok"], res)
check("识别编号格式", res["format"] == "numbered", res["format"])
check("规则抽到线索", res["clues"] == 3, res["clues"])
check("抽到流程步骤", res["steps"] == 4, res["steps"])
check("抽到物料", res["assets"] == 1, res["assets"])
check("抽到角色", res["characters"] == 2, res["characters"])
check("读出手册名", res["name"] == "测试手册本", res["name"])
check("读出轮数", res["rounds"] == 4, res["rounds"])

s = db.get_script("m1")
check("初始draft", s["status"] == "draft")
check("人数入库", s["player_count"] == 8, s["player_count"])
check("凶手数入库", s["killer_count"] == 2, s["killer_count"])

check("线索入库", len(db.clues("m1")) == 3, len(db.clues("m1")))
steps = db.steps("m1")
check("步骤入库", len(steps) >= 4, len(steps))
check("中文phase归一化", any(st["phase"] == "vote" for st in steps))
check("物料入库", len(db.assets("m1")) == 1)
check("角色身份入库", len(db.characters("m1")) == 2)
check("凶手被标出", any(c["identity"] == "killer" for c in db.characters("m1")))
check("角色剧本入库", len(db.roles_with_scripts("m1")) == 2)

vr = db.vote_rules("m1")
check("投票规则只第4轮", [v["round"] for v in vr] == [4], vr)
mods = db.modules("m1")
check("默认模块已装", "clock" in mods and "script_grant" in mods, list(mods))

logs = [l["message"] for l in db.logs("m1")]
check("人工确认提示进日志", any("需人工确认" in m for m in logs), logs[:5])
check("有 draft 待确认提示", any("draft" in m for m in logs))

# 空文本
empty = asyncio.run(mc.compile_manual("", "m2", db, llm_client=FakeClient()))
check("空文本被拒", not empty["ok"])

# 超长截断
big = MANUAL + "\n" + ("填充内容。" * 5000)
r3 = asyncio.run(mc.compile_manual(big, "m3", db, llm_client=FakeClient()))
check("超长标记截断", r3["truncated"] is True, r3["truncated"])
check("截断有警告日志", any("仅编译前" in l["message"] for l in db.logs("m3")))

# 编译→确认→发放闭环
import referee_director as rdir
ref = rdir.RefereeDirector(db, "m1", room_id="r1")
ref.confirm()
g = ref.command_grant("biyue", 1)
check("确认后可发放角色剧本", g["ok"], g)

print(f"\n{ok}/{total} passed")
raise SystemExit(0 if ok == total else 1)