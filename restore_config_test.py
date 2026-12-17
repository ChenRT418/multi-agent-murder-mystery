"""恢复覆盖全局配置回归测试：启动恢复多房间后，进程全局配置必须复位成
model_settings.json 里的设置，而不是最后恢复的那个房间的快照。

背景：ef3f126a 是 9 人局，但它的 model_snapshot 是 12 行（来自 a8aae322），
启动恢复时最后一个房间的快照胜出，全局配置被写成 12 行，之后新开的
房间会沿用错误的配置（新房建房时快照当前全局）。
跑法：python restore_config_test.py
"""
import asyncio
import copy
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import llm
import model_settings
import server

FAILS = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" -- {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def _fake_snapshot():
    """拿 ef3f126a 的真实快照改一个一眼能认出来的假配置：3 人、zzz 模型。"""
    payload = json.loads(
        (BASE / "saves" / "ef3f126a.json").read_text(encoding="utf-8"))
    snap = copy.deepcopy(payload["model_snapshot"])
    snap["player_count"] = 3
    snap["player_rows"] = [
        dict(r, model="zzz-test-model")
        for r in (snap.get("player_rows") or [])[:3]
    ]
    snap["agents"] = copy.deepcopy(snap.get("agents") or {})
    if "player" in snap["agents"]:
        snap["agents"]["player"] = dict(
            snap["agents"]["player"], model="zzz-test-model")
    return snap, payload


def main():
    orig = llm.snapshot_agent_config()
    file_settings = model_settings.load_settings()
    fake, payload = _fake_snapshot()
    try:
        # ---- R2：复位 helper（先直接对全局下手，再复位）----
        llm.apply_agent_snapshot(fake)
        check("R2a 全局被假快照覆盖",
              llm.CONFIG.player_count == 3
              and llm.CONFIG.player_rows[0].model == "zzz-test-model",
              f"count={llm.CONFIG.player_count}")
        server._reset_global_agent_config()
        check("R2b 复位后全局等于文件设置",
              llm.CONFIG.player_count == file_settings["player_count"]
              and llm.CONFIG.player_rows[0].model
              == (file_settings.get("player_rows") or [{}])[0].get("model"),
              f"count={llm.CONFIG.player_count} "
              f"row0={llm.CONFIG.player_rows[0].model}")

        # ---- R1：走一次真实的启动恢复（临时目录 + 一份改过快照的存档）----
        tmpdir = Path(tempfile.mkdtemp(prefix="mm_restore_cfg_"))
        try:
            payload = copy.deepcopy(payload)
            payload["model_snapshot"] = fake
            (tmpdir / "ef3f126a.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.environ["MM_RESTORE_SAVES"] = "1"
            loop = asyncio.new_event_loop()
            try:
                restored = loop.run_until_complete(
                    server.restore_saved_rooms(save_dir=tmpdir))
            finally:
                tasks = []
                for rid, _resumed in restored:
                    room = server.ROOMS.get(rid)
                    task = getattr(room, "_pump_task", None)
                    if task is not None:
                        task.cancel()
                        tasks.append(task)
                if tasks:
                    loop.run_until_complete(
                        asyncio.gather(*tasks, return_exceptions=True))
                loop.close()
            check("R1a 房间恢复进 ROOMS", "ef3f126a" in server.ROOMS)
            room = server.ROOMS.get("ef3f126a")
            if room is not None:
                check("R1b 房间自己保留假快照（不被复位动）",
                      room.model_snapshot.get("player_count") == 3
                      and (room.model_snapshot.get("player_rows") or [{}])[0].get("model")
                      == "zzz-test-model",
                      f"count={room.model_snapshot.get('player_count')}")
            check("R1c 恢复后全局等于文件设置（不是假快照）",
                  llm.CONFIG.player_count == file_settings["player_count"]
                  and llm.CONFIG.player_rows[0].model
                  == (file_settings.get("player_rows") or [{}])[0].get("model"),
                  f"count={llm.CONFIG.player_count} "
                  f"row0={llm.CONFIG.player_rows[0].model}")
        finally:
            server.ROOMS.pop("ef3f126a", None)
            shutil.rmtree(tmpdir, ignore_errors=True)
    finally:
        llm.configure_from_settings(orig)

    print(f"\n{len(FAILS)} failed" if FAILS else "\nALL PASS")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
