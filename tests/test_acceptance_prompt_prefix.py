"""在 helper 仓库根目录运行本文件，离线检查写回复请求的公共开头。"""
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# 独立运行时，目标是当前工作目录里的 helper。放进 tests 后也可由 unittest 发现。
if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

from wxbot_framework.conversation.dialogue import Dialogue, SYSTEM
from wxbot_framework.conversation.history import ConversationHistory
from wxbot_framework.conversation.members import ConversationSnapshot
from wxbot_framework.conversation.personality import PLAYFUL_NAME, PersonalityLLM, PersonalityState
from wxbot_framework.integrations.llm import LLMClient
from wxbot_framework.lore import GROUP_LORE

NAMES = {"a": "成员甲", "b": "成员乙"}


def record_text(index):
    return f"模拟记录{index:02d}已核对。"


def capture(*, asker="a", question="本轮甲问题", minute=5, style="本群风格甲", first=1, room="模拟群甲", system=None):
    directory = SimpleNamespace(find_by_wxid=lambda sender, room: None,
                                safe_wechat_name=lambda sender, room: NAMES[sender])
    source = [{"id": i, "bot_generated": False, "sender_id": "a" if i % 2 else "b",
               "text": record_text(i)} for i in range(first, first + 40)]
    tags = {asker: ("P1", NAMES[asker], None)}
    history = ConversationHistory(directory).label_speakers(source, room, speakers=tags)
    snapshot = ConversationSnapshot(room=room, day="2026-01-01", generation=1,
        speaker_name=NAMES[asker], speaker_tag="P1", messages=(), current=question, history=tuple(history))
    state = PersonalityState(room, name=PLAYFUL_NAME, supplement=style)
    client = LLMClient({"model": "offline", "api_key": "offline", "base_url": "http://127.0.0.1:1"})
    model = PersonalityLLM(client, state, current=lambda: True, for_reply=True)
    captured = []
    def offline_response(request, **kwargs):
        captured.append(json.loads(request.data)["messages"])
        return io.BytesIO(b'{"choices":[{"finish_reason":"stop","message":{"content":"ok"}}]}')
    clock = lambda: f"2026-01-01T02:{minute:02d}:00+00:00"
    with patch("wxbot_framework.integrations.llm.urlopen", side_effect=offline_response):
        Dialogue(model, display_timezone="Asia/Taipei", clock=clock).reply(snapshot, system=system)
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
    def same_through(self, first, second, marker, problem):
        self.assertTrue(through(first, marker) == through(second, marker), problem)

    def test_repeat(self):
        self.assertTrue(capture() == capture(), "同一时钟和输入生成了不同请求")

    def test_reword_fixed_rules(self):
        new_rule = "模拟修订后的固定规则。"
        revised = SYSTEM + "\n" + new_rule
        a = capture(system=revised)
        b = capture(system=revised, question="本轮乙问题")
        through(a, new_rule)
        through(b, new_rule)
        self.same_through(a, b, record_text(40), "修改固定规则后，同版本内换问题破坏了历史前缀")

    def test_question(self):
        a, b = capture(), capture(question="本轮乙问题")
        through(a, "本轮甲问题")
        through(b, "本轮乙问题")
        self.same_through(a, b, record_text(40), "提问正文改变了前面的公共历史")

    def test_time(self):
        a, b = capture(), capture(minute=17)
        through(a, "10:05")
        through(b, "10:17")
        self.same_through(a, b, record_text(40), "当前时间改变了前面的公共历史")

    @unittest.expectedFailure
    def test_group_style(self):
        a, b = capture(), capture(style="本群风格乙")
        through(a, "本群风格甲")
        through(b, "本群风格乙")
        boundary = GROUP_LORE.strip().splitlines()[-1]
        self.same_through(a, b, boundary, "群风格出现在固定功能规则之前")

    @unittest.expectedFailure
    def test_change_asker(self):
        a, b = capture(), capture(asker="b")
        self.assertTrue(a != b, "换了提问人却产生相同请求")
        self.same_through(a, b, record_text(40), "同一批历史因换人而提前发生变化")

    @unittest.expectedFailure
    def test_rolling_history(self):
        a, b = capture(), capture(first=2)
        for messages, first in [(a, 1), (b, 2)]:
            for i in range(first, first + 40):
                through(messages, record_text(i))
            excluded = record_text(41 if first == 1 else 1)
            self.assertFalse(any(excluded in msg["content"] for msg in messages),
                             "窗口以外的历史混入本轮")
        self.assertTrue(any(through(a, record_text(i)) == through(b, record_text(i))
                            for i in range(2, 41)),
                        "两轮共有 39 条历史，但开头没有一条完整的共同记录")

    def test_room_isolation(self):
        a = capture(room="模拟群甲", first=1, question="群甲问题")
        b = capture(room="模拟群乙", first=80, question="群乙问题", style="本群风格乙")
        for messages, own, foreign in [(a,"群甲问题","群乙问题"), (b,"群乙问题","群甲问题")]:
            through(messages, own)
            self.assertFalse(any(foreign in msg["content"] for msg in messages))
        for i in range(1, 41):
            self.assertFalse(any(record_text(i) in msg["content"] for msg in b))
        for i in range(80, 120):
            self.assertFalse(any(record_text(i) in msg["content"] for msg in a))


if __name__ == "__main__":
    unittest.main(verbosity=2)
