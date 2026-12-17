"""指标关卡：修前/修后对比，任一指标退化即不通过。

坏指标（越低越好）：fallback_votes、misjudgments、safe_lines、
whisper_mismatch、whisper_ask_mismatch、llm_errors。
好指标（越高越好）：public_clues。
结局与目标复盘只作参考，不进关卡——单局输赢与目标数受结局与模型裁判
波动影响大，不能作为修好/修坏的判据。
缺失值（None，如老局没有 stats 文件）跳过该项，不算退化也不算通过。
单局方差大：关卡是信号，不是证明——驱动器把它记下来，熔断器负责
处理连续不通过的情况。
"""
BAD_METRICS = ["fallback_votes", "misjudgments", "safe_lines",
               "whisper_mismatch", "whisper_ask_mismatch", "llm_errors"]
GOOD_METRICS = ["public_clues"]


def compare(before, after):
    """对比两局指标。返回 {"verdict": "pass"/"fail", "details": {...}}。"""
    details = {}
    for m in BAD_METRICS:
        b, a = before.get(m), after.get(m)
        if b is None or a is None:
            details[m] = {"before": b, "after": a, "delta": None,
                          "ok": True, "skipped": True}
        else:
            details[m] = {"before": b, "after": a, "delta": a - b,
                          "ok": a <= b, "skipped": False}
    for m in GOOD_METRICS:
        b, a = before.get(m), after.get(m)
        if b is None or a is None:
            details[m] = {"before": b, "after": a, "delta": None,
                          "ok": True, "skipped": True}
        else:
            details[m] = {"before": b, "after": a, "delta": a - b,
                          "ok": a >= b, "skipped": False}
    verdict = all(d["ok"] for d in details.values())
    return {"verdict": "pass" if verdict else "fail", "details": details}
