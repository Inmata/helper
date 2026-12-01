"""人物取材的对象、范围、来源与回复预算。"""
from contextlib import nullcontext
from datetime import timedelta
import json
import logging
import unittest

import test_chat_summary as daily
from wxbot_framework.conversation.answer_material import gather_person_material
from wxbot_framework.conversation.evidence_tools import ConversationEvidence
from wxbot_framework.conversation.person_search import person_tools, resolve_request, search_reply, summary_limit
from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget, ReplyExpired, remaining


class PersonResearchTests(unittest.TestCase):
    setUp = daily.DailySummaryTests.setUp
    tearDown = daily.DailySummaryTests.tearDown
    new_store = daily.DailySummaryTests.new_store
    message = daily.DailySummaryTests.message
    model = daily.DailySummaryTests.model

    def say(self, text, sender=daily.CAT, **kwargs):
        message = self.message(text, sender=sender, **kwargs)
        self.store.record(message)
        return message

    def evidence(self, question, model=None, **data):
        message = self.say(question, daily.OTHER, data=data)
        return ConversationEvidence(self.store, self.knowledge, self.store.conversation_snapshot(message), message,
                                    profiles=True, model=model)

    def test_explicit_summary_covers_all_selected_messages_and_excludes_bystanders(self):
        owner = self
        class Model:
            def complete_json(self, system, user, **options):
                return owner.model(system, user)

        self.now -= timedelta(days=1)
        for number in range(21):
            self.say(f"昨天的本人消息 {number}")
        self.say("旁人的意见", daily.OTHER)
        self.now += timedelta(days=1)
        self.say("今天的本人意见")
        q = "总结测试成员昨天聊的"
        evidence = self.evidence(q, Model())
        self.say("提问后补充")
        request = resolve_request(evidence, q)
        result = gather_person_material(evidence.summary_model, evidence, request, person_tools(q),
                                        guard=nullcontext, logger=logging.getLogger())
        self.assertEqual([r["类别"] for r in result.local], ["聊天总结"])
        self.assertEqual(result.local[0]["覆盖条数"], 21)
        self.assertEqual([unit["text"] for call in self.calls for unit in call["data"]],
                         [f"昨天的本人消息 {n}" for n in range(21)])
        self.assertIn("21条", search_reply(result.person_queries))

    def test_archive_without_a_speaker_account_never_reads_everyones_messages(self):
        from test_image_generation import LOCAL_EDITOR
        path = self.root / "profile.json"
        path.write_text(json.dumps({"groups":{daily.ROOM:[{"name":"木舟","aliases":[],
            "memories":[{"key":"兴趣","kind":"人工确认","content":"常做木船模型。"}]}]}},ensure_ascii=False),encoding="utf-8")
        self.knowledge.import_seed(path)
        entity = self.knowledge.resolve_person(daily.ROOM,"木舟")
        self.knowledge.add_memory(daily.ROOM,entity["id"],"其他兴趣","人工确认","喜欢木工。",LOCAL_EDITOR)
        self.say("其他人昨天去游泳。")
        q = "分析一下木舟"
        evidence = self.evidence(q)
        request = resolve_request(evidence,q)
        result = gather_person_material(None,evidence,request,person_tools(q),guard=nullcontext,logger=logging.getLogger())
        self.assertTrue(any("木船" in r["内容"] for r in result.local))
        self.assertFalse(any("消息编号" in r or "游泳" in r["内容"] for r in result.local))
        self.assertTrue(any(r["状态"]=="没有已确认的发言账号" for r in result.person_queries))

    def test_input_count_reaches_older_records_and_output_sentence_count_does_not_limit_input(self):
        self.now -= timedelta(days=25)
        self.say("较早的第一条")
        self.say("较早的第二条")
        self.now += timedelta(days=25)
        self.say("近期的一条")
        owner = self
        class Model:
            def complete_json(self, system, user, **options):
                return owner.model(system, user)

        q = "把测试成员最近两条发言归纳成一句话"
        e = self.evidence(q, Model())
        result = gather_person_material(e.summary_model, e, resolve_request(e, q), person_tools(q),
                                        guard=nullcontext, logger=logging.getLogger())
        self.assertEqual(result.local[0]["覆盖条数"], 2)
        self.assertEqual([u["text"] for call in self.calls for u in call["data"]], ["较早的第二条", "近期的一条"])
        self.assertIsNone(summary_limit("总结测试成员今天的发言，用3句话说完"))

    def test_react_uses_observation_to_supplement_and_discards_an_unrelated_target(self):
        self.say("我的发言是北门集合。",sender="wxid_former",data={"sender_wechat_name":"树莓"})
        self.say("旁人准备走南门。",daily.CAT)
        q = "你会怎么向新群友介绍树莓？"
        evidence = self.evidence(q)
        calls = []
        class Model:
            def complete_json(self, system, user, **kw):
                state = json.loads(user)
                seen = state["取材记录"]
                calls.append(seen)
                if not seen:
                    return {"工具调用":[{"名称":"read_profile","参数":{}},{"名称":"search_messages","参数":{"person":"测试成员"}}]}
                if len(seen) == 1:
                    return {"工具调用":[{"名称":"search_messages","参数":{}}]}
                return {"完成":True}
        result = gather_person_material(Model(),evidence,resolve_request(evidence,q),person_tools(q),
                                        guard=nullcontext,logger=logging.getLogger())
        self.assertEqual(len(calls),3)
        self.assertEqual(calls[1][0][0]["结果"]["状态"],"没有可用档案资料")
        self.assertIn("无效",calls[1][0][1]["结果"]["状态"])
        self.assertEqual([r["内容"] for r in result.local],["我的发言是北门集合。"])

    def test_short_profile_followup_keeps_the_prior_person(self):
        self.say("测试成员最近怎么都不怎么说话了",daily.OTHER)
        q = "他的档案里都记了什么？"
        evidence = self.evidence(q)
        request = resolve_request(evidence,q)
        self.assertTrue(request.from_context)
        self.assertEqual([evidence.people[k]["name"] for k in request.targets],["测试成员"])
        self.assertEqual(person_tools(q),("read_profile",))

    def test_two_sources_do_not_turn_conflicting_person_clues_into_two_targets(self):
        self.say("测试成员的原话")
        self.say("另一人的原话", sender="wxid_two", data={"sender_wechat_name":"第二位"})
        q = "结合测试成员的档案和本人发言分析他"
        e = self.evidence(q, at_members=[self.store.account, "wxid_two"])
        self.assertEqual(resolve_request(e, q).issue["状态"], "需要消歧")
        self.assertEqual(e.records, {})

    def test_distinguishes_member_requests_from_quoted_text_and_group_scope(self):
        from unittest.mock import Mock
        for q in ("总结这篇文章","分析一下这段代码"):
            with self.subTest(q=q):
                e = self.evidence(q,quote={"ref_type":"1","chatusr":daily.CAT,"text":"一篇文章"})
                self.assertIsNone(resolve_request(e,q))
        q = "总结全群昨天聊的"
        self.assertIsNone(resolve_request(self.evidence(q),q))
        q = "总结陌生人昨天聊的"
        e = self.evidence(q)
        self.assertEqual(resolve_request(e,q).issue["状态"],"未找到人物")
        q = "只按测试成员自己的聊天记录分析"
        self.assertFalse(person_tools(q))
        self.assertIsNotNone(resolve_request(self.evidence(q,Mock()),q))

    def test_nested_summary_cannot_spend_the_final_reply_budget(self):
        budget = ReplyBudget(0,90,clock=lambda:0)
        token = CURRENT.set(budget)
        try:
            until = budget.local_research()
            self.assertEqual(budget.deadline,220)
            with budget.work("查人物资料",until,reserve_llm=2):
                for _ in range(5):
                    remaining(45,kind="llm")
                with self.assertRaises(ReplyExpired):
                    remaining(45,kind="llm")
            for _ in range(2):
                self.assertGreater(remaining(45,kind="llm"),0)
        finally:
            CURRENT.reset(token)

    def test_delayed_research_gets_time_once_and_cannot_revive_an_expired_reply(self):
        now = [41]
        budget = ReplyBudget(0, 90, clock=lambda: now[0])
        self.assertEqual(budget.local_research(), 145)
        now[0] = 70
        self.assertEqual(budget.local_research(), 145)
        self.assertEqual((budget.deadline, budget.answer_until), (250, 225))
        now[0] = 91
        expired = ReplyBudget(0, 90, clock=lambda: now[0])
        with self.assertRaises(ReplyExpired):
            expired.local_research()
