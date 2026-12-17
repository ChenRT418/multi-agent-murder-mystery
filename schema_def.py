from typing import List, Optional, Literal

from pydantic import BaseModel, Field


# ==================== LLM 输出结构 ====================
class ReflectResult(BaseModel):
    score: int = Field(description="破绽打分 1~5，越高越容易暴露秘密")
    suggestion: str = Field(description="优化建议")
    revised_content: Optional[str] = Field(None, description="修改后台词，无需修改为 null")


class JudgeResult(BaseModel):
    pass_check: bool = Field(description="true=可以放行")
    reason: str = Field(description="一句话理由")
    kind: Literal["leak", "spoil", "ooc", "contradiction", "none"] = Field(
        "none", description="驳回类型：泄密/剧透/出戏/矛盾/无"
    )
    # 判"矛盾"时必须给出两句原文，供代码核对；给不出就说明是误判
    quote_a: Optional[str] = Field(None, description="此前发言里互斥的那句原话")
    quote_b: Optional[str] = Field(None, description="待判定台词里互斥的那句原话")


class GraphNode(BaseModel):
    node_id: str
    node_type: str = Field(description="person / clue / place / motive")
    name: str
    desc: str


class GraphEdge(BaseModel):
    source: str
    target: str
    rel_type: str = Field(description="持有 / 去过 / 杀害 / 知晓 / 动机为")


class GraphExtractResult(BaseModel):
    nodes: List[GraphNode]
    edges: List[GraphEdge]


class ThoughtResult(BaseModel):
    """角色此刻的内心推理，给观众看，不进入公聊。"""

    thought: str = Field(description="1~3 句内心独白，像自言自语")
    suspect: Optional[str] = Field(None, description="目前最怀疑的角色 id，没有就 null")
    relation: Optional[str] = Field(None, description="新想到的人物关系或疑点，一句话")


class GoalItem(BaseModel):
    character: str = Field(description="角色 id")
    goal: str = Field(description="任务原文")
    done: bool
    reason: str = Field(description="一句判据，引用具体发生了什么")


class GoalReview(BaseModel):
    items: List[GoalItem]


class VoteDecision(BaseModel):
    """角色投票时的推理结果：投谁、为什么。"""

    suspect: str = Field(description="你认为是凶手的角色 id 或名字，必须来自候选列表")
    reason: str = Field(description="一两句理由，尽量引用具体线索或某人的发言")
    confidence: int = Field(3, description="把握程度 1~5")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")
    reason_derived: bool = Field(False, description="内部标记：兜底目标是否从理由文本推导（由程序设置，模型不要填）")


class BallotDecision(BaseModel):
    """逐个表决：对某个被提名人投赞成 / 不赞成。"""

    vote: bool = Field(description="true=投他（赞成指认），false=不投他")
    reason: str = Field(description="一句话理由，尽量引用具体线索或某人的发言")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class ReportFindings(BaseModel):
    """结束向 DM 汇报调查结果：认定的凶手 + 关键发现。"""

    suspects: List[str] = Field(default_factory=list,
                                description="你认定的凶手角色 id 或名字，可多名")
    key_points: List[str] = Field(default_factory=list,
                                  description="关键发现，最多 3 条，每条一句话")
    text: str = Field(description="向 DM 汇报的正文，1~3 句")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class BallotDecision(BaseModel):
    """逐个表决：对某个被提名人投赞成 / 不赞成。"""

    vote: bool = Field(description="true=投他（赞成指认），false=不投他")
    reason: str = Field(description="一句话理由，尽量引用具体线索或某人的发言")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class ReportFindings(BaseModel):
    """结束向 DM 汇报调查结果：认定的凶手 + 关键发现。"""

    suspects: List[str] = Field(default_factory=list,
                                description="你认定的凶手角色 id 或名字，可多名")
    key_points: List[str] = Field(default_factory=list,
                                  description="关键发现，最多 3 条，每条一句话")
    text: str = Field(description="向 DM 汇报的正文，1~3 句")
    method: str = Field("", description="你认为的作案手法，一句话（书面陈述时填）")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class TrustVoteDecision(BaseModel):
    """东方之星号 R1 信任/怀疑票：信任票 + 怀疑票各一。"""

    trust: str = Field(description="你最信任的人（角色 id 或名字），不能是自己")
    suspect: str = Field(description="你最怀疑的人（角色 id 或名字），不能是自己")
    reason: str = Field(description="一句话理由，尽量引用具体线索或某人的发言")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class InterrogationQuestion(BaseModel):
    """示例剧本 B侦探逼供：侦探向凶手提的一个问题。"""

    question: str = Field(description="向凶手提出的问题，一句话")


class InterrogationAnswer(BaseModel):
    """示例剧本 B侦探逼供：凶手的回答（只能用剧本里的内容，不能说谎）。"""

    answer: str = Field(description="如实回答，只能说凶手剧本里的内容；不知道就说不知道")


class CapturePlan(BaseModel):
    """青龙山抓疯子方案：用什么材料、怎么做、指认谁是疯子。"""

    materials: List[str] = Field(default_factory=list,
                                 description="要用的材料名，如绳子、水桶")
    method: str = Field(default="", description="一两句做法，如用绳子绊倒再用水桶砸晕")
    target: str = Field(default="", description="指认谁是疯子，如院长")
    fallback: bool = False


class CaptureJudgment(BaseModel):
    """青龙山抓疯子 DM 裁决：是否抓住、采纳了谁的方案、理由。"""

    success: bool = Field(default=False, description="是否抓住疯子")
    plan_by: str = Field(default="", description="采纳了谁的方案（角色 id）")
    reason: str = Field(default="", description="裁决理由")


class FloorChoice(BaseModel):
    """局骰子杀人：本轮搜证选哪张地图（楼层）。"""

    floor: str = Field(default="", description="楼层，如三楼、四楼、天台")
    fallback: bool = False


class KillAttempt(BaseModel):
    """局骰子杀人：是否动手、目标是谁、用什么凶器。"""

    target: str = Field(default="", description="要杀的角色 id 或名字，空表示放弃")
    weapon: str = Field(default="", description="凶器线索 id，空表示放弃")
    reason: str = Field(default="", description="一句话理由")
    fallback: bool = False


class PublishDecision(BaseModel):
    """持有人决定是否公开一条刚到手的线索。"""

    publish: bool = Field(description="true=公开这条线索，false=藏着不公开")
    reason: str = Field(description="一句话理由：公开对你有什么好处，或藏着能防住什么")


class WhisperChoice(BaseModel):
    """私聊发言者一次选定目标+内容：找谁私聊、私下说什么。"""

    target: str = Field(description="想私聊的角色 id，必须来自候选列表，不能是自己")
    content: str = Field(description="私下说的 1~2 句话，口语化，像私下打听或试探")


class MemorySummaryResult(BaseModel):
    summary_text: str
    key_points: List[str]


# ==================== 本地结构（不走 LLM） ====================
ActionName = Literal["speak", "whisper", "search", "ask", "vote", "show_clue",
                     "request_clue", "ask_dm", "ask_referee"]


class PlayerAction(BaseModel):
    """玩家动作统一结构体。控制台解析成它，Web 端以后发同一个结构。"""

    action: ActionName
    target: Optional[str] = Field(None, description="私聊 / 投票 / 质询对象")
    content: Optional[str] = Field(None, description="发言内容或质询问题")
    clue_id: Optional[str] = Field(None, description="出示的线索 id")


class ActionCheck(BaseModel):
    """裁判判定结果。原型阶段全部本地规则，不消耗 token。"""

    allowed: bool
    reason: str
    normalized: Optional[PlayerAction] = None


# ---------- 角色23杀夜晚结构化选择 ----------

class NightKillChoice(BaseModel):
    """角色23夜里定刀口：刀谁、为什么。"""

    target: str = Field(description="今晚要刀掉的角色 id 或名字，必须来自候选列表")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class NightCheckChoice(BaseModel):
    """预言家夜里验人：验谁。"""

    target: str = Field(description="今晚要验的角色 id 或名字，必须来自候选列表")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class NightWitchChoice(BaseModel):
    """角色22夜里用药：救不救刀口、毒不毒人。"""

    save: bool = Field(False, description="是否用解药救今晚被刀的人")
    poison_target: str = Field("", description="要毒死的人的角色 id 或名字，不用毒药就留空")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class NightHunterChoice(BaseModel):
    """猎人死时开枪：带走谁。"""

    target: str = Field(description="开枪带走的角色 id 或名字，必须来自候选列表")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class NightGuardChoice(BaseModel):
    """守卫夜里守护：守护谁（不能连续两夜守护同一人）。"""

    target: str = Field("", description="今晚要守护的角色 id 或名字，必须来自候选列表；不守护就留空")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class NightKnightChoice(BaseModel):
    """骑士白天决斗：决斗谁（整局限用一次，可跳过）。"""

    target: str = Field("", description="要决斗的角色 id 或名字，必须来自候选列表；不决斗就留空")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class NightWolfKingChoice(BaseModel):
    """狼王被投票放逐时开枪：带走谁。"""

    target: str = Field(description="开枪带走的角色 id 或名字，必须来自候选列表")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


# ---------- 血染钟楼结构化选择 ----------

class CTPoisonChoice(BaseModel):
    """毒药师夜里下毒：毒谁（每夜一个目标）。"""

    target: str = Field(description="今晚要毒的角色 id 或名字，必须来自候选列表")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class CTPickChoice(BaseModel):
    """血染钟楼夜里单选：僧侣守护 / 管家选主人 / 守鸦人选人。"""

    target: str = Field("", description="要选的角色 id 或名字，必须来自候选列表；不选就留空")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class CTPairChoice(BaseModel):
    """占卜师夜里选两个人：测其中有没有角色21。"""

    target1: str = Field(description="第一个人的角色 id 或名字，必须来自候选列表")
    target2: str = Field(description="第二个人的角色 id 或名字，必须来自候选列表，不能和第一个相同")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class CTKillChoice(BaseModel):
    """角色21 Imp 夜里杀人：杀谁（可以杀自己，杀死自己会换一名爪牙当角色21）。"""

    target: str = Field(description="今晚要杀的角色 id 或名字，必须来自候选列表")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class CTNominateChoice(BaseModel):
    """白天提名：提名谁（每人每天一次机会；不提名就留空）。"""

    target: str = Field("", description="要提名的角色 id 或名字，必须来自候选列表；不提名就留空")
    reason: str = Field(description="提名理由，一两句")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class CTSlayerChoice(BaseModel):
    """杀手白天公开点名：点谁是角色21（整局限一次；不点就留空）。"""

    target: str = Field("", description="要点名的角色 id 或名字，必须来自候选列表；不点名就留空")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")


class CTGhostChoice(BaseModel):
    """死人幽灵票：这张提名要不要用掉全场唯一的一张幽灵票、投赞成还是反对。"""

    use_vote: bool = Field(False, description="是否用掉你的幽灵票（整局只有一张，用完就没有了）")
    vote_yes: bool = Field(False, description="用票时：是否投赞成（处决被提名人）")
    reason: str = Field(description="一两句理由")
    fallback: bool = Field(False, description="内部标记：是否走了兜底（由程序设置，模型不要填）")
