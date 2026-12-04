"""离线验证补话归属和文字交付使用的真实入口。"""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class ReplyDeliveryProperties(unittest.TestCase):
    def test_only_zero_delivered_segments_make_a_long_reply_retriable(self):
        import test_mention_chat as chat

        for failing_send, expected_completions in ((1, 2), (2, 1)):
            with self.subTest(failing_send=failing_send):
                fixture = chat.MentionDeliveryTests()
                fixture.setUp()
                try:
                    body = "这段安全的测试正文需要分条发送。" * 105
                    plugin, ctx = fixture.build(body)
                    ctx.expire_at_call = failing_send
                    message = chat.mention("请核对这些说明")
                    plugin.on_message(message, ctx)
                    before_retry = list(ctx.sent)
                    self.assertEqual(len(before_retry), failing_send - 1)
                    ctx.expire_at_call = None
                    plugin.on_message(message, ctx)
                    self.assertEqual(ctx.completions, expected_completions)
                    if failing_send == 2:
                        self.assertEqual(ctx.sent, before_retry)
                    else:
                        self.assertEqual("".join(text for _, text in ctx.sent), body)
                finally:
                    fixture.doCleanups()

    def test_connection_version_check_rejects_unlisted_or_changed_fingerprints(self):
        from native import run_selftest
        from support.recyclable_tempdir import RecyclableTemporaryDirectory

        scratch = Path(__file__).resolve().parent.parent / ".runtime/tests"
        scratch.mkdir(parents=True, exist_ok=True)
        with RecyclableTemporaryDirectory(dir=scratch) as location:
            root = Path(location)
            (root / "native").mkdir()
            entries = ((b"synthetic build A", "4.2.0.12"), (b"a" * (4 * 1024 * 1024) + b"tail", "4.2.0.13"))
            profiles = [{"wechat_version": version, "size": len(body),
                         "sha256": hashlib.sha256(body).hexdigest()} for body, version in entries]
            (root / "native/compatibility.json").write_text(json.dumps({"profiles": profiles}), encoding="utf-8")
            core = root / "synthetic-core"
            with patch.object(run_selftest, "ROOT", root):
                for body, version in entries:
                    with self.subTest(version=version):
                        core.write_bytes(body)
                        self.assertEqual(run_selftest.compatible_core_version(core), version)
                        core.write_bytes(body[:-1] + b"x")
                        self.assertIsNone(run_selftest.compatible_core_version(core))
                core.write_bytes(b"not a listed build")
                self.assertIsNone(run_selftest.compatible_core_version(core))

    def test_client_version_is_rechecked_when_same_size_contents_change(self):
        import sys
        import pefile
        from native.run_selftest import client_file_version

        contents = Path(sys.executable).read_bytes()
        with pefile.PE(data=contents) as executable:
            version = executable.VS_FIXEDFILEINFO[0]
            expected = version.FileVersionMS, version.FileVersionLS
        self.assertEqual(client_file_version(contents), expected)
        self.assertEqual(client_file_version(memoryview(contents).tobytes()), expected)
        with self.assertRaises(pefile.PEFormatError):
            client_file_version(b"\0\0" + contents[2:])

    def test_cold_ingress_blocks_real_search_execution_until_the_sender_is_released(self):
        import test_mention_chat as chat
        import test_mention_tools as tools
        from wxbot_framework.app.ingress import MessageIngress
        from wxbot_framework.plugin_engine.manager import PluginManager

        for question in ("请联网查一下展览是哪天开幕", "搜一下活动今天几点开始"):
            with self.subTest(question=question):
                fixture = chat.ColdReplyTests()
                fixture.setUp()
                tool_fixture = tools.MentionChatToolTests()
                tool_fixture.setUp()
                try:
                    tool_plugin, tool_ctx = tool_fixture.build("我查到了，结果在展览主页。", jev=tools.FakeJev(search=0.96))
                    manager = PluginManager(Path(__file__).resolve().parent.parent / "plugins", Mock(), None, (),
                                            member_store=fixture.members, room_state_store=fixture.ctx.room_state)
                    manager.records = {
                        "search": SimpleNamespace(instance=object(),
                                                  enqueue=lambda msg: tool_plugin.on_message(msg, tool_ctx)),
                        "cold": SimpleNamespace(instance=fixture.plugin,
                                                enqueue=lambda msg: fixture.plugin.on_message(msg, fixture.ctx)),
                    }
                    router = Mock()
                    router.submit.return_value = False
                    ingress = MessageIngress(SimpleNamespace(config={}, plugins=manager, members=fixture.members,
                                                             room_state=fixture.ctx.room_state, maintenance_router=router))
                    fixture.command("M1 30m")
                    fixture.ctx.sent.clear()
                    with patch("wxbot_framework.conversation.cold_state.time", side_effect=lambda: fixture.now):
                        ingress.submit(replace(chat.mention(question), sequence=10, session_id="test-session"))
                        self.assertEqual(tool_ctx.magpie.queries, [])
                        self.assertEqual(len(fixture.ctx.sent), 1)
                        self.assertEqual(fixture.ctx.sent[0][0], "reply_at")
                        router.submit.assert_not_called()
                        fixture.command("M1 0m")
                        ingress.submit(replace(chat.mention(question), sequence=11, session_id="test-session"))
                    self.assertEqual(len(tool_ctx.magpie.queries), 1)
                finally:
                    tool_fixture.doCleanups()
                    fixture.doCleanups()

    def test_catch_up_includes_selected_quote_once_and_keeps_other_context(self):
        from wxbot_framework.conversation.dialogue import Dialogue

        for kind, body, author in (("voice", "我刚试过，电机十分钟后重启", "群友甲"),
                                   ("forwarded", "明天进门前记得登记工牌", "群友乙")):
            with self.subTest(kind=kind):
                client = Mock(complete_text=Mock(return_value="简要总结"))
                quote = {"name": author, "text": body, "kind": kind, "context_id": "38"}
                rows = [{"received_at": "2026-10-23T09:30:00+00:00", "speaker_name": author,
                         "text": body, "context_message_id": "38", "context_kind": kind},
                        {"received_at": "2026-10-23T09:31:00+00:00", "speaker_name": "其他人",
                         "text": "另外说一件事，会议推迟五分钟", "context_message_id": "39"}]
                result = Dialogue(client).catch_up(rows, "刚才那条和后面说了什么？", quote=quote)
                self.assertEqual(result, "简要总结")
                prompt = client.complete_text.call_args.args[1]
                self.assertEqual(prompt.count(body), 1)
                self.assertIn(author, prompt)
                self.assertIn(rows[1]["text"], prompt)

    def test_followup_to_each_other_recipient_leaves_the_original_question_intact(self):
        import test_mention_chat as chat
        from wxbot_framework.conversation.turns import ConversationTurns

        cases = (("wxid_neighbor_one", "泡泡糖", "嵇康", "王阳明"),
                 ("wxid_neighbor_two", "小雨", "南馆", "东馆"))
        for recipient, label, aside, free_reply in cases:
            with self.subTest(recipient=recipient):
                fixture = chat.MentionDeliveryTests()
                fixture.setUp()
                try:
                    turns = fixture.members.turns = ConversationTurns()
                    plugin, ctx = fixture.build("我说的是你在群里讲的那段。")
                    ctx.jev = Mock()

                    def relation(state, questions, **options):
                        if "同一人刚对其他群友说" in state:
                            self.assertIn(label, state["同一人刚对其他群友说"])
                            return [float("我问机器人的是" in state["新的发言"])]
                        return [0.9 if "新的发言" in state else 0.01] * len(questions)

                    ctx.jev.noul.side_effect = relation
                    text = "刚才谁说过活动改期了？"
                    original = replace(chat.mention(text), dispatch_sequence=1)
                    turn = turns.open(original, text, 0)
                    addressed = replace(original, text=f"@{label} {aside}", data={"at_members": [recipient]},
                                        dispatch_sequence=2)
                    turns.observe(addressed)
                    self.assertFalse(plugin._advance_turn(turns, turn, ctx))
                    self.assertEqual(turn.question, text)
                    turns.observe(replace(original, text=free_reply, data={}, dispatch_sequence=3))
                    self.assertFalse(plugin._advance_turn(turns, turn, ctx))
                    self.assertEqual(turn.question, text)
                    positive = "我问机器人的是上周五那次"
                    turns.observe(replace(original, text=positive, data={}, dispatch_sequence=4))
                    self.assertTrue(plugin._advance_turn(turns, turn, ctx))
                    self.assertEqual(turn.question, text + "\n" + positive)
                    self.assertNotIn(aside, turn.question)
                finally:
                    fixture.doCleanups()
