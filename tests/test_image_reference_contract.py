"""A direct quote points at a group image, but never decides what action the user intended."""
from dataclasses import replace
from datetime import timedelta
import json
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
        self.route, self.mandate = "edit", True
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
        self.enterContext(patch.object(self.f.ctx._llm, "complete_json",
                                       return_value={"绘图指令": "按委托局部修改，保留原服饰。", "参考图": "I1"}))

    def sequence_next(self):
        self.sequence += 1
        return self.sequence

    def picture(self, number=BASE, *, sender=B, status="ready", digest=DIGEST, room=ROOM):
        # Bytes are the suite's synthetic PNG; no files from any chat or archive.
        path = self.f.root / f"fixture-{number}-{sender}.png"
        path.write_bytes(fixtures.images.PNG)
        details = {"chat_id": room, "sender_id": sender, "native_message_id": number,
                   "image_status": status, "image_path": str(path) if status == "ready" else "",
                   "image_metadata": {"md5": digest}, "dispatch_to_plugins": False,
                   "sequence": self.sequence_next()}
        RECENT_IMAGES.note(details)
        self.case.ingress.submit(Message("", room, sender_id=sender, is_group=True, type=3,
                                         session_id=self.f.backend.session_id, sequence=details["sequence"], data=details))
        return path

    def ask(self, sentence, *, at=True, number=BASE, ref_type="3", at_sender=A, owner=B, quoted_room=ROOM,
            with_quote=True, digest=DIGEST):
        sequence = self.sequence_next()
        data = {"native_message_id": str(7483257944120080000 + sequence),
                "at_members": [BOT] if at else [], "is_at_self": at}
        if with_quote:
            data["quote"] = {"svrid": number, "ref_type": ref_type, "fromusr": quoted_room,
                             "chatusr": owner, "image_md5": digest}
        request = Message(("@a姐 " if at else "") + sentence, ROOM, sender_id=at_sender, is_group=True,
                          session_id=self.f.backend.session_id, sequence=sequence, data=data)
        self.case.ingress.submit(request)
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
