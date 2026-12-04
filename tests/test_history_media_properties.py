"""不同图片、会话和时限下的离线识图回归。"""
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from test_mention_tools import Clock, FakeMagpie, RecentImages, ROOM, SENDER, image, tools
from wxbot_framework.integrations import voice_local


class VisionProperties(unittest.TestCase):
    def test_quoted_picture_retry_uses_remaining_time_and_stops_after_one_retry(self):
        cases = ((0, 1, 2, True), (0, 2, 2, False), (29, 1, 1, False))
        for elapsed, failures, calls, ok in cases:
            with self.subTest(elapsed=elapsed, failures=failures):
                clock = Clock(1000)
                checksum = uuid4().hex
                index = RecentImages(clock=Clock(990))
                image(index, message_id=1, md5=checksum)

                class Boundary(FakeMagpie):
                    def analyze_image(self, path, prompt="", *, max_chars=None, timeout=None):
                        result = super().analyze_image(path, prompt, max_chars=max_chars, timeout=timeout)
                        if len(self.images) <= failures:
                            clock.now += elapsed
                            raise TimeoutError("识图未回传")
                        return result

                runner, boundary = tools(index, magpie=Boundary(), clock=clock)
                quote = {"ref_type": "3", "svrid": "1", "image_md5": checksum}
                result = runner.run(question="这是啥", room=ROOM, sender=SENDER,
                                    received_at=1000, quote=quote, stop_at=1030)
                self.assertEqual([call[0] for call in boundary.images], ["C:/images/1.png"] * calls)
                self.assertEqual(result.results[0].ok, ok)
                if ok:
                    self.assertEqual(result.results[0].text, boundary.vision_text)

    def test_vision_cache_reuses_only_the_same_picture_in_the_same_group(self):
        index = RecentImages(clock=Clock(990))
        checksum = uuid4().hex
        scenes = (
            (ROOM, 1, checksum, "橘猫", 1, "橘猫"),
            (ROOM, 1, checksum, "新答案", 0, "橘猫"),
            ("998877@chatroom", 1, checksum, "白猫", 1, "白猫"),
            (ROOM, 2, uuid4().hex, "黑猫", 1, "黑猫"),
        )
        for room, number, digest, output, calls, expected in scenes:
            with self.subTest(room=room, number=number, expected=expected):
                image(index, room=room, message_id=number, md5=digest)
                runner, boundary = tools(index, magpie=FakeMagpie(vision=output))
                quote = {"ref_type": "3", "svrid": str(number), "image_md5": digest}
                answer = runner.run(question="这是啥", room=room, sender=SENDER, received_at=1000, quote=quote)
                self.assertEqual((answer.results[0].ok, answer.results[0].text), (True, expected))
                self.assertEqual(len(boundary.images), calls)


class VoiceProperties(unittest.TestCase):
    def assert_intact_after_silence(self, silence, body):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("需要 NumPy 核对语音采样")
        spoken = np.linspace(0.1, 0.3, body, dtype=np.float32)
        recording = np.concatenate((np.zeros(silence, dtype=np.float32), spoken))
        model = SimpleNamespace(sampling_rate=1000, predict=Mock(return_value=recording))
        with patch.dict(sys.modules, {"torch": SimpleNamespace(manual_seed=Mock())}):
            audio = voice_local._voice_samples(model, "星瞳", "好。")
        self.assertIsNotNone(audio)
        self.assertLessEqual(len(audio), 2500)
        np.testing.assert_array_equal(audio[-body:], spoken)
        model.predict.assert_called_once()

    def test_voice_duration_is_measured_after_leading_silence(self):
        for silence, body in ((1100, 1600), (2500, 1300)):
            with self.subTest(silence=silence, body=body):
                self.assert_intact_after_silence(silence, body)

    def test_longer_decode_window_keeps_the_entire_spoken_sentence(self):
        for silence, body in ((7900, 1400), (9700, 1700)):
            with self.subTest(silence=silence, body=body):
                self.assert_intact_after_silence(silence, body)

    def test_overlong_voice_retries_once_and_keeps_the_whole_valid_attempt(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("需要 NumPy 核对语音采样")
        too_long = np.full(3000, 0.2, dtype=np.float32)
        valid = np.full(2000, 0.3, dtype=np.float32)
        for second in (valid, too_long):
            with self.subTest(length=len(second)):
                model = SimpleNamespace(sampling_rate=1000, predict=Mock(side_effect=[too_long, second]))
                with patch.dict(sys.modules, {"torch": SimpleNamespace(manual_seed=Mock())}):
                    audio = voice_local._voice_samples(model, "星瞳", "好。")
                self.assertEqual(model.predict.call_count, 2)
                if len(second) > 2500:
                    self.assertIsNone(audio)
                else:
                    np.testing.assert_array_equal(audio, valid)

    def test_explicit_read_aloud_delivers_two_original_texts_over_the_old_length_limit(self):
        import test_mention_tools as fixtures

        requests = (
            "请把蓝色纸飞机放在二楼窗台上，绿色书包放在门边，橙色雨伞放在楼梯旁边，白色水杯也请摆回桌面。",
            "老师说展览下午三点开门。麻烦带上蓝色票根，从西门进，沿着黄色路标走到第二个大厅，再把这张纸递给入口左边穿灰色外套的工作人员。",
        )
        for text in requests:
            with self.subTest(length=len(text)):
                scene = fixtures.MentionChatToolTests()
                scene.setUp()
                self.addCleanup(scene.doCleanups)
                plugin, ctx = scene.build(f"[语音] {text}")
                ctx.capabilities |= {"voice.send"}
                ctx.reply_voice = Mock(return_value=True)
                source = fixtures.mention("念给我听：" + text)
                with patch("plugins.mention_chat.voice_reply.synthesize_voice", return_value=b"voice") as speak:
                    plugin.on_message(source, ctx)
                speak.assert_called_once_with(text)
                self.assertEqual(ctx.reply_voice.call_args.args[1], b"voice")
                self.assertEqual(ctx.reply_voice.call_args.kwargs["transcript"], text)

    def test_voice_with_no_valid_audio_falls_back_to_the_original_text(self):
        import test_mention_tools as fixtures
        from plugins.mention_chat.voice_reply import DEFAULT_VOICE

        scene = fixtures.MentionChatToolTests()
        scene.setUp()
        self.addCleanup(scene.doCleanups)
        text = "把纸飞机放回纸盒"
        plugin, ctx = scene.build(f"[语音] {text}")
        ctx.capabilities |= {"voice.send"}
        ctx.reply_voice = Mock(return_value=True)
        plugin.voice_reply._voices = (DEFAULT_VOICE,)
        local = plugin.voice_reply._local = Mock()
        local.synthesize.return_value = None
        plugin.on_message(fixtures.mention("念给我听：" + text), ctx)
        local.synthesize.assert_called_once_with(DEFAULT_VOICE, text)
        ctx.reply_voice.assert_not_called()
        self.assertEqual(ctx.sent, [("reply_at", text)])
