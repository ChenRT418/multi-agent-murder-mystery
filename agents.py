"""Agent 层：角色 Agent、DM 旁白 Agent、裁判 Agent。

- CharacterAgent：发言链路固定为 生成 → 单轮反思 → 校验 → （最多一次）重写 → 兜底。
- DMAgent：阶段播报、分幕剧本下发、线索播报、结局复盘。全部走剧本模板，不烧 token。
- JudgeAgent：动作合法性、阶段权限、越权拦截。纯本地规则，不调模型。

约定：本文件通过 `llm.xxx` 属性访问模型出口，方便测试整体替换。
"""
from typing import Dict, List, Optional
import asyncio
import random

import llm
import referee_brain as rb
from memory_store import WorldState, PHASES
from schema_def import (ActionCheck, PlayerAction, VoteDecision, ThoughtResult, PublishDecision, WhisperChoice, BallotDecision, ReportFindings, TrustVoteDecision, InterrogationQuestion, InterrogationAnswer, CapturePlan, CaptureJudgment, FloorChoice, KillAttempt, NightCheckChoice, NightHunterChoice, NightKillChoice, NightWitchChoice,
    NightGuardChoice, NightKnightChoice, NightWolfKingChoice,
    CTPoisonChoice, CTPickChoice, CTPairChoice, CTKillChoice,
    CTNominateChoice, CTSlayerChoice, CTGhostChoice)

SAFE_LINE = "我刚才走神了，你再说一遍？"

# 因"前后矛盾"被驳回时的兜底：只回避事实，不装傻，读起来更像人在被打断
EVADE_LINES = [
    "你等等，我脑子有点乱，你刚才问的是哪一段？",
    "别急，让我理一理……你这问题问得我一下子没跟上。",
    "这事儿说来话长，你先让我想想从哪儿说起。",
]


def fallback_line(reason: str) -> str:
    r = reason or ""
    if any(k in r for k in ("矛盾", "冲突", "改口", "不一致")):
        return random.choice(EVADE_LINES)
    return SAFE_LINE

# 各阶段允许的引擎动作；真人动作（发言/质询/私聊/搜证/投票/出示/问 DM）
# 已随网站清理删除，不再出现在这里。next 始终可用（end 除外）。
PHASE_ACTIONS: Dict[str, set] = {
    "read": {"next"},
    "search": {"bag", "request_clue", "next"},
    "public_chat": {"bag", "request_clue", "next"},
    "private_chat": {"next"},
    "vote": {"next"},
    "end": set(),
}

ACTION_ALIAS = {
    "request_clue": "request_clue",
    "bag": "bag",
    "next": "next",
}


# 公聊前结构化核对（P2）：三栏固定，不含任何具体剧本的地点/人名/物品名；
# 核对内容只能来自角色已知的公开线索、地图说明、手上线索和角色剧本。
STRUCTURED_CHECK_EXTRA = (
    "【公聊前核对】自由讨论开始前，先按下面三栏各写一句话，表明你目前的看法：\n"
    "1. 路线：凶手是怎么进出案发现场的？（依据已公开线索和地图说明）\n"
    "2. 死因：死者是怎么死的？中毒要说出毒物的名字，凶器要说出是哪一件；相关毒物或凶器在谁手里、谁接触过？\n"
    "3. 时间：关键时间点上，各人在哪？谁的时间对不上？\n"
    "要求：每栏一句话，不确定就写不确定；只依据你已知的信息，"
    "不要直接引用私人线索卡的原文；不要提秘密、剧本、AI；"
    "这是你的推论，可以错，也可以和别人不一样。\n"
    "输出格式（三行）：\n路线：……\n死因：……\n时间：……"
)
STRUCTURED_CHECK_FALLBACK = "路线：不确定。\n死因：不确定。\n时间：不确定。"


# ==================== 裁判 ====================
class JudgeAgent:
    """后台裁判。所有判定都是本地规则，结果可复现、可审计。"""

    def check(self, action: str, ws: WorldState, target: str = "",
              content: str = "", clue_id: str = "",
              actor: str = "player", self_role: Optional[str] = None) -> ActionCheck:
        act = ACTION_ALIAS.get(action)
        if not act:
            return ActionCheck(allowed=False, reason=f"未知动作 {action}")

        if act == "bag":
            return ActionCheck(allowed=True, reason="查看背包")

        if act == "next":
            if ws.phase == PHASES[-1]:
                return ActionCheck(allowed=False, reason="已经是最后阶段 end")
            return ActionCheck(allowed=True, reason="推进阶段")

        allowed = PHASE_ACTIONS.get(ws.phase, set())
        if action not in allowed:
            hint = "、".join(sorted(allowed)) or "无"
            return ActionCheck(
                allowed=False,
                reason=f"当前阶段 {ws.phase} 不允许 {action}（可用：{hint}）",
            )

        if act == "request_clue":
            limit = int(ws.rules.get("requests_per_round", 1))
            used = sum(1 for r in ws.clue_requests
                       if r["actor"] == actor and r["round"] == ws.round)
            if used >= limit:
                return ActionCheck(
                    allowed=False,
                    reason=f"本轮已向 DM 要过 {used} 次线索（上限 {limit} 次），下一轮再问",
                )

        return ActionCheck(
            allowed=True,
            reason="ok",
            normalized=PlayerAction(
                action=act,
                target=target or None,
                content=content or None,
                clue_id=clue_id or None,
            ),
        )

    def enforce_clues(self, ws: WorldState) -> List[Dict]:
        """阶段切换时执行公开规则：到期/超量的线索强制进公池。

        规则本身在 WorldState 里（剧本可配），裁判只负责在正确的时机触发，
        这样控制台、Web、自动对局三条路径的执行结果完全一致。
        """
        return ws.force_publish_expired()


# ==================== 角色 Agent ====================
def resolve_candidate_id(value, candidates):
    """把投票/评审里的 suspect 或 character（角色 id 或名字）映射回角色 id。
    找不到返回 None。候选是含 id/name 的字典列表，不硬编码任何剧本的名字。
    id 优先于名字（防止某人的名字恰好等于另一个人的 id）。"""
    if not value:
        return None
    for c in candidates or []:
        if value == c.get("id"):
            return c["id"]
    for c in candidates or []:
        if value == c.get("name"):
            return c["id"]
    return None


def derive_candidate_from_reason(reason, candidates):
    """兜底时从理由文本里推目标：去全部空白后，看理由中出现过的候选人
    （id 或名字）；恰好指认一人就返回其 id，否则返回 None（调用方再兜底
    到 candidates[0]）。纯确定性逻辑，只读理由，绝不改写理由正文。"""
    if not reason or not candidates:
        return None
    norm = "".join(str(reason).split())
    hits = []
    for c in candidates or []:
        for key in (c.get("id"), c.get("name")):
            if key and "".join(str(key).split()) in norm:
                hits.append(c["id"])
                break
    if len(hits) == 1:
        return hits[0]
    return None


def _fallback_vote(first, reason, confidence, candidates):
    """构造兜底票：先从理由里推目标（恰好指认一人就用他），推不出才投
    candidates[0]。始终 fallback=True，理由原样保留，reason_derived 标出
    目标是否来自理由推导。"""
    derived = derive_candidate_from_reason(reason, candidates)
    return VoteDecision(
        suspect=derived or first["id"],
        reason=reason or "",
        confidence=confidence,
        fallback=True,
        reason_derived=derived is not None,
    )


class CharacterAgent:
    """AI 控制的角色。凶手与 NPC 共用链路，只在提示词与撒谎强度上分叉。"""

    def _slot(self) -> Optional[int]:
        """本角色在出场顺序里的位置：对应设置里玩家行 A/B/C…。"""
        try:
            return list(self.ws.agents).index(self.agent_id)
        except (ValueError, AttributeError):
            return None

    def _akw(self) -> Dict:
        """本角色调模型时带的 agent 上下文：玩家类别 + 出场行 + 角色 id。
        llm 侧按“玩家行 > 玩家默认 > 类别默认 > 全局默认”解析。"""
        return {"category": "player", "slot": self._slot(),
                "role": self.agent_id}

    def __init__(self, agent_id: str, ws: WorldState):
        self.agent_id = agent_id
        self.ws = ws
        self.last_trace: Dict = {}
        self.trace_log: List[Dict] = []
        # 自己说过的台词，按渠道分开：私聊里认过的事不能喂给公聊
        self.lines_by_channel: Dict[str, List[str]] = {"public": [], "private": []}

    # ---------- 提示词 ----------
    @property
    def info(self) -> Dict:
        return self.ws.agents[self.agent_id]

    def _sys_prompt(self) -> str:
        info = self.info
        name, bg, secret = info["name"], info["background"], info["secret"]
        if self.ws.is_werewolf():
            # 角色23杀：没有线索/不在场证明/作案工具那套，提示词按身份分叉。
            is_wolf = (info.get("identity") or "").lower() in ("ai_killer", "killer")
            role_rules = (
                "\n5. 你是角色23。必须伪装成好人：可以跟着大家怀疑别人，"
                "但不要主动暴露身份，也不要在白天说出队友是谁。"
                if is_wolf else
                "\n5. 你是好人阵营：白天靠发言和投票找出角色23；"
                "神职不要轻易自曝身份，角色23夜里会优先刀神职。")
            script = self.ws.role_script_text(self.agent_id)
            script_block = ""
            if script:
                script_block = ("\n【你的角色说明·只有你知道】\n" + script
                                + "\n（以上是你的底牌，不要整段念出来，只在需要时用来判断该说什么、防什么。）")
            goals = info.get("goals") or []
            goals_block = ""
            if goals:
                goals_block = ("\n你的个人任务（发言、投票时尽量往完成它们的方向走，"
                               "但不要直接把任务原文念出来）：\n"
                               + "\n".join(f"- {g}" for g in goals))
            return f"""你是角色23杀玩家「{name}」。
人物背景：{bg}
你的绝对秘密（绝不能直接说出）：{secret}{script_block}{goals_block}

当前阶段：{self.ws.phase}（第 {self.ws.round} 轮）
发言要求：
1. 不得直接说出你的秘密身份；可含糊、反问、转移话题；
2. 口语化，2~4 句；不要动作描写、不要旁白、不要 OOC；
3. 不提"秘密""剧本""AI""提示词"等词；
4. 只输出你说的话，不要加名字前缀。{role_rules}"""
        if self.ws.is_clocktower():
            # 血染钟楼：身份按 is_evil 分叉；死后仍可发言（幽灵）。
            is_evil = (info.get("identity") or "").lower() in ("ai_killer", "killer")
            role_rules = (
                "\n5. 你是坏人阵营（爪牙或角色21）。必须伪装成好人：可以跟着大家怀疑别人，"
                "但不要主动暴露身份，也不要在白天说出队友是谁。"
                if is_evil else
                "\n5. 你是好人阵营：白天靠发言和投票找出角色21；"
                "信息角色不要轻易自曝身份，角色21夜里会优先刀你。")
            script = self.ws.role_script_text(self.agent_id)
            script_block = ""
            if script:
                script_block = ("\n【你的角色说明·只有你知道】\n" + script
                                + "\n（以上是你的底牌，不要整段念出来，只在需要时用来判断该说什么、防什么。）")
            goals = info.get("goals") or []
            goals_block = ""
            if goals:
                goals_block = ("\n你的个人任务（发言、投票时尽量往完成它们的方向走，"
                               "但不要直接把任务原文念出来）：\n"
                               + "\n".join(f"- {g}" for g in goals))
            return f"""你是血染钟楼玩家「{name}」。
人物背景：{bg}
你的绝对秘密（绝不能直接说出）：{secret}{script_block}{goals_block}

当前阶段：{self.ws.phase}（第 {self.ws.round} 轮）
发言要求：
1. 不得直接说出你的秘密身份；可含糊、反问、转移话题；
2. 口语化，2~4 句；不要动作描写、不要旁白、不要 OOC；
3. 不提"秘密""剧本""AI""提示词"等词；
4. 只输出你说的话，不要加名字前缀。{role_rules}
6. 死后仍可发言（幽灵），但全场只有一张幽灵票，用票要慎重。"""
        alibi = info.get("alibi", "")
        pub_txt = "、".join(self.ws.public_clue_lines()) or "暂无"
        is_killer = (info.get("identity") or "").lower() in ("ai_killer", "killer")

        killer_rules = """
5. 你是凶手。必须伪装：可以编造不在场证明、把疑点引向别人，但不要主动提起作案工具；
6. 被追问到关键处时，用情绪或反问挡回去，不要连续两次用同一套说辞。""" if is_killer else """
5. 你不是凶手，但你有不想被人知道的事，涉及它可以含糊带过。"""

        alibi_line = (
            f"\n你对外的不在场证明（必须前后一致）：{alibi}"
            "\n- 不要新增具体钟点、房间名、人名；被追问细节就用「记不清」「那会儿一直在忙」糊过去；"
            "\n- 不要添加新的地点，也不要否认自己刚才说过的地点。"
            if alibi else ""
        )

        # 压力：被点名追问越多次，嘴越软。对应大纲"NPC 随信任度逐步放料"。
        asked = self.ws.pressure(self.agent_id)
        pressure_line = ""
        if asked >= 2:
            pressure_line = (
                f"\n你已经被当众点名追问了 {asked} 次，明显招架不住了。"
                "\n- 可以松口承认一些不致命的事（去过某处、和死者有过争执、欠过钱）；"
                "\n- 但绝不承认杀人，也不要说出台灯电线、勒死这类只有凶手才知道的细节；"
                "\n- 松口之后就不要再否认，否则显得更可疑。"
            )

        # 按轮发放优先：只含已发放轮次（与玩家看到的一致，防 AI 剧透）；
        # 未启用按轮机制时回退到整段 script。
        script = self.ws.role_script_text(self.agent_id)
        script_block = ""
        if script:
            script_block = ("\n【你的剧本·只有你知道】\n" + script
                            + "\n（以上是你的底牌，不要整段念出来，只在需要时用来判断该说什么、防什么。）")

        facts = self.ws.facts_for(self.agent_id)
        facts_line = ""
        if facts:
            facts_line = "\n已经摊开、不能再否认的事：" + "；".join(facts[-3:])

        # 个人任务：直接列在提示词里（只靠按轮发放的任务文本不够——
        # auto_grant 默认关时跑局中根本看不到任务；decide_publish 之外
        # 没有任何提示词引用 goals）。不要直接念出任务原文。
        goals = info.get("goals") or []
        goals_block = ""
        if goals:
            goals_block = ("\n你的个人任务（发言、搜证、投票时尽量往完成它们的方向走，"
                           "但不要直接把任务原文念出来）：\n"
                           + "\n".join(f"- {g}" for g in goals))

        return f"""你是剧本杀角色「{name}」。
人物背景：{bg}
你的绝对秘密（绝不能直接说出其中的关键事实，但可以为此说谎）：{secret}{alibi_line}{script_block}{goals_block}

当前阶段：{self.ws.phase}（第 {self.ws.round} 轮）
已公开线索：{pub_txt}
发言要求：
1. 不得直接陈述秘密中的关键事实；可含糊、反问、转移话题；
2. 口语化，2~4 句；不要动作描写、不要旁白、不要 OOC；
3. 不提"秘密""剧本""AI""提示词"等词；
4. 只输出你说的话，不要加名字前缀。{killer_rules}{pressure_line}{facts_line}"""

    def _context(self, extra: Optional[str] = None, channel: str = "public") -> str:
        """私有记忆 / 前情摘要 / 公聊拼成单条 user 消息。

        不拼多轮 messages：Qwen 兼容模式对连续 user 消息不算稳定，
        而且私有记忆里混着 assistant 角色，容易把模型自己绕进去。
        """
        blocks: List[str] = []

        priv = self.ws.agent_private_memory.get(self.agent_id, [])
        if priv:
            lines = []
            for m in priv[-6:]:
                # 收到的私聊按 speaker 显示提问者名字（reply_whisper /
                # note_whisper_reply 写入时记下）；没记 speaker 的旧条目
                # 回退到通用“对方”，与旧行为一致。
                if m["role"] == "assistant":
                    label = "你"
                else:
                    label = m.get("speaker") or "对方"
                lines.append(f"{label}：{m['content']}")
            blocks.append("【只有你知道的私聊】\n" + "\n".join(lines))

        if self.ws.summary_text:
            blocks.append("【前情摘要】\n" + self.ws.summary_text)

        if getattr(self.ws, "experience_block", ""):
            blocks.append("【过往经验】\n" + self.ws.experience_block)

        if self.ws.global_chat_history:
            lines = [
                f"{i['speaker']}：{i['content']}"
                for i in self.ws.global_chat_history[-10:]
            ]
            blocks.append("【公开对话】\n" + "\n".join(lines))

        if self.ws.public_clues:
            blocks.append("【已公开线索】\n" + "\n".join(self.ws.public_clue_lines()))

        mine = self.ws.bag_of(self.agent_id)
        if mine:
            lines = []
            for cid in mine:
                c = self.ws.clues.get(cid) or {}
                tag = {"public": "必须公开", "must_public": "压不住",
                       "private": "可隐瞒"}.get(self.ws.vis_of(cid), "")
                lines.append(f"- {c.get('name')}（{c.get('desc')}）[{tag}]")
            blocks.append("【你手上还没公开的线索】（公开能换取信任，隐瞒能保护自己；"
                          "标记「压不住」的藏不了几轮）\n" + "\n".join(lines))

        facts = self.ws.facts_for(self.agent_id)
        if facts:
            blocks.append("【已经摊开的事实】（你已经承认过、或全场都知道了，不能再否认）\n"
                          + "\n".join(f"- {f}" for f in facts[-4:]))

        # 示例剧本 C阵营：投票时 agent 要知道自己当前阵营（只告诉本人，不广播）。
        if self.ws.rules.get("use_camp"):
            camp = self.ws.camp_of(self.agent_id)
            if camp == "ghost":
                blocks.append("【你的阵营】你现在是鬼阵营。（鬼：把一名人阵营玩家投票出局。"
                              "阵营可能随线索改变，以本条为准。）")
            else:
                blocks.append("【你的阵营】你现在是人阵营。（人：找出真凶并投票指认出局。"
                              "阵营可能随线索改变，以本条为准。）")

        pub = self.lines_by_channel.get("public", [])
        priv = self.lines_by_channel.get("private", [])
        if channel == "private":
            if pub:
                blocks.append("【你在公聊说过的话】（私聊里可以改口骗人，但自己心里要有数）\n"
                              + "\n".join(f"{i}. {t}" for i, t in enumerate(pub[-3:], 1)))
            if priv:
                blocks.append("【你在私聊说过的话】（不要与之矛盾）\n"
                              + "\n".join(f"{i}. {t}" for i, t in enumerate(priv[-4:], 1)))
        elif pub:
            blocks.append("【你之前说过的话】（继续演，不要与之矛盾；改口要给出解释）\n"
                          + "\n".join(f"{i}. {t}" for i, t in enumerate(pub[-6:], 1)))

        blocks.append("现在轮到你发言。只输出你说的话，不要加名字前缀。")
        if extra:
            blocks.append(extra)
        return "\n\n".join(blocks)

    @property
    def own_lines(self) -> List[str]:
        """公聊台词（私聊单独存，不混用）。"""
        return self.lines_by_channel["public"]

    def _remember(self, text: str, channel: str = "public") -> None:
        """记住自己说过的台词，供下一轮同渠道的一致性校验。"""
        buf = self.lines_by_channel.setdefault(channel, [])
        buf.append(text)
        if len(buf) > 12:
            del buf[:-12]

    # ---------- 发言链路 ----------
    async def speak(self, extra: Optional[str] = None, channel: str = "public") -> str:
        secret = self.info["secret"]
        sys_prompt = self._sys_prompt()
        ctx = self._context(extra, channel)
        history = self.lines_by_channel.get(channel, [])[-6:]
        facts = self.ws.facts_for(self.agent_id)
        # 有摊开的事实时，按事实说话不算"改口"
        allow_rev = self.ws.pressure(self.agent_id) >= 2 or bool(facts)
        trace: Dict = {"agent": self.agent_id, "phase": self.ws.phase, "channel": channel,
                       "history_len": len(history)}

        draft = await self._answer_with_retry(sys_prompt, ctx)
        if not draft:
            # 作答四次都失败（瞬时断连）：用安全台词兜底，不让整局中断
            trace["draft_failed"] = "answer_unavailable"
            final = SAFE_LINE
            trace["final"] = final
            self.last_trace = trace
            self.trace_log.append(trace)
            self._remember(final, channel)
            return final
        trace["draft"] = draft

        # 反思只跑一轮
        candidate = draft
        try:
            r = await llm.do_reflect(draft, secret, **self._akw())
            trace["score"] = r.score
            trace["suggestion"] = r.suggestion
            if r.revised_content:
                candidate = r.revised_content
                trace["revised"] = True
            elif r.score >= 4 and r.suggestion:
                # 破绽很大但没给改稿：按建议重写一次（仍只一次，不循环）
                fix_ctx = (
                    ctx
                    + f"\n\n【自检】上一版破绽过大（{r.score}/5）：{r.suggestion}"
                    + "\n请重写：立场和说法保持不变，但避开上述问题，不要新增时间、地点、人名。"
                )
                candidate = await llm.do_answer(sys_prompt, [{"role": "user", "content": fix_ctx}], **self._akw())
                trace["rewritten_by_reflect"] = True
        except Exception as e:
            trace["reflect_error"] = str(e)
            print(f"  ⚠️ 反思失败，跳过：{e}")

        # 校验：不过则重写一次，再不过走兜底
        try:
            v = await llm.do_validate(candidate, secret, self.ws.public_clues, self.ws.clues,
                                      self_history=history,
                                      allow_revision=allow_rev, known_facts=facts, **self._akw())
        except (TypeError, NameError):
            # 代码写错（签名不匹配之类）必须炸出来，不能伪装成"裁判不可用"放行
            raise
        except Exception as e:
            trace["validate_error"] = str(e)
            # 校验链路不可用时裁判不放行：退回安全台词并记一次意外判例
            rb.record_case("incident", rb.event(self.agent_id, "incident",
                                                f"台词校验不可用：{type(e).__name__}",
                                                actor_role="agent"),
                           "redact", ["INC-001"], "high", "safe_line_fallback")
            print(f"  ⚠️ 校验不可用，改用安全台词：{e}")
            trace["validated"] = "judge_unavailable_failed_closed"
            final = fallback_line(str(e))
            trace["final"] = final
            self.last_trace = trace
            self.trace_log.append(trace)
            self._remember(final, channel)
            return final

        if not v.pass_check:
            trace["rejected"] = v.reason
            retry_ctx = (
                ctx
                + f"\n\n【裁判驳回】上一版台词：「{candidate}」被驳回，理由：{v.reason}。"
                + "\n请重写：更含糊，不得涉及秘密中的关键事实，不要重复上一版的措辞。"
            )
            try:
                candidate = await llm.do_answer(sys_prompt, [{"role": "user", "content": retry_ctx}], **self._akw())
                v2 = await llm.do_validate(candidate, secret, self.ws.public_clues, self.ws.clues,
                                           self_history=history,
                                           allow_revision=allow_rev, known_facts=facts, **self._akw())
                if not v2.pass_check:
                    print(f"  ⚠️ 二次驳回（{v2.reason}），改用兜底台词")
                    trace["fallback"] = True
                    candidate = fallback_line(v2.reason)
            except (TypeError, NameError):
                raise
            except Exception as e:
                print(f"  ⚠️ 重写失败，改用兜底台词：{e}")
                trace["fallback"] = True
                candidate = SAFE_LINE
        else:
            trace["validated"] = "pass"

        final = candidate.strip()
        trace["final"] = final
        self.last_trace = trace
        self.trace_log.append(trace)
        self._remember(final, channel)
        return final

    async def _answer_with_retry(self, sys_prompt: str, content: str) -> str:
        """作答带重试：瞬时断连（Connection error）时等一会儿再试。
        4 次尝试，间隔 3/8/15 秒；都失败返回空串，调用方再给兜底。
        （实测：断连可持续数十秒，一次重试不够；作答本身无副作用，可安全重发。）
        空内容（空串或纯空白）也按失败处理：不 break，继续重试。"""
        stmt = ""
        for attempt in (1, 2, 3, 4):
            try:
                stmt = await llm.do_answer(sys_prompt, [{"role": "user", "content": content}], **self._akw())
            except Exception as e:
                print(f"  ⚠️ 作答失败（第 {attempt}/4 次）：{e}")
                stmt = ""
            if (stmt or "").strip():
                break
            print(f"  ⚠️ 作答返回空内容（第 {attempt}/4 次），重试")
            if attempt < 4:
                await asyncio.sleep((3, 8, 15)[attempt - 1])
        return (stmt or "").strip()

    async def structured_check(self) -> str:
        """公聊前的结构化核对（P2）：按三栏各表态一句。

        作答带重试 + 一次校验，不走反思：核对是假设表态不是自由发言，
        校验（防泄密/剧透/OOC）已够用；反思会把"凶手可能走某条路线"这类
        假设当成破绽改掉。校验不过按理由重写一次并复核，再不过用兜底三行。
        表态记入自己的公开台词，供之后发言的一致性校验。"""
        sys_prompt = self._sys_prompt()
        ctx = self._context(STRUCTURED_CHECK_EXTRA)
        stmt = await self._answer_with_retry(sys_prompt, ctx)
        if not stmt:
            return STRUCTURED_CHECK_FALLBACK
        try:
            v = await llm.do_validate(
                stmt, self.info["secret"], self.ws.public_clues, self.ws.clues,
                self_history=self.own_lines,
                allow_revision=False,
                known_facts=self.ws.facts_for(self.agent_id), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 核对校验失败：{e}")
            v = None
        if v is not None and not v.pass_check:
            stmt = await self._answer_with_retry(sys_prompt, ctx + (
                f"\n\n【重写】上一版核对被驳回，理由：{v.reason}。"
                "请重写三栏核对：不要涉及秘密中的关键事实，不要引用未公开线索，"
                "不要提秘密、剧本、AI。"))
            if not stmt:
                return STRUCTURED_CHECK_FALLBACK
            try:
                v2 = await llm.do_validate(
                    stmt, self.info["secret"], self.ws.public_clues, self.ws.clues,
                    self_history=self.own_lines,
                    allow_revision=False,
                    known_facts=self.ws.facts_for(self.agent_id), **self._akw())
            except Exception as e:
                print(f"  ⚠️ 核对复核失败：{e}")
                v2 = None
            if v2 is not None and not v2.pass_check:
                print(f"  ⚠️ 核对二次驳回（{v2.reason}），改用兜底三行")
                return STRUCTURED_CHECK_FALLBACK
        self._remember(stmt, "public")
        return stmt

    async def answer(self, question: str) -> str:
        """被点名质询：必须正面回应，不能只用反问挡回去。"""
        extra = (
            f"【质询】玩家当面点名问你：「{question}」\n"
            "你必须正面回答：先给明确说法（是/不是、在/不在、大概几点、在哪个屋），再补一两句解释。"
            "不要用「你管得着吗」「别问了」这类纯反问糊弄过去。"
            "可以撒谎，但不得与之前说过的冲突；确实记不清就直说记不清。"
        )
        return await self.speak(extra=extra)

    async def think(self) -> ThoughtResult:
        """行动前的内心推理：给观众看，用来解释"他为什么这么说"。"""
        info = self.info
        script = self.ws.role_script_text(self.agent_id)
        game_word = "角色23杀" if self.ws.is_werewolf() else "剧本杀"
        sys_prompt = f"""你在玩{game_word}。现在轮到「{info['name']}」开口前，先在心里过一遍。
你的绝对秘密：{info['secret']}
{f"你的剧本：{script}" if script else ""}
要求：
1. 第一人称内心独白，1~3 句，像人自己嘀咕，不要写成计划书；
2. 说清"我现在最怀疑谁、凭什么"；
3. 不要复述台词，不要提"剧本""AI""提示词"（可以想自己的任务）。
输出 JSON：{{"thought": "...", "suspect": "角色id 或 null", "relation": "一句话或 null"}}"""
        try:
            t = await llm.do_think(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 内心推理失败：{e}")
            t = ThoughtResult(thought="（一时理不出头绪）")
        self.ws.add_thought(self.agent_id, self.ws.phase, self.ws.round,
                            t.thought, t.suspect, t.relation)
        return t

    async def decide_vote(self, candidates: List[Dict],
                          ballot_kind: str = "killer",
                          revote: bool = False) -> VoteDecision:
        """自动对局用：结合全场信息与自己的秘密，决定投谁。
        suspect 接受候选 id 或名字（名字映射回 id）；解析不到重问一次；
        重问仍失败或调用抛错时才兜底投 candidates[0]，并标记 fallback、
        打 warn 日志、保留模型理由全文（不截断）。
        ballot_kind="undercover" 时投的是卧底（示例剧本 A拆票）；revote=True
        时是平票重投，候选只含平票者。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        who = ("角色23" if self.ws.is_werewolf() else
               "卧底" if ballot_kind == "undercover" else "凶手")
        game_word = "角色23杀" if self.ws.is_werewolf() else "剧本杀"
        ev_word = "某句发言" if self.ws.is_werewolf() else "具体线索或某句发言"
        revote_line = ("\n这是平票重投：只能在下列平票者中选一个，"
                       "不要选名单外的人。" if revote else "")
        sys_prompt = f"""你在玩{game_word}，现在进入投票环节（{who}票）。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}{revote_line}

投票要求：
1. 只根据公开线索和别人的发言判断，不要因为身份标签区别对待；
2. suspect 必须是候选里的角色 id 或名字，必须选一个；
3. reason 一到两句话，尽量引用{ev_word}，不要空泛；
4. 你自己是{who}时，要投给最可能盯上你的人，并给出站得住脚的理由。
候选：{names}
输出 JSON：{{"suspect": "角色id或名字", "reason": "理由", "confidence": 1-5}}"""
        me = self.info.get("name") or self.agent_id
        first = candidates[0]
        try:
            v = await llm.do_vote(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 投票推理失败：{e}，{me} 兜底投 {first['name']}（{first['id']}）")
            return VoteDecision(suspect=first["id"], reason="（推理不可用）",
                                confidence=1, fallback=True)
        sid = resolve_candidate_id(v.suspect, candidates)
        if sid is not None:
            v.suspect = sid
            v.fallback = False
            return v
        raw = v.suspect
        retry_prompt = (sys_prompt + "\n\n⚠️ 上一次返回的 suspect 不在候选里（返回了"
                        f"{raw!r}）。请重新投票：suspect 只能是候选角色的 id 或名字，"
                        f"候选：{names}。不要写其他内容。")
        try:
            v2 = await llm.do_vote(retry_prompt, self._context(), **self._akw())
        except Exception as e:
            fb = _fallback_vote(first, v.reason or "", 1, candidates)
            print(f"  ⚠️ 投票重问失败：{e}，{me} 兜底投 {fb.suspect}，原返回 {raw!r}")
            return fb
        sid2 = resolve_candidate_id(v2.suspect, candidates)
        if sid2 is not None:
            v2.suspect = sid2
            v2.fallback = False
            return v2
        fb = _fallback_vote(first, v2.reason or "", v2.confidence, candidates)
        print(f"  ⚠️ 投票兜底：{me} 两次返回的 suspect 都不在候选里"
              f"（{raw!r}、{v2.suspect!r}），改投 {fb.suspect}")
        return fb

    async def decide_ballot(self, nominee: Dict, nominator_name: str = "",
                            nominator_reason: str = "",
                            tally_so_far: str = "") -> BallotDecision:
        """逐个表决：对某个被提名人投赞成 / 不赞成。

        与 decide_vote 同一套容错：解析失败重问一次；重问仍失败或调用
        抛错时兜底——投自己提名的人赞成、投别人不赞成（有据可依的默认，
        不编造第一候选人），并标记 fallback。
        """
        name = nominee["name"]
        script = self.ws.role_script_text(self.agent_id)
        nom_line = (f"由「{nominator_name}」提名，理由：{nominator_reason}"
                    if nominator_name else "（本轮提名）")
        tally_line = f"\n目前表决情况：{tally_so_far}" if tally_so_far else ""
        sys_prompt = f"""你在玩剧本杀，现在逐个表决。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}

现在表决的是「{name}」：{nom_line}{tally_line}
表决要求：
1. 只根据公开线索和别人的发言判断，不要因为身份标签区别对待；
2. vote=true 表示你赞成把他投出去，vote=false 表示你不赞成；
3. reason 一句话，尽量引用{ev_word}，不要空泛。
输出 JSON：{{"vote": true/false, "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        # 兜底默认：自己提名的人赞成，别人不赞成（提名在 ws.votes 里）。
        my_nomination = self.ws.votes.get(self.agent_id)
        fallback_yes = bool(my_nomination) and my_nomination == nominee["id"]
        try:
            v = await llm.do_ballot(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 表决失败：{e}，{me} 兜底{'赞成' if fallback_yes else '不赞成'} {name}")
            return BallotDecision(vote=fallback_yes, reason="（推理不可用）",
                                  fallback=True)
        if isinstance(v.vote, bool):
            v.fallback = False
            return v
        try:
            v2 = await llm.do_ballot(
                sys_prompt + "\n\n⚠️ vote 必须是 true 或 false，请重新表决。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 表决重问失败：{e}，{me} 兜底{'赞成' if fallback_yes else '不赞成'} {name}")
            return BallotDecision(vote=fallback_yes, reason="（推理不可用）",
                                  fallback=True)
        if isinstance(v2.vote, bool):
            v2.fallback = False
            return v2
        print(f"  ⚠️ 表决两次返回都不是布尔值，{me} 兜底{'赞成' if fallback_yes else '不赞成'} {name}")
        return BallotDecision(vote=fallback_yes, reason=v2.reason or "",
                              fallback=True)

    async def report_findings(self, vote_summary: str = "") -> ReportFindings:
        """结束向 DM 汇报调查结果：认定的凶手 + 关键发现。

        失败时兜底：suspects 取自己的提名（本局投过谁），text 一句，
        不编造新结论。
        """
        candidates = [{"id": o, "name": self.ws.agents[o]["name"]}
                      for o in self.ws.agents if o != self.agent_id]
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        vote_line = f"\n本局投票结果：{vote_summary}" if vote_summary else ""
        sys_prompt = f"""你在玩剧本杀，对局结束，现在向 DM 汇报你的调查结果。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}{vote_line}

汇报要求：
1. suspects 是你认定的凶手（角色 id 或名字），可写多名；没有把握就写最怀疑的；
2. key_points 是支撑结论的关键发现，最多 3 条，每条一句话，只写公开线索和发言里有的事；
3. text 是你向 DM 汇报的正文，1~3 句，先说结论再说依据；
4. 不要编造线索里没有的内容，不要直接说出你的秘密。
候选：{names}
输出 JSON：{{"suspects": ["角色id或名字"], "key_points": ["..."], "text": "..."}}"""
        me = self.info.get("name") or self.agent_id
        try:
            r = await llm.do_report(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 汇报失败：{e}，{me} 用兜底汇报")
            r = None
        if r is not None:
            mapped = []
            for s in (r.suspects or []):
                sid = resolve_candidate_id(s, candidates)
                if sid is not None and sid not in mapped:
                    mapped.append(sid)
            r.suspects = mapped
            r.key_points = list((r.key_points or [])[:3])
            if (r.text or "").strip():
                r.fallback = False
                return r
        nom = self.ws.votes.get(self.agent_id)
        suspects = [nom] if nom else []
        return ReportFindings(suspects=suspects, key_points=[],
                              text="（本局没有形成明确结论。）", fallback=True)

    async def decide_ballot(self, nominee: Dict, nominator_name: str = "",
                            nominator_reason: str = "",
                            tally_so_far: str = "",
                            vote_weight: int = 1,
                            ballot_kind: str = "killer") -> BallotDecision:
        """逐个表决：对某个被提名人投赞成 / 不赞成。

        与 decide_vote 同一套容错：解析失败重问一次；重问仍失败或调用
        抛错时兜底——投自己提名的人赞成、投别人不赞成（有据可依的默认，
        不编造第一候选人），并标记 fallback。
        vote_weight>1 时赞成票按权重计（如警察 2 票），提示词里写明；
        ballot_kind="undercover" 时表决的是“指认为卧底”。"""
        name = nominee["name"]
        script = self.ws.role_script_text(self.agent_id)
        nom_line = (f"由「{nominator_name}」提名，理由：{nominator_reason}"
                    if nominator_name else "（本轮提名）")
        tally_line = f"\n目前表决情况：{tally_so_far}" if tally_so_far else ""
        weight_line = (f"\n注意：你的赞成票计 {int(vote_weight)} 票。"
                       if int(vote_weight or 1) > 1 else "")
        verb = "赞成把他指认为卧底" if ballot_kind == "undercover" else "赞成把他投出去"
        game_word = ("角色23杀" if self.ws.is_werewolf()
                     else ("血染钟楼" if self.ws.is_clocktower() else "剧本杀"))
        ev_word = ("某句发言" if (self.ws.is_werewolf() or self.ws.is_clocktower())
                   else "具体线索或某句发言")
        sys_prompt = f"""你在玩{game_word}，现在逐个表决。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}

现在表决的是「{name}」：{nom_line}{tally_line}{weight_line}
表决要求：
1. 只根据公开线索和别人的发言判断，不要因为身份标签区别对待；
2. vote=true 表示你{verb}，vote=false 表示你不赞成；
3. reason 一句话，尽量引用{ev_word}，不要空泛。
输出 JSON：{{"vote": true/false, "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        # 兜底默认：自己提名的人赞成，别人不赞成（提名在 ws.votes 里）。
        my_nomination = self.ws.votes.get(self.agent_id)
        fallback_yes = bool(my_nomination) and my_nomination == nominee["id"]
        try:
            v = await llm.do_ballot(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 表决失败：{e}，{me} 兜底{'赞成' if fallback_yes else '不赞成'} {name}")
            return BallotDecision(vote=fallback_yes, reason="（推理不可用）",
                                  fallback=True)
        if isinstance(v.vote, bool):
            v.fallback = False
            return v
        try:
            v2 = await llm.do_ballot(
                sys_prompt + "\n\n⚠️ vote 必须是 true 或 false，请重新表决。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 表决重问失败：{e}，{me} 兜底{'赞成' if fallback_yes else '不赞成'} {name}")
            return BallotDecision(vote=fallback_yes, reason="（推理不可用）",
                                  fallback=True)
        if isinstance(v2.vote, bool):
            v2.fallback = False
            return v2
        print(f"  ⚠️ 表决两次返回都不是布尔值，{me} 兜底{'赞成' if fallback_yes else '不赞成'} {name}")
        return BallotDecision(vote=fallback_yes, reason=v2.reason or "",
                              fallback=True)

    async def decide_trust_vote(self, candidates: List[Dict]) -> TrustVoteDecision:
        """东方之星号 R1 信任/怀疑票：信任票投给最不像凶手的人，怀疑票投给
        最像凶手的人；两个都不许投自己、不能是同一人。解析失败重问一次；
        重问仍失败或调用抛错时兜底（信任票投第一个候选人、怀疑票投第二个），
        并标记 fallback。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        sys_prompt = f"""你在玩剧本杀，现在进行第一轮信任/怀疑票。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}

投票要求：
1. 信任票投给你认为最不像凶手的人，怀疑票投给你认为最像凶手的人；
2. trust 和 suspect 都必须是候选里的角色 id 或名字，两个都不许投自己；
3. trust 和 suspect 不能是同一人；
4. reason 一句话，尽量引用具体线索或某句发言，不要空泛；
5. 这一轮投票不影响最终指认，只影响最后的评分。
候选：{names}
输出 JSON：{{"trust": "角色id或名字", "suspect": "角色id或名字", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id

        def _valid(t, s):
            return (t is not None and s is not None and t != s
                    and t != self.agent_id and s != self.agent_id)

        try:
            v = await llm.do_trust_vote(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 信任票失败：{e}，{me} 兜底")
            return self._trust_vote_fallback(candidates)
        trust = resolve_candidate_id(v.trust, candidates)
        suspect = resolve_candidate_id(v.suspect, candidates)
        if not _valid(trust, suspect):
            try:
                v2 = await llm.do_trust_vote(
                    sys_prompt + "\n\n⚠️ trust 和 suspect 必须是候选里的两个人、不能是自己、不能是同一人，请重新投票。",
                    self._context(), **self._akw())
            except Exception as e:
                print(f"  ⚠️ 信任票重问失败：{e}，{me} 兜底")
                return self._trust_vote_fallback(candidates)
            trust = resolve_candidate_id(v2.trust, candidates)
            suspect = resolve_candidate_id(v2.suspect, candidates)
            if not _valid(trust, suspect):
                # 两次都无效（投自己/同一人）：记缺席，不编造
                return TrustVoteDecision(trust="", suspect="",
                                         reason="（投票无效，记缺席）", fallback=True)
            v2.fallback = False
            v2.trust, v2.suspect = trust, suspect
            return v2
        v.fallback = False
        v.trust, v.suspect = trust, suspect
        return v

    def _trust_vote_fallback(self, candidates: List[Dict]) -> TrustVoteDecision:
        """信任票兜底（模型调用失败时）：信任票投第一个候选人、怀疑票投第二个；
        候选不足两人时两票投同一人（5 人局不会发生）。注意：模型返回无效票
        （投自己/同一人）两次时不走这里，而是记缺席（见 decide_trust_vote）。"""
        trust = candidates[0]["id"] if candidates else ""
        suspect = candidates[1]["id"] if len(candidates) > 1 else trust
        return TrustVoteDecision(trust=trust, suspect=suspect,
                                 reason="（推理不可用）", fallback=True)

    async def ask_interrogation(self, target: Dict,
                                prior_qa: List[Dict]) -> str:
        """示例剧本 B侦探逼供：向凶手提一个问题。prior_qa 是之前的问答对
        （供追问用）。失败时返回兜底问题。"""
        script = self.ws.role_script_text(self.agent_id)
        prior = ""
        if prior_qa:
            prior = "\n之前已问过：\n" + "\n".join(
                f"问：{q.get('question', '')}\n答：{q.get('answer', '')}"
                for q in prior_qa)
        sys_prompt = f"""你在玩剧本杀，现在是逼供环节。你是侦探「{self.info['name']}」，已当场指认「{target['name']}」为凶手。
{f"你的剧本：{script}" if script else ""}{prior}

提问要求：
1. 只问一个问题，一句话，指向凶手与主谋的事实（如谁指使、毒药怎么换的、还有谁参与）；
2. 可以针对之前的回答追问；
3. 不要问与本案无关的事。
输出 JSON：{{"question": "问题"}}"""
        try:
            r = await llm.do_interrogate_question(sys_prompt, self._context(), **self._akw())
            if (r.question or "").strip():
                return r.question.strip()
        except Exception as e:
            print(f"  ⚠️ 逼供提问失败：{e}")
        return "你受谁指使？毒药是怎么换的？"

    async def answer_interrogation(self, question: str) -> str:
        """示例剧本 B侦探逼供：凶手如实回答。只能用剧本里的内容，不能说谎；
        不知道就说不知道；不得引用对局中获得的信息。失败时返回兜底。"""
        script = self.ws.role_script_text(self.agent_id)
        sys_prompt = f"""你在玩剧本杀，现在是逼供环节。你是「{self.info['name']}」，已被侦探当场指认出。
你的剧本：{script}

侦探的问题：{question}

回答要求：
1. 不能说谎；
2. 只能说出你剧本里的内容，无法逼供出游戏过程中获得的信息（线索卡、他人发言、对局中新知道的事一律不许作为回答依据）；
3. 不知道就说不知道，不要编造。
输出 JSON：{{"answer": "回答"}}"""
        try:
            r = await llm.do_interrogate_answer(sys_prompt, self._context(), **self._akw())
            if (r.answer or "").strip():
                return r.answer.strip()
        except Exception as e:
            print(f"  ⚠️ 逼供回答失败：{e}")
        return "（拒答/不知）"

    async def decide_capture_plan(self, materials: List[str],
                                  target_name: str = "院长") -> CapturePlan:
        """青龙山抓疯子：提交一个抓捕方案（用什么材料、怎么做、指认谁是疯子）。
        材料只能从已在局里的材料名里选；做法要一两句说清；指认谁是疯子。
        解析失败重问一次；再失败或调用抛错时记“未提交方案”（fallback），
        不编造方案。"""
        script = self.ws.role_script_text(self.agent_id)
        mat_line = "、".join(materials) if materials else "（本局暂无可用材料）"
        sys_prompt = f"""你在玩剧本杀，现在是抓疯子环节。院长（真正的疯子）开始巡视了，
说出你们抓住他的办法：用什么材料、怎么做。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}

已在局里的材料（只能从这些里选，可选多件）：{mat_line}

要求：
1. materials 是你要用的材料名，必须是上面列表里的材料；
2. method 是一两句做法，如用绳子绊倒再用水桶砸晕，要说得通；
3. target 是你认为谁是疯子（通常是“院长”）；
4. 只喊“抓住他”没有具体办法不算方案；材料不在列表里不算。
输出 JSON：{{"materials": ["材料名"], "method": "做法", "target": "疯子是谁"}}"""
        me = self.info.get("name") or self.agent_id

        def _valid(p):
            return (p is not None and isinstance(p.materials, list)
                    and len(p.materials) > 0 and (p.method or "").strip()
                    and (p.target or "").strip())

        try:
            p = await llm.do_capture_plan(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 抓捕方案失败：{e}，{me} 未提交")
            return CapturePlan(fallback=True)
        if not _valid(p):
            try:
                p2 = await llm.do_capture_plan(
                    sys_prompt + "\n\n⚠️ 方案必须包含至少一件列表里的材料、一句具体做法、一个指认对象，请重新提交。",
                    self._context(), **self._akw())
            except Exception as e:
                print(f"  ⚠️ 抓捕方案重问失败：{e}，{me} 未提交")
                return CapturePlan(fallback=True)
            p = p2
        if not _valid(p):
            return CapturePlan(fallback=True)
        # 只保留列表里的材料（编造的材料不算）
        known = set(materials or [])
        p.materials = [m for m in p.materials if m in known]
        if not p.materials:
            return CapturePlan(fallback=True)
        return p

    async def decide_floor(self, floors: List[str]) -> FloorChoice:
        """局骰子杀人：本轮搜证选哪张地图（楼层）。解析失败重问一次；
        再失败或调用抛错时随机选一个楼层并标记 fallback。"""
        script = self.ws.role_script_text(self.agent_id)
        floor_line = "、".join(floors) if floors else "（无可选楼层）"
        sys_prompt = f"""你在玩剧本杀，现在要选一张地图去搜证。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}

可选楼层：{floor_line}
选一个你最想去搜证的楼层。选楼层本身不暴露意图，只决定你这轮能搜到哪些地方。
输出 JSON：{{"floor": "楼层名"}}"""
        me = self.info.get("name") or self.agent_id
        try:
            f = await llm.do_floor_choice(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 选楼层失败：{e}，{me} 随机选楼")
            import random as _random
            return FloorChoice(floor=_random.choice(floors) if floors else "",
                               fallback=True)
        if (f.floor or "").strip() not in (floors or []):
            try:
                f2 = await llm.do_floor_choice(
                    sys_prompt + "\n\n⚠️ floor 必须是可选楼层里的一个，请重新选。",
                    self._context(), **self._akw())
            except Exception as e:
                print(f"  ⚠️ 选楼层重问失败：{e}，{me} 随机选楼")
                import random as _random
                return FloorChoice(floor=_random.choice(floors) if floors else "",
                                   fallback=True)
            f = f2
        if (f.floor or "").strip() not in (floors or []):
            import random as _random
            return FloorChoice(floor=_random.choice(floors) if floors else "",
                               fallback=True)
        return f

    async def decide_kill_attempt(self, target: Dict,
                                  weapons: List[Dict]) -> KillAttempt:
        """局骰子杀人：是否对同楼层的目标动手、用什么凶器。
        预算耗尽/调用失败/解析失败均视为放弃——绝不替玩家决定杀人。
        提示词不写骰子加值数字（手册要求行凶时才由主持人告知骰子规则），
        只写武器名；并强调结果不当场结算、不要声张。"""
        script = self.ws.role_script_text(self.agent_id)
        w_line = "、".join(
            f"{w.get('name', '')}（{w.get('clue_id', '')}）" for w in weapons)
        sys_prompt = f"""你在玩剧本杀，现在是搜证中的行凶机会。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}

你与「{target.get('name', '')}」同处一层楼，且这一层只有你们两个人。
你持有的凶器：{w_line or '（无）'}

你可以决定是否动手杀他/她。动手需要选一件凶器；放弃就把 target 和 weapon 都留空。
注意：行凶结果不当场结算，要等指认完凶手后才结算；无论成败都不要声张，不要在公聊里提这件事。
输出 JSON：{{"target": "角色id或名字（放弃则空）", "weapon": "凶器线索id（放弃则空）", "reason": "一句话理由"}}"""
        me = self.info.get("name") or self.agent_id
        try:
            k = await llm.do_kill_attempt(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 杀人企图失败：{e}，{me} 视为放弃")
            return KillAttempt(fallback=True)
        t = resolve_candidate_id(k.target, [target]) if (k.target or "").strip() else None
        w = (k.weapon or "").strip()
        valid_weapons = {x.get("clue_id", "") for x in weapons}
        if t is None or w not in valid_weapons:
            # 放弃（target/weapon 为空）是合法选择，不重问；只有“想杀但填错了”才重问
            if not (k.target or "").strip() and not w:
                return KillAttempt(fallback=False)
            try:
                k2 = await llm.do_kill_attempt(
                    sys_prompt + "\n\n⚠️ target 必须是同楼层的那个人、weapon 必须是"
                    "你持有的凶器线索 id；放弃请把两项都留空，请重新决定。",
                    self._context(), **self._akw())
            except Exception as e:
                print(f"  ⚠️ 杀人企图重问失败：{e}，{me} 视为放弃")
                return KillAttempt(fallback=True)
            k = k2
            t = resolve_candidate_id(k.target, [target]) if (k.target or "").strip() else None
            w = (k.weapon or "").strip()
            if t is None or w not in valid_weapons:
                if not (k.target or "").strip() and not w:
                    return KillAttempt(fallback=False)
                return KillAttempt(fallback=True)
        return KillAttempt(target=t, weapon=w, reason=k.reason or "")


    # ---------- 角色23杀夜晚决策 ----------

    async def decide_night_kill(self, candidates: List[Dict]) -> NightKillChoice:
        """角色23夜里定刀口：多数角色23意见一致为准（共识在 autoplay 里算）。

        容错与 decide_vote 同套：解析不到重问一次；重问仍失败或调用抛错时
        兜底刀 candidates[0]（第一个活着的非角色23），标记 fallback。
        """
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        mates = [self.ws.agents[c]["name"] for c in self.ws.killer_ids()
                 if c != self.agent_id]
        mate_line = f"你的狼队友是：{'、'.join(mates)}。" if mates else "今晚只有你一个角色23行动。"
        script = self.ws.role_script_text(self.agent_id)
        sys_prompt = f"""你在玩角色23杀，现在是夜晚。
你是角色23「{self.info['name']}」。{mate_line}
{f"你的角色说明：{script}" if script else ""}

今晚刀谁？选一个最该刀的人：优先刀神职（预言家、角色22、猎人）或最可能带队的好人，
不要刀你的狼队友（候选里没有队友）。
候选：{names}
输出 JSON：{{"target": "角色id或名字", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        first = candidates[0]
        try:
            v = await llm.do_night_kill(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 夜里定刀失败：{e}，{me} 兜底刀 {first['name']}")
            return NightKillChoice(target=first["id"], reason="（推理不可用）", fallback=True)
        sid = resolve_candidate_id(v.target, candidates)
        if sid is not None:
            v.target = sid
            v.fallback = False
            return v
        raw = v.target
        try:
            v2 = await llm.do_night_kill(
                sys_prompt + f"\n\n⚠️ 上一次返回的 target 不在候选里（返回了{raw!r}）。"
                f"请重新选择：target 只能是候选角色的 id 或名字，候选：{names}。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 夜里定刀重问失败：{e}，{me} 兜底刀 {first['name']}")
            return NightKillChoice(target=first["id"], reason="（推理不可用）", fallback=True)
        sid2 = resolve_candidate_id(v2.target, candidates)
        if sid2 is not None:
            v2.target = sid2
            v2.fallback = False
            return v2
        print(f"  ⚠️ 夜里定刀兜底：{me} 两次返回的 target 都不在候选里"
              f"（{raw!r}、{v2.target!r}），改刀 {first['name']}")
        return NightKillChoice(target=first["id"], reason=v2.reason or "", fallback=True)

    async def decide_night_check(self, candidates: List[Dict]) -> NightCheckChoice:
        """预言家夜里验人：验谁、为什么（容错与 decide_night_kill 同套）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        sys_prompt = f"""你在玩角色23杀，现在是夜晚。
你是预言家「{self.info['name']}」。
{f"你的角色说明：{script}" if script else ""}

今晚验谁？选最想确认身份的人：最可疑的，或者最想保下来带队的人。
候选（不能验自己）：{names}
输出 JSON：{{"target": "角色id或名字", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        first = candidates[0]
        try:
            v = await llm.do_night_check(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 夜里验人失败：{e}，{me} 兜底验 {first['name']}")
            return NightCheckChoice(target=first["id"], reason="（推理不可用）", fallback=True)
        sid = resolve_candidate_id(v.target, candidates)
        if sid is not None:
            v.target = sid
            v.fallback = False
            return v
        raw = v.target
        try:
            v2 = await llm.do_night_check(
                sys_prompt + f"\n\n⚠️ 上一次返回的 target 不在候选里（返回了{raw!r}）。"
                f"请重新选择：target 只能是候选角色的 id 或名字，候选：{names}。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 夜里验人重问失败：{e}，{me} 兜底验 {first['name']}")
            return NightCheckChoice(target=first["id"], reason="（推理不可用）", fallback=True)
        sid2 = resolve_candidate_id(v2.target, candidates)
        if sid2 is not None:
            v2.target = sid2
            v2.fallback = False
            return v2
        print(f"  ⚠️ 夜里验人兜底：{me} 两次返回的 target 都不在候选里"
              f"（{raw!r}、{v2.target!r}），改验 {first['name']}")
        return NightCheckChoice(target=first["id"], reason=v2.reason or "", fallback=True)

    async def decide_night_witch(self, kill_target_name: str, can_save: bool,
                                 can_poison: bool,
                                 candidates: List[Dict]) -> NightWitchChoice:
        """角色22夜里用药：救不救刀口、毒不毒人。

        兜底是不动（save=False、不毒人），标记 fallback；save/毒口的合法性
        （药还在、毒口在候选里）由调用方 autoplay 再校验一次。
        """
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        potion_line = (f"解药：{'还在' if can_save else '已用完'}；"
                       f"毒药：{'还在' if can_poison else '已用完'}。")
        kill_line = (f"今晚角色23刀了「{kill_target_name}」。"
                     if kill_target_name else "今晚角色23没有刀人。")
        sys_prompt = f"""你在玩角色23杀，现在是夜晚。
你是角色22「{self.info['name']}」。{kill_line}{potion_line}
{f"你的角色说明：{script}" if script else ""}

你要不要救他？要不要毒别人？
- save=true 表示用解药救今晚被刀的人（只有解药还在、且今晚有人被刀时才能救）；
- poison_target 填你要毒死的人的 id 或名字，不用毒药就留空；
- 两瓶药整局各只能用一次，用完就没有了；毒错了会害死好人，谨慎。
候选（毒人只能选这里的人，不能毒自己）：{names}
输出 JSON：{{"save": true/false, "poison_target": "角色id或名字或空", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        try:
            v = await llm.do_night_witch(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 夜里用药失败：{e}，{me} 兜底不动")
            return NightWitchChoice(save=False, poison_target="", reason="（推理不可用）",
                                    fallback=True)
        if isinstance(v.save, bool):
            v.fallback = False
            return v
        try:
            v2 = await llm.do_night_witch(
                sys_prompt + "\n\n⚠️ save 必须是 true 或 false，请重新决定。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 夜里用药重问失败：{e}，{me} 兜底不动")
            return NightWitchChoice(save=False, poison_target="", reason="（推理不可用）",
                                    fallback=True)
        if isinstance(v2.save, bool):
            v2.fallback = False
            return v2
        print(f"  ⚠️ 夜里用药两次返回都不是布尔值，{me} 兜底不动")
        return NightWitchChoice(save=False, poison_target="", reason=v2.reason or "",
                                fallback=True)

    async def decide_hunter_shot(self, candidates: List[Dict]) -> NightHunterChoice:
        """猎人死时开枪：带走谁（容错与 decide_night_kill 同套）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        sys_prompt = f"""你在玩角色23杀，你死了。
你是猎人「{self.info['name']}」，现在可以开枪带走任意一名玩家。
{f"你的角色说明：{script}" if script else ""}

开枪带走谁？选你最怀疑是角色23的人。
候选（不能选自己和已死的人）：{names}
输出 JSON：{{"target": "角色id或名字", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        first = candidates[0]
        try:
            v = await llm.do_night_hunter(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 猎人开枪失败：{e}，{me} 兜底带走 {first['name']}")
            return NightHunterChoice(target=first["id"], reason="（推理不可用）", fallback=True)
        sid = resolve_candidate_id(v.target, candidates)
        if sid is not None:
            v.target = sid
            v.fallback = False
            return v
        raw = v.target
        try:
            v2 = await llm.do_night_hunter(
                sys_prompt + f"\n\n⚠️ 上一次返回的 target 不在候选里（返回了{raw!r}）。"
                f"请重新选择：target 只能是候选角色的 id 或名字，候选：{names}。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 猎人开枪重问失败：{e}，{me} 兜底带走 {first['name']}")
            return NightHunterChoice(target=first["id"], reason="（推理不可用）", fallback=True)
        sid2 = resolve_candidate_id(v2.target, candidates)
        if sid2 is not None:
            v2.target = sid2
            v2.fallback = False
            return v2
        print(f"  ⚠️ 猎人开枪兜底：{me} 两次返回的 target 都不在候选里"
              f"（{raw!r}、{v2.target!r}），改带 {first['name']}")
        return NightHunterChoice(target=first["id"], reason=v2.reason or "", fallback=True)

    async def decide_night_guard(self, candidates: List[Dict],
                               last_target: Optional[str] = None) -> NightGuardChoice:
        """守卫夜里守护：守护谁（盲选，角色23刀口还不知道；不能连守同一人）。

        容错与 decide_night_kill 同套，但兜底是不守护（target=""，标记 fallback）：
        守错人比不守更糟，失败时宁可不守。候选里已排除上夜守护目标。
        """
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        last_line = ""
        if last_target:
            last_name = (self.ws.agents.get(last_target) or {}).get("name", last_target)
            last_line = f"上夜你守护的是「{last_name}」，今晚不能再守护他。\n"
        sys_prompt = f"""你在玩角色23杀，现在是夜晚。
你是守卫「{self.info['name']}」。{last_line}
{f"你的角色说明：{script}" if script else ""}

今晚守护谁？角色23还没刀人，你是盲选：选最可能被刀的人（神职、带队的好人），
也可以守护自己。注意：不能连续两夜守护同一人。
候选：{names}
输出 JSON：{{"target": "角色id或名字", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        try:
            v = await llm.do_night_guard(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 夜里守护失败：{e}，{me} 兜底不守护")
            return NightGuardChoice(target="", reason="（推理不可用）", fallback=True)
        sid = resolve_candidate_id(v.target, candidates) if (v.target or "").strip() else None
        if sid is not None:
            v.target = sid
            v.fallback = False
            return v
        if not (v.target or "").strip():
            # 模型主动选择不守护：合法决定，不是失败。
            v.target = ""
            v.fallback = False
            return v
        raw = v.target
        try:
            v2 = await llm.do_night_guard(
                sys_prompt + f"\n\n⚠️ 上一次返回的 target 不在候选里（返回了{raw!r}）。"
                f"请重新选择：target 只能是候选角色的 id 或名字，候选：{names}。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 夜里守护重问失败：{e}，{me} 兜底不守护")
            return NightGuardChoice(target="", reason="（推理不可用）", fallback=True)
        sid2 = resolve_candidate_id(v2.target, candidates) if (v2.target or "").strip() else None
        if sid2 is not None:
            v2.target = sid2
            v2.fallback = False
            return v2
        if not (v2.target or "").strip():
            v2.target = ""
            v2.fallback = False
            return v2
        print(f"  ⚠️ 夜里守护兜底：{me} 两次返回的 target 都不在候选里"
              f"（{raw!r}、{v2.target!r}），不守护")
        return NightGuardChoice(target="", reason=v2.reason or "", fallback=True)

    async def decide_knight_challenge(self, candidates: List[Dict]) -> NightKnightChoice:
        """骑士白天决斗：决斗谁（整局限用一次，可跳过）。

        兜底是跳过（target=""，标记 fallback）：决斗错人会死自己，
        推理不可用时宁可不决斗。注意：跳过不消耗决斗机会。
        """
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        sys_prompt = f"""你在玩角色23杀，现在是白天，公聊刚结束，投票还没开始。
你是骑士「{self.info['name']}」，整局只有一次决斗机会。
{f"你的角色说明：{script}" if script else ""}

你要不要决斗？决斗一名你最怀疑是角色23的玩家：
- 对方是角色23 → 他死，你活着；
- 对方是好人 → 你自己死。
不确定就留空跳过（跳过不消耗机会，以后轮次还能再决斗）。
候选：{names}
输出 JSON：{{"target": "角色id或名字，或空表示跳过", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        try:
            v = await llm.do_knight_challenge(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 骑士决斗失败：{e}，{me} 兜底跳过")
            return NightKnightChoice(target="", reason="（推理不可用）", fallback=True)
        sid = resolve_candidate_id(v.target, candidates) if (v.target or "").strip() else None
        if sid is not None:
            v.target = sid
            v.fallback = False
            return v
        if not (v.target or "").strip():
            v.target = ""
            v.fallback = False
            return v
        raw = v.target
        try:
            v2 = await llm.do_knight_challenge(
                sys_prompt + f"\n\n⚠️ 上一次返回的 target 不在候选里（返回了{raw!r}）。"
                f"请重新选择：target 只能是候选角色的 id 或名字，候选：{names}。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 骑士决斗重问失败：{e}，{me} 兜底跳过")
            return NightKnightChoice(target="", reason="（推理不可用）", fallback=True)
        sid2 = resolve_candidate_id(v2.target, candidates) if (v2.target or "").strip() else None
        if sid2 is not None:
            v2.target = sid2
            v2.fallback = False
            return v2
        if not (v2.target or "").strip():
            v2.target = ""
            v2.fallback = False
            return v2
        print(f"  ⚠️ 骑士决斗兜底：{me} 两次返回的 target 都不在候选里"
              f"（{raw!r}、{v2.target!r}），跳过")
        return NightKnightChoice(target="", reason=v2.reason or "", fallback=True)

    async def decide_wolf_king_shot(self, candidates: List[Dict]) -> NightWolfKingChoice:
        """狼王被投票放逐时开枪：带走谁（容错与 decide_night_kill 同套）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        sys_prompt = f"""你在玩角色23杀，你被投票放逐了。
你是狼王「{self.info['name']}」，临死前可以开枪带走任意一名玩家。
{f"你的角色说明：{script}" if script else ""}

开枪带走谁？选你最怀疑是神职、或对狼队威胁最大的人。
候选（不能选自己和已死的人）：{names}
输出 JSON：{{"target": "角色id或名字", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        first = candidates[0]
        try:
            v = await llm.do_wolf_king_shot(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 狼王开枪失败：{e}，{me} 兜底带走 {first['name']}")
            return NightWolfKingChoice(target=first["id"], reason="（推理不可用）",
                                       fallback=True)
        sid = resolve_candidate_id(v.target, candidates)
        if sid is not None:
            v.target = sid
            v.fallback = False
            return v
        raw = v.target
        try:
            v2 = await llm.do_wolf_king_shot(
                sys_prompt + f"\n\n⚠️ 上一次返回的 target 不在候选里（返回了{raw!r}）。"
                f"请重新选择：target 只能是候选角色的 id 或名字，候选：{names}。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 狼王开枪重问失败：{e}，{me} 兜底带走 {first['name']}")
            return NightWolfKingChoice(target=first["id"], reason="（推理不可用）",
                                       fallback=True)
        sid2 = resolve_candidate_id(v2.target, candidates)
        if sid2 is not None:
            v2.target = sid2
            v2.fallback = False
            return v2
        print(f"  ⚠️ 狼王开枪兜底：{me} 两次返回的 target 都不在候选里"
              f"（{raw!r}、{v2.target!r}），改带 {first['name']}")
        return NightWolfKingChoice(target=first["id"], reason=v2.reason or "",
                                   fallback=True)

    # ---------- 血染钟楼夜晚/白天决策 ----------

    def _ct_role_line(self) -> str:
        """血染钟楼夜抉提示词的角色行：角色书 + 秘密（爪牙/角色21含队友信息）。"""
        script = self.ws.role_script_text(self.agent_id)
        line = (f"你在玩血染钟楼，现在是夜晚。\n"
                f"你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}")
        if script:
            line += f"\n你的角色说明：{script}"
        return line

    async def _ct_pick(self, do_fn, cls, sys_prompt, candidates, label,
                       empty_ok=False, fallback_target=""):
        """血染钟楼结构化单选：一次调用 + 一次重问 + 兜底（fail-closed）。

        empty_ok=True 时允许返回空 target（跳过）；否则兜底用 fallback_target。
        与角色23杀 decide_night_* 同套容错。
        """
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        me = self.info.get("name") or self.agent_id
        try:
            v = await do_fn(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ {label}失败：{e}，{me} 兜底")
            return cls(target=fallback_target, reason="（推理不可用）", fallback=True)
        if not v.target and empty_ok:
            v.fallback = False
            return v
        sid = resolve_candidate_id(v.target, candidates) if v.target else None
        if sid is not None:
            v.target = sid
            v.fallback = False
            return v
        raw = v.target
        try:
            v2 = await do_fn(
                sys_prompt + f"\n\n⚠️ 上一次返回的 target 不在候选里（返回了{raw!r}）。"
                f"请重新选择：target 只能是候选角色的 id 或名字，候选：{names}。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ {label}重问失败：{e}，{me} 兜底")
            return cls(target=fallback_target, reason="（推理不可用）", fallback=True)
        if not v2.target and empty_ok:
            v2.fallback = False
            return v2
        sid2 = resolve_candidate_id(v2.target, candidates) if v2.target else None
        if sid2 is not None:
            v2.target = sid2
            v2.fallback = False
            return v2
        print(f"  ⚠️ {label}兜底：{me} 两次返回的 target 都不在候选里"
              f"（{raw!r}、{v2.target!r}）")
        return cls(target=fallback_target, reason=v2.reason or "", fallback=True)

    async def decide_ct_poison(self, candidates: List[Dict]) -> CTPoisonChoice:
        """毒药师夜里下毒：毒谁（容错与 _ct_pick 同套；兜底毒第一个候选）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        sys_prompt = f"""{self._ct_role_line()}

今晚毒谁？选一个最该毒的人：优先毒信息角色（洗衣妇、图书管理员、调查员、
厨师、共情者、占卜师、掘墓人）或最可能带队的好人。
中毒者当晚领到的信息是假的、第二天白天技能失效。
候选（不能毒自己）：{names}
输出 JSON：{{"target": "角色id或名字", "reason": "理由"}}"""
        return await self._ct_pick(llm.do_ct_poison, CTPoisonChoice, sys_prompt,
                                  candidates, "毒药师下毒",
                                  fallback_target=candidates[0]["id"])

    async def decide_ct_pick(self, candidates: List[Dict], skill: str) -> CTPickChoice:
        """僧侣守护 / 管家选主人 / 守鸦人选人：单选，可留空（容错与 _ct_pick 同套）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        sys_prompt = f"""{self._ct_role_line()}

{skill}
候选：{names}
输出 JSON：{{"target": "角色id或名字（不选就留空）", "reason": "理由"}}"""
        return await self._ct_pick(llm.do_ct_pick, CTPickChoice, sys_prompt,
                                  candidates, "血染钟楼单选",
                                  empty_ok=True, fallback_target="")

    async def decide_ct_pair(self, candidates: List[Dict]) -> CTPairChoice:
        """占卜师夜里选两个人：测其中有没有角色21（容错与 _ct_pick 同套）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        sys_prompt = f"""{self._ct_role_line()}

今晚测哪两个人？选最想确认的两个人：最可疑的，或者最想保下来带队的人。
注意：总有一名好人对你显示为角色21（红鲱鱼），一次测中有角色21不等于其中一定有真角色21。
候选（不能测自己）：{names}
输出 JSON：{{"target1": "角色id或名字", "target2": "角色id或名字", "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        first, second = candidates[0], candidates[1]
        try:
            v = await llm.do_ct_pair(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 占卜师选人失败：{e}，{me} 兜底测前两人")
            return CTPairChoice(target1=first["id"], target2=second["id"],
                                reason="（推理不可用）", fallback=True)
        sid1 = resolve_candidate_id(v.target1, candidates)
        sid2 = resolve_candidate_id(v.target2, candidates)
        if sid1 is not None and sid2 is not None and sid1 != sid2:
            v.target1, v.target2 = sid1, sid2
            v.fallback = False
            return v
        raw = (v.target1, v.target2)
        try:
            v2 = await llm.do_ct_pair(
                sys_prompt + f"\n\n⚠️ 上一次返回的 target 不在候选里（返回了{raw!r}）。"
                f"请重新选择：target1 和 target2 只能是候选角色的 id 或名字，"
                f"且不能是同一个人，候选：{names}。",
                self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 占卜师选人重问失败：{e}，{me} 兜底测前两人")
            return CTPairChoice(target1=first["id"], target2=second["id"],
                                reason="（推理不可用）", fallback=True)
        sid1 = resolve_candidate_id(v2.target1, candidates)
        sid2 = resolve_candidate_id(v2.target2, candidates)
        if sid1 is not None and sid2 is not None and sid1 != sid2:
            v2.target1, v2.target2 = sid1, sid2
            v2.fallback = False
            return v2
        print(f"  ⚠️ 占卜师选人兜底：{me} 两次返回的 target 都不在候选里"
              f"（{raw!r}、{(v2.target1, v2.target2)!r}），改测前两人")
        return CTPairChoice(target1=first["id"], target2=second["id"],
                            reason=v2.reason or "", fallback=True)

    async def decide_ct_kill(self, candidates: List[Dict]) -> CTKillChoice:
        """角色21 Imp 夜里杀人：杀谁（容错与 _ct_pick 同套；兜底杀第一个候选）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        sys_prompt = f"""{self._ct_role_line()}

今晚杀谁？选一个最该杀的人：优先杀信息角色或最可能带队的好人。
也可以杀自己——杀死自己后一名爪牙会变成新的角色21（只有走投无路时才这么做）。
候选（包括你自己）：{names}
输出 JSON：{{"target": "角色id或名字", "reason": "理由"}}"""
        return await self._ct_pick(llm.do_ct_kill, CTKillChoice, sys_prompt,
                                  candidates, "角色21杀人",
                                  fallback_target=candidates[0]["id"])

    async def decide_ct_nominate(self, candidates: List[Dict]) -> CTNominateChoice:
        """白天提名处决：提名谁（每人每天一次机会；不提名就留空）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        sys_prompt = f"""你在玩血染钟楼，现在是白天提名。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}

你要提名谁被处决？提名最可能是角色21的人；没把握就不要提名（留空）。
每人每天只有一次提名机会，一天最多处决一人。
候选：{names}
输出 JSON：{{"target": "角色id或名字（不提名就留空）", "reason": "理由"}}"""
        return await self._ct_pick(llm.do_ct_nominate, CTNominateChoice, sys_prompt,
                                  candidates, "提名处决",
                                  empty_ok=True, fallback_target="")

    async def decide_ct_slayer(self, candidates: List[Dict]) -> CTSlayerChoice:
        """杀手白天公开点名：点谁是角色21（整局限一次；不点就留空）。"""
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        sys_prompt = f"""你在玩血染钟楼，现在是白天。
你是杀手「{self.info['name']}」。

你整局只有一次公开点名角色21的机会：点中角色21他立即死亡，点错没有惩罚但机会就没了。
现在要点名吗？要点名就选最可能是角色21的人，没把握就留空（留着以后用）。
候选：{names}
输出 JSON：{{"target": "角色id或名字（不点名就留空）", "reason": "理由"}}"""
        return await self._ct_pick(llm.do_ct_slayer, CTSlayerChoice, sys_prompt,
                                  candidates, "杀手点名",
                                  empty_ok=True, fallback_target="")

    async def decide_ct_ghost(self, nominee_name: str) -> CTGhostChoice:
        """死人幽灵票：要不要用掉全场唯一的一张幽灵票、投赞成还是反对。"""
        sys_prompt = f"""你在玩血染钟楼，你已经死了，但全场还有一张幽灵票。
你是「{self.info['name']}」（幽灵）。

现在有人提名了「{nominee_name}」处决，你要用掉你的幽灵票吗？
幽灵票整局只有一张，用完就没有了；只在你非常确信时才用。
输出 JSON：{{"use_vote": true/false, "vote_yes": true/false, "reason": "理由"}}"""
        me = self.info.get("name") or self.agent_id
        try:
            v = await llm.do_ct_ghost(sys_prompt, self._context(), **self._akw())
            v.fallback = False
            return v
        except Exception as e:
            print(f"  ⚠️ 幽灵票失败：{e}，{me} 兜底不用票")
            return CTGhostChoice(use_vote=False, vote_yes=False,
                                reason="（推理不可用）", fallback=True)

    async def report_findings(self, vote_summary: str = "",
                              want_method: bool = False) -> ReportFindings:
        """结束向 DM 汇报调查结果：认定的凶手 + 关键发现。

        失败时兜底：suspects 取自己的提名（本局投过谁），text 一句，
        不编造新结论。
        """
        candidates = [{"id": o, "name": self.ws.agents[o]["name"]}
                      for o in self.ws.agents if o != self.agent_id]
        names = "、".join(f"{c['id']}={c['name']}" for c in candidates)
        script = self.ws.role_script_text(self.agent_id)
        vote_line = f"\n本局投票结果：{vote_summary}" if vote_summary else ""
        method_line = ("\n5. method 是你认为的作案手法，一句话：谁、在哪、用何种方式杀了死者。"
                       if want_method else "")
        game_word = ("角色23杀" if self.ws.is_werewolf()
                     else ("血染钟楼" if self.ws.is_clocktower() else "剧本杀"))
        who_word = ("角色23" if self.ws.is_werewolf()
                    else ("角色21" if self.ws.is_clocktower() else "凶手"))
        ev_word = ("发言里有的事" if (self.ws.is_werewolf() or self.ws.is_clocktower())
                   else "公开线索和发言里有的事")
        fab_word = ("不要编造发言里没有的内容"
                    if (self.ws.is_werewolf() or self.ws.is_clocktower())
                    else "不要编造线索里没有的内容")
        out_json = ('{"suspects": ["角色id或名字"], "key_points": ["..."], '
                    '"text": "...", "method": "..."}' if want_method else
                    '{"suspects": ["角色id或名字"], "key_points": ["..."], "text": "..."}')
        sys_prompt = f"""你在玩{game_word}，对局结束，现在向 DM 汇报你的调查结果。
你是「{self.info['name']}」。你的绝对秘密：{self.info['secret']}
{f"你的剧本：{script}" if script else ""}{vote_line}

汇报要求：
1. suspects 是你认定的{who_word}（角色 id 或名字），可写多名；没有把握就写最怀疑的；
2. key_points 是支撑结论的关键发现，最多 3 条，每条一句话，只写{ev_word}；
3. text 是你向 DM 汇报的正文，1~3 句，先说结论再说依据；
4. {fab_word}，不要直接说出你的秘密。{method_line}
候选：{names}
输出 JSON：{out_json}"""
        me = self.info.get("name") or self.agent_id
        try:
            r = await llm.do_report(sys_prompt, self._context(), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 汇报失败：{e}，{me} 用兜底汇报")
            r = None
        if r is not None:
            mapped = []
            for s in (r.suspects or []):
                sid = resolve_candidate_id(s, candidates)
                if sid is not None and sid not in mapped:
                    mapped.append(sid)
            r.suspects = mapped
            r.key_points = list((r.key_points or [])[:3])
            if (r.text or "").strip():
                r.fallback = False
                return r
        nom = self.ws.votes.get(self.agent_id)
        suspects = [nom] if nom else []
        return ReportFindings(suspects=suspects, key_points=[],
                              text="（本局没有形成明确结论。）", fallback=True)

    async def decide_publish(self, clue_id: str) -> PublishDecision:
        """持有人自主决定是否公开一条刚到手的线索。

        只看自己的角色剧本/目标/秘密和这条线索本身；判断分两档：
        直接暴露（线索本身证明我是凶手/暴露秘密身份/写明作案行为）就藏着，
        仅有关联（只是和我沾边、可能引来注意）不构成藏的理由；公开的收益
        （洗清嫌疑、不在场佐证、推进排查、转移视线）也要算进去，中性线索
        默认公开。返回结构化决策，调用方（autoplay）负责 fail-closed 与记录。
        本方法本身不广播、不写公共上下文。
        """
        clue = self.ws.clues.get(clue_id) or {}
        clue_text = clue.get("text") or clue.get("desc") or str(clue_id)
        goals = (self.info or {}).get("goals") or []
        goals_text = "\n".join(f"- {g}" for g in goals) or "（无明确目标）"
        sys_p = self._sys_prompt()
        user_text = (
            "你刚拿到一条线索，现在要决定：公开它，还是藏着不公开。\n"
            f"这条线索：{clue_text}\n"
            f"你的目标：\n{goals_text}\n"
            "判断分两档，不要混为一谈：\n"
            "1. 直接暴露——这条线索本身证明你就是凶手、暴露你的秘密身份、"
            "或直接写明你的作案行为：藏着。\n"
            "2. 仅有关联——线索只是和你有关、可能引来注意或追问、涉及你的私事，"
            "但本身不证明你有罪：这不构成藏的理由。\n"
            "收益也要算进去：公开能洗清你的嫌疑、提供不在场佐证、推进对真凶的排查、"
            "把视线引向别人，都算对你有利；只算风险不算好处是错的。\n"
            "线索本身不指向任何人、与你的秘密无关时，没有藏的理由，默认公开。\n"
            "只按你自己的利益判断，不要猜别人会怎么想，不要编造线索里没有的内容。"
        )
        return await llm.do_publish_decision(sys_p, user_text, **self._akw())

    async def choose_whisper(self, candidates: List[Dict], chatted: List[str],
                           avoid_target: Optional[str] = None,
                           address_name: Optional[str] = None) -> Optional[WhisperChoice]:
        """私聊发言者一次定出目标+内容（结构化调用，fast 模型）。

        candidates: [{"id", "name"}] 其余玩家；chatted: 本轮已聊过的 pair
        描述（"A→B×2"），提示里给出来鼓励换目标；avoid_target: 上一轮
        刚聊过的目标 id，提示里要求这次换个人（防连续重复）。
        address_name: A2 重问时用的明确称呼对象——告诉模型这次要私聊的
        就是这个人、开头直接称呼他/她（目标不变，只纠称呼）。平时不用。
        出错/返回不合法由调用方兜底，这里返回 None 即可。
        """
        names = "\n".join(f"- {c['id']}={c['name']}" for c in candidates)
        chatted_txt = ("本轮已经聊过的：\n" + "\n".join(f"- {c}" for c in chatted)
                       if chatted else "本轮你还没和任何人私聊过。")
        avoid_txt = ""
        if avoid_target:
            avoid_name = self.ws.agents.get(avoid_target, {}).get("name", avoid_target)
            avoid_txt = (f"\n注意：你上一次刚私聊过{avoid_name}，这次换一个人，"
                         "不要连续两次找同一个人。")
        address_txt = ""
        if address_name:
            address_txt = (f"\n注意：你这次要私聊的是{address_name}，开头请直接称呼"
                           f"{address_name}（如“{address_name}，……”），不要称呼其他人。")
        extra = (
            "【私聊】现在轮到你主动找人私聊。先选一个人，再说一句私下想问/想试探的话。\n"
            f"可以私聊的人：\n{names}\n"
            f"{chatted_txt}{avoid_txt}{address_txt}\n"
            "选人原则：优先找你还没私聊过的、或者你对其证词/线索有疑问的人；"
            "一轮里可以先后找多个人，不用只盯着一个。\n"
            "说什么：1~2 句口语，像私下打听——可以问对方的不在场证明、某条线索、"
            "和死者的关系；不要直接念自己的秘密，也不要提秘密、剧本、AI。\n"
            "输出 JSON：{\"target\": \"角色id\", \"content\": \"私下说的话\"}。"
        )
        try:
            return await llm.do_whisper_choice(
                self._sys_prompt(), self._context(extra, channel="private"), **self._akw())
        except Exception as e:
            print(f"  ⚠️ 私聊选目标失败：{e}")
            return None

    def note_whisper_sent(self, target_name: str, content: str) -> None:
        """发起方自己说的话进自己的私有记忆（回复方看不到这条，只有发起方记得
        自己说过什么；_context 只读自己的 agent_private_memory，不读全量
        ws.private_chat，所以跨 pair 不会泄漏）。"""
        self.ws.agent_private_memory.setdefault(self.agent_id, []).append(
            {"role": "assistant",
             "content": f"（你私下对{target_name}说）{content}"})
        self._remember(content, "private")

    def note_whisper_reply(self, from_name: str, content: str) -> None:
        """发起方收到的回复进自己的私有记忆（对方回了什么，只有发起方记得）。

        正文存原文、发送者记在 speaker 字段里：_context 按 speaker 显示
        名字（“苏曼：……”），不再用通用“对方”；旧条目没 speaker 字段
        时回退到“对方”。"""
        self.ws.agent_private_memory.setdefault(self.agent_id, []).append(
            {"role": "user", "content": content, "speaker": from_name})

    async def reply_whisper(self, content: str, from_name: Optional[str] = None) -> str:
        """回复私聊：收到的私聊进私有记忆时带上提问者名字。

        from_name 为空时（旧调用/未知提问者）沿用通用“（玩家私下对你说）”
        写法、条目不带 speaker，_context 按“对方”显示，与旧行为一致。
        提问者已知时正文存原文、名字记在 speaker 字段里，_context 显示
        “{名字}：{正文}”，回复模型知道自己在回谁，不再靠猜。"""
        if from_name:
            entry = {"role": "user", "content": content, "speaker": from_name}
        else:
            entry = {"role": "user",
                     "content": f"（玩家私下对你说）{content}"}
        self.ws.agent_private_memory.setdefault(self.agent_id, []).append(entry)
        out = await self.speak(channel="private")
        self.ws.agent_private_memory[self.agent_id].append(
            {"role": "assistant", "content": out}
        )
        return out

    async def reply_whisper_reask(self, from_name: str) -> str:
        """重问一次私聊回复（A2 检测+重问的回复侧）。

        只由 _private_chat 在检测到称呼错位时调用，最多一次。明确告诉模型
        它在回复谁（from_name），请直接称呼此人；返回重问结果原样——即使
        仍错位也不改写、不循环。首次 reply_whisper 已把提问记进私有记忆，
        这里不再重复记；首次那条错位回复是废弃草稿（从未记录、从未播报），
        记忆里最后一条 assistant 条目与 lines_by_channel 里对应行一并换成
        重问结果，不留废弃稿（speak 会把新回复追加进 lines_by_channel，
        所以废弃行要在 speak 之前清掉）。"""
        mem = self.ws.agent_private_memory.setdefault(self.agent_id, [])
        discarded = None
        if mem and mem[-1].get("role") == "assistant":
            discarded = mem[-1].get("content")
        hint = (f"【注意】你现在要回复的是{from_name}，请直接称呼{from_name}"
                f"（如“{from_name}，……”），不要称呼其他人。")
        buf = self.lines_by_channel.get("private") or []
        if discarded is not None and buf and buf[-1] == discarded:
            buf.pop()
        out = await self.speak(channel="private", extra=hint)
        if discarded is not None and mem and mem[-1].get("content") == discarded:
            mem[-1] = {"role": "assistant", "content": out}
        else:
            mem.append({"role": "assistant", "content": out})
        return out


# ==================== DM ====================
class DMAgent:
    """旁白：阶段播报、分幕剧本下发、线索播报、结局复盘。全部模板化，零 token。"""

    def __init__(self, ws: WorldState):
        self.ws = ws

    @property
    def referee_block(self) -> str:
        """裁判侧过往教训块（开局由 autoplay 读入，见 ws.referee_experience_block）。

        DM 本身是模板播报、不调模型，这块不直接拼进任何 DM 台词——DM 台词
        进公开对话，拼进去就泄漏给玩家了。实际消费方是目标评审 judge
        （autoplay._review_goals 的提示词，只给裁判侧看）。这里暴露出来，
        供监督/复盘读取与测试断言"开局已载入"。"""
        return getattr(self.ws, "referee_experience_block", "") or ""

    def phase_line(self) -> str:
        line = self.ws.phase_lines.get(self.ws.phase)
        return f"🎬【DM】{line}" if line else ""

    # 投票阶段的通用路线提醒：与具体剧本无关，只提醒所有人把进出路线对一遍。
    # 按剧本开关：剧本 meta.vote_hint = "route"（默认）发提醒；"none" 不发
    # （慢性投毒等无入室谜题的剧本，如《示例剧本 B》，发了反而把人往“强行闯入”上带，
    # run1 里两次路线提示盖过了毒链提示）。关了返回 ""，调用方不发。
    VOTE_ROUTE_HINT = (
        "投票之前，最后想一想：凶手是怎么进入案发现场的？"
        "楼梯、窗户、水管、消防楼梯——每一条进出路线都值得对一遍时间和痕迹，再投出你的一票。"
    )

    def _route_hint_enabled(self) -> bool:
        return str((self.ws.script_meta or {}).get("vote_hint", "route")).strip().lower() != "none"

    def vote_hint(self) -> str:
        """投票阶段的通用提醒（引擎层，与剧本无关）。关了返回 ""。"""
        if not self._route_hint_enabled():
            return ""
        return f"🎬【DM】{self.VOTE_ROUTE_HINT}"

    # 终轮公聊的通用路线提醒：与具体剧本无关，只提醒所有人趁投票前把进出路线对一遍。
    # 投票阶段才提醒太晚了（《示例剧本 D》run3：提醒正常出现，但票其实已经定好了，地图/毒药仍是 0 次）。
    ROUTE_HINT = (
        "讨论到现在，凶手是怎么进出案发现场的？"
        "楼梯、窗户、水管、消防楼梯——把每一条进出路线和时间对一遍，再往下盘。"
    )

    def route_hint(self) -> str:
        """终轮公聊的通用提醒（引擎层，与剧本无关）。关了返回 ""。"""
        if not self._route_hint_enabled():
            return ""
        return f"🎬【DM】{self.ROUTE_HINT}"

    def flush_acts(self) -> List[Dict]:
        """返回刚解锁的片段（空列表表示没有新内容）。"""
        return self.ws.unlock_acts()

    def phase_narration(self) -> str:
        """纯文本版播报，控制台开场与 DM 调试用。"""
        parts: List[str] = []
        line = self.phase_line()
        if line:
            parts.append(line)
        for a in self.flush_acts():
            parts.append(f"📖【DM·剧本下发】{a.get('title', a.get('act_id'))}\n"
                         + (a.get("text") or "").strip())
        return "\n\n".join(parts)

    def _attach_hint(self, c: Dict) -> str:
        bits = []
        if c.get("media"):
            bits.append(f"{len(c['media'])} 份附件")
        if (c.get("doc") or "").strip():
            bits.append("1 份文档")
        return f"（附 {'、'.join(bits)}）" if bits else ""

    def announce_clue(self, cid: str) -> str:
        c = self.ws.clues.get(cid, {})
        return (f"🔍【DM·线索公示】{c.get('name')}（{c.get('place')}）："
                f"{c.get('desc')}{self._attach_hint(c)}")

    def hand_clue(self, cid: str, who: str, self_view: bool = True) -> str:
        c = self.ws.clues.get(cid, {})
        hint = self._attach_hint(c)
        if self_view:
            return (f"📨【DM·私下递给你】{c.get('name')}——{c.get('desc')}{hint}"
                    "　（只有你看到，公开请点「公开」）")
        return (f"📨【DM·私下交给】{who}：{c.get('name')}——{c.get('desc')}{hint}"
                "　（只有他拿到，其他人不知道）")

    def recap(self) -> str:
        r = self.ws.reveal()
        lines = [
            f"\n{'=' * 46}",
            f"【结局】{r['title']}",
            f"真凶：{r['killer_name']}　|　得票：{'、'.join(r.get('voted_names') or [r['voted_name']]) or '无人'}",
            "票型：" + ("、".join(f"{self.ws.agents[k]['name']}×{v}" for k, v in r["counts"].items())
                       or "无"),
            "-" * 46,
            r["text"] or "（剧本未提供结局文本）",
        ]
        if r["caught"]:
            lines.append("\n✅ 凶手被投出，玩家阵营获胜。")
        else:
            lines.append("\n❌ 凶手逃脱，AI 阵营获胜。")

        if r.get("undercover_ending_key"):
            uc_names = "、".join(r.get("undercover_accused_names") or []) or "无人"
            uc_counts = "、".join(
                f"{self.ws.agents[k]['name']}×{v}"
                for k, v in (r.get("undercover_counts") or {}).items()) or "无"
            lines.append(
                f"\n卧底票：{uc_names}（{uc_counts}）；"
                f"卧底{'被找到' if r.get('undercover_caught') else '未被找到'}"
                f"——{r.get('undercover_title') or ''}。")
            if r.get("undercover_text"):
                lines.append(r["undercover_text"])
            if r.get("killer_accused_personal_ending"):
                lines.append(
                    f"被投为真凶者的个人结局：{r['killer_accused_personal_ending']}。")
            if r.get("chair_transfer"):
                lines.append("议会长被投出，按手册应转让职位（引擎无职位机制，仅记录）。")

        # 青龙山抓疯子：单独一句结论，不碰投票结局。
        cap = self.ws.capture_result or {}
        if cap:
            if cap.get("success"):
                lines.append(
                    f"\n🏥 疯子已被抓住（采纳了"
                    f"{self.ws.agents.get(cap.get('plan_by') or '', {}).get('name', '')}"
                    f"的方案），各位说不定能提早出院。")
            else:
                lines.append("\n🏥 没能抓住疯子。")

        # 局骰子杀人：结算后的杀人结果（读 result["kills"]，_finish 已并入）。
        kills = (r.get("kills") or {}) if isinstance(r, dict) else {}
        if kills:
            kill_lines = []
            for victim, info in kills.items():
                kill_lines.append(
                    f"{self.ws.agents.get(info.get('attacker') or '', {}).get('name', '')}"
                    f"杀死了{self.ws.agents.get(victim, {}).get('name', victim)}"
                    f"（{info.get('weapon_name') or ''}）")
            lines.append("\n🔪 行凶结算：" + "；".join(kill_lines) + "。")
            if r.get("dice_outcome"):
                lines.append(f"骰子结局：第 {r['dice_outcome']} 种结局。")

        held = {c for bag in self.ws.bags.values() for c in bag}
        bag_names = [self.ws.clues[c].get("name") for c in held if c in self.ws.clues]
        never = [
            self.ws.clues[c].get("name") for c in self.ws.clues
            if c not in self.ws.public_clues and c not in held
        ]
        lines.append(f"有人握着没公开的：{'、'.join(bag_names) or '无'}")
        lines.append(f"始终没被找到的：{'、'.join(never) or '无'}")
        lines.append("=" * 46)
        return "\n".join(lines)



    def werewolf_recap(self) -> str:
        """角色23杀复盘：结局 + 每晚记录 + 放逐 + 存活（只读模板，零 token）。"""
        r = self.ws.result or {}
        winner = r.get("winner") or "good"
        wolf_names = "、".join(
            (self.ws.agents.get(k) or {}).get("name", k) for k in (r.get("killers") or [])) or "无"
        lines = [
            f"\n{'=' * 46}",
            f"【结局】{r.get('title') or '结局'}",
            f"胜方：{'角色23' if winner == 'wolves' else '好人'}　|　角色23：{wolf_names}",
            "-" * 46,
            (r.get("text") or "").strip() or "（剧本未提供结局文本）",
        ]
        for night in (r.get("nights") or []):
            bits = [f"第 {night.get('round')} 夜"]
            if night.get("kill_target"):
                kt = (self.ws.agents.get(night["kill_target"]) or {}).get(
                    "name", night["kill_target"])
                bits.append(f"角色23刀{kt}" + ("（被角色22救回）" if night.get("saved") else ""))
            if night.get("poison_target"):
                pt = (self.ws.agents.get(night["poison_target"]) or {}).get(
                    "name", night["poison_target"])
                bits.append(f"角色22毒死{pt}")
            if night.get("checked"):
                ck = (self.ws.agents.get(night["checked"]) or {}).get(
                    "name", night["checked"])
                bits.append(f"预言家验了{ck}（{'是角色23' if night.get('check_is_wolf') else '是好人'}）")
            if night.get("hunter_target"):
                ht = (self.ws.agents.get(night["hunter_target"]) or {}).get(
                    "name", night["hunter_target"])
                bits.append(f"猎人开枪带走{ht}")
            if night.get("guard_target"):
                gt = (self.ws.agents.get(night["guard_target"]) or {}).get(
                    "name", night["guard_target"])
                if night.get("kill_target") == night.get("guard_target") and night.get("saved"):
                    bits.append(f"守卫守护{gt}且角色22也救了他——奶穿")
                elif night.get("kill_target") == night.get("guard_target"):
                    bits.append(f"守卫守护{gt}，挡住了角色23的刀")
                else:
                    bits.append(f"守卫守护{gt}")
            dead_names = "、".join(
                (self.ws.agents.get(d) or {}).get("name", d) for d in (night.get("deaths") or []))
            bits.append(f"天亮时死亡：{dead_names or '无人'}")
            lines.append("；".join(bits) + "。")
        exiled = "、".join(r.get("voted_names") or []) or "无人"
        lines.append(f"放逐记录：{exiled}。")
        if getattr(self.ws, "idiot_revealed", False):
            idiot_name = (self.ws.agents.get("idiot") or {}).get("name", "白痴")
            lines.append(f"白痴翻牌：{idiot_name}被投票放逐时翻牌自证，免于出局（已失去投票权）。")
        duel = getattr(self.ws, "knight_duel", None) or {}
        if duel:
            kt = (self.ws.agents.get(duel.get("target") or "") or {}).get(
                "name", duel.get("target") or "")
            lines.append(
                f"骑士决斗（第 {duel.get('round')} 轮）：骑士决斗{kt}，"
                f"{'对方是角色23，角色23死' if duel.get('killed') == 'wolf' else '对方是好人，骑士自己死'}。")
        shot = getattr(self.ws, "wolf_king_shot", None) or {}
        if shot:
            st = (self.ws.agents.get(shot.get("target") or "") or {}).get(
                "name", shot.get("target") or "")
            lines.append(
                f"狼王开枪（第 {shot.get('round')} 轮）：狼王被放逐时开枪带走{st}。")
        alive_names = "、".join(
            (self.ws.agents.get(c) or {}).get("name", c) for c in self.ws.alive_ids()) or "无人"
        lines.append(f"存活：{alive_names}。")
        lines.append("=" * 46)
        return "\n".join(lines)

    def clocktower_recap(self) -> str:
        """血染钟楼复盘：结局 + 每晚记录（毒/杀/信息）+ 处决 + 幽灵票（只读模板，零 token）。"""
        r = self.ws.result or {}
        winner = r.get("winner") or "good"
        demon_names = "、".join(
            (self.ws.agents.get(k) or {}).get("name", k) for k in (r.get("killers") or [])) or "无"
        lines = [
            f"\n{'=' * 46}",
            f"【结局】{r.get('title') or '结局'}",
            f"胜方：{'坏人' if winner == 'evil' else '好人'}　|　角色21：{demon_names}",
            "-" * 46,
            (r.get("text") or "").strip() or "（剧本未提供结局文本）",
        ]
        for night in (r.get("nights") or []):
            bits = [f"第 {night.get('round')} 夜" + ("（首夜）" if night.get("first_night") else "")]
            if night.get("poison_target"):
                pt = (self.ws.agents.get(night["poison_target"]) or {}).get(
                    "name", night["poison_target"])
                bits.append(f"毒药师毒了{pt}")
            if night.get("monk_target"):
                mt = (self.ws.agents.get(night["monk_target"]) or {}).get(
                    "name", night["monk_target"])
                bits.append(f"僧侣守护{mt}")
            if night.get("kill_target"):
                kt = (self.ws.agents.get(night["kill_target"]) or {}).get(
                    "name", night["kill_target"])
                bits.append(f"角色21杀{kt}")
            if night.get("substituted"):
                st = (self.ws.agents.get(night["substituted"]) or {}).get(
                    "name", night["substituted"])
                bits.append(f"市长替死：{st}代替市长死了")
            dead_names = "、".join(
                (self.ws.agents.get(d) or {}).get("name", d) for d in (night.get("deaths") or []))
            bits.append(f"天亮时死亡：{dead_names or '无人'}")
            lines.append("；".join(bits) + "。")
        executed = "、".join(r.get("voted_names") or []) or "无人"
        lines.append(f"处决记录：{executed}。")
        if getattr(self.ws, "ct_ghost_used", None):
            ghost_names = "、".join(
                (self.ws.agents.get(g) or {}).get("name", g) for g in self.ws.ct_ghost_used)
            lines.append(f"幽灵票已用：{ghost_names}。")
        slayer = getattr(self.ws, "ct_slayer_pick", None) or {}
        if slayer:
            st = (self.ws.agents.get(slayer.get("target") or "") or {}).get(
                "name", slayer.get("target") or "")
            lines.append(
                f"杀手点名（第 {slayer.get('round')} 轮）：杀手点名{st}，"
                f"{'点中角色21，角色21死了' if slayer.get('hit') else '没点中角色21'}。")
        virgin = getattr(self.ws, "ct_virgin_record", None) or {}
        if virgin:
            vn = (self.ws.agents.get(virgin.get("nominator") or "") or {}).get(
                "name", virgin.get("nominator") or "")
            lines.append(f"处女触发（第 {virgin.get('round')} 轮）：{vn}提名了处女，被立即处决。")
        alive_names = "、".join(
            (self.ws.agents.get(c) or {}).get("name", c) for c in self.ws.alive_ids()) or "无人"
        lines.append(f"存活：{alive_names}。")
        lines.append("=" * 46)
        return "\n".join(lines)

# ==================== 记忆压缩 ====================
async def compress_history(ws: WorldState, threshold: int = 24) -> None:
    """公聊超阈值压缩。私聊只存在 agent_private_memory，天然不进全局摘要。"""
    if len(ws.global_chat_history) < threshold:
        return
    old, rest = ws.global_chat_history[:-8], ws.global_chat_history[-8:]
    text = "\n".join(f"{i['speaker']}：{i['content']}" for i in old)
    try:
        s = await llm.do_memory_summary(text, category="referee")
        ws.summary_text = s.summary_text
        ws.global_chat_history = (
            [{"speaker": "【前情摘要】", "content": s.summary_text}] + rest
        )
        print(f"  🗜️ 已压缩 {len(old)} 条历史")
    except Exception as e:
        print(f"  ⚠️ 压缩失败：{e}")


def make_agent(agent_id: str, ws: WorldState) -> CharacterAgent:
    return CharacterAgent(agent_id, ws)
