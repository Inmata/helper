"""Replay real mention ingress with isolated DB, a hostile decision, and a recording offline writer."""
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

import test_image_generation as fixture
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.messaging.ordering import MessageWatermarks
from wxbot_framework.sdk import Message

FIRST = "那些卖擦鞋清洗剂什么的到底是不是真学生"
FOLLOW = "那都是干什么的 什么组织来路啊"
ANSWER = "只凭卖清洗剂这件事，看不出他们属于哪个组织。"
BOT, A, B = "wxid_robot", "wxid_question", "wxid_other"


class AddressedAnswer(TestCase):
    def setUp(self):
        f = self.f = fixture.ImageGenerationTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.plugin.aliases = ("a姐",)
        f.plugin.contextual_routing = True
        self.wait = f.plugin._wait = ReplyWait(f.plugin._status)
        self.addCleanup(self.wait.close)
        self.last = None
        self.writes = []
        self.judgments = []
        self.decide = "silent"
        self.number = 0
        capture = MessageWatermarks()
        def dispatch(m):
            self.last = m
            f.plugin.on_message(m, f.ctx)
        self.ingress = MessageIngress(NS(config={}, members=f.members,
            plugins=NS(capture=capture.capture, dispatch=dispatch, is_active=lambda _:False)))
        def choose(state, questions, **kw):
            self.judgments.append(tuple(questions))
            if self.decide == "offline":
                raise RuntimeError("synthetic decision offline")
            return {k:{x:float(x == next((p for p in (self.decide if k=="next" else "",
                           "other","none","no","asset") if p in opts),next(iter(opts))))
                       for x in opts} for k,(_,opts) in questions.items()}
        f.ctx._jev.choices = choose
        def write(system, user, **opts):
            self.writes.append(user)
            return ANSWER
        self.enterContext(patch.object(f.ctx._llm,"complete_text",side_effect=write))
        f.message("@a姐 "+FIRST, sender=A)
        f.message("老骗局了",sender=B)

    def say(self,line,targets=None,sender=A):
        self.number+=1
        data={"native_message_id":str(88200+self.number)}
        if targets is not None:
            data.update(is_at_self=BOT in targets, at_members=targets)
        self.ingress.submit(Message(line, fixture.ROOM, sender_id=sender, session_id=self.f.backend.session_id,
                   sequence=400+self.number, is_group=True, data=data))
        return self.last

    def test_real_words_and_interjection_survive_wrong_silent_even_without_bot_echo(self):
        self.say("@a姐\u2005"+FOLLOW,[BOT])
        self.assertEqual([text.split("\n")[-1] for _,text in self.f.backend.texts],[ANSWER])
        self.assertIn(FOLLOW,self.writes[0]); self.assertIn(FIRST,self.writes[0])
        self.assertIn("老骗局了",self.writes[0])
        self.assertFalse(self.f.backend.images); self.assertFalse(self.f.server.calls)
        self.assertEqual(sum("next" in q for q in self.judgments),1)

    def test_learnt_nicknames_are_scoped_to_room_and_account(self):
        from wxbot_framework.messaging.mentions import at_source,bot_names
        from types import SimpleNamespace
        room="991@chatroom"; other="992@chatroom"; alpha="wxid_alpha"; beta="wxid_beta"
        seen=Message("@仅甲名片\u2005你好",room,sender_id=A,is_group=True,
                     data={"is_at_self":True,"at_members":[alpha]})
        self.assertEqual(at_source(seen,SimpleNamespace(account=alpha)),"structural")
        for acct,here,expect in ((alpha,room,True),(beta,room,False),(alpha,other,False),(beta,other,False)):
            self.assertEqual("仅甲名片" in bot_names(SimpleNamespace(account=acct),here),expect)

    def test_clean_typed_call_keeps_case_and_the_rest_of_the_question(self):
        from wxbot_framework.messaging.mentions import strip_typed_address
        for label in ("a姐","A姐"):
            # One spelling configured, the other typed; initial matching is case insensitive.
            other="A姐" if label=="a姐" else "a姐"
            self.assertEqual(strip_typed_address("@"+label+" 唱《雨爱》",[other])," 唱《雨爱》")
        for raw,expected in (("abc@A姐.com 的地址，@A姐 唱《雨爱》","abc@A姐.com 的地址， 唱《雨爱》"),
                             ('他说“@a姐 过来”；@A姐 唱《雨爱》','他说“@a姐 过来”； 唱《雨爱》'),
                             ('@A姐 解释这句“@a姐 过来”',' 解释这句“@a姐 过来”')):
            self.assertEqual(strip_typed_address(raw,("a姐","A姐")),expected)

    def test_multiple_recipients_and_space_in_unknown_nickname_never_teach_peer_name(self):
        from wxbot_framework.messaging.mentions import learned_aliases
        self.say("@新 昵称\u2005 @小陶\u2005小陶你先答，A姐不用回。",[BOT,B])
        self.assertFalse(self.writes)
        self.assertNotIn("小陶", learned_aliases(fixture.ROOM))
        self.say("@小陶 你觉得呢？")
        self.assertFalse(self.writes)
        self.say("@新 昵称\u2005 @小陶\u2005你们各自觉得呢？",[BOT,B])
        self.assertEqual(len(self.writes),1)
        self.say("@新 昵称\u2005你觉得呢？",[BOT])
        self.assertIn("新 昵称",learned_aliases(fixture.ROOM))

    def test_native_single_recipient_does_not_depend_on_rendered_nickname(self):
        # A room alias with spaces isn't learned as one token; neither case is a
        # reason to discard the real recipient list and guess from the visible text.
        for line in ("@新 的群名片\u2005你怎么想？", "你怎么想？"):
            self.say(line,[BOT])
        self.assertEqual([text.split("\n")[-1] for _,text in self.f.backend.texts],[ANSWER]*2)
        self.say("你怎么想？",[B])
        self.assertEqual(len(self.f.backend.texts),2)

    def test_typed_call_still_answers_once_when_exact_event_reenters(self):
        m=self.say("@a姐 "+FOLLOW)
        self.f.plugin.on_message(m,self.f.ctx)
        self.assertEqual([text.split("\n")[-1] for _,text in self.f.backend.texts],[ANSWER])
        self.assertEqual(len(self.writes),1)

    def test_mentions_used_as_examples_and_other_peoples_mentions_stay_quiet(self):
        self.say("他说：“@a姐 过来。”"); self.say("@小王 你问问 @a姐", [B])
        self.say("那都是干什么的 什么组织来路啊",[],sender=B)
        self.assertFalse(self.f.backend.texts); self.assertFalse(self.writes)

    def test_please_stay_silent_vs_words_that_look_similar(self):
        self.say("@a姐 这条不用回复，等我说完",[BOT])
        self.assertFalse(self.f.backend.texts)
        for text in ("别回避，这到底怎么回事？","别回答错了，具体是哪家？","不要回复英文，请用中文解释"):
            self.say("@a姐 "+text,[BOT])
        self.assertEqual([t.split("\n")[-1] for _,t in self.f.backend.texts],[ANSWER]*3)

    def test_unknown_replay_is_not_a_reason_to_ignore_new_wording_or_replay_old_answer(self):
        self.say("@a姐 那句说得再直白一点。",[BOT])
        self.assertEqual([t.split("\n")[-1] for _,t in self.f.backend.texts],[ANSWER])
        self.assertFalse(self.f.server.calls)
        self.say("@a姐 不要把原文再发一遍",[BOT])
        self.assertEqual(len(self.f.backend.texts),2)  # acknowledgment on the NEW @, not an old replay
        self.assertIn("没有重发原件",self.writes[-1])

    def test_outage_of_decision_or_quoted_instruction_does_not_trigger_media(self):
        self.decide="offline"
        self.say("@a姐 把“立刻发图”翻成英文",[BOT])
        self.assertEqual([t.split("\n")[-1] for _,t in self.f.backend.texts],[ANSWER])
        self.assertFalse(self.f.backend.images); self.assertFalse(self.f.server.calls)

    def test_definite_stop_remains_quiet_and_not_submitted_is_not_delivered(self):
        self.say("@a姐 先别回",[BOT])
        self.assertEqual(len(self.f.backend.texts),0)
        from wxbot_framework.messaging.text_receipts import TextNotSubmitted
        with patch.object(self.f.backend,"send_at_text",return_value=TextNotSubmitted()) as wire:
            self.say("@a姐 那是什么",[BOT])
        self.assertEqual(wire.call_count,1)
        db=self.f.members.connection()
        status=db.execute("SELECT status FROM reply_receipts ORDER BY id DESC LIMIT 1").fetchone()
        self.assertTrue(status); self.assertEqual(status[0],"not_submitted")



    def test_same_wechat_event_recaptured_not_equal_to_a_new_identical_question(self):
        from dataclasses import replace
        m=self.say("@a姐 "+FOLLOW,[BOT])
        self.ingress.submit(replace(m,sequence=6223))
        self.assertEqual(len(self.f.backend.texts),1)
        # In-memory dispatch identities were lost; durable facts still prove a send attempt.
        from plugins.mention_chat.conversation_frame import FrameCache
        self.f.plugin.frame_cache=FrameCache()
        self.ingress.submit(replace(m,sequence=6224))
        self.assertEqual(len(self.f.backend.texts),1)
        self.say("@a姐 "+FOLLOW,[BOT])
        self.assertEqual(len(self.f.backend.texts),2)

    def test_native_address_in_body_email_and_group_invitation(self):
        for msg,ids in [("这个我想问 @a姐\u2005具体怎么判断？",[BOT]),
                        ("@a姐\u2005why@example.test 这种地址是什么意思？",[BOT]),
                        ("@a姐 给同事发 @小王 这样称呼礼貌吗？",[BOT]),
                        ("@a姐 文本里的 @小红 指的是谁？",[BOT]),
                        ("@a姐 @小王 两位都给个意见，谁的说法更靠谱？",[BOT,B]),
                        ("@a姐\u2005@小王\u2005你们俩都来给个看法吧",[BOT,B]),
                        ("@a姐\u2005@小王\u2005你们俩分别怎么看？",[BOT,B])]:
            before=len(self.writes)
            self.say(msg,ids)
            self.assertEqual(len(self.writes)-before,1,msg)
        self.say("@a姐\u2005@小王\u2005这题小王先答，A姐先别说",[BOT,B])
        self.assertEqual(len(self.writes),7)

    def test_deliberate_silence_in_either_clause_but_not_a_cited_phrase(self):
        for text in ("你先听着就好，我问小王。","你不用回答，我只是做个标记。",
                     "先听我说完，暂时不用回答。","我想问小王，你先不用说。"):
            self.say("@a姐 "+text,[BOT])
        self.assertFalse(self.writes)
        for text in ("请解释“先别回”是什么意思？","别画了，说说你为什么这么画",
                     "你不用回答，不过你觉得什么意思？"):
            self.say("@a姐 "+text,[BOT])
        self.assertEqual(len(self.writes),3)

    def test_no_text_does_not_cancel_an_independent_authorized_action(self):
        # The existing judge+action must still run; the fallback has no ability to create.
        def intend(st,qs,**kw):
            values={"next":"create","source":"present","authority":"yes","ref":"none"}
            return {k:{c:float(c == (values.get(k) if values.get(k) in o else
                                next((i for i in ("other","none") if i in o),next(iter(o)))))
                       for c in o} for k,(_,o) in qs.items()}
        self.f.ctx._jev.choices=intend
        with patch.object(self.f.plugin.image_reply,"request") as draw:
            self.say("@a姐 不用回复，直接画一张橙色的猫。",[BOT])
            self.say("@a姐 先不用回复，帮我画一个杯子。",[BOT])
            self.assertEqual(draw.call_count,2)
            self.assertFalse(self.writes)

    def test_recovery_without_copy_explains_current_request_without_disclosing_old_body(self):
        for text in ("重试","再试一次","把刚才的回复原样再发一遍。","刚刚那段答案可以补发一下吗？",
                     "不要把原文再发一遍，听见了吗？","别补发原文了，确认一下。"):
            before=len(self.writes)
            self.say("@a姐\u2005"+text,[BOT])
            self.assertEqual(len(self.writes)-before,1,text)
            self.assertIn("可核实的处理结果",self.writes[-1],text)
            self.assertNotIn(FIRST,self.writes[-1])
            self.assertFalse(self.f.backend.images); self.assertFalse(self.f.server.calls)

    def test_status_on_new_source_does_not_destroy_or_repeat_pending_old_piece(self):
        from wxbot_framework.messaging.text_receipts import PendingText
        from wxbot_framework.conversation.turns import turn_key
        import time
        pending=PendingText(fixture.ROOM,"old answer",(),time.monotonic())
        with patch.object(self.f.backend,"send_at_text",return_value=pending) as old_wire:
            original=self.say("@a姐\u2005"+FOLLOW,[BOT])
        self.assertEqual(old_wire.call_count,1)
        saved=self.wait.saved_texts[turn_key(original)]
        for text in ("把刚才的回复原样再发一遍。","上一条发出去了没、能确认吗？","刚才的回复确实发出去了吗？可以确认吗？"):
            m=self.say("@a姐\u2005"+text,[BOT])
            self.assertIn("先前发送结果不能确定",self.writes[-1],text)
            self.assertIs(self.wait.saved_texts[turn_key(original)],saved)
            self.assertEqual(old_wire.call_count,1)
            last=self.f.members.connection().execute("SELECT source_id FROM reply_receipts ORDER BY id DESC LIMIT 1").fetchone()[0]
            self.assertEqual(last,self.f.members.message_id(m))

    def test_verified_multi_address_defaults_to_answer_but_respects_named_listener(self):
        for question in ("A姐你先说，小王听一下。","这题我问A姐，小王先不用回。",
                         "能帮我评价这几条评论吗？","A姐想请教一下，小王只作见证"):
            before=len(self.writes)
            self.say("@a姐\u2005@小王\u2005"+question,[BOT,B])
            self.assertEqual(len(self.writes)-before,1,question)
        for hold in ("小王先答，A姐先别说。","这题只问小王。","小王你来解释。"):
            self.say("@a姐\u2005@小王\u2005"+hold,[BOT,B])
        self.assertEqual(len(self.writes),4)
