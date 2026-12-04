import unittest
from unittest.mock import patch


class ProactiveReplyProperties(unittest.TestCase):
    def test_near_threshold_reply_is_rechecked_once(self):
        import test_proactive_chat as fixtures

        for initial in (0.36, 0.42):
            with self.subTest(initial=initial):
                fixture = fixtures.PluginTests()
                fixture.setUp()
                try:
                    jev = fixtures.fake_jev(reply_called=initial, silent_irrelevant=1 - initial)
                    fixture.plugin.planner = fixtures.JevSpeakPlanner(jev, threshold=0.5, wait_margin=0.2)
                    self.assertFalse(fixture.consider())
                    fixture.ctx.reply.assert_not_called()
                    fixture.clock.value += 26
                    self.deliver_due(fixture)
                    self.assertEqual(jev.choice.call_count, 2)
                    fixture.ctx.reply.assert_not_called()
                    fixture.clock.value += 30
                    self.deliver_due(fixture)
                    self.assertEqual(jev.choice.call_count, 2)
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()

    def test_new_message_replaces_scheduled_proactive_reply(self):
        import test_proactive_chat as fixtures

        for insertion in (1, 12, None):
            with self.subTest(insertion=insertion):
                fixture = fixtures.PluginTests()
                fixture.setUp()
                try:
                    jev = fixtures.fake_jev(reply_called=0.4, silent_irrelevant=0.6)
                    fixture.plugin.planner = fixtures.JevSpeakPlanner(jev, threshold=0.5, wait_margin=0.2)
                    self.assertFalse(fixture.consider())
                    origin = fixture.clock.value
                    if insertion is not None:
                        fixture.clock.value = origin + insertion
                        fixture.plugin.on_message(fixtures.make_message("我们改聊明天的安排"), fixture.ctx)
                    fixture.clock.value = origin + 30
                    jev.choice.return_value = {"reply_called": 0.95, "silent_irrelevant": 0.05}
                    self.deliver_due(fixture)
                    self.assertEqual(jev.choice.call_count, 2)
                    fixture.ctx.reply.assert_called_once()
                    replied_to = fixture.ctx.reply.call_args.args[0]
                    wanted = "今天吃什么" if insertion is None else "我们改聊明天的安排"
                    self.assertEqual(replied_to.text, wanted)
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()

    def deliver_due(self, fixture):
        with patch("plugins.proactive_chat.pick_speech_examples", return_value=[]):
            for room, message, version, *stage in fixture.plugin._due():
                options = {"recheck": stage[0]} if stage else {}
                fixture.plugin.consider(room, message, fixture.ctx, version=version, **options)
