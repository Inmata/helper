"""通过真实客户端和回执入口验证性能记录不影响原有结果。"""

from io import BytesIO
import json
import unittest
from unittest.mock import patch

from wxbot_framework.integrations import jev, llm
from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget
from wxbot_framework.integrations.reply_measure import DELIVERY_PURPOSE
from wxbot_framework.messaging.text_receipts import PendingText


class ReplyMeasureTests(unittest.TestCase):
    def test_model_readings_belong_to_the_same_reply_and_hide_payloads(self):
        options = {"base_url": "https://example.com", "api_key": "private-key", "model": "request-model"}
        chat = llm.LLMClient(options)
        judge = jev.JevClient(options)
        budget = ReplyBudget(0, clock=lambda: 0)
        budget.source_id = 77
        token = CURRENT.set(budget)
        try:
            with self.assertLogs("wxbot_framework.integrations.reply_measure") as logs:
                with patch.object(llm, "urlopen", return_value=BytesIO(json.dumps({
                    "id": "reply-first", "model": "served-model",
                    "choices": [{"message": {"content": "private-reply"}}],
                    "usage": {"prompt_tokens": 44, "prompt_tokens_details": {"cached_tokens": 0},
                              "custom": "private-usage"},
                }).encode())):
                    self.assertEqual(chat.complete_text("private-system", "private-input"), "private-reply")
                with patch.object(jev, "urlopen", return_value=BytesIO(b'{"answers":{"q0":{"noul":0.4}}}')):
                    self.assertEqual(judge.noul({}, [{"instructions": "i", "true": "t", "false": "f"}]), [0.4])
                with patch.object(llm, "urlopen", side_effect=TimeoutError):
                    with self.assertRaises(llm.LLMTimeoutError):
                        chat.complete_text("private-system", "private-input")
        finally:
            CURRENT.reset(token)
        records = [json.loads(line.split("回复性能 ", 1)[1]) for line in logs.output]
        results = [row for row in records if row["kind"] == "model"]
        self.assertEqual([row["source_id"] for row in results], [77, 77, 77])
        self.assertEqual({row["call_id"] for row in results},
                         {row["call_id"] for row in records if row["kind"] == "model_start"})
        self.assertEqual(results[0]["usage"], {"prompt_tokens": 44, "prompt_tokens_details": {"cached_tokens": 0}})
        self.assertEqual(results[0]["response_model"], "served-model")
        self.assertNotIn("usage", results[1])
        self.assertEqual(results[2]["error"], "LLMTimeoutError")
        self.assertNotIn("private-", "\n".join(logs.output))

    def test_pending_text_preserves_initial_progress_and_logs_late_confirmation(self):
        import test_image_generation as images

        scene = images.ImageGenerationTests()
        scene.setUp()
        self.addCleanup(scene.doCleanups)
        self.addCleanup(scene.tearDown)
        message = scene.message("测试问题")
        pending = PendingText(message.chat_id, "接单正文", (message.sender_id,), 0)
        purpose = DELIVERY_PURPOSE.set("progress")
        try:
            with self.assertLogs("wxbot_framework.integrations.reply_measure") as logs:
                with patch.object(scene.backend, "send_at_text", return_value=pending):
                    self.assertIs(scene.ctx.reply_at(message, "接单正文"), pending)
                pending.confirm()
        finally:
            DELIVERY_PURPOSE.reset(purpose)
        receipts = [json.loads(line.split("回复性能 ", 1)[1]) for line in logs.output]
        self.assertEqual([(row["status"], row["purpose"]) for row in receipts],
                         [("unconfirmed", "progress"), ("submitted", "progress")])
        self.assertEqual(receipts[0]["receipt_id"], receipts[1]["receipt_id"])
        self.assertLessEqual(receipts[0]["boundary_ns"], receipts[1]["boundary_ns"])
        self.assertTrue(receipts[1]["late"])
