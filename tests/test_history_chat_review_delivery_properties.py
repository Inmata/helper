import json
import threading
import unittest
from unittest.mock import Mock, patch


class ReviewDeliveryProperties(unittest.TestCase):
    def test_review_outage_never_sends_an_unreviewed_draft_or_raw_fallback(self):
        import test_answer_material as fixtures
        from wxbot_framework.integrations.jev import JevError

        for failure in (JevError("复核连接中断"), TimeoutError("复核等待到期")):
            with self.subTest(failure=type(failure).__name__):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                try:
                    evidence.fixture.members.register("阿青", fixtures.ROOM, "wxid_qing")
                    evidence.fixture.message("早上摔碎了一个杯子。", sender="wxid_qing")
                    message = evidence.fixture.message("结合群聊分析一下阿青")
                    model = evidence.ctx._llm = Mock()
                    model.complete_json.side_effect = [
                        {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"]},
                        fixtures.images_test.lookup("search_messages"), {"完成": True},
                    ]
                    model.complete_text.return_value = "阿青做事总是很马虎。<依据>E1</依据>"
                    evidence.ctx._jev = Mock()
                    evidence.ctx._jev.noul.side_effect = failure
                    evidence._reply(message, message.text)
                    self.assertTrue(model.complete_text.called)
                    texts = [text for _, text in evidence.fixture.backend.texts]
                    self.assertLessEqual(len(texts), 1)
                    for text in texts:
                        for forbidden in ("杯子", "马虎", "<依据>"):
                            self.assertNotIn(forbidden, text)
                finally:
                    evidence.doCleanups()
                    evidence.tearDown()

    def test_recent_comment_does_not_open_person_history(self):
        import test_answer_material as fixtures

        for question in ("详细评价阿青刚才的理由", "谈谈阿青这段讨论的取舍"):
            with self.subTest(question=question):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                try:
                    evidence.fixture.members.register("阿青", fixtures.ROOM, "wxid_qing")
                    evidence.fixture.message("我觉得北门少走一段路。", sender="wxid_qing")
                    evidence.fixture.message("西门下雨也有遮挡。", sender="wxid_other")
                    message = evidence.fixture.message(question)
                    model = evidence.ctx._llm = Mock()
                    model.complete_text.return_value = "阿青看重少走路，另一位考虑的是下雨。"
                    judge = evidence.ctx._jev = Mock()
                    judge.choices.return_value = {"scope": {"recent": 0.96, "profile": 0.04}, "history": {"none": 1},
                                                  "public": {"yes": 0}, "correction": {"yes": 0}}
                    judge.noul.side_effect = lambda state, questions, **options: [0.01] * len(questions)
                    with (patch("plugins.mention_chat.resolve_request", side_effect=AssertionError("近期点评误进人物查询")),
                          patch("plugins.mention_chat.prefetch_mention_context", side_effect=AssertionError("近期点评误读人物档案"))):
                        evidence._reply(message, message.text)
                    model.complete_json.assert_not_called()
                    self.assertIn("西门下雨也有遮挡", model.complete_text.call_args.args[1])
                    result = "".join(text.split("\n", 1)[-1] for _, text in evidence.fixture.backend.texts)
                    self.assertEqual(result.replace("，", "").replace("。", ""), "阿青看重少走路另一位考虑的是下雨")
                finally:
                    evidence.doCleanups()
                    evidence.tearDown()

    def test_research_ack_is_sent_only_while_work_is_in_progress(self):
        import test_answer_material as fixtures

        for ongoing in (True, False):
            with self.subTest(ongoing=ongoing):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                composed = threading.Event()
                delivered = threading.Event()
                release_ack = threading.Event()
                try:
                    evidence.fixture.members.register("阿青", fixtures.ROOM, "wxid_qing")
                    evidence.fixture.message("今天走北门。", sender="wxid_qing")
                    message = evidence.fixture.message("查旧记录，详细分析阿青的理由")
                    acknowledgement = "我看下群里前面咋聊的。"
                    model = evidence.ctx._llm = Mock()
                    original_send = evidence.fixture.backend.send_text

                    def send(room, text):
                        result = original_send(room, text)
                        if acknowledgement in text:
                            delivered.set()
                        return result

                    def plan(system, user, **options):
                        task = json.loads(user)
                        if "当前日期" in task:
                            return {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"]}
                        if task["取材记录"]:
                            return {"完成": True}
                        gate = delivered if ongoing else composed
                        self.assertTrue(gate.wait(1), "等待实际发送或开始写接单反馈")
                        return fixtures.images_test.lookup("search_messages")

                    status = evidence.plugin._status
                    original_compose = status.compose

                    def compose(message, ctx, facts, **options):
                        if "本群取材受理" in facts:
                            composed.set()
                            if not ongoing:
                                release_ack.wait(3)
                        return original_compose(message, ctx, facts, **options)

                    model.complete_json.side_effect = plan
                    model.complete_text.side_effect = lambda system, user, **options: (
                        acknowledgement if "本群取材受理" in user else "阿青说今天走北门。<依据>E1</依据>")
                    judge = evidence.ctx._jev = Mock()
                    judge.choices.return_value = {
                        "scope": {"recent": 0, "profile": 1, "fact": 0, "research": 0, "other": 0},
                        "history": {"person": 1}, "public": {"yes": 0}, "correction": {"yes": 0},
                    }
                    judge.noul.side_effect = lambda state, questions, **opt: [0.01] * len(questions)
                    with (patch("plugins.mention_chat.RESEARCH_ACK_DELAY", 0, create=True),
                          patch.object(status, "compose", side_effect=compose),
                          patch.object(evidence.fixture.backend, "send_text", side_effect=send)):
                        evidence._reply(message, message.text)
                        release_ack.set()
                        queue = evidence.plugin._status.queue
                        evidence.fixture.wait_for(lambda: not queue.busy())
                    self.assertEqual(delivered.is_set(), ongoing)
                    texts = [body for _, body in evidence.fixture.backend.texts]
                    self.assertEqual(sum(acknowledgement in text for text in texts), int(ongoing))
                    self.assertIn("阿青说今天走北门", texts[-1])
                finally:
                    release_ack.set()
                    evidence.doCleanups()
                    evidence.tearDown()

    def test_accepted_research_reports_its_actual_budget_failure_in_natural_text(self):
        import test_answer_material as fixtures
        from wxbot_framework.conversation.reply_wait import ReplyWait
        from wxbot_framework.integrations.reply_budget import ReplyCallLimit, ReplyExpired

        for failure, reason, answer in (
            (ReplyCallLimit(), "模型调用预算不够用", "这轮查旧话用完调用机会了，没查完。"),
            (ReplyExpired(), "时间预算到了", "我翻旧话翻到时限了，这轮没查完。"),
        ):
            with self.subTest(failure=type(failure).__name__):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                waiter = ReplyWait(evidence.plugin._status)
                try:
                    message = evidence.fixture.message("帮我查一下群里之前定好的路线")
                    budget = waiter.accept(message, evidence.ctx, 90)
                    budget.local_research()
                    actual_reasons = []
                    model = evidence.ctx._llm = Mock()

                    def write(system, user, **options):
                        facts = json.loads(user)["实际状态"]
                        actual_reasons.append(facts["结果"])
                        return answer

                    model.complete_text.side_effect = write
                    evidence.ctx._jev = Mock()
                    evidence.ctx._jev.noul.return_value = [0.96, 0.01]

                    def failing_turn():
                        if failure:
                            raise failure
                        yield

                    caught = None
                    try:
                        tuple(waiter.wrap(failing_turn(), budget))
                    except type(failure) as error:
                        caught = error
                    evidence.fixture.wait_for(lambda: not evidence.plugin._status.queue.busy())
                    self.assertIsNone(caught)
                    self.assertEqual(len(actual_reasons), 1)
                    self.assertIn(reason, actual_reasons[0])
                    self.assertEqual(len(evidence.fixture.backend.texts), 1)
                    self.assertIn(answer, evidence.fixture.backend.texts[0][1])
                finally:
                    waiter.close()
                    evidence.doCleanups()
                    evidence.tearDown()

    def test_rejected_research_generates_and_sends_an_explanation_of_the_review_result(self):
        import test_answer_material as fixtures

        for claim in ("阿青做事总是马虎。", "阿青从来不收拾杯子。"):
            with self.subTest(claim=claim):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                try:
                    evidence.fixture.members.register("阿青", fixtures.ROOM, "wxid_qing")
                    evidence.fixture.message("早上摔碎了一个杯子。", sender="wxid_qing")
                    message = evidence.fixture.message("按群里旧话看看阿青是怎么做事的")
                    model = evidence.ctx._llm = Mock()
                    model.complete_json.side_effect = [
                        {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"]},
                        fixtures.images_test.lookup("search_messages"), {"完成": True},
                    ]
                    explanation = "翻到些零碎记录，没法据此概括他做事的习惯。"
                    status_reasons = []

                    def write(system, user, **options):
                        if "实际状态" in user and "本群资料核对" in user:
                            facts = json.loads(user)["实际状态"]
                            status_reasons.append(facts["本群资料核对"])
                            return explanation
                        return f"{claim}<依据>E1</依据>"

                    judge = evidence.ctx._jev = Mock()
                    judge.choices.return_value = {
                        "scope": {"recent": 0, "profile": 1, "fact": 0, "research": 0, "other": 0},
                        "history": {"person": 1}, "public": {"yes": 0}, "correction": {"yes": 0},
                    }
                    judge.noul.side_effect = lambda state, questions, **options: (
                        [0.92, 0.01] if "本群资料核对" in state.get("实际状态", {}) else [0.95] * len(questions))
                    model.complete_text.side_effect = write
                    evidence._reply(message, message.text)
                    self.assertEqual(len(status_reasons), 1)
                    self.assertIn("没能核实", status_reasons[0])
                    texts = [text for _, text in evidence.fixture.backend.texts]
                    self.assertEqual(len(texts), 1)
                    self.assertIn(explanation, texts[0])
                    self.assertNotIn(claim, texts[0])
                finally:
                    evidence.doCleanups()
                    evidence.tearDown()

    def test_casual_rumor_is_answered_without_researching_old_group_messages(self):
        import test_answer_material as fixtures
        from wxbot_framework.conversation.evidence_tools import ConversationEvidence

        for question in ("有人说阿青看见鬼了，这是真的吗", "听说阿青以前见过怪事，你听说了吗"):
            with self.subTest(question=question):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                try:
                    evidence.fixture.members.register("阿青", fixtures.ROOM, "wxid_qing")
                    evidence.fixture.message("早上摔碎了一个杯子。", sender="wxid_qing")
                    message = evidence.fixture.message(question)
                    judge = evidence.ctx._jev = Mock()
                    judge.noul.side_effect = lambda state, questions, **options: [0.01] * len(questions)

                    def decide(state, questions, **options):
                        choices = questions.get("scope", (None, {}))[1]
                        recognizes_rumors = "传闻" in choices.get("other", "")
                        scope = {"recent": 0.02, "profile": 0.0, "fact": 0.10 if recognizes_rumors else 0.86,
                                 "research": 0.02, "other": 0.86 if recognizes_rumors else 0.10}
                        return {"scope": scope, "history": {"none": 1}, "public": {"yes": 0.05},
                                "correction": {"yes": 0.01}}

                    judge.choices.side_effect = decide
                    model = evidence.ctx._llm = Mock()
                    model.complete_json.side_effect = [
                        {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"]},
                        fixtures.images_test.lookup("search_messages"), {"完成": True},
                    ]

                    def answer(system, user, **options):
                        if "本轮已找到的群聊资料" in user or "相关成员原话" in user:
                            return "只查到了阿青摔杯子的事。<依据>E1</依据>"
                        return "听着像传闻呀。"

                    model.complete_text.side_effect = answer
                    historical_reads = []
                    original_search = ConversationEvidence.search_messages

                    def search(*args, **kwargs):
                        result = original_search(*args, **kwargs)
                        historical_reads.append([row["内容"] for row in result.get("消息", ())])
                        return result

                    with patch.object(ConversationEvidence, "search_messages", autospec=True, side_effect=search):
                        evidence._reply(message, message.text)
                    texts = [text.split("\n", 1)[-1] for _, text in evidence.fixture.backend.texts]
                    self.assertEqual((historical_reads, texts), ([], ["听着像传闻呀。"]))
                    model.complete_json.assert_not_called()
                finally:
                    evidence.doCleanups()
                    evidence.tearDown()
