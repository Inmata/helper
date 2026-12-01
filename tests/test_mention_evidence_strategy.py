"""用同一资料改变问题，或保持问题而改变资料和权限。查真实 SQLite 与发送预算。"""
from contextlib import nullcontext
from datetime import timedelta
import json
import logging
import time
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
        self.store.record_bot_reply(daily.ROOM, "北门")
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
        following = ev.search_messages(cursor=page["下一页"])
        self.assertFalse({r["消息编号"] for r in page["消息"]} & {r["消息编号"] for r in following["消息"]})
        hit = ev.search_messages(person=key, keywords=["定案"])["消息"][0]
        self.assertIn("南门", hit["内容"])
        tail = ev.read_context(hit["来源编号"], offset=1100)
        self.assertEqual(tail["焦点"]["内容"], "最后定案为南门")
        self.assertIsNone(tail["下个原文位置"])
        self.assertTrue(all(r["发言人"] == "测试成员" for r in tail["前后文"]))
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

    def test_profile_only_counts_every_item_pages_to_the_end_and_protects_manual_revision(self):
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
                owner.assertEqual(last["返回条数"], 4)
                return {"完成": True}
        with patch.object(ev, "_query", side_effect=AssertionError("仅档案不得读取原话概况")):
            material = gather_local_material(Planner(), ev, ev.message.text, None, resolve_request(ev, ev.message.text),
                                           guard=nullcontext, logger=logging.getLogger())
        self.assertEqual(len(material.local), 204)
        manual = next(r for r in material.local if r["条目编号"] == first)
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
        people, sources, bounds, _ = interpret_scope(Plan(), ev.message.text, ev, previous=previous)
        self.assertEqual((people, sources), (["测试成员"], ("read_profile",)))
        self.assertEqual(bounds, {"recent": 2, "date_from": "2026-09-01", "date_to": "2026-09-30"})

    def test_send_reserve_uses_the_mention_and_each_actual_part(self):
        self.service.text_delay = TextSendDelay(min_seconds=0.2, max_seconds=0.2)
        self.assertGreater(self.ctx.reply_send_seconds("编号"+" R001"*110, "昵称很长的请求人"), 10)
        self.assertGreater(self.ctx.reply_send_seconds("北门", "群友"), 0)


class CompoundDeliveryTests(unittest.TestCase):
    def test_known_and_missing_prerequisites_with_the_existing_image_worker(self):
        from test_image_generation import ImageGenerationTests
        from wxbot_framework.conversation.tool_router import ActionDecision
        from plugins.mention_chat.reply_actions import task_steps
        f = ImageGenerationTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        steps = task_steps([{"动作": "lookup", "要求": "确定本次活动地点", "依赖": []},
                          {"动作": "text", "要求": "告知活动地点", "依赖": [1]},
                          {"动作": "create", "要求": "制作活动海报", "依赖": [1]}])
        action = ActionDecision("compound", steps=steps)
        def message():
            return f.message("@机器人\u2005查清上次大家最后确定的集合地点，先告诉我地点，再根据这个地点画活动海报", data={"is_at_self": True,
                "at_members": [f.members.account]}, received_at=time.monotonic())
        with patch.object(f.plugin.actions, "intent", return_value=action):
            with patch.object(f.plugin.actions, "lookup", return_value=("", "南门和北门哪一个是最终地点？", None)):
                list(f.plugin._process_message(message(), f.ctx, None))
            self.assertEqual(f.backend.images, [])
            self.assertEqual(len(f.backend.texts), 1)
            self.assertIn("最终地点", f.backend.texts[0][1])
            request = message()
            original = f.ctx._llm.complete_text
            def write(system, user, **kw):
                return "集合地点是南门。" if "最后确定在南门集合" in user else original(system, user, **kw)
            from wxbot_framework.conversation.answer_material import AnswerMaterial
            materials = AnswerMaterial(({"来源编号": "E1", "类别": "群聊统计", "内容": "最后确定在南门集合。"},), ())
            with (patch.object(f.plugin.actions, "lookup", return_value=("最后确定在南门集合。", "", materials)),
                  patch.object(f.ctx._llm, "complete_text", side_effect=write)):
                list(f.plugin._process_message(request, f.ctx, None))
                f.wait_done()
                list(f.plugin._process_message(request, f.ctx, None))
            self.assertEqual(len(f.backend.images), 1)
            self.assertEqual(sum("集合地点是南门。" in body for _, body in f.backend.texts), 1)
            receipts = f.members.connection().execute("""SELECT kind,status FROM reply_receipts WHERE source_id=?""",
                                                    (f.members.message_id(request),)).fetchall()
            self.assertIn(("image", "submitted"), [tuple(r) for r in receipts])
