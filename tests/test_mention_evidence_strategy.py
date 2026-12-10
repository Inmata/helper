"""用同一资料改变问题，或保持问题而改变资料和权限。查真实 SQLite 与发送预算。"""
from contextlib import nullcontext
from datetime import timedelta
import json
import logging
import time
from support.observed_reply import observed_reply
import unittest
from unittest.mock import patch

import test_chat_summary as daily
from wxbot_framework.conversation.answer_material import gather_local_material
from wxbot_framework.conversation.context_tools import ContextToolError
from wxbot_framework.conversation.evidence_tools import ConversationEvidence
from wxbot_framework.conversation.person_search import resolve_request
from wxbot_framework.messaging.pacing import TextSendDelay


class StrategyTests(unittest.TestCase):
    setUp = daily.DailySummaryTests.setUp
    tearDown = daily.DailySummaryTests.tearDown
    new_store = daily.DailySummaryTests.new_store
    message = daily.DailySummaryTests.message
    model = daily.DailySummaryTests.model

    def say(self, text, sender=daily.CAT, **kw):
        message = self.message(text, sender=sender, **kw)
        self.store.record(message)
        return message

    def question(self, question="大家最近商量什么？"):
        message = self.say(question, daily.OTHER)
        return ConversationEvidence(self.store, self.knowledge, self.store.conversation_snapshot(message), message, profiles=True)

    def test_full_set_ties_and_order_of_limit_and_filter(self):
        self.say("清空前去北门")
        self.store.clear(daily.ROOM)
        for who, text in [(daily.CAT, "先去北门"), (daily.OTHER, "我提北门"), (daily.CAT, "也可换时间"), (daily.OTHER, "等通知")]:
            self.say(text, who)
        self.say("[合并转发] 北门", data={"context_kind": "forwarded"})
        observed_reply(self.store, daily.ROOM, "北门")
        ev = self.question()
        self.say("提问后北门")
        ev.bounds = {"speaker": "member"}
        ranks = ev.history_stats(group_by="speaker", ranks=1)
        self.assertEqual(ranks["总条数"], 4)
        self.assertEqual([(r["名次"], r["条数"]) for r in ranks["排名"]], [(1, 2), (1, 2)])
        ev.bounds.update(recent=2)
        self.assertEqual(ev.search_messages(keywords=["北门"], order="latest")["匹配总数"], 0)
        ev.bounds = {"speaker": "member", "output_limit": 2}
        hits = ev.search_messages(keywords=["北门"], order="latest", limit=1)
        second = ev.search_messages(cursor=hits["下一页"])
        self.assertEqual([hits["消息"][0]["内容"], second["消息"][0]["内容"]], ["我提北门", "先去北门"])
        self.assertFalse(second["还有更多"])

    def test_single_fact_search_skips_overview_and_limits_actual_reads(self):
        for i in range(25):
            self.say(f"集合地点的第{i}份通知")
        ev = self.question("测试成员定的集合地点在哪？")
        class Plan:
            def complete_json(self, system, user, **kwargs):
                task = json.loads(user)
                if "当前日期" in task:
                    return {"需要群内资料": True, "来源": ["原话"], "人物": ["测试成员"]}
                return {"工具调用": [{"名称": "search_messages", "参数": {"keywords": ["地点"], "limit": 100}}],
                        "取完直接作答": True}
        with patch.object(ev, "overview", side_effect=AssertionError("点查无需全量概况")):
            material = gather_local_material(Plan(), ev, ev.message.text, None, None, guard=nullcontext,
                                             logger=logging.getLogger(), route="定向查找")
        self.assertEqual(len(material.local), 12)
        self.assertEqual(material.coverage["本轮已读条数"], 12)

    def test_full_count_can_answer_digits_with_its_own_evidence(self):
        self.say("橙帽在六号柜", daily.CAT)
        self.say("橙帽在五号柜", daily.OTHER)
        for word, expected in (("橙帽", 1), ("玻璃风铃", 0)):
            with self.subTest(word=word):
                question = f"查测试成员说过多少条含{word}的消息，只答数字。"
                ev = self.question(question)
                ev.history_request = "person"

                class Scope:
                    def complete_json(self, system, user, **options):
                        if "取材记录" in json.loads(user):
                            raise AssertionError("已有完整总数后仍请求工具计划")
                        return {"来源":["原话"], "人物":["测试成员"], "首查总数即可交付":True,
                                "首查":{"工具":"history_stats", "关键词":word}}

                result = gather_local_material(Scope(), ev, question, None, None, guard=nullcontext,
                                               logger=logging.getLogger(), route="定向查找")
                source, = result.local
                self.assertEqual((source["总条数"], source["计数对象"]), (expected, "测试成员"))
                self.assertEqual(result.requested_number(question),
                                 (str(expected), [(str(expected), [source["来源编号"]])]))
                self.assertIsNone(result.requested_number("解释一下这个数字怎么算的"))

    def test_first_history_call_keeps_author_scope_and_can_recover_empty_search(self):
        self.say("橙帽在六号柜", daily.CAT)
        self.say("橙帽在五号柜", daily.OTHER)
        for first_tool, expected_rounds in (("search_messages", 2), ("read_profile", 3)):
            with self.subTest(first_tool=first_tool):
                ev = self.question("查测试成员的群历史，橙帽放在哪儿？")
                ev.history_request = "person"
                reads = []

                class Plan:
                    def complete_json(self, system, user, **options):
                        payload = json.loads(user)
                        if "当前日期" in payload:
                            return {"来源": ["原话"], "人物": ["测试成员"],
                                    "首查": {"工具": first_tool, "关键词": "不存在的词"}}
                        batches = payload["取材记录"]
                        reads.append(len(batches))
                        if len(batches) >= 2:
                            return {"完成": True}
                        word = "橙帽" if batches else "不存在的词"
                        return {"工具调用": [{"名称": "search_messages", "参数": {"keywords": [word]}}]}

                material = gather_local_material(Plan(), ev, ev.message.text, None, None, guard=nullcontext,
                                                 logger=logging.getLogger(), route="定向查找")
                self.assertEqual(len(reads), expected_rounds)
                self.assertEqual([row["内容"] for row in material.local], ["橙帽在六号柜"])

    def test_retained_topic_history_shares_anchor_dates_and_context_with_search(self):
        self.say("北门旧安排", daily.CAT)
        self.now += timedelta(days=45)
        self.say("北门有雨棚", daily.CAT)
        observed_reply(self.store, daily.ROOM, "那就到雨棚下面集合")
        self.store.reset_context(daily.ROOM)
        ev = self.question("以前群里怎么商量集合地点的？")
        self.say("北门后来改造了", daily.CAT)
        self.assertEqual(ev.search_messages(keywords=["北门"], limit=5)["匹配总数"], 0)
        archive = ConversationEvidence(self.store, self.knowledge, ev.snapshot, ev.message, history_request="topic")
        archive.bounds = {"days": 30, "speaker": "any"}
        hits = archive.tools.call("search_messages", keywords=["北门"], limit=5)
        self.assertEqual([r["内容"] for r in hits["消息"]], ["北门有雨棚"])
        self.assertEqual(archive.tools.call("history_stats", keywords=["北门"])["总条数"], 1)
        source = hits["消息"][0]["来源编号"]
        context = archive.tools.call("read_context", source=source, neighbors=2)
        self.assertEqual([r["内容"] for r in context["前后文"]], ["那就到雨棚下面集合"])

    def test_unresolved_subject_or_writer_request_cannot_open_a_person_profile(self):
        ev = self.question("平常也会这样吗？")
        class Plan:
            def complete_json(self, system, user, **kwargs):
                return {"需要群内资料": True, "来源": ["原话"], "人物": [], "答复方式": "人物详析"}
        with patch.object(ev, "overview", side_effect=AssertionError("没有确认人物，不可全群取样")):
            for route in ("按需", "人物详析"):
                material = gather_local_material(Plan(), ev, ev.message.text, None, None,
                                                 guard=nullcontext, logger=logging.getLogger(), route=route)
                self.assertEqual(material.local, ())
                self.assertEqual(bool(material.person_queries), route == "人物详析")
        self.assertFalse(ev.reading.sources)

    def test_spread_pages_and_read_original_past_the_first_fragment(self):
        for days in range(3):
            self.now += timedelta(days=1)
            for n in range(6):
                self.say(f"第{days}天的讨论第{n}句")
        self.say("说"*1100+"最后定案为南门")
        ev = self.question()
        ev.bounds = {"speaker": "member"}
        key = ev.find_people("测试成员")["候选"][0]["人物编号"]
        ev.targets = (key,)
        page = ev.search_messages(person=key, order="spread", limit=3)
        self.assertEqual(len({r["时间"][:10] for r in page["消息"]}), 3)
        following = ev.search_messages(cursor=page["下一页"], limit=1)
        second_part = ev.search_messages(cursor=following["下一页"], limit=2)
        full_page = ev.search_messages(cursor=page["下一页"])
        self.assertEqual([r["消息编号"] for r in following["消息"] + second_part["消息"]],
                         [r["消息编号"] for r in full_page["消息"]])
        self.assertFalse({r["消息编号"] for r in page["消息"]} & {r["消息编号"] for r in following["消息"]})
        hit = ev.search_messages(person=key, keywords=["定案"])["消息"][0]
        self.assertIn("南门", hit["内容"])
        tail = ev.read_context(hit["来源编号"], offset=1100)
        self.assertEqual(tail["焦点"]["内容"], "最后定案为南门")
        self.assertIsNone(tail["下个原文位置"])
        self.assertTrue(all(r["发言人"] == "测试成员" for r in tail["前后文"]))
        focus_only = ev.read_context(hit["来源编号"], offset=1100, neighbors=0)
        self.assertEqual(focus_only["前后文"], [])
        self.assertNotIn("实际回复对象", focus_only)
        with self.assertRaises(ContextToolError):
            ev.search_messages(person="别人", cursor=page["下一页"])

    def test_a_new_namesake_does_not_change_the_first_lookup_of_an_existing_question(self):
        self.say("我的旧原话", "wxid_old", data={"sender_wechat_name": "确实"})
        ev = self.question("确实以前说过什么？")
        self.say("我刚进群", "wxid_new", data={"sender_wechat_name": "确实"})
        self.assertEqual(ev.find_people("确实")["状态"], "唯一")
        self.assertEqual(self.question().find_people("确实")["状态"], "需要消歧")

    def test_a_models_unverified_expansion_of_initials_cannot_identify_someone(self):
        from unittest.mock import Mock
        self.say("只属于测试成员的发言")
        ev = self.question("wck 这人平日里什么路数？")
        model = Mock()
        model.complete_json.return_value = {"需要群内资料":True,"人物":["测试成员"],"来源":["原话"]}
        with patch.object(ev, "_query", side_effect=AssertionError("身份未经核对不得读记录")):
            material = gather_local_material(model,ev,ev.message.text,None,None,guard=nullcontext,logger=logging.getLogger())
        self.assertEqual(material.person_queries[0]["状态"],"未找到人物")
        self.assertFalse(material.local)

    def test_profile_only_counts_every_item_and_reads_within_the_turn_limit(self):
        from test_image_generation import LOCAL_EDITOR
        self.say("之前定北门")
        entity = self.knowledge.member_entity(daily.ROOM, daily.CAT)
        original = self.store.recent_rows(daily.ROOM)[-1]
        with self.store.transaction():
            first = self.knowledge.put(daily.ROOM, entity["id"], "地点", "本人陈述", "北门", sources=[original])
            for n in range(203):
                self.knowledge.put(daily.ROOM, entity["id"], f"准备{n}", "本人陈述", f"带编号{n}的材料", sources=[original])
        self.knowledge.edit(daily.ROOM, first, LOCAL_EDITOR, content="南门")
        ev = self.question("只看测试成员的档案，定在哪里？")
        plan = {"需要群内资料": True, "人物": ["测试成员"], "来源": ["档案", "原话", "总结"]}
        owner = self
        class Planner:
            def complete_json(self, system, user, **kw):
                state = json.loads(user)
                if "当前日期" in state:
                    return plan
                target = next(iter(state["任务"]["已确认的人物"]))
                overview = state["任务"]["可用资料概况"][target]
                owner.assertEqual(set(overview), {"档案"})
                owner.assertEqual(overview["档案"]["有效条目"], 204)
                owner.assertNotIn("search_messages", [t["name"] for t in state["可用工具"]])
                if not state["取材记录"]:
                    return {"工具调用": [{"名称": "read_profile", "参数": {"limit": 100}}]}
                last = state["取材记录"][-1][0]["结果"]
                if last["还有更多"]:
                    return {"工具调用": [{"名称": "read_profile", "参数": {"cursor": last["下一页"]}}]}
                owner.assertEqual(last["返回条数"], 100)
                owner.assertEqual(last["本轮还可新增条数"], 0)
                owner.assertNotIn("下一页", last)
                return {"完成": True}
        with patch.object(ev, "_query", side_effect=AssertionError("仅档案不得读取原话概况")):
            material = gather_local_material(Planner(), ev, ev.message.text, None, resolve_request(ev, ev.message.text),
                                           guard=nullcontext, logger=logging.getLogger())
        self.assertEqual(len(material.local), 100)
        another = self.question("只查档案中的地点")
        manual = another.read_profile("测试成员", topic="地点")["资料"][0]
        self.assertEqual((manual["内容"], manual["当前依据"], manual["原始消息"]), ("南门", "人工修订", []))
        self.assertTrue(any(r["原始消息"] == [original["id"]] for r in material.local))
        ev.bounds = {"recent": 2}
        target = ev.targets[0]
        self.assertEqual(sum(ev._profile(target, counts=True).values()), 2)
        self.assertEqual(ev.read_profile(target, topic="地点")["有效条目"], 0)

    def test_followup_replaces_dates_and_keeps_the_original_person_and_source_restriction(self):
        from types import SimpleNamespace
        from wxbot_framework.conversation.answer_material import interpret_scope
        self.say("本人旧话")
        ev = self.question("那上个月呢？")
        previous = SimpleNamespace(question="只看档案", research_scope={
            "版本": ev.snapshot.generation, "人物": ["测试成员"], "来源": ["read_profile"], "范围": {"recent": 2, "days": 7}})
        class Plan:
            def complete_json(self, system, user, **opts):
                return {"需要群内资料": True, "承接上轮": True, "改动": ["时段"], "人物": [], "来源": ["原话", "档案"],
                        "开始日期": "2026-09-01", "结束日期": "2026-09-30"}
        people, sources, bounds, _, _ = interpret_scope(Plan(), ev.message.text, ev, previous=previous)
        self.assertEqual((people, sources), (["测试成员"], ("read_profile",)))
        self.assertEqual(bounds, {"recent": 2, "date_from": "2026-09-01", "date_to": "2026-09-30"})

    def test_mixed_tools_share_one_allowance_including_future_pages_and_summary(self):
        from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget
        for day in range(30):
            self.now += timedelta(days=1)
            for n in range(5):
                self.say(f"第{day}天的第{n}条记录" + "话"*120)
        entity = self.knowledge.member_entity(daily.ROOM, daily.CAT)
        with self.store.transaction():
            for n in range(130):
                self.knowledge.put(daily.ROOM, entity["id"], f"档案{n}", "本人陈述", f"档案记录{n}" + "档"*120)
        class Planner:
            def complete_json(self, system, user, **kwargs):
                payload = json.loads(user)
                if "当前日期" in payload:
                    return {"需要群内资料":True, "来源":["原话","档案","总结"], "人物":["测试成员"]}
                if not payload["取材记录"]:
                    return {"工具调用":[{"名称":"read_profile", "参数":{"limit":100}},
                                       {"名称":"search_messages", "参数":{"order":"spread","limit":100}}],
                            "取完直接作答":True}
                raise AssertionError("一批取完即可作答，不应再调用规划模型")
        budget = ReplyBudget(time.monotonic())
        token = CURRENT.set(budget)
        try:
            ev = self.question("给新同事介绍一下测试成员")
            material = gather_local_material(Planner(),ev,ev.message.text,None,resolve_request(ev,ev.message.text),
                                             guard=nullcontext,logger=logging.getLogger())
            self.assertEqual(len(material.local),100)
            raw = [r for r in material.local if "消息编号" in r]
            self.assertEqual(len(raw),50)
            self.assertEqual(len({r["时间"][:10] for r in raw}),30)
            self.assertEqual(budget.reading.left,0)
            second = self.question("查一下此前的材料")
            second.bounds = {"message_kind":"chat"}
            second.summarize_in_reply = True
            summary = second.summarize_person("测试成员",all_history=True)
            self.assertEqual(summary["候选条数"],150)
            self.assertTrue({r["消息编号"] for r in summary["消息"]} <= {r["消息编号"] for r in raw})
            self.assertEqual(second.history_stats(person="测试成员")["总条数"],150)
            self.assertEqual(len(budget.reading.sources),100)
        finally:
            CURRENT.reset(token)

    def test_long_cross_date_sample_shares_byte_budget_over_all_days(self):
        for n in range(35):
            self.now += timedelta(days=1)
            self.say(f"第{n}天" + "长记录"*350)
        ev = self.question()
        ev.bounds = {"message_kind":"chat"}
        records = ev.search_messages(person="测试成员",order="spread",limit=100)["消息"]
        self.assertEqual(len(records),35)
        self.assertTrue(all(0 < len(r["内容"]) < r["全文字数"] for r in records))
        self.assertLessEqual(sum(len(r["内容"].encode("utf-8")) for r in records),ev.reading.text_bytes)
        self.assertEqual(len(ev.reading.sources),35)

    def test_one_row_per_day_rotates_between_different_parts_of_the_day(self):
        for day in range(15):
            self.now += timedelta(days=1)
            for slot in range(5):
                self.say(f"当天第{slot}段")
        ev = self.question()
        data = ev.search_messages(person="测试成员", order="spread", limit=15)["消息"]
        self.assertEqual(len({row["时间"][:10] for row in data}), 15)
        self.assertEqual({row["内容"] for row in data}, {f"当天第{n}段" for n in range(5)})

    def test_activity_and_date_samples_answer_different_questions_about_the_same_history(self):
        for day in range(9):
            self.now += timedelta(days=1)
            self.say(f"安静日第{day}天有一次讨论")
        self.now += timedelta(days=1)
        for position in range(91):
            self.say("临时改过一次集合地点" if position == 77 else f"活跃日发言{position}")
        ev = self.question()
        volume = ev.search_messages(person="测试成员", order="volume", limit=10)
        dates = ev.search_messages(person="测试成员", order="spread", limit=10)
        self.assertEqual(len({row["时间"][:10] for row in dates["消息"]}), 10)
        self.assertEqual(sum(row["内容"].startswith("活跃日") for row in volume["消息"]), 9)
        first_ids = {r["消息编号"] for r in volume["消息"]}
        following = ev.search_messages(cursor=volume["下一页"], limit=4)
        self.assertFalse(first_ids.intersection(r["消息编号"] for r in following["消息"]))
        self.assertFalse(any("改过" in r["内容"] for r in volume["消息"] + dates["消息"]))
        hits = ev.search_messages(person="测试成员", keywords=["改过"], limit=2)
        self.assertEqual([row["内容"] for row in hits["消息"]], ["临时改过一次集合地点"])

    def test_named_counts_and_group_comparison_have_different_denominators(self):
        self.say("我的发言")
        for n in range(4):
            self.say(str(n), daily.OTHER)
        ev = self.question()
        target = ev.find_people("测试成员")["候选"][0]["人物编号"]
        ev.targets = (target,)
        ev.bounds = {"speaker":"member","message_kind":"chat"}
        single = ev.history_stats(person=target,group_by="speaker")
        self.assertEqual(single["总条数"],1)
        self.assertNotIn("排名",single)
        ev.bounds["compare_room"] = True
        compared = ev.history_stats(person=target,group_by="speaker")
        self.assertEqual(compared["比较人数"],2)
        self.assertEqual([(r["名次"],r["条数"]) for r in compared["排名"]],[(2,1)])
        self.assertEqual(len(ev.reading.sources),0)

    def test_send_reserve_uses_the_mention_and_each_actual_part(self):
        self.service.text_delay = TextSendDelay(min_seconds=0.2, max_seconds=0.2)
        self.assertGreater(self.ctx.reply_send_seconds("编号"+" R001"*110, "昵称很长的请求人"), 10)
        self.assertGreater(self.ctx.reply_send_seconds("北门", "群友"), 0)

