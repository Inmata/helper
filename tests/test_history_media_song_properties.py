"""从群消息入口到实际语音条的点歌属性。"""
import json
import sys
import unittest
import wave
from unittest.mock import Mock, patch

import test_song_request as song_tests
from wxbot_framework.integrations.voice_encode import TENCENT_HEADER, prepare_voice


class SongProperties(unittest.TestCase):
    def setUp(self):
        self.scene = song_tests.SongTests()
        self.addCleanup(self.scene.doCleanups)
        self.scene.setUp()
        self.scene.set_route([0.99, 0.01, 0.01])
        self.scene.ctx._llm = Mock(complete_text=self.scene.writer)
        self.scene.ctx._llm.complete_json.side_effect = TimeoutError

    def catalog(self, entries):
        rows = []
        for index, (title, artist, aliases, vocals_ms, mix_ms) in enumerate(entries):
            names = []
            for variant, millis in enumerate((vocals_ms, mix_ms)):
                name = f"{index}-{variant}.wav"
                with wave.open(str(self.scene.root / name), "wb") as out:
                    out.setparams((2, 2, 44100, 0, "NONE", ""))
                    out.writeframes(bytes((1, 16 + index, 255, 15 + variant)) * (millis * 44100 // 1000))
                names.append(name)
            rows.append({"title": title, "artist": artist, "aliases": aliases,
                         "audio": names[1], "vocalAudio": names[0]})
        (self.scene.root / "曲库.json").write_text(json.dumps({"songs": rows}), encoding="utf-8")

    def submitted(self):
        tracks = []
        for room, clip in self.scene.backend.voices:
            self.assertEqual(room, song_tests.ROOM)
            self.assertTrue(clip.startswith(TENCENT_HEADER))
            tracks.append(prepare_voice(clip)[1])
        return tracks

    def transcripts(self):
        rows = self.scene.members.connection().execute(
            "SELECT output FROM reply_receipts WHERE kind='voice' AND status='submitted' ORDER BY id"
        )
        return [row[0] for row in rows]

    def test_two_different_requests_deliver_when_main_process_has_no_decoder(self):
        self.catalog((("雨爱", "杨丞琳", [], 400, 400), ("遇见", "孙燕姿", [], 760, 760)))
        responses = iter((
            {"歌名": "雨爱", "歌手": "", "版本": ""},
            {"歌名": "遇见", "歌手": "", "版本": ""},
        ))

        class Model:
            def complete_json(self, system, user, **options):
                return next(responses)

        self.scene.ctx._llm = Model()
        with patch.dict(sys.modules, {"miniaudio": None, "numpy": None}):
            self.scene.post("A姐，唱雨爱")
            self.scene.post("A姐，唱遇见")
        self.assertEqual(self.submitted(), [400, 760], self.scene.backend.texts)
        self.assertEqual(self.scene.backend.texts, [])
        names = [text.split("》")[0] for text in self.transcripts()]
        self.assertEqual(names, ["唱了杨丞琳的《雨爱", "唱了孙燕姿的《遇见"])

    def test_default_vocals_and_explicit_accompaniment_send_different_clips(self):
        self.catalog((("雨爱", "杨丞琳", [], 400, 620), ("遇见", "孙燕姿", [], 760, 980)))
        for text in ("@A姐 唱《雨爱》", "/点歌 伴奏 遇见"):
            self.scene.post(text)
        self.assertEqual(self.submitted(), [400, 980])
        self.assertEqual(self.transcripts(), ["唱了杨丞琳的《雨爱》（清唱）", "唱了孙燕姿的《遇见》（带伴奏）"])

    def test_alias_ambiguity_and_artist_select_distinct_audio_or_register_a_wish(self):
        self.catalog((("明天", "甲", ["Tomorrow!"], 400, 620), ("明天", "乙", ["Tomorrow!"], 760, 980)))
        self.scene.post("@A姐 唱Tomorrow!")
        self.assertTrue(self.scene.backend.texts)
        self.assertIn("甲的《明天》、乙的《明天》", self.scene.backend.texts[-1])
        self.assertEqual(self.submitted(), [])
        self.scene.post("@A姐 带伴奏唱一首乙的《明天》")
        self.scene.post("@A姐 唱一首丙的《明天》")
        self.assertEqual(self.submitted(), [980])
        self.assertEqual(self.transcripts(), ["唱了乙的《明天》（带伴奏）"])
        wishes = self.scene.members.connection().execute("SELECT title,artist FROM song_wishes").fetchall()
        self.assertEqual([tuple(row) for row in wishes], [("明天", "丙")])
