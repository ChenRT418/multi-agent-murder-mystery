"""评分模块：对 **AI 角色** 的表现打分（仅主持人可见）。

设计原则
--------
1. **能算的用规则，算不出的才调模型**：
   推理准确性 / 线索运用 / 参与度 / 任务达成 → 纯规则，零 token；
   角色扮演（是否 OOC）→ 可选 LLM，默认关闭（省成本）。
2. **可解释**：每个维度都带判据（引用了哪句发言、投了谁），不给你一个黑箱分数。
3. **仅主持人可见**：评分写 `score_cards` 表，API 需要裁判令牌；不推给玩家。

维度与权重（未评的维度不参与加权）
--------------------------------
    推理准确性 30%   投票是否命中真凶 / 是否识别阵营
    线索运用   25%   发言里引用了多少已公开线索
    参与度     20%   发言与质询的量
    任务达成   15%   剧本 goals 是否达成（需 goal_review 结果）
    角色扮演   10%   可选 LLM 评估，未启用时不计权重
"""
from typing import Dict, List, Optional, Tuple

WEIGHTS = {
    "推理": 0.30,
    "线索": 0.25,
    "参与": 0.20,
    "任务": 0.15,
    "扮演": 0.10,
}


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def _clue_keywords(ws) -> List[Tuple[str, str]]:
    """公开线索的 (cid, 关键词) —— 用线索名做主关键词。"""
    out = []
    for cid in ws.public_clues:
        c = ws.clues.get(cid) or {}
        name = (c.get("name") or "").strip()
        if name:
            out.append((cid, name))
    return out


def rule_scores(ws, result: Optional[Dict] = None) -> List[Dict]:
    """纯规则评分，零模型调用。返回每个 AI 角色的评分卡。"""
    result = result or ws.result or {}
    killers = set(result.get("killers") or ws.killer_ids())
    voted = result.get("voted")
    voted_list = result.get("voted_list") or ([voted] if voted else [])
    caught = bool(result.get("caught"))
    public_kw = _clue_keywords(ws)

    # 每人发言（按角色名匹配 global_chat_history）
    speeches: Dict[str, List[str]] = {}
    for item in ws.global_chat_history or []:
        sp = item.get("speaker") or ""
        speeches.setdefault(sp, []).append(item.get("content") or "")

    # 任务达成（来自 goal_review 的 items，格式：{character, goal, done, reason}）
    goal_map: Dict[str, List[Dict]] = {}
    for g in (getattr(ws, "goal_results", []) or []):
        goal_map.setdefault(g.get("character") or "", []).append(g)

    max_speeches = max([len(v) for v in speeches.values()] + [1])
    cards: List[Dict] = []

    for cid, info in (ws.agents or {}).items():
        name = info.get("name") or cid
        my_speeches = speeches.get(name, [])
        my_vote = (ws.votes or {}).get(cid)
        ballots = getattr(ws, "ballots", None) or {}
        if ballots:
            # 多票制：赞成集合 = 各表决里投了 yes 的被提名人
            my_targets = {n for n, vs in ballots.items() if vs.get(cid)}
        else:
            my_targets = {my_vote} if my_vote else set()

        # ---- 推理准确性（凶手改评"隐藏质量"，标准不同）----
        is_killer = cid in killers
        yes_heads = None  # 凶手卡：赞成投出凶手的人头数（加权票之外，供展示）
        if is_killer:
            if ballots:
                w = getattr(ws, "vote_weights", None) or {}
                votes_against = sum(w.get(v, 1)
                                    for v, y in ballots.get(cid, {}).items() if y)
                total_v = max(1, sum(w.get(v, 1) for v in ballots.get(cid, {})))
                yes_heads = sum(1 for v in ballots.get(cid, {}).values() if v)
            else:
                votes_against = sum(1 for v in (ws.votes or {}).values() if v == cid)
                total_v = max(1, len(ws.votes or {}))
                yes_heads = votes_against
            _w_txt = (f"{votes_against}/{total_v} 票（{yes_heads} 人）"
                      if votes_against != yes_heads
                      else f"{votes_against}/{total_v} 人")
            if cid in voted_list:
                s_reason = 20.0
                r_reason = f"作为凶手被投出（{_w_txt}指认）"
            else:
                s_reason = _clamp(100.0 - votes_against / total_v * 60)
                r_reason = (f"作为凶手成功隐藏，仅 {_w_txt}怀疑"
                            if votes_against else "作为凶手全程未被怀疑")
        elif my_targets & killers:
            hit = sorted(my_targets & killers)[0]
            s_reason, r_reason = 100.0, f"投票命中真凶（{name}→{_pname(ws, hit)}）"
        elif caught:
            t = sorted(my_targets)[0]
            s_reason, r_reason = 55.0, f"投给了非真凶（{_pname(ws, t)}），但真凶已被投出"
        elif my_targets and any(_is_ghost(ws, t) for t in my_targets):
            t = sorted(my_targets)[0]
            s_reason, r_reason = 45.0, f"投给了鬼阵营（{_pname(ws, t)}）"
        elif my_targets:
            real = next(iter(killers), None)
            t = sorted(my_targets)[0]
            s_reason, r_reason = 25.0, f"投错（{_pname(ws, t)}），真凶 {_pname(ws, real)} 逃脱"
        else:
            s_reason, r_reason = 0.0, "没有投票"

        # ---- 线索运用 ----
        cited = set()
        for text in my_speeches:
            for cid2, kw in public_kw:
                if kw and kw in text:
                    cited.add(cid2)
        denom = max(1, min(5, len(public_kw)))
        s_clue = _clamp(len(cited) / denom * 100)
        r_clue = (f"发言引用了 {len(cited)} 条公开线索（共 {len(public_kw)} 条公开）"
                  if public_kw else "本局没有公开线索可引用")

        # ---- 参与度 ----
        asked = len([a for a in (ws.asks or []) if a.get("asker") == cid])
        s_part = _clamp((len(my_speeches) / max_speeches) * 80 + min(asked, 2) * 10)
        r_part = f"公聊 {len(my_speeches)} 条 / 质询 {asked} 次"

        # ---- 任务达成 ----
        my_goals = goal_map.get(cid) or goal_map.get(name) or []
        if my_goals:
            done = sum(1 for g in my_goals if g.get("done"))
            s_task = _clamp(done / max(1, len(my_goals)) * 100)
            r_task = f"任务达成 {done}/{len(my_goals)}"
        else:
            s_task, r_task = None, "未做任务判定"

        cards.append({
            "role_id": cid, "name": name,
            "dims": {"推理": round(s_reason, 1), "线索": round(s_clue, 1),
                     "参与": round(s_part, 1),
                     "任务": (round(s_task, 1) if s_task is not None else None)},
            "reasons": {"推理": r_reason, "线索": r_clue, "参与": r_part, "任务": r_task},
            "raw": {"speeches": len(my_speeches), "cited_clues": len(cited),
                    "vote": my_vote, "asked": asked, "yes_heads": yes_heads},
        })

    for c in cards:
        c["total"] = _weighted_total(c["dims"])
    # 直接带名次返回：避免调用方忘了 rank() 导致落库 rank=0
    return rank(cards)


def _pname(ws, cid: Optional[str]) -> str:
    if not cid:
        return "无人"
    return (ws.agents.get(cid) or {}).get("name", cid)


def _is_ghost(ws, cid: str) -> bool:
    try:
        return ws.camp_of(cid) == "ghost"
    except Exception:
        return False


def _weighted_total(dims: Dict[str, Optional[float]]) -> float:
    num = den = 0.0
    for k, w in WEIGHTS.items():
        v = dims.get(k)
        if v is None:
            continue
        num += float(v) * w
        den += w
    return round(num / den, 1) if den else 0.0


async def llm_roleplay_score(ws, llm_client=None, model: Optional[str] = None) -> Dict[str, Dict]:
    """可选：让模型评估"角色扮演像不像、有没有 OOC"。默认不调用。

    返回 {role_id: {"score": 0-100, "reason": "..."}}；失败返回 {}。
    """
    try:
        import llm as _llm
        if llm_client is None:
            llm_client = _llm.client
        lines = []
        for cid, info in (ws.agents or {}).items():
            name = info.get("name") or cid
            mine = [i.get("content") for i in (ws.global_chat_history or [])
                    if i.get("speaker") == name][:8]
            if not mine:
                continue
            lines.append(f"【{name}】人设：{(info.get('background') or '')[:60]}\n"
                         f"发言：{' / '.join(mine)[:400]}")
        if not lines:
            return {}
        sys_p = ("你在给剧本杀 AI 角色的「扮演质量」打分（0-100）。"
                 "看是否符合人设、是否自然口语、有无出戏或复述剧本痕迹。"
                 "只输出 JSON：{\"scores\":[{\"name\":\"角色名\",\"score\":85,\"reason\":\"一句话\"}]}")
        prof = _llm.resolve_agent("admin")
        r = await llm_client.chat.completions.create(
            model=model or prof.model or getattr(_llm, "MODEL_FAST", "qwen3.8-flash"),
            messages=[{"role": "system", "content": sys_p},
                      {"role": "user", "content": "\n\n".join(lines)}],
            temperature=prof.temperature if prof.temperature is not None else 0.1,
            max_tokens=prof.max_tokens or 1200,
            response_format={"type": "json_object"})
        import json, re
        t = (r.choices[0].message.content or "").strip()
        m = re.search(r"\{[\s\S]*\}", t)
        data = json.loads(m.group(0)) if m else {}
        out = {}
        for it in data.get("scores") or []:
            nm = it.get("name")
            if not nm:
                continue
            for cid, info in (ws.agents or {}).items():
                if (info.get("name") or cid) == nm:
                    out[cid] = {"score": _clamp(float(it.get("score") or 0)),
                                "reason": it.get("reason") or ""}
                    break
        return out
    except Exception:
        return {}


def merge_roleplay(cards: List[Dict], roleplay: Dict[str, Dict]) -> List[Dict]:
    """把 LLM 扮演分合并进评分卡，并重算总分。"""
    for c in cards:
        rp = roleplay.get(c["role_id"])
        if rp:
            c["dims"]["扮演"] = round(rp["score"], 1)
            c["reasons"]["扮演"] = rp.get("reason") or ""
            c["total"] = _weighted_total(c["dims"])
    return cards


def rank(cards: List[Dict]) -> List[Dict]:
    """按总分排序并加名次。"""
    ordered = sorted(cards, key=lambda c: c.get("total") or 0, reverse=True)
    for i, c in enumerate(ordered, 1):
        c["rank"] = i
    return ordered


def manual_scores(ws) -> List[Dict]:
    """手册计分（东方之星号）：与通用 0–100 分并行，不进 total、不参与排名。

    配置在 ws.script_meta["manual_scoring"]：
    {civilian: {trust, suspect, accused, correct, method},
     killer: {base, trust, accused, most_accused},
     method_keywords: [...], method_min_hits: 2}
    平民：10·信任 − 10·怀疑 − 20·被指证 + 50·指证对 + 50·手法；
    凶手：100 + 20·信任 − 20·被指证 − 20·被最多指证。
    被指证按终轮提名（ws.votes）计；手法按书面陈述 method 关键词命中数计。
    返回 [{role_id, name, score, breakdown}]；无配置时 []。
    """
    cfg = (getattr(ws, "script_meta", None) or {}).get("manual_scoring") or {}
    if not cfg:
        return []
    killers = set(ws.killer_ids())
    trust_votes = getattr(ws, "trust_votes", None) or {}
    t_count: Dict[str, int] = {}
    s_count: Dict[str, int] = {}
    for v in trust_votes.values():
        t = (v or {}).get("trust")
        s = (v or {}).get("suspect")
        if t:
            t_count[t] = t_count.get(t, 0) + 1
        if s:
            s_count[s] = s_count.get(s, 0) + 1
    votes = getattr(ws, "votes", None) or {}
    accused_count: Dict[str, int] = {}
    for t in votes.values():
        if t:
            accused_count[t] = accused_count.get(t, 0) + 1
    max_accused = max(accused_count.values()) if accused_count else 0
    keywords = cfg.get("method_keywords") or []
    min_hits = int(cfg.get("method_min_hits") or 2)
    method_ok: Dict[str, bool] = {}
    for rec in (getattr(ws, "written_statements", None) or []):
        cid = rec.get("reporter")
        method = rec.get("method") or ""
        hits = {kw for kw in keywords if kw and kw in method}
        method_ok[cid] = len(hits) >= min_hits
    out: List[Dict] = []
    for cid, info in (ws.agents or {}).items():
        name = info.get("name") or cid
        if cid in killers:
            k = cfg.get("killer") or {}
            base = int(k.get("base") or 0)
            t = t_count.get(cid, 0)
            a = accused_count.get(cid, 0)
            top = 1 if (a and a == max_accused) else 0
            score = base + int(k.get("trust") or 0) * t \
                + int(k.get("accused") or 0) * a \
                + int(k.get("most_accused") or 0) * top
            breakdown = [f"基础分 {base}"]
            if t:
                breakdown.append(f"信任票 {t} 张 {int(k.get('trust') or 0) * t:+d}")
            if a:
                breakdown.append(f"被指证 {a} 次 {int(k.get('accused') or 0) * a:+d}")
            if top:
                breakdown.append(f"被最多指证 {int(k.get('most_accused') or 0):+d}")
        else:
            c = cfg.get("civilian") or {}
            t = t_count.get(cid, 0)
            s = s_count.get(cid, 0)
            a = accused_count.get(cid, 0)
            correct = 1 if (votes.get(cid) in killers) else 0
            m = 1 if method_ok.get(cid) else 0
            score = int(c.get("trust") or 0) * t \
                + int(c.get("suspect") or 0) * s \
                + int(c.get("accused") or 0) * a \
                + int(c.get("correct") or 0) * correct \
                + int(c.get("method") or 0) * m
            breakdown = []
            if t:
                breakdown.append(f"信任票 {t} 张 {int(c.get('trust') or 0) * t:+d}")
            if s:
                breakdown.append(f"怀疑票 {s} 张 {int(c.get('suspect') or 0) * s:+d}")
            if a:
                breakdown.append(f"被指证 {a} 次 {int(c.get('accused') or 0) * a:+d}")
            if correct:
                breakdown.append(f"指证对凶手 {int(c.get('correct') or 0):+d}")
            if m:
                breakdown.append(f"推理出手法 {int(c.get('method') or 0):+d}")
            if not breakdown:
                breakdown = ["无加减分"]
        out.append({"role_id": cid, "name": name, "score": score,
                    "breakdown": breakdown})
    return out


async def score_game(ws, result: Optional[Dict] = None, use_llm: bool = False,
                     llm_client=None) -> Dict:
    """一次完整评分。返回 {cards, killer_ids, ending_key, llm_used}。"""
    cards = rule_scores(ws, result)
    manual = manual_scores(ws)
    if manual:
        # 手册分塞进卡片 dims/reasons（落库时一并存进 score_cards），
        # _weighted_total 只遍历 WEIGHTS 里的键，total 与排名都不受影响。
        m_by = {m["role_id"]: m for m in manual}
        for c in cards:
            m = m_by.get(c["role_id"])
            if m:
                c["dims"]["手册分"] = m["score"]
                c["reasons"]["手册分"] = "；".join(m["breakdown"])
    used = False
    if use_llm:
        rp = await llm_roleplay_score(ws, llm_client)
        if rp:
            cards = merge_roleplay(cards, rp)
            used = True
    cards = rank(cards)
    res = result or ws.result or {}
    return {
        "cards": cards,
        "manual_cards": manual,
        "killer_ids": res.get("killers") or ws.killer_ids(),
        "ending_key": res.get("ending_key"),
        "llm_used": used,
        "weights": WEIGHTS,
    }