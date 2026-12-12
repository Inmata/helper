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
        original_choice = self.f.ctx._jev.choices
        original_noul = self.f.ctx._jev.noul

        def choose(state, questions, **options):
            if "next" in questions:
                self.plan_calls.append(state)
                case.route = self.route
                answer = original_choice(state, questions, **options)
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
        self.route = "create"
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
