"""真实历史、工具选择、公开状态核对和发送登记的回归。"""
import json
import threading
import time
from support.observed_reply import observed_reply
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_image_generation as images_test
from test_magpie_tools import slow_mcp_server
from wxbot_framework.conversation.answer_material import MaterialIntent
from wxbot_framework.conversation.mention_tools import MentionTools, ToolResult, read_tool_options
from wxbot_framework.conversation.members import SnapshotExpired
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.conversation.turns import turn_key
from wxbot_framework.integrations.magpie_tools import MagpieTools
from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget, ReplyDraft, remaining
from wxbot_framework.integrations.wechat import NativeTextBackend
from wxbot_framework.messaging import text_receipts
from wxbot_framework.messaging.text_receipts import PendingText, RecentTextSubmissions, TextNotSubmitted
from wxbot_framework.sdk import Message, PluginContext, ServiceFacade


ROOM = images_test.ROOM


class ChatEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = images_test.ImageGenerationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.ctx = self.fixture.ctx
        self.plugin = self.fixture.plugin

    def _reply(self, message, question):
        for _ in self.plugin._reply_once(message, self.ctx, question, None):
            pass

    def test_short_disagreement_checks_updated_public_status_and_blocks_stale_draft(self):
        self.plugin.tools = read_tool_options({})
        self.fixture.message("听说某公开公司的 CEO 已经卸任？")
        observed_reply(self.fixture.members, ROOM, "没走，他还是 CEO。")
        message = self.fixture.message("走了好几天了")
        answers = ["他没走，仍然是 CEO。", "公司11月12日的公告确认他已卸任，财务主管暂代。"]

        class Judge:
            def choices(self, state, questions, **options):
                return {"scope": {"other": 1.0}, "history": {"none": 1}, "public": {"yes": 0.2}, "correction": {"yes": 0.9}}

            def noul(self, state, questions, **options):
                if "本轮公开资料" in state:
                    return [0.94 if "已卸任" in state["拟回答"] else 0.03]
                return [0.02] * len(questions)

        class Model:
            def complete_json(self, system, user, **options):
                payload = json.loads(user)
                if not payload["取材记录"]:
                    return images_test.lookup("search_public", query="公开公司 CEO 近日任免 公告")
                source = payload["取材记录"][0][0]["结果"]["资料"]["来源编号"]
                return {"依据": [source]}

            def complete_text(self, system, user, **options):
                return answers.pop(0)

        self.ctx._llm = Model()
        self.ctx._jev = Judge()
        with patch.object(MentionTools, "search", return_value=ToolResult("search", True,
                "公司官方新闻稿，2026-11-12，CEO已卸任，财务主管暂代。")) as search:
            self._reply(message, message.text)
        self.assertEqual(search.call_count, 1)
        self.assertEqual(answers, [])
        actual = "\n".join(text for _, text in self.fixture.backend.texts)
        self.assertIn("已卸任", actual)
        self.assertNotIn("他没走", actual)

    def test_disagreement_with_no_confirming_public_source_does_not_assert_a_status(self):
        class Model:
            def complete_json(self, system, user, **options):
                return {"依据": []}

        self.ctx._llm = Model()
        message = self.fixture.message("走了好几天了")
        with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(True, "按需")):
            self._reply(message, message.text)
        self.assertEqual(self.fixture.backend.texts, [])

    def test_slow_public_search_keeps_time_to_finish_the_original_reply(self):
        self.plugin.tools = read_tool_options({})
        message = self.fixture.message("公开公司的 CEO 已经卸任？")
        now = [0]
        budget = ReplyBudget(0, clock=lambda: now[0])

        class Model:
            def complete_json(self, system, user, **options):
                remaining(45, kind="llm")
                trace = json.loads(user)["取材记录"]
                if not trace:
                    now[0] = 18
                    return images_test.lookup("search_public", query="公开公司 CEO 卸任公告")
                source = trace[0][0]["结果"]["资料"]["来源编号"]
                return {"依据": [source]}

            def complete_text(self, system, user, **options):
                remaining(60, kind="llm")
                return "公告确认他已卸任。"

        class Judge:
            def noul(self, state, questions, **options):
                return [0.98 if "本轮公开资料" in state else 0.02] * len(questions)

        def search_response(request_id):
            now[0] += 120
            response = {"jsonrpc": "2.0", "id": request_id,
                        "result": {"content": [{"type": "text", "text": "公司公告确认 CEO 已卸任。"}]}}
            return [(f"data: {json.dumps(response)}\n\n", 1.1)]

        self.ctx._llm, self.ctx._jev = Model(), Judge()
        with slow_mcp_server(search_response) as base_url:
            self.ctx._magpie = MagpieTools({"base_url": base_url, "timeout_seconds": 1})
            token = CURRENT.set(budget)
            try:
                with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(True, "按需")):
                    self._reply(message, message.text)
            finally:
                CURRENT.reset(token)
        self.assertIn("已卸任", "\n".join(text for _, text in self.fixture.backend.texts))
        self.assertEqual(budget.clock(), 18)
        self.assertEqual(budget.calls["search"], 1)

    def test_stopping_the_plugin_interrupts_the_search_connection(self):
        stopped, finished = threading.Event(), threading.Event()

        def pending_search(request_id):
            stopped.set()
            return [(": keep-alive\n\n", 5)]

        class SearchClient(MagpieTools):
            def search(self, query, **options):
                try:
                    return super().search(query, **options)
                finally:
                    finished.set()

        with slow_mcp_server(pending_search) as base_url:
            client = SearchClient({"base_url": base_url})
            runner = MentionTools(router=None, magpie=lambda: client, images=None, image_supported=False,
                                  logger=self.ctx.logger, stopped=stopped)
            with self.assertRaises(SnapshotExpired):
                runner.search("查询")
            self.assertTrue(finished.wait(1), "插件停止后，搜索 HTTP 连接应随即结束")

    def test_nonempty_old_search_results_do_not_confirm_current_status(self):
        self.plugin.tools = read_tool_options({})
        message = self.fixture.message("那个人是不是已经换工作了？")

        class Model:
            def complete_json(self, system, user, **options):
                trace = json.loads(user)["取材记录"]
                if not trace:
                    return images_test.lookup("search_public", query="公众人物 新任职")
                return {"依据": [trace[0][0]["结果"]["资料"]["来源编号"]]}

            def complete_text(self, system, user, **options):
                return "他仍在原岗位。"

        class Judge:
            def noul(self, state, questions, **options):
                return [0.02] * len(questions)

        self.ctx._llm = Model()
        self.ctx._jev = Judge()
        with (patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(True, "按需")),
              patch.object(MentionTools, "search", return_value=ToolResult("search", True, "2021 年的旧任职简介"))):
            self._reply(message, message.text)
        self.assertEqual(self.fixture.backend.texts, [])

    def test_public_gaps_are_written_for_each_question_and_generic_reply_is_rejected(self):
        self.plugin.tools = read_tool_options({})
        answers = {"5080整机2799美元？": "这台5080的2799美元整机价，我没找到对应商家的报价。",
                   "展览本周五开门吗？": "这次展览周五开不开，现有公告没写。"}
        model = self.ctx._llm = Mock()
        def plan(system, user, **options):
            trace = json.loads(user)["取材记录"]
            if not trace:
                return images_test.lookup("search_public", query="公开公告")
            return {"依据": [trace[0][0]["结果"]["资料"]["来源编号"]]}
        model.complete_json.side_effect = plan
        seen = []
        def write(system, user, **options):
            if not user.startswith('{"群友原话"'):
                return "都已经确认了。"
            payload, _ = json.JSONDecoder().raw_decode(user)
            question = payload["群友原话"]
            seen.append(question)
            return "这个我还没查清。" if seen.count(question) == 1 else answers[question]
        model.complete_text.side_effect = write
        def judge(state, checks, **options):
            if "拟发送回复" in state:
                return [0.96 if state["拟发送回复"] in answers.values() else 0.02]
            return [0.02] * len(checks)
        self.ctx._jev.noul = judge
        with (patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(True, "按需")),
              patch.object(MentionTools, "search", return_value=ToolResult("search", True, "只找到去年的公告。"))):
            for question, expected in answers.items():
                self._reply(self.fixture.message(question), question)
                self.assertEqual(self.fixture.backend.texts[-1][1].split("\n")[-1], expected)
        self.assertEqual(len(self.fixture.backend.texts), 2)
        self.assertEqual(len(seen), 4)

    def test_pre_submission_busy_rechecks_guard_and_records_one_receipt(self):
        request = self.fixture.message("试试")
        guard = Mock(wraps=lambda: self.ctx.personality_guard(self.ctx.personality(request)))
        with patch.object(self.fixture.backend, "send_text", side_effect=[TextNotSubmitted(), True]) as send:
            self.assertTrue(self.ctx.reply(request, "答复", delivery_guard=guard))
            self.assertEqual(send.call_count, 2)
            self.assertEqual(guard.call_count, 2)
        rows = self.fixture.members.connection().execute("SELECT status,output FROM reply_receipts").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("submitted", "答复")])

    def test_late_echo_or_report_updates_the_original_receipt_only_once(self):
        reports = RecentTextSubmissions()
        request = self.fixture.message("这是什么浪？")
        def pending(room, text, members):
            return reports.add(room, text, members, time.monotonic(), {})
        with patch.object(self.fixture.backend, "send_at_text", side_effect=pending):
            result = self.ctx.reply_at(request, "两组浪向相交。")
        db = self.fixture.members.connection()
        def receipts():
            return [tuple(row) for row in db.execute("SELECT source_id,status,output FROM reply_receipts")]
        source = self.fixture.members.message_id(request)
        self.assertEqual(receipts(), [(source, "unconfirmed", "")])
        reports.echo(ROOM, result.content, ["wxid_other"])
        self.assertFalse(result.confirmed)
        reports.echo(ROOM, result.content, [request.sender_id])
        reports.echo(ROOM, result.content, [request.sender_id])
        self.assertEqual(receipts(), [(source, "unconfirmed", "")])
        self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE bot_generated=1").fetchone()[0], 0)
        path = self.fixture.root / "late.json"
        item = reports.add(ROOM, result.content, [request.sender_id], time.monotonic(), {"report_path": str(path)})
        reports.echo(ROOM, result.content, [request.sender_id])
        self.assertFalse(item.confirmed, "完全相同的两次提交不能靠回显分辨")
        report = {"completion_success": True, "target": ROOM, "text": result.content, "at_members": "wxid_other"}
        path.write_text(json.dumps(report), encoding="utf-8")
        item.check_report()
        self.assertFalse(item.confirmed)
        path.write_text(json.dumps({**report, "at_members": request.sender_id}), encoding="utf-8")
        item.check_report()
        self.assertTrue(item.confirmed)

    def test_recent_text_submissions_keep_ambiguous_echoes_and_individual_reports(self):
        for count, event in ((64, "echo"), (65, "echo"), (65, "reports"),
                             (65, "expired"), (65, "reconnect"), (65, "reset"), (65, "clear")):
            with self.subTest(count=count, event=event):
                self.check_text_submission_window(count, event)

    def check_text_submission_window(self, count, event):
        members = self.fixture.members
        root = Path(__file__).resolve().parents[1]
        backend = NativeTextBackend(root, {"wechat_pid": 1})
        import text_service as native

        bot, sender = members.account, "wxid_member"
        backend.raw.router.set_account(bot)
        backend.raw._owns_bridge = True
        facade = ServiceFacade(text_delay={"enabled": False})
        facade.bind(backend)
        ctx = PluginContext("回执", {}, facade, {"group.text.mention"}, member_store=members)
        paths = [self.fixture.root / f"{count}-{event}-{which}.json" for which in ("first", "last")]
        pending, ids, submissions = [], [], []
        now = [1000.0]
        body = f"同文 {count} {event}"

        def dispatch(mode, **options):
            self.assertEqual(mode, "--dispatch")
            submissions.append(options)
            index = len(submissions)
            if index in (1, count):
                now[0] += 15
                return {"success": False, "report_path": str(paths[0 if index == 1 else 1])}
            now[0] += 0.2
            return {"success": True}

        def receipts():
            return [tuple(row) for row in members.connection().execute(
                "SELECT source_id,status,output FROM reply_receipts WHERE source_id IN (?,?) ORDER BY id", ids)]

        def linked_replies():
            return [row[0] for row in members.connection().execute(
                "SELECT reply_to FROM messages WHERE reply_to IN (?,?) ORDER BY id", ids)]

        with patch.object(native, "time", SimpleNamespace(monotonic=lambda: now[0])), \
                patch.object(text_receipts, "monotonic", side_effect=lambda: now[0]), \
                patch.object(backend.raw, "_read_account", return_value=bot), \
                patch.object(backend.raw, "_run", side_effect=dispatch):
            for index in range(1, count + 1):
                message = Message("问题", ROOM, sender_id=sender, is_group=True,
                                  session_id=backend.session_id, sequence=index)
                self.assertTrue(members.record(message))
                endpoint = index in (1, count)
                output = ctx.reply_at(message, body if endpoint else f"填充{index}", display_name="甲")
                if endpoint:
                    self.assertIsInstance(output, PendingText)
                    pending.append(output)
                    ids.append(members.message_id(message))
                else:
                    self.assertIs(output, True)
            unconfirmed = [(source, "unconfirmed", "") for source in ids]
            self.assertEqual(receipts(), unconfirmed)
            if event == "expired":
                now[0] = 1121.0
            elif event == "reset":
                members.reset_context(ROOM)
            elif event == "clear":
                members.clear(ROOM)
            if event != "reports":
                wire_type = native.ReceivedTextMessageV2 if count == 64 else native.ReceivedMediaMessageV4
                echo = wire_type(type=1, sequence=900, sender=ROOM.encode(), receiver=bot.encode(),
                                 text=(bot + ":\n" + submissions[0]["text"]).encode(),
                                 mention_source=f"<atuserlist>{sender}</atuserlist>".encode())
                receiver = backend
                if event == "reconnect":
                    receiver = NativeTextBackend(root, {"wechat_pid": 1})
                    receiver.raw.router.set_account(bot)
                for _ in range(2):
                    mapped = receiver.raw._map_message(echo)
                    self.assertEqual(bool(mapped.get("bot_generated")), event != "reconnect")
                    members.record(Message.from_native(11046, mapped, receiver.session_id))
                expected = unconfirmed
                self.assertEqual(receipts(), expected)
                self.assertEqual(linked_replies(), [])
                self.assertEqual([item.confirmed for item in pending], [False, False])
            if event in ("expired", "reconnect"):
                return
            for index, path in enumerate(paths):
                path.write_text(json.dumps({"completion_success": True, "target": ROOM,
                                            "text": submissions[0]["text"], "at_members": sender}), encoding="utf-8")
                now[0] += 1.0
                backend.raw._after_poll()
                self.assertEqual([item.confirmed for item in pending], [True, index == 1])
                expected = [(source, "submitted", body) if i <= index and event not in ("reset", "clear") else unconfirmed[i]
                            for i, source in enumerate(ids)]
                self.assertEqual(receipts(), expected)
            self.assertEqual(linked_replies(), [])

    def test_manual_resend_skips_a_late_confirmed_part_and_respects_clear(self):
        waiter = ReplyWait(self.plugin._status)
        self.addCleanup(waiter.close)
        for clear in (False, True):
            request = self.fixture.message("讲一下交叉海")
            budget = waiter.accept(request, self.ctx, 90)
            original = waiter.jobs[id(budget)]
            reports = RecentTextSubmissions()
            with patch.object(self.fixture.backend, "send_at_text", side_effect=lambda room, text, members:
                              reports.add(room, text, members, time.monotonic(), {})):
                proof = self.ctx.reply_at(request, "第一段", delivery_guard=waiter._guard(original))
            waiter.keep_text(request, budget, 0, waiter._guard(original),
                             (("第一段", True), ("第二段", False)), proof)
            if clear:
                self.fixture.members.clear(ROOM)
            reports.echo(ROOM, proof.content, [request.sender_id])
            self.assertFalse(proof.confirmed)
            # 本次请求自己的报告确认提交，避免手动补发重复提交第一段。
            proof.confirm()
            resend = self.fixture.message("没收到，再发一次")
            before = list(self.fixture.backend.texts)
            self.assertTrue(waiter.resend(resend, self.ctx, resend.text))
            self.assertTrue(waiter.resend(resend, self.ctx, resend.text))
            self.assertEqual(self.fixture.backend.texts, before if clear else before + [(ROOM, "第二段")])
            if clear:
                row = self.fixture.members.connection().execute(
                    "SELECT status,output FROM reply_receipts ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(tuple(row), ("unconfirmed", ""))

    def test_late_receipt_order_preserves_each_segment_and_cleared_history(self):
        cases = (
            ("echo", "report", "clear", "resend"),
            ("report", "echo", "clear", "resend"),
            ("clear", "echo", "report", "resend"),
            ("clear", "report", "resend", "echo"),
            ("echo", "resend", "report"),
            ("report", "resend", "echo"),
        )
        for index, events in enumerate(cases):
            with self.subTest(events=events):
                waiter = ReplyWait(self.plugin._status)
                self.addCleanup(waiter.close)
                request = self.fixture.message(f"讲一下交叉海 {index}")
                budget = waiter.accept(request, self.ctx, 90)
                guard = waiter._guard(waiter.jobs[id(budget)])
                first, last = f"第 {index} 条回复的首段 🌊", f"第 {index} 条回复的尾段"
                reports = RecentTextSubmissions()
                path = self.fixture.root / f"receipt-{index}.json"
                before = len(self.fixture.backend.texts)

                def submit(room, text, members):
                    self.fixture.backend.texts.append((room, text))
                    return reports.add(room, text, members, time.monotonic(), {"report_path": str(path)})

                with patch.object(self.fixture.backend, "send_at_text", side_effect=submit):
                    pending = self.ctx.reply_at(request, first, delivery_guard=guard)
                wire = self.fixture.backend.texts[before][1]
                reports.echo(ROOM, wire, ["wxid_unrelated"])
                self.assertFalse(pending.confirmed)
                db = self.fixture.members.connection()
                row_id = db.execute("SELECT max(id) FROM reply_receipts").fetchone()[0]

                def receipt():
                    return tuple(db.execute(
                        "SELECT status,output FROM reply_receipts WHERE id=?", (row_id,)
                    ).fetchone())

                self.assertEqual(receipt(), ("unconfirmed", ""))
                waiter.keep_text(request, budget, 0, guard, ((first, True), (last, False)), pending)
                for event in events:
                    if event == "clear":
                        self.fixture.members.clear(ROOM)
                    elif event == "echo":
                        reports.echo(ROOM, wire, [request.sender_id])
                    elif event == "report":
                        path.write_text(json.dumps({"completion_success": True, "target": ROOM,
                                                    "text": wire, "at_members": request.sender_id}),
                                        encoding="utf-8")
                        pending.check_report()
                    else:
                        clear = "clear" in events
                        reported = events.index("report") < events.index("resend") and (not clear or events.index("report") < events.index("clear"))
                        self.assertEqual(receipt(), ("submitted", first) if reported else ("unconfirmed", ""))
                        resend = self.fixture.message("没收到，再发一次")
                        self.assertTrue(waiter.resend(resend, self.ctx, resend.text))
                        self.assertTrue(waiter.resend(resend, self.ctx, resend.text))
                # A request to check again is not proof that the first piece was never submitted.
                # A later positive receipt releases the untouched tail without a second request.
                if not clear:
                    waiter._resume(turn_key(request), waiter.saved_texts[turn_key(request)])
                expected = [(ROOM,wire)] if clear else [(ROOM,wire),(ROOM,last)]
                self.assertEqual(self.fixture.backend.texts[before:], expected)
                rows = db.execute("SELECT text FROM messages WHERE bot_generated=1 AND text IN (?, ?)",
                                  (first, last)).fetchall()
                self.assertEqual(rows, [])

    def test_public_reviewer_outage_does_not_create_a_claim_about_missing_sources(self):
        self.plugin.tools = read_tool_options({})
        model = self.ctx._llm = Mock()
        model.complete_text.return_value = "公告确认周五开门。"
        def plan(system, user, **options):
            trace = json.loads(user)["取材记录"]
            return ({"依据": [trace[0][0]["结果"]["资料"]["来源编号"]]} if trace
                    else images_test.lookup("search_public", query="开门公告"))
        model.complete_json.side_effect = plan
        def offline(state, checks, **options):
            if "本轮公开资料" in state:
                raise TimeoutError()
            return [0.01] * len(checks)
        self.ctx._jev.noul = offline
        with (patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(True, "按需")),
              patch.object(MentionTools, "search", return_value=ToolResult("search", True, "本周五开放")),
              patch.object(self.plugin._status, "compose", wraps=self.plugin._status.compose) as limit):
            request = self.fixture.message("本周五开吗？")
            self._reply(request, request.text)
            limit.assert_not_called()
        self.assertEqual(self.fixture.backend.texts, [])

    def test_chat_answer_can_search_older_firsthand_dialogue(self):
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("路线定了，走北门，西门取消", sender="wxid_qing")
        for index in range(14):
            self.fixture.message(f"午饭讨论 {index}", sender="wxid_other")
        message = self.fixture.message("阿青最后拍板的入口在哪？")

        class Model:
            def complete_json(self, system, user, **options):
                payload = json.loads(user)
                if "当前日期" in payload:
                    return {"需要群内资料": True, "来源": ["原话"], "人物": []}
                if not payload["取材记录"]:
                    return images_test.lookup("search_messages", keywords=["路线", "西门"], speaker="member")
                found = payload["取材记录"][0][0]["结果"]["消息"][0]
                return {"依据": [found["来源编号"]]}

            def complete_text(self, system, user, **options):
                return "阿青最后定的是北门。" if "走北门，西门取消" in user else "我没找到。"

        self.ctx._llm = Model()
        with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(False, "群内取材")):
            self._reply(message, message.text)
        self.assertIn("阿青最后定的是北门。", self.fixture.backend.texts[-1][1])

    def test_person_nickname_correction_uses_only_the_named_speakers_words_in_final_reply(self):
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("我周末常去看展。", sender="wxid_qing", data={"sender_wechat_name": "确实"})
        self.fixture.message("他喜欢去打猎。", sender="wxid_other")
        observed_reply(self.fixture.members, ROOM, "我没找到阿青的记录。")
        message = self.fixture.message("他的微信昵称叫确实，按他自己的聊天记录分析。")
        prompts = []

        class Model:
            def complete_json(self, system, user, **options):
                payload = json.loads(user)
                if "当前日期" in payload:
                    return {"需要群内资料": True, "来源": ["原话"], "人物": ["确实"]}
                assert "read_profile" not in {t["name"] for t in payload["可用工具"]}
                assert "打猎" not in user
                return {"完成": True} if payload["取材记录"] else images_test.lookup("search_messages")

            def complete_text(self, system, user, **options):
                prompts.append(user)
                return "阿青提过周末常去看展。"

        self.ctx._llm = Model()
        self.ctx._jev = Mock()
        self.ctx._jev.noul.side_effect = lambda state, questions, **kw: [0.02] * len(questions)
        with (patch("plugins.mention_chat.turn_intents", return_value={"correction"}),
              patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(False, "群内取材"))):
            self._reply(message, message.text)
        self.assertIn("阿青提过周末常去看展", self.fixture.backend.texts[-1][1])
        self.assertTrue(prompts)
        self.assertTrue(all("我周末常去看展" in p and "打猎" not in p and "没找到阿青" not in p for p in prompts))

    def test_writer_receives_no_lookup_tool_when_request_does_not_ask_for_history(self):
        self.fixture.message("后来确认改用紫色门票。")
        self.fixture.members.reset_context(ROOM)
        message = self.fixture.message("给明天值班的人留一句入场提醒")
        model = self.ctx._llm = Mock()
        model.complete_text.return_value = "明天值班记得提前到场。"
        with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(route="按需")):
            self._reply(message, message.text)
        system, prompt = model.complete_text.call_args.args
        self.assertNotIn("<查本群资料>", system)
        self.assertNotIn("紫色门票", prompt.split("【群友说话的样子】")[0])
        model.complete_json.assert_not_called()
        self.assertIn("提前到场", self.fixture.backend.texts[-1][1])

    def test_comment_on_a_quote_can_explicitly_request_older_room_discussions(self):
        self.fixture.message("当时南门在修，北门有雨棚。", sender="wxid_other")
        self.fixture.members.reset_context(ROOM)
        message = self.fixture.message("评价一下这个建议，顺便翻翻群里以前关于雨天集合的讨论。",
                                       data={"quote": {"ref_type": "1", "text": "我建议早点到。", "name": "阿青"}})
        judge = self.ctx._jev = Mock()
        judge.choices.return_value = {"scope": {"recent": 1}, "history": {"topic": 1},
                                      "public": {"yes": 0.9}, "correction": {"yes": 0}}
        judge.noul.side_effect = lambda state, questions, **kw: [0.01] * len(questions)

        class Model:
            def complete_json(model, system, user, **options):
                task = json.loads(user)
                if "当前日期" in task:
                    return {"需要群内资料": False, "人物": ["引用作者"], "来源": ["原话", "档案"], "答复方式":"人物详析"}
                names = {t["name"] for t in task["可用工具"]}
                self.assertNotIn("read_memory", names)
                self.assertNotIn("read_profile", names)
                return {**images_test.lookup("search_messages", keywords=["雨棚"]), "取完直接作答": True}

            def complete_text(model, system, user, **options):
                self.assertIn("当时南门在修，北门有雨棚", user)
                return "当时南门在修，大家提过北门有雨棚。<依据>E1</依据>"

        self.ctx._llm = Model()
        with patch("plugins.mention_chat.turn_intents", return_value=set()):
            self._reply(message, message.text)
        self.assertIn("北门有雨棚", self.fixture.backend.texts[-1][1])

    def test_mentioning_earlier_discussion_does_not_authorize_topic_lookup(self):
        self.fixture.message("最早那场的口令是山楂。")
        message = self.fixture.message("我们以前聊过口令，先评价刚才那句话就行。")
        model = self.ctx._llm = Mock()
        model.complete_text.return_value = "我觉得这句话还可以说清楚些。"
        judge = self.ctx._jev = Mock()
        judge.choices.return_value = {"scope": {"research": 1}, "history": {"none": 1},
                                      "public": {"yes": 0}, "correction": {"yes": 0}}
        judge.noul.side_effect = lambda state, questions, **kw: [0.01] * len(questions)
        with patch("plugins.mention_chat.gather_local_material", side_effect=AssertionError("没有历史查询委托")):
            self._reply(message, message.text)
        model.complete_json.assert_not_called()
        self.assertIn("说清楚", self.fixture.backend.texts[-1][1])

    def test_recent_comment_uses_speakers_and_never_opens_person_sources(self):
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("我觉得北门少走一段路。", sender="wxid_qing")
        self.fixture.message("西门下雨也有遮挡。", sender="wxid_other")
        msg = self.fixture.message("详细评价一下阿青刚才的理由")
        model = self.ctx._llm = Mock()
        model.complete_text.return_value = "阿青看重少走路，另一位考虑的是下雨。"
        judge = self.ctx._jev = Mock()
        judge.choices.return_value = {"history":{"none":1}, "scope": {"recent": 0.96, "profile": 0.04},
                                      "public": {"yes": 0}, "correction": {"yes": 0}}
        judge.noul.side_effect = lambda state, questions, **kw: [0.01] * len(questions)
        budget = ReplyBudget(time.monotonic())
        token = CURRENT.set(budget)
        try:
            with (patch("plugins.mention_chat.resolve_request", side_effect=AssertionError("不需要查人")),
                  patch.object(self.ctx.knowledge, "conversation_people", side_effect=AssertionError("不翻七天旧话")),
                  patch("plugins.mention_chat.prefetch_mention_context", side_effect=AssertionError("不调档案"))):
                self._reply(msg, msg.text)
        finally:
            CURRENT.reset(token)
        state = judge.choices.call_args.args[0]
        self.assertEqual([(r["发言人"], r["内容"]) for r in state["提问前的群聊"]][:1],
                         [("阿青", "我觉得北门少走一段路。")])
        judge.choices.assert_called_once()
        model.complete_json.assert_not_called()
        self.assertFalse(budget.reading.sources)
        self.assertIsNone(budget.research_started)
        system, prompt = model.complete_text.call_args.args
        self.assertIn("西门下雨也有遮挡", prompt)
        self.assertNotIn("<查本群资料>", system)
        self.assertIn("少走路", self.fixture.backend.texts[-1][1])

    def test_duplicate_nickname_asks_for_an_original_instead_of_writing_an_analysis(self):
        for sender in ("wxid_one", "wxid_two"):
            self.fixture.message("私下说过的话", sender=sender, data={"sender_wechat_name": "同名者"})
        message = self.fixture.message("他的微信昵称叫同名者，根据聊天记录分析")
        self.ctx._llm = Mock()
        self.ctx._llm.complete_text.return_value = "同名者这边有两个账号，你直接 @ 我并引用他自己发过的一句话吧。"
        self.ctx._jev = Mock()
        self.ctx._jev.noul.return_value = [0.95, 0.02]
        self._reply(message, message.text)
        reply = self.fixture.backend.texts[-1][1]
        self.assertIn("引用", reply)
        self.assertNotIn("私下说过", reply)
        self.assertIn("多个不同身份", self.ctx._llm.complete_text.call_args.args[1])

    def test_named_local_search_with_search_verb_never_calls_public_search(self):
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("今天出门要带伞", sender="wxid_qing")
        self.plugin.tools = read_tool_options({})
        message = self.fixture.message("帮我搜一下阿青之前在群里说过的话")
        self.ctx._llm = Mock()
        self.ctx._llm.complete_text.return_value = "阿青说今天出门要带伞。"
        self.ctx._llm.complete_json.side_effect = [
            {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"]}, images_test.lookup("search_messages"), {"完成": True}]
        with patch.object(MentionTools, "search") as public:
            self._reply(message, message.text)
        public.assert_not_called()
        self.assertIn("带伞", self.fixture.backend.texts[-1][1])

    def test_unavailable_evidence_review_does_not_send_the_draft_or_a_raw_search_template(self):
        from wxbot_framework.integrations.jev import JevError
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("早上摔碎了一个杯子。", sender="wxid_qing")
        message = self.fixture.message("结合群聊分析一下阿青")
        self.ctx._llm = Mock()
        self.ctx._llm.complete_json.side_effect = [
            {"需要群内资料":True,"来源":["原话"],"人物":["阿青"]}, images_test.lookup("search_messages"), {"完成":True}]
        self.ctx._llm.complete_text.return_value = "阿青做事总是很马虎。<依据>E1</依据>"
        self.ctx._jev = Mock()
        self.ctx._jev.noul.side_effect = JevError("复核连接中断")
        self._reply(message,message.text)
        texts = [v for _,v in self.fixture.backend.texts]
        self.assertEqual(texts, [])

    def test_rejected_local_reply_uses_status_compose_instead_of_fixed_template(self):
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("早上摔碎了一个杯子。", sender="wxid_qing")
        message = self.fixture.message("结合群聊分析一下阿青")
        self.ctx._llm = Mock()
        self.ctx._llm.complete_json.side_effect = [
            {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"]}, images_test.lookup("search_messages"), {"完成": True}]
        self.ctx._llm.complete_text.side_effect = [
            "阿青做事总是很马虎。<依据>E1</依据>",
            "阿青还是太马虎了。<依据>E1</依据>",
            "我翻了点阿青的聊天，不过单凭这几句还真不好下定论。",
        ]
        self.ctx._jev = Mock()
        self.ctx._jev.noul.side_effect = [[0.95], [0.95], [0.92, 0.02]]
        with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(False, "人物详析")):
            self._reply(message, message.text)
        texts = [v for _, v in self.fixture.backend.texts]
        self.assertEqual(len(texts), 1)
        self.assertIn("不好下定论", texts[0])
        self.assertNotIn("这次查到了群内资料，但没能核实出可以回答这个问题的结论", texts[0])

    def test_casual_rumor_question_routes_to_normal_chat_without_local_research(self):
        from types import SimpleNamespace
        from wxbot_framework.conversation.answer_material import material_needs
        snapshot = SimpleNamespace(speaker_name="测试群友", history=())
        judge = Mock()
        judge.choices.return_value = {
            "history": {"none": 1}, "scope": {"recent": 0.12, "profile": 0.01, "fact": 0.45, "research": 0.01, "other": 0.41},
            "public": {"yes": 0.05, "no": 0.95},
            "correction": {"yes": 0.01, "no": 0.99},
        }
        intent = material_needs(judge, "有人说他看见鬼了这是真的吗", snapshot, None, None)
        self.assertEqual(intent, MaterialIntent(route="按需"))

    def test_local_research_timeout_and_call_limit_notify_naturally_instead_of_silence(self):
        from wxbot_framework.integrations.reply_budget import ReplyCallLimit, ReplyExpired
        for exc, expected in ((ReplyCallLimit(), "模型调用预算不够用"), (ReplyExpired(), "时间预算到了")):
            with self.subTest(exc=type(exc).__name__):
                status = Mock()
                waiter = ReplyWait(status)
                self.addCleanup(waiter.close)
                message = self.fixture.message("帮我查一下群里之前定好的路线")
                budget = waiter.accept(message, self.ctx, 90)
                budget.local_research()

                def failing_turn():
                    raise exc
                    yield

                for _ in waiter.wrap(failing_turn(), budget):
                    pass
                status.submit.assert_called_once()
                facts = status.submit.call_args.args[2]
                self.assertIn(expected, facts["结果"])

    def test_slow_local_research_sends_natural_receipt_ack(self):
        import threading
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("今天走北门。", sender="wxid_qing")
        message = self.fixture.message("详细分析阿青这个人")
        ack_delivered = threading.Event()
        ack = "行，我翻一下以前咋说的。"
        answer = "翻了下没找到够下结论的记录。"
        model = self.ctx._llm = Mock()

        def slow_plan(system, user, **kw):
            if "当前日期" in json.loads(user):
                return {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"]}
            self.assertTrue(ack_delivered.wait(5), "取材完成前未收到受理话的发送回执")
            return {"完成": True}

        def fake_text(system, user, **kw):
            if "本群取材受理" in user:
                self.assertIn("程序已确认的事实", user)
                return ack
            return answer

        send_text = self.fixture.backend.send_text

        def capture_delivery(room, text):
            sent = send_text(room, text)
            if sent and ack in text:
                ack_delivered.set()
            return sent

        model.complete_json.side_effect = slow_plan
        model.complete_text.side_effect = fake_text
        self.ctx._jev = Mock()
        self.ctx._jev.noul.return_value = [0.95, 0.02]
        with (patch("plugins.mention_chat.RESEARCH_ACK_DELAY", 0),
              patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(False, "人物详析")),
              patch.object(self.fixture.backend, "send_text", side_effect=capture_delivery)):
            self._reply(message, message.text)
        self.assertTrue(ack_delivered.is_set())
        self.assertEqual([text.rsplit("\n", 1)[-1] for _, text in self.fixture.backend.texts], [ack, answer])

    def test_room_research_preserves_time_to_write_from_earlier_evidence(self):
        self.fixture.message("路线定了，走北门。", sender="wxid_other")
        for number in range(13):
            self.fixture.message(f"闲聊 {number}", sender="wxid_other")
        message = self.fixture.message("之前路线定在哪？")
        now = [0]
        budget = ReplyBudget(0, 90, clock=lambda: now[0])
        model = self.ctx._llm = Mock()

        def plan(system, user, **options):
            self.assertEqual(remaining(200, kind="llm"), 115)
            if "当前日期" in json.loads(user):
                return {"需要群内资料": True, "来源": ["原话"], "人物": []}
            if not json.loads(user)["取材记录"]:
                return images_test.lookup("search_messages", keywords=["路线"])
            now[0] = 115
            raise TimeoutError()

        def answer(system, user, **options):
            self.assertEqual(remaining(120, kind="llm"), 80)
            self.assertIn("走北门", user)
            return "走北门。"

        model.complete_json.side_effect = plan
        model.complete_text.side_effect = answer
        token = CURRENT.set(budget)
        try:
            with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(False, "群内取材")):
                self._reply(message, message.text)
        finally:
            CURRENT.reset(token)
        self.assertEqual(model.complete_text.call_count, 1)
        self.assertIn("走北门。", self.fixture.backend.texts[-1][1])

    def test_no_results_reports_the_actual_reason_the_planner_stopped(self):
        from wxbot_framework.integrations.llm import LLMConnectionError, LLMTimeoutError
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("今天走北门。", sender="wxid_qing")
        for failure, expected in ((LLMConnectionError(), "模型请求没连上"), (LLMTimeoutError(), "时间预算到了")):
            with self.subTest(failure=type(failure).__name__):
                message = self.fixture.message("详细分析阿青这个人")
                model = self.ctx._llm = Mock()
                model.complete_json.side_effect = [{"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"]}, failure]
                model.complete_text.return_value = "刚想翻记录查一下，结果计划那步卡住了，这会儿没法答你。"
                self.ctx._jev = Mock()
                self.ctx._jev.noul.return_value = [0.95, 0.02]
                with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(False, "人物详析")):
                    self._reply(message, message.text)
                self.assertIn("卡住了", self.fixture.backend.texts[-1][1])
                self.assertIn(expected, model.complete_text.call_args.args[1])

    def test_scope_selects_depth_for_writing_and_review_in_the_normal_reply_path(self):
        self.fixture.members.register("阿青", ROOM, "wxid_qing")
        self.fixture.message("我先听大家的意见，再定路线。", sender="wxid_qing")
        for question, form in (("详细分析阿青平时是怎样一个人", "人物详析"), ("查阿青上个月的原话，用一句话说出他的建议", "简答")):
            with self.subTest(form=form):
                msg = self.fixture.message(question)
                model = self.ctx._llm = Mock()
                model.complete_json.side_effect = [
                    {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"], "答复方式": form},
                    images_test.lookup("search_messages"), {"完成": True}]
                model.complete_text.return_value = "阿青提议先听大家的意见。<依据>E1</依据>"
                judge = self.ctx._jev = Mock()
                judge.noul.side_effect = lambda state, questions, **kw: [0.01] * len(questions)
                with patch("plugins.mention_chat.material_needs", return_value=MaterialIntent(False, "人物详析" if form == "人物详析" else "定向查找")):
                    self._reply(msg, question)
                writing = model.complete_text.call_args
                self.assertEqual(writing.kwargs.get("detail", False), form == "人物详析")
                self.assertEqual("这次要交付一篇" in writing.args[0], form == "人物详析")
                self.assertEqual(any("已剔除的待证说法" in call.args[0] for call in judge.noul.call_args_list), form == "人物详析")
                self.assertIn("先听大家的意见", self.fixture.backend.texts[-1][1])

    def test_quoted_image_reaches_text_without_a_material_round_or_reply_review(self):
        self.plugin.tools = read_tool_options({})
        self.fixture.poster_fixture()
        self.ctx._llm = Mock()
        self.ctx._llm.complete_json.side_effect = AssertionError("短句引用图不需要先取材")
        self.ctx._llm.complete_text.return_value = "这张确实更像头像。"

        class Judge:
            def noul(self, state, questions, **options):
                assert "拟发送的回答" not in state
                return [0.01] * len(questions)

        self.ctx._jev = Judge()
        message = self.fixture.message("不如这个", data={"quote": {"ref_type": "3", "svrid": "912"}})
        self._reply(message, message.text)
        self.assertEqual([call["name"] for call in self.fixture.server.calls], ["analyze_image"])
        model = self.ctx._llm
        model.complete_json.assert_not_called()
        model.complete_text.assert_called_once()
        self.assertIn("左侧旧职业为软件开发", model.complete_text.call_args.args[1])
        self.assertIn("这张确实更像头像。", self.fixture.backend.texts[-1][1])

    def test_deadline_draft_registers_actual_send_and_can_be_followed_up(self):
        request = self.fixture.message("哪条路线？")
        turns = self.fixture.members.turns
        turn = turns.open(request, request.text, 0)
        waiter = ReplyWait(self.plugin._status)
        self.addCleanup(waiter.close)
        budget = waiter.accept(request, self.ctx, 90)
        budget.ready = ReplyDraft(0, "走北门。", None, lambda part: turns.sent(turn, part, allow_closed=True))
        turns.close(turn)
        waiter.finish(budget, "超时")
        next_message = self.fixture.message("那几点集合？")
        self.assertEqual(turns.continuation(next_message).text, "走北门。")
        row = self.fixture.members.connection().execute(
            "SELECT source_id,status,output FROM reply_receipts").fetchone()
        self.assertEqual(tuple(row), (self.fixture.members.message_id(request), "submitted", "走北门。"))

    def test_clear_waits_until_submitted_text_is_registered(self):
        request = self.fixture.message("先答这个问题")
        members = self.fixture.members
        snapshot = members.conversation_snapshot(request)
        entered, release, clear_finished = (threading.Event() for _ in range(3))
        original = self.fixture.backend.send_text

        def send(room, part):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("测试没有放行发送")
            return original(room, part)

        def clear():
            members.clear(ROOM)
            clear_finished.set()

        with patch.object(self.fixture.backend, "send_text", side_effect=send):
            worker = threading.Thread(target=lambda: self.ctx.reply(request, "实际发出的旧答复",
                delivery_guard=lambda: self.ctx.response_guard(snapshot, self.ctx.personality(request))))
            worker.start()
            self.assertTrue(entered.wait(1))
            reset = threading.Thread(target=clear)
            reset.start()
            self.assertFalse(clear_finished.wait(0.05))
            release.set()
            worker.join(2)
            reset.join(2)
        self.assertTrue(clear_finished.is_set())
        self.assertNotIn("实际发出的旧答复", [row["text"] for row in members.recent_rows(ROOM, context=True, include_bot=True)])
        stored = members.connection().execute("SELECT status,output FROM reply_receipts").fetchone()
        self.assertEqual(tuple(stored), ("submitted", "实际发出的旧答复"))

    def test_unconfirmed_send_never_enters_the_transcript_as_own_words(self):
        request = self.fixture.message("能回吗？")
        with patch.object(self.fixture.backend, "send_text", return_value=False):
            self.assertFalse(self.ctx.reply(request, "这段并没有收到发送确认"))
        members = self.fixture.members
        row = members.connection().execute("SELECT status,output FROM reply_receipts").fetchone()
        self.assertEqual(tuple(row), ("unconfirmed", ""))
        self.assertFalse(any(row["bot_generated"] for row in members.recent_rows(ROOM, include_bot=True)))

    def test_deadline_does_not_resend_a_draft_after_unconfirmed_submission(self):
        request = self.fixture.message("先回答")
        waiter = ReplyWait(self.plugin._status)
        self.addCleanup(waiter.close)
        budget = waiter.accept(request, self.ctx, 90)
        budget.ready = ReplyDraft(0, "实际只提交一次的正文", None)
        with patch.object(self.fixture.backend, "send_at_text", return_value=False) as send:
            self.assertFalse(self.ctx.reply_at(request, budget.ready.text, delivery_guard=budget.delivery))
            waiter.finish(budget, "超时")
            self.assertEqual(send.call_count, 1)
        stored = self.fixture.members.connection().execute(
            "SELECT status FROM reply_receipts WHERE source_id=? AND status='unconfirmed'",
            (self.fixture.members.message_id(request),)).fetchall()
        self.assertEqual(len(stored), 1)

    def test_find_people_name_argument_and_second_person_merge(self):
        self.fixture.members.register("方脸", ROOM, "wxid_fang")
        self.fixture.members.register("阿青", ROOM, "wxid_member")
        self.fixture.message("我主张先验证接口", sender="wxid_member")
        self.fixture.message("我觉得先跑通流程", sender="wxid_fang")
        message = self.fixture.message("去历史记录查阿青和方脸的争论，详细分析")
        judge = self.ctx._jev = Mock()
        judge.choices.return_value = {"scope": {"research": 1}, "history": {"person": 1},
                                      "public": {"yes": 0}, "correction": {"yes": 0}}
        judge.noul.side_effect = lambda state, questions, **kw: [0.01] * len(questions)
        seen_targets = []

        class Model:
            def __init__(self):
                self.step = 0

            def complete_json(self, system, user, **options):
                task = json.loads(user)
                if "当前日期" in task:
                    return {"需要群内资料": True, "人物": ["我", "方脸"], "来源": ["原话"], "答复方式": "常规"}
                people = list(task["任务"]["已确认的人物"])
                seen_targets.append(people)
                self.step += 1
                if self.step == 1:
                    return {"计划": "先查方脸再查双方原话", "调用": [
                        {"名称": "find_people", "参数": {"name": "方脸"}},
                        {"名称": "search_messages", "参数": {"person": people[1], "limit": 5}},
                    ]}
                return {"状态": "完成", "依据": ["E1"]}

            def complete_text(self, system, user, **options):
                return "方脸主张先跑通流程。<依据>E1</依据>"

        self.ctx._llm = Model()
        with patch("plugins.mention_chat.turn_intents", return_value=set()):
            self._reply(message, message.text)
        self.assertEqual(len(seen_targets[0]), 2)
        self.assertIn("先跑通流程", self.fixture.backend.texts[-1][1])

    def test_local_research_raises_jev_call_limit_for_multi_batch_review(self):
        from wxbot_framework.integrations.reply_budget import ReplyCallLimit
        budget = ReplyBudget(time.monotonic())
        for _ in range(8):
            budget.remaining(2, kind="jev")
        with self.assertRaises(ReplyCallLimit):
            budget.remaining(2, kind="jev")
        budget.local_research()
        for _ in range(12):
            budget.remaining(2, kind="jev")
        with self.assertRaises(ReplyCallLimit):
            budget.remaining(2, kind="jev")

    def test_split_topic_and_person_history_probabilities_still_trigger_lookup(self):
        from types import SimpleNamespace
        from wxbot_framework.conversation.answer_material import material_needs
        snapshot = SimpleNamespace(speaker_name="测试群友", generation=1, history=())
        judge = Mock()
        judge.choices.return_value = {
            "scope": {"recent": 0.52, "profile": 0.0, "fact": 0.08, "research": 0.4, "other": 0.0},
            "history": {"topic": 0.44, "person": 0.4, "bot": 0.0, "material": 0.02, "none": 0.14},
            "public": {"yes": 0.0, "no": 1.0},
            "correction": {"yes": 0.0, "no": 1.0},
        }
        intent = material_needs(judge, "搜索今天相关的历史记录 点评我和方脸的争论", snapshot, None, None)
        self.assertEqual(intent.history, "topic")

    def test_supplied_fact_beats_mistaken_search_but_real_lookup_remains(self):
        from wxbot_framework.conversation.answer_material import material_needs

        judge = Mock()
        snapshot = SimpleNamespace(speaker_name="测试群友", generation=1, history=())
        base = {
            "scope": {"recent": 0.1, "profile": 0.0, "fact": 0.8, "research": 0.05, "other": 0.05},
            "history": {"topic": 0.9, "person": 0.0, "bot": 0.0, "material": 0.0, "none": 0.1},
            "public": {"yes": 0.9, "no": 0.1},
            "correction": {"yes": 0.1, "no": 0.9},
        }
        judge.choices.return_value = dict(base, available_source={"given": .95, "lookup": .04, "other": .01})
        intent = material_needs(judge, "我们改到东门集合。现在去哪个门？", snapshot, None, None)
        self.assertEqual(intent, MaterialIntent(route="按需", source_ready=True))
        judge.choices.return_value = dict(base, available_source={"given": .05, "lookup": .94, "other": .01})
        intent = material_needs(judge, "我记得是东门，再去群记录和官网核实。", snapshot, None, None)
        self.assertEqual((intent.history, intent.public), ("topic", True))

    def test_only_delivered_quote_from_current_generation_is_reused(self):
        from time import monotonic
        from wxbot_framework.conversation.answer_material import material_needs
        from wxbot_framework.conversation.turns import ConversationTurns

        turns = ConversationTurns()
        incoming = self.fixture.message("原文说什么？")
        turn = turns.open(incoming, "原文说什么？", 0)
        follow = lambda **changes: SimpleNamespace(
            **({"session_id": incoming.session_id, "chat_id": incoming.chat_id, "sender_id": incoming.sender_id,
                "received_at": monotonic() + 1} | changes))
        original = {"name": "测试群友", "text": "下次去东门", "kind": "", "context_id": ""}
        self.assertIsNone(turns.continuation(follow()))
        turns.sent(turn, "原文说去东门。")
        self.assertIsNone(turns.continuation(follow()).quote)
        turns.complete_quote(turn, original, 1)
        turns.close(turn)
        prior = turns.continuation(follow())
        self.assertEqual(prior.quote, original)
        self.assertIsNone(turns.continuation(follow(sender_id="其他成员")))
        self.assertIsNone(turns.continuation(follow(chat_id="其他群")))
        self.assertIsNone(turns.continuation(follow(session_id="新连接")))
        judge = Mock()
        judge.choices.return_value = {
            "scope": {"recent": 0.0, "profile": 0.0, "fact": 0.9, "research": 0.0, "other": 0.1},
            "history": {"topic": 0.9, "person": 0.0, "bot": 0.0, "material": 0.0, "none": 0.1},
            "public": {"yes": 0.0, "no": 1.0},
            "correction": {"yes": 0.0, "no": 1.0},
            "available_source": {"given": 0.03, "prior_quote": 0.94, "lookup": 0.02, "other": 0.01},
        }
        snap = SimpleNamespace(speaker_name="测试群友", generation=1, history=())
        ask = "上一轮引文的话，再读一次。"
        self.assertEqual(material_needs(judge, ask, snap, None, prior).previous_quote, original)
        self.assertIsNone(material_needs(judge, ask, snap, {"text": "新引用"}, prior).previous_quote)
        snap.generation += 1
        self.assertIsNone(material_needs(judge, ask, snap, None, prior).previous_quote)
        turns.clear(incoming.chat_id)
        self.assertIsNone(turns.continuation(follow()))

    def test_history_probability_splits_route_at_the_exact_decimal_threshold(self):
        from types import SimpleNamespace
        from wxbot_framework.conversation.answer_material import material_needs

        snapshot = SimpleNamespace(speaker_name="测试群友", generation=1, history=())
        judge = Mock()
        decisions = {"scope": {"research": 1.0}, "public": {"yes": 0.0}, "correction": {"yes": 0.0}}
        names = ("topic", "person", "bot")
        for total in (64, 65, 66):
            for topic in range(total + 1):
                for person in range(total - topic + 1):
                    bot = total - topic - person
                    with self.subTest(total=total, topic=topic, person=person, bot=bot):
                        scores = (topic, person, bot)
                        distribution = {name: score / 100 for name, score in zip(names, scores)}
                        judge.choices.return_value = {**decisions, "history": {
                            **distribution, "material": 0, "none": (100 - total) / 100,
                        }}
                        intent = material_needs(judge, "明确委托查群聊历史", snapshot, None, None)
                        winner = names[scores.index(max(scores))] if total >= 65 else ""
                        self.assertEqual((intent.history, intent.route),
                                         (winner, "群内取材" if winner else "按需"))

    def test_history_probability_preserves_fractional_scores_and_material_fallback(self):
        from types import SimpleNamespace
        from wxbot_framework.conversation.answer_material import material_needs

        snapshot = SimpleNamespace(speaker_name="测试群友", generation=1, history=())
        judge = Mock()
        for topic, person, bot, material, expected in (
            (0.05999999999999999, 0.59, 0, 0, ("", "按需")),
            (0.06000000000000001, 0.59, 0, 0, ("person", "群内取材")),
            (0.32499999999999996, 0.325, 0, 0, ("", "按需")),
            (0.325, 0.325, 0, 0, ("topic", "群内取材")),
            (0.01, 0.04, 0.06, 0.54, ("", "群内取材")),
            (0.01, 0.04, 0.06, 0.5399999999999999, ("", "按需")),
        ):
            with self.subTest(topic=topic, person=person, bot=bot, material=material):
                judge.choices.return_value = {
                    "scope": {"research": 1.0},
                    "history": {"topic": topic, "person": person, "bot": bot, "material": material,
                                "none": 1 - (topic + person + bot + material)},
                    "public": {"yes": 0.0}, "correction": {"yes": 0.0},
                }
                intent = material_needs(judge, "明确委托查群聊资料", snapshot, None, None)
                self.assertEqual((intent.history, intent.route), expected)
