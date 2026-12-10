"""Model prose and deterministic data through the actual point-song entry."""
import json
import socket
import unittest
from unittest.mock import patch

import test_song_request as existing_song
from plugins.mention_chat.song_request import Songbook, label


class VoiceSongTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("offline fixture")))
        self.scene = existing_song.SongTests()
        self.scene.setUp()
        self.addCleanup(self.scene.doCleanups)

    def test_empty_catalog_uses_current_personality_and_model_prose(self):
        scene = self.scene
        scene.write_songs([])
        sentences = ("歌架是空的，今天还没录进来。", "歌单空空如也，手头还真没一首能唱的。")
        prompts = []
        for name, sentence in zip(("熟人损友", "俏皮"), sentences):
            scene.members.set_personality(existing_song.ROOM, name)
            scene.writer.return_value = sentence
            scene.post("/点歌")
            prompts.append(scene.writer.call_args.args[0])
            self.assertEqual(scene.reply_facts(), {"曲库条目数": 0})
        self.assertEqual(scene.backend.texts, list(sentences))
        self.assertNotEqual(*prompts)
        self.assertEqual(scene.backend.voices, [])

    def test_copyable_accompaniment_command_is_the_same_under_two_models(self):
        scene = self.scene
        title = "遇见 Ⅱ！"
        rows = [{"title": title, "artist": "孙燕姿", "audio": "确认稿.wav"}]
        (scene.root / "曲库.json").write_text(json.dumps({"songs": rows}), "utf-8")
        command = "/点歌 伴奏 " + title
        for sentence in ("这首清唱还没录，想听伴奏就发下面这句。", "还没有纯人声那版，伴奏版的点法在下一行。"):
            scene.writer.return_value = sentence
            scene.post("/点歌 " + title)
            self.assertEqual(scene.backend.texts[-1], sentence + "\n" + command)
            self.assertEqual(scene.reply_facts()["歌曲"], label(title, "孙燕姿", ""))
            self.assertNotIn(command, scene.writer.call_args.args[1])
        self.assertEqual(scene.backend.voices, [])
        with patch("plugins.mention_chat.song_request.song_voice_clip", return_value=b"fake-audio"):
            scene.post(command)
        self.assertEqual(scene.backend.voices, [(existing_song.ROOM, b"fake-audio")])
        rows = scene.members.connection().execute(
            "SELECT output FROM reply_receipts WHERE kind='voice' AND status='submitted'").fetchall()
        self.assertEqual([row[0] for row in rows], ["唱了孙燕姿的《遇见 Ⅱ！》（带伴奏）"])

    def test_admin_list_is_paginated_using_actual_unchanged_entries(self):
        scene = self.scene
        wanted = []
        for index in range(20):
            title, artist, version = "「夜」" * 9 + str(index), "甲·乙", "Live!"
            self.assertEqual(Songbook.register(scene.ctx, title, artist, version), "added")
            wanted.append(label(title, artist, version))
        scene.writer.return_value = "这些是还没补进曲库的歌。"
        scene.post("/想听清单", sender="wxid_admin")
        self.assertGreater(len(scene.backend.texts), 1)
        actual = []
        for body in scene.backend.texts:
            prose, *data = body.splitlines()
            self.assertEqual(prose, scene.writer.return_value)
            self.assertLessEqual(len(body.encode("utf-8")), 920)
            actual.extend(data)
        self.assertEqual(actual, wanted)
        sent = len(scene.backend.texts)
        writes = scene.writer.call_count
        scene.post("/想听清单")
        self.assertEqual(scene.writer.call_count, writes, "management permission is unchanged")
        self.assertEqual(len(scene.backend.texts), sent + 1)
        self.assertFalse(any(entry in scene.backend.texts[-1] for entry in wanted))

    def test_writer_outage_does_not_substitute_a_canned_answer_or_start_playback(self):
        scene = self.scene
        scene.writer.side_effect = TimeoutError
        scene.write_songs([])
        scene.post("/点歌")
        scene.writer.assert_called_once()
        self.assertEqual(scene.backend.texts, [])
        self.assertEqual(scene.backend.voices, [])
        self.assertEqual(scene.members.connection().execute("SELECT count(*) FROM song_wishes").fetchone()[0], 0)
