"""白名单：只有纯 bug 修复能走自动部署。

判定 = fixer 申报类别 + diff 机械检查（两者都要通过）。
- 纯 bug 修复（auto）：解析/映射/兜底逻辑、计数与持久化、越界与空值、
  崩溃修复、测试专用改动。
- 需人批（needs_human）：提示词文本、模型参数（温度/top_p/模型选择）、
  玩法规则（轮次/投票时机/线索分发/公开阈值）、经验与裁判教训文本、
  新功能、referee_rules.yaml。
diff 检查只扫增删行（以 + / - 开头，不含 +++ / --- 文件头），是启发式；
最终由驱动 agent 复核 diff 后定，检查器只负责拦下明显越界的改动。
"""
import re

# （正则，说明）：diff 增删行里命中即标记需人批。
SENSITIVE_PATTERNS = [
    (r"temperature|top_p", "模型参数"),
    (r"model_for|MODEL_FAST|MODEL_ANSWER|MODEL_VL", "模型选择"),
    (r"sys_prompt|user_text", "提示词文本"),
    (r"referee_rules\.yaml", "裁判规则文件"),
    (r"MISTAKE_TEXTS", "教训文本"),
    (r"vote_hint|private_time_limit|round_time_limit", "玩法参数"),
    (r"search_times|chat_rounds|ask_times", "对局流程参数"),
]

AUTO_CATEGORIES = ("bugfix",)
NEEDS_HUMAN_CATEGORIES = ("prompt", "gameplay", "feature", "lesson", "other")


def check_diff(diff_text):
    """扫 diff 的增删行：返回命中的敏感项列表（空 = 没扫到越界改动）。"""
    flags = []
    changed_lines = []
    for line in (diff_text or "").splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith(("+", "-")):
            changed_lines.append(line[1:])
    blob = "\n".join(changed_lines)
    for pat, label in SENSITIVE_PATTERNS:
        if re.search(pat, blob):
            flags.append(label)
    return sorted(set(flags))


def classify(declared, diff_text):
    """综合判定：返回 (auto_ok, reasons)。"""
    reasons = []
    if declared not in AUTO_CATEGORIES:
        reasons.append(f"申报类别不是纯 bug 修复：{declared}")
    flags = check_diff(diff_text)
    if flags:
        reasons.append("diff 命中敏感改动：" + "、".join(flags))
    return (not reasons), reasons
