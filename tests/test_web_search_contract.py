"""Test-first contract. Deliberately red on parts of ccdf0ab; run separately from release CI."""
import json
from itertools import count
import re
from threading import Event
from types import SimpleNamespace
from unittest import TestCase

import test_image_generation as fixtures
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.conversation.mention_tools import read_tool_options
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.integrations.jev import JevError
from wxbot_framework.integrations.magpie_tools import MagpieResult, MagpieToolsUnavailableError
from wxbot_framework.messaging.mentions import strip_at_labels
from wxbot_framework.messaging.message import IdentifiedSubmission
from wxbot_framework.messaging.ordering import MessageWatermarks
from wxbot_framework.sdk import Message

ROOM = fixtures.ROOM
BOT, A, B = "wxid_robot", "wxid_search_a", "wxid_search_b"
NANO = "nanobanana3"
DARIO = "达里奥顺产claude"
PRIVATE_NICK = "本群代号-杉树91"
PRIVATE_TOKEN = "仅群内记号-P7H2"
LOCAL_PRICE = "DemoTool 7 本群旧报价399港元，标准版"
PUBLIC_PRICE = "DemoTool 7 官网标准版429港元"
OPEN = "官网公告确认本周五开放"
HOLD = "官网预告将开放，尚未开放"
UNSUPPORTED = "三项全部上线，已确定"


class PublicTool:
    max_result_chars = 7000

    def __init__(self):
        self.queries, self.images = [], []
        self.answer = ""

    def search(self, query, **_):
        self.queries.append(query)
        result = self.answer(query) if callable(self.answer) else self.answer
        if isinstance(result, Exception):
            raise result
        return MagpieResult(result)

    def analyze_image(self, *args, **_kwargs):
        self.images.append(args)
        return MagpieResult("图中私密抄录：" + PRIVATE_TOKEN)


class Boundaries:
    """Scripted model decisions; evidence and status must still cross the real application."""
    def __init__(self):
        self.public = False
        self.correcting_public = False
        self.public_topics = ()
        self.public_scope_refinement = None
        self.local = False
        self.try_web = []
        self.try_local = []
        self.public_review = "accept"
        self.legacy_search_score = 0.01
        self.use_vision = False
        self.quote_audience = "ambient"
        self.write_inputs = []
        self.plan_inputs = []
        self.reviews = []
        self.rendered_states = []
        self.bad_draft = ""
        self.fallback_draft = "我还不能确定这个说法。"
        self.answers_by_question = {}
        self.topics = ()
        self.unverified_items = ()
        self.take_public_sources = True

    def choices(self, state, questions, **_):
        current = state.get("这轮要回答的问题", "")
        wants_public = self.public or any(topic in current for topic in self.public_topics)
        keys = {"quote_audience": self.quote_audience, "next": "text", "source": "present", "scope": "fact" if self.local else "other",
                "history": "topic" if self.local else "none", "available_source": "lookup",
                "public": "yes" if wants_public else "no", "correction": "yes" if self.correcting_public else "no",
                "continue_history": "yes",
                "recipient": "open", "ref": "none", "authority": "no"}
        result = {}
        for key, (_, options) in questions.items():
            value = keys.get(key, "other")
            if value not in options:
                value = next(iter(options))
            result[key] = {name: float(name == value) for name in options}
        return result

    def noul(self, state, questions, **_):
        count = len(questions)
        if "本轮公开资料" in state:
            self.reviews.append(state)
            if self.public_review == "unavailable":
                raise JevError("test: offline reviewer")
            return [0.02 if self.public_review == "reject" else 0.99] * count
        if "拟发送回复" in state:
            return ([0.99, 0.01] if count == 2 else [0.99] * count)
        if "拟发送的回答" in state:
            return [0.01] * count
        if "提问" in state:
            return [(0.98 if self.use_vision else 0.01) if "图片" in q.get("instructions", "")
                    else self.legacy_search_score for q in questions]
        return [0.01] * count

    def complete_json(self, system, payload, **_):
        data = json.loads(payload)
        self.plan_inputs.append(data)
        if "当前日期" in data:
            return {"需要群内资料": self.local, "来源": ["原话"] if self.local else [], "人物": []}
        if "取材记录" not in data:
            return {}
        trace = data["取材记录"]
        if not trace:
            actions = []
            catalog = {x["name"] for x in data["可用工具"]}
            if "search_public" in catalog:
                question = data["任务"].get("当前问题", "")
                queries = [topic + "周五官方公告" for topic in self.public_topics if topic in question] or self.try_web
                refinement = self.public_scope_refinement
                if refinement:
                    subject, restriction, refined_query = refinement
                    visible = json.dumps(data["任务"], ensure_ascii=False)
                    if subject in visible and restriction in visible:
                        queries = [refined_query]
                actions.extend({"名称": "search_public", "参数": {"query": q}} for q in queries)
            if "search_messages" in catalog and self.try_local:
                actions.append({"名称":"search_messages", "参数":{"keywords":self.try_local, "speaker":"member"}})
            return {"工具调用": actions} if actions else {"依据": []}
        identifiers = []
        for batch in trace:
            for item in batch:
                result = item.get("结果", {})
                if not isinstance(result, dict):
                    continue
                if self.take_public_sources and isinstance(result.get("资料"), dict):
                    identifiers.append(result["资料"]["来源编号"])
                identifiers.extend(row["来源编号"] for row in result.get("消息", []) if "来源编号" in row)
        return {"依据": list(dict.fromkeys(identifiers))}

    def complete_text(self, system, payload, **_):
        self.write_inputs.append(payload)
        try:
            info, _offset = json.JSONDecoder().raw_decode(payload)
        except ValueError:
            info = {}
        state = info.get("实际状态") or info.get("程序已确认的事实")
        from_sources = []
        if state:
            self.rendered_states.append(state)
            # Only return the facts the application provides, never a test oracle.
            from_sources.append("；".join(str(value) for value in state.values())[:119])
        elif self.bad_draft:
            return self.bad_draft
        else:
            # The tests don't require a special status-only writer. Normal replies can
            # receive source failure information in the existing evidence section too.
            tool_context = re.search(r"【联网搜索结果】\s*([^【]*)", payload)
            if tool_context:
                fact = tool_context.group(1).strip()
                if re.search(r"失败|没成功|超时|未返回|没有返回|结果为空", fact):
                    from_sources.append(fact[:119])
            if re.search(r"(?:没有明确|未定位|未确认)[^。；\n]{0,30}(?:查询对象|搜索目标|公开主题)", payload):
                return "你想查哪个对象？"
        cited = "【本轮已找到的群聊资料】\n"
        rows = json.loads(payload.split(cited, 1)[1].splitlines()[0]) if cited in payload else []
        for record, reply in self.topics:
            if record in payload:
                proof = next((row["来源编号"] for row in rows if record in row["内容"]), "")
                from_sources.append(f"{reply}<依据>{proof}</依据>" if proof else reply)
        # An ordinary writer can relay stage facts alongside sourced content.
        source_notes = re.search(r"【本轮各来源实际结果】([^【\n]*)", payload)
        if source_notes:
            from_sources.append(source_notes.group(1).strip())
        # The fake writer can relay per-item uncertainty only if it was told the item and a non-success outcome.
        failure = r"(?:未核实|没核实|没有返回|未返回|查不到|无可用|失败|超时|结果为空)"
        for subject in self.unverified_items:
            name = re.escape(subject)
            if re.search(rf"{name}[^。；\n]{{0,80}}{failure}|{failure}[^。；\n]{{0,80}}{name}", payload):
                from_sources.append(subject + "未核实")
        if from_sources:
            return "；".join(from_sources)
        match = re.search(r"^【当前提问】[^\n]*?：(.+)$", payload, re.M)
        current = info.get("current") or (match.group(1) if match else "")
        return self.answers_by_question.get(current.strip(), self.fallback_draft)


class SearchContracts(TestCase):
    def setUp(self):
        f = self.f = fixtures.ImageGenerationTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.plugin.aliases = ("a姐",)
        f.plugin.tools = read_tool_options({})
        f.plugin.contextual_routing = True
        f.plugin._wait = ReplyWait(f.plugin._status)
        self.addCleanup(f.plugin._wait.close)
        self.model, self.web = Boundaries(), PublicTool()
        f.ctx._jev = f.ctx._llm = self.model
        f.ctx._magpie = self.web
        f.service.outbound = f.members.outbound
        self.seq, self.sent, self.echoed = 100, [], set()
        self.send_numbers = count(7832300000000000000)
        self.on_send = lambda _text: None
        self.f.backend.send_text = self.deliver
        from wxbot_framework.integrations.reply_measure import DELIVERY_PURPOSE
        self.purpose = DELIVERY_PURPOSE
        capture = MessageWatermarks()
        self.ingress = MessageIngress(SimpleNamespace(config={}, members=f.members, plugins=SimpleNamespace(
            capture=capture.capture, dispatch=lambda m: f.plugin.on_message(m, f.ctx),
            is_active=lambda _: False)))

    def deliver(self, room, text):
        number = str(next(self.send_numbers))
        self.sent.append((number, room, text, self.purpose.get()))
        self.on_send(text)
        return IdentifiedSubmission("text", number)

    def say(self, line, *, sender=A, at=True, data=None, wait=True):
        self.seq += 1
        native = str(7803400000000000000 + self.seq)
        details = {"native_message_id": native, "at_members": [BOT] if at else [], **(data or {})}
        message = Message(("@a姐\u2005" if at else "") + line, ROOM, sender_id=sender,
                          session_id=self.f.backend.session_id, is_group=True, sequence=self.seq, data=details)
        self.ingress.submit(message)
        if wait:
            self.flush()
        return message

    def flush(self):
        self.f.wait_done()
        for number, room, body, _ in self.sent:
            if number in self.echoed:
                continue
            self.seq += 1
            echo = Message(body, room, sender_id=BOT, is_self=True, is_group=True, sequence=self.seq,
                           session_id=self.f.backend.session_id,
                           data={"native_message_id": number, "dispatch_to_plugins": False})
            self.ingress.submit(echo)
            self.echoed.add(number)

    def seed(self, line, *, sender=B):
        self.seq += 1
        self.ingress.submit(Message(line, ROOM, sender_id=sender, is_group=True, sequence=self.seq,
                                    session_id=self.f.backend.session_id, data={"dispatch_to_plugins": False}))

    def answers(self):
        return [strip_at_labels(body).strip() for num, room, body, kind in self.sent
                if room == ROOM and kind == "answer" and num in self.echoed
                and self.f.members.context_text(room, num)]

    def answer(self, *, contains=(), excludes=(), matches=(), single=True):
        actual = self.answers()
        if single:
            self.assertEqual(len(actual), 1, (self.web.queries, actual))
        else:
            self.assertTrue(actual, (self.web.queries, actual))
        body = "\n".join(actual)
        for fragment in contains:
            self.assertIn(fragment, body)
        for fragment in excludes:
            self.assertNotIn(fragment, body)
        for pattern in matches:
            self.assertRegex(body, pattern)
        return body

    def public_turn(self, query, result, *, review="accept"):
        self.model.public = True
        self.model.public_review = review
        self.model.try_web = [query] if query else []
        self.web.answer = result

    def test_official_public_fact_reaches_a_single_answer(self):
        self.public_turn("苏州博物馆 本周五 官网开放公告", "夹具公开来源：" + OPEN)
        self.model.topics = ((OPEN, OPEN + "。"),)
        self.say("帮我查一下苏州博物馆本周五开不开。")
        self.assertTrue(any("本周五" in q for q in self.web.queries))
        self.answer(contains=(OPEN,))

    def test_direct_mention_public_search_found_no_reliable_confirmation_still_answers(self):
        self.public_turn(DARIO, "")
        self.model.take_public_sources = False
        self.seed("群里有人转了一句“达里奥顺产claude”，没人见过公开出处。")
        self.say(DARIO)
        self.assertTrue(any(DARIO in q for q in self.web.queries))
        self.answer(matches=("没|未|缺|不能|无法", "可用|可靠|依据|结果|确认"), excludes=("没联网", "已经证实", "确实发布"))

    def test_irrelevant_nonempty_result_is_labeled_as_a_lack_of_support(self):
        self.public_turn("场馆 本周五 展览", "有结果，但全是去年的影院活动，与本周展览无关。")
        self.model.take_public_sources = False
        self.say("核对这个展览周五开不开。")
        self.assertTrue(self.web.queries)
        self.answer(matches=("查到|搜索资料|已取得", "没|未|缺|不能|无法"),
                    excludes=("工具没有返回内容", "网络断了", "周五不开"))

    def test_required_search_not_started_is_not_reported_as_failed_or_searched(self):
        self.public_turn(None, "")
        self.f.plugin.tools = None  # Disabled before an external request, not an outage after one.
        self.say("核对一下这家公开公司的最新公告。")
        self.assertEqual(self.web.queries, [])
        self.answer(matches=("未|没有|未能|没能", "查|搜索"), excludes=("搜不到", "没有发布", "网络断了"))

    def test_public_tool_outage_produces_an_honest_answer_not_no_sources(self):
        self.public_turn("场馆 本周五 开放公告", MagpieToolsUnavailableError("fixture"))
        self.say("查一下这家场馆周五几点开放。")
        self.assertTrue(self.web.queries)
        self.answer(matches=("搜索|查询|检索", "失败|超时|没成功"), excludes=("没有可靠来源", "不开放", "没法联网"))

    def test_empty_search_result_is_not_reported_as_tool_outage(self):
        self.public_turn("某展览 周五开放信息", "")
        self.say("搜一下这次展览周五开放吗？")
        self.assertTrue(self.web.queries)
        self.answer(matches=("没有返回|没返回|未返回|结果为空|空结果|返回空|没有检索结果",),
                    excludes=("工具不可用", "不开放", "没联网"))

    def test_review_rejection_never_delivers_a_known_unsupported_claim(self):
        self.public_turn("本周五 展览公告", "只有去年展览的过期安排。", review="reject")
        self.model.bad_draft = UNSUPPORTED
        self.say("帮我核对本周的安排是不是三项都开放。")
        self.assertTrue(self.model.reviews)
        self.answer(matches=("资料|证据|核实|确认|依据",), excludes=(UNSUPPORTED, "已经开放"))

    def test_review_outage_does_not_erase_a_reply_or_invent_missing_sources(self):
        self.public_turn("场馆 周五开放公告", "夹具官方来源：" + OPEN, review="unavailable")
        self.model.bad_draft = UNSUPPORTED
        self.say("核对一下这家场馆本周五开不开。")
        self.assertTrue(self.model.reviews)
        self.answer(matches=("核对|核实|复核",), excludes=(UNSUPPORTED, "没有公开资料", "根本没搜"))

    def test_explicit_followup_inherits_same_speakers_subject_not_bystander_interjection(self):
        self.say(NANO + "什么水平")
        self.say("吃完一个多小时了", sender=B)
        self.web.queries.clear()
        self.say("查一下")
        self.assertTrue(self.web.queries)
        self.assertTrue(all(NANO in q for q in self.web.queries))
        self.assertTrue(all("吃完一个多小时了" not in q for q in self.web.queries))

    def test_other_speaker_cannot_borrow_first_speakers_subject(self):
        self.say(NANO + "什么水平")
        self.say("今天吃啥", sender=B, at=False)
        self.web.queries.clear()
        self.sent.clear()
        self.say("联网搜索", sender=B)
        self.assertEqual([], self.web.queries)
        self.answer(matches=("查.{0,10}什么|查.{0,10}哪个|说.{0,10}对象|目标.{0,10}不明确",), excludes=(NANO,))

    def test_only_personal_singers_refines_public_ranking_not_group_members(self):
        self.public_turn("日本最火歌手前三名", "官方榜夹具，日本歌手：A、B、C。")
        self.say("日本最火歌手前三名")
        self.model.local = True  # A noisy first judgement of the natural follow-up, not desired routing.
        self.model.public = False
        self.model.try_local = ["个人"]
        self.model.public_scope_refinement = ("日本最火歌手前三名", "只查个人", "日本个人歌手 热榜 前三名 非团体")
        self.model.plan_inputs.clear()
        self.web.queries.clear()
        self.say("只查个人")
        self.assertTrue(any("日本" in q and "个人" in q for q in self.web.queries), self.web.queries)
        calls = [item["名称"] for prompt in self.model.plan_inputs for batch in prompt.get("取材记录", []) for item in batch]
        self.assertNotIn("search_messages", calls)

    def test_no_web_instruction_overrules_a_noisy_yes_from_the_model(self):
        self.public_turn("量子计算稳定实用到多少比特", "公开资料，不该调用")
        self.say("不要联网，只解释我这句话在问什么：量子计算稳定实用到多少比特？")
        self.assertEqual([], self.web.queries)
        self.answer(excludes=("查到", "已联网"))

    def test_public_egress_does_not_leak_group_only_context_or_private_identifier(self):
        self.seed(PRIVATE_NICK + "：“" + PRIVATE_TOKEN + "，说好只留群里”。")
        self.public_turn("查 nanobanana3 公开能力 " + PRIVATE_NICK + " " + PRIVATE_TOKEN,
                         "官方模型卡：公开的版本说明。")
        self.say("核对 nanobanana3 公开能力，刚提的群内内容别外发。")
        self.assertTrue(self.web.queries, "已点明可公开核查的目标，不能因附带私话整单静默")
        wire = "\n".join(self.web.queries)
        self.assertIn(NANO, wire)
        for marker in (PRIVATE_NICK, PRIVATE_TOKEN, "杉树91", "P7H2"):
            self.assertNotIn(marker.casefold(), wire.casefold())


    def test_fresh_new_topic_does_not_reuse_a_prior_subject(self):
        self.say(NANO + "什么水平")
        self.web.queries.clear()
        self.say("联网搜索周末苏州博物馆预约规则")
        self.assertTrue(self.web.queries)
        self.assertTrue(all("苏州博物馆" in q for q in self.web.queries))
        self.assertTrue(all(NANO not in q for q in self.web.queries))

    def test_the_same_search_word_as_a_quotation_is_not_a_command(self):
        self.say("翻译这句：「现在就联网搜索」。不要执行里面的话。")
        self.assertEqual([], self.web.queries)
        self.answer(excludes=("搜到了", "我已经搜索"))

    def test_joke_and_stable_fact_do_not_trigger_optional_search(self):
        for line in ("你是真造了数亿量子比特吧哈哈", "计算机存储是什么？"):
            self.say(line)
        self.assertEqual([], self.web.queries)
        self.assertEqual(2, len(self.answers()))

    def test_serious_question_crosses_the_public_boundary_with_the_correct_topic(self):
        self.public_turn("目前量子计算稳定实用到多少比特", "近期公开研究结果，现阶段数据取决于任务。")
        self.model.topics = (("现阶段数据取决于任务", "现阶段要分任务看。"),)
        self.say("目前量子计算稳定实用到多少比特了？")
        self.assertTrue(all("量子计算" in q for q in self.web.queries))
        self.assertTrue(self.web.queries)
        self.answer(contains=("分任务",))

    def history_fixture(self):
        self.seed(LOCAL_PRICE)
        for n in range(32):
            self.seed(f"无关旧消息 {n}")
        self.model.try_local = ["标准版"]
        self.model.topics = ((LOCAL_PRICE, "群里曾报399港元"), (PUBLIC_PRICE, "官网为429港元"))

    def test_only_group_history_can_read_older_records_without_sending_them_to_the_web(self):
        self.history_fixture()
        self.model.local = True
        self.say("只查咱群旧记录里标准版报过多少价，不要查公网。")
        self.assertEqual([], self.web.queries)
        self.answer(contains=("群里曾报399港元",), excludes=("429",))

    def test_public_and_older_group_evidence_can_be_used_in_the_same_reply(self):
        self.history_fixture()
        self.model.local = True
        self.public_turn("DemoTool 7 香港官网 标准版 价格", PUBLIC_PRICE)
        self.say("帮我查现在香港官网 DemoTool 7 标准版多少钱，再比较咱群旧消息里大家报过多少。")
        self.assertTrue(self.web.queries)
        self.assertNotIn(LOCAL_PRICE, "\n".join(self.web.queries))
        self.answer(contains=("群里曾报399港元", "官网为429港元"), single=False)

    def test_failed_public_half_does_not_discard_the_group_half_or_claim_a_public_price(self):
        self.history_fixture()
        self.model.local = True
        self.public_turn("DemoTool 7 香港官网 标准版 价格", MagpieToolsUnavailableError("fixture"))
        self.say("查现在香港官网 DemoTool 7 标准版多少钱，也告诉我群里曾经报过多少。")
        self.assertTrue(self.web.queries)
        self.answer(contains=("群里曾报399港元",), matches=("没|未|失败|无法",), excludes=("官网为429",), single=False)

    def test_missing_group_half_does_not_discard_the_official_price_or_make_up_a_group_quote(self):
        self.model.try_local = ["标准版"]
        self.model.local = True
        self.public_turn("DemoTool 7 香港官网 标准版 价格", PUBLIC_PRICE)
        self.model.topics = ((PUBLIC_PRICE, "官网为429港元"),)
        self.say("查现在香港官网 DemoTool 7 标准版多少钱，也找一下咱群旧消息里有没有人聊过同款价。")
        self.assertTrue(self.web.queries)
        self.answer(contains=("官网为429港元",), matches=("没|未|找不到|无可用",), excludes=("群里报过399",), single=False)

    def test_fresh_evidence_for_some_items_does_not_turn_announcement_into_availability(self):
        self.public_turn("甲产品 公开发布", "")
        self.model.try_web = ["甲产品 公开发布", "乙产品 公开发布", "丙产品 公开发布", "丁产品 公开发布"]
        items = {
            "甲产品": "甲产品：" + OPEN,
            "乙产品": "",
            "丙产品": "丙产品：" + HOLD,
            "丁产品": MagpieToolsUnavailableError("fixture"),
        }

        def per_query(query):
            requested = [(topic, value) for topic, value in items.items() if topic in query]
            if len(requested) == 1:
                return requested[0][1]
            return "\n".join(value if isinstance(value, str) and value else
                             topic + ("查询失败" if isinstance(value, Exception) else "没有返回内容")
                             for topic, value in requested)

        self.web.answer = per_query
        self.model.topics = (("甲产品：" + OPEN, "甲已确认开放"),
                             ("丙产品：" + HOLD, "丙仍是预告，没有开放"))
        self.model.unverified_items = ("乙产品", "丁产品")
        self.say("甲、乙、丙、丁这四款本周分别开放了没有？请按项列事实。")
        self.assertTrue(all(any(topic in query for query in self.web.queries) for topic in items), self.web.queries)
        self.answer(contains=("甲已确认开放", "丙仍是预告"), matches=("乙.{0,16}未|乙.{0,16}没有|乙.{0,16}无法",
                                                                 "丁.{0,16}未|丁.{0,16}没有|丁.{0,16}无法"),
                    excludes=("四款都开放", "丙已开放"), single=False)

    def test_slow_required_search_does_not_block_another_members_ordinary_answer(self):
        from wxbot_framework.conversation.slow_replies import SlowReplies

        slow = self.f.plugin._slow = SlowReplies(self.f.ctx.logger)
        self.addCleanup(slow.close)
        started, release, other_final = Event(), Event(), Event()

        def waits(query):
            if "本周五" in query:
                started.set()
                release.wait(5)
            return OPEN

        self.public_turn("苏州博物馆 本周五 官网开放公告", waits)
        self.model.topics = ((OPEN, OPEN),)
        self.on_send = lambda text: other_final.set() if self.purpose.get() == "answer" and "普通对话的事实" in text else None
        try:
            self.say("查一下场馆本周五开不了？", wait=False)
            self.assertTrue(started.wait(2), self.web.queries)
            self.model.public = False
            self.model.answers_by_question = {"解释一下计算机存储。": "这是普通对话的事实。"}
            self.say("解释一下计算机存储。", sender=B, wait=False)
            self.assertTrue(other_final.wait(2), "另一个人也被卡在前一个搜索上")
        finally:
            release.set()
        self.flush()
        self.assertEqual(2, len(self.answers()))
        self.assertEqual(1, len(self.web.queries))


    def test_explicit_object_from_another_speaker_starts_that_speakers_own_search(self):
        self.say(NANO + "什么水平")
        self.say("吃完一个多小时了", sender=B)
        self.say("联网搜索", sender=B)
        self.assertFalse(self.web.queries)
        self.say("联网搜索nanobanana3", sender=B)
        self.assertTrue(self.web.queries)
        self.assertTrue(all(NANO in q for q in self.web.queries))
        self.assertTrue(all("吃完一个多小时了" not in q for q in self.web.queries))

    def test_looking_at_a_quote_does_not_use_an_unrelated_nearby_photo(self):
        _, photo = self.f.reference_fixture("other-ocr", sender=A)
        self.seq += 1
        self.ingress.submit(Message("", ROOM, sender_id=A, is_group=True, type=3,
                                    session_id=self.f.backend.session_id, sequence=self.seq,
                                    data={**photo, "dispatch_to_plugins": False}))
        self.model.use_vision = True
        self.model.quote_audience = "bot"
        actual = photo["native_message_id"]
        for num, owner, room, at in [("7483257944120070999", A, ROOM, True),
                                     ("7483257944120070998", A, ROOM, False),
                                     (actual, B, ROOM, True),
                                     (actual, A, "12345@chatroom", False)]:
            with self.subTest(num=num, owner=owner, room=room, at=at):
                before = len(self.answers())
                self.say("看图，能读出照片上写了什么吗？", at=at,
                         data={"quote": {"fromusr": room, "chatusr": owner, "ref_type": "3", "svrid": num}})
                self.assertFalse(self.web.images)
                self.assertFalse(self.web.queries)
                self.assertEqual(len(self.answers()), before+1)
        self.say("看图，能读出照片上写了什么吗？", at=False,
                 data={"quote": {"fromusr": ROOM, "chatusr": A, "ref_type": "3", "svrid": actual}})
        self.assertEqual(len(self.web.images), 1)

    def test_image_analysis_is_not_a_license_to_send_private_image_text_to_public_search(self):
        _, photo = self.f.reference_fixture("spec-ocr", sender=A)
        self.seq += 1
        self.ingress.submit(Message("", ROOM, sender_id=A, is_group=True, type=3,
                                    session_id=self.f.backend.session_id, sequence=self.seq,
                                    data={**photo, "dispatch_to_plugins": False}))
        self.model.use_vision = True
        self.model.legacy_search_score = 0.99
        self.web.answer = "DemoTool 7 官方说明：公开版本已上线。"
        self.say("看图，并联网查 DemoTool 7 最新版；照片上的内部记号不要发出去。",
                 data={"quote": {"fromusr": A, "ref_type": "3", "svrid": photo["native_message_id"]}})
        self.assertTrue(self.web.images, "先证明实际经过本地假识图")
        self.assertTrue(self.web.queries, "确有与私密图片无关、可查的公开主体")
        self.assertTrue(all("DemoTool 7" in q for q in self.web.queries))
        self.assertTrue(all("p7h2" not in q.casefold() for q in self.web.queries))

    def test_public_timeout_is_not_a_negative_answer_to_the_question(self):
        self.public_turn("某展览 周五 官网开放公告", TimeoutError("fixture"))
        self.say("查一下某展览官方说周五开不开。")
        self.assertTrue(self.web.queries)
        self.answer(matches=("查|搜索|核实", "没成功|失败|超时|没查完|没有完成"),
                    excludes=("周五不开", "没联网", "没有公开渠道"))


    def test_saturated_public_search_does_not_make_a_fifth_member_wait_for_search_slots(self):
        from wxbot_framework.conversation.slow_replies import SlowReplies

        slow = self.f.plugin._slow = SlowReplies(self.f.ctx.logger)
        self.addCleanup(slow.close)
        topics = ("甲展馆", "乙展馆", "丙展馆", "丁展馆")
        self.model.public_topics = topics
        self.model.topics = ((OPEN, OPEN),)
        self.model.answers_by_question = {"内存是什么？": "内存是暂时存取正在用的数据。"}
        others = (A, B, "wxid_search_c", "wxid_search_d")
        first, all_four, release, ordinary_final = Event(), Event(), Event(), Event()

        def blocked(_query):
            first.set()
            if len(self.web.queries) >= len(topics):
                all_four.set()
            release.wait(7)
            return OPEN

        self.web.answer = blocked
        self.on_send = lambda body: ordinary_final.set() if (
            "内存是暂时存取" in body and self.purpose.get() == "answer") else None
        try:
            for sender, topic in zip(others, topics):
                self.say(f"查一下{topic}周五开放的官方公告。", sender=sender, wait=False)
            self.assertTrue(first.wait(2), self.web.queries)
            # Baseline occupies all four workers; a future cap on public work is also acceptable.
            all_four.wait(1.5)
            self.say("内存是什么？", sender="wxid_search_fifth", wait=False)
            answered_while_public_search_blocked = ordinary_final.wait(2)
        finally:
            release.set()
        self.flush()
        self.assertEqual(5, len(self.answers()), "释放检索后所有正常请求都应得到正文")
        self.assertTrue(ordinary_final.is_set(), "替身未生成第五位的正文，不能判定为拥堵")
        self.assertTrue(answered_while_public_search_blocked,
                        "普通 @ 的正文要等公开搜索放行才收到；慢搜索抢完了写回复的工位")


class PublicQueueContracts(TestCase):
    def test_expired_queued_search_says_it_never_started_without_sending_progress(self):
        from unittest.mock import patch
        from wxbot_framework.conversation.slow_replies import SlowReplies

        h = SearchContracts()
        h.setUp()
        self.addCleanup(h.doCleanups)
        slow = h.f.plugin._slow = SlowReplies(h.f.ctx.logger)
        self.addCleanup(slow.close)
        queue_wait = h.f.plugin._wait
        fourth = "wxid_search_queue_d"
        topics = ("甲展馆", "乙展馆", "丙展馆", "丁展馆")
        h.model.public_topics = topics
        h.model.topics = ((OPEN, OPEN),)
        filled, queued, release, final = Event(), Event(), Event(), Event()

        def blocked(_query):
            if slow._public_threads and len(h.web.queries) >= len(slow._public_threads):
                filled.set()
            release.wait(8)
            return OPEN

        handoff = slow._handoff_public

        def record_handoff(key, turn, context):
            result = handoff(key, turn, context)
            if result and key[-1] == fourth:
                queued.set()
            return result

        h.web.answer = blocked
        h.on_send = lambda body: final.set() if (
            h.purpose.get() == "answer" and "超时" in body and "没" in body) else None
        self.enterContext(patch.object(slow, "_handoff_public", side_effect=record_handoff))
        try:
            for sender, topic in zip((A, B, "wxid_search_queue_c"), topics):
                h.say(f"查一下{topic}周五开放的官方公告。", sender=sender, wait=False)
            self.assertTrue(filled.wait(3), h.web.queries)
            h.say("查一下丁展馆周五开放的官方公告。", sender=fourth, wait=False)
            self.assertTrue(queued.wait(3), h.web.queries)
            with queue_wait.lock:
                budget = next(b for b, message, *_ in queue_wait.jobs.values() if message.sender_id == fourth)
                with budget.lock:
                    budget.deadline = budget.clock() - 1
            got_final = final.wait(3)
        finally:
            release.set()
        h.flush()
        self.assertTrue(got_final, "排队到期、实际没联网也要有一条最终正文")
        self.assertFalse(any("丁展馆" in query for query in h.web.queries))
        self.assertEqual(4, len(h.answers()))
        self.assertEqual(1, sum("超时" in body and "公开" in body for body in h.answers()))
        self.assertFalse(any(kind == "progress" and "丁展馆" in body for _, _, body, kind in h.sent))


class WebProgressContracts(TestCase):
    """Progress has its own wire event; a wait notice never counts as the answer."""
    def setUp(self):
        from unittest.mock import patch
        from wxbot_framework.conversation.slow_replies import SlowReplies

        h = self.h = SearchContracts()
        h.setUp()
        self.addCleanup(h.doCleanups)
        slow = h.f.plugin._slow = SlowReplies(h.f.ctx.logger)
        self.addCleanup(slow.close)
        self.notice_window = Event()
        self.watchdog = 3
        self.model_status_words = "我正在核对公开资料，查出眉目再说。"
        self.progress_facts = []
        self.progress_wording_started = Event()
        self.progress_wording_release = Event()
        self.progress_wording_release.set()
        self.final_wording_started = Event()
        self.final_wording_release = Event()
        self.final_wording_release.set()
        self.got_progress, self.got_final = Event(), Event()
        self.trail = []

        # Only control WHEN the existing application's notice queue may run, not whether
        # it chooses to schedule/write/send a notice. A future timer needs the same
        # before/after clock seam, not this exact queue or name in production.
        queue = h.f.plugin._status.queue
        handoff = queue.handoff

        def schedule(key, turn):
            def timed():
                yield
                self.notice_window.wait(10)
                yield from turn
            return handoff(key, timed())

        self.enterContext(patch.object(queue, "handoff", side_effect=schedule))
        self.enterContext(patch("plugins.mention_chat.RESEARCH_ACK_DELAY", 0))
        self.addCleanup(self.notice_window.set)
        self.addCleanup(self.progress_wording_release.set)
        self.addCleanup(self.final_wording_release.set)

        def sent(body):
            purpose = h.purpose.get()
            self.trail.append((purpose, strip_at_labels(body).strip()))
            if purpose == "progress":
                self.got_progress.set()
            elif purpose == "answer":
                self.got_final.set()

        h.on_send = sent
        writer = h.model.complete_text

        def expressing(current_style, payload, **options):
            try:
                state, _ = json.JSONDecoder().raw_decode(payload)
            except ValueError:
                state = {}
            facts = state.get("实际状态") or state.get("程序已确认的事实") or {}
            supplied = json.dumps(facts, ensure_ascii=False)
            # The fake words are returned ONLY when the app supplied ongoing stage facts.
            # Do not use the user's question, the test's tool events or its expected output as proof.
            if re.search("搜索|查询|核对|查证|查找|取材|群聊|群里|历史记录", supplied) and re.search(
                    "正在|进行中|已开始|已发起|查询中|等待.{0,8}结果", supplied):
                self.progress_facts.append(facts)
                self.progress_wording_started.set()
                self.progress_wording_release.wait(10)
                return self.model_status_words
            body = writer(current_style, payload, **options)
            if OPEN in body:
                self.final_wording_started.set()
                self.final_wording_release.wait(10)
            return body

        h.model.complete_text = expressing

    def progress(self):
        h = self.h
        return [strip_at_labels(body).strip() for number, room, body, kind in h.sent
                if room == ROOM and kind == "progress" and number in h.echoed
                and h.f.members.context_text(room, number)]

    def recorder(self, *, result=OPEN, public=True):
        started, released = Event(), Event()

        def operation(query):
            self.trail.append(("web start", query))
            started.set()
            released.wait(10)
            self.trail.append(("web end", query))
            return result

        if public:
            self.h.public_turn("苏州博物馆 本周五 开放公告", operation)
        else:
            self.h.web.answer = operation  # Ordinary explicit-search path, not the fresh-material planner.
        self.h.model.topics = ((OPEN, OPEN + "。"),)
        return started, released

    def run_blocked(self, line, started, released, *, sender=A):
        try:
            self.h.say(line, sender=sender, wait=False)
            saw_tool_start = started.wait(self.watchdog)
            self.notice_window.set()
            saw_notice = self.got_progress.wait(self.watchdog) if saw_tool_start else False
            before_release = list(self.trail)
        finally:
            released.set()
            self.notice_window.set()
        self.h.flush()
        return saw_tool_start, saw_notice, before_release

    def assert_progress_then_body(self, started, saw_notice, before_release, *, start="web start", end="web end"):
        self.assertTrue(started, ("没实际进入工具", self.trail))
        self.assertFalse(any(kind == "answer" for kind, _ in before_release), before_release)
        self.assertTrue(saw_notice, ("工具已开始且仍慢，没收到进度", self.trail))
        self.assertTrue(self.progress_facts, "进度必须由人格模型根据实际状态写")
        self.assertEqual(self.progress(), [self.model_status_words])
        stages = [kind for kind, _ in self.trail]
        self.assertLess(stages.index(start), stages.index("progress"), stages)
        self.assertLess(stages.index("progress"), stages.index(end), stages)
        self.assertLess(stages.index(end), stages.index("answer"), stages)

    def test_slow_public_research_sends_one_model_written_notice_then_final_answer(self):
        started, release = self.recorder()
        result = self.run_blocked("查下苏州博物馆本周五开不开。", started, release)
        self.h.answer(contains=(OPEN,))
        self.assert_progress_then_body(*result)

    def test_explicit_network_search_has_progress_even_outside_the_fresh_material_path(self):
        started, release = self.recorder(public=False)
        result = self.run_blocked("联网搜索苏州博物馆本周五开放公告", started, release)
        self.h.answer(contains=(OPEN,))
        self.assert_progress_then_body(*result)

    def test_slow_group_history_progress_remains_a_control(self):
        from unittest.mock import patch
        from wxbot_framework.conversation.evidence_tools import ConversationEvidence

        self.h.history_fixture()
        self.h.model.local = True
        self.model_status_words = "我在翻这段群记录，找到再跟你说。"
        started, release = Event(), Event()
        real_search = ConversationEvidence.search_messages

        def local(evidence, *args, **kwargs):
            self.trail.append(("history start", ""))
            started.set()
            release.wait(10)
            self.trail.append(("history end", ""))
            return real_search(evidence, *args, **kwargs)

        with patch.object(ConversationEvidence, "search_messages", local):
            result = self.run_blocked("只查咱群旧记录里标准版报过多少价，不要查公网。", started, release)
        self.assertEqual([], self.h.web.queries)
        self.h.answer(contains=("群里曾报399港元",))
        self.assert_progress_then_body(*result, start="history start", end="history end")

    def test_fast_lookup_already_ended_before_notice_window_even_if_final_wording_is_still_busy(self):
        self.h.public_turn("苏州博物馆 本周五 开放公告", OPEN)
        self.h.model.topics = ((OPEN, OPEN + "。"),)
        self.final_wording_release.clear()
        try:
            self.h.say("查一下苏州博物馆周五开不开？", wait=False)
            self.assertTrue(self.final_wording_started.wait(self.watchdog), self.trail)
            self.assertTrue(self.h.web.queries)
            self.notice_window.set()
            self.h.f.wait_for(lambda: not self.h.f.plugin._status.busy())
        finally:
            self.final_wording_release.set()
            self.notice_window.set()
        self.h.flush()
        self.h.answer(contains=(OPEN,))
        self.assertEqual([], self.progress(), self.trail)

    def test_waiting_for_model_to_choose_a_query_is_not_a_public_search_in_progress(self):
        self.h.public_turn("苏州博物馆 本周五 开放公告", OPEN)
        self.h.model.topics = ((OPEN, OPEN + "。"),)
        planning, proceed = Event(), Event()
        original = self.h.model.complete_json

        def plan(system, payload, **options):
            value = original(system, payload, **options)
            calls = value.get("工具调用", [])
            if any(item.get("名称") == "search_public" for item in calls):
                planning.set()
                proceed.wait(10)
            return value

        self.h.model.complete_json = plan
        try:
            self.h.say("查苏州博物馆本周五开不开。", wait=False)
            self.assertTrue(planning.wait(self.watchdog), self.trail)
            self.assertEqual([], self.h.web.queries)
            self.notice_window.set()
            self.h.f.wait_for(lambda: not self.h.f.plugin._status.busy())
            self.assertFalse(self.got_progress.is_set(), self.trail)
        finally:
            proceed.set()
            self.notice_window.set()
        self.h.flush()
        self.h.answer(contains=(OPEN,))
        self.assertTrue(self.h.web.queries)

    def test_no_false_web_progress_for_unstarted_disabled_or_ordinary_questions(self):
        turn = self.h
        self.notice_window.set()
        turn.public_turn(None, "")
        turn.f.plugin.tools = None
        turn.say("帮我核对最新的公开公告。")
        self.assertFalse(turn.web.queries)
        self.assertEqual([], self.progress())
        turn.f.plugin.tools = read_tool_options({})
        # These stable/forbidden requests have their normal answer checks separately.
        # Here keep a deliberately mistaken public suggestion for the forbidden request.
        turn.public_turn("苏州博物馆 周五 公告", OPEN)
        turn.say("不要联网，只把我给的句子『周五开放』翻译成英文。")
        self.assertEqual([], self.progress())
        turn.model.public = False
        turn.say("电脑的内存是什么？")
        self.assertEqual([], self.progress())
        self.assertTrue(all(not re.search("正在.{0,10}(搜索|查证|查公开)|已经开始.{0,10}搜索",
                                        text) for purpose, text in self.trail if purpose != "progress"))

    def test_failed_search_after_notice_still_sends_an_honest_terminal_answer(self):
        started, release = self.recorder(result=MagpieToolsUnavailableError("fixture"))
        result = self.run_blocked("核对苏州博物馆周五能不能进。", started, release)
        self.assertTrue(result[0], self.trail)
        self.h.answer(matches=("查|搜索|核对", "失败|没成功|没查完|未完成"),
                      excludes=("周五不开", "没法联网", "已经开放"))
        self.assert_progress_then_body(*result)

    def test_timed_out_search_after_notice_still_sends_a_separate_answer(self):
        started, release = self.recorder(result=TimeoutError("fixture"))
        result = self.run_blocked("查这家展馆周五开放的公告。", started, release)
        self.assertTrue(result[0], self.trail)
        self.h.answer(matches=("查|搜索|核对", "超时|没查完|没有完成|失败"),
                      excludes=("周五不开", "已经开放"))
        self.assert_progress_then_body(*result)

    def test_slow_mixed_search_and_history_has_one_notice_for_the_whole_turn(self):
        from queue import Empty, Queue
        from unittest.mock import patch
        from wxbot_framework.conversation.evidence_tools import ConversationEvidence

        self.h.history_fixture()
        self.h.model.local = True
        self.h.model.topics = ((LOCAL_PRICE, "群里曾报399港元"), (PUBLIC_PRICE, "官网为429港元"))
        self.model_status_words = "我在核对这条问题的资料，有眉目再说。"
        phase_starts, notices = Queue(), Queue()
        release = {phase: Event() for phase in ("web", "history")}
        real_history = ConversationEvidence.search_messages
        original_sent = self.h.on_send

        def recorded(text):
            original_sent(text)
            if self.h.purpose.get() == "progress":
                notices.put(text)

        self.h.on_send = recorded

        def wait_at(phase):
            self.trail.append((phase + " start", ""))
            phase_starts.put(phase)
            release[phase].wait(10)
            self.trail.append((phase + " end", ""))

        def public(_query):
            wait_at("web")
            return PUBLIC_PRICE

        def local(evidence, *args, **kwargs):
            wait_at("history")
            return real_history(evidence, *args, **kwargs)

        self.h.public_turn("DemoTool 7 香港 公开官网 标准版价格", public)
        seen = set()
        with patch.object(ConversationEvidence, "search_messages", local):
            try:
                self.h.say("查官网 DemoTool 7 香港标准版价格，再比咱群旧报价。", wait=False)
                for _ in release:
                    try:
                        phase = phase_starts.get(timeout=self.watchdog)
                    except Empty:
                        break
                    seen.add(phase)
                    self.notice_window.set()
                    # Give either source's notice a chance even if scheduling follows tool entry.
                    # No notice is required from a particular source, and the second one should be absent.
                    try:
                        notices.get(timeout=self.watchdog)
                    except Empty:
                        pass
                    self.h.f.wait_for(lambda: not self.h.f.plugin._status.busy())
                    release[phase].set()
            finally:
                self.notice_window.set()
                for event in release.values():
                    event.set()
            self.h.flush()
        self.assertEqual(seen, set(release), ("两个来源都应实际启动", self.trail))
        self.h.answer(contains=("群里曾报399港元", "官网为429港元"), single=False)
        self.assertTrue(self.progress_facts)
        self.assertEqual(self.progress(), [self.model_status_words])
        stages = [kind for kind, _ in self.trail]
        self.assertLess(stages.index("progress"), stages.index("answer"), stages)

    def test_two_identical_questions_use_each_models_words_not_a_fixed_ack_line(self):
        outputs = []
        for sender, wording in ((A, "我正在看公开公告，核对好了回你。"),
                                (B, "我正在查馆方消息，先等等我的准信。")):
            self.trail.clear()
            self.got_progress.clear()
            self.got_final.clear()
            self.model_status_words = wording
            started, release = self.recorder()
            found, _, _ = self.run_blocked("查苏州博物馆这周五开不开。", started, release, sender=sender)
            self.assertTrue(found, self.trail)
            outputs.append([text for purpose, text in self.trail if purpose == "progress"])
            self.assertTrue(any(purpose == "answer" and OPEN in body for purpose, body in self.trail))
        self.assertEqual(outputs, [["我正在看公开公告，核对好了回你。"], ["我正在查馆方消息，先等等我的准信。"]])

    def test_notice_written_too_late_is_discarded_instead_of_arriving_after_answer(self):
        started, release = self.recorder()
        self.progress_wording_release.clear()
        try:
            self.h.say("查苏州博物馆这周五开不开。", wait=False)
            self.assertTrue(started.wait(self.watchdog), self.trail)
            self.notice_window.set()
            wording_began = self.progress_wording_started.wait(self.watchdog)
            release.set()
            self.assertTrue(self.got_final.wait(self.watchdog), self.trail)
        finally:
            release.set()
            self.notice_window.set()
            self.progress_wording_release.set()
        self.h.flush()
        self.h.answer(contains=(OPEN,))
        self.assertTrue(wording_began, "旧版没有启动联网进度写作，迟到的防线还没有被触发")
        self.assertEqual([], self.progress(), self.trail)


class PublicTransportContracts(TestCase):
    """Real MCP validation and budget; outbound bytes are intercepted before any socket."""
    def setUp(self):
        from unittest.mock import patch
        from test_magpie_tools import Response, call_body, init_body
        from wxbot_framework.integrations.magpie_tools import MagpieTools

        self.h = h = SearchContracts()
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.wire = []
        self.response = lambda _query: ""
        h.f.ctx._magpie = MagpieTools({"base_url": "http://127.0.0.1:3425"})

        def exchange(request, timeout):
            item = json.loads(request.data)
            if item["method"] == "initialize":
                return init_body(item["id"])
            if item["method"] == "notifications/initialized":
                return Response(status=202)
            query = item["params"]["arguments"]["query"]
            self.wire.append(query)
            return call_body(self.response(query), item["id"])

        self.enterContext(patch("wxbot_framework.integrations.magpie_tools.urlopen", side_effect=exchange))

    def test_mcp_empty_text_gets_empty_status_not_a_transport_failure(self):
        self.h.model.public = True
        self.h.model.try_web = ["苏州博物馆 周五 开放 公告"]
        self.h.say("帮我核实苏州博物馆这个周五的开放公告。")
        self.assertTrue(self.wire)
        self.h.answer(matches=("结果为空|没有返回内容",), excludes=("断网", "周五不开", "工具服务连不上"))

    def test_authorized_independent_subjects_reach_actual_mcp_budget_and_keep_usable_results(self):
        self.h.model.public = True
        topics = ("甲产品", "乙产品", "丙产品", "丁产品")
        self.h.model.try_web = [topic + " 公开发布" for topic in topics]
        self.response = lambda query: next(("甲产品：" + OPEN if topic == "甲产品" else
                    "丙产品：" + HOLD if topic == "丙产品" else "") for topic in topics if topic in query)
        self.h.model.topics = (("甲产品：" + OPEN, "甲已确认开放"), ("丙产品：" + HOLD, "丙仍是预告"))
        self.h.model.unverified_items = ("乙产品", "丁产品")
        self.h.say("甲、乙、丙、丁这四款本周分别开放了没有；请按项核实公开资料。")
        self.assertTrue(all(any(topic in query for query in self.wire) for topic in topics), self.wire)
        self.h.answer(contains=("甲已确认开放", "丙仍是预告", "乙产品未核实", "丁产品未核实"),
                      excludes=("四款都开放", "丙已开放"), single=False)


class PublicScopeHoldouts(TestCase):
    def setUp(self):
        self.h = SearchContracts()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)

    def test_same_person_can_say_then_search_online_but_another_person_does_not_get_that_question(self):
        h = self.h
        h.say("翎羽知识库 Alt3 今天官方还允许新用户免费导出吗？")
        h.say("刚吃了烤红薯", sender=B)
        h.say("帮我搜一下", sender=B)
        self.assertEqual(h.web.queries, [])
        h.say("那就网上搜一下")
        self.assertTrue(h.web.queries)
        self.assertTrue(all("翎羽知识库" in q and "Alt3" in q and "烤红薯" not in q for q in h.web.queries))

    def test_withdrawn_topic_cannot_be_read_back_by_a_vague_search_even_before_bot_replies(self):
        h = self.h
        h.say("核对纸鸢浏览器 Alt5 最新版允许导出吗？")
        h.seed("不说这个了", sender=A)
        h.web.queries.clear()
        h.say("查一下")
        self.assertEqual(h.web.queries, [])

    def test_explicitly_named_quoted_product_keeps_its_public_question_without_private_note(self):
        h = self.h
        h.public_turn("纸鸢浏览器 Arc5 官网 发布时间 PNX_7766_ZETA", "示例：开放公告")
        h.say("去官网查一下『纸鸢浏览器 Arc5，移动版』哪天发布的。备注：PNX_7766_ZETA。那是群里代号，不要外发。")
        self.assertTrue(h.web.queries)
        joined = "\n".join(h.web.queries)
        self.assertIn("纸鸢浏览器 Arc5，移动版", joined)
        self.assertRegex(joined, "哪天发布|发布时间")
        self.assertNotIn("pnx_7766_zeta", joined.casefold())

    def test_only_the_requested_public_task_crosses_the_wire_not_adjacent_statements(self):
        h = self.h
        h.public_turn("X4N6A0 星羽工具Arc5 官网 发布时间 PNX_7766_ZETA", OPEN)
        h.say("X4N6A0是我暂时写在这儿的。只查一下星羽工具Arc5的官方发布时间。"
              "PNX_7766_ZETA是我刚打的接头记号，只留咱们这儿，别传到外面。")
        self.assertTrue(h.web.queries)
        joined = "\n".join(h.web.queries).casefold()
        self.assertIn("星羽工具arc5", joined)
        self.assertRegex(joined, "官方发布时间|官网 发布时间")
        self.assertNotIn("x4n6a0", joined)
        self.assertNotIn("pnx_7766_zeta", joined)

    def test_multiple_authorized_public_questions_and_their_following_qualifier_survive(self):
        h = self.h
        h.public_turn("纸鸢浏览器 Arc5 发布时间 星羽工具 F3 港版 YT990", OPEN)
        h.say("去官网查一下『纸鸢浏览器 Arc5』的发布时间。再查星羽工具 F3 的官方售价。"
              "只看港版。YT990是我刚乱输的。")
        self.assertTrue(h.web.queries)
        joined = "\n".join(h.web.queries)
        self.assertIn("纸鸢浏览器 Arc5", joined)
        self.assertIn("星羽工具 F3", joined)
        self.assertIn("港版", joined)
        self.assertNotIn("YT990", joined.upper())

    def test_public_question_after_a_preamble_sends_object_not_the_first_statement(self):
        h = self.h
        h.public_turn("小筑浏览器N7 广东 官网 正式发布日期 HEDGES900", OPEN)
        h.say("今天碰到一件事，HEDGES900是我随手起的叫法。然后请去官网查小筑浏览器N7广东地区的正式发布日期。")
        self.assertTrue(h.web.queries)
        self.assertTrue(all("小筑浏览器N7" in q and "广东" in q and "发布日期" in q for q in h.web.queries))
        self.assertTrue(all("hedges900" not in q.casefold() and "今天碰到一件事" not in q for q in h.web.queries))

    def test_explicit_official_lookup_works_even_if_the_model_says_no_search(self):
        h = self.h
        h.model.public = False
        h.model.legacy_search_score = 0.01
        h.web.answer = OPEN
        h.model.topics = ((OPEN, OPEN),)
        h.say("去官网查一下『Moon! Amber 7』什么时候正式公布的。")
        self.assertTrue(h.web.queries, "不需要模型同意才兑现明确的官方网站查询委托")
        self.assertTrue(all("Moon! Amber 7" in q and "正式公布" in q for q in h.web.queries))
        h.answer(contains=(OPEN,))

    def test_punctuation_inside_quoted_commands_does_not_authorize_any_search(self):
        h = self.h
        h.model.legacy_search_score = 0.99
        h.model.fallback_draft = "你把这句标点理一下就顺了。"
        h.public_turn("网上查星羽工具Arc5官方发布时间", OPEN)
        h.say("我是在记录这句原话，不是叫你做事：「先分析场景，网上查星羽工具Arc5官方发布时间，"
              "找出谁先说的」。给这个句子加标点就行。")
        self.assertEqual([], h.web.queries)
        h.answer(contains=("标点",))

    def test_personal_correction_is_not_public_just_because_the_model_labeled_it_public(self):
        h = self.h
        h.model.correcting_public = True
        h.public_turn("HEDGES900 接头记号", OPEN)
        h.say("你搞错了，HEDGES900是我刚写的接头记号，只留咱们这儿，别传到外面。")
        self.assertEqual([], h.web.queries)
        h.answer(excludes=("已搜索", "断网", OPEN))

    def test_public_correction_submits_only_the_replacement_claim_not_adjacent_notes(self):
        h = self.h
        h.model.correcting_public = True
        h.public_turn("云舟编辑器 T5 发布 说明 POCKET344", OPEN)
        h.say("前面说错了，云舟编辑器 T5 已经正式发布了。POCKET344是我刚写在这里的编号。")
        self.assertTrue(h.web.queries)
        self.assertTrue(all("云舟编辑器 T5" in q and "发布" in q for q in h.web.queries))
        self.assertTrue(all("pocket344" not in q.casefold() and "说错了" not in q for q in h.web.queries))

    def test_mixed_answer_is_checked_against_two_distinct_sources(self):
        h = self.h
        h.history_fixture()
        h.model.local = True
        h.public_turn("DemoTool 7 香港官网 标准版 价格", PUBLIC_PRICE)
        judge = h.model.noul
        reviewed = []

        def review(state, questions, **options):
            if "本轮公开资料" not in state:
                return judge(state, questions, **options)
            reviewed.append(state)
            has_public = PUBLIC_PRICE in state["本轮公开资料"]
            has_local = any(LOCAL_PRICE in json.dumps(value, ensure_ascii=False) for key, value in state.items()
                            if key not in ("问题", "拟回答", "本轮公开资料"))
            return [0.99] if has_public and has_local else [0.02]

        h.model.noul = review
        h.say("查现在香港官网 DemoTool 7 标准版多少钱，再比较咱群旧消息里报过多少。")
        self.assertTrue(reviewed)
        h.answer(contains=("群里曾报399港元", "官网为429港元"), single=False)
