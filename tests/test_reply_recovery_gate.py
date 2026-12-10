"""Fences around the real app send entry. Every DB and every receiver here is a fixture."""
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import Mock, patch

import test_image_generation as img
import test_mention_chat as chat
from plugins.mention_chat import Plugin
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.conversation.turns import ConversationTurns, turn_key
from wxbot_framework.conversation.utterance import QA, speak
from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget, ReplyExpired, SEARCH_WALL_SECONDS
from wxbot_framework.integrations.reply_measure import DELIVERY_PURPOSE
from wxbot_framework.messaging.text_receipts import PendingText, TextNotSubmitted


class GateTests(unittest.TestCase):
    def setUp(self):
        self.case = img.ImageGenerationTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.ctx = self.case.ctx
        self.wait = ReplyWait(Mock())
        self.addCleanup(self.wait.close)
        self.message = self.case.message("详细讲一下交叉海", data={"native_message_id":"7001"})
        self.budget = self.wait.accept(self.message,self.ctx,120)
        self.key = turn_key(self.message)

    def pieces(self, outcomes):
        self.calls = []
        outcomes = iter(outcomes)
        def receive(room, part):
            self.calls.append(part)
            result = next(outcomes)
            if isinstance(result,Exception):
                raise result
            return result
        self.enterContext(patch.object(self.case.backend,"send_text",side_effect=receive))
        guard = self.wait._guard(self.wait.jobs[id(self.budget)])
        token = CURRENT.set(self.budget)
        try:
            def submit(part):
                return self.ctx.reply(self.message,part,delivery_guard=guard)
            speak("111112222233333", tier=QA, byte_budget=5, send_at=submit,
                  on_unconfirmed=lambda r,parts: self.wait.keep_text(self.message,self.budget,0,guard,
                                                   tuple((p,False) for p,_ in parts),r))
        finally:
            CURRENT.reset(token)
        return guard

    def resume(self):
        self.wait._resume(self.key,self.wait.saved_texts[self.key])

    def states(self):
        return [tuple(r) for r in self.ctx.members.connection().execute("""SELECT p.ordinal,a.state,p.purpose
            FROM reply_piece_attempts p JOIN outbound_attempts a ON a.id=p.attempt_id ORDER BY a.id""")]

    def test_only_rejected_middle_and_untouched_tail_are_recovered(self):
        self.pieces([True,TextNotSubmitted(),TextNotSubmitted(),True,True])
        self.resume()
        self.assertEqual(self.calls,["11111","22222","22222","22222","33333"])
        self.assertEqual(self.states(),[(0,"submitted","answer"),(1,"not_submitted","answer"),
                         (1,"not_submitted","answer"),(1,"submitted","answer"),(2,"submitted","answer")])

    def test_repeated_reject_has_three_physical_attempts_no_tail(self):
        self.pieces([TextNotSubmitted() for _ in range(3)])
        self.resume()
        self.resume()
        self.assertEqual(self.calls,["11111"]*3)
        self.assertTrue(all(row[1]=="not_submitted" for row in self.states()))

    def test_two_competing_checks_one_tail(self):
        p = PendingText(img.ROOM,"22222",(),time.monotonic())
        self.pieces([True,p,True])
        self.resume()
        self.assertEqual(self.calls,["11111","22222"])
        p.confirm()
        barrier = threading.Barrier(4)
        def check():
            barrier.wait()
            self.resume()
        ts = [threading.Thread(target=check) for _ in range(3)]
        for t in ts:t.start()
        barrier.wait()
        for t in ts:t.join(3); self.assertFalse(t.is_alive())
        self.assertEqual(self.calls,["11111","22222","33333"])
        self.assertEqual(self.states()[-1],(2,"submitted","answer"))

    def test_revoked_anchor_cancels_late_tail(self):
        p = PendingText(img.ROOM,"22222",(),time.monotonic())
        self.pieces([True,p,True])
        self.ctx.members.turns.invalidate_dialogues(img.ROOM,revoked_number="7001")
        p.confirm(); self.resume()
        self.assertEqual(self.calls,["11111","22222"])

    def test_different_revoked_number_does_not_cancel_tail(self):
        p = PendingText(img.ROOM,"22222",(),time.monotonic())
        self.pieces([True,p,True])
        self.ctx.members.turns.invalidate_dialogues(img.ROOM,revoked_number="999")
        p.confirm(); self.resume()
        self.assertEqual(self.calls,["11111","22222","33333"])

    def test_newer_question_cancels_even_after_late_confirmation(self):
        p = PendingText(img.ROOM,"22222",(),time.monotonic())
        self.pieces([True,p,True])
        self.wait.new_question(replace(self.message, text="换个问题",received_at=time.monotonic()))
        p.confirm()
        self.assertNotIn(self.key,self.wait.saved_texts)
        self.assertEqual(self.calls,["11111","22222"])

    def test_saved_chat_tail_ignores_its_own_recovery_command_but_not_other_chat(self):
        self.case.plugin._wait = self.wait
        self.case.plugin.actions = None
        self.case.service.outbound = self.ctx.members.outbound
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                question = self.case.message("@机器人\u2005晚安啦",
                    data={"native_message_id": str(8000 + interrupted),
                          "is_at_self": True, "at_members": ("wxid_robot",)})
                proof = PendingText(img.ROOM,"二组",(),time.monotonic())
                with patch.object(self.ctx._llm, "complete_text", return_value="一组。二组。三组。") as writer, \
                        patch.object(self.case.backend, "send_text", side_effect=[True, proof, True]) as send:
                    with self.assertRaises(RuntimeError):
                        self.case.plugin.on_message(question, self.ctx)
                    if interrupted:
                        self.case.message("有人插话", sender="wxid_other")
                    request = self.case.message("没收到，再发一次")
                    self.assertGreater(self.ctx.members.message_id(request), self.ctx.members.message_id(question))
                    proof.confirm()
                    self.resume()  # 自动核对可能发生在补发请求已落库、尚未分发时。
                    self.case.plugin.on_message(request, self.ctx)
                    self.assertEqual(send.call_count, 2 if interrupted else 3)
                    if not interrupted:
                        self.assertEqual(send.call_args.args[-1], "三组")
                    writer.assert_called_once()

    def test_progress_status_and_answer_are_distinct_in_both_books(self):
        b = CURRENT.set(self.budget)
        try:
            for tag in ("progress","status","answer"):
                t = DELIVERY_PURPOSE.set(tag)
                try:self.ctx.reply(self.message,tag)
                finally:DELIVERY_PURPOSE.reset(t)
                self.assertEqual(self.budget.sent,tag=="answer")
        finally:CURRENT.reset(b)
        receipts = self.ctx.members.connection().execute("SELECT purpose FROM reply_receipt_context ORDER BY receipt_id")
        self.assertEqual([r[0] for r in receipts],["progress","status","answer"])
        self.assertEqual([r[2] for r in self.states()],["progress","status","answer"])

    def test_preparation_write_failure_never_calls_receiver(self):
        import sqlite3
        db = self.ctx.members.connection()
        with db:db.execute("CREATE TRIGGER fail_proof BEFORE INSERT ON reply_piece_attempts BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.pieces([True])
        self.assertEqual(self.calls,[])
        self.assertEqual(self.states(),[])

    def test_projected_question_without_server_number_keeps_source_identity(self):
        raw=self.case.message("先把刚才那条再发一遍，然后告诉我今天几点关门？")
        projected=replace(raw,text="今天几点关门？",source_text=raw.text)
        a=self.ctx.members.conversation_snapshot(raw)
        b=self.ctx.members.conversation_snapshot(projected)
        self.assertEqual((a.anchor_id,b.anchor_id,b.current),(a.anchor_id,a.anchor_id,"今天几点关门？"))
        self.assertGreater(a.anchor_id,0)

    def test_status_after_restart_never_recreates_the_missing_original(self):
        for words in ("没收到，再发一次","重试","再试一次","把刚才那条再发一遍",
                      "我刚没看到，可以重新发一下吗？","刚才的回复能再发我一下吗？",
                      "刚才的回复哪里去了？可以再发一遍吗？","你刚刚发的原文是什么？麻烦再发一下。",
                      "刚刚的回答怎么没了？麻烦再发一遍。","你的回复怎么找不到了？重发一下",
                      "刚刚发到哪里了，我这里没看到，可以再发一遍吗？"):
            plugin = Plugin()
            plugin.members,plugin.room_state = self.ctx.members,None
            plugin._wait = ReplyWait(Mock())
            try:
                m = self.case.message("@机器人 "+words, data={"is_at_self":True,"at_members":("wxid_robot",)})
                with patch.object(plugin,"_reply_turn",side_effect=AssertionError("must not start a new answer")):
                    plugin.on_message(m,self.ctx)
            finally:plugin._wait.close()
        self.assertEqual(len(self.case.backend.texts),11)
        self.assertTrue(all("没有" in body or "未找到" in body for _,body in self.case.backend.texts))
        self.assertFalse(self.case.backend.images)

    def test_frozen_history_source_revocation_fences_recomputed_delivery(self):
        from wxbot_framework.conversation.reply_dependencies import bind_sources
        original=self.case.message("今天走北门。",data={"native_message_id":"8907"})
        mid=self.ctx.members.message_id(original)
        bind_sources(self.budget,self.ctx.members,self.budget.origin[1],None,[{"消息编号":mid}])
        self.ctx.members.turns.invalidate_dialogues(img.ROOM,revoked_number="8907")
        self.budget.recomputed=True
        with self.assertRaises(ReplyExpired), self.budget.delivery():pass

    def test_unknown_turn_classifier_cannot_grant_a_send_and_new_instruction_is_independent(self):
        from wxbot_framework.conversation.recovery_intent import delivery_intent
        self.pieces([False])
        with patch.object(self.ctx.jev,"noul",return_value=[0.99,0.01]):
            self.assertEqual(delivery_intent(self.message,self.ctx,"方便把那个拿给我看看吗",directed=True),"recover")
        with patch.object(self.ctx.jev,"noul",return_value=[0.01,0.99]):
            self.assertEqual(delivery_intent(self.message,self.ctx,"明天早餐供应豆浆吗",directed=True),"new")
        for words in ("把刚才的回答翻译成英文再发给我","解释‘麻烦重发’的意思","我想要一张类似的新图",
                      "几点关门？","刚才那款已经看过，再发三个其他游戏推荐",
                      "之前的邮件重新发送，附件为什么会丢？","别再发刚才那条了，周六几点开门？",
                      "把刚才那段原文翻译成英文","先别补发了，帮我翻译刚才那段原文",
                      "网页上原文是什么意思？","不要发链接推荐三本书","我微信的消息找不到了怎么恢复？",
                      "把刚才讨论的活动安排发一下"):
            self.assertEqual(delivery_intent(self.message,self.ctx,words,directed=True),"new")
        self.assertEqual(self.calls,["11111"])

    def test_composed_clauses_do_not_promote_status_questions_or_silence_new_tasks(self):
        from wxbot_framework.conversation.recovery_intent import delivery_intent
        for subject in ("你的回复哪里去了","刚刚发到哪里了","刚刚的回答怎么没了","你刚才的原文是什么"):
            for request in ("麻烦再发一遍","我没看到，可以重发一下吗","之前那段请再贴一次"):
                with self.subTest(subject=subject,request=request):
                    self.assertEqual(delivery_intent(self.message,self.ctx,subject+"？"+request),"recover")
            for task in ("周日几点开门","附件为什么会丢","再发三个其他游戏推荐","翻译成英文再给我"):
                with self.subTest(subject=subject,task=task):
                    self.assertEqual(delivery_intent(self.message,self.ctx,subject+"？"+task),"new")

    def test_projection_removes_only_the_old_action_and_keeps_quoted_instructions_inert(self):
        from wxbot_framework.conversation.recovery_intent import plan_delivery
        for sep in ("，然后","然后","顺便","；同时"):
            q="我问的是苏州博物馆，先把刚才那条再发一遍"+sep+"告诉我今天几点关门。"
            route,body=plan_delivery(self.message,self.ctx,q,directed=True)
            self.assertEqual(route,"new");self.assertIn("苏州博物馆",body);self.assertIn("几点关门",body)
            self.assertNotIn("再发一遍",body)
        quoted="把「先把刚才那条再发一遍，然后告诉我今天几点关门。」翻译成英文。"
        self.assertEqual(plan_delivery(self.message,self.ctx,quoted,directed=True),("new",""))
        q="我的医保卡不见了，先把刚才那条再发一遍，然后告诉我怎么补办。"
        self.assertIn("我的医保卡不见了",plan_delivery(self.message,self.ctx,q,directed=True)[1])

    def test_image_queries_db_without_owning_job_lock_in_send_and_status_paths(self):
        image=self.case.plugin.image_reply
        original=self.ctx.members.outbound.confirmed_image
        lock_free=[]
        def observed(*args):
            def other_thread():
                can=image._lock.acquire(timeout=0.4)
                lock_free.append(can)
                if can:image._lock.release()
            t=threading.Thread(target=other_thread);t.start();t.join(1.5)
            return original(*args)
        with patch.object(self.ctx.members.outbound,"confirmed_image",side_effect=observed):
            self.case.plugin.on_message(self.case.message("/生图 水彩橘猫"),self.ctx)
            self.case.wait_done()
            q=self.case.message("图好了没")
            image.recent_task(q)
            with patch.object(self.ctx.jev,"noul",return_value=[1.0]):
                image.status(q,self.ctx,"图好了没")
                self.case.wait_done()
        self.assertGreaterEqual(len(lock_free),3)
        self.assertTrue(all(lock_free),lock_free)
        self.assertEqual(len(self.case.backend.images),1)

    def test_search_preserves_writer_time_but_has_real_wall_limit(self):
        clock=[100]
        b=ReplyBudget(100,90,clock=lambda:clock[0])
        with b.searching():
            clock[0]+=60
            self.assertEqual(b.remaining(90),90)
            clock[0]+=SEARCH_WALL_SECONDS+90
            with self.assertRaises(ReplyExpired):b.remaining(1)
