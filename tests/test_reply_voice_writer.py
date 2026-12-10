"""Offline boundary tests: prose provenance, exact data, and safe suppression."""
from contextlib import contextmanager
from types import SimpleNamespace
import json
import unittest

from wxbot_framework.conversation.members import SnapshotExpired
from wxbot_framework.conversation.reply_voice import reply_in_voice, write_reply
from wxbot_framework.integrations.llm import LLMError


class ReplyVoiceWriterTests(unittest.TestCase):
    def setUp(self):
        self.message = object()
        self.personality = object()
        self.writes = []
        self.routes = []
        self.sent = []
        self.guard_depth = 0
        self.live = True
        self.model = SimpleNamespace(complete_text=self.complete_text)
        self.ctx = SimpleNamespace(llm_for=self.route, reply=self.send, reply_at=self.send,
                                   logger=SimpleNamespace(info=lambda *a: None))
        self.output = "想接着画，就把下面这行再发我一下。"

    def route(self, message, *, personality, for_reply):
        self.routes.append((message, personality, for_reply))
        return self.model

    def complete_text(self, system, user, **kwargs):
        self.assertEqual(self.guard_depth, 0, "do not hold the delivery / SQLite guard across the model")
        self.writes.append((system, json.loads(user), kwargs))
        if isinstance(self.output, Exception):
            raise self.output
        return self.output

    @contextmanager
    def guard(self):
        if not self.live:
            raise SnapshotExpired("fixture")
        self.guard_depth += 1
        try:
            yield
        finally:
            self.guard_depth -= 1

    def send(self, message, body, *, delivery_guard=None):
        with delivery_guard():
            self.sent.append(body)
            return True

    def invoke(self, *, verbatim=(), **options):
        return reply_in_voice(self.ctx, self.message, intent="告知如何继续",
                              facts={"状态": "这次未开始", "只可另发": True}, verbatim=verbatim,
                              personality=self.personality, delivery_guard=self.guard, **options)

    def test_two_writer_outputs_move_prose_and_not_program_command(self):
        command = "/生图 保留  双空格；不要画人"
        for body in ("还是得把下面这行重发给我。", "你另发下面那句，我再接着做。"):
            self.output = body
            self.assertTrue(self.invoke(verbatim=(command,)))
            actual = self.sent[-1]
            self.assertEqual(actual, body + "\n" + command)
            req = self.writes[-1][1]
            self.assertNotIn(command, json.dumps(req, ensure_ascii=False))
            self.assertTrue(req["有另附的精确内容"])
            self.assertEqual(req["程序已确认的事实"]["状态"], "这次未开始")
        self.assertEqual(self.routes, [(self.message, self.personality, True)] * 2)

    def test_empty_offline_injected_command_or_missing_required_never_sends(self):
        for body in (LLMError("offline"), "", "只说一句\n/生图 自己编造", "/生图 自己编造", "语义不全"):
            with self.subTest(body=body):
                self.output = body
                self.assertFalse(self.invoke(verbatim=("/生图 固定内容",), required=("重发",)))
        self.assertEqual(len(self.writes), 5)
        self.assertEqual(self.sent, [])

    def test_guard_rechecks_after_generation(self):
        original = self.complete_text

        def expire(*args, **kwargs):
            result = original(*args, **kwargs)
            self.live = False
            return result

        self.model.complete_text = expire
        self.assertFalse(self.invoke())
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.sent, [])

    def test_too_long_fails_without_truncating_data(self):
        payload = "必须保留" * 40
        body = write_reply(self.ctx, self.message, intent="提示", facts={}, verbatim=(payload,), max_bytes=120)
        self.assertEqual(body, "")
        self.assertEqual(self.sent, [])

    def test_model_cannot_insert_an_unapproved_command_into_prose(self):
        self.output = "请发 /管理 看看。"
        self.assertFalse(self.invoke(verbatim=("/help",), commands=("/help",)))
        self.output = "重发 /生图 试试。"
        self.assertTrue(self.invoke(required=("/生图",)))
        self.assertEqual(self.sent, ["重发 /生图 试试。"])
