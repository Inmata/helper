import unittest
from types import SimpleNamespace
from unittest.mock import Mock


class ChatRoutingAndReviewProperties(unittest.TestCase):
    def test_repeat_rewrite_failure_keeps_the_first_usable_reply(self):
        import test_mention_chat as fixtures
        from wxbot_framework.integrations.llm import LLMError

        for question, first, recent in (
            ("晚安啦", "今晚早点回去休息", "今晚早点收工别加班"),
            ("那个集合安排呢", "八点集合地点改北门", "八点集合原来在南门"),
        ):
            with self.subTest(question=question):
                fixture = fixtures.MentionDeliveryTests()
                fixture.setUp()
                try:
                    plugin, ctx = fixture.build(first)
                    fixture.members.rows = [{"id": 9, "text": recent, "bot_generated": 1, "is_self": 1}]
                    generate = Mock(side_effect=[first, LLMError("改写请求失败")])
                    ctx.client.complete_text = generate
                    plugin.on_message(fixtures.mention(question), ctx)
                    self.assertEqual(ctx.sent, [("reply_at", first)])
                    self.assertIn(generate.call_count, (1, 2))
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()

    def test_search_reply_keeps_text_but_never_sends_link_fields(self):
        import test_mention_tools as fixtures

        for candidate, expected in (
            ("新版已发布。出处是官网。", "新版已发布。出处是官网。"),
            ("新版已发布。可看[发布说明](https://example.org/releases)。", "新版已发布。可看发布说明。"),
            ("新版已发布。详情 https://example.org/releases", "新版已发布。详情"),
        ):
            with self.subTest(candidate=candidate):
                fixture = fixtures.MentionChatToolTests()
                fixture.setUp()
                try:
                    plugin, ctx = fixture.build(candidate, jev=fixtures.FakeJev(search=0.9))
                    plugin.on_message(fixtures.mention("Python 最新版本是多少"), ctx)
                    self.assertIn("【联网搜索结果】", ctx.last_user)
                    self.assertEqual(ctx.sent, [("reply_at", expected)])
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()

    def test_meaning_question_only_adopts_an_explicit_quote_by_the_robot(self):
        import test_mention_chat as fixtures

        for robot_spoke, question in ((True, "啥意思？"), (True, "什么意思"), (False, "啥意思？"), (None, "什么意思")):
            with self.subTest(robot_spoke=robot_spoke, question=question):
                fixture = fixtures.MentionDeliveryTests()
                fixture.setUp()
                try:
                    plugin, ctx = fixture.build("那句话的意思要结合上下文")
                    message = fixtures.mention(question)
                    source = "现在这台桌子会唱歌了"
                    sender = "wxid_other" if robot_spoke is False else "wxid_robot"
                    message.data["quote"] = {"text": source, "ref_type": "1", "chatusr": sender}
                    if robot_spoke:
                        # A claim of the bot's own intent needs a real ID matched to a verified bot history row.
                        message.data["quote"]["svrid"]="8041"
                        fixture.members.rows=[{"context_message_id":"8041","sender_id":"wxid_robot",
                            "bot_generated":1,"text":source,"id":2,"reply_to":0,"is_self":1,"context_kind":""}]
                    plugin.on_message(message, ctx)
                    self.assertEqual(ctx.sent, [("reply_at", "那句话的意思要结合上下文")])
                    marker = f"本轮要解释的原话由你自己说出：{source}"
                    if robot_spoke:
                        self.assertIn(marker, ctx.last_user)
                    else:
                        self.assertNotIn(marker, ctx.last_user)
                        if robot_spoke is None:
                            self.assertIn("本轮要解释的是所引用的本账号原话："+source,ctx.last_user)
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()

    def test_quoted_reply_uses_its_own_title_and_author(self):
        from xml.sax.saxutils import escape
        import test_mention_chat as fixtures
        from wxbot_framework.messaging.mentions import parse_quote

        for number, author, title in ((123, "甲", "我八点到"), (456, "乙", "换到明天")):
            with self.subTest(number=number, author=author):
                inner = ("<msg><appmsg><type>57</type>"
                         f"<title>{title}</title>"
                         "<refermsg><type>1</type><content>只属内层的问题</content></refermsg></appmsg></msg>")
                source = ("<msg><appmsg><type>57</type><title>你能解释吗</title><refermsg><type>49</type>"
                          f"<svrid>{number}</svrid><displayname>{author}</displayname>"
                          f"<content>{escape(inner)}</content></refermsg></appmsg></msg>")
                fixture = fixtures.MentionDeliveryTests()
                fixture.setUp()
                try:
                    plugin, ctx = fixture.build("原话已核对")
                    message = fixtures.mention("你能解释吗")
                    message.data["quote"] = parse_quote(source)
                    plugin.on_message(message, ctx)
                    self.assertEqual(ctx.sent, [("reply_at", "原话已核对")])
                    self.assertIn(f"【引用】{author}：{title}", ctx.last_user)
                    self.assertNotIn("只属内层的问题", ctx.last_user)
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()

    def test_reviewer_will_not_offer_a_draft_missing_key_sections(self):
        from wxbot_framework.conversation.reply_review import review_cited_reply
        from wxbot_framework.conversation.tool_router import ACCEPTED, REJECTED

        claims = [(text, [f"E{i}"]) for i, text in enumerate(
            ("这是开头判断。", "这是第二个观点。", "这是单独补充。"), 1)]
        records = tuple({"来源编号": eid[0], "内容": text} for text, eid in claims)
        for mode, removed, expected in (("常规", 0, REJECTED), ("人物详析", 1, REJECTED),
                                         ("人物详析", 2, REJECTED), ("常规", 2, ACCEPTED)):
            with self.subTest(mode=mode, removed=removed):
                question = "你怎么看这个问题？"
                material = SimpleNamespace(local=records, coverage={"本轮已读条数": 3, "答复方式": mode})
                judge = Mock()
                judge.noul.side_effect = [[0.95 if i == removed else 0.01 for i in range(3)], [0.01]]
                result, answer, *_ = review_cited_reply(
                    judge, question, "".join(text for text, _ in claims), claims, material)
                self.assertEqual(result.status, expected)
                if expected == REJECTED:
                    self.assertEqual((result.error, answer), ("段落缺依据需重写", ""))
                else:
                    self.assertEqual(answer, "\n".join(text for i, (text, _) in enumerate(claims) if i != removed))
