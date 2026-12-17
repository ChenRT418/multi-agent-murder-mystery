"""手册编译器：DM 手册/组织者手册 → 流程数据库。

分工原则（重要）
----------------
能靠规则做到的，就不花模型的 token：
  · **线索**  → `doc_clue_split`（按编号/阶段切，准确率高、零调用）
  · **流程**  → LLM（轮次、阶段、DM 发言、物料、投票、公共任务）
  · **角色**  → LLM（仅有角色章节时）

产出统一写入 `script_db`（status=draft），并把"AI 拿不准、需人工确认"的点
写进 `compile_log`，由前端确认页逐条核对——这就是「AI 编译 + 人工确认」。

调用预算：一次编译 2~3 次模型调用（流程 / 角色 / 可选的补漏），
用 MODEL_ANSWER（理解型）而不是 flash，因为要读懂条件分支。
"""
import json
import re
from typing import Dict, List, Optional, Tuple

import doc_clue_split

# 编译时给模型看的手册文本上限（超出部分记 compile_log，避免静默丢失）
MAX_MANUAL_CHARS = 24000

PHASES = {"read", "search", "public_chat", "private_chat", "vote"}
ACTIONS = {"speak", "give_clue", "show_asset", "public_task", "vote", "custom"}

FLOW_SYS = """你在把一本「剧本杀 DM/组织者手册」编译成结构化的游戏流程 JSON。

只做抽取，不要创作。输出：
{
  "name": "剧本名",
  "rounds": 整数,
  "player_count": 整数,
  "killer_count": 整数,
  "steps": [
    {"round": 1, "phase": "read", "action_type": "speak", "payload": {"text": "DM 开场白（尽量用原文）"}},
    {"round": 1, "phase": "search", "action_type": "give_clue", "payload": {"clue": "线索编号或名称", "to": "all"}},
    {"round": 1, "phase": "search", "action_type": "show_asset", "payload": {"name": "地图", "type": "map"}},
    {"round": 1, "phase": "search", "action_type": "public_task", "payload": {"text": "找出变态淫魔"}}
  ],
  "assets": [{"type": "map|prop|audio|photo|npc", "round": 1, "name": "名称", "trigger": "phase_start"}],
  "vote_rounds": [1, 2, 3, 4],
  "notes": ["需要人工确认的地方"]
}

硬性要求：
1. phase 只能是 read / search / public_chat / private_chat / vote；
2. action_type 只能是 speak / give_clue / show_asset / public_task / vote / custom；
3. DM 发言用原文，可删减口语但**不得改变事实**；
4. 遇到「若玩家盘出X则…」「如果…则…」这类条件分支，**不要自作主张**，
   写进 notes 让人工确认；
5. 不要编造手册里没有的线索、角色或环节；
6. 数字（轮数、人数、凶手数）只从原文读，读不到就填 0。"""

ROLE_SYS = """你在从剧本杀手册里抽取「角色清单」。

输出 JSON：
{"characters": [{"id": "英文或拼音缩写", "name": "角色名", "identity": "killer/civilian",
                 "secret": "一句话秘密（无则空）", "script": "该角色的剧本要点（无则空）"}]}

要求：
1. 只抽手册里明确列出的玩家角色，不抽 NPC（除非手册说 NPC 由玩家扮演）；
2. identity 只有真凶填 killer，其余填 civilian；
3. 拿不准的秘密留空，不要编造；
4. id 用简短英文/拼音，不要中文。"""

# 剧本分类词表（只许用这些 tag）
TAG_VOCAB = ["阵营", "推理", "情感", "欢乐", "恐怖", "悬疑", "机制", "还原"]

TAG_SYS = """你是剧本分类器。给下面这本剧本杀打 1-3 个分类标签。
只输出一个 JSON 对象：{"tags": ["推理", "悬疑"]}，不要任何解释。
标签只能从这个词表里选：阵营、推理、情感、欢乐、恐怖、悬疑、机制、还原。
拿不准就少打，不要编造词表外的标签。"""

# 关键词规则兜底：tag -> 触发词（LLM 打不上时用；也是 YAML 编译的离线打标路径）
_TAG_RULES = [
    ("推理", ("凶手", "推理", "密室")),
    ("情感", ("情感", "爱情", "亲情")),
    ("欢乐", ("欢乐", "搞笑")),
    ("恐怖", ("恐怖", "惊悚")),
    ("悬疑", ("悬疑",)),
    ("阵营", ("阵营", "角色23", "内鬼")),
    ("机制", ("机制",)),
    ("还原", ("还原",)),
]


def rule_tags(text: str) -> List[str]:
    """纯规则打标（零模型调用）：按词表顺序返回命中 1-3 个 tag。"""
    body = text or ""
    out = [tag for tag, kws in _TAG_RULES if any(k in body for k in kws)]
    return out[:3]


async def suggest_tags(text: str, llm_client=None) -> List[str]:
    """先走 LLM（MODEL_FAST，便宜）打标并校验进词表，拿不到就走关键词规则兜底。"""
    try:
        import llm as _llm
        fast = _llm.resolve_agent("compile").fast_model or getattr(_llm, "MODEL_FAST", "qwen3.8-flash")
        r = await _ask_json(llm_client, TAG_SYS, (text or "")[:4000], model=fast)
        tags = [t for t in (r.get("tags") or []) if t in TAG_VOCAB][:3]
        if tags:
            return tags
    except Exception:
        pass
    return rule_tags(text)


def _parse_json(text: str) -> Dict:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    m = re.search(r"\{[\s\S]*\}", t)
    if not m:
        return {}
    try:
        d = json.loads(m.group(0))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


async def _ask_json(llm_client, sys_prompt: str, user: str, model: Optional[str] = None) -> Dict:
    """一次结构化调用；失败返回 {}，绝不阻断编译。"""
    try:
        import llm as _llm
        if llm_client is None:
            llm_client = _llm.client
        prof = _llm.resolve_agent("compile")
        r = await llm_client.chat.completions.create(
            model=model or prof.model or getattr(_llm, "MODEL_ANSWER", "qwen3.7-plus"),
            messages=[{"role": "system", "content": sys_prompt},
                      {"role": "user", "content": user}],
            temperature=prof.temperature if prof.temperature is not None else 0.1,
            max_tokens=prof.max_tokens or 4000,
            response_format={"type": "json_object"})
        return _parse_json(r.choices[0].message.content or "")
    except Exception:
        return {}


def _norm_phase(p: str) -> str:
    p = (p or "").strip().lower()
    alias = {"搜证": "search", "调查": "search", "公聊": "public_chat",
             "私聊": "private_chat", "投票": "vote", "读本": "read",
             "阅读": "read", "指认": "vote"}
    p = alias.get(p, p)
    return p if p in PHASES else "search"


def _norm_action(a: str) -> str:
    a = (a or "").strip().lower()
    alias = {"发言": "speak", "播报": "speak", "发线索": "give_clue",
             "展示": "show_asset", "物料": "show_asset",
             "公共任务": "public_task", "投票": "vote"}
    a = alias.get(a, a)
    return a if a in ACTIONS else "custom"


async def compile_manual(text: str, script_id: str, db,
                         script_name: str = "", llm_client=None,
                         source_file: str = "", header: str = "") -> Dict:
    """手册文本 → 流程数据库（draft）。返回编译报告。

    返回：
      {ok, script_id, format, clues, steps, assets, characters,
       notes, truncated, stats}
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "reason": "手册文本为空"}

    truncated = False
    body = text
    if len(body) > MAX_MANUAL_CHARS:
        body = body[:MAX_MANUAL_CHARS]
        truncated = True

    # ---------- 1) 线索：规则抽取（零调用）----------
    fmt, clues = doc_clue_split.split_doc_auto(body, header=header or None)
    if fmt == "unknown":
        # 规则认不出就退回全文给模型，也没有更好的办法
        clues = {}

    # ---------- 2) 流程：LLM 抽取 ----------
    flow = await _ask_json(llm_client, FLOW_SYS, body)
    name = flow.get("name") or script_name or script_id
    rounds = int(flow.get("rounds") or 0) or (max([int(c.get("dm", {}).get("round") or 1)
                                                  for c in clues.values()] + [1]) if clues else 4)
    player_count = int(flow.get("player_count") or 0)
    killer_count = int(flow.get("killer_count") or 0)
    steps = flow.get("steps") or []
    assets = flow.get("assets") or []
    vote_rounds = flow.get("vote_rounds") or []
    notes: List[str] = list(flow.get("notes") or [])

    # ---------- 3) 角色：LLM 抽取（可选）----------
    chars: List[Dict] = []
    if "角色" in body or "人物" in body:
        rc = await _ask_json(llm_client, ROLE_SYS, body)
        chars = rc.get("characters") or []

    # ---------- 3b) 分类 tag：流程抽取后打标 ----------
    tags = await suggest_tags(body, llm_client)

    # ---------- 4) 入库（幂等：先清空旧派生数据）----------
    db.reset_script_data(script_id)
    db.upsert_script(script_id, name, source_file=source_file,
                     player_count=player_count or len(chars),
                     killer_count=killer_count,
                     rounds=rounds,
                     meta={"format": fmt, "notes": notes, "mode": "auto",
                           "rules": (flow.get("rules") or {})},
                     status="draft", tags=tags)

    # 线索
    for cid, c in clues.items():
        dm = c.get("dm") or {}
        batch = int(dm.get("round") or 1)
        db.add_clue(script_id, cid, c.get("name") or cid,
                    content=c.get("doc") or c.get("desc") or "",
                    source=c.get("place"), batch=batch,
                    visibility=c.get("vis") or "public",
                    holder_rule=(c.get("holder") or dm.get("to") or "all"),
                    is_internal=bool(c.get("internal")),
                    extra={"desc": c.get("desc", ""), "camp_change": c.get("camp_change")})
        if not dm.get("on_request"):
            db.add_step(script_id, "give_clue", batch, "search", 10,
                        {"clue": cid, "to": dm.get("to") or c.get("holder") or "all"},
                        note="规则抽取的线索发放")

    # 流程步骤
    for i, st in enumerate(steps):
        r = int(st.get("round") or 1)
        ph = _norm_phase(st.get("phase"))
        at = _norm_action(st.get("action_type"))
        payload = st.get("payload") or {}
        db.add_step(script_id, at, r, ph, i, payload, note="LLM 抽取")

    # 物料
    for a in assets:
        db.add_asset(script_id, a.get("type") or "prop", a.get("name") or "",
                     round=int(a.get("round") or 1),
                     trigger=a.get("trigger") or "phase_start",
                     payload={"raw": a})

    # 角色（身份 + 剧本）
    for c in chars:
        rid = (c.get("id") or "").strip()
        if not rid:
            continue
        ident = (c.get("identity") or "civilian").strip().lower()
        if ident not in ("killer", "civilian", "npc", "ai_killer"):
            ident = "civilian"
        db.add_character(script_id, rid, name=c.get("name") or rid,
                         identity=ident, secret=(c.get("secret") or "").strip(),
                         background=(c.get("background") or "").strip())
        content = (c.get("script") or "").strip()
        if content:
            db.add_role_script(script_id, rid, 1, content_md=content,
                               tasks_md="", status="draft")

    # 投票
    vs = [int(x) for x in vote_rounds if str(x).isdigit()] or list(range(1, rounds + 1))
    for r in vs:
        db.set_vote_rule(script_id, r, enabled=True)

    # 默认模块
    for mid, params in (("clock", {"round_time_limit": 180}),
                        ("round", {"rounds": rounds}), ("clue_pool", {}),
                        ("search", {"action_points": 0}), ("chat", {"chat_rounds": 2}),
                        ("whisper", {"private_time_limit": 120}), ("ask", {"ask_times": 2}),
                        ("vote", {}), ("script_grant", {}), ("score", {})):
        db.set_module(script_id, mid, True, params)

    # ---------- 5) 编译日志（人工确认清单）----------
    db.log(script_id, f"手册编译：格式 {fmt}，线索 {len(clues)} 条"
                      f"（规则抽取），步骤 {len(steps)} 条，物料 {len(assets)} 条", "info")
    if truncated:
        db.log(script_id, f"手册超过 {MAX_MANUAL_CHARS} 字，仅编译前 {MAX_MANUAL_CHARS} 字，"
                          f"请人工补全剩余部分", "warn")
    if not clues:
        db.log(script_id, "规则未能识别线索格式，线索需人工录入或改用图片切卡", "warn")
    if not steps:
        db.log(script_id, "模型未抽出流程步骤，请人工确认手册是否含流程章节", "warn")
    for n in notes:
        db.log(script_id, f"需人工确认：{n}", "confirm")
    db.log(script_id, "编译完成，状态 draft —— 请逐条核对后 confirm", "confirm")

    return {
        "ok": True, "script_id": script_id, "format": fmt,
        "name": name, "rounds": rounds, "tags": tags,
        "clues": len(clues), "steps": len(steps), "assets": len(assets),
        "characters": len(chars), "notes": notes, "truncated": truncated,
        "stats": db.stats(script_id),
    }