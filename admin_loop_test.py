"""管理循环回归测试（离线，不联网；验证局本身不跑，只测机械部分）。

验证：
A. 报修收集：真实裁判库 6 条、kind/严重程度/指标映射对；合成库去重
   （同 kind+script 只记一次、occurrences/rooms 累加）；set_status 记 history。
B. 每局指标：heian run5（358c4059）与已验证的数字一致；run4 无 stats
   文件时私聊计数为 None、stats_available False；list_games 按 mtime 倒序。
C. 关卡：相同指标通过；坏指标上升/好指标下降不通过；None 跳过；
   run4->run5 真实对比不通过（单局方差的例子）。
D. 白名单：干净 diff + bugfix 申报可自动部署；提示词/模型参数 diff 被拦；
   申报非 bugfix 被拦；只出现在 context 行（非 +/- 行）的敏感词不拦。
E. 熔断（临时状态文件）：连续 3 轮无改进停；同一报修修 2 次停；
   测试失败立即停；修好清零连续计数；circuit-reset 恢复。
F. 驱动器 gate 子命令：run4->run5 真实对比输出 fail。
J. commit/rollback（临时 git 仓库隔离）：只提交/还原代码文件，对局
   数据（已跟踪的 experience.json 与未跟踪的 saves/、transcript）原样保留。
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from admin_loop import reports, metrics, gate, whitelist
from admin_loop import driver

ok = 0
total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  -> {extra}")


BASE = Path(__file__).resolve().parent

# ---------- A. 报修收集 ----------
reps = reports.collect_reports(save_state=False)
check("A1 真实裁判库收出 7 条报修", len(reps) == 7, len(reps))
by_id = {r["report_id"]: r for r in reps}
check("A2 zero_vote:general 排第一（high，occ 3）",
      reps[0]["report_id"] == "zero_vote:general"
      and reps[0]["severity"] == "high", reps[0]["report_id"])
check("A3 wrong_hint 按剧本分两条（heian/canghai）",
      "wrong_hint:sample-a" in by_id
      and "wrong_hint:sample-b" in by_id, list(by_id))
check("A4 kind->指标映射对",
      by_id["vote_fallback:general"]["metric"] == "fallback_votes"
      and by_id["safe_line:general"]["metric"] == "safe_lines",
      {k: v["metric"] for k, v in by_id.items()})

with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    ref = td / "referee.json"
    st = td / "state.json"
    entries = {"version": 1, "entries": [
        {"script_id": "general", "room": "R1", "ts": "2026-11-21 10:00:00",
         "kind": "mistake",
         "text": "上局有票因名字解析失败被静默改投——解析失败必须重问一次，绝不能静默兜底；重问仍失败也要在投票记录里标出兜底、保留原理由。",
         "evidence": {"fallback_votes": 1, "total_votes": 6}, "id": "R000013"},
        {"script_id": "sample-a", "room": "R2", "ts": "2026-11-21 10:00:00",
         "kind": "mistake",
         "text": "上局在不需要路线提示的剧本里出现了通用进出路线提示——提示开关与剧本设定不一致时宁可不发；发之前先核对本剧本的提示开关。",
         "evidence": {"wrong_hint_records": 2}, "id": "R000008"},
    ]}
    ref.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    got = reports.collect_reports(referee_path=ref, state_path=st)
    check("A5 合成库：2 条报修，去重后 kind 对",
          len(got) == 2 and {r["kind"] for r in got}
          == {"vote_fallback", "wrong_hint"}, [r["report_id"] for r in got])
    check("A6 首次收集 occurrences=1、rooms 记下",
          all(r["occurrences"] == 1 for r in got), got)
    entries["entries"][0]["room"] = "R9"
    ref.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    got2 = reports.collect_reports(referee_path=ref, state_path=st)
    vf = [r for r in got2 if r["kind"] == "vote_fallback"][0]
    check("A7 同问题新房间再犯：occurrences 累加到 2、rooms 累加",
          vf["occurrences"] == 2 and vf["rooms"] == ["R1", "R9"],
          (vf["occurrences"], vf["rooms"]))
    reports.set_status("vote_fallback:general", "in_progress",
                       detail="test", state_path=st)
    st_data = json.loads(st.read_text(encoding="utf-8"))
    check("A8 set_status 改状态并记 history",
          st_data["vote_fallback:general"]["status"] == "in_progress"
          and len(st_data["vote_fallback:general"]["history"]) == 1,
          st_data["vote_fallback:general"])

# ---------- B. 每局指标 ----------
m5 = metrics.game_metrics("358c4059")
check("B1 run5：兜底 1、误判 2、兜底台词 1、公开 36/40、LLM 报错 0",
      m5["fallback_votes"] == 1 and m5["misjudgments"] == 2
      and m5["safe_lines"] == 1 and m5["public_clues"] == 36
      and m5["total_clues"] == 40 and m5["llm_errors"] == 0,
      {k: m5[k] for k in ("fallback_votes", "misjudgments", "safe_lines",
                          "public_clues", "total_clues", "llm_errors")})
check("B2 run5：目标复盘 8/28、结局 catch_killer",
      m5["goal_done"] == 8 and m5["goal_total"] == 28
      and m5["ending_key"] == "catch_killer",
      (m5["goal_done"], m5["goal_total"], m5["ending_key"]))
check("B3 run5：私聊计数读 stats 文件（27 问 0 错位、改投 3）",
      m5["whisper_asks"] == 27 and m5["whisper_ask_mismatch"] == 0
      and m5["whisper_replies"] == 27 and m5["whisper_mismatch"] == 0
      and m5["ask_retargeted"] == 3 and m5["stats_available"] is True,
      {k: m5[k] for k in ("whisper_asks", "whisper_ask_mismatch",
                          "whisper_replies", "whisper_mismatch",
                          "ask_retargeted")})
m4 = metrics.game_metrics("f3810cd9")
check("B4 run4：无 stats 文件时私聊计数为 None",
      m4["stats_available"] is False and m4["whisper_asks"] is None
      and m4["whisper_mismatch"] is None, m4["stats_available"])
check("B5 run4：兜底 1、公开 38、结局 miss_killer",
      m4["fallback_votes"] == 1 and m4["public_clues"] == 38
      and m4["ending_key"] == "miss_killer",
      (m4["fallback_votes"], m4["public_clues"], m4["ending_key"]))
games = metrics.list_games()
# 顺序与 save 文件 mtime 倒序一致（不写死房间号：验证局跑完后最新局会变，
# 2026-11-21 run6 后 B6 因此红过一次）。
_mtimes = [(BASE / "saves" / f"{g['room']}.json").stat().st_mtime
           for g in games]
check("B6 list_games 只列真实对局（跳过测试快照），按 mtime 倒序",
      len(games) >= 2 and _mtimes == sorted(_mtimes, reverse=True)
      and all(g["script_id"] for g in games),
      [g["room"] for g in games[:3]])

# ---------- C. 关卡 ----------
same = dict(m5)
check("C1 相同指标 -> pass",
      gate.compare(m5, same)["verdict"] == "pass",
      gate.compare(m5, same))
worse = dict(m5, fallback_votes=2)
check("C2 坏指标上升（兜底 1->2）-> fail",
      gate.compare(m5, worse)["verdict"] == "fail",
      gate.compare(m5, worse)["verdict"])
worse2 = dict(m5, public_clues=35)
check("C3 好指标下降（公开 36->35）-> fail",
      gate.compare(m5, worse2)["verdict"] == "fail",
      gate.compare(m5, worse2)["verdict"])
none_side = dict(m4)
check("C4 缺失值（None）跳过不算退化",
      gate.compare(m4, m5)["details"]["whisper_mismatch"]["skipped"] is True,
      gate.compare(m4, m5)["details"]["whisper_mismatch"])
check("C5 run4->run5 真实对比 fail（单局方差：兜底台词 0->1、公开 38->36）",
      gate.compare(m4, m5)["verdict"] == "fail",
      gate.compare(m4, m5)["verdict"])

# ---------- D. 白名单 ----------
clean = ("--- a/agents.py\n+++ b/agents.py\n"
         "@@\n+    sid = resolve_candidate_id(v.suspect, candidates)\n"
         "+    if sid is None:\n+        sid = reason_target(v.reason, candidates)\n")
check("D1 干净 diff + bugfix 申报 -> 可自动部署",
      whitelist.classify("bugfix", clean) == (True, []),
      whitelist.classify("bugfix", clean))
prompt_diff = ("+    sys_prompt = \"你是凶手，要投给最可能盯上你的人\"\n"
               "+    temperature = 0.9\n")
ok_flag, reasons = whitelist.classify("bugfix", prompt_diff)
check("D2 提示词/模型参数 diff -> 被拦",
      ok_flag is False and len(reasons) == 1
      and "提示词文本" in reasons[0] and "模型参数" in reasons[0], reasons)
check("D3 申报非 bugfix（prompt）-> 被拦",
      whitelist.classify("prompt", clean)[0] is False,
      whitelist.classify("prompt", clean))
context_only = (" def decide_vote(self, candidates):\n"
                "     sys_prompt = \"你是凶手...\"\n"
                "+    sid = resolve_candidate_id(v.suspect, candidates)\n")
check("D4 敏感词只在 context 行（非 +/- 行）-> 不拦",
      whitelist.classify("bugfix", context_only) == (True, []),
      whitelist.classify("bugfix", context_only))

# ---------- E. 熔断（临时状态文件） ----------
_orig_circuit = driver.CIRCUIT_PATH
_orig_cycles = driver.CYCLES_PATH
_orig_state = reports.STATE_PATH
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    driver.CIRCUIT_PATH = td / "circuit.json"
    driver.CYCLES_PATH = td / "cycles.json"
    reports.STATE_PATH = td / "state.json"

    class A:
        pass

    def _rec(rid, outcome, improved=False):
        a = A()
        a.report_id, a.outcome, a.detail, a.improved = (
            rid, outcome, "", improved)
        return driver.cmd_record(a)

    _rec("vote_fallback:general", "not_fixed")
    _rec("vote_fallback:general", "not_fixed")
    c = driver.load_circuit()
    check("E1 同一报修修 2 次未修好 -> 熔断停下",
          c["stopped"] is True and "反复修 2 次" in c["stop_reason"],
          c["stop_reason"])
    check("E2 熔断后 check_circuit 不通过",
          driver.check_circuit()[0] is False, driver.check_circuit())
    driver.cmd_circuit_reset(A())
    c = driver.load_circuit()
    check("E3 circuit-reset 清除停止",
          c["stopped"] is False and c["consecutive_no_improvement"] == 0,
          c)
    _rec("safe_line:general", "not_fixed")
    _rec("wrong_hint:sample-a", "not_fixed")
    _rec("publish_unavailable:general", "not_fixed")
    c = driver.load_circuit()
    check("E4 连续 3 轮无改进 -> 熔断停下",
          c["stopped"] is True and "连续 3 轮无改进" in c["stop_reason"],
          c["stop_reason"])
    driver.cmd_circuit_reset(A())
    _rec("vote_fallback:general", "test_failed", improved=False)
    c = driver.load_circuit()
    check("E5 测试失败 -> 立即熔断停下",
          c["stopped"] is True and "测试失败" in c["stop_reason"],
          c["stop_reason"])
    driver.cmd_circuit_reset(A())
    # 用没修过的报修号：vote_fallback:general 在 E1 已攒了 2 次 attempt，
    # 再记一次 not_fixed 会立即触发“反复修 2 次”熔断（这是符合设计的）。
    _rec("whisper_mismatch:general", "not_fixed")
    _rec("whisper_mismatch:general", "fixed", improved=True)
    c = driver.load_circuit()
    check("E6 修好后连续无改进计数清零",
          c["consecutive_no_improvement"] == 0 and c["stopped"] is False, c)
driver.CIRCUIT_PATH = _orig_circuit
driver.CYCLES_PATH = _orig_cycles
reports.STATE_PATH = _orig_state

# ---------- H. 状态路径隔离回归 ----------
# reports.set_status 曾用 state_path=STATE_PATH 默认参数（定义时绑定），
# 测试重设 reports.STATE_PATH 后仍写真实文件，导致真实报修状态被污染
# （vote_fallback 被置成 rolled_back、whisper_mismatch 被置成 fixed）。
# 此节验证：重设 STATE_PATH 后 set_status 只写新路径，真实文件不动。
real_state_path = reports.STATE_PATH
real_before = (Path(real_state_path).read_text(encoding="utf-8")
               if Path(real_state_path).exists() else "")
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    reports.STATE_PATH = td / "state.json"
    reports.set_status("vote_fallback:general", "fixed", detail="隔离测试")
    tmp = json.loads((td / "state.json").read_text(encoding="utf-8"))
    check("H1 重设 STATE_PATH 后 set_status 写临时文件",
          tmp.get("vote_fallback:general", {}).get("status") == "fixed", tmp)
    real_after = (Path(real_state_path).read_text(encoding="utf-8")
                  if Path(real_state_path).exists() else "")
    check("H2 真实状态文件在隔离测试中未被改动",
          real_after == real_before, "real state changed!")
reports.STATE_PATH = real_state_path

# ---------- G. 前置检查：game_running 的返回值语义 ----------
# 有对局在跑 -> 房间号；无对局在跑 -> False；读列表失败 -> None。
# 服务通时绝不能返回 None（否则 preflight 会把“无对局”误判为“读失败”）。
up = driver.service_up()
gr = driver.game_running()
check("G1 服务通时 game_running 不返回 None（False=无对局，房间号=有对局）",
      (gr is not None) if up else (gr is None),
      {"service_up": up, "game_running": gr})
check("G2 preflight 在服务通、无对局、熔断未触发时通过",
      (driver.preflight()["ok"] is True) if up else True,
      driver.preflight())

# ---------- F. 驱动器 gate 子命令 ----------
r = subprocess.run(
    [sys.executable, "admin_loop/driver.py", "gate", "f3810cd9", "358c4059"],
    capture_output=True, text=True, cwd=str(BASE))
out = json.loads(r.stdout)
check("F1 driver gate run4->run5 输出 fail（与 C5 一致）",
      r.returncode == 1 and out["verdict"] == "fail",
      (r.returncode, out["verdict"]))

# ---------- J. commit/rollback 只动代码、不动对局数据 ----------
# 用临时 git 仓库隔离：绝不在真实 managed 仓库里跑 commit/rollback。
# （教训：cmd_commit 的 git add -A 会提交验证局数据；cmd_rollback 的
#  git clean -fd 会删 saves/；reset --hard 还会还原已跟踪的数据文件。）
_orig_base = driver.BASE
try:
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo"
        repo.mkdir()

        def _g(*a):
            r = subprocess.run(["git", "-C", str(repo), *a],
                               capture_output=True, text=True)
            assert r.returncode == 0, (a, r.stdout, r.stderr)
            return r.stdout.strip()

        _g("init", "-q")
        _g("config", "user.email", "test@local")
        _g("config", "user.name", "test")
        (repo / "agents.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "experience.json").write_text('{"entries": []}\n',
                                              encoding="utf-8")
        (repo / "referee_token.txt").write_text("tok_real\n",
                                                encoding="utf-8")
        (repo / "referee_skill").mkdir()
        (repo / "referee_skill" / "SKILL.md").write_text(
            "lesson 1\nlesson 2\n", encoding="utf-8")
        (repo / "experience_skill").mkdir()
        (repo / "experience_skill" / "SKILL.md").write_text(
            "lesson A\nlesson B\n", encoding="utf-8")
        _g("add", "-A")
        _g("commit", "-qm", "init")
        driver.BASE = repo

        class _C:
            pass

        # --- J1/J2 commit：只提交代码，数据文件留在工作区 ---
        (repo / "agents.py").write_text("x = 2\n", encoding="utf-8")
        (repo / "newmod.py").write_text("y = 1\n", encoding="utf-8")
        (repo / "experience.json").write_text('{"entries": [1]}\n',
                                              encoding="utf-8")
        (repo / "referee_token.txt").write_text("tok_test\n",
                                                encoding="utf-8")
        (repo / "saves").mkdir()
        (repo / "saves" / "room.json").write_text("{}\n", encoding="utf-8")
        (repo / "run_x_transcript.txt").write_text("t\n", encoding="utf-8")
        # 模拟对局自动同步：SKILL.md 只是两行重排，内容未变
        (repo / "referee_skill" / "SKILL.md").write_text(
            "lesson 2\nlesson 1\n", encoding="utf-8")
        (repo / "experience_skill" / "SKILL.md").write_text(
            "lesson B\nlesson A\n", encoding="utf-8")
        _a = _C()
        _a.message = "test commit"
        rc = driver.cmd_commit(_a)
        names = [n for n in
                 _g("show", "--name-only", "--format=", "HEAD").splitlines()
                 if n]
        check("J1 commit 成功且只含代码文件",
              rc == 0 and set(names) == {"agents.py", "newmod.py"}, names)
        st = _g("status", "--porcelain")
        check("J2 commit 后 experience.json/saves/transcript 仍在工作区未提交",
              "experience.json" in st and "saves/" in st
              and "run_x_transcript.txt" in st
              and "referee_token.txt" in st
              and (repo / "saves" / "room.json").exists(), st)
        check("J8 commit 跳过自动同步的 SKILL.md（仅重排、内容未变）",
              "referee_skill/SKILL.md" in st
              and "experience_skill/SKILL.md" in st
              and (repo / "referee_skill" / "SKILL.md").read_text(
                  encoding="utf-8") == "lesson 2\nlesson 1\n", st)

        # --- J3-J7 rollback：只还原代码，数据原样保留 ---
        (repo / "agents.py").write_text("x = 3\n", encoding="utf-8")
        (repo / "newcode2.py").write_text("z = 1\n", encoding="utf-8")
        (repo / "saves" / "room2.json").write_text("{}\n", encoding="utf-8")
        (repo / "experience.json").write_text('{"entries": [1, 2]}\n',
                                              encoding="utf-8")
        rc = driver.cmd_rollback(_C())
        check("J3 rollback 成功", rc == 0, rc)
        check("J4 rollback 还原了代码文件",
              (repo / "agents.py").read_text(encoding="utf-8") == "x = 2\n",
              (repo / "agents.py").read_text(encoding="utf-8"))
        check("J5 rollback 删了补丁新建的代码文件",
              not (repo / "newcode2.py").exists(), "newcode2.py still there")
        check("J6 rollback 保留了未跟踪的对局数据 saves/room2.json",
              (repo / "saves" / "room2.json").exists(), "room2.json gone!")
        check("J7 rollback 保留了已跟踪的数据文件 experience.json 的改动",
              (repo / "experience.json").read_text(encoding="utf-8")
              == '{"entries": [1, 2]}\n',
              (repo / "experience.json").read_text(encoding="utf-8"))
        check("J9 rollback 不动自动同步的 SKILL.md",
              (repo / "referee_skill" / "SKILL.md").read_text(
                  encoding="utf-8") == "lesson 2\nlesson 1\n"
              and (repo / "experience_skill" / "SKILL.md").read_text(
                  encoding="utf-8") == "lesson B\nlesson A\n",
              "SKILL.md changed by rollback!")
finally:
    driver.BASE = _orig_base

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
