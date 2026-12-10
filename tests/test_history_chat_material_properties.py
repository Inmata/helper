import json
import time
from support.observed_reply import observed_reply
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


class MaterialProperties(unittest.TestCase):
    def test_split_history_votes_drive_real_queries_and_the_delivered_answer(self):
        import test_answer_material as fixtures

        for votes, route, question in (
            ((0.42, 0.22, 0.02), "topic", "查以前群友讨论验证的原话"),
            ((0.22, 0.42, 0.02), "person", "查阿青之前讨论验证的原话"),
            ((0.06, 0.59, 0), "person", "查阿青之前讨论验证的原话"),
            ((0.12, 0.08, 0.46), "bot", "查你以前在群里谈验证的原话"),
            ((0.39, 0.22, 0.03), "", "点评下刚才这个聊法"),
        ):
            with self.subTest(votes=votes, route=route):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                try:
                    members = evidence.fixture.members
                    members.register("阿青", fixtures.ROOM, "wxid_member")
                    members.register("方脸", fixtures.ROOM, "wxid_fang")
                    evidence.fixture.message("验证应当从接口开始。", sender="wxid_member")
                    evidence.fixture.message("验证应当优先完整流程。", sender="wxid_fang")
                    observed_reply(members, fixtures.ROOM, "验证结果还要附原始输出。")
                    message = evidence.fixture.message(question)
                    history = dict(zip(("topic", "person", "bot"), votes), material=0, none=1 - sum(votes))
                    judge = evidence.ctx._jev = Mock()
                    judge.choices.return_value = {
                        "scope": {"recent": 0.15, "profile": 0, "fact": 0.05, "research": 0.8, "other": 0},
                        "history": history, "public": {"yes": 0}, "correction": {"yes": 0},
                    }
                    judge.noul.side_effect = lambda state, questions, **options: [0.01] * len(questions)
                    model = evidence.ctx._llm = Mock()
                    executed = []

                    def plan(system, user, **options):
                        task = json.loads(user)
                        if "当前日期" in task:
                            args = {"需要群内资料": True, "人物": ["阿青"] if route == "person" else [],
                                    "来源": ["原话"], "答复方式": "常规"}
                            args["发言范围"] = "机器人原话" if route == "bot" else "成员原话"
                            return args
                        if task["取材记录"]:
                            executed.extend(task["取材记录"][0])
                            return {"完成": True}
                        lookup = {"keywords": ["验证"], "limit": 8}
                        if route == "person":
                            lookup["person"] = next(iter(task["任务"]["已确认的人物"]))
                        return {"工具调用": [{"名称": "search_messages", "参数": lookup}]}

                    def write(system, user, **options):
                        rows, cited = self.prompt_evidence(user)
                        if not rows:
                            return "正常点评，没查旧消息。"
                        return "\n".join(f"{row['内容']}" +
                                         (f"<依据>{row['来源编号']}</依据>" if cited else "") for row in rows)

                    model.complete_json.side_effect = plan
                    model.complete_text.side_effect = write
                    with patch("plugins.mention_chat.turn_intents", return_value=set()):
                        evidence._reply(message, message.text)
                    texts = [text for _, text in evidence.fixture.backend.texts]
                    expected = {
                        "topic": {"验证应当从接口开始。", "验证应当优先完整流程。"},
                        "person": {"验证应当从接口开始。"},
                        "bot": {"验证结果还要附原始输出。"},
                        "": set(),
                    }[route]
                    rows = [row for call in executed for row in call["结果"]["消息"]]
                    self.assertEqual({row["内容"] for row in rows}, expected)
                    self.assertEqual(len(texts), 1)
                    if route:
                        self.assertEqual({s for s in texts[0].splitlines() if s.startswith("验证")}, expected)
                    else:
                        model.complete_json.assert_not_called()
                        self.assertIn("没查旧消息", texts[0])
                finally:
                    evidence.doCleanups()
                    evidence.tearDown()

    def test_plugin_delivers_only_a_complete_rewrite_after_key_section_rejection(self):
        import test_answer_material as fixtures
        from wxbot_framework.conversation.answer_material import MaterialIntent

        for mode, rejected_index in (("常规", 0), ("人物详析", 1)):
            with self.subTest(mode=mode, rejected_index=rejected_index):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                try:
                    evidence.fixture.members.register("阿青", fixtures.ROOM, "wxid_qing")
                    evidence.fixture.message("周一先验证了接口。", sender="wxid_qing")
                    evidence.fixture.message("周三重跑了整个流程。", sender="wxid_qing")
                    message = evidence.fixture.message("查阿青旧记录说明他怎么验证")
                    original = ["首轮稿开头。", "首轮稿第二段。"]
                    rewrite = "新稿明确区分接口验证<依据>E1</依据>。\n\n也说明重跑了整个流程<依据>E2</依据>。"
                    model = evidence.ctx._llm = Mock()
                    model.complete_json.side_effect = [
                        {"需要群内资料": True, "来源": ["原话"], "人物": ["阿青"], "答复方式": mode},
                        fixtures.images_test.lookup("search_messages"), {"完成": True},
                    ]
                    model.complete_text.side_effect = [
                        f"{original[0]}<依据>E1</依据>\n\n{original[1]}<依据>E2</依据>", rewrite,
                    ]

                    def judge(state, questions, **options):
                        reply = state.get("拟发送的回答", "")
                        if "首轮稿" in reply and "逐项陈述" in state.get("依据", {}):
                            return [0.96 if i == rejected_index else 0.01 for i in range(len(questions))]
                        return [0.01] * len(questions)

                    evidence.ctx._jev = Mock()
                    evidence.ctx._jev.noul.side_effect = judge
                    route = "人物详析" if mode == "人物详析" else "定向查找"
                    with patch("plugins.mention_chat.material_needs",
                               return_value=MaterialIntent(False, route)):
                        evidence._reply(message, message.text)

                    self.assertEqual(model.complete_text.call_count, 2)
                    texts = [text for _, text in evidence.fixture.backend.texts]
                    self.assertEqual(len(texts), 1)
                    self.assertIn("新稿明确区分接口验证", texts[0])
                    self.assertIn("也说明重跑了整个流程", texts[0])
                    self.assertNotIn("首轮稿", texts[0])
                    self.assertNotIn("<依据>", texts[0])
                finally:
                    evidence.doCleanups()
                    evidence.tearDown()

    def test_named_people_tool_returns_the_requested_identity(self):
        for people in (("阿青", "方脸"), ("方脸", "阿青")):
            with self.subTest(people=people):
                targets, calls, _, _, _, _ = self.run_lookup(people, discover=True)
                self.assertEqual(len(targets), 2)
                self.assertEqual(calls[0]["结果"]["候选"][0]["名字"], people[1])

    def test_material_target_resolution_keeps_both_people_and_their_words(self):
        for people, swap in ((("阿青", "方脸"), False), (("方脸", "阿青"), True)):
            with self.subTest(people=people, swap=swap):
                self.assert_people_and_words(people, swap)

    def test_first_person_in_material_plan_resolves_to_requester(self):
        for pronoun, swap in (("我", False), ("本人", True)):
            with self.subTest(pronoun=pronoun, swap=swap):
                self.assert_people_and_words((pronoun, "方脸"), swap)

    def test_split_history_scores_keep_the_winning_target(self):
        from wxbot_framework.conversation.answer_material import material_needs

        snapshot = SimpleNamespace(speaker_name="阿青", generation=1, history=())
        judge = Mock()
        for votes, expected in (
            ((0.42, 0.22, 0.02), "topic"),
            ((0.22, 0.42, 0.02), "person"),
            ((0.12, 0.08, 0.46), "bot"),
            ((0.39, 0.22, 0.03), ""),
            ((0.24, 0.39, 0.01), ""),
        ):
            with self.subTest(votes=votes):
                history = dict(zip(("topic", "person", "bot"), votes))
                history.update(material=0.0, none=1 - sum(votes))
                judge.choices.return_value = {
                    "scope": {"recent": 0.53, "profile": 0, "fact": 0.05, "research": 0.42, "other": 0},
                    "history": history, "public": {"yes": 0}, "correction": {"yes": 0},
                }
                intent = material_needs(judge, "查旧群聊原话再点评", snapshot, None, None)
                self.assertEqual(intent.history, expected)
                self.assertFalse(intent.public)

    def test_history_only_expands_jev_allowance_and_still_caps_it(self):
        from wxbot_framework.integrations.reply_budget import ReplyBudget, ReplyCallLimit

        for prior_calls in (0, 4, 8):
            with self.subTest(prior_calls=prior_calls):
                budget = ReplyBudget(time.monotonic())
                for _ in range(prior_calls):
                    self.assertGreater(budget.remaining(2, kind="jev"), 0)
                budget.local_research()
                for _ in range(20 - prior_calls):
                    self.assertGreater(budget.remaining(2, kind="jev"), 0)
                with self.assertRaises(ReplyCallLimit):
                    budget.remaining(2, kind="jev")
        ordinary = ReplyBudget(time.monotonic())
        for _ in range(8):
            self.assertGreater(ordinary.remaining(2, kind="jev"), 0)
        with self.assertRaises(ReplyCallLimit):
            ordinary.remaining(2, kind="jev")

    def assert_people_and_words(self, people, swap):
        targets, calls, written, sent, expected, actual_senders = self.run_lookup(people, swap=swap)
        self.assertEqual(len(targets), 2)
        by_person = {call["结果"]["对象"]: call for call in calls}
        self.assertEqual(set(by_person), set(expected))
        self.assertEqual({call["结果"]["人物编号"] for call in calls}, set(targets))
        observed = {}
        for name, (sender, message_id, body) in expected.items():
            call = by_person[name]
            self.assertEqual(call["参数"]["person"], call["结果"]["人物编号"])
            [row] = call["结果"]["消息"]
            self.assertEqual((row["发言人"], row["消息编号"], row["内容"]), (name, message_id, body))
            self.assertEqual(actual_senders[message_id], sender)
            observed[name] = (row["来源编号"], body)
        self.assertEqual(len(written), 1)
        self.assertEqual({row["发言人"]: (row["来源编号"], row["内容"]) for row in written[0]}, observed)
        self.assertEqual(len(sent), 1)
        for name, (_, text) in observed.items():
            self.assertIn(f"{name}说：{text}", sent[0][1])
        self.assertNotIn("旁人", sent[0][1])

    def run_lookup(self, people, *, discover=False, swap=False):
        import test_answer_material as fixtures

        evidence = fixtures.ChatEvidenceTests()
        evidence.setUp()
        try:
            evidence.fixture.members.register("方脸", fixtures.ROOM, "wxid_fang")
            evidence.fixture.members.register("阿青", fixtures.ROOM, "wxid_member")
            evidence.fixture.members.register("旁人", fixtures.ROOM, "wxid_bystander")
            texts = ("我主张先验证接口。", "我主张按整个流程验证。")
            member_text, fang_text = reversed(texts) if swap else texts
            expected = {}
            members = evidence.fixture.members
            for name, sender, body in (("阿青", "wxid_member", member_text),
                                       ("方脸", "wxid_fang", fang_text),
                                       ("旁人", "wxid_bystander", "旁人同样说要验证，却主张改系统。")):
                saved = evidence.fixture.message(body, sender=sender)
                if name != "旁人":
                    expected[name] = (sender, members.message_id(saved), body)
            labels = "和".join(people)
            message = evidence.fixture.message(f"去历史记录查{labels}的争论，详细分析")
            judge = evidence.ctx._jev = Mock()
            judge.choices.return_value = {"scope": {"research": 1}, "history": {"person": 1},
                                          "public": {"yes": 0}, "correction": {"yes": 0}}
            judge.noul.side_effect = lambda state, questions, **options: [0.01] * len(questions)
            targets, calls, written = [], [], []
            model = evidence.ctx._llm = Mock()

            def plan(system, user, **options):
                request = json.loads(user)
                if "当前日期" in request:
                    return {"需要群内资料": True, "人物": list(people), "来源": ["原话"], "答复方式": "常规"}
                if not targets:
                    targets.extend(request["任务"]["已确认的人物"])
                    actions = [{"名称": "search_messages", "参数": {"person": p, "limit": 5,
                                                                  "keywords": ["验证"]}} for p in targets]
                    if discover:
                        actions.insert(0, {"名称": "find_people", "参数": {"name": people[1]}})
                    return {"工具调用": actions}
                calls.extend(request["取材记录"][0])
                return {"完成": True}

            def write(system, user, **options):
                rows, cited = self.prompt_evidence(user)
                if not rows:
                    return "这轮记录没有找到。"
                written.append(rows)
                return "\n".join(f"{row['发言人']}说：{row['内容']}" +
                                 (f"<依据>{row['来源编号']}</依据>" if cited else "") for row in rows)

            model.complete_json.side_effect = plan
            model.complete_text.side_effect = write
            with patch("plugins.mention_chat.turn_intents", return_value=set()):
                evidence._reply(message, message.text)
            actual_senders = {}
            for _, mid, _ in expected.values():
                sender = members.connection().execute(
                    "SELECT sender_id FROM messages WHERE account=? AND room=? AND id=?",
                    (members.account, fixtures.ROOM, mid),
                ).fetchone()
                actual_senders[mid] = sender["sender_id"]
            return targets, calls, written, evidence.fixture.backend.texts, expected, actual_senders
        finally:
            evidence.doCleanups()
            evidence.tearDown()

    def prompt_evidence(self, prompt):
        cited = "【本轮已找到的群聊资料】\n"
        firsthand = "【相关成员原话】\n"
        if cited in prompt:
            return json.loads(prompt.split(cited, 1)[1].splitlines()[0]), True
        if firsthand in prompt:
            rows = json.loads(prompt.split(firsthand, 1)[1].splitlines()[0])
            return [{"发言人": row["name"], "来源编号": row["来源编号"], "内容": row["text"]} for row in rows], False
        return [], False
