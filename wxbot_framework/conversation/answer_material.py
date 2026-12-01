"""按当前话题收集群聊证据，并为会变动的公开事实提供查证路径。"""
from dataclasses import dataclass

from .context_tools import ContextToolError, ContextTools
from .evidence_tools import ConversationEvidence, tool
from .person_search import history_options, person_tools, PROFILE, SUMMARY, requested_history, resolve_request, summary_limit
from .tool_loop import run_tools
from .tool_router import ACCEPTED, REJECTED, UNAVAILABLE
from ..integrations.jev import JevError
from ..integrations.llm import LLMContentBlocked, LLMError, LLMFormatError
from ..timeutil import format_local


ROUTING = (
    {"instructions": "本轮要答的核心是否依赖近期可能变化的公开状态，需要重新查证？",
     "true": "核实某公众人物现在的任职、谁已离任或复职、某版本现状、当日结果、消息是否已证实、某作品当前的评分。"
             "包括短回复在纠正机器人的旧说法，或当前问题把新消息当作关键前提。",
     "false": "只是翻译、复述、创作、讲稳定常识、普通闲聊，或问群友和私人话题。只判断本轮想弄清的事。"},
    {"instructions": "本轮是否需要主动找本群原文或档案，才能辨清对象、解释所指内容或回答？",
     "true": "不知道指哪条旧消息、承诺、决定或人，当前材料不足，需要按话题、人物或原话搜索。"
             "要核对自己的历史说法、分析或认识一位群友、概括他某段时间的聊天、查他的档案。口语和短追问同样可能需要。",
     "false": "处理已经给出的引用本身，或只是接梗、寒暄、问一般知识。介绍或评价真实群友时，即使近期聊过，也应查本群资料。"},
    {"instructions": "如果机器人继续回这句，判断它是否在反驳上文关于真实公开主体的近期状态。无需对方提出疑问句。不要判断谁说得对。",
     "true": "正在反驳公众人物离任、复职、近期调动、媒体最新披露或类似近期可查事实。即便本句很短，也可由前文确定。",
     "false": "前文与本轮不同话题、口语玩笑、群友退群或退出游戏、纯翻译，或者不存在公开说法的纠正。"},
)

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


def _recent(snapshot):
    return [{"发言人": row.get("speaker_name", "群友"), "内容": row["text"][:400]} for row in snapshot.history[-10:]]


def material_needs(judge, question, snapshot, quote, previous):
    if judge is None:
        return False, False, False
    state = {"这轮要回答的问题": question, "明确引用": quote, "本群前文": _recent(snapshot),
             "同一人的上一轮": {"问题": previous.question, "已发回答": previous.text} if previous else None}
    try:
        scores = judge.noul(state, ROUTING, timeout=2)
    except (JevError, OSError, ValueError, TimeoutError):
        return False, False, False
    if len(scores) != len(ROUTING):
        return False, False, False
    correction = scores[2] >= 0.52
    return scores[0] >= 0.55 or correction, scores[1] >= 0.65, correction


@dataclass(frozen=True)
class AnswerMaterial:
    local: tuple
    public: tuple
    sources: tuple = ()
    person_queries: tuple = ()

    @property
    def public_text(self):
        return "\n\n".join(row["内容"] for row in self.public)


PERSON_SYSTEM = """根据问题，从本轮目录选择有用的人物资料。可以同时选几个独立工具，再根据实际结果补查。
原话适合引用与说话风格；聊天总结适合掌握一段时间的主要话题；档案适合长期情况。分析人物时结合相互补充的资料，
区分本人陈述、他人提及与玩笑。目标和时间已由程序绑定；资料足够时返回 {"完成":true}。"""


def gather_person_material(model, evidence, request, names, *, guard, logger):
    """一轮只查已确认的对象。所有执行结果共用同一份来源记录，供写作和复核。"""
    options = history_options(request.question)
    quantity = summary_limit(request.question)
    targets = {key: evidence.people[key]["name"] for key in request.targets}
    seen = {}

    def fetch(name, person=None, keywords=None, topic=""):
        if person is None and len(targets) == 1:
            person = next(iter(targets))
        if not isinstance(person, str):
            raise ContextToolError()
        if person not in targets:
            matches = [key for key, label in targets.items() if label == person]
            if len(matches) != 1:
                raise ContextToolError()
            person = matches[0]
        if keywords is not None and (not isinstance(keywords, list) or
                any(not isinstance(word, str) or not 1 <= len(word.strip()) <= 80 for word in keywords) or len(keywords) > 8):
            raise ContextToolError()
        words = options["keywords"] or keywords or []
        if not isinstance(topic, str) or len(topic) > 180:
            raise ContextToolError()
        key = name, person, tuple(words), topic
        if key not in seen:
            with guard():
                pass
            if name == "search_messages":
                value = evidence.tools.call(name, person=person, **{**options, "keywords": words})
            elif name == "summarize_person":
                if quantity is not None and not 1 <= quantity <= 5000:
                    value = evidence._person_result(person, name, "总结支持1至5000条，请缩小范围")
                else:
                    value = evidence.tools.call(name, person=person, period=options["period"], days=options["days"],
                                                limit=quantity, all_history=options["all_history"])
            elif name == "read_memory":
                value = evidence.tools.call(name, person=person, topic=topic)
            else:
                value = evidence.read_profile(person, full=names == ("read_profile",))
            seen[key] = value
            logger.info("艾特人物取材：工具=%s 人物=%s 状态=%s", name, person, value["状态"])
        return seen[key]

    catalog = ContextTools()
    for name in names:
        entry = evidence.tools.get(name)
        properties = {"person": {"type": "string", "enum": list(targets), "description": "已确认的人物编号，只有一位时可省略"}}
        if name == "search_messages":
            properties["keywords"] = entry.parameters["properties"]["keywords"]
        catalog.register(tool(name, entry.description, properties, lambda _name=name, **args: fetch(_name, **args)))
    if "read_profile" in names:
        def identify(name):
            match = evidence.find_people(name)
            candidates = [p for p in match["候选"] if p["人物编号"] in targets]
            return {"状态": match["状态"] if candidates else "不在本轮对象范围", "候选": candidates}

        entry = evidence.tools.get("find_people")
        catalog.register(tool("find_people", "核对当前提问或上文的称呼是否对应本轮人物。", entry.parameters["properties"], identify, required=("name",)))
        entry = evidence.tools.get("read_memory")
        catalog.register(tool("read_memory", "按已确认人物和可选主题补读档案条目。", entry.parameters["properties"],
                              lambda person, topic="": fetch("read_memory", person, topic=topic), required=("person",)))
    if (len(names) > 1 or request.from_context) and callable(getattr(model, "complete_json", None)):
        try:
            run_tools(model, PERSON_SYSTEM, {"当前问题": request.question, "已确认的人物": targets}, catalog,
                      guard=guard, logger=logger, rounds=2, max_tokens=None, repair=False)
        except LLMContentBlocked:
            raise
        except (LLMError, TimeoutError) as error:
            logger.info("人物工具选择提前结束：%s", type(error).__name__)
    open_analysis = len(names) == 3 and not (PROFILE.search(request.question) or SUMMARY.search(request.question))
    for person in targets:
        observed = {"read_profile" if name == "read_memory" else name for (name, key, _, _), result in seen.items()
                    if key == person and (result["消息"] or result.get("资料"))}
        used = {"read_profile" if name == "read_memory" else name for name, key, _, _ in seen if key == person}
        needed = names
        if open_analysis:
            needed = () if len(observed) >= 2 else ("search_messages", "read_profile")
        for name in needed:
            if name not in used:
                fetch(name, person)
    queries = tuple(seen.values())
    records = {r["来源编号"]: r for result in queries for r in (*result["消息"], *result.get("资料", ()))}
    return AnswerMaterial(tuple(records.values()), (), tuple(records.values()), queries)


def gather_answer_material(model, members, knowledge, message, snapshot, question, quote, *, current, search, guard, logger):
    evidence = ConversationEvidence(members, knowledge, snapshot, message, profiles=not current, model=model,
                                    guard=guard, display_timezone=getattr(members, "display_timezone", None))
    if not current:
        request = resolve_request(evidence, question)
        if request and not request.issue and (names := person_tools(request.question)):
            return gather_person_material(model, evidence, request, names, guard=guard, logger=logger)
        personal = requested_history(evidence, question, request=request) if request else None
        if personal:
            with guard():
                local = tuple(row for item in personal for row in item["消息"])
            return AnswerMaterial(local, (), local, tuple(personal))
    task = {"当前问题": question, "明确引用": quote, "当前时间": format_local(members.now()),
            "需要核对近期公开情况": current, "近期收发对话": evidence.messages(snapshot.history[-12:])}
    if current and search is not None:
        def find_public(query):
            if not isinstance(query, str) or not 2 <= len(query.strip()) <= 260:
                raise ContextToolError()
            result = search(f"{query.strip()}\n核对时间：{task['当前时间']}。优先使用近期一手来源，注明出处、发布日期和关键事实。")
            if not result.ok:
                return {"状态": "公开查询失败", "原因": result.note}
            return {"状态": "收到搜索资料", "资料": evidence.record("公开搜索结果", result.text[:5200])}
        evidence.tools.register(tool("search_public", "查询本轮涉及的近期公开事实，返回含出处的公开资料。",
                                     {"query": {"type": "string", "description": "公开主体和待核实的变更，不含群友私话"}},
                                     find_public, required=("query",)))
    initial = set(evidence.records)
    try:
        output = run_tools(model, SYSTEM, task, evidence.tools, guard=guard, logger=logger,
                           max_tokens=None, rounds=2, repair=False)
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


def review_current_answer(judge, question, reply, sources, *, now):
    if judge is None or not sources:
        return UNAVAILABLE
    try:
        scores = judge.noul({"问题": question, "当前时间": format_local(now), "拟回答": reply,
                             "本轮公开资料": sources[:10500]}, [PUBLIC_SUPPORT], timeout=3)
    except (JevError, OSError, ValueError):
        return UNAVAILABLE
    if len(scores) != 1:
        return UNAVAILABLE
    return ACCEPTED if scores[0] >= 0.75 else REJECTED
