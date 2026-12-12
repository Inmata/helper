"""A direct quote points at a group image, but never decides what action the user intended."""
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import patch

import test_image_subject_scope as fixtures
from wxbot_framework.recent_images import RECENT_IMAGES
from wxbot_framework.sdk import Message

ROOM = fixtures.images.ROOM
BOT = "wxid_robot"
A = "wxid_image_requester"
B = "wxid_image_poster"
BASE = "7483257944120070888"
OTHER = "7483257944120070999"
DIGEST = "a" * 32


class QuotedImageContracts(TestCase):
    def setUp(self):
        self.case = case = fixtures.ImageSubjectScope()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.f = case.f
        self.f.service.outbound = self.f.members.outbound
        self.sequence = 3300
        self.route, self.mandate, self.legacy_votes = "edit", True, False
        self.plan_calls = []
        self.quote_audience, self.picture_relation = "bot", "use"
        original_choice = self.f.ctx._jev.choices
        original_noul = self.f.ctx._jev.noul

        def choose(state, questions, **options):
            if "next" in questions:
                self.plan_calls.append(state)
                case.route = self.route
                answer = original_choice(state, questions, **options)
                if "quote_audience" in questions:
                    answer["quote_audience"] = {name: float(name == self.quote_audience)
                                                for name in questions["quote_audience"][1]}
                if "picture_relation" in questions:
                    answer["picture_relation"] = {name: float(name == self.picture_relation)
                                                  for name in questions["picture_relation"][1]}
                if not self.mandate and "authority" in answer:
                    answer["authority"] = {"yes": 0.01, "no": 0.99}
                return answer
            if any(k in questions for k in ("待修改底图", "任务范围", "小岚")):
                votes = {}
                for key, (_, candidates) in questions.items():
                    chosen = next((value for value in ("portrait", "quote", "direct", "E1", "independent")
                                   if value in candidates), next(iter(candidates)))
                    votes[key] = {name: float(name == chosen) for name in candidates}
                return votes
            return original_choice(state, questions, **options)

        def noul(state, questions, **options):
            if self.legacy_votes and "当前艾特正文" in state and len(questions) >= 5:
                return [0.99, 0.99] + [0.01] * (len(questions) - 2)
            if "拟发送的回答" in state:
                return [0.01] * len(questions)
            if "拟发送回复" in state and len(questions) == 2:
                return [0.99, 0.01]
            return original_noul(state, questions, **options)

        self.f.ctx._jev.choices, self.f.ctx._jev.noul = choose, noul

        def output(system, body, **options):
            try:
                data, _ = json.JSONDecoder().raw_decode(body)
            except ValueError:
                data = {}
            facts = data.get("实际状态") or data.get("程序已确认的事实")
            if facts:
                return "；".join(str(value) for value in facts.values())[:120]
            return "保留原人物时，可以先只调背景色。"

        self.enterContext(patch.object(self.f.ctx._llm, "complete_text", side_effect=output))
        def make_plan(system, body, **options):
            data = json.loads(body)
            request = data.get("任务", {})
            description = "；".join(filter(None, [request.get("本次请求", ""), *request.get("已收到的补充", [])]))
            return {"绘图指令": description or "按委托局部修改，保留原服饰。", "参考图": "I1"}

        self.enterContext(patch.object(self.f.ctx._llm, "complete_json", side_effect=make_plan))

    def sequence_next(self):
        self.sequence += 1
        return self.sequence

    def picture(self, number=BASE, *, sender=B, status="ready", digest=DIGEST, room=ROOM, publish=True):
        # Bytes are the suite's synthetic PNG; no files from any chat or archive.
        path = self.f.root / f"fixture-{number}-{sender}.png"
        path.write_bytes(fixtures.images.PNG)
        details = {"chat_id": room, "sender_id": sender, "native_message_id": number,
                   "image_status": status, "image_path": str(path) if status == "ready" else "",
                   "image_metadata": {"md5": digest}, "dispatch_to_plugins": False,
                   "sequence": self.sequence_next()}
        RECENT_IMAGES.note(details)
        if publish:
            self.case.ingress.submit(Message("", room, sender_id=sender, is_group=True, type=3,
                                             session_id=self.f.backend.session_id, sequence=details["sequence"], data=details))
        return path

    def ask(self, sentence, *, at=True, number=BASE, ref_type="3", at_sender=A, owner=B, quoted_room=ROOM,
            with_quote=True, digest=DIGEST, wait=True):
        sequence = self.sequence_next()
        data = {"native_message_id": str(7483257944120080000 + sequence),
                "at_members": [BOT] if at else [], "is_at_self": at}
        if with_quote:
            data["quote"] = {"svrid": number, "ref_type": ref_type, "fromusr": quoted_room,
                             "chatusr": owner, "image_md5": digest}
        request = Message(("@a姐 " if at else "") + sentence, ROOM, sender_id=at_sender, is_group=True,
                          session_id=self.f.backend.session_id, sequence=sequence, data=data)
        self.case.ingress.submit(request)
        if wait:
            self.f.wait_done()
        return request

    def assets(self):
        return [set(map(str, refs)) for _, refs in self.case.draws]

    def reply_text(self):
        return " ".join(text for _, text in self.f.backend.texts)

    def native_quote(self, words, *, owner=B, number=BASE, mentioned="", ref_type=3, quote_text=""):
        from xml.sax.saxutils import escape
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "native"), *sys.path]):
            from filehelper_service import ReceivedMediaMessageV5
            from text_service import NativeTextService
        service = NativeTextService(pid=123)
        service.router.set_account(BOT)
        payload = (f"{A}:\n<msg><appmsg><type>57</type><title>{escape(words)}</title>"
                   f"<refermsg><type>{ref_type}</type><svrid>{number}</svrid><fromusr>{ROOM}</fromusr>"
                   f"<chatusr>{owner}</chatusr><content>{escape(quote_text or f'<msg><img md5="{DIGEST}"/></msg>')}"
                   "</content></refermsg></appmsg></msg>").encode()
        seq = self.sequence_next()
        source = (f"<msgsource><atuserlist>{mentioned}</atuserlist></msgsource>".encode() if mentioned else b"")
        packet = ReceivedMediaMessageV5(type=49, sequence=seq, sender=ROOM.encode(), receiver=BOT.encode(),
                                        native_message_id=7483257944120080000 + seq,
                                        mention_source=source, payload_size=len(payload))
        packet.payload[:len(payload)] = payload
        request = Message.from_native(11046, service._map_message(packet), self.f.backend.session_id)
        self.case.ingress.submit(request)
        self.f.wait_done()
        return request

    def test_outer_wechat_quote_without_at_edits_the_exact_source_once(self):
        image = self.picture()
        self.picture(OTHER)
        portrait = self.f.portrait(self.f.knowledge.entity(ROOM, "于先泽", pinned=True))
        self.case.portrait_roles["于先泽"] = "portrait"
        req = self.native_quote("右边人脸也换成于先泽表情不变")
        self.case.ingress.submit(replace(req, sequence=req.sequence + 1))
        self.f.wait_done()
        self.assertEqual(len(self.plan_calls), 1)
        self.assertEqual([{str(image), str(portrait)}], self.assets())
        self.assertIn("表情不变", self.case.draws[0][0])
        self.assertEqual(len(self.f.backend.images), 1)

    def test_outer_wechat_quote_missing_file_is_judged_and_asks_for_original(self):
        self.picture(OTHER)  # identical digest: never silently use the nearby image
        self.native_quote("右边人脸也换成于先泽表情不变")
        self.assertEqual(len(self.plan_calls), 1)
        self.assertEqual([], self.assets())
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertRegex(self.reply_text(), r"原图|底图")
        self.assertNotRegex(self.reply_text(), r"没有.*工具")

    def test_a_material_resolver_cannot_substitute_a_missing_native_quote(self):
        other = self.picture(OTHER)
        # Even an otherwise complete plan must not backfill the missing native original.
        with patch("plugins.mention_chat.image_plan.resolve_materials",
                   return_value=((str(other),), (), "误选附近的图", "")):
            self.native_quote("把这张图的背景改成绿色")
        self.assertFalse(self.assets())
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertRegex(self.reply_text(), "原图|底图")

    def test_a_picture_quote_can_request_an_explanation_without_an_edit(self):
        self.route = "text"
        self.picture()
        self.ask("这张要怎么换脸？只教我步骤", at=False)
        self.assertEqual(len(self.plan_calls), 1)
        self.assertIn("可以先只调背景色", self.reply_text())
        self.assertFalse(self.assets())

    def test_even_a_quote_tagging_only_another_human_is_judged_not_executed(self):
        self.picture()
        self.native_quote("@小周 请把右边那个人换一下，改好发我", mentioned="wxid_other_recipient")
        self.assertEqual(len(self.plan_calls), 1)
        self.assertFalse(self.assets())
        self.assertFalse(self.f.backend.texts)

    def test_long_quote_is_judged_with_the_final_qualification_intact(self):
        self.picture()
        self.route = "text"
        ending = "不要动手，我想听原理。"
        self.ask("先说说照片的背景、构图和光线。" * 145 + ending, at=False)
        self.assertEqual(len(self.plan_calls), 1)
        self.assertIn(ending, self.plan_calls[0]["当前正文"])
        self.assertFalse(self.assets())
        self.assertTrue(self.f.backend.texts)

    def test_unknown_text_quote_still_decides_without_inventing_a_source(self):
        self.route = "text"
        self.native_quote("刚才那句话具体指什么？", ref_type=1)
        self.assertEqual(len(self.plan_calls), 1)
        self.assertFalse(self.assets())
        self.assertTrue(self.f.backend.texts)

    def test_human_conversation_quote_can_remain_silent_after_judgment(self):
        self.quote_audience = "ambient"
        self.native_quote("我下班就到，你们在哪儿等？", ref_type=1)
        self.assertEqual(len(self.plan_calls), 1)
        self.assertFalse(self.f.backend.texts)
        self.assertFalse(self.assets())

    def confirmed_bot_words(self):
        from time import monotonic
        from wxbot_framework.messaging.text_receipts import RecentTextSubmissions
        words = "这张图有两个相似的标志。"
        p = self.f.root / "test-send.json"
        receipts = RecentTextSubmissions()
        ticket = receipts.add(ROOM, words, [], monotonic(), {
            "success": True, "report_path": str(p), "report": {"local_id": 39421}
        }, watch_server=True, preserve_report=True)
        with patch.object(self.f.backend, "send_text", return_value=ticket):
            self.assertTrue(self.f.ctx.reply(self.f.message("这张图怎么样？", sender=A), words))
        p.with_name(p.name + ".server.json").write_text(json.dumps({"local_id": 39421, "server_id": BASE}))
        receipts.check_reports(force=True)
        self.assertEqual(self.f.members.context_text(ROOM, BASE), words)
        return words

    def test_outer_image_command_that_is_an_example_is_judged_not_executed(self):
        self.picture()
        self.quote_audience = "ambient"
        self.native_quote("/生图 把这张图右边的人换成小岚")
        self.assertEqual(len(self.plan_calls), 1)
        self.assertFalse(self.assets())
        self.assertFalse(self.f.backend.images)

    def test_outer_image_command_that_is_a_request_edits_the_exact_image(self):
        path = self.picture()
        self.native_quote("/生图 把这张图右上角的字去掉")
        self.assertEqual(len(self.plan_calls), 1)
        self.assertEqual(self.assets(), [{str(path)}])
        self.assertEqual(self.case.draws[0][0], "把这张图右上角的字去掉")

    def test_plural_at_can_assign_the_edit_to_the_other_member_not_the_bot(self):
        self.picture()
        self.quote_audience = "ambient"
        self.native_quote("@a姐 @小周 a姐你先看着就行，小周你来把这张图右边的人换掉。", mentioned=f"{BOT},wxid_zhou")
        self.assertEqual(len(self.plan_calls), 1)
        self.assertFalse(self.assets())

    def test_plural_at_can_assign_the_edit_to_the_bot_not_the_other_member(self):
        path = self.picture()
        self.native_quote("@a姐 @小周 小周你先看着，A姐帮我把右边的字擦掉。", mentioned=f"{BOT},wxid_zhou")
        self.assertEqual(len(self.plan_calls), 1)
        self.assertEqual(self.assets(), [{str(path)}])

    def confirmed_bot_photo(self, number=BASE):
        from wxbot_framework.messaging.message import IdentifiedSubmission
        path = self.picture(number, sender=BOT, publish=False)
        ledger = self.f.members.outbound
        ticket = ledger.prepare(ROOM, "image", "", 42)
        ledger.finish(ticket, IdentifiedSubmission("image", number))
        ledger.image_seen(ROOM, BOT, number, path, DIGEST)
        self.assertTrue(ledger.confirmed_image(ROOM, number, 42))
        return path

    def quote_while_replying(self, *, target=OTHER, replay=False):
        from threading import Event
        from wxbot_framework.conversation.reply_wait import ReplyWait
        from wxbot_framework.conversation.slow_replies import SlowReplies

        self.confirmed_bot_photo()
        self.confirmed_bot_photo(OTHER)
        self.route = "text"
        plugin = self.f.plugin
        plugin._wait = ReplyWait(plugin._status)
        self.addCleanup(plugin._wait.close)
        plugin._slow = SlowReplies(self.f.ctx.logger)
        self.addCleanup(plugin._slow.close)
        started, release = Event(), Event()
        writes = []

        def compose(system, body, **options):
            writes.append(body)
            started.set()
            self.assertTrue(release.wait(5))
            return "标志是蓝色的。" if len(writes) == 1 else "这个是个圆形图标。"

        question = "你这张图右边的标志是什么？"
        with patch.object(self.f.ctx._llm, "complete_text", side_effect=compose):
            try:
                first = self.ask(question, owner=BOT, at=False, wait=False)
                self.assertTrue(started.wait(3))
                if replay:
                    self.case.ingress.submit(replace(first, sequence=self.sequence_next()))
                else:
                    self.ask(question, owner=BOT, number=target, at=False, wait=False)
            finally:
                release.set()
            self.f.wait_done()
        self.assertFalse(self.assets())
        return (len(self.plan_calls), len(writes), len(self.f.backend.texts))

    def test_identical_questions_about_two_distinct_images_while_first_reply_is_busy(self):
        self.assertEqual(self.quote_while_replying(), (2, 2, 2))

    def test_separate_native_replies_to_the_same_photo_are_not_packet_replays(self):
        self.assertEqual(self.quote_while_replying(target=BASE), (2, 2, 2))

    def test_native_replay_while_first_reply_is_busy_gets_no_duplicate(self):
        self.assertEqual(self.quote_while_replying(replay=True), (1, 1, 1))

    def test_observed_missing_bot_photo_is_still_a_direct_address(self):
        self.confirmed_bot_photo().unlink()
        self.route, self.quote_audience = "silent", "ambient"
        self.native_quote("你这图右边那个是什么？", owner=BOT)
        self.assertTrue(self.plan_calls[0]["本轮明确叫机器人"])
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertFalse(self.assets())

    def test_quoted_bot_image_resend_gets_a_status_not_a_new_drawing(self):
        self.confirmed_bot_photo()
        self.native_quote("我没看到，再发一遍吧", owner=BOT)
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertFalse(self.f.backend.images)
        self.assertFalse(self.assets())

    def test_quoted_bot_text_resend_is_addressed_just_like_at(self):
        self.confirmed_bot_words()
        self.native_quote("再发一下", owner=BOT, ref_type=1)
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertFalse(self.assets())

    def test_plural_assignment_cannot_be_reversed_by_a_model_guess(self):
        self.picture()
        self.quote_audience = "bot"
        self.native_quote("@a姐 @小周 a姐你先看着就行，小周你来把这张图右边的人换掉。", mentioned=f"{BOT},wxid_zhou")
        self.assertEqual(len(self.plan_calls), 1)
        self.assertFalse(self.assets())
        self.assertFalse(self.f.backend.texts)

    def voice(self, token):
        from wxbot_framework.messaging.message import VoiceSubmission
        ledger = self.f.members.outbound
        ticket = ledger.prepare(ROOM, "voice", "我的想法是先从北边进", 42)
        ledger.finish(ticket, VoiceSubmission("12345678-abcd-4123-8abc-123456789abc"))
        self.route = "text"
        seq = self.sequence_next()
        data = {"native_message_id": str(7483257944120080000 + seq),
                "quote": {"svrid": BASE, "ref_type": "34", "fromusr": ROOM, "chatusr": BOT,
                          "voice_client_id": token}}
        self.case.ingress.submit(Message("刚才你说从哪进？", ROOM, sender_id=A, is_group=True,
                                         session_id=self.f.backend.session_id, sequence=seq, data=data))
        self.f.wait_done()

    def test_first_native_quote_of_bot_voice_passes_its_verified_transcript(self):
        self.voice("12345678-abcd-4123-8abc-123456789abc")
        self.assertEqual(self.f.members.context_text(ROOM, BASE), "我的想法是先从北边进")
        self.assertEqual(self.plan_calls[0]["正在引用的对象"]["原话"], "我的想法是先从北边进")
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertNotRegex(self.reply_text(), "重新发|重发")
        self.assertFalse(self.assets())

    def test_unmatched_voice_id_never_exposes_transcript_or_forces_a_response(self):
        self.quote_audience = "ambient"
        self.voice("22345678-abcd-4123-8abc-123456789abc")
        self.assertNotIn("北边", str(self.plan_calls))
        self.assertFalse(self.f.backend.texts)
        self.assertFalse(self.assets())

    def test_observed_image_authored_by_the_bot_requires_exactly_one_reply(self):
        self.confirmed_bot_photo()
        self.route, self.quote_audience = "silent", "ambient"
        self.native_quote("你这图右边那个是什么？", owner=BOT)
        self.assertEqual(len(self.plan_calls), 1)
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertFalse(self.assets())

    def test_change_style_on_a_verified_photo_keeps_it_as_a_reference_even_if_next_is_create(self):
        original = self.picture()
        self.picture(OTHER)
        self.route = "create"
        self.native_quote("照着这一张的构图做一张水彩版")
        self.assertEqual([{str(original)}], self.assets())

    def test_create_vote_is_not_permission_to_use_a_photo(self):
        self.picture()
        self.route, self.mandate = "create", False
        self.native_quote("如果拿它做水彩版会有什么效果？")
        self.assertFalse(self.assets())
        self.assertEqual(len(self.f.backend.texts), 1)

    def test_confirmed_bot_text_enters_the_normal_writer_as_her_own_words(self):
        words = self.confirmed_bot_words()
        self.route = "text"
        writer = self.f.ctx._llm.complete_text
        writer.reset_mock()
        self.native_quote("啥意思？", owner=BOT, ref_type=1, quote_text=words)
        self.assertEqual(len(self.f.backend.texts), 1)
        prompt = writer.call_args.args[1]
        self.assertIn('"机器人原话": [{', prompt)
        self.assertIn('"原话": "' + words + '"', prompt)
        self.assertIn('"本账号发言（手发或自动未确认）": []', prompt)

    def test_confirmed_same_account_hand_sent_text_remains_distinct_from_bot_text(self):
        body = "这句话是本账号手发的。"
        self.case.ingress.submit(Message(body, ROOM, sender_id=BOT, is_group=True, is_self=True,
                                         session_id=self.f.backend.session_id, sequence=self.sequence_next(),
                                         data={"native_message_id": BASE, "dispatch_to_plugins": False}))
        self.route, self.quote_audience = "silent", "ambient"
        self.native_quote("啥意思？", owner=BOT, ref_type=1, quote_text=body)
        self.assertFalse(self.plan_calls[0]["本轮明确叫机器人"])
        self.assertFalse(self.f.backend.texts)

    def test_same_account_hand_sent_image_does_not_prove_the_bot_is_addressed(self):
        self.picture(sender=BOT)
        self.route, self.quote_audience = "silent", "ambient"
        self.native_quote("你这图右边那个是什么？", owner=BOT)
        self.assertEqual(len(self.plan_calls), 1)
        self.assertFalse(self.f.backend.texts)
        self.assertFalse(self.assets())

    def test_confirmed_bot_quote_gets_one_reply_even_if_judged_silent(self):
        self.confirmed_bot_words()
        self.route = "silent"
        req = self.native_quote("你刚说的第二个标志指哪个？", owner=BOT, ref_type=1)
        self.case.ingress.submit(replace(req, sequence=req.sequence + 20))
        self.f.wait_done()
        self.assertEqual(len(self.plan_calls), 1)
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertFalse(self.assets())

    def test_confirmed_bot_quote_decision_outage_still_gets_one_text(self):
        self.confirmed_bot_words()
        with patch.object(self.f.ctx._jev, "choices", side_effect=RuntimeError("offline decision unavailable")):
            self.native_quote("你刚说的第二个标志指哪个？", owner=BOT, ref_type=1)
        self.assertEqual(len(self.f.backend.texts), 1)
        self.assertFalse(self.assets())

    def test_quoted_bot_but_at_other_human_never_sends_even_on_decision_outage(self):
        self.confirmed_bot_words()
        with patch.object(self.f.ctx._jev, "choices", side_effect=RuntimeError("offline decision unavailable")) as vote:
            self.native_quote("@小周 你看懂 A姐说的那个标志了吗", owner=BOT, ref_type=1, mentioned="wxid_zhou")
        self.assertTrue(vote.called)
        self.assertFalse(self.f.backend.texts)
        self.assertFalse(self.assets())

    def test_quoted_bot_can_still_be_told_not_to_answer(self):
        self.confirmed_bot_words()
        self.route = "silent"
        self.native_quote("不用回了", owner=BOT, ref_type=1)
        self.assertFalse(self.f.backend.texts)
        self.assertFalse(self.assets())

    def test_literal_quotation_is_not_a_wechat_reply(self):
        self.f.members.clear(ROOM)
        self.ask("引用：右边人脸也换成于先泽表情不变", with_quote=False, at=False)
        self.assertEqual([], self.plan_calls)
        self.assertFalse(self.assets())

    def test_another_members_exact_quoted_image_and_named_archive_face_are_the_two_inputs(self):
        original = self.picture()
        self.picture(OTHER)  # newer *different* message with same fingerprint
        face = self.f.portrait(self.f.knowledge.entity(ROOM, "小岚", pinned=True))

        request = self.ask("把原图左边的人换成小岚的脸，衣服别改")
        self.case.ingress.submit(replace(request, sequence=request.sequence + 1))
        self.f.wait_done()

        self.assertEqual([{str(original), str(face)}], self.assets())
        self.assertEqual(len(self.f.backend.images), 1)
        self.assertEqual(tuple(map(str, (original, face))), tuple(self.case.draws[0][1]))
        observed = repr(self.plan_calls)
        self.assertNotIn(repr(str(original))[1:-1], observed)
        self.assertNotIn(repr(str(face))[1:-1], observed)

    def test_direct_edit_does_not_require_any_ambient_text_or_an_old_image_job(self):
        self.f.members.clear(ROOM)
        original = self.picture()
        self.ask("能不能帮我把右上角的字擦掉？")
        self.assertEqual([{str(original)}], self.assets())

    def test_calling_the_known_nickname_without_an_at_is_still_a_direct_request(self):
        original = self.picture()
        self.ask("a姐，麻烦把引用这张图的右上角抹干净", at=False)
        self.assertEqual([{str(original)}], self.assets())

    def test_asking_how_to_edit_remains_a_text_answer_with_no_generation(self):
        self.route = "text"
        self.picture()
        self.ask("这张能不能改成黑白，你一般怎么做？")
        self.assertEqual([], self.assets())
        self.assertIn("可以先只调背景色", self.reply_text())

    def test_looking_at_the_image_does_not_grant_authority_to_act(self):
        self.mandate = False
        self.picture()
        self.ask("背景要是换成雾蓝可能更好，你觉得呢？")
        self.assertEqual([], self.assets())
        self.assertIn("可以先只调背景色", self.reply_text())

    def test_same_number_stated_as_other_groups_image_is_not_treated_as_our_image(self):
        self.picture()
        self.ask("把这张图的背景换成蓝色", quoted_room="different-room@chatroom")
        self.assertEqual([], self.assets())
        self.assertRegex(self.reply_text(), r"本群|引用|底图|原图")

    def test_wrong_number_does_not_fall_back_to_the_same_fingerprint(self):
        self.picture()
        self.ask("把这张图背景调亮", number=OTHER)
        self.assertEqual([], self.assets())
        self.assertRegex(self.reply_text(), r"引用.{0,15}(?:图|找不到)|原图|底图")
        self.assertNotRegex(self.reply_text(), r"不能修图|没有绘图工具")

    def test_the_plain_slash_command_keeps_using_the_same_exact_picture(self):
        original = self.picture()
        self.picture(OTHER)
        self.ask("/生图 把这张图背景调亮")
        self.assertEqual([{str(original)}], self.assets())

    def test_merged_forward_and_unaddressed_group_conversation_are_not_edit_requests(self):
        self.picture()
        self.ask("把里面那张改成冷色", ref_type="49")
        self.quote_audience = "ambient"  # The edit vote alone cannot turn a comment into a commission.
        self.ask("这张背景改白会更好", at=False, at_sender="wxid_ambient")
        self.assertEqual([], self.assets())

    def test_expired_picture_in_natural_conversation_is_not_replaced_with_a_newer_picture(self):
        with patch.object(self.f.members, "now", return_value=self.f.members.now() - timedelta(minutes=31)):
            self.picture()
        self.picture(OTHER)
        self.ask("把原来的图改成蓝色")
        self.assertEqual([], self.assets())
        self.assertRegex(self.reply_text(), r"原图|旧图|太久|过期|引用")

    def test_removed_file_does_not_make_the_bot_claim_it_cannot_edit_at_all(self):
        original = self.picture()
        original.unlink()
        self.ask("底色换成蓝色")
        self.assertEqual([], self.assets())
        self.assertRegex(self.reply_text(), r"文件|原图|底图|图片")
        self.assertNotRegex(self.reply_text(), r"不能修图|没有绘图工具")

    def test_a_legacy_suggestion_cannot_undo_a_current_no_mandate_vote(self):
        self.picture()
        self.route, self.mandate, self.legacy_votes = "legacy", False, True
        self.ask("只问原理：这张图一般怎么擦掉右上角文字，才能不伤背景？")
        self.assertEqual([], self.assets())
        self.assertIn("可以先只调背景色", self.reply_text())

    def test_the_currently_downloading_picture_is_taken_only_after_that_exact_file_lands(self):
        self.picture(status="pending", publish=False)
        self.picture(OTHER)
        self.ask("能帮我把这张图片的背景换成深蓝吗？", wait=False)
        self.assertFalse(self.assets())
        original = self.picture()
        self.f.wait_done()
        self.assertEqual([{str(original)}], self.assets())

    def test_the_requesters_own_quoted_image_works_with_an_unrelated_nearby_image(self):
        original = self.picture(sender=A)
        self.picture(OTHER)
        self.ask("把这张我发的图调暖色", owner=A)
        self.assertEqual([{str(original)}], self.assets())

    def test_long_native_quote_reaches_image_edit_with_the_original_and_named_portrait(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "native"), *sys.path]):
            from filehelper_service import ReceivedMediaMessageV5
            from text_service import NativeTextService

        original = self.picture(sender=A)
        self.picture(OTHER)
        portrait = self.f.portrait(self.f.knowledge.entity(ROOM, "小岚", aliases=["小蓝"], pinned=True))
        self.case.portrait_roles.update({"小蓝": "portrait", "小岚": "portrait"})
        service = NativeTextService(pid=123)
        service.router.set_account(BOT)
        payload = (
            f"{A}:\n<msg><appmsg><type>57</type><title>@a姐 把这张图的脸换成小蓝</title>"
            f"<refermsg><type>3</type><svrid>{BASE}</svrid><fromusr>{ROOM}</fromusr><chatusr>{A}</chatusr>"
            f'<content>&lt;msg&gt;&lt;img md5="{DIGEST}" description="{"x" * 9000}"/&gt;&lt;/msg&gt;</content>'
            "</refermsg></appmsg></msg>"
        ).encode()
        message = ReceivedMediaMessageV5(type=49, sequence=self.sequence_next(), sender=ROOM.encode(),
                                         receiver=BOT.encode(), native_message_id=7483257944120083321,
                                         mention_source=f"<msgsource><atuserlist>{BOT}</atuserlist></msgsource>".encode(),
                                         payload_size=len(payload))
        message.payload[:len(payload)] = payload
        data = service._map_message(message)
        self.assertIsNotNone(data)
        request = Message.from_native(11046, data, self.f.backend.session_id)
        self.case.ingress.submit(request)
        self.f.wait_done()
        self.assertTrue(self.f.members.message_id(request))
        self.assertEqual([{str(original), str(portrait)}], self.assets())
        self.assertEqual(1, len(self.f.backend.images))

    def test_a_new_generation_does_not_reuse_the_same_number_from_cleared_history(self):
        self.picture()
        self.f.members.clear(ROOM)
        self.picture(OTHER)
        self.ask("请改一下原图的背景")
        self.assertFalse(self.assets())
        self.assertRegex(self.reply_text(), r"原图|底图|引用")

    def test_matching_number_with_incorrect_supplier_does_not_use_the_other_file(self):
        self.picture()
        self.ask("把这张图裁方形", owner="wxid_unrelated")
        self.assertFalse(self.assets())
        self.assertRegex(self.reply_text(), r"原图|底图|引用")

    def test_missing_typed_source_does_not_choose_a_recent_group_picture_for_the_user(self):
        self.picture()
        self.ask("把刚才那张图换个浅色背景", with_quote=False)
        self.assertFalse(self.assets())
        self.assertRegex(self.reply_text(), r"哪张|引用|要改")

    def waiting_for_base(self):
        self.ask("/生图 参考上图画蓝色纸风筝，保留原构图", with_quote=False)
        self.assertFalse(self.assets())
        self.assertRegex(self.reply_text(), r"底图|原图|参考图|图片|那张图")

    def test_author_supplying_missing_source_updates_old_job_once(self):
        self.waiting_for_base()
        original = self.picture()
        self.route = "image_revise_sources"
        request = self.ask("原来那张，就用这个")
        self.case.ingress.submit(replace(request, sequence=request.sequence + 1))
        self.f.wait_done()
        self.assertEqual([{str(original)}], self.assets())
        self.assertIn("蓝色纸风筝", self.case.draws[0][0])

    def test_same_requester_may_edit_the_quoted_picture_as_a_separate_job(self):
        self.waiting_for_base()
        original = self.picture()
        self.ask("另外把这张改成黑白，刚才的任务先不管")
        self.assertEqual([{str(original)}], self.assets())
        self.assertIn("改成黑白", self.case.draws[0][0])
        self.assertNotIn("蓝色纸风筝", self.case.draws[0][0])

    def test_another_member_cannot_supply_material_to_the_first_members_waiting_job(self):
        self.waiting_for_base()
        self.picture()
        self.route = "image_revise_sources"
        self.ask("刚才原来那张，就用这个", at_sender="wxid_not_the_requester")
        self.assertFalse(self.assets())

    def test_same_requesters_selected_edit_requirements_reach_the_maker_but_other_members_do_not(self):
        self.picture()
        self.f.message("右上角的文字擦掉，保留现在的底色", sender=A)
        self.f.message("把底色换成紫色，再把标题全删掉", sender=B)
        self.case.prior = "保留现在的底色"
        self.ask("那就按我刚说的改吧")
        self.assertEqual(len(self.assets()), 1)
        instruction = self.case.draws[0][0]
        self.assertIn("右上角的文字擦掉，保留现在的底色", instruction)
        self.assertNotIn("把底色换成紫色", instruction)

    def test_the_same_native_number_in_another_account_is_not_our_source_picture(self):
        from wxbot_framework.conversation.members import MemberStore

        # A separate account can have real rows in the same database.
        other = MemberStore(self.f.root / "members.json", "wxid_other_bot")
        other.initialize()
        self.addCleanup(other.close)
        path = self.f.root / "other-account.png"
        path.write_bytes(fixtures.images.PNG)
        other.record(Message("", ROOM, sender_id=B, is_group=True, type=3,
                             session_id=self.f.backend.session_id, sequence=self.sequence_next(),
                             data={"self_wxid": other.account, "native_message_id": BASE,
                                   "image_status": "ready", "image_path": str(path)}))
        self.ask("帮我把原图改方形")
        self.assertFalse(self.assets())
        self.assertRegex(self.reply_text(), r"本群|引用|底图|原图")

    def test_a_new_picture_can_explicitly_decline_to_use_the_existing_quote(self):
        self.picture()
        self.route, self.picture_relation = "create", "independent"
        self.ask("不用这张图，另外给我画一只纸鸢，不参考它")
        self.assertEqual([set()], self.assets())
        self.assertIn("另外给我画一只纸鸢", self.case.draws[0][0])

    def test_the_same_author_can_still_name_a_distinct_second_image_as_background(self):
        original = self.picture(sender=A)
        background = self.picture(OTHER, sender=A)
        self.ask("引用这张做底，背景换成我刚发的那张的", owner=A)
        self.assertEqual([{str(original), str(background)}], self.assets())
        self.assertEqual(tuple(map(str, (original, background))), tuple(self.case.draws[0][1]))

    def test_a_photo_is_not_applied_to_the_waiting_job_against_a_no_mandate_vote(self):
        self.waiting_for_base()
        self.picture()
        self.route, self.mandate = "image_revise_sources", False
        self.ask("这张只是给你看看，不用接着画")
        self.assertFalse(self.assets())

    def test_reconnecting_does_not_edit_again_but_a_new_native_request_can(self):
        original = self.picture()
        text = "a姐，能不能把右上角勾掉，保留其他区域？"
        first = self.ask(text, at=False)
        self.assertEqual([{str(original)}], self.assets())
        self.f.backend.session_id = "connection-two"
        self.case.ingress.submit(replace(first, session_id=self.f.backend.session_id, sequence=self.sequence_next()))
        self.f.wait_done()
        self.assertEqual([{str(original)}], self.assets())
        self.ask(text, at=False)
        self.assertEqual([{str(original)}, {str(original)}], self.assets())
