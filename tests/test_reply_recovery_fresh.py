"""Isolated plugin-entry and transport contract tests. No user data or real backend."""
import io
import time
import unittest
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import test_mention_chat as chat
import test_image_generation as images
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.integrations.llm import LLMClient, LLMError
from wxbot_framework.integrations.magpie_images import ImageResult
from wxbot_framework.integrations.magpie_tools import MagpieToolsUnavailableError
from wxbot_framework.messaging.text_receipts import PendingText, TextNotSubmitted


class RecoveryTests(unittest.TestCase):
    def chat(self, reply):
        case = chat.MentionDeliveryTests()
        case.members = chat.FakeMembers()
        plugin, ctx = case.build(reply)
        plugin._wait = ReplyWait(Mock())
        self.addCleanup(plugin._wait.close)
        return plugin, ctx

    def test_transient_502_before_text_only_writes_again(self):
        model = LLMClient({"base_url": "https://model.invalid/v1", "model": "offline", "api_key":"fixture"})
        plugin, ctx = self.chat("答")
        failure = HTTPError("https://model.invalid", 502, "", {}, None)
        with patch("wxbot_framework.integrations.llm.urlopen", side_effect=failure):
            with self.assertRaises(LLMError) as caught:
                model.complete_text("测试", "几点集合？")
        ctx.client.complete_text = Mock(side_effect=[caught.exception, "八点集合。"])
        plugin.on_message(chat.mention("几点集合？"), ctx)
        self.assertEqual((ctx.client.complete_text.call_count, ctx.sent), (2, [("reply_at", "八点集合。")]))

    def test_unknown_does_not_authorize_manual_duplicate(self):
        plugin, ctx = self.chat("行吧。那我先睡了。")
        first = chat.mention("晚安啦")
        ctx.fail_at_send = 2
        with self.assertRaises(RuntimeError):
            plugin.on_message(first, ctx)
        ctx.fail_at_send = None
        plugin.on_message(replace(first, text="没收到，再发一次", data={}, received_at=time.monotonic()), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "行吧")])

    def test_late_confirmation_only_releases_unsent_tail(self):
        plugin, ctx = self.chat("一组。二组。三组。")
        first = chat.mention("晚安啦")
        proof = PendingText(first.chat_id, "二组", (), time.monotonic())
        calls = []
        def submit(message, part, *, delivery_guard, **kwargs):
            with delivery_guard():
                calls.append(part)
                return proof if part == "二组" else True
        ctx.reply = ctx.reply_at = submit
        with self.assertRaises(RuntimeError):
            plugin.on_message(first, ctx)
        proof.confirm()
        end = time.monotonic() + 2
        while len(calls) < 3 and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(calls, ["一组","二组","三组"])

    def test_mixed_request_writer_only_gets_new_question(self):
        plugin, ctx = self.chat("今天九点关门。")
        first = chat.mention("先把刚才那条再发一遍，然后告诉我今天几点关门。")
        def answer(system,user,**kw):
            ctx.last_user=user
            return ("八点开门。今天九点关门。" if "再发一遍" in user else "今天九点关门。")
        ctx.client.complete_text = Mock(side_effect=answer)
        plugin.on_message(first,ctx)
        self.assertNotIn("再发一遍",ctx.last_user)
        self.assertIn("今天几点关门",ctx.last_user)
        self.assertEqual(ctx.sent,[("reply_at","今天九点关门。")])

    def test_first_delivery_and_new_instructions_reach_the_writer(self):
        cases = (
            ("帮我发一下今天的活动内容", "今天的活动内容", ""),
            ("请把下面这段文字用语音念一遍，明天九点集合。", "明天九点集合", ""),
            ("先把刚才那条再发一遍，再帮我写封请假邮件。", "写封请假邮件", "再发一遍"),
            ("把刚才那条再发一遍，再算一下 6 × 7。", "6 × 7", "再发一遍"),
            ("别再发了，帮我写一首关于春天的诗。", "春天的诗", "别再发"),
        )
        for question, expected, removed in cases:
            with self.subTest(question=question):
                plugin, ctx = self.chat("知道啦。")
                ctx.client.complete_text = Mock(return_value="知道啦。")
                plugin.on_message(chat.mention(question), ctx)
                ctx.client.complete_text.assert_called_once()
                prompt = ctx.client.complete_text.call_args.args[1]
                self.assertIn(expected, prompt)
                if removed:
                    self.assertNotIn(removed, prompt)
                self.assertEqual(ctx.sent, [("reply_at", "知道啦。")])

    def test_image_query_recovers_original_job(self):
        case = images.ImageGenerationTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        path = case.root / "result.png"
        path.write_bytes(images.PNG)
        client = case.plugin.image_reply._client
        with patch.object(client, "submit", return_value=ImageResult(task_id="job-317")) as submit, \
             patch.object(client, "result", side_effect=[MagpieToolsUnavailableError("短暂断线"), ImageResult(path=path)]) as query:
            case.plugin.on_message(case.message("/生图 水彩橘猫"), case.ctx)
            case.wait_done()
        self.assertEqual((submit.call_count, [c.args[0] for c in query.call_args_list], len(case.backend.images)),
                         (1, ["job-317","job-317"], 1))
