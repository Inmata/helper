"""实际子进程、取材截止和发送确认的历史回归。"""
import json
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from queue import Queue
from unittest.mock import Mock, patch
from urllib.error import URLError


class ShortSynthesisQueue(Queue):
    def get(self, block=True, timeout=None):
        if timeout is not None:
            timeout = min(timeout, 0.35)
        return super().get(block, timeout)


class ResearchTimingProperties(unittest.TestCase):
    def test_cold_voice_start_does_not_consume_the_synthesis_response_window(self):
        from wxbot_framework.integrations import voice_local

        worker = r"""
import struct, sys, time
time.sleep(float(sys.argv[1]))
wire = sys.stdout.buffer
wire.write(b'READY\n')
wire.flush()
for request in sys.stdin.buffer:
    audio = request.rstrip(b'\r\n').split(b'\t', 1)[1]
    wire.write(struct.pack('<I', len(audio)) + audio)
    wire.flush()
"""
        for delay, text in ((0.65, "南门见。"), (0.85, "把纸飞机放回盒子。")):
            with self.subTest(delay=delay, spoken=text):
                launch = subprocess.Popen

                def spawn(*args, **options):
                    options.pop("cwd", None)
                    return launch([sys.executable, "-u", "-c", worker, str(delay)], **options)

                with (patch.object(voice_local.subprocess, "Popen", side_effect=spawn),
                      patch.object(voice_local, "Queue", ShortSynthesisQueue)):
                    local = voice_local.LocalVoice("星瞳")
                try:
                    try:
                        actual = local.synthesize("星瞳", text)
                    except TimeoutError as error:
                        self.fail(f"预热完成前耗尽合成等待时间：{error}")
                    self.assertEqual(actual, text.encode())
                    self.assertIsNone(local._process.poll())
                finally:
                    local.close()

    def test_text_receipt_records_the_actual_status_without_inventing_a_bot_reply(self):
        import test_image_generation as images

        scene = images.ImageGenerationTests()
        scene.setUp()
        self.addCleanup(scene.doCleanups)
        self.addCleanup(scene.tearDown)
        accepted = {False: [], True: []}

        for index, (at, confirmed) in enumerate(((True, False), (False, True), (True, True), (False, False))):
            with self.subTest(at=at, confirmed=confirmed):
                request = scene.message(f"问题 {index}")
                answer = f"正文 {index} 🌸"
                send = scene.ctx.reply_at if at else scene.ctx.reply
                backend = "send_at_text" if at else "send_text"
                with patch.object(scene.backend, backend, return_value=confirmed) as submit:
                    self.assertEqual(send(request, answer), confirmed)
                    submit.assert_called_once()
                    self.assertTrue(submit.call_args.args[1].endswith(answer))
                accepted[confirmed].append((scene.members.message_id(request), answer))

        db = scene.members.connection()
        actual = [row[0] for row in db.execute("SELECT text FROM messages WHERE bot_generated=1 ORDER BY id")]
        self.assertEqual(actual, [text for _, text in accepted[True]])
        has_receipts = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_receipts'"
        ).fetchone()
        self.assertIsNotNone(has_receipts, "发出的正文正确入历史，但发送动作没有可核对的持久回执")
        actual = [
            tuple(row) for row in db.execute("SELECT source_id, status, output FROM reply_receipts")
        ]
        expected = [(source, "submitted", text) for source, text in accepted[True]]
        expected.extend((source, "unconfirmed", "") for source, _ in accepted[False])
        self.assertCountEqual(actual, expected)

    def test_person_material_preserves_earlier_commands_from_the_named_room_and_sender(self):
        from support.recyclable_tempdir import RecyclableTemporaryDirectory
        from wxbot_framework.conversation.members import MemberStore
        from wxbot_framework.messaging.message import Message

        room, other_room = "12345678@chatroom", "87654321@chatroom"
        directory = RecyclableTemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = Path(directory.name) / "members.json"
        config.write_text(json.dumps({"database_file": "history.sqlite3", "history_enabled": True,
                                      "groups": {room: [], other_room: []}}), encoding="utf-8")
        members = MemberStore(config, "wxid_robot")
        members.initialize()
        self.addCleanup(members.close)
        target = "wxid_story"
        cases = (
            (room, target, "/生图 暖色小狗"),
            (room, "wxid_other", "/生图 别人在画猫"),
            (other_room, target, "/生图 另一个群画鹿"),
            (room, target, "提问时的截止"),
            (room, target, "/生图 截止后改机甲"),
        )
        for sequence, (chat, sender, text) in enumerate(cases, 1):
            event = Message(text, chat, sender_id=sender, sequence=sequence, is_group=True, session_id="test")
            members.record(event)
            if text == "提问时的截止":
                bound = members.message_id(event)
        sent = members.recent_rows(room, sender_id=target, before_id=bound, context=True, include_commands=True)
        self.assertEqual([row["text"] for row in sent], ["/生图 暖色小狗"])

    def test_http_timeout_and_immediate_refusal_remain_distinct_to_the_caller(self):
        from wxbot_framework.integrations.llm import LLMClient, LLMConnectionError

        client = LLMClient({"api_key": "fixture-key", "model": "fixture-model"})
        failures = ((TimeoutError(), "LLMTimeoutError"), (ConnectionRefusedError(), "LLMConnectionError"))
        for cause, expected in failures:
            with self.subTest(cause=type(cause).__name__):
                with patch("wxbot_framework.integrations.llm.urlopen", side_effect=URLError(cause)):
                    with self.assertRaises(LLMConnectionError) as raised:
                        client.complete_text("系统", "测试")
                self.assertEqual(type(raised.exception).__name__, expected)

    def test_image_acknowledgment_reports_only_the_actual_stage_and_delivers_the_picture(self):
        import test_image_generation as images

        stages = ((False, "已收到本次绘图要求"), (True, "生图服务已接单，正在生成"))
        for accepted, expected in stages:
            with self.subTest(accepted=accepted):
                scene = images.ImageGenerationTests()
                scene.setUp()
                entered, release_plan = threading.Event(), threading.Event()
                scene.server.release.clear()
                parse = scene.ctx._llm.complete_json

                def plan(*args, **options):
                    entered.set()
                    release_plan.wait(4)
                    return parse(*args, **options)

                try:
                    if accepted:
                        queue = scene.plugin._status.queue
                        handoff = queue.handoff
                        with patch.object(queue, "handoff") as defer:
                            scene.plugin.on_message(scene.message(), scene.ctx)
                            self.assertTrue(scene.server.waiting.wait(3))
                            if defer.called:
                                handoff(*defer.call_args.args)
                            scene.wait_for(lambda: not scene.plugin._status.busy())
                    else:
                        with patch.object(scene.ctx._llm, "complete_json", side_effect=plan):
                            scene.plugin.on_message(scene.message(), scene.ctx)
                            self.assertTrue(entered.wait(3))
                            self.assertFalse(scene.server.waiting.is_set())
                            scene.wait_for(lambda: not scene.plugin._status.busy())
                            release_plan.set()
                            self.assertTrue(scene.server.waiting.wait(3))
                    notes = [call["实际状态"] for call in scene.ctx._llm.calls]
                    feedback = list(scene.backend.texts)
                    scene.server.release.set()
                    scene.wait_done()
                    requests = [call for call in scene.server.calls if call["name"] == "generate_image"]
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(scene.backend.images, [(images.ROOM, images.PNG)])
                    self.assertEqual(notes, [{"生图受理": expected}], feedback)
                    self.assertEqual(len(feedback), 1)
                    self.assertIn(expected, feedback[0][1])
                finally:
                    release_plan.set()
                    scene.tearDown()
                    scene.doCleanups()

    def test_slow_public_search_preserves_time_and_returns_the_original_answer(self):
        import test_answer_material as fixture
        import test_image_generation as images
        from test_magpie_tools import slow_mcp_server
        from wxbot_framework.conversation.answer_material import MaterialIntent
        from wxbot_framework.conversation.mention_tools import read_tool_options
        from wxbot_framework.integrations.magpie_tools import MagpieTools
        from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget, remaining

        for elapsed in (110, 140):
            with self.subTest(elapsed=elapsed):
                scene = fixture.ChatEvidenceTests()
                scene.setUp()
                self.addCleanup(scene.doCleanups)
                scene.plugin.tools = read_tool_options({})
                message = scene.fixture.message("公开公司的 CEO 已经卸任？")
                now = [0]
                budget = ReplyBudget(0, clock=lambda: now[0])
                responses = []

                class Model:
                    def complete_json(self, system, user, **options):
                        remaining(45, kind="llm")
                        trace = json.loads(user)["取材记录"]
                        if not trace:
                            now[0] = 18
                            return images.lookup("search_public", query="公开公司 CEO 卸任公告")
                        source = trace[0][0]["结果"]["资料"]["来源编号"]
                        return {"依据": [source]}

                    def complete_text(self, system, user, **options):
                        allowance = remaining(60, kind="llm")
                        responses.append((allowance, user))
                        return "公告确认他已卸任。"

                class Judge:
                    def noul(self, state, questions, **options):
                        return [0.98 if "本轮公开资料" in state else 0.02] * len(questions)

                def search_response(request_id):
                    now[0] += elapsed
                    result = {"jsonrpc": "2.0", "id": request_id,
                              "result": {"content": [{"type": "text", "text": "公司公告确认 CEO 已卸任。"}]}}
                    return [(f"data: {json.dumps(result)}\n\n", 1.1)]

                scene.ctx._llm, scene.ctx._jev = Model(), Judge()
                with slow_mcp_server(search_response) as base_url:
                    scene.ctx._magpie = MagpieTools({"base_url": base_url, "timeout_seconds": 1})
                    token = CURRENT.set(budget)
                    try:
                        with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(True, "按需")):
                            scene._reply(message, message.text)
                    finally:
                        CURRENT.reset(token)
                delivered = "\n".join(text for _, text in scene.fixture.backend.texts)
                self.assertIn("已卸任", delivered)
                self.assertTrue(any("公司公告确认 CEO 已卸任" in prompt for _, prompt in responses))
                self.assertEqual(budget.clock(), 18)
                self.assertEqual(budget.calls["search"], 1)

    def test_deep_profile_requests_replace_the_shallow_draft_before_sending(self):
        import test_answer_material as fixture
        import test_image_generation as images
        from wxbot_framework.conversation.answer_material import MaterialIntent

        scene = fixture.ChatEvidenceTests()
        scene.setUp()
        self.addCleanup(scene.doCleanups)
        scene.fixture.members.register("阿青", images.ROOM, "wxid_qing")
        scene.fixture.message("我先听大家的意见，再定路线。", sender="wxid_qing")
        scene.fixture.message("如果多数人不方便，周末也可以先去试走。", sender="wxid_qing")
        question = "请详细分析阿青平时是怎样的一个人"
        message = scene.fixture.message(question)
        model = scene.ctx._llm = Mock()
        model.complete_json.side_effect = [
            {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"], "答复方式": "人物详析"},
            images.lookup("search_messages"), {"完成": True},
        ]
        short = "阿青会听大家的意见。"
        expanded = "定路线时，他先听完大家的意见，再作安排。"
        model.complete_text.side_effect = [
            short + "<依据>E1</依据>",
            expanded + "<依据>E1</依据>",
        ]

        def assess(state, questions, **options):
            depth_review = "已剔除的待证说法" in state
            reviewing_short_draft = short in json.dumps(state, ensure_ascii=False)
            return [0.98 if depth_review and reviewing_short_draft else 0.01] * len(questions)

        judge = scene.ctx._jev = Mock()
        judge.noul.side_effect = assess
        with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(False, "人物详析")):
            scene._reply(message, question)
        delivered = "\n".join(text for _, text in scene.fixture.backend.texts)
        self.assertIn(expanded, delivered)
        self.assertNotIn(short, delivered)
        self.assertEqual(model.complete_text.call_count, 2)
