import json
from pathlib import Path
import sys
import unittest
import wave
from unittest.mock import Mock, patch

from plugins.mention_chat import Plugin
from plugins.mention_chat.reply_actions import ReplyActions
from plugins.mention_chat.song_request import Songbook, follow_song
from support.recyclable_tempdir import RecyclableTemporaryDirectory
from wxbot_framework.conversation.members import MemberStore
from wxbot_framework.conversation.mention_tools import _within
from wxbot_framework.integrations.reply_budget import remaining
from wxbot_framework.integrations.voice_encode import TENCENT_HEADER, prepare_voice
from wxbot_framework.messaging.message import VoiceSubmission
from wxbot_framework.sdk import Message, PluginContext, ServiceFacade


ROOM = "12345678@chatroom"
OTHER = "87654321@chatroom"


class Recorder:
    session_id = "song-test"

    def __init__(self):
        self.voices = []
        self.texts = []
        self.voice_result = VoiceSubmission("song-voice")

    def send_voice(self, room, clip):
        self.voices.append((room, clip))
        return self.voice_result

    def send_text(self, room, text):
        self.texts.append(text)
        return True

    def stop(self):
        return {"dll_unloaded": True}


class SongTests(unittest.TestCase):
    def setUp(self):
        self.temp = RecyclableTemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        cfg = self.root / "members.json"
        cfg.write_text(json.dumps({"database_file": "test.db", "history_enabled": True,
                                   "owner_wxid": "wxid_admin", "groups": {ROOM: [], OTHER: []}}), "utf-8")
        self.members = MemberStore(cfg, "wxid_robot")
        self.members.initialize()
        self.addCleanup(self.members.close)
        self.backend = Recorder()
        self.service = ServiceFacade(text_delay={"enabled": False})
        self.service.bind(self.backend)
        self.addCleanup(self.service.close)
        self.ctx = PluginContext("mention_chat", {}, self.service, {"voice.send"}, member_store=self.members)
        self.writer = Mock(return_value="这是模型写的点歌回复。")
        self.ctx._llm = Mock(complete_text=self.writer)
        self.ctx._llm.complete_json.return_value = {}
        self.plugin = Plugin()
        self.plugin.members = self.members
        self.plugin.room_state = None
        self.plugin.actions = ReplyActions()
        self.plugin.songs = Songbook(self.root)
        self.sequence = 0
        for name, frames in [("确认稿.wav", 44100), ("人声.wav", 22050)]:
            with wave.open(str(self.root / name), "wb") as out:
                out.setparams((2, 2, 44100, 0, "NONE", ""))
                out.writeframes(b"\x01\x10\xff\x0f" * frames)
        self.write_songs(["雨爱"])

    def reply_facts(self):
        return json.loads(self.writer.call_args.args[1])["程序已确认的事实"]

    def write_songs(self, titles):
        rows = [{"title": title, "artist": "杨丞琳" if title == "雨爱" else "孙燕姿",
                 "audio": "确认稿.wav", "vocalAudio": "人声.wav"}
                for title in titles]
        (self.root / "曲库.json").write_text(json.dumps({"songs": rows}, ensure_ascii=False), "utf-8")

    def post(self, text, *, room=ROOM, sender="wxid_member", data=None):
        self.sequence += 1
        msg = Message(text, room, sender_id=sender, is_group=True, session_id=self.backend.session_id,
                      sequence=self.sequence, dispatch_sequence=self.sequence, dispatch_epoch="song",
                      data=data or {})
        self.members.record(msg)
        self.members.turns.observe(msg)
        self.plugin.on_message(msg, self.ctx)

    def set_route(self, scores):
        class Judge:
            def noul(inner, state, questions, **kw):
                if "当前艾特正文" in state:
                    return [0.01, 0.01, *scores]
                return [0.01] * len(questions)
        self.ctx._jev = Judge()

    def set_context_route(self, action, *, authorized=True):
        class Judge:
            def choices(inner, state, questions, **options):
                picks = {"next": action, "authority": "yes" if authorized else "no", "source": "present",
                         "ref": state.get("本轮明确引用") if state.get("正在引用的对象") else "none"}
                if "next" in questions:
                    self.assertIn(action, questions["next"][1])
                return {key: {choice: float(choice == picks.get(key, "other")) for choice in choices}
                        for key, (_, choices) in questions.items()}

        self.plugin.contextual_routing = True
        self.plugin.contextual_rooms = {ROOM}
        self.ctx._jev = Judge()

    def test_context_random_after_named_song_and_repeated_request(self):
        self.post("/点歌 雨爱")
        self.post("刚才那首听过了")
        self.set_context_route("ask_song")
        self.post("@A姐\u2005随便唱首", data={"at_members": ["wxid_robot"]})
        self.set_context_route("ask_song", authorized=False)
        self.post("@A姐\u2005随便唱首", data={"at_members": ["wxid_robot"]})
        self.set_context_route("song_any")
        self.post("@A姐\u2005随便唱一首", data={"at_members": ["wxid_robot"]})
        self.ctx._llm.complete_json.assert_not_called()
        self.ctx._llm.complete_json.return_value = {"任选": True, "清唱": False}
        self.post("A姐，挑一首带伴奏的唱给我听")
        self.assertEqual([prepare_voice(clip)[1] for _, clip in self.backend.voices], [500, 500, 500, 500, 1000])
        self.assertFalse(self.backend.texts)

    def test_context_catalog_query_does_not_require_playback_permission(self):
        self.post("刚才聊到音乐")
        self.set_context_route("song", authorized=False)
        self.post("@A姐 歌单")
        self.set_context_route("song_list", authorized=False)
        self.post("@A姐 会唱哪些歌？")
        self.assertEqual(len(self.backend.texts), 2)
        for reply in self.backend.texts:
            self.assertIn("《雨爱》", reply)
        self.assertFalse(self.backend.voices)
        self.ctx._llm.complete_json.assert_not_called()

    def test_context_unrecorded_title_registers_once_and_keeps_the_reply_budget(self):
        self.post("刚才聊到音乐")
        self.set_context_route("song")
        self.ctx._llm.complete_json.return_value = {"歌名": "爱错"}
        with patch("wxbot_framework.conversation.mention_tools._within", wraps=_within) as timed:
            self.post("@A姐 来一首爱错")
        self.assertEqual(self.reply_facts()["结果"], "本次已新增")
        self.assertGreater(timed.call_args.args[1], 8.65)
        self.post("@A姐 唱《爱错》")
        self.assertEqual(self.reply_facts()["结果"], "此前已登记")
        self.assertEqual([row[0] for row in self.members.connection().execute("SELECT title FROM song_wishes")],
                         ["爱错"])
        self.assertFalse(self.backend.voices)

    def test_context_verified_quote_supplies_a_song_but_not_permission(self):
        number = "7483257944120001225"
        self.post("我最近喜欢《雨爱》", sender="wxid_other", data={"native_message_id": number})
        data = {"at_members": ["wxid_robot"], "quote": {"fromusr": ROOM, "chatusr": "wxid_other",
                "ref_type": "1", "svrid": number, "text": "另一首歌"}}
        self.set_context_route("song", authorized=False)
        with patch.object(self.plugin, "_reply_turn", return_value=iter(())):
            self.post("@A姐 这首谁唱的", data=data)
        self.assertFalse(self.backend.voices)
        self.set_context_route("song")
        self.ctx._llm.complete_json.return_value = {"歌名": "雨爱"}
        self.post("@A姐 唱这首", data=data)
        self.assertEqual([prepare_voice(clip)[1] for _, clip in self.backend.voices], [500])
        self.assertEqual(json.loads(self.ctx._llm.complete_json.call_args.args[1])["引用"], "我最近喜欢《雨爱》")

    def test_context_song_request_does_not_borrow_unrelated_titles(self):
        self.post("我喜欢《雨爱》", sender="wxid_other")
        self.set_context_route("song")
        self.ctx._llm.complete_json.return_value = {"歌名": "雨爱"}
        self.post("@A姐 唱那首")
        self.assertFalse(self.backend.voices)
        self.assertTrue(self.backend.texts)
        self.post("@A姐 带伴奏唱雨爱")
        self.assertEqual([prepare_voice(clip)[1] for _, clip in self.backend.voices], [1000])

    def test_direct_random_and_named_deliver_native_voice_only(self):
        self.set_route([0.99, 0.99, 0.01])
        self.post("来首《雨爱》")
        self.post("A姐说她想听歌")
        self.post("A姐，唱首歌呗")
        self.set_route([0.99, 0.01, 0.01])
        self.post("@A姐 唱《雨爱》")
        self.assertEqual(len(self.backend.voices), 2)
        for room, clip in self.backend.voices:
            self.assertEqual(room, ROOM)
            self.assertTrue(clip.startswith(TENCENT_HEADER))
            self.assertEqual(prepare_voice(clip)[1], 500)
        self.assertEqual(self.backend.texts, [])
        receipts = self.members.connection().execute("SELECT kind,status FROM reply_receipts").fetchall()
        self.assertEqual([tuple(r) for r in receipts], [("voice", "submitted")] * 2)

    def test_plain_title_delivers_when_bot_cannot_load_the_audio_decoder(self):
        self.set_route([0.99, 0.01, 0.01])
        self.ctx._llm = Mock(complete_text=self.writer)
        self.ctx._llm.complete_json.side_effect = TimeoutError
        with (patch.dict(sys.modules, {"miniaudio": None, "numpy": None}),
              self.assertLogs(self.ctx.logger, "WARNING")):
            self.post("A姐，唱雨爱")
        self.ctx._llm.complete_json.assert_called_once()
        self.assertEqual(len(self.backend.voices), 1)
        self.assertEqual(prepare_voice(self.backend.voices[0][1])[1], 500)
        self.assertEqual(self.backend.texts, [])

    def test_current_catalog_aliases_ambiguity_and_explicit_artist(self):
        rows = [{"title": "明天", "artist": name, "aliases": ["Tomorrow!"],
                 "audio": "确认稿.wav", "vocalAudio": "人声.wav"} for name in ("甲", "乙")]
        (self.root / "曲库.json").write_text(json.dumps({"songs": rows}), "utf-8")
        self.set_route([0.99, 0.01, 0.01])
        self.ctx._llm = Mock(complete_text=self.writer)
        self.ctx._llm.complete_json.side_effect = TimeoutError
        with self.assertLogs(self.ctx.logger, "WARNING"):
            self.post("@A姐 唱Tomorrow!")
            self.assertIn("甲的《明天》、乙的《明天》", self.backend.texts[-1])
            self.post("@A姐 带伴奏唱一首乙的《明天》")
            self.post("@A姐 唱一首丙的《明天》")
        self.assertEqual([prepare_voice(v)[1] for _, v in self.backend.voices], [1000])
        row = self.members.connection().execute("SELECT title,artist FROM song_wishes").fetchone()
        self.assertEqual(tuple(row), ("明天", "丙"))

    def test_text_route_never_consults_catalog_even_for_an_exact_title(self):
        self.set_route([0.01, 0.01, 0.01])
        with (patch.object(self.plugin.songs, "catalog", side_effect=AssertionError("聊天进入了曲库")),
              patch.object(self.plugin, "_reply_turn", return_value=iter(())) as chat):
            self.post("@A姐 唱雨爱")
            chat.assert_called_once()
        self.assertFalse(self.backend.voices)

    def test_missing_duplicate_admin_and_fulfilled(self):
        self.set_route([0.99, 0.01, 0.01])
        self.post("A姐，唱《遇见》")
        self.assertEqual(self.reply_facts()["结果"], "本次已新增")
        self.post("A姐，唱孙燕姿的《遇见》", room=OTHER)
        self.assertEqual(self.reply_facts()["结果"], "此前已登记")
        self.assertEqual(self.backend.texts[:2], [self.writer.return_value] * 2)
        self.post("/想听清单")
        self.assertNotIn("遇见", self.backend.texts[-1])
        self.post("/想听清单", sender="wxid_admin")
        self.assertEqual(self.backend.texts[-1].count("《遇见》"), 1)
        self.write_songs(["雨爱", "遇见"])
        self.post("/想听清单", sender="wxid_admin")
        self.assertEqual(self.reply_facts(), {"待补录歌曲数": 0})
        self.assertEqual(self.backend.texts[-1], self.writer.return_value)
        self.post("A姐，唱孙燕姿的《遇见》")
        self.assertEqual(len(self.backend.voices), 1)

    def test_distinct_performers_and_versions_stay_pending(self):
        for artist, version in [("甲", "录音室版"), ("乙", ""), ("甲", "现场版")]:
            Songbook.register(self.ctx, "遇见", artist, version)
        self.assertEqual(Songbook.register(self.ctx, "遇见", "甲", "现场版"), "existing")
        self.post("/想听清单", sender="wxid_admin")
        self.assertEqual(self.backend.texts, [self.writer.return_value +
                                             "\n甲的《遇见》（录音室版）\n乙的《遇见》\n甲的《遇见》（现场版）"])
        (self.root / "曲库.json").write_text(json.dumps({"songs": [
            {"title": "遇见（现场版）", "artist": "甲", "audio": "确认稿.wav"}]}), "utf-8")
        self.post("/想听清单", sender="wxid_admin")
        self.assertEqual(self.backend.texts[-1], self.writer.return_value + "\n甲的《遇见》（录音室版）\n乙的《遇见》")

    def test_quoted_song_selection_and_playback_share_the_catalog_snapshot(self):
        self.set_route([0.99, 0.01, 0.01])
        class Model:
            def complete_json(inner, system, user, **options):
                self.assertGreater(remaining(60), 15)
                task = json.loads(user)
                self.assertEqual(task["引用"], "我最近喜欢《雨爱》")
                self.assertEqual(task["正式曲库"], [{"歌名": "雨爱", "别名": [], "歌手": "杨丞琳", "版本": ""}])
                self.write_songs(["遇见"])
                return {"歌名": "雨爱", "歌手": "", "版本": ""}
        self.ctx._llm = Model()
        with patch("plugins.mention_chat.song_request._within", wraps=_within) as timed:
            self.post("A姐，唱这首", data={"quote": {"fromusr": "wxid_other", "text": "我最近喜欢《雨爱》"}})
        self.assertEqual(timed.call_args.args[1], 20)
        self.assertEqual([prepare_voice(clip)[1] for _, clip in self.backend.voices], [500])
        self.assertEqual(self.backend.texts, [])

    def test_catalog_and_clip_failure_are_not_wishes(self):
        self.set_route([0.99, 0.01, 0.01])
        (self.root / "曲库.json").write_text("{}", "utf-8")
        self.post("A姐，唱《遇见》")
        self.assertEqual(self.reply_facts(), {"曲库可读": False})
        self.assertEqual(self.backend.texts[-1], self.writer.return_value)
        self.write_songs(["雨爱"])
        (self.root / "人声.wav").write_bytes(b"damaged")
        self.post("A姐，唱《雨爱》")
        self.assertEqual(self.reply_facts(), {"可播放片段": 0})
        self.assertEqual(self.backend.texts[-1], self.writer.return_value)
        self.assertEqual(self.members.connection().execute("SELECT count(*) FROM song_wishes").fetchone()[0], 0)

    def test_failed_registration_and_unconfirmed_voice(self):
        self.set_route([0.99, 0.01, 0.01])
        self.members.connection().execute("CREATE TRIGGER fail_wish BEFORE INSERT ON song_wishes BEGIN "
                                          "SELECT RAISE(FAIL,'write failed'); END")
        with self.assertLogs(self.ctx.logger, "ERROR"):
            self.post("A姐，唱《遇见》")
        self.assertEqual(self.reply_facts()["结果"], "本次未写入")
        self.assertEqual(self.backend.texts[-1], self.writer.return_value)
        self.backend.voice_result = False
        self.post("A姐，唱《雨爱》")
        self.assertEqual(len(self.backend.voices), 1)
        self.assertEqual(len(self.backend.texts), 1)
        self.assertEqual(self.members.connection().execute(
            "SELECT status FROM reply_receipts WHERE kind='voice'").fetchone()[0], "unconfirmed")

    def test_song_list_and_music_discussion(self):
        self.set_route([0.01, 0.01, 0.99])
        self.post("A姐，你能唱哪些歌？")
        self.assertIn("《雨爱》", self.backend.texts[-1])
        self.set_route([0.01, 0.01, 0.01])
        with patch.object(self.plugin, "_reply_turn", return_value=iter(())) as chat:
            self.post("A姐，雨爱是谁唱的？")
            chat.assert_called_once()
        self.assertFalse(self.backend.voices)

    def test_command_and_same_requester_switch_with_new_request_default(self):
        self.post("/点歌 雨爱")
        self.post("这首加上伴奏", sender="wxid_other")
        self.post("这首加上伴奏", room=OTHER)
        self.post("这首加上伴奏")
        self.post("换回清唱")
        self.post("/点歌 伴奏 雨爱")
        self.set_route([0.99, 0.01, 0.01])
        self.post("A姐，唱《雨爱》")
        self.post("A姐，唱《雨爱》的伴奏版")
        self.assertEqual([prepare_voice(clip)[1] for _, clip in self.backend.voices],
                         [500, 1000, 500, 1000, 500, 1000])
        self.assertFalse(self.backend.texts)

    def test_random_defaults_and_missing_vocal(self):
        rows = [{"title": "遇见", "artist": "孙燕姿", "audio": "确认稿.wav"},
                {"title": "雨爱", "artist": "杨丞琳", "audio": "确认稿.wav", "vocalAudio": "人声.wav"}]
        (self.root / "曲库.json").write_text(json.dumps({"songs": rows}), "utf-8")
        self.post("/点歌")
        self.post("/点歌 遇见")
        self.assertFalse(self.reply_facts()["清唱版本可用"])
        self.assertEqual(self.backend.texts[-1], self.writer.return_value + "\n/点歌 伴奏 遇见")
        self.post("/点歌 伴奏 遇见")
        self.assertEqual([prepare_voice(v)[1] for _, v in self.backend.voices], [500, 1000])
        self.assertEqual(self.members.connection().execute("SELECT count(*) FROM song_wishes").fetchone()[0], 0)

    def test_random_accompanied_request_when_router_initially_expects_a_title(self):
        self.set_route([0.99, 0.01, 0.01])
        class Model:
            def complete_json(inner, system, user, **options):
                self.assertIn("随便唱一首带伴奏的", json.loads(user)["当前点歌"])
                return {"歌名": "", "歌手": "", "版本": "", "清唱": False, "任选": True}
        self.ctx._llm = Model()
        self.post("A姐，别清唱，随便唱一首带伴奏的")
        self.assertEqual([prepare_voice(v)[1] for _, v in self.backend.voices], [1000])

    def test_quoted_voice_has_priority_over_recent_song(self):
        self.post("/点歌 雨爱")
        rows = [{"title": "遇见", "artist": "孙燕姿", "audio": "确认稿.wav", "vocalAudio": "人声.wav"}]
        (self.root / "曲库.json").write_text(json.dumps({"songs": rows}), "utf-8")
        with patch.object(self.members, "context_text", return_value="唱了孙燕姿的《遇见》（清唱）") as get_text:
            self.post("A姐，换成带伴奏的", data={"quote": {"ref_type": "34", "svrid": "123"}})
        get_text.assert_called_with(ROOM, "123")
        self.assertEqual([prepare_voice(v)[1] for _, v in self.backend.voices], [500, 1000])
        song = follow_song("换回清唱", "[语音] 唱了孙燕姿的《遇见》（现场版）（带伴奏）")
        self.assertEqual((song.title, song.version, song.a_cappella), ("遇见", "现场版", True))
