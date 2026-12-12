"""Image follow-up contract: replay received turns and observe drawing, text, and original assets."""
from dataclasses import replace
import json
import unittest

import test_image_waiting as waiting


PERSON = "菜润蜂"
REQUEST = "菜润蜂爱吃生鱼片"
VOICE = "菜润蜂的照片没找着。给张照片我照着画，或者脸交给我，还是照原来的内容画。"
ALT_VOICE = "菜润蜂没照片，你也可以把长相留给我想，原题不改。"


class ImageChoiceContractTests(unittest.TestCase):
    def setUp(self):
        replay = self.replay = waiting.ImageWaitingTests()
        replay.setUp()
        self.addCleanup(replay.doCleanups)
        self.f = replay.f
        self.f.knowledge.entity(waiting.ROOM, PERSON, pinned=True)
        self.f.knowledge.entity(waiting.ROOM, "小栗", pinned=True)
        replay.harness.portrait_roles.update({PERSON: "portrait", "小栗": "portrait"})
        replay.plan.side_effect = self.prepare
        self.choice = "yes"
        self.relation = None
        self.scores = None
        self.fail_ordinary_routing = False
        self.candidate = VOICE
        self.valid_candidate = True
        self.aside = ""
        self.old_choices = self.f.ctx._jev.choices
        self.f.ctx._jev.choices = self.judge
        self.old_check = self.f.ctx._jev.noul
        self.f.ctx._jev.noul = self.check
        self.old_writer = self.f.ctx._llm.complete_text.side_effect
        self.f.ctx._llm.complete_text.side_effect = self.writer

    def prepare(self, system, text, **_):
        task = json.loads(text)["任务"]
        request = task["本次请求"]
        return {"绘图指令": "\n".join([request, *task["已收到的补充"]]),
                "档案照片": [name for name in (PERSON, "小栗") if name in request],
                "群聊参考图数": 0}

    def writer(self, system, text, **options):
        if '"确认类型": "画图选择"' in text:
            person = json.loads(text)["实际状态"]["人物"]
            return self.candidate.replace(PERSON, person)
        return self.old_writer(system, text, **options)

    def check(self, state, questions, **options):
        if state.get("可选操作"):
            return [float(self.valid_candidate)] * len(questions)
        return self.old_check(state, questions, **options)

    def judge(self, state, questions, **opts):
        if self.fail_ordinary_routing and any(key.startswith("g") for key in questions):
            raise RuntimeError("group delegation service timed out")
        result = self.old_choices(state, questions, **opts)
        for key, (_, options) in questions.items():
            if key == "任务范围" and "plan" in options:
                result[key] = {"direct": 0.0, "plan": 1.0}
            if key.startswith("image_line"):
                pick = "other" if self.aside and self.aside in questions[key][0] else "same"
                result[key] = {code: float(code == pick) for code in options}
            if key == "image_answer":
                pick = {"yes": "invent_appearance", "no": "other", "cancel": "cancel",
                        "status": "status", "unsure": "unclear",
                        "photo_later": "await_photo", "mixed": "invent_appearance", "revise": "revise",
                        "new": "new_only", "replace": "replace"}[self.choice]
                result[key] = ({code: self.scores.get(code, 0.0) for code in options}
                               if self.scores is not None else {code: float(code == pick) for code in options})
            if key == "image_answer_relation":
                pick = self.relation or ("other" if self.choice in ("no", "new") else "answering")
                result[key] = {code: float(code == pick) for code in options}
        return result

    def ask(self, body=REQUEST, *, confirm=True):
        ticket_count = len(self.replay.tickets)
        self.replay.submit(self.replay.msg("@a姐\u2005/生图 " + body))
        self.assertEqual([], self.replay.harness.draws)
        new = self.replay.tickets[ticket_count:]
        question = next((t for t in reversed(new) if PERSON in t[2] and ("照" in t[2] or "长相" in t[2])), None)
        if confirm and question is not None:
            self.replay.ack(ticket=question)
        return question

    def send(self, text, **kwargs):
        message = self.replay.msg(text, **kwargs)
        self.replay.submit(message)
        return message

    def send_quoting(self, text, ticket, number):
        message = self.replay.msg(text)
        self.replay.submit(replace(message, data={**message.data, "quote": {
            "svrid": number, "ref_type": "1", "fromusr": waiting.ROOM,
            "chatusr": "wxid_robot", "text": ticket[2],
        }}))

    def assert_one_original_image(self):
        self.assertEqual(1, len(self.replay.harness.draws))
        prompt, refs = self.replay.harness.draws[0]
        self.assertIn(REQUEST, prompt)
        self.assertIn(PERSON + "使用自创长相", prompt)
        self.assertEqual((), refs)

    def test_actual_short_answer_after_offered_fiction_draws_original_once(self):
        question = self.ask()
        self.assertIsNotNone(question)
        message = self.send("随便画")
        self.replay.submit(replace(message, sequence=message.sequence + 1))
        self.assert_one_original_image()

    def test_natural_appearance_delegation_is_not_ordinary_creative_delegation(self):
        self.replay.harness.route = "image_delegate"
        self.ask()
        self.send("不发照片了，你来定他长什么样吧")
        self.assert_one_original_image()

    def test_noisy_room_does_not_erase_a_confirmed_question(self):
        self.ask()
        for i in range(9):
            self.send("真人插话 " + str(i), sender="wxid_else")
        self.send("长相交给你吧")
        self.assert_one_original_image()

    def test_mixed_reply_preserves_only_the_related_sentence(self):
        self.ask()
        self.choice = "mixed"
        self.aside = "老王"
        self.send("长相你定，衣服改蓝色，生鱼片要保留。对了老王，第二张配第一张的教程去哪找？")
        self.assert_one_original_image()
        self.assertIn("长相你定，衣服改蓝色，生鱼片要保留", self.replay.harness.draws[0][0])
        self.assertNotIn("老王", self.replay.harness.draws[0][0])

    def test_revisions_keep_every_version_in_order_when_accepting_a_portrait(self):
        self.ask(REQUEST + "，穿红衣服")
        changes = "长相你定。衣服改成蓝色。刚才那句撤回，还是红色。再加一顶黄帽子。"
        self.send(changes)
        self.assert_one_original_image()
        instruction, _ = self.replay.harness.draws[0]
        self.assertIn(changes, instruction)
        self.assertLess(instruction.index("穿红衣服"), instruction.index(changes))

    def test_changes_while_waiting_for_a_photo_reach_the_drawing_in_order(self):
        self.ask()
        self.choice = "photo_later"
        first = "先等照片，给他穿红衣服"
        second = "照片再等等，撤回红衣服，换成蓝色"
        final = "不等照片了，脸你定，再加一顶黄帽子"
        self.send(first)
        self.send("改成绿衣服", sender="wxid_bystander")
        self.send(second)
        self.assertEqual([], self.replay.harness.draws)
        self.choice = "yes"
        self.send(final)
        self.assert_one_original_image()
        instruction, _ = self.replay.harness.draws[0]
        self.assertLess(instruction.index(first), instruction.index(second))
        self.assertLess(instruction.index(second), instruction.index(final))
        self.assertNotIn("绿衣服", instruction)

    def test_changes_before_a_portrait_decision_survive_the_photo_upload(self):
        self.ask(REQUEST + "，戴灰围巾")
        self.choice = "photo_later"
        first = "等我发照片。灰围巾取消，换成条纹领带。"
        message = self.send(first)
        self.replay.submit(replace(message, sequence=message.sequence + 1))
        self.choice = "unsure"
        second = "要不要发照片还没想好。刚才的领带撤回，换白围巾。"
        self.send(second)
        self.choice = "revise"
        third = "围巾再加一圈蓝边。"
        self.send(third)
        self.assertFalse(self.replay.harness.draws)
        sender = self.replay.harness.author
        face, data = self.f.reference_fixture("face", sender=sender)
        self.f.plugin.on_message(self.f.message("", sender=sender, type=3, data=data), self.f.ctx)
        self.f.wait_done()
        (instruction, refs), = self.replay.harness.draws
        self.assertEqual((str(face),), refs)
        self.assertEqual(1, instruction.count(first))
        self.assertLess(instruction.index(first), instruction.index(second))
        self.assertLess(instruction.index(second), instruction.index(third))

    def test_long_portrait_changes_do_not_draw_a_truncated_version(self):
        self.ask()
        self.send("长相你定。" + "围巾绣上" + "蓝" * 1940 + "。刚才那句取消，改穿白衣。")
        self.assertFalse(self.replay.harness.draws)
        self.assertTrue(any("2000" in call.args[1] for call in self.f.ctx._llm.complete_text.call_args_list))

    def test_chat_to_someone_else_cannot_consent(self):
        self.ask()
        self.choice = "no"
        self.send("老王你随便画")
        self.send("随便画", sender="wxid_other")
        self.assertEqual([], self.replay.harness.draws)
        self.choice = "yes"
        self.send("随便画吧，长相你决定")
        self.assert_one_original_image()

    def test_negation_and_scope_do_not_waive_a_real_face(self):
        self.ask()
        self.choice = "photo_later"
        self.send("背景你随便画，脸得像，等我发照片")
        self.assertEqual([], self.replay.harness.draws)
        self.choice = "cancel"
        self.send("不用画了，我刚说的是‘随便画’")
        self.choice = "yes"
        self.send("随便画")
        self.assertEqual([], self.replay.harness.draws)

    def test_waiver_applies_to_one_person_not_every_missing_portrait(self):
        self.ask(REQUEST + "，和小栗一起")
        self.send("先让你决定菜润蜂的脸，小栗还是画得像一点")
        self.assertEqual([], self.replay.harness.draws)
        self.assertTrue(any("小栗" in t[2] and "照片" in t[2] for t in self.replay.tickets))

    def test_writer_must_preserve_the_offered_terms(self):
        self.candidate = "我没这张照片，你只要补发一张我才能继续。"
        self.valid_candidate = False
        self.assertIsNone(self.ask())
        self.send("随便画")
        self.assertEqual([], self.replay.harness.draws)

    def test_unconfirmed_question_does_not_bind_an_unquoted_reply(self):
        self.assertIsNotNone(self.ask(confirm=False))
        self.send("随便画")
        self.assertEqual([], self.replay.harness.draws)

    def test_unavailable_picture_transport_is_not_promised(self):
        self.f.ctx.capabilities = set(self.f.ctx.capabilities) - {"group.image.receive"}
        self.candidate = ALT_VOICE
        question = self.ask()
        self.assertIsNotNone(question)
        self.assertNotIn("发一张照片", question[2])
        self.send("长相你想一个吧")
        self.assert_one_original_image()

    def ask_again(self):
        first = self.ask()
        self.scores = {"invent_appearance": .45, "await_photo": .40, "unclear": .10, "other": .05}
        self.send("脸我还没想好，要不要找张照片给你啊")
        self.send("纠结，照片画出来像不像啊")
        asks = [t for t in self.replay.tickets if VOICE in t[2]]
        self.assertEqual(2, len(asks))
        self.assertIs(first, asks[0])
        self.assertEqual([], self.replay.harness.draws)
        self.scores = None
        self.replay.ack(ticket=asks[1], number=waiting.OLD_NUMBER)
        return asks[1]

    def test_uncertain_option_asks_once_and_the_second_question_can_be_quoted(self):
        second = self.ask_again()
        self.send_quoting("不等照片了，长相我交给你", second, waiting.OLD_NUMBER)
        self.assert_one_original_image()

    def test_second_question_quote_without_contextual_routing_requires_the_right_number(self):
        second = self.ask_again()
        self.f.plugin.contextual_routing = False
        self.send_quoting("不等照片了，长相我交给你", second, "7500155465011111111")
        self.assertEqual([], self.replay.harness.draws)
        self.send_quoting("不等照片了，长相我交给你", second, waiting.OLD_NUMBER)
        self.assert_one_original_image()

    def test_uncertain_subject_does_not_disturb_unrelated_group_chat(self):
        self.ask()
        self.relation = "other"
        tickets = len(self.replay.tickets)
        self.send("你们讨论的那张，长相自己想就行啊")
        self.assertEqual(tickets, len(self.replay.tickets))
        self.assertEqual([], self.replay.harness.draws)

    def test_parallel_human_question_does_not_erase_a_clear_return_to_the_image(self):
        requester = self.replay.harness.author
        self.f.members.remember_wechat_name(requester, "小许", room=waiting.ROOM)
        self.ask()
        rival = self.replay.msg("@小许，昨天你说的那家店在哪儿？", sender="wxid_wrong_thread")
        self.replay.submit(replace(rival, data={**rival.data, "at_members": [requester]}))
        self.choice = "no"
        self.send("在观前街")
        self.assertEqual([], self.replay.harness.draws)
        self.choice = "yes"
        self.send("先接着说菜润蜂那张生鱼片，别等照片了，长相按你刚才说的自己想")
        self.assert_one_original_image()
        self.assertTrue(any(frame.get("并行对话") for frame in self.replay.harness.frames))

    def test_unrelated_group_delegation_failure_cannot_preempt_the_verified_image_answer(self):
        self.f.members.remember_wechat_name("wxid_oldwang", "老王", room=waiting.ROOM)
        self.ask()
        self.send("听说有一家新店", sender="wxid_oldwang")
        self.send("老王提过这家，你等下问他喔", sender="wxid_other")
        self.fail_ordinary_routing = True
        self.choice = "no"
        self.send("这家开到几点来着")
        self.assertEqual([], self.replay.harness.draws)
        self.choice = "yes"
        self.send("不用找菜润蜂的照片了，就让你定长相")
        self.assert_one_original_image()

    def test_unrelated_cancel_and_future_idea_cannot_replace_the_current_task(self):
        self.ask()
        self.choice = "no"
        self.replay.harness.route = "image_replace"
        self.send("@a姐\u2005不用画小李那张了，改天有空再画只猫吧")
        self.assertEqual([], self.replay.harness.draws)
        self.choice = "yes"
        self.send("还是刚才的生鱼片，长相由你来定吧")
        self.assert_one_original_image()

    def test_separate_immediate_idea_cannot_silently_discard_the_waiting_task(self):
        self.ask()
        self.choice = "new"
        self.send("@a姐\u2005另外，现在画只戴黄色帽子的猫")
        self.assertEqual([], self.replay.harness.draws)
        self.choice = "yes"
        self.send("还是菜润蜂那张，长相你决定")
        self.assert_one_original_image()

    def test_explicit_new_command_starts_its_own_task(self):
        self.ask()
        self.send("@a姐\u2005/生图 现在画只戴黄色帽子的猫")
        self.assertEqual(1, len(self.replay.harness.draws))
        self.assertIn("戴黄色帽子的猫", self.replay.harness.draws[0][0])
        self.assertNotIn(REQUEST, self.replay.harness.draws[0][0])

    def test_explicit_current_cancellation_can_be_paired_with_an_immediate_new_image(self):
        self.ask()
        self.choice = "replace"
        request = "菜润蜂吃生鱼片那张先别画，现在换成画一只戴蓝围巾的猫"
        self.send("@a姐\u2005" + request)
        self.assertEqual([(request, ())], self.replay.harness.draws)

    def test_new_drawing_can_come_before_the_cancellation(self):
        self.ask()
        self.choice = "replace"
        request = "画一只蓝猫，戴黄帽子，原来那张生鱼片取消"
        self.send("@a姐\u2005" + request)
        self.assertEqual([(request, ())], self.replay.harness.draws)

    def test_replacement_does_not_require_punctuation(self):
        self.ask()
        self.choice = "replace"
        request = "原来那张生鱼片取消现在画一只蓝猫"
        self.send("@a姐\u2005" + request)
        self.assertEqual([(request, ())], self.replay.harness.draws)

    def test_cancelled_reference_does_not_turn_a_new_picture_into_an_edit(self):
        self.ask()
        self.choice = "replace"
        request = "用上一张图改成蓝色那条取消，换成画一只猫"
        self.send("@a姐\u2005" + request)
        self.assertEqual([(request, ())], self.replay.harness.draws)

    def test_replacement_preserves_retractions_without_unrelated_chat(self):
        self.ask()
        self.choice = "replace"
        self.aside = "快递"
        self.send("@a姐\u2005原单取消。画蓝鲸。老王快递到了。换成猫。撤回上一句，还是蓝鲸。加一顶黄帽子。")
        self.assertEqual(1, len(self.replay.harness.draws))
        instruction, refs = self.replay.harness.draws[0]
        self.assertEqual("原单取消。画蓝鲸。换成猫。撤回上一句，还是蓝鲸。加一顶黄帽子。", instruction.replace("\n", ""))
        self.assertEqual((), refs)

    def test_same_lines_in_different_chat_or_old_quoter_do_not_own_the_task(self):
        ask = self.ask()
        next_turn = self.replay.msg("随便画")
        self.replay.submit(replace(next_turn, chat_id="45678012@chatroom"))
        self.send_quoting("随便画", ask, waiting.OLD_NUMBER)
        self.assertEqual([], self.replay.harness.draws)
        self.send_quoting("随便画", ask, waiting.NUMBER)
        self.assert_one_original_image()

    def test_long_mixed_reply_keeps_end_and_never_confuses_the_drawing_references(self):
        self.ask()
        self.aside = "公司群"
        line = "老王你要的照片整理教程在公司群，我没带电脑。" * 12 + "a姐，菜润蜂长相你定，不用等照片了。"
        self.send(line)
        self.assert_one_original_image()
        prompt = self.replay.harness.draws[0][0]
        self.assertNotIn("公司群", prompt)
        self.assertTrue(any(line == frame.get("画图追问的完整本轮原话") for frame in self.replay.harness.frames))

    def test_declining_a_picture_now_does_not_treat_other_jobs_as_optional(self):
        self.ask()
        self.choice = "photo_later"
        self.send("等我拍张像他的照片，先别给他编个脸")
        self.assertEqual([], self.replay.harness.draws)
        self.choice = "yes"
        self.send("找不到照片了，只让你决定他的脸吧")
        self.assert_one_original_image()
