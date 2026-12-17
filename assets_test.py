"""特殊环节（NPC / 音频 / 地图 / 道具 / 条件分支）回归测试（假模型，不联网）。"""
import asyncio
import base64
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mm_asset_")
os.environ["MM_SCRIPT_DB"] = os.path.join(_TMP, "asset.db")
os.environ["MM_MEDIA_DIR"] = os.path.join(_TMP, "media")

sys.path.insert(0, str(Path(__file__).parent))
import media_store
import memory_store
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
ref = rdir.RefereeDirector(db, "s1")
ref.compile_from_yaml(BASE / "剧本1.yaml")
ref.confirm()

# 1x1 透明 PNG
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==")
img = media_store.add_bytes("地图.png", PNG, "image/png")
aud = media_store.add_bytes("找到你了.mp3", b"ID3FAKEAUDIO", "audio/mpeg")

# ---------- 登记物料 ----------
db.add_asset("s1", "npc", "女鬼", round=1, trigger="read_start",
             payload={"lines": ["你们终于来了……", "我在等一个人。"]})
a_audio = db.add_asset("s1", "audio", "找到你了", round=1,
                       trigger="search_start", media_id=aud["id"])
a_map = db.add_asset("s1", "map", "医院平面图", round=1,
                     trigger="phase_start", media_id=img["id"])
db.add_asset("s1", "prop", "染血的钥匙", round=2, trigger="vote_start",
             payload={"desc": "钥匙上还带着血"})

msgs = []


def out(rec):
    msgs.append(rec)


class FakeGame:
    """只给编排器用的最小 game（不需要真跑对局）。"""

    def __init__(self, ws):
        self.ws = ws

    def out(self, text, kind="system", **data):
        out({"kind": kind, "text": text, "data": data})

    class _DM:
        def announce_clue(self, cid):
            return f"【DM】公开线索 {cid}"

        def hand_clue(self, cid, to):
            return f"【DM】私下交给 {to}：{cid}"

    dm = _DM()


ws = memory_store.WorldState()
rdir.load_worldstate(db, "s1", ws)
game = FakeGame(ws)
d = rdir.RefereeDirector(db, "s1", room_id="r1", game=game)

# ---------- 第 1 轮 read：NPC + 地图 ----------
res = asyncio.run(d.run_phase(1, "read"))
kinds = [m["kind"] for m in msgs]
check("read 阶段播出 NPC 登场", "npc" in kinds, kinds)
npc_first = [m for m in msgs if m["kind"] == "npc" and m["data"].get("first")]
check("NPC 有登场卡", len(npc_first) == 1, len(npc_first))
npc_lines = [m["data"].get("line") for m in msgs
             if m["kind"] == "npc" and not m["data"].get("first")]
check("NPC 台词按顺序播两句", npc_lines == ["你们终于来了……", "我在等一个人。"], npc_lines)
map_msgs = [m for m in msgs if m["kind"] == "asset" and m["data"].get("asset_type") == "map"]
check("read 阶段播出地图", len(map_msgs) == 1, len(map_msgs))
check("地图素材解析出 url",
      bool((map_msgs[0]["data"].get("media") or [{}])[0].get("url")),
      map_msgs[0]["data"].get("media"))
check("返回结果里记了物料", any(x.get("type") == "asset" for x in res["executed"]))

# ---------- 第 1 轮 search：音频 ----------
msgs.clear()
asyncio.run(d.run_phase(1, "search"))
audios = [m for m in msgs if m["kind"] == "asset" and m["data"].get("asset_type") == "audio"]
check("search 阶段播出音频", len(audios) == 1, len(audios))
check("音频素材解析出 url",
      bool((audios[0]["data"].get("media") or [{}])[0].get("url")),
      audios[0]["data"].get("media"))
check("音频文案含播放提示", "播放音频" in audios[0]["text"], audios[0]["text"])

# ---------- 去重：再跑一次 read 不应重播 ----------
msgs.clear()
asyncio.run(d.run_phase(1, "read"))
check("同一物料整局只播一次",
      not [m for m in msgs if m["kind"] in ("npc", "asset")],
      [m["kind"] for m in msgs])

# ---------- 第 2 轮 vote：道具 ----------
msgs.clear()
asyncio.run(d.run_phase(2, "vote"))
props = [m for m in msgs if m["kind"] == "prop"]
check("vote 阶段播出道具", len(props) == 1, len(props))
check("道具带说明", "血" in (props[0]["data"].get("desc") or ""), props[0]["data"])

# ---------- 未绑定素材要提示 ----------
msgs.clear()
db.add_asset("s1", "audio", "无素材音频", round=3, trigger="read_start")
asyncio.run(d.run_phase(3, "read"))
hint = [m for m in msgs if m["kind"] == "asset" and "未绑定" in m["text"]]
check("未绑定素材给出提示", len(hint) == 1, [m["text"] for m in msgs])

# ---------- 道具发放（私发） ----------
msgs.clear()
to = list(ws.agents)[0]
asyncio.run(d._exec_step({"id": 9001, "action_type": "give_prop", "round": 1,
                          "payload": {"item": "银针", "to": to, "desc": "带毒"}}))
p = [m for m in msgs if m["kind"] == "prop"]
check("道具发放有消息", len(p) == 1, p)
check("道具发给指定角色且私密",
      p and p[0]["data"].get("private") is True and p[0]["data"].get("to") == to, p[:1])

# ---------- 条件分支：flag ----------
msgs.clear()
db.add_step("s1", "speak", 3, "read", 90,
            {"text": "条件满足才说这句"}, condition={"flag": "已开箱"})
asyncio.run(d.run_phase(3, "read"))
said = [m for m in msgs if "条件满足才说这句" in m["text"]]
check("flag 未设置时步骤被跳过", len(said) == 0, said)

msgs.clear()
asyncio.run(d._exec_step({"id": 9003, "action_type": "set_flag", "round": 3,
                          "payload": {"flag": "已开箱"}}))
asyncio.run(d.run_phase(3, "read"))
said2 = [m for m in msgs if "条件满足才说这句" in m["text"]]
check("set_flag 后步骤执行", len(said2) == 1, said2)

# ---------- 条件分支：clue_shown / min_clues / round_min ----------
cond_ok = d._check_condition({"min_clues": 0})
check("min_clues=0 恒成立", cond_ok is True)
check("round_min 超过当前轮则 False", d._check_condition({"round_min": 99}) is False)
check("round_max 小于当前轮则 False", d._check_condition({"round_max": 1}) is False)
check("votes_cast 未投满则 False", d._check_condition({"votes_cast": 99}) is False)

# ---------- API ----------
os.environ.setdefault("MM_REFEREE_TOKEN", "tok_test")
from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402

client = TestClient(server.app)
server.DIRECTOR_DB = db          # 用测试库，避免污染项目库

r = client.get("/api/director/assets/s1")
check("物料列表 200", r.status_code == 200, r.status_code)
data = r.json()
check("物料列表含 5 条以上", data["count"] >= 5, data["count"])
check("物料列表带 media 解析",
      any(a.get("media") for a in data["assets"]), data["assets"][:1])

r2 = client.post("/api/director/assets/s1", json={
    "type": "npc", "name": "陈老板", "round": 2, "trigger": "read_start",
    "lines": ["谁动了我的账本？"]})
check("无令牌新增物料 403", r2.status_code == 403, r2.status_code)

r3 = client.post("/api/director/assets/s1", json={
    "type": "npc", "name": "陈老板", "round": 2, "trigger": "read_start",
    "lines": ["谁动了我的账本？"]}, headers={"x-referee-token": server.REFEREE_TOKEN})
check("有令牌新增物料 200", r3.status_code == 200, r3.text[:120])

r4 = client.post("/api/director/assets/s1/link", json={
    "name": "陈老板", "media_id": img["id"]},
    headers={"x-referee-token": server.REFEREE_TOKEN})
check("绑定素材 200", r4.status_code == 200, r4.text[:120])
check("绑定返回素材卡片", bool((r4.json().get("media") or [{}])[0].get("url")), r4.json())

r5 = client.post("/api/director/assets/s1/link", json={
    "name": "不存在的物料", "media_id": img["id"]},
    headers={"x-referee-token": server.REFEREE_TOKEN})
check("绑定不存在的物料 404", r5.status_code == 404, r5.status_code)

r6 = client.post("/api/director/assets/s1", json={
    "type": "bad_type", "name": "x"},
    headers={"x-referee-token": server.REFEREE_TOKEN})
check("非法物料类型 400", r6.status_code == 400, r6.status_code)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)