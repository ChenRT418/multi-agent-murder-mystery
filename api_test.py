"""API 端到端测试：自己拉起 uvicorn，跑一遍 建房 → WS → 阶段 → 搜证 → 公示 → 投票 → 结算。

只走不花 token 的路径（next / search / show / vote），不调模型。
跑法：python api_test.py
"""
import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import websockets
import yaml

BASE = Path(__file__).resolve().parent
PORT = 8123
HTTP = f"http://127.0.0.1:{PORT}"
WS = f"ws://127.0.0.1:{PORT}"
TEMP_MEDIA = tempfile.mkdtemp(prefix="mm_media_")
TEMP_REFEREE = Path(tempfile.mkdtemp(prefix="mm_referee_api_"))
FAILS = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


async def recv_until(ws, pred, timeout=15):
    """收消息直到满足条件，返回 (命中消息, 全部消息)。"""
    got = []
    end = time.time() + timeout
    while time.time() < end:
        left = end - time.time()
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=left)
        except asyncio.TimeoutError:
            break
        msg = json.loads(raw)
        got.append(msg)
        if pred(msg):
            return msg, got
    raise AssertionError(f"等不到消息，已收到：{[m.get('kind') or m.get('type') for m in got]}")


def start_server():
    # 素材写到临时目录，别把测试图片塞进真实素材库
    env = dict(os.environ)
    env["MM_MEDIA_DIR"] = TEMP_MEDIA
    # 启动不恢复存档房间：saves/ 里攒多了会把 20 间上限占满，新建房得 429，
    # 与被测接口无关。测试只测 API，恢复逻辑由回归的其它用例覆盖。
    env["MM_RESTORE_SAVES"] = "0"
    # 规则库 / 判例 / 技能也指到临时目录：测试会真的调用"学规则"接口
    env["MM_REFEREE_RULES"] = str(TEMP_REFEREE / "rules.yaml")
    env["MM_REFEREE_CASES"] = str(TEMP_REFEREE / "cases.jsonl")
    env["MM_REFEREE_SKILL_PROJECT"] = str(TEMP_REFEREE / "skill" / "SKILL.md")
    env["MM_REFEREE_SKILL"] = str(TEMP_REFEREE / "user_skill" / "SKILL.md")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server:app", "--port", str(PORT), "--log-level", "warning"],
        cwd=str(BASE),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    # 本机环境有 HTTP_PROXY 且 NO_PROXY 为空，必须显式绕过，否则 POST 会被代理吞掉
    with httpx.Client(timeout=1.0, trust_env=False) as c:
        for _ in range(60):
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise RuntimeError(f"服务启动失败：\n{out}")
            try:
                if c.get(f"{HTTP}/api/rooms").status_code == 200:
                    return proc
            except Exception:
                pass
            time.sleep(0.5)
    proc.terminate()
    raise RuntimeError("服务 30 秒没起来")


async def main():
    proc = start_server()
    try:
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as c:
            # ---------- 静态页 ----------
            r = await c.get(f"{HTTP}/")
            check("首页可访问", r.status_code == 200 and "剧本杀" in r.text, str(r.status_code))

            # ---------- 素材接口 ----------
            r = await c.post(f"{HTTP}/api/assets",
                             json={"name": "测试文档.txt", "text": "法医报告正文"})
            check("文本素材入库", r.status_code == 200 and r.json()["kind"] == "doc",
                  str(r.status_code))
            doc_id = r.json()["id"]
            dot = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
                   "z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==")
            r = await c.post(f"{HTTP}/api/assets",
                             json={"name": "像素点.png",
                                   "data_url": "data:image/png;base64," + dot})
            check("截图素材入库", r.status_code == 200 and r.json()["kind"] == "image",
                  str(r.status_code))
            img_id, img_url = r.json()["id"], r.json()["url"]
            check("素材静态可访问", (await c.get(f"{HTTP}{img_url}")).status_code == 200)
            r = await c.get(f"{HTTP}/api/assets")
            ids = [a["id"] for a in r.json()["assets"]]
            check("素材列表可查", doc_id in ids and img_id in ids, str(len(ids)))
            r = await c.post(f"{HTTP}/api/assets", json={"name": "空素材"})
            check("空素材被拒", r.status_code == 400, str(r.status_code))
            r = await c.post(f"{HTTP}/api/scripts/ingest",
                             json={"name": "x.yaml", "text": "", "assets": []})
            check("空素材不触发整理", r.status_code == 400, str(r.status_code))

            # ---------- 裁判制卡：拼图分割 ----------
            sheet = BASE / "fixtures" / "card_sheet.jpg"
            b64 = base64.b64encode(sheet.read_bytes()).decode()
            r = await c.post(f"{HTTP}/api/cards/split",
                             json={"name": "寺庙线索卡.jpg", "data_b64": b64,
                                   "use_vl": False, "register": True})
            check("拼图切分接口可用", r.status_code == 200, str(r.status_code) + str(r.text[:120]))
            if r.status_code == 200:
                d = r.json()
                check("切出 8 张独立卡", d["count"] == 8, str(d["count"]))
                check("横卡自动摆正", d["cards"][0]["rotated"] == "cw90",
                      str([x["rotated"] for x in d["cards"]]))
                check("每张卡单独入库", len(d["assets"]) == 8 and
                      len({a["id"] for a in d["assets"]}) == 8)
                check("返回 8 条线索 YAML", len(yaml.safe_load(d["yaml"])["clues"]) == 8)
                check("线索 media 指向自己那张卡",
                      all(len(x["media"]) == 1 for x in d["clues"].values()))
            r = await c.post(f"{HTTP}/api/cards/split", json={"name": "x.jpg"})
            check("没给图片时制卡被拒", r.status_code == 400)

            # ---------- 裁判台：规则库 / 学习 / 权限视图 ----------
            r = await c.get(f"{HTTP}/api/referee/rules")
            check("规则库可查", r.status_code == 200 and len(r.json()["rules"]) >= 14)
            r = await c.get(f"{HTTP}/api/referee/cases")
            check("判例库可查", r.status_code == 200 and len(r.json()["cases"]) >= 1)
            case_id = r.json()["cases"][-1]["id"]
            r = await c.post(f"{HTTP}/api/referee/learn",
                             json={"case_id": case_id, "approver": "裁判长",
                                   "title": "接口习得规则", "patterns": ["接口习得规则"],
                                   "verdict": "deny"})
            check("判例可学成新规则", r.status_code == 200 and
                  r.json()["status"] == "active", str(r.text[:160]))
            if r.status_code == 200:
                rid_new = r.json()["rule"]["id"]
                r = await c.get(f"{HTTP}/api/referee/skill")
                check("新规则写回 SKILL.md", rid_new in r.json()["content"])
            r = await c.get(f"{HTTP}/api/referee/view/__none__")
            check("裁判视图无令牌被拒", r.status_code == 403, str(r.status_code))

            # ---------- 校验接口 ----------
            r = await c.post(f"{HTTP}/api/scripts/validate", json={"script": "sample_script.yaml"})
            check("校验接口通过", r.status_code == 200 and r.json()["ok"] is True)
            r = await c.post(f"{HTTP}/api/scripts/validate", json={"script": "no_such.yaml"})
            check("不存在剧本返回 400", r.status_code == 400)

            # ---------- 建房 ----------
            r = await c.post(f"{HTTP}/api/rooms",
                             json={"script": "sample_script.yaml", "player_name": "阿数"})
            check("建房成功", r.status_code == 200, str(r.status_code))
            data = r.json()
            rid, token, meta = data["room"], data["token"], data["meta"]
            rtok = (BASE / "referee_token.txt").read_text(encoding="utf-8").strip()
            r = await c.get(f"{HTTP}/api/referee/view/{rid}",
                            headers={"x-referee-token": rtok})
            rv = r.json() if r.status_code == 200 else {}
            check("裁判持令牌可看脱敏视图", r.status_code == 200
                  and isinstance(rv.get("private_chat"), list)
                  and "thoughts" not in rv and "agent_private_memory" not in rv
                  and all(set(x.keys()) <= {"name"} for x in rv.get("characters", {}).values()),
                  str(r.status_code))
            check("初始阶段 read", meta["phase"] == "read", meta.get("phase"))
            check("meta 不含凶手身份", "killer" not in meta, str(list(meta)))
            check("meta 不泄露未公示线索", meta["public_clues"] == [], str(meta["public_clues"]))

            r = await c.post(f"{HTTP}/api/rooms",
                             json={"script": "no_such.yaml", "player_name": "x"})
            check("坏剧本建房被拒", r.status_code == 400)

            # ---------- WS ----------
            async with websockets.connect(
                f"{WS}/ws/{rid}?player=阿数&token={token}", open_timeout=10, proxy=None
            ) as ws:
                hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                check("连接收到 hello", hello["type"] == "hello")
                check("hello 带开局历史", any(m["kind"] == "dm" for m in hello["history"]))
                check("hello 不发别人私聊",
                      all(m["data"].get("to") in ("all", "阿数") for m in hello["history"]))

                # 真人动作入口已删除: WS 只接受 next/state/trace/cost
                # action(搜证/问 DM/直连裁判/公示/投票/私聊)一律被拒
                await ws.send(json.dumps({"type": "action", "action": "search", "content": "书房"}))
                m, _ = await recv_until(ws, lambda x: x.get("type") == "error")
                check("WS action 已删除", "未知消息类型" in m["message"], m["message"][:30])

                # 背包面板已删除: bag 类型也不再接受
                await ws.send(json.dumps({"type": "bag"}))
                m, _ = await recv_until(ws, lambda x: x.get("type") == "error")
                check("WS bag 已删除", "未知消息类型" in m["message"], m["message"][:30])

                # next → search
                await ws.send(json.dumps({"type": "next"}))
                m, _ = await recv_until(ws, lambda x: x.get("kind") == "system" and x.get("data", {}).get("phase") == "search")
                check("阶段推进到 search", m["data"]["phase"] == "search")

                # 状态
                await ws.send(json.dumps({"type": "state"}))
                m, _ = await recv_until(ws, lambda x: x.get("kind") == "state")
                check("state 含阶段行", "阶段 search" in m["text"], m["text"][:20])

                # 公池只含 DM 发牌时公示的线索: 真人搜证/公示入口已删除
                r = await c.get(f"{HTTP}/api/rooms/{rid}")
                meta_now = r.json()
                items = meta_now["public_clue_items"]
                check("meta 公池只含已公示",
                      len(items) == len(meta_now["public_clues"])
                      and meta_now["public_clues"] == ["台灯电线", "被翻动的抽屉"],
                      str(meta_now["public_clues"]))

                # 推进到结算(投票动作已删除, next 直接从 vote 推到 end)
                for _ in range(4):
                    await ws.send(json.dumps({"type": "next"}))
                    await asyncio.sleep(0.2)
                m, _ = await recv_until(ws, lambda x: x.get("kind") == "ending")
                check("结算给出结局", "结局" in m["text"] and "真凶" in m["text"], m["text"][:20])

                # 存档
                r = await c.post(f"{HTTP}/api/rooms/{rid}/save")
                check("存档接口成功", r.status_code == 200, str(r.status_code))

                # 读档：应收到 reset，客户端才能重置 seq
                await c.post(f"{HTTP}/api/rooms/{rid}/load")
                m, _ = await recv_until(ws, lambda x: x.get("type") == "reset")
                check("读档后下发 reset", m["type"] == "reset" and "history" in m)

        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as mc:
            # ---------- 自动对局模式（不启动，避免真跑模型） ----------
            r = await mc.get(f"{HTTP}/api/scripts")
            check("剧本列表含自动本", "sample_auto.yaml" in r.json()["scripts"],
                  str(r.json()["scripts"]))
            db_scripts = r.json().get("db_scripts", [])
            check("剧本列表含数据库已确认剧本",
                  any(s.get("script_id") == "sample-a" and s.get("name") == "示例剧本 A"
                      for s in db_scripts), str(db_scripts))
            r = await mc.post(f"{HTTP}/api/rooms",
                             json={"script_id": "sample-a", "player_name": "观众"})
            check("数据库剧本建房成功",
                  r.status_code == 200 and r.json().get("script_id") == "sample-a",
                  str(r.status_code) + " " + str(r.json())[:200])
            r = await mc.post(f"{HTTP}/api/rooms",
                             json={"script": "sample_auto.yaml", "player_name": "观众"})
            auto_data = r.json()
            auto_meta = auto_data["meta"]
            arid, atok = auto_data["room"], auto_data["token"]
            check("自动本识别 mode=auto", auto_meta["mode"] == "auto", str(auto_meta.get("mode")))
            check("自动本六个角色", len(auto_meta["characters"]) == 6,
                  str(len(auto_meta["characters"])))
            check("meta 带线索规则", auto_meta["rules"]["max_private_clues"] == 3,
                  str(auto_meta.get("rules")))
            check("meta 带 DM 待发数", auto_meta["dm_pending"] == 0,
                  str(auto_meta.get("dm_pending")))
            check("meta 不含未公示线索", auto_meta["public_clue_items"] == [],
                  str(auto_meta["public_clue_items"]))
            r = await mc.post(f"{HTTP}/api/rooms/{rid}/auto", json={"rounds": 1})
            check("pvp 房间拒绝自动对局", r.status_code == 400, str(r.status_code))

            # DM 按阶段发线索（只走 next，不调模型）
            ua = f"{WS}/ws/{arid}?player=看客&token={atok}"
            async with websockets.connect(ua, proxy=None) as wa:
                await asyncio.wait_for(wa.recv(), timeout=10)
                await wa.send(json.dumps({"type": "next"}))     # read -> search
                m, _ = await recv_until(
                    wa, lambda x: x.get("kind") == "clue"
                    and (x.get("data") or {}).get("clue", {}).get("media"))
                check("WS 收到带媒体的 DM 线索",
                      bool(m["data"]["clue"]["media"]), m["data"]["clue"]["name"])

            # ---------- 多人房 ----------
            r = await mc.post(f"{HTTP}/api/rooms",
                             json={"script": "sample_script.yaml", "player_name": "甲"})
            d2 = r.json()
            rid2, tok2 = d2["room"], d2["token"]
            u1 = f"{WS}/ws/{rid2}?player=甲&token={tok2}"
            u2 = f"{WS}/ws/{rid2}?player=乙&token={tok2}"
            u3 = f"{WS}/ws/{rid2}?player=丙&token={tok2}"
            async with websockets.connect(u1, proxy=None) as w1, \
                    websockets.connect(u2, proxy=None) as w2, \
                    websockets.connect(u3, proxy=None) as w3:
                h1 = json.loads(await asyncio.wait_for(w1.recv(), timeout=10))
                h2 = json.loads(await asyncio.wait_for(w2.recv(), timeout=10))
                h3 = json.loads(await asyncio.wait_for(w3.recv(), timeout=10))
                check("甲分到角色", h1["role"] is not None, str(h1["role"]))
                check("乙分到不同角色", bool(h2["role"]) and h2["role"] != h1["role"],
                      f'{h1["role"]}/{h2["role"]}')
                check("第三人只能旁观", h3["is_spectator"] is True, str(h3["role"]))

                r = await mc.get(f"{HTTP}/api/rooms/{rid2}")
                seats = r.json()["seats"]
                check("座位表记录扮演者", seats.get(h1["role"]) == "甲", str(seats))

                # 真人私聊已删除: action 被拒(无私聊可送达、可泄漏)
                await w1.send(json.dumps({"type": "action", "action": "whisper",
                                          "target": h2["role"], "content": "你就是凶手吧"}))
                m, _ = await recv_until(
                    w1, lambda x: x.get("type") == "error")
                check("多人房 action 被拒", "未知消息类型" in m["message"], m["message"][:30])

        # ---------- 鉴权 ----------
        try:
            async with websockets.connect(f"{WS}/ws/{rid}?player=x&token=wrong", open_timeout=5, proxy=None) as bad:
                await asyncio.wait_for(bad.recv(), timeout=3)
            check("错误 token 被拒", False, "竟然连上了")
        except Exception as e:
            check("错误 token 被拒", True, type(e).__name__)
    finally:
        proc.terminate()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)
        shutil.rmtree(TEMP_REFEREE, ignore_errors=True)
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()

    print("\n" + "=" * 44)
    if FAILS:
        print(f"{len(FAILS)} 项失败：{FAILS}")
        sys.exit(1)
    print("API 全部通过")


if __name__ == "__main__":
    asyncio.run(main())
