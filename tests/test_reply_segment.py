from dataclasses import replace
from io import BytesIO
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.conversation.turns import ConversationTurns
from wxbot_framework.integrations.llm import LLMClient, LLMFormatError
from wxbot_framework.integrations.reply_segment import MAX_SEGMENT_BYTES, MAX_TAIL_BYTES, ReplySegment, SegmentWrite
from wxbot_framework.integrations.wechat import NativeTextBackend
from wxbot_framework.messaging.message import Message


ROOM = "12345678@chatroom"
BOT = "wxid_test_robot"
ROUTE = ("http://localhost", "fixture", "low")


def messages(text, system="当前有效规则"):
    return [{"role": "system", "content": system}, {"role": "user", "content": text}]


class ReplySegmentTests(TestCase):
    def test_truncated_model_body_never_becomes_a_delivered_packet(self):
        write = SegmentWrite()
        model = LLMClient({"api_key": "isolated-fixture"})
        with patch("wxbot_framework.integrations.llm.urlopen",
                   return_value=BytesIO(b'{"choices":[{"finish_reason":"length","message":{"content":"partial"}}]}')):
            with write.capture(), self.assertRaises(LLMFormatError):
                model.complete_text("规则", "问题")
        self.assertIsNone(write.segment)

    def test_only_replace_the_packet_within_both_byte_limits_and_same_rules(self):
        for label, old, new, route in (
            ("new_tail", "第一问", messages("字" * (MAX_TAIL_BYTES // 3)), ROUTE),
            ("whole_packet", "字" * ((MAX_SEGMENT_BYTES - 300) // 3), messages("字" * 100), ROUTE),
            ("new_rules", "第一问", messages("追问", system="新规则"), ROUTE),
            ("new_model", "第一问", messages("追问"), (ROUTE[0], "另一模型", ROUTE[2])),
        ):
            with self.subTest(label=label):
                write = SegmentWrite(lambda: ReplySegment("original", messages(old), "原答", ROUTE))
                scope, result = write.prepare(new, route)
                self.assertNotEqual(scope, "original")
                self.assertEqual(result, new)

    def test_concurrent_turn_takes_the_previous_packet_at_most_once(self):
        turns = ConversationTurns()
        first = Message("第一个问题", ROOM, sender_id="wxid_sender", session_id="fixture")
        initial = turns.open(first, first.text, 0)
        turns.sent(initial, "答案")
        turns.complete_dialogue(initial, ("scope", "packet"))
        turns.close(initial)

        next_message = replace(first, received_at=monotonic())
        prior = turns.continuation(next_message)
        owner = turns.open(next_message, "先到的追问", 0, previous=prior)
        competing = turns.open(replace(next_message, received_at=monotonic()), "同时到的追问", 0, previous=prior)
        self.assertEqual(owner.previous_dialogue, ("scope", "packet"))
        self.assertIsNone(turns.dialogue_for(owner))
        self.assertIsNone(competing.previous_dialogue)

    def test_native_recall_invalidates_cached_and_active_packets_before_dispatch(self):
        turns = ConversationTurns()
        first = Message("第一个问题", ROOM, sender_id="wxid_sender", session_id="fixture")
        initial = turns.open(first, first.text, 0)
        turns.sent(initial, "答案")
        turns.complete_dialogue(initial, ("scope", "packet"))
        turns.close(initial)

        next_message = replace(first, received_at=monotonic())
        prior = turns.continuation(next_message)
        active = turns.open(next_message, "正在写的追问", 0, previous=prior)
        self.assertIsNotNone(turns.dialogue_for(active))
        write = SegmentWrite(lambda: (turns.dialogue_for(active) or (None, None))[1])
        native = NativeTextBackend(Path(__file__).resolve().parents[1], {}).raw
        native.router.set_account(BOT)
        raw = SimpleNamespace(type=10002, sender=ROOM.encode(), receiver=BOT.encode(),
                              text=b"<sysmsg><revokemsg><newmsgid>123</newmsgid></revokemsg></sysmsg>")
        mapped = native._map_message(raw)
        self.assertFalse(mapped["dispatch_to_plugins"])
        app = SimpleNamespace(config={"chat_allowlist": [ROOM]},
                              plugins=SimpleNamespace(capture=lambda message: message),
                              members=SimpleNamespace(turns=turns))
        MessageIngress(app).submit(Message.from_native(11046, mapped, "fixture"))
        self.assertIsNone(turns.dialogue_for(active))
        original = messages("撤回后的同题追问")
        _, outgoing = write.prepare(original, ROUTE)
        self.assertEqual(outgoing, original)
        turns.sent(active, "撤回期间生成的答案")
        turns.complete_dialogue(active, ("scope", "packet"))
        later = replace(first, received_at=monotonic())
        self.assertIsNone(turns.continuation(later).dialogue)
