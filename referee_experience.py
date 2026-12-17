"""裁判侧跨局教训：每局出错经验里裁判/引擎那一半（只给裁判读）。

与玩家经验库（experience.py）同构，但完全隔离：
- 存储：referee_experience.json（人类可读，append-only，超上限删最旧），
  上限与玩家侧一致（每剧本 30、通用 20）；id 用 R 前缀，与玩家库 E 区分。
- 条目：kind="mistake" 为主；source="game"（对局提炼）或 "compile"（编译教训）。
- 同步：referee_skill/SKILL.md 的「裁判过往教训」章节（自有 markers）。
  章节插在「已习得规则」之前——referee_brain.sync_skill() 在 import 时
  会按 LEARNED_RULES_START 截断重写，插在它后面会被抹掉，插在前面才安全；
  同步只替换自有 markers 之间的内容，绝不碰「已习得规则」区块与正文规则。
- 读取：开局 DM / 目标评审 judge 读最近最多 5 条（本剧本优先），见
  autoplay._load_experience / _review_goals（ws.referee_experience_block）。
  绝不进玩家上下文：CharacterAgent._context 只读 ws.experience_block。
- 防泄漏：与玩家侧同一道 sanitize_entry（experience.py），条目正文与
  evidence 里不得出现任何角色名、私有线索内容、结论句式；教训写成
  不带名字的通用方法，证据只记数字/计数/线索号/房间号。

编译侧：pipeline organize 阶段把 source="compile" 的条目读作 extra_rules
（load_compile_lessons）；写的那端只留接口 record_compile_lesson，
  尚未接入 pipeline verify——verify 是纯检查函数（返回 ok/total，finally
  里清掉草稿数据），把"哪项检查失败 -> 哪条教训"的映射接进去需要先定
  失败分类，见本文件末尾的说明。
"""

import re
from pathlib import Path
from typing import Dict, List, Optional

import experience as _exp

BASE_DIR = Path(__file__).parent
REFEREE_EXPERIENCE_PATH = BASE_DIR / "referee_experience.json"
REFEREE_SKILL_PATH = BASE_DIR / "referee_skill" / "SKILL.md"

# 上限与玩家侧一致（镜像 experience.MAX_*，不另起一套数字）。
MAX_PER_SCRIPT = _exp.MAX_PER_SCRIPT
MAX_GENERAL = _exp.MAX_GENERAL
MAX_BLOCK_ENTRIES = _exp.MAX_BLOCK_ENTRIES
MAX_COMPILE_LESSONS = 5

START_MARKER = "<!-- REFEREE_EXPERIENCE_START -->"
END_MARKER = "<!-- REFEREE_EXPERIENCE_END -->"
CHAPTER_TITLE = "## 裁判过往教训"
LEARNED_HEADING = "## 已习得规则"

REFEREE_BLOCK_HEADER = "（之前对局里总结出的裁判教训，只讲做法，不含本局信息）"


# ---------- 存储（复用 experience 的实现，不另写一份，避免漂移） ----------
def load_store(path=REFEREE_EXPERIENCE_PATH) -> Dict:
    return _exp.load_store(path)


def save_store(data: Dict, path=REFEREE_EXPERIENCE_PATH) -> None:
    _exp.save_store(data, path)


def store_entries(entries, path=REFEREE_EXPERIENCE_PATH, guard=None):
    """写入裁判条目（先过防泄漏检查，再按上限裁最旧的）。返回 (added, dropped)。"""
    return _exp.store_entries(entries, path, guard, id_prefix="R")


def load_entries(script_id, path=REFEREE_EXPERIENCE_PATH) -> List[Dict]:
    return _exp.load_entries(script_id, path)


def sanitize_entry(entry: Dict, guard: Dict) -> tuple:
    return _exp.sanitize_entry(entry, guard)


# ---------- 使用（开局读入，只给裁判侧） ----------
def load_experience_block(script_id, path=REFEREE_EXPERIENCE_PATH) -> str:
    """裁判侧经验块：本剧本 + 通用，最近最多 5 条（本剧本优先）。

    只供 DM / 目标评审 judge 读（ws.referee_experience_block）；
    绝不能放进 CharacterAgent._context（它只读 ws.experience_block）。"""
    return _exp.load_experience_block(script_id, path, header=REFEREE_BLOCK_HEADER)


# ---------- 技能文档同步 ----------
def sync_skill_md(path=REFEREE_EXPERIENCE_PATH,
                  skill_path=REFEREE_SKILL_PATH) -> Optional[Path]:
    """把裁判教训写回 referee_skill/SKILL.md 的「裁判过往教训」章节。

    章节插在「已习得规则」之前（见模块 docstring：插后面会被
    referee_brain.sync_skill() 抹掉）；只替换自有 markers 之间的内容，
    「已习得规则」区块与正文规则部分原样不动。

    读库+写文件全程持 _exp.store_lock（与 store_entries 同一把锁，
    按库路径区分：裁判库与玩家库各用各的 <path>.lock）。"""
    with _exp.store_lock(path):
        data = load_store(path)
        entries = data.get("entries", [])
        lines = [CHAPTER_TITLE, "", START_MARKER,
                 "> 本区块由 `referee_experience.sync_skill_md()` 自动生成，请勿手工编辑。",
                 "> 只写做法、不写答案：不出现角色名、私有线索内容、"
                 "“谁是凶手”类结论；证据只记数字/计数/线索号/房间号。", ""]
        if not entries:
            lines.append("（暂无。跑完一局后由 autoplay 自动提炼写入。）")
        else:
            by_script: Dict[str, List[Dict]] = {}
            for e in entries:
                by_script.setdefault(e.get("script_id") or "general", []).append(e)
            for sid in sorted(by_script):
                lines.append(f"### {sid}（{len(by_script[sid])} 条）")
                for e in by_script[sid]:
                    src = e.get("source") or "game"
                    lines.append(f"- [{e.get('kind')}/{src}] {e.get('text')}")
                lines.append("")
        lines += [END_MARKER, ""]
        block = "\n".join(lines)
        try:
            p = Path(skill_path)
            s = p.read_text(encoding="utf-8") if p.exists() else ""
            if START_MARKER in s and END_MARKER in s:
                pre = s.split(START_MARKER)[0]
                post = s.split(END_MARKER, 1)[1]
                # 去掉旧章节标题，避免每次同步重复叠加
                pre = re.sub(r"(?:\n*\s*" + re.escape(CHAPTER_TITLE) + r"\s*)+$", "",
                             pre).rstrip()
                s = pre + "\n\n" + block + "\n" + post.lstrip("\n")
                # block 末尾已有一个换行，再补一个，与章节之间留空行；
                # post 开头多余的空行由 lstrip 去掉；末尾保持原样
                s = s.rstrip() + "\n"
            elif LEARNED_HEADING in s:
                # 新章节：插在「已习得规则」之前， learned 区块原样不动
                pre, post = s.split(LEARNED_HEADING, 1)
                s = pre.rstrip() + "\n\n" + block + "\n" + LEARNED_HEADING + post
            else:
                s = s.rstrip() + "\n\n" + block if s.strip() else block
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(s, encoding="utf-8")
            return p
        except Exception:
            return None


# ---------- 编译侧 ----------
def load_compile_lessons(path=REFEREE_EXPERIENCE_PATH,
                         max_n: int = MAX_COMPILE_LESSONS) -> List[str]:
    """编译教训：source="compile" 的条目正文，最近最多 5 条。

    供 pipeline organize 阶段读作 extra_rules（见
    sample_d_work/referee_pipeline.py stage_organize）；空库返回 []，
    organize 行为不变。"""
    data = load_store(path)
    lessons = [e.get("text", "").strip()
               for e in reversed(data.get("entries", []))
               if (e.get("source") or "game") == "compile"
               and (e.get("text") or "").strip()]
    seen, out = set(), []
    for t in lessons:
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out[:max_n]


def record_compile_lesson(text: str, evidence=None, room: str = "",
                          path=REFEREE_EXPERIENCE_PATH) -> bool:
    """写一条编译教训（接口，尚未接入 pipeline verify）。

    只做结论句式检查（无 ws 可建完整 guard；调用方给的必须是固定模板
    措辞，不得含角色名、私有线索内容——与玩家侧提炼同一红线）。
    接入条件：pipeline verify 先定"哪项检查失败 -> 哪条教训"的映射，
    再在 stage_verify 的 check() 失败处调用本函数；不要在映射定下来
    之前把模型输出或卡面原文拼进教训。"""
    entry = {"script_id": "general", "room": room,
             "ts": _exp._now_ts(), "kind": "mistake",
             "text": (text or "").strip(),
             "evidence": evidence or {}, "source": "compile"}
    ok, _why = _exp.sanitize_entry(
        entry, {"killer_names": [], "all_names": [],
                "private_names": [], "private_frags": []})
    if not ok:
        return False
    added, _dropped = store_entries([entry], path)
    return added > 0
