"""离线捕获艾特写回复的实际 HTTP 组包，检查首问的公共前缀。"""
import io
import json
import re
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

from support.recyclable_tempdir import RecyclableTemporaryDirectory
from wxbot_framework.conversation.dialogue import Dialogue, SYSTEM
from wxbot_framework.conversation.members import MemberStore
from wxbot_framework.conversation.personality import FIXED_NAME, PLAYFUL_NAME, PersonalityLLM, PersonalityState
from wxbot_framework.integrations.llm import LLMClient
from wxbot_framework.lore import GROUP_LORE
from wxbot_framework.sdk import Message

NAMES = {"wxid_a": "成员甲", "wxid_b": "成员乙", "wxid_c": "成员丙"}
ROOMS = ("12345678@chatroom", "12345679@chatroom")


def record_text(index):
    return f"模拟记录{index:02d}已核对。"


def capture(snapshot, *, quote=None, minute=5, style="本群风格甲", system=None, personality=PLAYFUL_NAME):
    state = PersonalityState(snapshot.room, name=personality, supplement=style)
    client = LLMClient({"model": "offline", "api_key": "offline", "base_url": "http://127.0.0.1:1"})
    model = PersonalityLLM(client, state, current=lambda: True, for_reply=True)
    captured = []

    def offline_response(request, **kwargs):
        captured.append(json.loads(request.data)["messages"])
        return io.BytesIO(b'{"choices":[{"finish_reason":"stop","message":{"content":"ok"}}]}')

    clock = lambda: f"2026-01-01T02:{minute:02d}:00+00:00"
    with patch("wxbot_framework.integrations.llm.urlopen", side_effect=offline_response):
        Dialogue(model, display_timezone="Asia/Taipei", clock=clock).reply(snapshot, system=system, quote=quote)
    if len(captured) != 1:
        raise AssertionError(f"应捕获一次写回复请求，实际 {len(captured)} 次")
    return captured[0]


def through(messages, marker):
    result = []
    for message in messages:
        text = message["content"]
        pos = text.find(marker)
        if pos >= 0:
            result.append((message["role"], text[:pos + len(marker)]))
            return result
        result.append((message["role"], text))
    raise AssertionError("应保留的测试材料缺失：" + marker)


class PromptPrefixTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(".runtime/tests")
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = RecyclableTemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        config = Path(temporary.name) / "members.json"
        config.write_text(json.dumps({
            "database_file": "prefix.sqlite3",
            "history_enabled": True,
            "groups": {room: [] for room in ROOMS},
        }), encoding="utf8")
        self.store = MemberStore(config, "wxid_robot")
        self.addCleanup(self.store.close)
        self.source = {}
        self.populate(ROOMS[0], 1, 42)

    def populate(self, room, start, end):
        for index in range(start, end + 1):
            sender = tuple(NAMES)[(index - 1) % 3]
            native = {"native_message_id": str(index), "sender_wechat_name": NAMES[sender]}
            if index in (5, 9):
                sender = "wxid_robot"
                from wxbot_framework.messaging.message import IdentifiedSubmission
                ticket = self.store.outbound.prepare(room,"voice",record_text(index))
                self.store.outbound.finish(ticket,IdentifiedSubmission("voice",str(index)))
                native = {"native_message_id": str(index), "context_kind": "voice", "bot_generated": True}
            msg = Message(record_text(index), room, sender_id=sender, is_group=True,
                          sequence=index, session_id="prefix", is_self=sender == self.store.account, data=native)
            self.assertTrue(self.store.record(msg))
            self.source[index] = msg

    def snapshot(self, question="本轮甲问题", *, first=1):
        return replace(self.store.conversation_snapshot(self.source[first + 40]), current=question)

    def capture(self, *, question="本轮甲问题", first=1, **kwargs):
        return capture(self.snapshot(question, first=first), **kwargs)

    def assert_history(self, messages, first, excluded=()):
        entries = [int(index) for msg in messages if msg["role"] != "system"
                   for index in re.findall(r"模拟记录(\d+)已核对。", msg["content"].split("【当前发言者】", 1)[0])]
        self.assertEqual(sorted(entries), [i for i in range(first, first + 40) if i not in excluded])
        ordered = re.search(r"【历史原顺序】主体序号：(.*)；较早记录序号：(.*)", messages[-1]["content"])
        self.assertIsNotNone(ordered)
        self.assertEqual([int(i) for part in ordered.groups() for i in part.split("、")], entries)

    def same_through(self, first, second, marker, problem):
        self.assertTrue(through(first, marker) == through(second, marker), problem)

    def test_repeat(self):
        self.assertEqual(self.capture(), self.capture())

    def test_reword_fixed_rules(self):
        new_rule = "模拟修订后的固定规则。"
        revised = SYSTEM + "\n" + new_rule
        a = self.capture(system=revised)
        b = self.capture(system=revised, question="本轮乙问题")
        through(a, new_rule)
        through(b, new_rule)
        self.same_through(a, b, record_text(40), "修改固定规则后，同版本内换问题破坏了历史前缀")

    def test_question(self):
        a, b = self.capture(), self.capture(question="本轮乙问题")
        through(a, "本轮甲问题")
        through(b, "本轮乙问题")
        self.same_through(a, b, record_text(40), "提问正文改变了前面的公共历史")

    def test_time(self):
        a, b = self.capture(), self.capture(minute=17)
        through(a, "10:05")
        through(b, "10:17")
        self.same_through(a, b, record_text(40), "当前时间改变了前面的公共历史")

    def test_prefix_check_rejects_moving_the_current_turn_ahead_of_history(self):
        a, b = self.capture(), self.capture(question="本轮乙问题")
        marker = record_text(40)
        self.same_through(a, b, marker, "正确组包仍应共享历史前缀")
        for prompt in (a, b):
            tail = prompt[-1]
            lines = tail["content"].splitlines()
            index = next(i for i, line in enumerate(lines) if line.startswith("【当前提问】"))
            prompt.insert(1, {"role": "user", "content": lines.pop(index)})
            tail["content"] = "\n".join(lines)
        with self.assertRaisesRegex(AssertionError, "本轮材料提前"):
            self.same_through(a, b, marker, "本轮材料提前")

    def test_group_style(self):
        a, b = self.capture(), self.capture(style="本群风格乙")
        through(a, "本群风格甲")
        through(b, "本群风格乙")
        self.same_through(a, b, GROUP_LORE.strip().splitlines()[-1], "群风格出现在固定功能规则之前")

    def test_change_asker(self):
        a_snapshot = self.snapshot()
        msg = self.source[41]
        b_msg = replace(msg, sender_id="wxid_a", sequence=43)
        # 同一批历史，换掉当前消息的发言人后重新从存档取两份历史。
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET sender_id=?,sequence=? WHERE id=?",
                       (b_msg.sender_id, b_msg.sequence, a_snapshot.anchor_id))
        b_snapshot = replace(self.store.conversation_snapshot(b_msg), current=a_snapshot.current)
        self.assertNotEqual(a_snapshot.speaker_tag, b_snapshot.speaker_tag)
        self.assertNotEqual(a_snapshot.group_messages, b_snapshot.group_messages)
        for personality in (FIXED_NAME, PLAYFUL_NAME):
            with self.subTest(personality=personality):
                a, b = (capture(s, personality=personality) for s in (a_snapshot, b_snapshot))
                self.same_through(a, b, record_text(40), "同一批历史因换人而提前发生变化")
                for prompt, snapshot in ((a, a_snapshot), (b, b_snapshot)):
                    recent = prompt[-1]["content"].split("【群内近期发言】", 1)[1].split("【", 1)[0]
                    self.assertTrue(snapshot.group_messages and snapshot.messages)
                    for row in snapshot.group_messages:
                        self.assertNotEqual(row["sender_id"], next(
                            member for member, name in NAMES.items() if name == snapshot.speaker_name))
                        self.assertIn(row["text"], recent)
                    for row in snapshot.messages:
                        self.assertNotIn(row["text"], recent)

    def test_rolling_history(self):
        quote = {"context_id": "20", "text": record_text(20)}
        for personality in (FIXED_NAME, PLAYFUL_NAME):
            for label, qa, qb, count in (
                ("无引用", None, None, 33), ("相同引用", quote, quote, 32), ("新增引用", None, quote, 12),
            ):
                with self.subTest(personality=personality, label=label):
                    a = self.capture(quote=qa, personality=personality)
                    b = self.capture(first=2, quote=qb, personality=personality)
                    self.assert_history(a, 1, (20,) if qa else ())
                    self.assert_history(b, 2, (20,) if qb else ())
                    common = [i for i in range(8, 41) if (i != 20 or not (qa or qb))
                              and through(a, record_text(i)) == through(b, record_text(i))]
                    self.assertEqual(len(common), count)

    def test_voice_records_keep_their_history_roles(self):
        normal = self.capture(personality=FIXED_NAME)
        playful = self.capture()
        rows = json.loads(playful[1]["content"].split("\n\n", 1)[0].split("\n", 1)[1])
        for index in (5, 9):
            record = {"role": "assistant", "content": "[机器人发言] [语音] " + record_text(index)}
            self.assertIn(record, normal[1:-1])
            self.assertIn(record, rows)
        self.assertEqual([msg["role"] for msg in playful], ["system", "user"])

    def test_window_restarts_when_the_old_start_leaves_the_visible_set(self):
        self.assert_history(self.capture(), 1)
        self.populate(ROOMS[0], 43, 49)
        messages = self.capture(first=9)
        self.assert_history(messages, 9)
        self.assertIn("【历史原顺序】主体序号：16、", messages[-1]["content"])
        self.assertNotIn(record_text(8), messages[-1]["content"])

    def test_window_reset(self):
        self.assert_history(self.capture(), 1)
        self.store.reset_context(ROOMS[0])
        self.populate(ROOMS[0], 43, 83)
        messages = self.capture(first=43)
        self.assert_history(messages, 43)
        self.assertNotIn(record_text(8), messages[-1]["content"])

    def test_room_isolation(self):
        a = self.capture(question="群甲问题")
        self.populate(ROOMS[1], 80, 120)
        b = self.capture(first=80, question="群乙问题", style="本群风格乙")
        for messages, own, foreign in [(a, "群甲问题", "群乙问题"), (b, "群乙问题", "群甲问题")]:
            through(messages, own)
            self.assertFalse(any(foreign in msg["content"] for msg in messages))
        for i in range(1, 41):
            self.assertFalse(any(record_text(i) in msg["content"] for msg in b))
        for i in range(80, 120):
            self.assertFalse(any(record_text(i) in msg["content"] for msg in a))


if __name__ == "__main__":
    unittest.main(verbosity=2)
