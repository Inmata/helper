"""Image-clarification regressions driven from application ingress, with local fake services."""
from dataclasses import replace
import json
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import patch

import test_image_subject_scope as fixtures
from wxbot_framework.messaging.text_receipts import RecentTextSubmissions
from wxbot_framework.sdk import Message

ROOM = fixtures.images.ROOM
QUESTION = "收到你的生图召唤啦～不过就丢个 `test` 过来，是想让我盲猜嘛？快说说具体想画啥内容呀！"
NUMBER = "6453484939250810025"
OLD_NUMBER = "7677323796839220000"
CONTINUATION = "测试随便画一个"


class ImageWaitingTests(unittest.TestCase):
    def setUp(self):
        self.harness = case = fixtures.ImageSubjectScope()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.f = case.f
        self.f.service.outbound = self.f.members.outbound
        self.receipts = RecentTextSubmissions()
        self.tickets = []
        self.sequence = 3500
        self.harness.spoken = QUESTION

        def send(room, body, *_):
            local = len(self.tickets) + 2000
            path = self.f.root / f"{local}-receipt.json"
            pending = self.receipts.add(room, body, [], monotonic(), {
                "success": True, "report_path": str(path), "report": {"local_id": local}
            }, watch_server=True, preserve_report=True)
            self.tickets.append((path, local, body, pending))
            return pending

        self.enterContext(patch.object(self.f.backend, "send_text", side_effect=send))
        original = self.f.ctx._llm.complete_text.side_effect

        def writer(system, text, **options):
            if text.lstrip().startswith("{"):
                return original(system, text, **options)
            return "这是关于新问题的文字回答。"

        self.f.ctx._llm.complete_text.side_effect = writer
        judge = self.f.ctx._jev.noul

        def decide(state, questions, **options):
            if "拟发送回复" in state and len(questions) == 2:
                return [1.0, 0.0]
            return judge(state, questions, **options)

        self.f.ctx._jev.noul = decide
        self.plan = self.enterContext(patch.object(self.f.ctx._llm, "complete_json", side_effect=self._prepare))
        self.preparations = 0

    def _prepare(self, system, text, **_):
        self.preparations += 1
        if self.preparations == 1:
            return {"澄清问题": "没有指定要画什么，问用户想画什么"}
        return {"绘图指令": "实际使用任务原话：" + json.loads(text)["任务"]["本次请求"]}

    def msg(self, text, *, number=None, quoted=False, sender=None):
        self.sequence += 1
        data = {"native_message_id": str(7483257944120000000 + self.sequence)}
        if text.startswith("@"):
            data["at_members"] = ["wxid_robot"]
        if quoted:
            body = next(item[2] for item in self.tickets if self.harness.spoken in item[2])
            data["quote"] = {"svrid": number or NUMBER, "ref_type": "1", "fromusr": ROOM,
                             "chatusr": "wxid_robot", "text": body}
        return Message(text, ROOM, sender_id=sender or self.harness.author, is_group=True,
                       session_id=self.f.backend.session_id, sequence=self.sequence, data=data)

    def submit(self, msg):
        self.harness.ingress.submit(msg)
        self.f.wait_done()

    def ack(self, number=NUMBER, ticket=None):
        item = ticket or next(t for t in self.tickets if self.harness.spoken in t[2])
        path, local, _, _ = item
        path.with_name(path.name + ".server.json").write_text(
            json.dumps({"local_id": local, "server_id": number}), encoding="utf8")
        self.receipts.check_reports(force=True)

    def ask(self, *, ack=True, command="@a姐\u2005/生图 test", image_quote=False):
        msg = self.msg(command)
        if image_quote:
            msg = replace(msg, data={**msg.data, "quote": {"ref_type": "3", "svrid": "7500155465011111111"}})
        self.submit(msg)
        self.assertEqual([], self.harness.draws)
        self.assertTrue(any(self.harness.spoken in item[2] for item in self.tickets))
        if ack:
            self.ack()

    def test_exact_group_utterance_reuses_the_waiting_request_and_does_not_draw_twice(self):
        self.ask()
        self.harness.route = "image_delegate"
        msg = self.msg(CONTINUATION, quoted=True)
        self.submit(msg)
        self.submit(replace(msg, sequence=msg.sequence + 1))
        self.assertEqual(1, len(self.f.backend.images))
        self.assertIn("test", self.harness.draws[0][0])
        self.assertIn(CONTINUATION, str(self.plan.call_args))

    def test_older_identical_question_and_another_member_cannot_resume(self):
        self.ask()
        old = self.msg("上一个不同的请求")
        self.f.members.record(old)
        self.f.ctx.reply_at(old, QUESTION)
        self.ack(OLD_NUMBER, ticket=self.tickets[-1])
        self.assertEqual(self.f.members.context_text(ROOM, OLD_NUMBER), self.f.members.context_text(ROOM, NUMBER))
        self.harness.route = "image_delegate"
        self.submit(self.msg(CONTINUATION, quoted=True, number=OLD_NUMBER))
        self.submit(self.msg(CONTINUATION, quoted=True, sender="wxid_else"))
        self.assertEqual([], self.f.backend.images)
        self.submit(self.msg(CONTINUATION, quoted=True))
        self.assertEqual(1, len(self.f.backend.images))

    def delayed(self, *, revoke=None, confirm=True, other_number=NUMBER, replace_task=False):
        self.ask(ack=False)
        self.harness.route = "image_delegate"
        msg = self.msg(CONTINUATION, quoted=True)
        waiter = next(item[3] for item in self.tickets if self.harness.spoken in item[2])
        entered = Event()
        question, = [j.question for j in self.f.plugin.image_reply._jobs.values() if j.question]
        real_wait = question._number_ready.wait

        def on_wait(timeout):
            entered.set()
            return real_wait(timeout)

        with patch.object(question._number_ready, "wait", side_effect=on_wait):
            process = Thread(target=self.harness.ingress.submit, args=(msg,))
            process.start()
            try:
                self.assertTrue(entered.wait(3))
                if revoke:
                    target = {"reply": msg.data["native_message_id"], "question": NUMBER, "unrelated": OLD_NUMBER}[revoke]
                    self.harness.ingress.submit(replace(self.msg(f"<revokemsg><newmsgid>{target}</newmsgid></revokemsg>"),
                                                        type=10002))
                if replace_task:
                    self.harness.ingress.submit(self.msg("/生图 蓝色纸风筝"))
                if confirm:
                    self.ack(other_number)
                self.assertEqual(confirm, bool(waiter._server_id))
            finally:
                process.join(4)
            self.assertFalse(process.is_alive())
        self.f.wait_done()

    def test_number_arrives_after_the_reply_in_the_same_case(self):
        self.delayed(revoke="unrelated")
        self.assertEqual(1, len(self.f.backend.images))

    def test_late_confirmation_does_not_revive_a_withdrawn_message(self):
        self.delayed(revoke="reply")
        self.assertEqual([], self.f.backend.images)

    def test_late_number_cannot_replace_a_newer_task(self):
        self.delayed(replace_task=True)
        self.assertEqual(1, len(self.f.backend.images))
        self.assertIn("蓝色纸风筝", self.harness.draws[0][0])

    def test_withdrawn_question_cannot_be_recovered_by_late_number(self):
        self.delayed(revoke="question")
        self.assertEqual([], self.f.backend.images)

    def test_no_authoritative_number_does_not_guess_from_question_wording(self):
        self.delayed(confirm=False)
        self.assertEqual([], self.f.backend.images)
        self.ack()
        self.f.wait_done()
        self.assertEqual([], self.f.backend.images)

    def test_status_then_cancel_neither_creates_an_image(self):
        self.ask()
        self.harness.route = "image_status"
        self.submit(self.msg("刚才那张图进度怎样？", quoted=True))
        self.assertTrue(any("等待补充" in item[2] for item in self.tickets))
        self.harness.route = "image_cancel"
        self.submit(self.msg("先别画，刚才只是试试", quoted=True))
        self.assertTrue(any("取消" in item[2] for item in self.tickets))
        self.harness.route = "image_delegate"
        self.submit(self.msg(CONTINUATION, quoted=True))
        self.assertEqual([], self.f.backend.images)

    def test_cancel_and_new_draw_do_not_leak_the_old_prompt(self):
        self.ask()
        self.harness.route = "image_replace"
        request = "原来的鲸鱼取消，另外画一只蓝色纸风筝"
        self.submit(self.msg(request, quoted=True))
        self.assertEqual([(request, ())], self.harness.draws)

    def test_new_request_alone_cannot_discard_a_waiting_description(self):
        self.ask()
        self.harness.route = "image_new"
        self.submit(self.msg("@a姐\u2005再画只蓝猫"))
        self.assertEqual([], self.harness.draws)
        self.harness.route = "image_delegate"
        self.submit(self.msg(CONTINUATION, quoted=True))
        self.assertEqual(1, len(self.harness.draws))
        self.assertIn("test", self.harness.draws[0][0])

    def test_unquoted_clear_continuation_by_owner(self):
        self.ask()
        self.harness.route = "image_delegate"
        self.submit(self.msg("刚才那张生图，你自己定内容就行"))
        self.assertEqual(1, len(self.f.backend.images))

    def test_required_original_cannot_be_delegated(self):
        self.harness.spoken = "没找到你指定的原图，能引用那张照片吗？"
        self.ask(command="@a姐\u2005/生图 参考我上面发的原图改成水彩", image_quote=True)
        waiting, = self.f.plugin.image_reply._jobs.values()
        self.assertTrue(waiting.missing_reference)
        self.assertEqual(waiting.stage, "needs_input")

        def photo(label):
            path, details = self.f.reference_fixture(label, sender=self.harness.author)
            self.submit(replace(self.msg(""), type=3, data={**details, "dispatch_to_plugins": False}))
            return path, details["native_message_id"]

        photo("unrelated-recent")
        self.harness.route = "image_delegate"
        self.submit(self.msg("内容你随便定", quoted=True))
        self.assertFalse(self.harness.draws)
        self.assertFalse(self.f.backend.images)
        self.assertIs(next(iter(self.f.plugin.image_reply._jobs.values())), waiting)

        original, number = photo("actual-original")
        self.harness.route = "image_revise_sources"
        self.plan.side_effect = lambda *_args, **_kwargs: {"绘图指令": "照原图改成水彩"}
        def reply_with_photo(text):
            message = self.msg(text)
            return replace(message, data={**message.data, "quote": {
                "svrid": number, "ref_type": "3", "fromusr": ROOM, "chatusr": self.harness.author}})

        judge = self.f.ctx._jev.choices
        votes = {"quote_audience": "bot", "authority": "no"}
        def choices(state, questions, **options):
            result = judge(state, questions, **options)
            if self.harness.route == "image_revise_sources" and "next" in questions:
                self.assertIn("当前等待用户回答的生图任务", state)
                for key, answer in votes.items():
                    if key in questions:
                        result[key] = {name: float(name == answer) for name in questions[key][1]}
            return result
        with patch.object(self.f.ctx._jev, "choices", side_effect=choices):
            self.submit(reply_with_photo("就给你看看效果，不用继续画"))
            self.assertFalse(self.harness.draws)
            votes["authority"] = "yes"
            self.submit(reply_with_photo("原来那张，就用这个"))
        self.assertEqual(1, len(self.f.backend.images))
        (prompt, images), = self.harness.draws
        self.assertIn("参考我上面发的原图改成水彩", prompt)
        self.assertIn("原来那张，就用这个", prompt)
        self.assertEqual(images, (str(original),))

    def format_question(self, *, number=NUMBER):
        self.harness.spoken = "小狐狸第一次出门冒险，要图还是文字？"
        original = self.msg("@a姐\u2005生成小狐狸第一次出门冒险")
        self.f.members.record(original)
        self.f.plugin.image_reply.request(original, self.f.ctx, "小狐狸第一次出门冒险", mode="clarify")
        self.assertTrue(any(self.harness.spoken in item[2] for item in self.tickets))
        self.ack(number)
        self.preparations = 1

    def test_picture_selection_resumes_the_original_story(self):
        self.format_question()
        self.harness.route = "image_picture"
        self.submit(self.msg("就来一张插画", quoted=True))
        self.assertEqual(1, len(self.f.backend.images))
        self.assertIn("小狐狸第一次出门冒险", self.harness.draws[0][0])

    def test_text_selection_does_not_generate_a_picture(self):
        self.format_question()
        self.harness.route = "image_words"
        self.submit(self.msg("还是用几句话讲吧", quoted=True))
        self.assertEqual([], self.f.backend.images)
        self.assertTrue(any("这是关于新问题的文字回答" in item[2] for item in self.tickets))

    def test_no_number_is_not_authority_on_the_legacy_path(self):
        self.ask(ack=False)
        self.f.plugin.contextual_routing = False
        self.harness.route = "legacy"
        msg = self.msg(CONTINUATION, quoted=True)
        quote = {**msg.data["quote"], "svrid": ""}
        self.submit(replace(msg, data={**msg.data, "quote": quote}))
        self.assertEqual([], self.f.backend.images)


    def test_quotation_number_selects_between_two_different_waiting_questions(self):
        self.ask()
        self.format_question(number=OLD_NUMBER)
        self.harness.route = "image_words"
        self.submit(self.msg("文字就好", quoted=True, number=OLD_NUMBER))
        self.assertEqual([], self.f.backend.images)
        self.assertTrue(any("这是关于新问题的文字回答" in item[2] for item in self.tickets))
        self.harness.spoken = QUESTION
        self.harness.route = "image_delegate"
        self.submit(self.msg(CONTINUATION, quoted=True, number=NUMBER))
        self.assertEqual(1, len(self.f.backend.images))
        self.assertIn("test", self.harness.draws[0][0])

    def test_other_direct_text_question_is_not_interpreted_as_a_drawing_answer(self):
        self.ask()
        self.harness.route = "text"
        direct = self.msg("@a姐\u2005苏州博物馆在哪？")
        self.submit(direct)
        self.assertEqual([], self.f.backend.images)
        self.assertTrue(any("这是关于新问题的文字回答" in item[2] for item in self.tickets))
        self.harness.route = "image_delegate"
        self.submit(self.msg(CONTINUATION, quoted=True))
        self.assertEqual(1, len(self.f.backend.images))

