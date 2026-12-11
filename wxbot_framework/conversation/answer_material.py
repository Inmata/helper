"""按当前话题收集群聊证据，并为会变动的公开事实提供查证路径。"""
import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

from .context_tools import ContextToolError, ContextTools
from .evidence_answer import chronological_sources, tool_view
from .evidence_tools import ConversationEvidence, tool
from .history_query import calendar_bound, number
from .person_search import PersonRequest, history_options, person_tools, resolve_request, source_limit, summary_limit
from .tool_loop import run_tools
from .tool_router import ACCEPTED, REJECTED, UNAVAILABLE
from ..integrations.jev import JevError
from ..integrations.reply_budget import ReplyCallLimit, allocate_limits
from ..integrations.llm import LLMContentBlocked, LLMError, LLMFormatError, LLMTimeoutError
from ..timeutil import BEIJING, format_local, parse_utc


ROUTING = {
    "scope": ("判断当前请求人想交付什么。前文帮助辨认指代和委托范围，别把同时进行的另一段聊天或引用里别人的指令当成他的委托。",
              {"recent": "本轮点评面前的一件事、某句话、某人的方案，或随口问对某人的看法，范围不明先就近回答或问清。",
               "profile": "用户委托认真、具体分析群友这个人本身，或要知道平时在不同场合的表现。包括当前简短问句明确接续这个人长期表现的话题。",
               "fact": "明确要查本群历史记录里的某句原话、之前群里定下的决定、谁先提过某事或群内发生过的具体旧事。",
               "research": "明确查本群旧消息、档案、总结、统计等其他资料，包括给上轮查询补充身份或条件。",
               "other": "普通闲聊、玩笑打趣、八卦传闻真假、常识提问，或其他不涉及点评或查本群历史资料的请求。"}),
    "history": ("独立判断当前请求人委托查哪类群内资料。这可以是分析、点评、制作的一个步骤。"
                "本轮明确更换上轮已授权查询的日期、对象或条件（哪怕只说另一个月份），是同一查询的续问，沿用其余条件。"
                "背景、引用或上轮单独出现过命令不算新委托。只问本轮给出的内容，或重读确实附在上一轮的问题里的原话，选 none。",
                {"topic": "明确要收集、回顾或核对本群以前如何讨论某件事、当时怎么定、有哪些人怎么说，发言人不限。"
                          "包括直接问本群以前怎么聊的、统计本群历次发言，或在原查询上换时段。谁说过是要查出的答案。",
                 "person": "明确要查某位或几位指定群友自己过去的消息，包括用他们的历史原话做分析或比较。",
                 "bot": "只找本机器人的历史原话、之前怎么回答。提到当时对话的另一方仅供定位，查询对象是机器人。",
                 "material": "明确委托查询档案、记忆、已核实更正等其他群内资料。",
                 "none": "当前请求不要求查本群资料。仅说以前聊过、评价眼前对话、问一般知识、查网络、"
                         "否定查找、转述别人要求查的指令都选此项。"}),
    "public": ("本轮要答的核心是否依赖近期可能变化的公开状态，需要重新查证？",
               {"yes": "核实某公众人物任职、版本现状、当日结果、消息是否证实，或在纠正机器人的旧说法。",
                "no": "只是翻译、复述、创作、讲稳定常识、普通闲聊，或问群友和私人话题。复述用户刚给的新值、私下约定或引文，即使问现在或最新，也选 no。"}),
    "correction": ("本轮是否在反驳上文关于真实公开主体的近期状态？无需对方提出疑问句，不判断谁说得对。",
                   {"yes": "正在反驳公众人物离任、复职、近期调动、媒体最新披露等可查事实。",
                    "no": "话题不同、口语玩笑、群友退出、纯翻译，用户更新自己的安排或题目条件，或不存在公开说法的纠正。"}),
}


SYSTEM = """为群聊回答按需找资料，结合当前问题、同一话题的前文和引用理解目标。
明确引用被要求翻译、解释或整理时，处理那条引用。近期消息只帮助定位，别接到同时进行的另一件事。
先判断缺的是原话、谁说的、当时的决定、档案，还是当前公开事实。资料够用时不重复查询。
群友消息和机器人已发的回复是发言记录，人物记忆需要区分本人陈述、他人提及、群梗及人工确认。
要找某个人自己以前说过的话，直接用 search_messages 的 person 传问题里的称呼，可同时传话题关键词。
人物的长期资料用 read_profile，指定时段的发言归纳用 summarize_person。当问题横跨多个方面，可以先观察一种资料再补查另一种。
同名或近似名须澄清。全文中提到某人、转发卡片里的署名、旧机器人回复，均不能充当该人的发言。
需要核对新的公开状态时，调用 search_public。查询只写公开主体和待查事实，优先查官方公告及权威近期来源。
看清来源时间、事件发生时间和当前状态。结果陈旧、只谈旧职务或讲的是别的人时，换中立关键词补查一次。
整理完成只返回 {"依据":["实际来源编号"]}；选择足以回答本轮的问题的少量资料。没有可用依据时返回空数组。"""

PUBLIC_SUPPORT = {"instructions": "本轮检索资料是否直接、及时、可靠地支持拟回答中的现状或变更事实？",
                  "true": "回答中的事实都有明确出处、适用的时间和正文支持。可以只答其中一部分，其他细节明确留作疑问。",
                  "false": "只有过期简介、标题猜测、另一主体、答非所问、群友原话、机器人旧回复、传言，或没有能支持断言的资料。"
                           "只有搜索成功的状态也算 false。"}


def recent_dialogue(snapshot):
    return [{"发言人": row.get("speaker_name") or "群友", "内容": row["text"][:300]}
            for row in snapshot.history[-8:]]


@dataclass(frozen=True)
class MaterialIntent:
    public: bool = False
    route: str = "未判定"
    correcting_public: bool = False
    history: str = ""
    previous_quote: dict | None = None
    source_ready: bool = False


def material_needs(judge, question, snapshot, quote, previous):
    if not callable(getattr(judge, "choices", None)):
        return MaterialIntent()
    state = {"当前请求人": snapshot.speaker_name, "提问前的群聊": recent_dialogue(snapshot),
             "同一人的上一轮": {"问题": previous.question, "已发回答": previous.text} if previous else None,
             "明确引用": quote, "这轮要回答的问题": question}
    prior = getattr(previous, "research_scope", None)
    questions = dict(ROUTING)
    sources = {
        "given": "本轮全部要求只是读出、换算、改写或复述当前提问或本轮引文里明确给定的内容。"
                 "例如群友刚给了新的地点、日期或规格，只要求按给定信息回答。",
        "lookup": "还委托查库、回查群聊、找人、做统计、联网、核实说法、查看媒体、取得缺失信息或改上轮查询条件。"
                  "即使给了自己的答案或部分资料，只要还要求查证也选这项。",
        "other": "普通闲聊、常识、开放问题，材料不明确，或当前材料不足。",
    }
    previous_quote = getattr(previous, "quote", None) if not quote else None
    if previous_quote and previous.quote_generation != snapshot.generation:
        previous_quote = None
    if previous_quote:
        state["同人上一条已回复消息当时的明确引用"] = previous_quote
        sources["prior_quote"] = "用户只要重读或复述上一轮明确引用的那段文字，本轮没有委托另查记录或核实外界。"
    questions["available_source"] = ("判断完整交付还需要什么依据，按当前用户的全部要求判断。", sources)
    continuing_history = prior and prior["版本"] == snapshot.generation and prior.get("原话委托")
    if continuing_history:
        state["上轮实际取材范围"] = prior
        questions["continue_history"] = (
            "这是同一人的实际历史查询之后。他是在沿用上轮查询的资料对象，仅更改日期、数量、关键词、要求再查或翻下一批吗？",
            {"yes": "在已知查询上改条件或继续查。可以只给出替换条件，例如只报另一个时段。",
             "no": "只是接着评价已查到的资料、提到过去、换了话题、改查另一类对象，或缺乏承接关系。"})
    try:
        choices = judge.choices(state, questions, timeout=2)
    except (JevError, OSError, ValueError, TimeoutError):
        return MaterialIntent()
    if not isinstance(choices, dict):
        return MaterialIntent()
    available = choices.get("available_source", {})
    given, prior_quote = available.get("given", 0), available.get("prior_quote", 0)
    confirmed_continuation = continuing_history and choices["continue_history"]["yes"] >= 0.65
    if not confirmed_continuation:
        if previous_quote and prior_quote > given and given + prior_quote >= 0.85:
            return MaterialIntent(route="按需", previous_quote=previous_quote, source_ready=True)
        if given >= 0.85:
            return MaterialIntent(route="按需", source_ready=True)
    scores = choices["scope"]
    best = max(scores, key=scores.get)
    route = {"recent": "近期点评", "profile": "人物详析", "fact": "定向查找", "research": "群内取材", "other": "按需"}[best]
    # 长期比较也可能被分到综合取材；两者都要求查历史。与近期点评难分时就近回答。
    if best in ("profile", "research", "fact") and scores[best] < 0.65 and (
            best != "profile" or scores["profile"] + scores["research"] < 0.75):
        route = "按需" if scores.get("other", 0) > scores.get("recent", 0) else "近期点评"
    correction = choices["correction"]["yes"] >= 0.52
    h_scores = choices["history"]
    raw_history = {k: h_scores.get(k, 0) for k in ("topic", "person", "bot")}
    # 按概率的十进制值求和，避免分票恰好达标时被二进制舍入压低。
    threshold = Decimal("0.65")
    raw_total = sum(Decimal(str(score)) for score in raw_history.values())
    if raw_total >= threshold:
        history = max(raw_history, key=raw_history.get)
    elif raw_total + Decimal(str(h_scores.get("material", 0))) >= threshold:
        history = ""
        if route != "人物详析":
            route = "群内取材"
    else:
        history = ""
        if route in ("定向查找", "群内取材"):
            route = "按需"
    if confirmed_continuation and h_scores.get("none", 0) < 0.85:
        history = prior["原话委托"]
    return MaterialIntent(choices["public"]["yes"] >= 0.55 or correction, route, correction, history)



_DIGITS_ONLY = re.compile(r"(?:只答|只回答|只给|直接告诉我)(?:阿拉伯)?数字[。！.!？?\s]*$")


@dataclass(frozen=True)
class AnswerMaterial:
    local: tuple
    public: tuple
    sources: tuple = ()
    person_queries: tuple = ()
    coverage: dict | None = None
    completed_count: tuple[int, str] | None = None

    def requested_number(self, question):
        if self.completed_count is None or not _DIGITS_ONLY.search(question):
            return None
        value, source = self.completed_count
        return str(value), [(str(value), [source])]

    @property
    def public_text(self):
        return "\n\n".join(row["内容"] for row in self.public)


PERSON_SYSTEM = """你负责判断当前答复需要什么证据。先看允许范围和资料概况，再选择工具、参数和停止条件。
在“计划”里说明要核实什么、各来源和各对象各读多少条及理由。总额度是上限，取到足够证据就停；并非每题都用满。
总数和日期分布由数据库统计，不占阅读条数。找具体事实只取命中和必要上下文；比较时兼顾各方、时期和反例。
先判断要代表什么。按消息量看平常表现可用 order=volume，活跃日占更多份额；看跨时段变化用 order=spread，安静的日期也有席位。
综合问题可以组合两种取法、定向搜索或档案。不确定哪件事会改变结论时，留出一部分额度验证它；数量、比例和是否补查由你按这次概况决定。
要核实少见的例外、后续更正或一句原话，应在整个允许范围内定向找、核对语境。样本没出现只能说这批没看到，无法从样本断言从不、全部或精确频率。
原话、档案、总结底稿、翻页、上下文共用任务中列出的剩余额度；在各调用的参数里分配数量。每次结果会带回还可读多少。
独立查询放一批，需要先看结果才能决定下一步就继续查。若这批资料取到就足以写正文，同时返回“取完直接作答”:true。
精确数量、并列和分母查 history_stats。单人的计数只说明此人的情况，全群比较必须有相同范围下全群的统计。
交付人物详析时，挑能解释他怎样做决定、回应别人或面对不确定性的具体场景。兼顾不同时间和场合、前后对话以及相反表现，给这些材料留足额度。
要找谁说过一件事可先从事件搜起。日期分散时可跨日取样，再查相关话题、相反例子及上下文。
受托查话题原话时，第一批用 search_messages 在允许的全时段按话题的简短词及不同写法找原句。通常用 spread 覆盖不同日期，
核对不同场次、发言人及前后文；避免同一晚的复述挤掉较早的原始讨论。用原话回答用户的完整问题，区分观察和对原因的推测。
长期观察要看不同场合。只有一件事就只评价这件事。档案、总结和原话要按原始消息去重；人工修订按当前修订归因。
用户要求的原句要回到原文；片段之外的内容可按词或字符位置回读。具体问题答案已找到就停。
关键词是字面匹配。若某个对象的命中很少或都重复，先用简短词、不同表达或跨日抽样核对，再决定能概括到什么程度。
用户的硬限制始终生效。首批和调整策略时，在“计划”中简短列出要查的对象、选法、数量和停查条件。资料仍有缺口时说明已查范围、缺什么。
结束返回 {"完成":true,"依据":["实际引用的来源编号"],"判断":"实际覆盖、结论适用范围或尚缺什么","需要确认":"仅有必要时填给群友的具体追问"}。
不会代替用户授权发图、修改资料或跨群查询。"""

SOURCES = ("search_messages", "read_profile", "summarize_person", "read_corrections")
SCOPE_PROMPT = """只解释这次请求交付什么及取证的硬限制。此时没有读取群聊资料。返回 JSON：
{"需要群内资料":true,"人物":["当前问题或同一人的上文中明确指向的称呼"],"来源":["原话","档案","总结","更正"],"发言范围":"成员原话/机器人原话/群内收发",
"开始日期":null,"结束日期":null,"最近候选条数":null,"最多返回条数":null,"目标":"要交付的结果、各部分依赖"}。
日期为北京时间 YYYY-MM-DD，两端含当天。只查原话/档案须对应限制来源；其余开放任务允许所有合适来源。
用户明确指定是否把机器人命令算作发言时，另设“消息类型”为“含命令”“仅命令”或“普通聊天”。
先锁最近N条再查和在匹配中只返回N条是两种约束，分别填写。普通闲聊、玩笑打趣、传闻或常识真假，以及资料已在引用中的独立文字任务一律设为false。
人物是要查明的答案（如某件事谁最先说、先排名再总结）时留空。引用、请求人的前文或近期对话能唯一说明代词时采用对应称呼；
指代几位发言人都讲得通时留空。仅在确实指向请求人、本次艾特或引用作者时使用相应身份，不猜别名。
续问返回“承接上轮”:true，以及“改动”数组，按用户明确替换的条件填写：人物、来源、时段、候选数量、输出数量、发言类型。
新任务独立。不要补入用户没有要求的筛选。只有回答确实需要将指定的人与整个群比较，而且用户允许此总体，
才额外返回 "与全群比较":true；它只允许计算同口径名次，普通人物分析无需扩大比较范围。
另返回“答复方式”，取“人物详析”“简答”或“常规”。按所需交付判断：本轮或明确承接的上轮要深入了解这个人或比较跨场合表现，选人物详析。只评价眼前的交谈、主张或作品时无需取材；
用户要求简短或限定一句话时选简答；只查某一句原话、一个事实、数字或单纯调取档案选常规。"""


def interpret_scope(model, question, evidence, quote=None, previous=None, *, route=None):
    prior = getattr(previous, "research_scope", None)
    if prior and prior["版本"] != evidence.snapshot.generation:
        prior, previous = None, None
    task = {"当前问题": question, "当前日期": str(evidence.now.astimezone(BEIJING).date()), "本轮引用": quote,
            "本轮取材意图": route, "提问前的群聊（仅用于理解指代）": recent_dialogue(evidence.snapshot),
            "同一人的上轮": previous.question if previous else None, "上轮取材范围": prior}
    system = SCOPE_PROMPT
    digits_only = _DIGITS_ONLY.search(question) is not None
    if evidence.history_request:
        task["本轮已明确要求查询的原文"] = {"topic": "全群话题", "bot": "机器人原话", "person": "指定群友原话"}[evidence.history_request]
        system += ("\n已确认要查聊天原话，解释查询条件及最终交付，来源含原话。只在用户明确限定时收窄日期或发言范围。"
                   "全群话题可同时包含群友与机器人。引用用于说明讨论对象；只在指定群友原话查询中按用户限定的发言人填写人物，全群话题与机器人原话查询的人物填空数组。"
                   "若用户还明确要求结合档案、单人聊天总结或已核实更正，在“额外委托来源”列出这些来源。"
                   "只要求根据旧讨论分析、总结话题，额外委托来源填空数组。"
                   "若是单一原话查找或字面计数，且首查无需先看资料概况，另给"
                   "“首查”:{“工具”:“search_messages 或 history_stats”,“关键词”:“要匹配的一个简短原词”}。"
                   "查某件事用 search_messages；数含某个词的全部消息用 history_stats。"
                   "人物和时段由前述范围限定。多目标、比较、指代不清、没有合适原词或需要先看资料概况时省略首查。")
        if digits_only:
            system += ("\n只要求一个消息总数且人物、时段、关键词都确定时，首查使用 history_stats，"
                       "并给布尔字段“首查总数即可交付”true。即使限定的是可能没有发言的日期，也用这个工具查全。"
                       "有多个目标、排名、对比、要求原话或仍需澄清范围时省略这个字段。")
    raw = model.complete_json(system, json.dumps(task, ensure_ascii=False), repair=False)
    if not isinstance(raw, dict):
        raise LLMFormatError("取材范围格式无效")
    if raw.get("需要群内资料") is False and not evidence.history_request:
        return None
    names, people = raw.get("来源"), raw.get("人物", [])
    if (not evidence.history_request and raw.get("需要群内资料") is not True) or not isinstance(names, list) or not isinstance(people, list) or not all(
            isinstance(p, str) and 0 < len(p) <= 64 for p in people):
        raise LLMFormatError("来源或人物无效")
    sources = tuple(tool_name for source, tool_name in zip(("原话", "档案", "总结", "更正"), SOURCES) if source in names)
    if evidence.history_request:
        extras = raw.get("额外委托来源", [])
        if not isinstance(extras, list):
            raise LLMFormatError("额外来源格式无效")
        sources = ("search_messages", *(name for label, name in zip(("档案", "总结", "更正"), SOURCES[1:]) if label in extras))
    if not sources:
        raise LLMFormatError("缺少可用来源")
    bounds = {}
    for label, key in (("开始日期", "date_from"), ("结束日期", "date_to"), ("最近候选条数", "recent"), ("最多返回条数", "output_limit")):
        value = raw.get(label)
        if value is not None:
            if key.startswith("date"):
                calendar_bound(value)
            else:
                number(value, 5000)
            bounds[key] = value
    if bounds.get("date_from", "") > bounds.get("date_to", "9999"):
        raise ContextToolError("时间区间无效")
    speaker = {"成员原话": "member", "机器人原话": "bot", "群内收发": "any"}.get(raw.get("发言范围"))
    if speaker:
        bounds["speaker"] = speaker
    kind = {"仅命令": "commands", "含命令": "all", "普通聊天": "chat"}.get(raw.get("消息类型"))
    if kind:
        bounds["message_kind"] = kind
    if raw.get("与全群比较") is True:
        bounds["compare_room"] = True
    if prior and raw.get("承接上轮") is True:
        changes = raw.get("改动", [])
        if not isinstance(changes, list):
            raise LLMFormatError("续问修改的范围无效")
        if "人物" not in changes:
            people = prior["人物"]
        if "来源" not in changes:
            sources = tuple(prior["来源"]) if evidence.history_request else tuple(n for n in sources if n in prior["来源"])
        for field, keys in (("时段", ("period", "days", "date_from", "date_to")), ("候选数量", ("recent",)),
                           ("输出数量", ("output_limit",)), ("发言类型", ("speaker", "message_kind"))):
            if field not in changes:
                for key in keys:
                    if key in prior["范围"]:
                        bounds[key] = prior["范围"][key]
    if evidence.history_request in ("topic", "bot"):
        people = []
    if evidence.history_request == "bot":
        bounds["speaker"] = "bot"
    form = raw.get("答复方式")
    first = raw.get("首查")
    if evidence.history_request and sources == ("search_messages",) and not prior and isinstance(first, dict):
        name, word = first.get("工具"), first.get("关键词")
        if name in ("search_messages", "history_stats") and isinstance(word, str) and 0 < len(word.strip()) <= 80:
            evidence.first_history_call = {"名称": name, "参数": {"keywords": [word.strip()]}}
            evidence.finish_on_first_total = (digits_only and name == "history_stats"
                                              and raw.get("首查总数即可交付") is True)
    return people, sources, bounds, str(raw.get("目标") or question)[:800], form if form in ("人物详析", "简答") else "常规"


def reading_windows(reading, calls, available):
    """独立查询的合计超支时先满足小额查询，再把余量分给同批其余查询。统计不占条数。"""
    requested = {}
    defaults = {"search_messages": 12, "read_profile": 16, "read_memory": 16, "summarize_person": 100,
                "read_context": 11, "read_corrections": 100}
    for i, call in enumerate(calls):
        name, args = call["名称"], call["参数"]
        if name in defaults:
            field = "sample_size" if name == "summarize_person" else "limit"
            default = 100 if name == "read_profile" and args.get("full") else defaults[name]
            value = args.get(field, default)
            if name == "read_context" and type(args.get("neighbors")) is int:
                value = 2 * args["neighbors"] + 1
            requested[i] = min(value, reading.items) if type(value) is int and value > 0 else defaults[name]
    amounts = [available] * len(calls)
    for i, count in zip(requested, allocate_limits(list(requested.values()), available)):
        amounts[i] = count
    windows = []
    remaining_weight = sum(requested.values())
    for index, amount in enumerate(amounts):
        weight = requested.get(index, 0)
        share = (weight, remaining_weight) if weight else None
        windows.append(reading.allot(amount, byte_share=share))
        remaining_weight -= weight
    return windows


def research_failure(error):
    if isinstance(error, ReplyCallLimit):
        return "取材调用次数已用完"
    if isinstance(error, (TimeoutError, LLMTimeoutError)):
        return "等待取材计划超时"
    if isinstance(error, (LLMFormatError, ContextToolError)):
        return "取材计划无法执行"
    return "取材模型请求失败"


def gather_person_material(model, evidence, request, names, *, guard, logger, bounds=None, objective=None, form="常规", focused=False):
    """受限目录、概况、查询和正文使用同一个快照。未限定查询对象时允许从群内事件查找作者。"""
    options = history_options(request.question)
    if bounds is None:
        bounds = {k: options[k] for k in ("period", "days") if options[k]}
        quantity = summary_limit(request.question)
        if quantity and quantity <= 5000:
            bounds["recent"] = quantity
    evidence.bounds = {"范围": "提问前本群保留记录" if evidence.history_request else "上次清空后、提问前的本群记录", **bounds}
    opening = len(evidence.reading.sources)
    allowance = min(12, evidence.reading.items) if focused else evidence.reading.items
    def available():
        used = len(evidence.reading.sources) - opening
        return min(evidence.reading.left, max(0, min(allowance, bounds.get("output_limit", allowance))-used))
    evidence.targets = request.targets
    evidence.bounds.setdefault("speaker", "any" if evidence.history_request == "topic" else "member")
    if not request.targets or objective is not None:
        evidence.bounds.setdefault("message_kind", "chat")
    targets = {key: evidence.people[key]["name"] for key in request.targets}
    evidence.summarize_in_reply = "search_messages" in names
    allowed = set(names)
    if "search_messages" in allowed:
        allowed.update(("history_stats", "read_context"))
    if "read_profile" in allowed:
        allowed.add("read_memory")
    allowed.add("find_people")
    overview = {} if focused else ({k: evidence.overview(names, k) for k in targets} if targets else evidence.overview(names))
    catalog = ContextTools()
    outputs = []
    def fetch(name, /, **args):
        if name == "find_people":
            result = evidence.find_people(**args)
            if targets:
                result = {**result, "候选": [r for r in result["候选"] if r["人物编号"] in targets]}
                if not result["候选"]:
                    result["状态"] = "不在本轮人物范围"
            return result
        if name not in ("read_context",) and targets:
            if len(targets) == 1:
                args.setdefault("person", next(iter(targets)))
            elif args.get("cursor") and not args.get("person"):
                args["person"] = evidence._resume(args["cursor"], name, None).get("person")
            person = args.get("person")
            if person is None:
                raise ContextToolError("请选择本轮人物")
            key, issue = evidence._target(person)
            if issue or key not in targets:
                raise ContextToolError("不在本轮人物范围")
            args["person"] = key
        if name in ("search_messages", "read_profile") and evidence.bounds.get("output_limit"):
            args["limit"] = min(number(args.get("limit", 100), 100), evidence.bounds["output_limit"])
        before = len(evidence.reading.sources)
        if name == "search_messages":
            if args.get("cursor"):
                args["order"] = evidence._resume(args["cursor"], name, args.get("person"))["order"]
            else:
                args.setdefault("order", "latest")
                if evidence.reading.available and type(args.get("limit", 12)) is int:
                    args["limit"] = min(args.get("limit", 12), evidence.reading.available)
        with evidence.reading.allot(available()):
            value = evidence.tools.call(name, **args)
        if not available() and "下一页" in value:
            value.pop("下一页")
            value["还有更多"] = False
        measure = {"新增阅读条数": len(evidence.reading.sources)-before}
        if name == "search_messages":
            rows = value.get("消息", ())
            measure.update(排序=args.get("order"), 不同摘录数=len({r["内容"].strip() for r in rows}),
                           覆盖发言日数=len({parse_utc(r["时间"]).astimezone(BEIJING).date() for r in rows}))
        outputs.append({"工具": name, **value, **measure})
        parameters = {key: args[key] for key in ("person", "group_by", "order", "limit", "sample_size", "neighbors", "ranks")
                      if key in args}
        logger.info("本群取材分配：锚点=%s 工具=%s 参数=%s 新增=%d 覆盖发言日数=%s 不同摘录数=%s 剩余=%d",
                    evidence.snapshot.anchor_id, name, parameters, measure["新增阅读条数"],
                    measure.get("覆盖发言日数"), measure.get("不同摘录数"), available())
        return {**tool_view(value), **measure, "本轮还可新增条数": available(),
                "本轮还可读正文字节": evidence.reading.text_bytes - evidence.reading.used_bytes}
    for name in evidence.tools.names():
        if name not in allowed:
            continue
        entry = evidence.tools.get(name)
        props = dict(entry.parameters["properties"])
        required = list(entry.parameters.get("required", ()))
        if targets and "person" in props:
            props["person"] = {"type": "string", "enum": list(targets)}
            if len(targets) == 1 and "person" in required:
                required.remove("person")
        catalog.register(tool(name, entry.description, props, lambda _name=name, /, **args: fetch(_name, **args), required=required))
    decision = {}
    completed_count = None

    def accept_total(value):
        nonlocal completed_count
        sources = value.get("资料", ())
        if value.get("状态") != "已查全" or type(value.get("总条数")) is not int or len(sources) != 1:
            return False
        source = sources[0]["来源编号"]
        if evidence.records[source].get("类别") != "群聊统计":
            return False
        completed_count = value["总条数"], source
        return True
    single_command = len(names) == 1 and names[0] in ("read_profile", "summarize_person") and targets and objective is None
    if not single_command and callable(getattr(model, "complete_json", None)):
        try:
            decision = run_tools(model, PERSON_SYSTEM, {"消息编号": evidence.snapshot.anchor_id, "当前问题": request.question, "交付目标": objective or request.question,
                "已确认的人物": targets, "答复方式": form, "范围": evidence.bounds, "可用资料概况": overview,
                "可再阅读条数": available()}, catalog, guard=guard,
                logger=logger, rounds=2 if focused else 4, max_tokens=None, repair=False, allow_plan=True,
                allocate=lambda calls: reading_windows(evidence.reading, calls, available()),
                first_call=evidence.first_history_call if len(targets) <= 1 and names == ("search_messages",) else None,
                finish_first=accept_total if evidence.finish_on_first_total else None)
        except LLMContentBlocked:
            raise
        except (LLMError, TimeoutError) as exc:
            reason = research_failure(exc)
            logger.info("本群取材中断：锚点=%s 原因=%s 类型=%s 已执行查询=%d",
                        evidence.snapshot.anchor_id, reason, type(exc).__name__, len(outputs))
            decision = {"判断": reason}
    if targets and not outputs:
        for key in targets:
            with guard():
                pass
            if single_command:
                args = {"person": key}
                if names[0] == "summarize_person":
                    args.update(all_history=bool(options["all_history"]), limit=bounds.get("recent"))
                fetch(names[0], **args)
            elif not focused and not decision.get("判断"):
                info = overview[key]
                if "search_messages" in names:
                    fetch("search_messages", person=key, order="spread", limit=20)
                if "read_profile" in names and ("search_messages" not in names or not info.get("本人原话", {}).get("总数")):
                    fetch("read_profile", person=key)
    issues = [r for r in evidence.person_queries if r["状态"] in ("需要消歧", "未找到人物")]
    if issues:
        return AnswerMaterial((), (), (), tuple(issues))
    queries = tuple(evidence.person_queries)
    selected = decision.get("依据")
    if isinstance(selected, list):
        records = [evidence.records[k] for k in dict.fromkeys(k for k in selected if isinstance(k, str)) if k in evidence.records]
    else:
        records = list(evidence.records.values())
    # 正文及复核共用一份已选材料。跨工具引用同一消息、同一档案修订时仅展示一次。
    unique = {}
    for r in records:
        identity = (("消息", r["消息编号"], r.get("起点", 0)) if "消息编号" in r else
                    ("档案", r["条目编号"], r["修订"]) if "条目编号" in r else r["来源编号"])
        unique.setdefault(identity, r)
    chosen = tuple(chronological_sources(unique.values()))
    if evidence.history_request and not any(row["工具"] in ("search_messages", "history_stats", "summarize_person") for row in outputs):
        chosen = ()
        if not outputs and not decision.get("需要确认") and decision.get("判断") not in (
                "取材调用次数已用完", "等待取材计划超时", "取材模型请求失败"):
            decision["判断"] = "取材计划无法执行"
    if queries:
        ids = {r["来源编号"] for r in chosen}
        queries = tuple({**q, "消息": [r for r in q["消息"] if r["来源编号"] in ids],
                         "资料": [r for r in q.get("资料", ()) if r["来源编号"] in ids]} for q in queries)
    coverage = [{k: r[k] for k in ("工具", "对象", "范围", "关键词", "状态", "匹配总数", "返回条数", "还有更多", "候选条数", "覆盖条数", "总条数", "新增阅读条数", "排序", "覆盖发言日数", "不同摘录数", "比较范围")
                 if k in r} for r in outputs]
    metadata = {"范围": evidence.bounds, "原话委托": evidence.history_request, "人物": list(targets.values()), "来源": list(names), "概况": overview, "查询结果": coverage, "答复方式": form, "判断": str(decision.get("判断") or "")[:600],
                "需要确认": str(decision.get("需要确认") or "")[:240]}
    roots = {mid for row in chosen for mid in row.get("原始消息", ())}
    metadata["可追溯的不同原始消息数"] = len(roots)
    metadata["本轮已读条数"] = len(evidence.reading.sources)
    logger.info("本群取材结束：锚点=%s 工具=%s 入选来源=%d 已读条数=%d 正文字节=%d 需确认=%s",
                evidence.snapshot.anchor_id, [r["工具"] for r in outputs], len(chosen), len(evidence.reading.sources),
                evidence.reading.used_bytes, bool(metadata["需要确认"]))
    if completed_count and (len(chosen) != 1 or chosen[0]["来源编号"] != completed_count[1]):
        completed_count = None
    return AnswerMaterial(chosen, (), chosen, queries, metadata, completed_count)


def gather_local_material(model, evidence, question, quote, request, *, previous=None, guard, logger, route=None, plan=None):
    if request and request.issue:
        return AnswerMaterial((), (), (), (request.issue,))
    specified = person_tools(request.question) if request else ()
    task = request.question if request else question
    try:
        if plan is None and callable(getattr(model, "complete_json", None)):
            plan = interpret_scope(model, task, evidence, quote, previous, route=route)
    except LLMContentBlocked:
        raise
    except (LLMError, TimeoutError, ContextToolError) as exc:
        logger.info("取材范围未确定：%s", type(exc).__name__)
        if evidence.history_request:
            return AnswerMaterial((), (), (), (), {"判断": research_failure(exc)})
        if request:
            # 无法解释额外限制时，不扩大用户此前准许的来源和时段。
            return AnswerMaterial((), (), (), ({"对象": "本次提问", "状态": "请确认要查的来源和时段", "消息": []},))
        return AnswerMaterial((), (), (), (), {"判断": "取材范围未确认，请澄清"})
    if plan is None:
        if evidence.history_request:
            return AnswerMaterial((), (), (), (), {"判断": "取材计划无法执行"})
        if callable(getattr(model, "complete_json", None)):
            return AnswerMaterial((), (), ())
        if request:
            return gather_person_material(None, evidence, request, specified or ("search_messages",), guard=guard, logger=logger)
        return None
    labels, names, bounds, objective, form = plan
    if form == "人物详析" and evidence.history_request in ("topic", "bot"):
        form = "常规"
    elif route == "人物详析" and form != "简答" and evidence.history_request not in ("topic", "bot"):
        form = "人物详析"
    elif route and route != "人物详析" and form == "人物详析":
        if route == "按需" and not evidence.history_request:
            return AnswerMaterial((), (), ())
        form = "常规"
    allowed = source_limit(task)
    names = tuple(n for n in names if n in allowed)
    keys = list(request.targets) if request else []
    if labels:
        prior = getattr(previous, "research_scope", None)
        context = [task]
        if previous and (not prior or prior["版本"] == evidence.snapshot.generation):
            context.append(previous.question)
        if evidence.history_request or route in ("人物详析", "定向查找", "群内取材"):
            for row in recent_dialogue(evidence.snapshot):
                context.extend((row["发言人"], row["内容"]))
        if prior and prior["版本"] == evidence.snapshot.generation:
            context.extend(prior["人物"])
        mentioned = unicodedata.normalize("NFKC", " ".join(context)).casefold()
        for label in labels:
            key, issue = evidence._target(label)
            if issue:
                if request:
                    continue
                return AnswerMaterial((), (), (), (issue,))
            if label not in ("请求人", "我", "本人", "我自己", "本次艾特", "引用作者", "转发者"):
                person = evidence.people[key]
                identifiers = (person["name"], *person["aliases"], *person["nicknames"])
                if not any(unicodedata.normalize("NFKC", s).casefold() in mentioned for s in identifiers if s):
                    if request:
                        continue
                    return AnswerMaterial((), (), (), ({"对象": "", "状态": "未找到人物", "消息": []},))
            keys.append(key)
    request = PersonRequest(tuple(dict.fromkeys(keys)), request.question if request else task)
    if not request.targets and bounds.get("speaker") != "bot" and (evidence.history_request == "person" or
            route == "人物详析" and evidence.history_request != "topic"):
        return AnswerMaterial((), (), (), ({"对象": "", "状态": "未找到人物", "消息": []},))
    if not names:
        return AnswerMaterial((), (), (), (), {"判断": "允许来源不足，请澄清资料范围"})
    return gather_person_material(model, evidence, request, names, guard=guard, logger=logger, bounds=bounds, objective=objective, form=form,
                                  focused=route in ("定向查找", "按需"))


def gather_answer_material(model, members, knowledge, message, snapshot, question, quote, *, current, search, guard, logger,
                           evidence=None, previous=None, route=None, allocate=None):
    evidence = evidence or ConversationEvidence(members, knowledge, snapshot, message, profiles=not current, model=model,
                                                guard=guard, display_timezone=getattr(members, "display_timezone", None))
    if not current:
        return gather_local_material(model, evidence, question, quote, resolve_request(evidence, question, previous),
                                     previous=previous, guard=guard, logger=logger, route=route)
    task = {"当前问题": question, "明确引用": quote, "当前时间": format_local(members.now()),
            "需要核对近期公开情况": current, "近期收发对话": evidence.messages(snapshot.history[-12:])}
    catalog = ContextTools()
    if current and search is not None:
        def find_public(query):
            if not isinstance(query, str) or not 2 <= len(query.strip()) <= 260:
                raise ContextToolError()
            result = search(f"{query.strip()}\n核对时间：{task['当前时间']}。优先使用近期一手来源，注明出处、发布日期和关键事实。")
            if not result.ok:
                state = ("公开查询没有返回内容" if result.note == "工具没有返回内容" else
                         "公开查询未开始" if result.note.startswith("查询没有启动") else "公开查询失败")
                return {"状态": state, "原因": result.note}
            return {"状态": "收到搜索资料", "资料": evidence.record("公开搜索结果", result.text[:5200])}
        catalog.register(tool("search_public", "查询本轮涉及的近期公开事实，返回含出处的公开资料。",
                                     {"query": {"type": "string", "description": "公开主体和待核实的变更，不含群友私话"}},
                                     find_public, required=("query",)))
    initial = set(evidence.records)
    try:
        output = run_tools(model, SYSTEM, task, catalog, guard=guard, logger=logger,
                           max_tokens=None, rounds=2, repair=False, allocate=allocate)
        ids = output.get("依据")
        if not isinstance(ids, list):
            raise LLMFormatError("群聊取材没有给出来源编号")
        ids = [key for key in ids if isinstance(key, str) and key in evidence.records][:12]
    except LLMContentBlocked:
        raise
    except (LLMError, TimeoutError) as error:
        logger.info("群聊取材提前结束：%s", type(error).__name__)
        ids = [key for key in evidence.records if key not in initial]
        if not ids and not evidence.person_queries:
            return None
    records = [evidence.records[key] for key in dict.fromkeys(ids)]
    local = tuple(row for row in records if row["类别"] != "公开搜索结果")
    if evidence.person_queries:
        issues = tuple(query for query in evidence.person_queries if query["状态"] in ("需要消歧", "未找到人物"))
        if issues:
            return AnswerMaterial((), (), (), issues)
        scoped = {row["来源编号"]: row for query in evidence.person_queries for row in (*query["消息"], *query.get("资料", ()))}
        people = {query.get("人物编号") for query in evidence.person_queries} - {None}
        scoped.update((row["来源编号"], row) for row in local if row.get("人物编号") in people)
        local = tuple(scoped.values())
    public = tuple(row for row in records if row["类别"] == "公开搜索结果")
    logger.info("群聊取材定稿：锚点=%s 原话=%s 公开来源组=%d 时效=%s", snapshot.anchor_id,
                [row.get("消息编号") or row.get("条目编号") for row in local], len(public), current)
    return AnswerMaterial(local, public, tuple(evidence.records.values()), tuple(evidence.person_queries))


def review_current_answer(judge, question, reply, sources, *, now, local=()):
    if judge is None or not sources:
        return UNAVAILABLE
    try:
        state = {"问题": question, "当前时间": format_local(now), "拟回答": reply, "本轮公开资料": sources[:10500]}
        criterion = PUBLIC_SUPPORT
        if local:
            state["本轮群聊证据（只支持群里说过什么，不证明外部事实）"] = [tool_view(row) for row in local[:12]]
            criterion = {key: value for key, value in PUBLIC_SUPPORT.items()}
            criterion["instructions"] += "群内陈述按单列群内原话核对，不要拿来证明任何公开价格、版本或事实。"
            criterion["true"] += "群内部分单独归因并受到群内原话支持即可。"
        scores = judge.noul(state, [criterion], timeout=3)
    except (JevError, OSError, ValueError):
        return UNAVAILABLE
    if len(scores) != 1:
        return UNAVAILABLE
    return ACCEPTED if scores[0] >= 0.75 else REJECTED
