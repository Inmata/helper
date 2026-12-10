"""Real plugin entry points with local capture; no network or live WeChat."""
from contextlib import contextmanager
import json
import socket
import threading
import time
from unittest import TestCase
from unittest.mock import patch
from types import SimpleNamespace

import test_chat_summary as fixtures
from plugins.knowledge import Plugin as KnowledgePlugin
from plugins.stickers import Plugin as StickerPlugin
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.conversation.members import SnapshotExpired
from wxbot_framework.conversation.status_replies import StatusReplies
from wxbot_framework.messaging.ordering import MessageWatermarks


class VoiceFixture:
    def __init__(self):
        self.calls = []
        self.phrase = ""
        self.candidates = []
        self.wrote = lambda: None
        self.summaries = []

    def complete_text(self, system, user, **_):
        self.calls.append((system, json.JSONDecoder().raw_decode(user)[0]))
        self.wrote()
        return self.phrase

    def complete_json(self, system, user, **_):
        payload, _ = json.JSONDecoder().raw_decode(user)
        if "candidates" in payload:
            return {"candidate_ids": self.candidates}
        self.summaries.append(payload)
        return {"summary": "测试成员说晚饭吃面。"}


class MiscReplyVoiceTests(TestCase):
    def setUp(self):
        self.fx = fixtures.DailySummaryTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("no live network")))
        self.voice = self.fx.ctx._llm = VoiceFixture()
        self.archives = KnowledgePlugin()
        self.archives.on_load(self.fx.ctx)
        self.addCleanup(self.archives.on_unload, self.fx.ctx)
        self.watermarks = MessageWatermarks()
        self.sequence = 0

    def messages(self):
        return [text for _, text in self.fx.backend.sent]

    def send(self, plugin, text, *, sender=fixtures.CAT, room=fixtures.ROOM):
        self.sequence += 1
        msg = self.fx.message(text, sequence=self.sequence, sender=sender, room=room,
                              data={"native_message_id": str(880000000000 + self.sequence)})
        plugins = SimpleNamespace(capture=self.watermarks.capture, is_active=lambda name: False,
                                  dispatch=lambda m: plugin.on_message(m, self.fx.ctx))
        MessageIngress(SimpleNamespace(config={}, members=self.fx.store, plugins=plugins)).submit(msg)
        return msg

    def wait(self, still_working):
        until = time.monotonic() + 3
        while still_working() and time.monotonic() < until:
            time.sleep(.01)
        self.assertFalse(still_working())

    def test_summary_empty_and_help_use_persona_but_success_keeps_real_count_and_authorship(self):
        self.voice.phrase = "这段真没啥能给你捋的。"
        self.send(self.fx.plugin, "/总结群聊")
        self.assertEqual(self.messages(), [self.voice.phrase])
        self.assertEqual(self.voice.calls[-1][1]["程序已确认的事实"]["可总结条数"], 0)
        self.assertEqual(self.voice.summaries, [])

        self.voice.phrase = "这个得带上名字，格式放这儿。"
        self.send(self.fx.plugin, "/总结")
        self.assertIn(self.voice.phrase, self.messages()[-1])
        self.assertIn("/总结 昵称 [1—5000条或今天]", self.messages()[-1])

        self.send(self.fx.plugin, "晚饭吃面")
        self.send(self.fx.plugin, "这是另一个群", room=fixtures.OTHER_ROOM)
        self.send(self.fx.plugin, "/总结群聊")
        self.assertEqual([row["text"] for row in self.voice.summaries[-1]["data"]], ["晚饭吃面"])
        self.assertIn("实际1条", self.messages()[-1])
        self.assertIn("测试成员说晚饭吃面。", self.messages()[-1])

    def test_same_empty_summary_rewrites_for_each_active_personality(self):
        self.voice.phrase = "这段没什么可总结的。"
        self.send(self.fx.plugin, "/总结群聊 今天")
        self.fx.store.set_personality(fixtures.ROOM, "俏皮")
        self.voice.phrase = "今天还没攒到能捋的料呢。"
        self.send(self.fx.plugin, "/总结群聊 今天")
        self.assertEqual(self.messages(), ["这段没什么可总结的。", "今天还没攒到能捋的料呢。"])
        self.assertNotEqual(self.voice.calls[0][0], self.voice.calls[1][0])
        self.assertEqual(self.voice.calls[0][1], self.voice.calls[1][1])

    def test_archive_chooser_preserves_both_exact_numbers_and_only_arms_after_send(self):
        a = self.fx.knowledge.entity(fixtures.ROOM, "陈俊山", pinned=True)
        b = self.fx.knowledge.entity(fixtures.ROOM, "陈小山", pinned=True)
        self.voice.candidates = [a["id"], b["id"]]
        self.voice.phrase = "你说哪位？回序号或名字就行。"
        self.send(self.archives, "/档案 小山")
        self.wait(self.archives.has_pending_callbacks)
        self.assertEqual(self.messages()[-1].splitlines(), [self.voice.phrase, "1. 陈俊山", "2. 陈小山"])
        self.assertTrue(self.voice.calls[-1][1]["有另附的精确内容"])
        self.assertNotIn("陈小山", json.dumps(self.voice.calls[-1][1], ensure_ascii=False))

        self.voice.phrase = "陈小山这人我这儿还没攒够资料。"
        self.send(self.archives, "2", sender=fixtures.OTHER)
        self.assertNotIn(self.voice.phrase, self.messages())
        self.send(self.archives, "2")
        self.wait(self.archives.has_pending_callbacks)
        self.assertIn(self.voice.phrase, self.messages())

        self.voice.phrase = "你再想想。"  # Doesn't describe how to respond; shouldn't offer a hidden choice.
        self.send(self.archives, "/档案 小山")
        self.wait(self.archives.has_pending_callbacks)
        count = len(self.messages())
        self.send(self.archives, "2")
        self.assertEqual(len(self.messages()), count)

    def test_sticker_hit_sends_original_image_and_missing_name_preserves_catalog(self):
        stickers = StickerPlugin()
        with (patch("plugins.stickers.sticker_catalog", return_value={"吃瓜": "original.gif", "懂了": "got.png"}),
              patch.object(self.fx.ctx, "reply_image", return_value=True) as send):
            self.send(stickers, "/表情 吃瓜")
            self.assertEqual(send.call_args.args[1], "original.gif")
            self.assertEqual(self.voice.calls, [])
            self.voice.phrase = "这张不在我手里，看看下面两张？"
            self.send(stickers, "/表情 摇头")
            self.assertEqual(self.messages()[-1], self.voice.phrase + "\n吃瓜、懂了")
            self.assertEqual(send.call_count, 1)

            self.voice.phrase = "刚才那张没发出去。"
            send.return_value = False
            self.send(stickers, "/表情 吃瓜")
            self.assertEqual(send.call_count, 2)
            self.assertEqual(self.messages()[-1], self.voice.phrase)
            self.assertEqual(self.voice.calls[-1][1]["程序已确认的事实"]["发送状态"], "未成功")

    def test_history_receipt_uses_writer_and_guard_stops_stale_output(self):
        status = StatusReplies(self.fx.ctx.logger)
        self.addCleanup(status.close)
        msg = self.fx.message("帮我找找阿青上周说过什么")
        persona = self.fx.ctx.personality(msg)
        active = [True]

        @contextmanager
        def guard():
            if not active[0]:
                raise SnapshotExpired("work completed")
            yield

        self.voice.phrase = "等一下，我翻翻群里之前那几句。"
        facts = {"本群取材受理": "确实开始查看本群旧聊天记录"}
        status.submit(msg, self.fx.ctx, facts, personality=persona, guard=guard, at=False)
        self.wait(status.busy)
        self.assertEqual(self.messages()[-1], self.voice.phrase)
        self.assertEqual(self.voice.calls[-1][1]["程序已确认的事实"], facts)

        self.voice.wrote = lambda: active.__setitem__(0, False)
        self.voice.phrase = "这条不该在工作结束后补发。"
        status.submit(msg, self.fx.ctx, facts, personality=persona, guard=guard, at=False)
        self.wait(status.busy)
        self.assertEqual(len(self.messages()), 1)

    def test_unknown_command_never_exposes_admin_commands_and_memory_miss_is_not_canned(self):
        self.voice.phrase = "这条我认不出来，看看下面这条。"
        self.send(self.archives, "/绑定人 小明", sender=fixtures.OTHER)
        self.assertIn("/help", self.messages()[-1])
        self.assertTrue(self.voice.calls, "未知命令提示没有调用口吻写手")
        payload = self.voice.calls[-1][1]["程序已确认的事实"]
        self.assertEqual(payload["可尝试的准确命令"], "/help")
        before = self.messages()
        self.voice.phrase = "可以用 /管理 找回那条。"
        self.send(self.archives, "/绑定人 小明", sender=fixtures.OTHER)
        self.assertEqual(self.messages(), before, "不得把模型新造的管理命令发给普通群友")

        self.voice.phrase = "我没翻到跟手碟有关的长期记录。"
        self.send(self.archives, "/记忆 手碟")
        self.assertEqual(self.messages()[-1], self.voice.phrase)
        self.assertEqual(self.voice.calls[-1][1]["程序已确认的事实"]["检索的关键词"], "手碟")
