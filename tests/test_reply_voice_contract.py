"""Executable release audit for model-written reply prose vs exact command payload.

Default discovery checks safety invariants and the audit oracle. Explicitly enable the
strict voice gate to check generation provenance for each user-visible explanation.
"""
import hashlib
import os
import unittest
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import patch

import reply_voice_fixture as fixture
from wxbot_framework.integrations.llm import LLMError
from wxbot_framework.messaging.mentions import strip_at_labels
from wxbot_framework.recent_images import RECENT_IMAGES
from wxbot_framework.sdk import Message


MISS = "86000000006127"
SHORT_COMMAND = "/生图 测试；补充：随便画"
LONG_SOURCE = "淡色窗花" * 62 + "，最后不要画人"
LONG_EXTRA = "随便画，但不要换成红色"
IMAGE_SOURCE = "背景改成蓝色，不动人脸"
IMAGE_EXTRA = "边框保留"
FORMAT_PROMPT = "这段故事想做成图片，还是想读文字？"
PARENT = "要继续画，请先告诉我选哪个故事。"


@dataclass(frozen=True)
class Delivery:
    bodies: tuple
    writer_calls: tuple
    decision_calls: int
    drawings: tuple
    images: tuple
    executed_command: str = ""
    executed_prompt: str = ""


def check_voice(model_text, delivery, *, command=""):
    """Whole explanatory text, not a token, must originate at the writing boundary."""
    expected = [model_text] + ([command] if command else [])
    actual = "\n".join(delivery.bodies).splitlines()
    actual = [line for line in actual if line.strip()]
    if not delivery.writer_calls:
        raise AssertionError(f"未调用回复模型；实际发送={delivery.bodies!r}，实际决策调用={delivery.decision_calls}")
    if actual != expected:
        raise AssertionError(f"说明或精确载荷未保留；期望={expected!r}，实际={actual!r}")
    if delivery.drawings or delivery.images:
        raise AssertionError(f"在重新授权前已执行={delivery.drawings!r}")


def sample(text, *, calls=("writer",), decision=0):
    return Delivery((text,), calls, decision, (), ())


class Writer:
    def __init__(self, base, answer, fail=False):
        self.staging = True
        self.base = base
        self.answer = answer
        self.fail = fail
        self.calls = []

    def complete_json(self, *args, **kwargs):
        return self.base.complete_json(*args, **kwargs)

    def complete_text(self, system, user, **kwargs):
        if self.staging:
            return self.base.complete_text(system, user, **kwargs)
        self.calls.append((system, user))
        if self.fail:
            raise LLMError("offline stub: reply model timed out")
        return self.answer


class Decisions:
    """Only chooses; it does not write to the user."""
    def __init__(self, base):
        self.base = base
        self.calls = 0

    def noul(self, *args, **kwargs):
        self.calls += 1
        return self.base.noul(*args, **kwargs)

    def choices(self, *args, **kwargs):
        self.calls += 1
        return self.base.choices(*args, **kwargs)

    def choice(self, *args, **kwargs):
        self.calls += 1
        return self.base.choice(*args, **kwargs)


PHRASES = {
    "short": ("这句没对上哪次画图。要继续的话，把下面整行另发我一次。",
              "先别让我猜是哪一单：想接着画，单独发下边那句就行。"),
    "quoted_command": ("我没把引用里的这句当命令。想让我执行的话，请单独发完整命令。",
                       "引用里的那条没执行。你要真想运行，就把整条命令另发一遍。"),
    "format_prompt": ("你想把这段故事看成图片，还是读成文字？", "这故事你更想看配图，还是看文字版？"),
    "song": ("曲库这会儿还没有歌，暂时唱不了。", "歌单还是空的呢，现在还唱不了。"),
}


class VoiceOracleTests(unittest.TestCase):
    def test_accepts_both_personalities_and_exact_program_command(self):
        for body in PHRASES["short"]:
            check_voice(body, sample(body + "\n\n" + SHORT_COMMAND), command=SHORT_COMMAND)

    def test_rejects_unspoken_hardcoded_or_model_tampered_replies(self):
        model = PHRASES["short"][0]
        cases = [
            sample(model + "\n" + SHORT_COMMAND, calls=(), decision=1),
            sample("固定模板：" + model + "\n" + SHORT_COMMAND),
            sample(model + "\n/生图 测试"),
            sample(model + "\n/生图 测试；补充：天空请改红"),
            sample(model + "\n" + SHORT_COMMAND + "\n" + SHORT_COMMAND),
        ]
        for delivery in cases:
            with self.subTest(delivery=delivery):
                with self.assertRaises(AssertionError):
                    check_voice(model, delivery, command=SHORT_COMMAND)


@unittest.skipUnless(os.name == "nt", "native Windows packet and receipt adapter")
class ReplyVoiceContracts(unittest.TestCase):
    @contextmanager
    def runtime(self):
        f = fixture.VoiceRuntime()
        try:
            f.setUp()
            yield f
        finally:
            f.doCleanups()

    def prompt_format(self, f):
        f.plugin.contextual_routing = False
        return (patch.object(f.models, "noul", return_value=[0.6, 0.9, 0.01, 0.01, 0.01]),
                patch.object(f.models, "choice", return_value={"image": 0.1, "text": 0.02, "clarify": 0.88}))

    def image_fixture(self, f):
        path = f.tmp / "owner-picture.png"
        path.write_bytes(fixture.PNG)
        md5 = hashlib.md5(fixture.PNG).hexdigest()
        data = {"room_wxid": fixture.ROOM, "chat_id": fixture.ROOM, "self_wxid": fixture.BOT,
                "sender_id": fixture.OWNER, "wx_type": 3, "sequence": 88, "native_message_id": "10001",
                "image_status": "ready", "image_path": str(path), "image_metadata": {"md5": md5}}
        RECENT_IMAGES.note(data)
        f.ingress.submit(Message.from_native(11046, data, f.native.session_id))
        f.drain()
        return f'<msg><img md5="{md5}"/></msg>', str(path)

    def _replay(self, case, answer, *, writer_offline=False):
        with self.runtime() as f:
            writer = Writer(f.models, answer, fail=writer_offline)
            decisions = Decisions(f.models)
            f.ctx._llm, f.ctx._jev = writer, decisions
            if case == "quoted_command":
                f.echo_bot(PARENT)
            if case == "song":
                f.plugin.songs.catalog = lambda: []
            n, start = decisions.calls, len(f.texts)
            writer.staging = False
            if case == "format_prompt":
                noul, choice = self.prompt_format(f)
                with noul, choice:
                    f.send("@机器人\u2005生成这个黄鸭故事", mentions=(fixture.BOT,))
            elif case == "quoted_command":
                q = fixture.quote("/生图 水彩橘猫", fixture.QID, fixture.BOT, PARENT)
                f.send(q, kind=49)
            elif case == "song":
                f.send("/点歌")
            else:
                self.fail(case)
            texts = tuple(strip_at_labels(body) for room, body, _ in f.texts[start:] if room == fixture.ROOM)
            result = Delivery(texts, tuple(writer.calls), decisions.calls - n, tuple(f.draws), tuple(f.images))
            self.assertFalse(result.drawings, "未重新确认就提交了实际工具")
            self.assertFalse(result.images)
            if case == "quoted_command" and not writer_offline:
                writer.staging = True
                sent = f.send("/生图 水彩橘猫")
                f.replay(sent)
                prompt, = (r["prompt"] for r in f.draws)
                self.assertEqual(prompt, "水彩橘猫")
                self.assertEqual(f.images, [(fixture.ROOM, fixture.PNG)])
                return Delivery(result.bodies, result.writer_calls, result.decision_calls, (), (), sent.text, prompt)
            return result

    def check_pair(self, case):
        deliveries = []
        for answer in PHRASES[case]:
            with self.subTest(case=case, model=answer):
                result = self._replay(case, answer)
                check_voice(answer, result)
                deliveries.append(result)
        return deliveries

    def test_initial_format_choice_is_written(self):
        self.check_pair("format_prompt")

    def test_song_empty_reply_is_written(self):
        self.check_pair("song")

    def test_quoted_command_stays_nonexecuting_and_standalone_redelivery_is_exact(self):
        a, b = self.check_pair("quoted_command")
        self.assertEqual((a.executed_command, b.executed_command), ("/生图 水彩橘猫",) * 2)
        self.assertEqual((a.executed_prompt, b.executed_prompt), ("水彩橘猫",) * 2)

    def test_long_or_picture_request_is_not_replaced_by_an_unbound_reply(self):
        for source, attached in ((LONG_SOURCE, False), (IMAGE_SOURCE, True)):
            with self.runtime() as f, self.subTest(attached=attached):
                f.models.needs_input.add(source)
                ref = None
                if attached:
                    image, ref = self.image_fixture(f)
                    # A native /生图 request is now judged like other quoted input. The fixture
                    # otherwise votes silent, which would never reach the voice contract.
                    f.models.frame_answers = {"quote_audience": "bot", "next": "edit", "authority": "yes"}
                    f.send(fixture.quote("/生图 " + source, "10001", fixture.OWNER, image, 3), kind=49)
                    f.models.frame_answers.clear()
                else:
                    f.ask(source)
                self.assertTrue(any(fixture.ASK in body for _, body, _ in f.texts), f.texts)
                self.assertEqual(f.models.tasks[-1]["本次请求"], source)
                if attached:
                    self.assertEqual(f.models.tasks[-1]["本次参考图"], ["I1"])
                old_job = next(iter(f.plugin.image_reply._jobs.values()))
                before = len(f.texts)
                f.send(fixture.quote(IMAGE_EXTRA if attached else LONG_EXTRA, MISS,
                                     fixture.OTHER, "另一人的无关问题"), kind=49)
                current_job = next(iter(f.plugin.image_reply._jobs.values()))
                self.assertIs(old_job, current_job)
                self.assertEqual(current_job.prompt, source)
                if attached:
                    self.assertEqual(tuple(r.path for r in current_job.references), (ref,))
                self.assertFalse(any("/生图 " in body for _, body, _ in f.texts[before:]))
                self.assertEqual((f.draws, f.images), ([], []))

    def test_unrelated_format_reply_does_not_trigger_image(self):
        with self.runtime() as f:
            noul, choice = self.prompt_format(f)
            with noul, choice, patch.object(f.models, "complete_text", return_value=FORMAT_PROMPT):
                f.send("@机器人\u2005生成这个黄鸭故事", mentions=(fixture.BOT,))
            self.assertTrue(any(FORMAT_PROMPT in body for _, body, _ in f.texts))
            before = len(f.texts)
            f.send(fixture.quote("图片", MISS, fixture.OTHER, "另一个人的问题"), kind=49)
            self.assertEqual((f.draws, f.images), ([], []))
            self.assertFalse(any("/生图 " in body for _, body, _ in f.texts[before:]))

    def test_writer_outage_cannot_masquerade_as_persona_guidance(self):
        for case in ("quoted_command", "format_prompt"):
            with self.subTest(case=case):
                result = self._replay(case, PHRASES[case][0], writer_offline=True)
                self.assertTrue(result.writer_calls)
                self.assertEqual(result.bodies, ())
