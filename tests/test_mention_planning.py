import unittest

import test_mention_chat as mention_fixtures
from wxbot_framework.conversation.dialogue import PLANNING_PROMPT
from wxbot_framework.conversation.personality import FIXED_NAME, PLAYFUL_NAME, PersonalityLLM, PersonalityState


class MentionPlanningTests(unittest.TestCase):
    def test_planning_constraints_reach_the_existing_model_in_both_personalities(self):
        scenarios = (
            ("给社区做一次成果展示，帮我准备", "先定要讲的成果和想让听众记住的一点。"),
            ("帮我准备周六六分钟的手摇模型演示，给家长看，手头只有纸板和摇柄",
             "先说明要展示的动作，再转动摇柄让大家观察模型。"),
            ("周五中午交报告，周三和周四每晚两小时，请按天安排",
             "周三晚上用两小时整理数据并罗列结论要点，周四晚上用一个半小时撰写报告、半小时通读检查。周五中午前提交。"),
        )
        for name in (FIXED_NAME, PLAYFUL_NAME):
            for question, answer in scenarios:
                with self.subTest(personality=name, question=question):
                    system, user = self.send_with_personality(name, question, answer)
                    self.assertIn(question, user)
                    self.assertEqual(system.count(PLANNING_PROMPT), 1)

    def test_open_chat_and_explicit_short_format_keep_single_model_call(self):
        for name in (FIXED_NAME, PLAYFUL_NAME):
            for question, answer in (("晚安", "晚安"), ("苹果还是梨，只答一个词", "梨")):
                with self.subTest(personality=name, question=question):
                    self.send_with_personality(name, question, answer)

    def send_with_personality(self, name, question, answer):
        fixture = mention_fixtures.MentionDeliveryTests()
        fixture.setUp()
        try:
            plugin, ctx = fixture.build(answer)
            state = PersonalityState(mention_fixtures.ROOM, name=name)
            client = PersonalityLLM(ctx.client, state, current=lambda: True, for_reply=True)
            ctx.llm_for = lambda *args, **kwargs: client
            plugin.on_message(mention_fixtures.mention(question), ctx)
            self.assertEqual(ctx.completions, 1)
            self.assertEqual(ctx.sent, [("reply_at", answer)])
            return ctx.last_system, ctx.last_user
        finally:
            fixture.doCleanups()
            fixture.tearDown()
