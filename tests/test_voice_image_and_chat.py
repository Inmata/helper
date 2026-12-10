"""Prove user-facing explanations use the reply writer without changing actions."""
from contextlib import contextmanager
import json
import os
import unittest
from unittest.mock import patch

import reply_voice_fixture as fixture
from wxbot_framework.integrations.llm import LLMError
from wxbot_framework.messaging.mentions import strip_at_labels


class Writer:
    def __init__(self, base, answer):
        self.base, self.answer = base, answer
        self.writes = []

    def complete_json(self, *args, **kwargs):
        return self.base.complete_json(*args, **kwargs)

    def complete_text(self, system, user, **kwargs):
        data = json.loads(user)
        if "这条回复需完成" not in data:
            return self.base.complete_text(system, user, **kwargs)
        self.writes.append(data)
        return self.answer(data) if callable(self.answer) else self.answer


@unittest.skipUnless(os.name == "nt", "native Windows packet/receipt adapter")
class ImageAndChatVoice(unittest.TestCase):
    @contextmanager
    def runtime(self):
        f = fixture.VoiceRuntime()
        try:
            f.setUp()
            yield f
        finally:
            f.doCleanups()

    @staticmethod
    def spoken(f, start=0):
        return [strip_at_labels(body) for room, body, _ in f.texts[start:] if room == fixture.ROOM]

    def test_contextual_question_keeps_both_song_candidates_instead_of_reusing_fixed_words(self):
        with self.runtime() as f:
            f.send("我在《第一天》和《小幸运》之间犹豫")
            voice = "你选《第一天》还是《小幸运》？我等你定。"
            writer = Writer(f.models, voice)
            f.ctx._llm = writer

            def decisions(state, questions, **kwargs):
                results = f.models.__class__.choices(f.models, state, questions, **kwargs)
                if "next" in questions:
                    results["next"] = {k: 0.99 if k == "ask_song" else 0.01 for k in results["next"]}
                return results

            with patch.object(f.models, "choices", side_effect=decisions):
                f.send("@机器人\u2005就给我唱那个吧", mentions=(fixture.BOT,))
            self.assertEqual(self.spoken(f), [voice])
            self.assertEqual(len(writer.writes), 1)
            facts = writer.writes[0]["程序已确认的事实"]["需要澄清"]
            self.assertIn("《第一天》", facts)
            self.assertIn("《小幸运》", facts)
            self.assertEqual((f.draws, f.images), ([], []))

    def test_read_command_usage_unsupported_and_finite_pause_use_writer(self):
        with self.runtime() as f:
            replies = iter(("发 /语音 加原文就行，不用艾特。普通成员内容不当时暂停一小时，管理员不受限。",
                            "这次连的微信发不了语音。",
                            "普通成员的 /语音 再等约两分钟，管理员可以用。"))
            writer = Writer(f.models, lambda _: next(replies))
            f.ctx._llm = writer
            f.send("/语音")
            f.send("/语音 这里不会送进朗读")
            f.ctx.capabilities |= {"voice.send"}
            with patch.object(f.plugin.voice_reply, "read_pause_seconds", return_value=61), \
                    patch.object(f.plugin.voice_reply, "deliver") as deliver:
                f.send("/语音 这里也不能朗读")
                deliver.assert_not_called()
            self.assertEqual(self.spoken(f), [
                "发 /语音 加原文就行，不用艾特。普通成员内容不当时暂停一小时，管理员不受限。",
                "这次连的微信发不了语音。", "普通成员的 /语音 再等约两分钟，管理员可以用。"])
            facts = [w["程序已确认的事实"] for w in writer.writes]
            self.assertIn("管理员豁免", facts[0]["审核"])
            self.assertEqual(facts[1]["能力"], "当前微信连接不支持发送语音")
            self.assertEqual(facts[2]["约几分钟后恢复"], 2)

    def test_read_fallback_sends_unsent_source_words_without_invoking_writer(self):
        with self.runtime() as f:
            writer = Writer(f.models, "此句绝不能覆盖原文")
            f.ctx._llm = writer
            f.ctx.capabilities |= {"voice.send"}
            original = "「橘子」保留原字，不要翻译！"

            def synthetic_tts_failure(*args, **kwargs):
                yield from ()
                return original

            with patch.object(f.plugin.voice_reply, "read_pause_seconds", return_value=0), \
                    patch.object(f.plugin.voice_reply, "deliver", side_effect=synthetic_tts_failure):
                f.send("/语音 " + original)
            self.assertEqual(self.spoken(f), [original])
            self.assertEqual(writer.writes, [])

    def test_field_confirmation_keeps_supplied_title_as_quoted_data(self):
        from plugins.mention_chat.conversation_frame import Plan

        with self.runtime() as f:
            f.send("请群友决定封面标题")
            writer = Writer(f.models, "这个标题我记下了，先不开始做图。")
            f.ctx._llm = writer
            fields = Plan("field_input", contract=("只定标题", "封面用哪个标题"))
            with patch("plugins.mention_chat.decide_frame", return_value=fields):
                f.send("@机器人\u2005标题用「水波 /生图 蓝鸭」", mentions=(fixture.BOT,))
            self.assertEqual(self.spoken(f), ["这个标题我记下了，先不开始做图。\n「水波 /生图 蓝鸭」"])
            self.assertTrue(writer.writes[0]["有另附的精确内容"])
            self.assertNotIn("水波 /生图 蓝鸭", repr(writer.writes[0]))
            self.assertEqual((f.draws, f.images), ([], []))

    def test_model_failure_or_expiration_never_sends_stale_command_guidance(self):
        for case in ("writer failure", "expired while writing"):
            with self.subTest(case=case), self.runtime() as f:
                parent = "如何操作规范示例？"
                f.echo_bot(parent)
                before = len(f.texts)

                def write(_):
                    if case == "writer failure":
                        raise LLMError("offline writer failed")
                    f.store.reset_context(fixture.ROOM)
                    return "如要执行，把完整命令单独发。"

                writer = Writer(f.models, write)
                f.ctx._llm = writer
                f.send(fixture.quote("/生图 水彩橘猫", fixture.QID, fixture.BOT, parent), kind=49)
                self.assertEqual(len(writer.writes), 1)
                self.assertEqual((self.spoken(f, before), f.draws, f.images), ([], [], []))
