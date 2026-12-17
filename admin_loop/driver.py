#!/usr/bin/env python3
"""管理循环驱动器（机械部分）：报修列表、关卡、git 提交/回滚、熔断状态。

驱动 agent（见 LOOP.md）按流程调用本脚本；修代码本身由 fixer agent 做，
本脚本不写代码、不调模型。

子命令：
  status            报修列表 + 熔断状态 + 最近循环
  next              取下一条未处理报修（并做前置检查：服务活着、无对局在跑、
                    熔断未触发），输出 JSON
  preflight         只做前置检查（服务 + 无对局 + 熔断），输出 JSON
  restore           服务挂了时按既定流程重装（sync_proxy_env.sh + 重启）
                    并验证 HTTP 200，输出 JSON
  verify            跑全量测试（根目录 29 个 suite + pipeline 88/88），输出 JSON
  gate <before> <after>  对比两局指标，输出关卡 verdict
  record <rid> <outcome> [--detail ...] [--improved]
                    记录一轮循环结果，更新熔断状态与报修状态
  commit <message>  只加代码文件（显式路径，跳过对局数据）+ commit
  rollback          只还原补丁的代码文件（已跟踪 checkout HEAD，未跟踪
                    clean 指定路径），对局数据原样保留
  circuit           显示熔断状态
  circuit-reset     人工清除熔断停止（恢复循环前由人执行）
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
LOOP_DIR = Path(__file__).resolve().parent
# 作脚本直接运行时 sys.path[0] 是 admin_loop/，把项目根目录补上，
# 否则 `from admin_loop import ...` 与 `import experience` 找不到。
sys.path.insert(0, str(BASE))
CIRCUIT_PATH = LOOP_DIR / "circuit.json"
CYCLES_PATH = LOOP_DIR / "cycles.json"
SERVICE_URL = "http://127.0.0.1:8001"
VENV_PY = "python"

MAX_NO_IMPROVEMENT = 3   # 连续 3 轮无改进 -> 熔断
MAX_ATTEMPTS_PER_REPORT = 2  # 同一位置反复修 2 次 -> 熔断


def _load_json(path, default):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else default
    except Exception:
        return default


def _save_json(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2),
                          encoding="utf-8")


def _now_ts():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _run(cmd, cwd=BASE, timeout=900):
    r = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                       timeout=timeout)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# ---------- 代码/数据路径分类 ----------

# 对局或循环运行时产生的数据文件：永不提交，回滚时也不动。
# （教训：cmd_commit 的 git add -A 会把验证局产生的 experience.json、
#  saves/、截图、scripts.db-wal 一并提交；cmd_rollback 的 git clean -fd
#  会删掉 saves/、截图；git reset --hard HEAD 还会把 experience.json 等
#  已跟踪数据文件还原到上个提交，丢掉验证局的记录。所以提交与回滚都只
#  按显式路径操作代码文件，数据文件一律不动。）
DATA_BASENAMES = {"experience.json", "referee_experience.json",
                  "referee_cases.jsonl", "scripts.db", "referee_token.txt"}
DATA_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal", ".pyc")
DATA_DIRS = {"saves", "screenshots"}
LOOP_STATE_FILES = {"admin_loop/circuit.json", "admin_loop/cycles.json",
                    "admin_loop/reports_state.json"}
# 对局自动同步产生的 skill 文档：内容未变，只是行顺序重排，永不提交、
# 回滚也不动（教训：0756060 带 referee_skill/SKILL.md、d086493 带
# experience_skill/SKILL.md，都是 2 行重排被带进补丁提交）。
AUTO_SYNCED_SKILL_FILES = {"referee_skill/SKILL.md",
                           "experience_skill/SKILL.md"}


def _is_data_path(rel):
    """相对路径是否属于对局/循环数据（永不提交、回滚不动）。"""
    p = Path(rel)
    if p.name in DATA_BASENAMES or rel in LOOP_STATE_FILES \
            or rel in AUTO_SYNCED_SKILL_FILES:
        return True
    if p.suffix in DATA_SUFFIXES:
        return True
    if any(part in DATA_DIRS or part.startswith("monitor_")
           for part in p.parts):
        return True
    if "transcript" in p.name:
        return True
    return False


def _changed_paths():
    """git status --porcelain 解析出 [(xy, path)]（path 为相对路径）。

    重命名行取新路径。cwd 显式传 BASE（调用时解析），测试可 monkeypatch
    driver.BASE 指向临时仓库。
    """
    code, out = _run(["git", "-c", "core.quotepath=false",
                      "status", "--porcelain"], cwd=BASE)
    paths = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        xy, path = line[:2], line[3:].strip()
        if " -> " in path:  # 重命名取新路径
            path = path.split(" -> ", 1)[1]
        paths.append((xy, path.strip('"')))
    return paths


# ---------- 熔断状态 ----------

def load_circuit():
    return _load_json(CIRCUIT_PATH, {
        "consecutive_no_improvement": 0, "attempts": {}, "test_failures": 0,
        "stopped": False, "stop_reason": "", "cycles": []})


def save_circuit(c):
    _save_json(CIRCUIT_PATH, c)


def check_circuit(circuit=None):
    """返回 (ok, reason)：熔断触发时 ok=False。"""
    c = circuit if circuit is not None else load_circuit()
    if c.get("stopped"):
        return False, c.get("stop_reason") or "熔断已触发"
    return True, ""


# ---------- 前置检查 ----------

def service_up():
    try:
        with urllib.request.urlopen(SERVICE_URL + "/api/rooms",
                                    timeout=10) as r:
            return r.status == 200
    except Exception:
        return False


def game_running():
    """mm-managed 上是否有对局在跑。auto_running 或 phase 不在 end/read 即算在跑。

    返回：房间号（有对局在跑）/ False（无对局在跑）/ None（读房间列表失败）。
    """
    try:
        with urllib.request.urlopen(SERVICE_URL + "/api/rooms",
                                    timeout=10) as r:
            rooms = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    for room in rooms or []:
        if room.get("auto_running"):
            return room.get("room")
        if (room.get("phase") or "") not in ("end", "read"):
            return room.get("room")
    return False


def preflight():
    """前置检查：服务活着、无对局在跑、熔断未触发。"""
    reasons = []
    if not service_up():
        reasons.append("mm-managed 服务不通（8001）")
    running = game_running()
    if running is None:
        reasons.append("读房间列表失败")
    elif running:
        reasons.append(f"对局进行中：房间 {running}")
    ok, reason = check_circuit()
    if not ok:
        reasons.append(f"熔断已触发：{reason}")
    return {"ok": not reasons, "reasons": reasons}


# ---------- 子命令 ----------

def cmd_status(_args):
    from admin_loop import reports
    reps = reports.collect_reports()
    circuit = load_circuit()
    cycles = _load_json(CYCLES_PATH, {}).get("cycles", [])[-5:]
    print(json.dumps({"reports": reps, "circuit": circuit,
                      "recent_cycles": cycles},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_next(_args):
    from admin_loop import reports
    pf = preflight()
    if not pf["ok"]:
        print(json.dumps({"ok": False, "reasons": pf["reasons"]},
                         ensure_ascii=False, indent=2))
        return 1
    reps = reports.collect_reports()
    open_reps = [r for r in reps if r["status"] in ("open", "rolled_back")]
    if not open_reps:
        print(json.dumps({"ok": False, "reasons": ["没有未处理的报修"]},
                         ensure_ascii=False, indent=2))
        return 1
    nxt = open_reps[0]
    reports.set_status(nxt["report_id"], "in_progress",
                       detail="循环驱动取走")
    print(json.dumps({"ok": True, "report": nxt}, ensure_ascii=False,
                     indent=2))
    return 0


def cmd_preflight(_args):
    print(json.dumps(preflight(), ensure_ascii=False, indent=2))
    return 0 if preflight()["ok"] else 1


def cmd_restore(_args):
    code, out = _run(["./sync_proxy_env.sh"], timeout=120)
    if code != 0:
        print(json.dumps({"ok": False, "step": "sync_proxy_env.sh",
                          "output": out[-2000:]}, ensure_ascii=False))
        return 1
    code, out = _run(["systemctl", "daemon-reload"], timeout=60)
    code2, out2 = _run(["systemctl", "enable", "--now", "mm-managed"],
                       timeout=120)
    import time as _t
    _t.sleep(5)
    up = service_up()
    print(json.dumps({"ok": up, "output": (out + out2)[-2000:]},
                     ensure_ascii=False))
    return 0 if up else 1


def cmd_verify(_args):
    """跑全量测试：根目录 29 个 suite + pipeline。按退出码判定。"""
    results = {}
    test_files = sorted(p.name for p in BASE.glob("*_test.py"))
    failed = []
    for t in test_files:
        code, _out = _run([VENV_PY, t], timeout=600)
        results[t] = "pass" if code == 0 else "fail"
        if code != 0:
            failed.append(t)
    code, out = _run([VENV_PY, "sample_d_work/pipeline_test.py"], timeout=600)
    results["pipeline"] = "pass" if code == 0 else "fail"
    if code != 0:
        failed.append("pipeline")
    ok = not failed
    print(json.dumps({"ok": ok, "results": results, "failed": failed},
                     ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_gate(args):
    from admin_loop import metrics, gate
    before = metrics.game_metrics(args.before)
    after = metrics.game_metrics(args.after)
    result = gate.compare(before, after)
    print(json.dumps({"verdict": result["verdict"],
                      "before_room": args.before,
                      "after_room": args.after,
                      "before": before, "after": after,
                      "details": result["details"]},
                     ensure_ascii=False, indent=2))
    return 0 if result["verdict"] == "pass" else 1


def cmd_record(args):
    """记录一轮循环结果，更新熔断状态与报修状态。"""
    from admin_loop import reports
    circuit = load_circuit()
    outcome = args.outcome
    improved = bool(args.improved)
    if outcome == "fixed":
        improved = True
    cycles = _load_json(CYCLES_PATH, {}).get("cycles", [])
    record = {"ts": _now_ts(), "report_id": args.report_id,
              "outcome": outcome, "improved": improved,
              "detail": args.detail or ""}
    cycles.append(record)
    _save_json(CYCLES_PATH, {"cycles": cycles})
    attempts = circuit.setdefault("attempts", {})
    if outcome == "test_failed":
        circuit["test_failures"] = circuit.get("test_failures", 0) + 1
        circuit["stopped"] = True
        circuit["stop_reason"] = (f"测试失败（报修 {args.report_id}）："
                                  f"{args.detail or ''}")
        reports.set_status(args.report_id, "rolled_back",
                           detail="测试失败，已回滚，熔断停下")
    elif outcome == "fixed":
        circuit["consecutive_no_improvement"] = 0
        reports.set_status(args.report_id, "fixed", detail=args.detail or "")
    elif outcome == "needs_human":
        reports.set_status(args.report_id, "needs_human",
                           detail=args.detail or "")
    else:  # not_fixed / rolled_back
        attempts[args.report_id] = attempts.get(args.report_id, 0) + 1
        if improved:
            circuit["consecutive_no_improvement"] = 0
        else:
            circuit["consecutive_no_improvement"] = \
                circuit.get("consecutive_no_improvement", 0) + 1
        reports.set_status(args.report_id,
                           "rolled_back" if outcome == "rolled_back" else "open",
                           detail=args.detail or "")
        if attempts[args.report_id] >= MAX_ATTEMPTS_PER_REPORT:
            circuit["stopped"] = True
            circuit["stop_reason"] = (
                f"同一位置反复修 {MAX_ATTEMPTS_PER_REPORT} 次仍未修好："
                f"{args.report_id}")
    if (not circuit.get("stopped")
            and circuit.get("consecutive_no_improvement", 0) >= MAX_NO_IMPROVEMENT):
        circuit["stopped"] = True
        circuit["stop_reason"] = (
            f"连续 {MAX_NO_IMPROVEMENT} 轮无改进")
    save_circuit(circuit)
    print(json.dumps({"record": record, "circuit": circuit},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_commit(args):
    """只提交代码文件：显式路径 git add，对局/循环数据文件一律跳过。"""
    changed = _changed_paths()
    if not changed:
        print(json.dumps({"ok": False, "reason": "没有改动可提交"},
                         ensure_ascii=False))
        return 1
    stage = [p for (_xy, p) in changed if not _is_data_path(p)]
    skipped = [p for (_xy, p) in changed if _is_data_path(p)]
    if not stage:
        print(json.dumps({"ok": False,
                          "reason": "改动全是对局/循环数据，没有可提交的代码",
                          "skipped": skipped}, ensure_ascii=False))
        return 1
    code, out = _run(["git", "add", "--"] + stage, cwd=BASE)
    if code != 0:
        print(json.dumps({"ok": False, "step": "git add", "output": out},
                         ensure_ascii=False))
        return 1
    code, out = _run(["git", "commit", "-m", args.message], cwd=BASE)
    if code != 0:
        print(json.dumps({"ok": False, "step": "git commit", "output": out},
                         ensure_ascii=False))
        return 1
    code, out = _run(["git", "rev-parse", "HEAD"], cwd=BASE)
    print(json.dumps({"ok": True, "commit": out.strip(),
                      "staged": stage, "skipped": skipped},
                     ensure_ascii=False))
    return 0


def cmd_rollback(_args):
    """只还原补丁改动的代码文件：已跟踪的 checkout HEAD，未跟踪的按路径
    clean；对局/循环数据（已跟踪的 experience.json 等与未跟踪的 saves/ 等）
    原样保留。注意：这里不用 git reset --hard HEAD——它会把已跟踪的数据
    文件（experience.json、scripts.db 等）也还原到上个提交，丢掉验证局
    的记录。"""
    changed = _changed_paths()
    tracked = [p for (xy, p) in changed
               if not xy.startswith("??") and not _is_data_path(p)]
    untracked = [p for (xy, p) in changed
                 if xy.startswith("??") and not _is_data_path(p)]
    kept = [p for (_xy, p) in changed if _is_data_path(p)]
    if tracked:
        code, out = _run(["git", "checkout", "HEAD", "--"] + tracked,
                         cwd=BASE)
        if code != 0:
            print(json.dumps({"ok": False, "step": "git checkout",
                              "output": out}, ensure_ascii=False))
            return 1
    removed = []
    for p in untracked:
        code, out = _run(["git", "clean", "-fd", "--", p], cwd=BASE)
        if code != 0:
            print(json.dumps({"ok": False, "step": "git clean",
                              "path": p, "output": out},
                             ensure_ascii=False))
            return 1
        removed.append(p)
    print(json.dumps({"ok": True, "restored": tracked,
                      "removed_untracked": removed, "kept_data": kept},
                     ensure_ascii=False))
    return 0


def cmd_circuit(_args):
    print(json.dumps(load_circuit(), ensure_ascii=False, indent=2))
    return 0


def cmd_circuit_reset(_args):
    c = load_circuit()
    c["stopped"] = False
    c["stop_reason"] = ""
    c["consecutive_no_improvement"] = 0
    c["test_failures"] = 0
    save_circuit(c)
    print(json.dumps({"ok": True, "circuit": c}, ensure_ascii=False,
                     indent=2))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="管理循环驱动器（机械部分）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("next")
    sub.add_parser("preflight")
    sub.add_parser("restore")
    sub.add_parser("verify")
    g = sub.add_parser("gate")
    g.add_argument("before")
    g.add_argument("after")
    r = sub.add_parser("record")
    r.add_argument("report_id")
    r.add_argument("outcome", choices=["fixed", "not_fixed", "rolled_back",
                                       "needs_human", "test_failed"])
    r.add_argument("--detail", default="")
    r.add_argument("--improved", action="store_true")
    c = sub.add_parser("commit")
    c.add_argument("message")
    sub.add_parser("rollback")
    sub.add_parser("circuit")
    sub.add_parser("circuit-reset")
    args = ap.parse_args(argv)
    fn = {"status": cmd_status, "next": cmd_next,
          "preflight": cmd_preflight, "restore": cmd_restore,
          "verify": cmd_verify, "gate": cmd_gate, "record": cmd_record,
          "commit": cmd_commit, "rollback": cmd_rollback,
          "circuit": cmd_circuit, "circuit-reset": cmd_circuit_reset}[args.cmd]
    return fn(args)


if __name__ == "__main__":
    sys.exit(main())
