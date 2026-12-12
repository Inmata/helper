"""Replay group text at application ingress. Only the external semantic/output services are scripted."""
import json
import unittest
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import test_image_generation as images
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.messaging.ordering import MessageWatermarks
from wxbot_framework.messaging.text_receipts import PendingText, RecentTextSubmissions
from wxbot_framework.sdk import Message
from wxbot_framework.integrations.jev import JevError


class ImageSubjectScope(unittest.TestCase):
    def setUp(self):
        f = self.f = images.ImageGenerationTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.plugin.contextual_routing = True
        f.plugin.aliases = ("a姐",)
        capture = MessageWatermarks()
        self.ingress = MessageIngress(SimpleNamespace(config={}, members=f.members,
            plugins=SimpleNamespace(capture=capture.capture, dispatch=lambda m: f.plugin.on_message(m, f.ctx),
                                    is_active=lambda _: False)))
        self.draws, self.judged, self.frames = [], [], []
        self.subject, self.related, self.route = "independent", True, "create"
        self.portrait_roles = {}
        self.prior = ""
        self.author = "wxid_test"
        self.number = 1200
        self.spoken = "同名的这个词，你这张图里指什么？"
        self.output = f.root / "output.png"
        self.output.write_bytes(images.PNG)
        def submit(instruction, **opts):
            self.draws.append((instruction, opts["references"]))
            return SimpleNamespace(path=self.output, task_id="")
        self.enterContext(patch.object(f.plugin.image_reply._client, "submit", side_effect=submit))
        def choices(state, questions, **opts):
            if "与群友称呼重名的词" in state:
                return {name: {role: float(role == self.portrait_roles.get(name, "unknown")) for role in options}
                        for name, (_, options) in questions.items()}
            self.frames.append(state)
            result = {}
            for key, (_, options) in questions.items():
                pick = {"next": self.route, "source":"present", "authority":"yes", "ref":"none",
                        "agreed":"other", "recipient":"open"}.get(key)
                if key.startswith("line"):
                    row = next(x for x in state["按真实顺序的群内原话"] if x["编号"] == key[4:])
                    pick = "same" if self.prior and self.prior in row["原话"] else "other"
                pick = pick if pick in options else "none" if "none" in options else next(iter(options))
                result[key] = {o: float(o == pick) for o in options}
            return result
        def choice(state, instruction, options, **kw):
            if "与群友称呼重名的词" not in state:
                raise JevError("offline")
            self.judged.append(state)
            if self.subject == "offline":
                raise JevError("offline")
            if self.subject == "weak":
                return dict(independent=.51, member=.47, unknown=.02)
            return {o: float(o == self.subject) for o in options}
        def noul(state, qs, **opts):
            if "新的发言" in state:
                return [float(self.related and "补齐" in q["true"]) for q in qs]
            return [1.] * len(qs)
        f.ctx._jev = SimpleNamespace(choices=choices, choice=choice, noul=noul)
        original = f.ctx._llm.complete_text
        def compose(system, text, **opts):
            if '"待确认"' in text and '"确认类型": "画图选择"' not in text:
                return self.spoken
            return original(system, text, **opts)
        self.enterContext(patch.object(f.ctx._llm, "complete_text", side_effect=compose))
        for name in ("鲶鱼", "海豹", "青柠", "白露", "松鼠"):
            f.knowledge.entity(images.ROOM, name, pinned=True)
        # Seed another person's unrelated utterance so the real contextual frame can run.
        f.message("别人的私人背景资料不应出现在画图请求里", sender="wxid_else")

    def send(self, body, *, sender=None, at=True):
        self.number += 1
        msg = Message(("@a姐 " if at else "") + body, images.ROOM, sender_id=sender or self.author,
                      session_id=self.f.backend.session_id, sequence=self.number, is_group=True,
                      data={"native_message_id": str(self.number), "at_members": ["wxid_robot"] if at else []})
        self.ingress.submit(msg)
        self.f.wait_done()
        return msg

    def test_server_confirmed_text_can_be_quoted_without_an_at(self):
        case = self.f
        case.service.outbound = case.members.outbound
        server_id = "5601554505033198267"
        body = "Minds 可以调整自己的行为。"
        p = case.root / "send.json"
        receipts = RecentTextSubmissions()
        ticket = receipts.add(images.ROOM, body, [], monotonic(), {
            "success": True, "report_path": str(p), "report": {"local_id": 39421}
        }, watch_server=True, preserve_report=True)
        ask = case.message("Minds 能调整自己的行为吗？", sender=self.author)
        with patch.object(case.backend, "send_text", return_value=ticket):
            self.assertTrue(case.ctx.reply(ask, body))
        self.assertEqual(case.members.context_text(images.ROOM, server_id), "")
        p.with_name(p.name + ".server.json").write_text(json.dumps({"local_id": 39421, "server_id": server_id}))
        receipts.check_reports(force=True)
        self.assertEqual(case.members.context_text(images.ROOM, server_id), body)

        self.route = "text"
        marker = case.ctx._llm.complete_text
        marker.side_effect = None
        marker.return_value = "还得看它能自己改变到什么程度。"
        marker.reset_mock()
        judge = case.ctx._jev.noul

        def verify_reply(state, questions, **options):
            if "拟发送的回答" in state:
                return [0.] * len(questions)
            return judge(state, questions, **options)

        quoted = Message("那它算 AGI 吗？", images.ROOM, sender_id=self.author, is_group=True,
                         session_id=case.backend.session_id, sequence=2400, data={
                             "native_message_id": "837082157367947468",
                             "quote": {"chatusr": "wxid_robot", "fromusr": images.ROOM,
                                       "ref_type": "1", "svrid": server_id, "text": body},
                         })
        with patch.object(case.ctx._jev, "noul", side_effect=verify_reply):
            self.ingress.submit(quoted)
            case.wait_done()
        self.assertTrue(any("还得看它能自己改变" in sent[1] for sent in case.backend.texts))
        marker.assert_called_once()
        self.assertIn(body, marker.call_args.args[1])

    def test_literal_signed_title_and_exclusions_reach_image_without_portraits(self):
        examples = [("鲶鱼", "生成一张鲶鱼照片"), ("海豹", "画一只海豹趴在浮冰上，像相机拍的"),
                    ("青柠", "帮我拍张切开的青柠，背景纯白"), ("白露", "海报标题写「白露」，不画人"),
                    ("松鼠", "画树林，松鼠只是右下角署名，不要画本人"),
                    ("鲶鱼", "动物鲶鱼的照片 不要关联鲶鱼这个人")]
        for i, (name, line) in enumerate(examples):
            with self.subTest(line=line):
                start = len(self.draws)
                self.send(line, sender="wxid_case" + str(i))
                self.assertEqual(len(self.draws) - start, 1, (line, self.f.backend.texts[-2:]))
                prompt, refs = self.draws[-1]
                self.assertIn(line, prompt)
                self.assertEqual(refs, ())
                self.assertNotIn("私人背景资料", str(self.judged[-1]) + prompt)
                self.assertEqual(self.judged[-1]["与群友称呼重名的词"], [name])
        self.assertEqual(len(self.f.backend.images), len(examples))
        self.assertFalse(self.f.ctx._llm.plans)

    def test_each_revision_of_the_same_commission_reaches_the_artist_in_order(self):
        self.prior = "草图"
        self.route = "silent"
        changes = ["草图画蓝鲸", "草图换成猫", "草图撤回上一句，还是蓝鲸", "按草图画，加一顶黄帽子"]
        for line in changes[:-1]:
            self.send(line, at=False)
        self.send("草图放个路灯", sender="wxid_bystander", at=False)
        self.route = "create"
        self.send(changes[-1])
        self.assertEqual(1, len(self.draws))
        prompt, refs = self.draws[0]
        positions = [prompt.index(line) for line in changes]
        self.assertEqual(sorted(positions), positions)
        self.assertNotIn("路灯", prompt)
        self.assertEqual((), refs)

    def test_ambiguous_then_explicit_correction_keeps_the_original_request(self):
        first = "生成一张鲶鱼照片"
        for i, (route, answer) in enumerate([("image_provide", "动物鲶鱼的照片 不要关联鲶鱼这个人"),
                                              ("image_provide", "我要的是水里的那种，不要画成群友"),
                                              ("image_provide", "拍的是真鱼，保留照片风格")]):
            with self.subTest(route=route, answer=answer):
                self.author = "wxid_follow" + str(i)
                self.subject, self.route, self.prior = "unknown", "create", ""
                start = len(self.draws)
                self.send(first)
                self.assertEqual(len(self.draws), start)
                self.assertIn(self.spoken, self.f.backend.texts[-1][1])
                self.subject, self.route, self.prior = "independent", route, first
                self.send(answer)
                self.assertEqual(len(self.draws) - start, 1, self.f.backend.texts[-2:])
                prompt, refs = self.draws[-1]
                self.assertIn(first, prompt)
                self.assertIn(answer, prompt)
                self.assertEqual(refs, ())
                self.assertNotIn("私人背景资料", prompt)
                self.assertTrue(self.judged and answer in str(self.judged[-1]))
        self.assertFalse(self.f.ctx._llm.plans)

    def test_member_uncertain_or_unavailable_cannot_publish_missing_likeness(self):
        for i, (vote, line) in enumerate([("member", "我要画群里那个叫海豹的人本人"),
                                          ("unknown", "给白露来张照片，具体指谁你猜"),
                                          ("weak", "做一张松鼠的头像"), ("offline", "青柠的照片")]):
            with self.subTest(vote=vote):
                self.subject = vote
                self.send(line, sender="wxid_neg" + str(i))
                self.assertFalse(self.draws)
                expected = "海豹可用的档案照" if vote == "member" else self.spoken
                self.assertIn(expected, self.f.backend.texts[-1][1])
        self.assertEqual(len(self.judged), 4)

    def test_genuine_reference_still_blocks_and_unmatched_subject_is_zero_extra_calls(self):
        self.send("根据上一张图片画鲶鱼，保留构图")
        self.assertFalse(self.draws)
        self.assertFalse(self.judged)
        self.send("做一张蓝色圆环的海报", sender="wxid_other")
        self.assertEqual(len(self.draws), 1)
        self.assertFalse(self.judged)
        self.assertFalse(self.f.ctx._llm.plans)

    def test_failed_composition_does_not_mark_question_as_sent_or_retry_an_image(self):
        self.subject, self.spoken = "unknown", ""
        with self.assertLogs(self.f.ctx.logger, level="INFO") as records:
            self.send("来张青柠照片")
        self.assertTrue(any("未取得合格问句" in r for r in records.output), records.output)
        self.assertTrue(any("结果=uncertain" in r for r in records.output), records.output)
        job, = self.f.plugin.image_reply._jobs.values()
        self.assertFalse(job.question_text)
        self.assertFalse(self.draws)

    def test_other_member_and_wrong_audience_cannot_fill_a_legacy_confirmation(self):
        self.subject, self.route = "unknown", "create"
        self.send("生成一张鲶鱼照片")
        self.subject, self.route = "independent", "silent"
        with patch.object(self.f.ctx._llm,"complete_text",return_value="你想另画一张，还是在说刚才那张？") as writer:
            before=len(self.f.backend.texts)
            self.send("是动物，直接画", sender="wxid_intruder")
            self.assertEqual(len(self.f.backend.texts)-before,1)
            self.assertIn("是动物，直接画",writer.call_args.args[1])
        self.send("@别人 你看这个还行吗", at=False)
        self.assertFalse(self.draws)
        self.assertEqual(len(self.judged), 1)

    def ask_with_delayed_receipt(self):
        send_at = self.f.backend.send_at_text
        ticket = PendingText(images.ROOM, self.spoken, (), monotonic())

        def delay_question(room, text, members):
            result = send_at(room, text, members)
            if self.spoken not in text:
                return result
            return ticket

        with patch.object(self.f.backend, "send_at_text", side_effect=delay_question):
            self.subject = "unknown"
            self.send("生成一张鲶鱼照片")
        self.assertIn(self.spoken, self.f.backend.texts[-1][1])
        self.assertFalse(next(iter(self.f.plugin.image_reply._jobs.values())).question_text)
        return ticket

    def test_late_confirmation_resumes_the_current_subject_question(self):
        ticket = self.ask_with_delayed_receipt()
        ticket.confirm()
        self.subject, self.route, self.prior = "independent", "image_provide", "生成一张鲶鱼照片"
        self.send("我要的是水里的那种，不要画成群友")
        self.assertEqual(len(self.draws), 1)
        self.assertIn("水里的那种", self.draws[0][0])

    def test_late_confirmation_does_not_revive_replaced_subject_question(self):
        ticket = self.ask_with_delayed_receipt()
        self.f.ctx._llm.complete_json = lambda *a, **k: {"绘图指令": "蓝色正方形"}
        self.send("/生图 蓝色正方形", at=False)
        ticket.confirm()
        self.subject, self.route, self.prior = "independent", "legacy", "生成一张鲶鱼照片"
        self.send("我要的是水里的那种，不要画成群友", at=False)
        self.assertEqual(len(self.draws), 1)
        self.assertIn("蓝色正方形", self.draws[0][0])

    def test_format_choice_waits_for_its_own_delayed_receipt(self):
        f, reply = self.f, self.f.plugin.image_reply
        self.spoken = "这个故事想看图片，还是想读文字？"
        original = f.message("@机器人 生成这个故事")
        ticket = PendingText(images.ROOM, self.spoken, (), monotonic())
        with patch.object(f.backend, "send_at_text", return_value=ticket):
            reply.request(original, f.ctx, "生成这个故事", mode="clarify")
        choice = f.message("图片")
        self.assertIsNone(reply.format_answer(choice, f.ctx, "图片", ""))
        ticket.confirm()
        self.assertEqual(reply.format_answer(choice, f.ctx, "图片", "")[1:], ("生成这个故事", "create"))

    def test_followup_adding_a_real_reference_does_not_submit_text_only(self):
        self.subject = "unknown"
        self.send("生成一张鲶鱼照片")
        self.subject, self.route = "independent", "image_provide"
        self.send("是真鱼，按上一张图片画")
        self.assertFalse(self.draws)
        self.assertEqual(len(self.judged), 1)

    def test_one_real_member_among_two_names_cannot_be_ignored(self):
        self.subject = "member"
        self.send("画青柠给群友白露拿着，要保留白露本人的长相")
        self.assertFalse(self.draws)
        self.assertEqual(set(self.judged[-1]["与群友称呼重名的词"]), {"青柠", "白露"})

    def test_named_member_uses_approved_portrait_without_adding_other_homonyms(self):
        f = self.f
        lime = f.portrait(f.knowledge.find_entity(images.ROOM, "青柠"))
        person = f.portrait(f.knowledge.find_entity(images.ROOM, "白露"))
        self.subject = "member"
        self.portrait_roles = {"青柠": "other", "白露": "portrait"}
        self.send("画群友白露手里拿着青柠水果，用白露的档案照画本人")
        self.assertEqual(len(self.draws), 1)
        self.assertEqual(self.draws[0][1], (str(person),))
        self.assertNotIn(str(lime), self.draws[0][1])

    def test_missing_member_portrait_accepts_only_the_requesters_photo(self):
        f = self.f
        self.subject = "member"
        self.send("画群友海豹本人，按他本人的长相画")
        self.assertIn("海豹可用的档案照", f.backend.texts[-1][1])
        self.assertFalse(self.draws)
        for sender in ("wxid_other", self.author):
            path, data = f.reference_fixture("face-" + sender, sender=sender)
            f.plugin.on_message(f.message("", sender=sender, type=3, data=data), f.ctx)
            f.wait_done()
            if sender != self.author:
                self.assertFalse(self.draws)
        self.assertEqual(len(self.draws), 1)
        self.assertEqual(self.draws[0][1], (str(path),))
        self.assertIn("海豹本人", self.draws[0][0])

    def test_fresh_command_after_subject_question_does_not_inherit_old_picture(self):
        self.subject = "unknown"
        self.send("生成一张鲶鱼照片")
        self.f.ctx._llm.complete_json = lambda *a, **k: {"绘图指令": "蓝色正方形"}
        self.send("/生图 蓝色正方形", at=False)
        self.assertEqual(len(self.draws), 1)
        self.assertNotIn("鲶鱼", self.draws[0][0])
        self.assertEqual(self.f.plugin.image_reply._jobs[(self.f.backend.session_id, images.ROOM, self.author)].prompt,
                         "蓝色正方形")

    def test_subject_writer_rejects_a_demand_for_a_picture_and_asks_about_the_word(self):
        self.subject = "unknown"
        f = self.f
        write, judge = f.ctx._llm.complete_text, f.ctx._jev.noul
        attempts, checks = [], []
        def voice(system, payload, **opts):
            if '"待确认"' not in payload:
                return write(system, payload, **opts)
            attempts.append(system)
            return "你先给张照片？" if len(attempts) == 1 else "这里说的青柠，是水果还是咱群里那位？"
        def inspect(state, questions, **opts):
            if "待确认的事实" not in state:
                return judge(state, questions, **opts)
            checks.append(questions[0])
            return [float("给张照片" not in state["拟发送的问句"])]
        with (patch.object(f.ctx._llm, "complete_text", side_effect=voice),
              patch.object(f.ctx._jev, "noul", side_effect=inspect)):
            self.send("生成一张青柠照片")
        self.assertEqual(len(attempts), 2)
        self.assertIn("同名", checks[0]["instructions"])
        self.assertIn("不要索要照片", attempts[-1])
        self.assertFalse(any("给张照片" in text for _, text in f.backend.texts))
        self.assertIn("水果还是咱群里那位", f.backend.texts[-1][1])
        self.assertFalse(self.draws)
