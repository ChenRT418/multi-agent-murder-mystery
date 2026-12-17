#!/usr/bin/env python3
"""记录器去重 + 截图器阶段跟踪测试。

record_game.py / shoot_game.py 都是带命令行参数的独立脚本（import 时会
parse_args），测试里先改 sys.argv 再 import；跑完把 JSONL/TXT 指到临时文件。
"""
import json
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
TOOLS = BASE / "tools"
sys.path.insert(0, str(TOOLS))

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


TMP = Path(tempfile.mkdtemp(prefix="tools_test_"))

# ---------- record_game：(seq, 内容哈希) 去重 ----------
sys.argv = ["record_game.py", "--rid", "t", "--token", "t",
            "--out", "tools_test_tmp", "--state-dir", str(TMP / "state")]
import record_game as rg

rg.JSONL = TMP / "t_transcript.jsonl"
rg.TXT = TMP / "t_transcript.txt"
rg.seen = set()
rg.seen_seqs = set()


def _rec(seq, kind, text, **data):
    return {"seq": seq, "kind": kind, "text": text, "data": data or {}}


r1 = _rec(151, "check", "【角色06·核对】路线：消防梯。",
          speaker="角色06", agent="gu_dong", to="all")
check("R1 同一条记录收下", rg.append_rec(r1) is True)
check("R1b 同 seq 同内容去重", rg.append_rec(dict(r1)) is False)
r2 = _rec(151, "check", "【角色06·核对】路线：从301窗户爬进401。",
          speaker="角色06", agent="gu_dong", to="all")
check("R2 同 seq 不同内容收下", rg.append_rec(r2) is True)
lines = (TMP / "t_transcript.jsonl").read_text(encoding="utf-8").splitlines()
check("R2b jsonl 有两条", len(lines) == 2, lines)
stored = [json.loads(x) for x in lines]
check("R2c 重放版带 replayed 标记",
      stored[0].get("replayed") is None and stored[1].get("replayed") is True,
      stored)
check("R2d txt 里重放版有【续跑重放】",
      "【续跑重放】" in (TMP / "t_transcript.txt").read_text(encoding="utf-8"))
# 横幅：服务器已声明 resumed 的记录是新记录，同 seq 撞号也不打重放标记
rb_old = _rec(152, "system", "旧的第 152 条", to="all")
check("R2e 横幅前置版本收下", rg.append_rec(rb_old) is True)
rb = _rec(152, "system", "🔄 断点续跑：从第 2 轮公聊阶段继续",
          resumed=True, resume_round=2, resume_phase="public_chat")
check("R2f 横幅同 seq 不同内容收下", rg.append_rec(rb) is True)
lines = (TMP / "t_transcript.jsonl").read_text(encoding="utf-8").splitlines()
stored = [json.loads(x) for x in lines]
banner_stored = [s for s in stored if (s.get("data") or {}).get("resumed") is True]
check("R2g 横幅不带 replayed 标记",
      len(banner_stored) == 1 and banner_stored[0].get("replayed") is None,
      banner_stored)
txt_lines = (TMP / "t_transcript.txt").read_text(encoding="utf-8").splitlines()
bi = next(i for i, ln in enumerate(txt_lines) if "断点续跑" in ln)
check("R2h 横幅所在 txt 块无【续跑重放】",
      "【续跑重放】" not in txt_lines[bi - 1], txt_lines[bi - 1])
# load_seen 重建后：已存版本去重，第三版内容收下
rg.seen = set()
rg.seen_seqs = set()
rg.load_seen()
check("R3 load_seen 后同内容去重", rg.append_rec(dict(r1)) is False)
check("R3b load_seen 后已存版本去重", rg.append_rec(dict(r2)) is False)
r3 = _rec(151, "check", "【角色06·核对】路线：第三版。",
          speaker="角色06", agent="gu_dong", to="all")
check("R3c load_seen 后第三版内容收下", rg.append_rec(r3) is True)
# 乱序到达：后到的更小 seq 不丢
check("R4 乱序小 seq 收下",
      rg.append_rec(_rec(150, "speech", "hi", speaker="角色06", to="all")) is True)
check("R4b 乱序后同内容去重",
      rg.append_rec(_rec(150, "speech", "hi", speaker="角色06", to="all")) is False)
# key 稳定：落盘读回的记录算出的键和原来一致
check("R5 _record_key 落盘往返稳定",
      rg._record_key(json.loads(lines[0])) == rg._record_key(r1))
# 无 seq 的记录不收
check("R6 无 seq 不收", rg.append_rec({"kind": "system", "text": "x"}) is False)

# ---------- shoot_game：PhaseTracker ----------
sys.argv = ["shoot_game.py", "--rid", "t", "--token", "t",
            "--shot-dir", "tools_test_shots", "--state-file", str(TMP / "state.json")]
import shoot_game as sg

tr = sg.PhaseTracker()
s, rp, k1 = tr.take("search", 2, 0)
check("S1 新阶段拍", s is True and rp is False, (s, rp))
s, rp, k2 = tr.take("search", 2, 0)
check("S2 同阶段同代次不拍", s is False, (s, rp))
s, rp, k3 = tr.take("public_chat", 2, 0)
check("S3 前进的阶段拍且不是重放", s is True and rp is False, (s, rp))
s, rp, k4 = tr.take("search", 2, 0)
check("S4 阶段倒退拍且标重放", s is True and rp is True, (s, rp))
check("S4b 倒退后 key 不同", k4 != k3 and k4 != k1, (k1, k3, k4))
# meta 中断后回到已拍阶段
tr2 = sg.PhaseTracker()
tr2.take("public_chat", 2, 0)
tr2.mark_meta_failed()
s, rp, k5 = tr2.take("public_chat", 2, 1)
check("S5 中断后同阶段重拍", s is True and rp is True, (s, rp))
# resume_count 变化 + 前进的阶段：拍，不标重放
tr3 = sg.PhaseTracker()
tr3.take("search", 2, 0)
s, rp, k6 = tr3.take("public_chat", 2, 1)
check("S6 续跑后新阶段拍且不标重放", s is True and rp is False, (s, rp))
# 投票 key 按代次分开
tr4 = sg.PhaseTracker()
_, _, ka = tr4.take("vote", 3, 0)
tr4.mark_meta_failed()
_, _, kb = tr4.take("vote", 3, 1)
check("S7 投票重放 key 不同", ka != kb, (ka, kb))
# meta 中断但阶段正常前进：照常拍，不误标重放
tr5 = sg.PhaseTracker()
tr5.take("search", 2, 0)
tr5.mark_meta_failed()
s, rp, k7 = tr5.take("public_chat", 2, 0)
check("S8 中断后前进的阶段拍且不标重放", s is True and rp is False, (s, rp))

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
