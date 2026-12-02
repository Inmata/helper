"""Jev 的看图 / 联网搜索判断：只做决定，不调用 Magpie。

两项判断是两次独立的 ``noul`` 调用，一项失败不会影响另一项；真正的识图和搜索由调用方
执行（见 ``wxbot_framework.integrations.magpie_tools``）。``ToolTurn`` 负责一轮提问内的
预算：每项工具最多判断一次、最多记录一次实际结果；识图结果会作为搜索判断的输入。

默认阈值来自 ``tools/evaluate_tool_router.py`` 在真实艾特提问上的离线评测（样本小，仍需真机复核）：
搜索 0.7——dev 误搜 1/116、召回 7/10，未参与调参的 holdout 误搜 0/50、召回 3/4；
看图 0.6——每条样本都假定附了图，真实误判 7/176、召回 4/4，合成样本误判 1/14、召回 10/10。
看图只在已匹配到图片时才判断，实际误判面比评测假定更小；不复用主动发言的 0.25。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

VISION = "vision"
SEARCH = "search"

ACCEPTED = "accepted"
REJECTED = "rejected"
UNAVAILABLE = "unavailable"
NOT_APPLICABLE = "not_applicable"
BUDGET_EXHAUSTED = "budget_exhausted"

DEFAULT_VISION_THRESHOLD = 0.6
DEFAULT_SEARCH_THRESHOLD = 0.7
MAX_QUESTION_CHARS = 2000
MAX_SUMMARY_CHARS = 600

VISION_QUESTION = {
    "instructions": "判断这条群聊提问是否需要先看随消息附带的图片才能可靠回答。结合补充语境判断它是不是正在回答上轮追问。",
    "true": "提问针对图片本身（截图、照片、图表、界面、图中的文字），不看图就无法可靠回答。",
    "false": "看图对回答没有帮助，或提问与图片无关；只是提到图片、发表情或闲聊也算 false。补的是赛事、版本等文字条件时不看图。",
}
SEARCH_QUESTION = {
    "instructions": "判断可靠地答本轮这一问是否需要先核对公开事实。用语境理解短句，"
                    "先结合群内语境识别提问对象和意图；人物档案、昵称及群友原话用于辨认群内指代，"
                    "其中的公开说法和上轮答复都不算已验证的公开资料。只判断本轮要回答的内容。",
    "true": "回答取决于可查的近期或具体公开事实：当前价格、优惠、活动条款、库存、版本、是否已发布、赛程、赛果、"
            "队伍归属、天气、特定网页或公开人物与作品的来历。问法像吐槽或建议，但实际质疑一个可查的条件、结果、"
            "时间、出处或前提时，先查这个前提。例如商家办夺冠活动，接着问‘那他们不是不用退了？’是在核对退款条件。"
            "新补的日期、地区、平台或版本会改变结论时也查，例如问过商品好价后补‘双11’、问完哪个赛事后补‘S16’。"
            "群友提到的产品、地区政策等，若本轮要核实其实际情况，仍需查公开资料。"
            "仅名字匹配群内人物不足以排除搜索，明确指向同名公众人物时按公开对象判断。明确要求联网也查。",
    "false": "只道谢、感叹、调侃、重述、创作、稳定常识或群内私人话题；单纯询问意见、一般做法或按已知条件给建议，"
             "不需要新事实。问群友是谁、昵称指谁、个人经历、群梗来历或刚才谁说过什么，用群内资料；"
             "群内资料缺失或指代不清时应澄清，不把人名自动当作公众人物去搜。"
             "提到品牌、国家或模型来调侃群友，不因这些词就查；本轮确实要核实相关公开事实时才查。"
             "只问配件分开买还是凑单、去健身是不是自律、对已知结论怎么看，不因前文提到商品或赛事就查。",
}
ANSWER_QUESTION = {
    "instructions": "核对拟发送回答里的具体公开事实有没有得到本轮搜索资料支持；不把用户原话或机器人的前文当证据。"
                    "识图结果可以支持对图片的描述，不单凭图片核实现实中是否兑现或发生。",
    "true": "回答中的具体事实得到资料支持，时间、对象、版本或场次一致；允许口语、玩笑和基于资料的解释。"
            "没有新增事实断言、只询问缺失的比较口径或条件时也算 true，不要求每个口语表达都有出处。",
    "false": "混入资料未支持的具体事实，串用另一年的结果或其他对象；"
             "即使主答案正确，顺带报了未核实的其他比赛、日期、规则、金额或现状也算 false。",
}


@dataclass(frozen=True)
class ToolDecision:
    """一次工具判断。

    ``status`` 取值：``accepted`` / ``rejected``（Jev 已给出概率）、``unavailable``
    （未配置、调用失败或响应无效，一律不调用工具）、``not_applicable``（前提不成立，
    例如没有图片）、``budget_exhausted``（本轮该项工具已经判断过）。
    """

    tool: str
    use: bool
    status: str
    probability: float | None = None
    threshold: float | None = None
    error: str | None = None


@dataclass(frozen=True)
class ActionDecision:
    mode: str
    previous_prompt: str = ""
    probability: float | None = None
    error: str = ""
    title: str = ""
    artist: str = ""
    version: str = ""
    steps: tuple = ()
    a_cappella: bool = True
    song_evidence: tuple[str, ...] = ()


def _threshold(value, name):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{name} 应为 0–1 的数值")
    return float(value)


def _question(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("判断前需要有提问正文")
    text = text.strip()
    if len(text) > MAX_QUESTION_CHARS:
        raise ValueError(f"提问正文不能超过 {MAX_QUESTION_CHARS} 字")
    return text


def _summary(text):
    if not isinstance(text, str):
        raise ValueError("工具结果必须是字符串")
    return text.strip()[:MAX_SUMMARY_CHARS]


def read_options(options):
    """读取 ``{vision_threshold, search_threshold}``，缺省用评测得出的默认阈值。"""
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("Jev 工具判断配置必须是 JSON 对象")
    return {
        "vision_threshold": _threshold(options.get("vision_threshold", DEFAULT_VISION_THRESHOLD),
                                       "vision_threshold"),
        "search_threshold": _threshold(options.get("search_threshold", DEFAULT_SEARCH_THRESHOLD),
                                       "search_threshold"),
    }


class JevToolRouter:
    """独立判断“要不要看图”“要不要搜索”；``jev`` 为 None 时统一返回不可用。"""

    def __init__(self, jev, *, vision_threshold=DEFAULT_VISION_THRESHOLD,
                 search_threshold=DEFAULT_SEARCH_THRESHOLD):
        self.jev = jev
        self.vision_threshold = _threshold(vision_threshold, "vision_threshold")
        self.search_threshold = _threshold(search_threshold, "search_threshold")

    def decide_vision(self, *, question, has_image, context="", timeout=None):
        if type(has_image) is not bool:
            raise ValueError("has_image 必须是布尔值")
        question = _question(question)
        if not has_image:
            return ToolDecision(VISION, False, NOT_APPLICABLE)
        state = {"提问": question}
        if context:
            state["补充语境"] = _summary(context)
        return self._decide(VISION, state, VISION_QUESTION, self.vision_threshold, timeout)

    def reply_action(self, question, *, context=None, previous_prompt="", timeout=2, discover_steps=False):
        """同一批次判断本轮交付动作、是否指定歌曲及图片参考关系。"""
        if self.jev is None:
            return ActionDecision("undecided", error="not-configured")
        questions = [
            {"instructions": "结合当前艾特、引用和它实际承接的话题，判断用户是否要求机器人现在交付一张新生成或编辑后的图片。",
             "true": "要求绘制或拍出成图，包括让人入镜、安排用库里的照片拍合照、接受画图方案、明确补充正在画的图、编辑已有图片或重新出图。引用图片并说‘照这张再来一版’属于用引用图再生成。",
             "false": "发完生图要求后另问一个问题，即使提到同一人物；查进度、问旧图在哪、只说‘重试’、问怎么画、索要提示词、分析或评价图片、讨论生图模型、禁止画图或转述他人的要求。"},
            {"instructions": "结合当前话语和明确关联的前文判断画图是否需要群里发过的某张具体图片，包括机器人的旧成品。",
             "true": "明确引用或指向群聊图片，或要求在刚才那张图上改背景、改画风。档案照与一张群聊背景图合用也需要群图。",
             "false": "从文字构思新图，或只使用机器人可自行读取的人物档案照。要求库中人物出镜或合影属于后者。"},
        ]
        try:
            state = {"当前艾特正文": _question(question), "前文与引用": context}
            if previous_prompt:
                state["请求人上一次生图要求"] = previous_prompt
                questions.append({
                    "instructions": "判断当前发言出图时，是否应沿用「请求人上一次生图要求」的主题或画面设定。核对近期对话里有没有换题。",
                    "true": "当前话题仍承接这项任务，要再画一遍、按刚才说的来，或仅改变参考图和部分条件。换参考图可以保留原任务的场景。",
                    "false": "明确指定了另一套主题、指向不同的旧图、近期并行话题无法确定要接哪一个、仅问进度或闲聊。",
                })
            questions.extend((
                {"instructions": "结合当前发言和往来判断：这次要交付一条歌曲语音，还是用话回答一个问题？只在要求现在播放时判真。",
                 "true": "当面点唱、来首歌、再唱一次、让刚唱的歌换清唱或带伴奏，或正在回答机器人刚问的曲名。用疑问语气请唱某首也算。",
                 "false": "询问如何点歌、怎么才能听到带伴奏的版本、为什么全是清唱或片段太短，回答用法或原因即可。问歌手、歌单、评价、歌词、朗读歌词、转述或拒绝唱歌、要画封面也判否。"},
                {"instructions": "假设本轮确实点歌，群友是否让机器人任挑一首？",
                 "true": "只说唱首歌、随便清唱一首、你挑，自己没有选歌或指向某首。",
                 "false": "指定歌名、歌手、引用的歌，或说那首、再来一遍、这首换清唱。"},
                {"instructions": "当前群友在索取机器人能唱的歌曲清单吗？",
                 "true": "问曲库里有哪些歌、能点哪些、想看看歌单。",
                 "false": "要求现在唱歌、问某首是谁唱的，或谈别人的歌单。"},
            ))
            if discover_steps:
                questions.append({"instructions": "这次是否同时委托多个交付，或有一个执行动作必须先向群内查明事实？",
                    "true": "要求交付文字及图片/歌曲，或成品所需事实须先查群聊、档案或总结。即使最后只交一张图也算。",
                    "false": "普通文字问答（含统计后总结）、单独点歌、修改图片或用户已经直接提供全部制作要求。"})
            values = self.jev.noul(state, questions, timeout=timeout)
        except Exception as error:
            return ActionDecision("undecided", error=type(error).__name__)
        has_step_score = discover_steps and isinstance(values, (list, tuple)) and len(values) == len(questions)
        if (not isinstance(values, (list, tuple)) or len(values) not in
                ({len(questions), len(questions)-1} if discover_steps else {len(questions)})
                or any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1
                       for value in values)):
            return ActionDecision("undecided", error="invalid-probability")
        if has_step_score:
            has_action = max(values[0], values[-4], values[-2])
            if values[-1] >= 0.7 and has_action >= 0.45:
                return ActionDecision("compound", probability=has_action)
            if has_action <= 0.18:
                return ActionDecision("text", probability=values[0])
            values = values[:-1]
        sing, any_song, list_songs = values[-3:]
        if max(sing, list_songs) >= 0.8 and values[0] < 0.5:
            if list_songs > sing:
                return ActionDecision("song_list", probability=list_songs)
            return ActionDecision("song_any" if any_song >= 0.8 else "song", probability=sing)
        if values[0] < 0.8 or max(sing, list_songs) >= 0.5:
            return ActionDecision("undecided", probability=values[0])
        return ActionDecision("edit" if values[1] >= 0.7 else "create",
                             previous_prompt if previous_prompt and values[2] >= 0.8 else "", values[0])

    def decide_search(self, *, question, vision_text=None, context="", group_context=None, timeout=None):
        question = _question(question)
        state = {"提问": question}
        if vision_text is not None:
            state["看图结果"] = _summary(vision_text)
        if context:
            state["补充语境"] = _summary(context)
        if group_context:
            state["群内语境"] = group_context
        return self._decide(SEARCH, state, SEARCH_QUESTION, self.search_threshold, timeout)

    def verify_answer(self, *, question, context, evidence, answer, vision=""):
        state = {"提问": question, "补充语境": context[:600],
                 "本轮搜索资料": evidence[:6000], "拟发送的回答": answer[:1500]}
        if vision:
            state["看图结果"] = vision[:800]
        return self._decide("evidence", state, ANSWER_QUESTION, 0.65, 2)

    def _decide(self, tool, state, question, threshold, timeout=None):
        """``timeout`` 为本轮剩余时间；只在给出时传给 Jev，兼容不认识该参数的客户端。"""
        if self.jev is None:
            return ToolDecision(tool, False, UNAVAILABLE, threshold=threshold, error="not-configured")
        try:
            values = self.jev.noul(state, [dict(question)], **({} if timeout is None else {"timeout": timeout}))
        except Exception as error:  # Jev 超时、鉴权、格式错误一律不调用工具，不重试。
            return ToolDecision(tool, False, UNAVAILABLE, threshold=threshold, error=type(error).__name__)
        probability = _probability(values)
        if probability is None:
            return ToolDecision(tool, False, UNAVAILABLE, threshold=threshold, error="invalid-probability")
        use = probability >= threshold
        return ToolDecision(tool, use, ACCEPTED if use else REJECTED,
                            probability=round(probability, 3), threshold=threshold)


def _probability(values):
    if not isinstance(values, (list, tuple)) or len(values) != 1:
        return None
    value = values[0]
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        return None
    return float(value)


class ToolTurn:
    """一轮提问内的工具判断与使用预算。

    调用方先 ``consider_vision``，得到 ``use`` 后自己调用 Magpie 识图，再用
    ``record_vision`` 记下结果；随后 ``consider_search`` 会把看图结果带给 Jev。
    每项工具的判断和记录各至多一次，超过时返回 ``budget_exhausted`` 或抛
    ``ValueError``，避免同一轮重复请求。
    """

    def __init__(self, router, *, question, has_image=False):
        self.router = router
        self.question = _question(question)
        if type(has_image) is not bool:
            raise ValueError("has_image 必须是布尔值")
        self.has_image = has_image
        self._vision_decision = None
        self._search_decision = None
        self._vision_summary = None
        self._search_summary = None

    @property
    def vision_used(self):
        return self._vision_summary is not None

    @property
    def search_used(self):
        return self._search_summary is not None

    def consider_vision(self, *, context="", timeout=None):
        if self._vision_decision is not None:
            return ToolDecision(VISION, False, BUDGET_EXHAUSTED, threshold=self.router.vision_threshold)
        self._vision_decision = self.router.decide_vision(question=self.question, has_image=self.has_image,
                                                          context=context, timeout=timeout)
        return self._vision_decision

    def record_vision(self, text):
        """记录调用方实际执行的识图结果；只保留有界摘要供搜索判断使用。"""
        if self._vision_summary is not None:
            raise ValueError("本轮已记录过识图结果")
        self._vision_summary = _summary(text)

    def consider_search(self, *, context="", group_context=None, timeout=None):
        if self._search_decision is not None:
            return ToolDecision(SEARCH, False, BUDGET_EXHAUSTED, threshold=self.router.search_threshold)
        self._search_decision = self.router.decide_search(question=self.question, vision_text=self._vision_summary,
                                                          context=context, group_context=group_context, timeout=timeout)
        return self._search_decision

    def record_search(self, text):
        if self._search_summary is not None:
            raise ValueError("本轮已记录过搜索结果")
        self._search_summary = _summary(text)
