import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from tests import test_mention_tools
from tests.test_mention_tools import FakeJev, FakeMagpie
from tests.test_mention_chat import mention
from wxbot_framework.conversation.context_tools import MentionContext
from wxbot_framework.conversation.members import ConversationSnapshot
from wxbot_framework.conversation.reply_review import reply_evidence, review_cited_reply, review_reply
from wxbot_framework.conversation.tool_router import ACCEPTED, REJECTED, UNAVAILABLE


class ReviewJev(FakeJev):
    def __init__(self, answers, **options):
        super().__init__(**options)
        self.answers = iter(answers)
        self.reviews = []

    def noul(self, state, questions, *, timeout=None):
        if len(questions) != 3:
            return super().noul(state, questions, timeout=timeout)
        self.reviews.append((state, questions, timeout))
        result = next(self.answers)
        if isinstance(result, Exception):
            raise result
        return result


class ReplyReviewTests(unittest.TestCase):
    def test_factually_supported_but_shallow_profile_requires_revision(self):
        record = {"来源编号": "E1", "内容": "我常钓鱼。"}
        material = SimpleNamespace(local=(record,), coverage={"本轮已读条数": 60, "答复方式": "人物详析"})
        judge = Mock()
        judge.noul.side_effect = [[0.01], [0.98]]
        result, text, calls, _, _ = review_cited_reply(judge, "你怎么看这个人", "他喜欢钓鱼。",
                                                      [("他喜欢钓鱼。", ["E1"])], material)
        self.assertEqual((result.status, result.error, text, calls), (REJECTED, "人物分析需要展开", "", 2))

    def test_citation_before_punctuation_and_uncited_scope_note_get_independent_checks(self):
        from wxbot_framework.conversation.evidence_answer import extract_references
        source = {"来源编号": "E1", "内容": "我先问完再定。"}
        text, claims = extract_references("他提议先问<依据>E1</依据>。只看到了样本。")
        self.assertEqual(claims, [("他提议先问。", ["E1"]), ("只看到了样本。", [])])
        self.assertEqual(text, "他提议先问。只看到了样本。")
        material = SimpleNamespace(local=(source,), coverage={"本轮已读条数": 1})
        judge = Mock()
        judge.noul.return_value = [0.01, 0.01]
        result, answer, _, checked, cited = review_cited_reply(judge, "他怎么定的？", text, claims, material)
        self.assertEqual((result.status, answer, checked, cited), (ACCEPTED, text, 1, 1))
        self.assertIn("这项没有引用", judge.noul.call_args.args[1][1]["instructions"])
        self.assertFalse(extract_references("原句<依据>E1</依据>。又一句<依据>坏编号</依据>")[1])

    def test_partial_answer_must_still_answer_the_question_with_its_exceptions(self):
        records = ({"来源编号": "E1", "内容": "青禾说，周末可以先试一趟。"},
                   {"来源编号": "E2", "内容": "小满说，今天赶时间，没有试走。"})
        material = SimpleNamespace(local=records, coverage={"本轮已读条数": 2})
        claims = [("青禾建议周末先试一趟。", ["E1"]), ("小满每次也都会先试走。", ["E2"])]
        for question, incomplete, expected in (("青禾提了什么建议？", 0.02, ACCEPTED),
                                                ("两个人是否都先试走？也说例外。", 0.99, REJECTED)):
            with self.subTest(question=question):
                judge = Mock()
                judge.noul.side_effect = [[0.01, 0.98], [incomplete]]
                result, answer, batches, checked, cited = review_cited_reply(
                    judge, question, "".join(s for s, _ in claims), claims, material)
                self.assertEqual((result.status, batches, checked, cited), (expected, 2, 2, 1 if expected == ACCEPTED else 0))
                self.assertEqual(answer, claims[0][0] if expected == ACCEPTED else "")
                first, second = judge.noul.call_args_list
                self.assertEqual(len(first.args[1]), 2)
                self.assertEqual(second.args[0]["拟发送的回答"], claims[0][0])
                self.assertEqual(second.args[0]["已剔除的待证说法"], [claims[1][0]])

    def test_dropped_opening_or_profile_section_requests_rewrite_instead_of_splicing(self):
        records = ({"来源编号": "E1", "内容": "青禾说先看场景。"},
                   {"来源编号": "E2", "内容": "方脸说先懂概念。"})
        claims = [("开头判断缺依据。", ["E1"]), ("所以你天然觉得各司其职就行。", ["E2"])]
        for coverage, scores in (({"本轮已读条数": 2}, [0.95, 0.01]),
                                 ({"本轮已读条数": 2, "答复方式": "人物详析"}, [0.01, 0.95])):
            with self.subTest(coverage=coverage):
                material = SimpleNamespace(local=records, coverage=coverage)
                judge = Mock()
                judge.noul.return_value = scores
                result, answer, batches, checked, cited = review_cited_reply(
                    judge, "详细分析两人", "".join(s for s, _ in claims), claims, material)
                self.assertEqual((result.status, result.error, answer, batches, checked, cited),
                                 (REJECTED, "段落缺依据需重写", "", 1, 2, 0))

    def test_each_judgment_keeps_its_support_and_counterexample_without_a_fixed_citation_count(self):
        from wxbot_framework.conversation.evidence_answer import extract_references, review_packets
        records = [{"来源编号":f"E{i}", "类别":"群友原话","内容":f"日期{i}的本人观察"} for i in range(1,19)]
        text, claims = extract_references("一次有明确原话。<依据>E1</依据>\n第二项涉及多个日期，也有例外。"
                                         "<依据>" + ",".join(f"E{i}" for i in range(2,19)) + "</依据>")
        self.assertNotIn("<依据>",text)
        self.assertEqual(len(claims[0][1]),1)
        self.assertEqual(len(claims[1][1]),17)
        packets = review_packets(records,text,claims)
        self.assertEqual(len(packets),1)
        self.assertEqual(len(packets[0][1]),18)
        _, unknown = extract_references("未经证实的说法。<依据>E200</依据>")
        self.assertFalse(review_packets(records,text,unknown))
        self.assertFalse(review_packets(records,text,[]))

    def test_long_review_splits_between_conclusions_and_never_silently_loses_a_source(self):
        from wxbot_framework.conversation.evidence_answer import review_packets
        records = [{"来源编号":f"E{i}","类别":"本人陈述","内容":"证"*650} for i in range(8)]
        claims = [(f"判断{i}",[f"E{i}"]) for i in range(8)]
        packets = review_packets(records,"全部观察",claims)
        self.assertGreater(len(packets),1)
        self.assertEqual([s["来源编号"] for _,rows in packets for s in rows], [r["来源编号"] for r in records])
        self.assertFalse(review_packets(records,"过大的单项结论",[("一句话",[r["来源编号"] for r in records])]))

    def test_evidence_retains_speakers_dates_bot_roles_and_memory_status(self):
        own = {"id": 1, "received_at": "2026-11-13T12:00:00Z", "text": "我买了鸡蛋"}
        other = {"id": 2, "received_at": "2026-11-13T12:01:00Z", "speaker_name": "小红", "speaker": "P2",
                 "text": "你买的多少钱"}
        bot = {"id": 3, "received_at": "2026-11-13T12:02:00Z", "speaker_name": "机器人",
               "bot_generated": 1, "text": "小红买了鸡蛋"}
        snapshot = ConversationSnapshot("1@chatroom", "2026-11-13", 0, "小明", (own,), "谁买了鸡蛋",
                                        (other,), history=({**own, "speaker": "P1", "speaker_name": "小明"}, other, bot),
                                        speaker_tag="P1", participants=(("P1", "小明", ()), ("P2", "小红", ("红哥",))))
        memory = {"name": "小红", "kind": "群内玩笑", "content": "以前买蛋摔了一跤", "updated_at": "2025-01-01"}
        context = MentionContext([memory], None, {"name": "小明", "bound": True}, [], [])
        evidence = reply_evidence(snapshot, context, quote={"name": "机器人", "text": bot["text"]}, quote_is_bot=True)
        self.assertEqual(len(evidence["聊天原文"]), 3)
        self.assertEqual(evidence["聊天原文"][0]["编号"], "P1")
        self.assertEqual(evidence["聊天原文"][1]["发言者"], "小红")
        self.assertEqual(evidence["聊天原文"][2]["角色"], "机器人")
        self.assertEqual(evidence["历史记忆"], [memory])
        self.assertEqual(evidence["本次引用"]["角色"], "机器人")

    def test_three_judgments_share_one_bounded_request(self):
        jev = ReviewJev([[0.01, 0.98, 0.9]])
        result = review_reply(jev, "这书评分多少", "评分9.8", {"聊天原文": []})
        self.assertEqual(result.status, REJECTED)
        self.assertTrue(result.needs_search)
        self.assertEqual(len(jev.reviews), 1)
        self.assertEqual(jev.reviews[0][2], 2)

    def test_service_failure_is_distinguishable(self):
        self.assertEqual(review_reply(None, "你好", "你好", {}).status, UNAVAILABLE)
        result = review_reply(ReviewJev([TimeoutError()]), "你好", "你好", {})
        self.assertEqual((result.status, result.error), (UNAVAILABLE, "TimeoutError"))

    def test_search_need_is_independent_of_candidate_public_assertions(self):
        result = review_reply(ReviewJev([[0.98, 0.01, 0.99]]), "这价格多少，小红刚才说啥", "小红刚才报价了", {})
        self.assertEqual(result.status, REJECTED)
        self.assertTrue(result.needs_search)


class OrdinaryReplyTests(unittest.TestCase):
    build = test_mention_tools.MentionChatToolTests.build

    def test_wrong_local_attribution_is_rewritten_before_sending_without_search(self):
        jev = ReviewJev([[0.98, 0.01, 0.01], [0.03, 0.01, 0.01]])
        plugin, ctx = self.build(["小红刚才回了俩问号。", "你又想让我点名呀。"], jev=jev)
        plugin.on_message(mention("群里谁最容易急眼"), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "你又想让我点名呀。")])
        self.assertEqual(ctx.magpie.queries, [])
        self.assertIn("待修订候选", ctx.last_user)
        self.assertIn("小红刚才回了俩问号", ctx.last_user)

    def test_casual_opinion_is_sent_without_search_or_review(self):
        jev = ReviewJev([])
        plugin, ctx = self.build("你觉得最拉的是哪一段？", jev=jev)
        plugin.on_message(mention("这书后半段是不是拉完了"), ctx)
        self.assertEqual(ctx.magpie.queries, [])
        self.assertEqual(ctx.sent, [("reply_at", "你觉得最拉的是哪一段？")])
        self.assertEqual(jev.reviews, [])

    def test_essential_public_fact_search_runs_before_the_first_answer(self):
        jev = ReviewJev([[0.01, 0.02, 0.01]], search=0.98)
        plugin, ctx = self.build("这个站显示是7.2分。",
                                 jev=jev, magpie=FakeMagpie(search="官网本书评分7.2分。"))
        plugin.on_message(mention("这本书评分多少"), ctx)
        self.assertEqual(len(ctx.magpie.queries), 1)
        self.assertIn("这本书评分多少", ctx.magpie.queries[0])
        self.assertEqual(ctx.sent, [("reply_at", "这个站显示是7.2分。")])
        self.assertIn("【联网搜索结果】", ctx.last_user)
        self.assertEqual(ctx.completions, 1)

    def test_failed_search_is_not_repeated_and_reply_can_ask_for_missing_material(self):
        jev = ReviewJev([], search=0.98)
        plugin, ctx = self.build("你说的是哪个评分网站？",
                                 jev=jev, magpie=FakeMagpie(error=TimeoutError()))
        plugin.on_message(mention("这本书评分多少"), ctx)
        self.assertEqual(len(ctx.magpie.queries), 1)
        self.assertEqual(ctx.sent, [("reply_at", "你说的是哪个评分网站？")])

    def test_repeatedly_unsupported_reply_is_never_sent(self):
        jev = ReviewJev([[0.98, 0.01, 0.01]] * 3)
        plugin, ctx = self.build("小红刚才回了俩问号。", jev=jev)
        plugin.on_message(mention("谁刚才急眼了"), ctx)
        self.assertEqual(ctx.sent, [])
        self.assertEqual(ctx.completions, 2)

    def test_greeting_does_not_depend_on_review(self):
        jev = ReviewJev([TimeoutError()])
        plugin, ctx = self.build("你好呀。", jev=jev)
        plugin.on_message(mention("你好"), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "你好呀。")])
        self.assertEqual(jev.reviews, [])
        self.assertEqual(ctx.magpie.queries, [])


if __name__ == "__main__":
    unittest.main()
