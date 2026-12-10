"""Helper 入口和真实 SQLite；发送端替身，不加载微信、不调用模型。"""
import json
import sqlite3
from contextlib import closing
import unittest
from pathlib import Path
from unittest.mock import Mock
from types import SimpleNamespace
from time import monotonic
from support.recyclable_tempdir import RecyclableTemporaryDirectory

from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.conversation.members import MemberStore
from wxbot_framework.conversation.outbound import native_key
from wxbot_framework.messaging.delivery import ServiceFacade
from wxbot_framework.messaging.message import Message, VoiceSubmission
from wxbot_framework.messaging.text_receipts import RecentTextSubmissions, TextNotSubmitted
from wxbot_framework.plugin_engine.context import PluginContext
from wxbot_framework.recent_images import RecentImages

R, S, A, U = "12345@chatroom","23456@chatroom","wxid_bot","wxid_member"
N, M = "18446744073709551615","18446744073709551614"
T = "12345678-abcd-4123-8abc-123456789abc"
NATIVE_SESSION = "12345678abcd41238abc123456789abc"


class Scenarios(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".runtime" / "tests"
        scratch.mkdir(parents=True,exist_ok=True)
        temp = RecyclableTemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.cfg = self.base / "members.json"
        self.cfg.write_text(json.dumps({"history_enabled":True,"database_file":"local.db","groups":{R:[],S:[]}}))
        self.seq = 0
        self.start()

    def start(self, account=A):
        self.m = MemberStore(self.cfg, account)
        self.addCleanup(self.m.close)
        self.backend = Mock(session_id="offline")
        self.backend.send_text.return_value = self.backend.send_image.return_value = self.backend.send_at_text.return_value = True
        self.backend.send_voice.return_value = VoiceSubmission(T)
        self.service = ServiceFacade(text_delay={"enabled":False})
        self.service.bind(self.backend)
        self.ctx = PluginContext("offline",{},self.service,{"group.image.send","voice.send"},member_store=self.m)
        plugins = Mock()
        plugins.capture.side_effect = lambda v:v
        self.ingress = MessageIngress(SimpleNamespace(config={"chat_allowlist":[R,S]},members=self.m,plugins=plugins))
        self.images = RecentImages()
        self.images.bind_observer(self.m)

    def group(self,text,*,room=R,sender=U,n="",kind=1,seq=None,session="offline",**data):
        self.seq += 1
        msg = Message(text,room,sender_id=sender,is_group=True,is_self=sender == self.m.account,
                      type=kind,sequence=seq or self.seq,session_id=session,
                      data=dict(native_message_id=n,dispatch_to_plugins=False,**data))
        self.ingress.submit(msg)
        return msg

    def sql(self,query,*params):
        return [tuple(v) for v in self.m.connection().execute(query,params)]

    def attempts(self):
        return self.sql("SELECT kind,state,native_id,body FROM outbound_attempts WHERE account=? ORDER BY id",self.m.account)

    def history(self,room=R):
        return [(r["text"],r["context_message_id"],r["bot_generated"]) for r in
                self.m.recent_rows(room,include_bot=True,context=True)]

    def test_submit_without_echo_not_in_history_no_retry_on_restart(self):
        self.ctx.reply(self.group("你收到了吗？"),"收到")
        self.assertEqual(self.attempts(),[("text","submitted","","收到")])
        self.assertEqual(self.sql("SELECT status FROM reply_receipts"),[("submitted",)])
        self.assertEqual(self.history(),[("你收到了吗？",None,0)])
        self.m.close(); self.start()
        self.assertEqual(self.attempts()[0][1],"submitted")
        self.backend.send_text.assert_not_called()

    def test_manual_same_text_does_not_confirm_but_observed_number_is_saved(self):
        tracker = RecentTextSubmissions()
        pending = tracker.add(R,"收到",[],monotonic(),{})
        self.backend.send_text.return_value = pending
        self.ctx.reply(self.group("A申请"),"收到")
        tracker.echo(R,"收到",[])
        self.group("收到",sender=A,n=N,bot_generated=True)
        self.assertFalse(pending.confirmed)
        self.assertEqual(self.attempts(),[("text","unknown","","收到")])
        self.assertEqual(self.history()[-1],("收到",N,0))
        self.assertEqual(self.sql("SELECT status FROM reply_receipts"),[("unconfirmed",)])

    def test_two_identical_sentences_and_duplicate_reversed_echoes(self):
        self.ctx.send_text(R,"收到"); self.ctx.send_text(R,"收到")
        self.group("收到",sender=A,n=M,bot_generated=True)
        self.group("收到",sender=A,n=N,bot_generated=True)
        self.group("收到",sender=A,n=M,bot_generated=True)
        self.assertEqual(self.history(),[("收到",M,0),("收到",N,0)])
        self.assertEqual([v[2] for v in self.attempts()],["",""])
        self.assertEqual(self.backend.send_text.call_count,2)

    def test_observed_before_submit_then_replay(self):
        self.group("明早见",sender=A,n=N)
        self.ctx.send_text(R,"明早见")
        self.group("明早见",sender=A,n=N)
        self.assertEqual(self.history(),[("明早见",N,0)])
        self.assertEqual(self.attempts(),[("text","submitted","","明早见")])

    def test_no_number_and_missing_quote_number_may_not_fall_back_to_text(self):
        self.group("收到",sender=A)
        anchor=self.group("这句是谁说的？")
        snap=self.m.conversation_snapshot(anchor)
        self.assertEqual(self.m.reference_chain(snap,N,"收到"),())
        self.assertEqual([v["text"] for v in self.m.reference_chain(snap,"","收到")],["收到"])
        self.assertIsNone(self.history()[0][1])

    def test_same_event_supplies_number_later_not_second_message(self):
        self.group("好了",sender=A,seq=50)
        self.group("好了",sender=A,n=N,seq=50)
        self.assertEqual(self.history(),[("好了",N,0)])

    def test_isolated_room_account_and_clear_then_replay(self):
        self.group("甲群",sender=A,n=N)
        self.group("乙群",room=S,sender=A,n=N)
        self.m.reset_context(R)
        self.group("甲群",sender=A,n=N)
        self.assertEqual(self.history(),[])
        self.assertEqual(self.history(S),[("乙群",N,0)])
        self.m.close(); self.start("wxid_other")
        self.group("另一账号",sender="wxid_other",n=N)
        self.assertEqual(self.history(),[("另一账号",N,0)])

    def test_crash_after_entering_and_before_returning_from_send_unknown_not_replayed(self):
        def stop(*args):
            # 用另一条独立数据库连接检查：发送函数运行前，记录已提交到磁盘。
            with closing(sqlite3.connect(self.m.path)) as reader:
                self.assertEqual(reader.execute("SELECT state FROM outbound_attempts").fetchone(),("unknown",))
            raise OSError("连接中断")
        self.backend.send_text.side_effect=stop
        with self.assertRaises(OSError):
            self.ctx.reply(self.group("给大家报个到"),"我到了")
        self.m.close(); self.start()
        self.assertEqual(self.attempts(),[("text","unknown","","我到了")])
        self.backend.send_text.assert_not_called()
        self.assertNotIn("我到了",[v[0] for v in self.history()])

    def test_proven_not_submitted_can_retry_once(self):
        self.backend.send_text.side_effect=[TextNotSubmitted("未进队"),True]
        self.ctx.send_text(R,"开饭")
        self.assertEqual([v[1] for v in self.attempts()],["not_submitted","submitted"])
        self.assertEqual(self.history(),[])

    def test_same_file_twice_two_observed_numbers_cannot_bind_requests_by_digest(self):
        p=self.base/"cat.png"; p.write_bytes(b"offline fixture")
        self.ctx.reply_image(self.group("A申请"),p)
        self.ctx.reply_image(self.group("B申请"),p)
        for n in (N,M,N):
            self.images.sent(R,A,p,svrid=n)
        self.assertEqual(self.sql("SELECT native_id FROM observed_events WHERE kind='image' ORDER BY id"),[(N,),(M,)])
        self.assertEqual([v[2] for v in self.attempts()],["",""])
        self.assertEqual([v[0] for v in self.sql("SELECT source_id FROM outbound_attempts ORDER BY id")],[1,2])
        self.m.close(); self.start()
        self.assertEqual(self.images.quoted(R,svrid=N,members=self.m).path,str(p))
        self.assertIsNone(self.images.quoted(R,svrid="99999999",md5=__import__("hashlib").md5(p.read_bytes()).hexdigest(),members=self.m))

    def quote(self,n=N,kind="34",sender=A):
        return dict(ref_type=kind,chatusr=sender,fromusr=R,svrid=n,voice_client_id=T)

    def test_voice_reference_needs_type_sender_and_token_then_keeps_exact_number(self):
        self.ctx.reply_voice(self.group("在哪集合？"),"voice.fixture",transcript="南门集合")
        self.group("错类型",quote=self.quote(kind="1"))
        self.group("别人发的",quote=self.quote(sender=U))
        self.assertEqual(self.attempts()[0][1:3],("submitted",""))
        self.group("刚才说哪里？",quote=self.quote())
        self.assertEqual(self.attempts()[0][1:3],("observed",N))
        self.assertEqual(self.m.context_text(R,N),"南门集合")
        self.assertEqual(self.sql("SELECT typeof(native_id) FROM outbound_attempts"),[("text",)])

    def test_voice_reference_first_then_submit_or_reset(self):
        self.group("刚才说哪里？",quote=self.quote())
        self.ctx.reply_voice(self.group("集合"),"voice.fixture",transcript="南门集合")
        self.assertEqual(self.m.context_text(R,N),"南门集合")
        self.m.reset_context(R)
        self.ctx.reply_voice(self.group("再说一次"),"voice.fixture",transcript="北门集合")
        self.group("重放旧引用",quote=self.quote())
        self.assertEqual(self.attempts()[-1][1:3],("submitted",""))
        self.assertEqual(self.m.context_text(R,N),"")

    def test_number_validation_never_turns_local_sequence_or_float_into_server_number(self):
        self.assertEqual(native_key(int(N)),N)
        for invalid in ("0",-1,True,1.0,2**64,"1e10","９９",T,"id:123",""):
            with self.subTest(invalid=invalid): self.assertEqual(native_key(invalid),"")

    def test_corrupt_claims_revoke_transcript_in_both_directions(self):
        token2 = "87654321-dcba-4123-8abc-123456789abc"
        self.ctx.reply_voice(self.group("哪扇门？"),"fixture.voice",transcript="南门集合")
        self.group("第一条引用",quote=self.quote())
        self.assertEqual(self.m.context_text(R,N),"南门集合")
        self.group("另一记录称这是别条语音",quote={**self.quote(),"voice_client_id":token2})
        self.assertEqual(self.attempts()[0][1:3],("conflict",""))
        self.assertEqual(self.m.context_text(R,N),"")
        self.group("同一凭证又标了另一编号",quote=self.quote(n=M))
        self.assertEqual(self.attempts()[0][1:3],("conflict",""))
        self.assertEqual(self.sql("SELECT native_id FROM observed_events WHERE kind='voice' ORDER BY id"),[(N,),(M,)])

    def test_real_number_in_delayed_report_confirms_submission_only(self):
        tracker=RecentTextSubmissions(); p=self.base/"report.json"
        pending=tracker.add(R,"收到",[],monotonic(),{"report_path":str(p)})
        self.backend.send_text.return_value = pending
        self.ctx.reply(self.group("看到请回复"),"收到")
        self.assertEqual(self.attempts()[0][1],"unknown")
        p.write_text(json.dumps(dict(completion_success=True,target=R,text="收到")))
        pending.check_report()
        self.assertEqual(self.attempts()[0][1:3],("submitted",""))
        self.assertEqual(self.sql("SELECT status FROM reply_receipts"),[("submitted",)])
        self.assertNotIn("收到",[r[0] for r in self.history()])

    def test_server_text_number_follows_exact_send_and_keeps_same_wording_distinct(self):
        tracker = RecentTextSubmissions()
        for index, number in enumerate((N, M), start=1):
            path = self.base / f"send-{index}.json"
            ack = path.with_name(path.name + ".server.json")
            ticket = tracker.add(R, "就是这个", [], monotonic(), {
                "success": True, "report_path": str(path), "report": {"local_id": index}
            }, watch_server=True, preserve_report=True)
            self.backend.send_text.return_value = ticket
            self.ctx.reply(self.group("这条确认了吗？"), "就是这个")
            self.assertTrue(ticket)
            self.assertEqual(self.attempts()[-1][1:3], ("submitted", ""))
            ack.write_text(json.dumps({"local_id": index + 1, "server_id": number}))
            tracker.check_reports(force=True)
            self.assertEqual(self.attempts()[-1][1:3], ("submitted", ""))
            ack.write_text(json.dumps({"local_id": index, "server_id": number}))
            tracker.check_reports(force=True)
            self.assertEqual(self.attempts()[-1][1:3], ("observed", number))
        self.assertCountEqual([v for v in self.history() if v[0] == "就是这个"],
                              [("就是这个", N, 1), ("就是这个", M, 1)])

    def test_server_text_ack_after_clear_cannot_restore_old_chat(self):
        p = self.base / "old.json"
        ticket = RecentTextSubmissions().add(R, "收到", [], monotonic(), {
            "success": True, "report_path": str(p), "report": {"local_id": 9},
        }, watch_server=True, preserve_report=True)
        self.backend.send_text.return_value = ticket
        self.ctx.reply(self.group("需要回答"), "收到")
        self.m.reset_context(R)
        p.with_name(p.name + ".server.json").write_text(json.dumps({"local_id": 9, "server_id": N}))
        ticket.check_report()
        self.assertEqual(self.attempts()[0][1:3], ("submitted", ""))
        self.assertNotIn("收到", [row[0] for row in self.history()])

    def test_same_path_late_image_after_reset_never_resurrects(self):
        p=self.base/"drawn.png"; p.write_bytes(b"offline")
        self.images.sent(R,A,p,svrid=N)
        self.m.reset_context(R)
        self.images.sent(R,A,p,svrid=N)
        self.assertIsNone(self.images.quoted(R,svrid=N,members=self.m))
        self.assertEqual(self.images.preceding(R,before=monotonic(),within=90),())
        self.assertEqual(self.sql("SELECT path,md5 FROM observed_events WHERE kind='image'"),[("","")])

    def test_exact_pending_image_can_be_waited_on_while_unknown_id_never_aliases(self):
        p=self.base/"ready.png"; p.write_bytes(b"offline")
        data=dict(chat_id=R,sender_id=U,native_message_id=N,image_status="pending")
        self.images.note(data)
        record=self.images.quoted(R,svrid=N,members=self.m)
        self.assertEqual(record.status,"pending")
        self.images.note({**data,"image_status":"ready","image_path":str(p)})
        self.assertEqual(self.images.wait(record,0).path,str(p))
        self.assertIsNone(self.images.quoted(R,svrid=M,members=self.m))

    def test_preparation_failure_prevents_send_then_recovery(self):
        with self.m.transaction() as db:
            db.execute("CREATE TRIGGER stop BEFORE INSERT ON outbound_attempts BEGIN SELECT RAISE(ABORT,'stop'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            self.ctx.send_text(R,"这条不能发")
        self.backend.send_text.assert_not_called()
        with self.m.transaction() as db: db.execute("DROP TRIGGER stop")
        self.ctx.send_text(R,"恢复后能发")
        self.assertEqual(self.backend.send_text.call_count,1)
        self.assertEqual(self.attempts(),[("text","submitted","","恢复后能发")])

    def test_exact_request_proof_plus_echo_not_just_submission_confirms_text_and_parent(self):
        from wxbot_framework.messaging.message import IdentifiedSubmission
        self.backend.send_text.return_value=IdentifiedSubmission("text",N)
        root=self.group("几号去？")
        self.ctx.reply(root,"第二天")
        self.assertEqual(self.attempts()[0][1],"submitted")
        self.group("第二天",sender=A,seq=50,session=NATIVE_SESSION)
        self.group("第二天",sender=A,n=N,seq=50,session=NATIVE_SESSION)
        self.assertEqual(self.history()[-1],("第二天",N,1))
        follow=self.group("是周六吗？")
        chain=self.m.reference_chain(self.m.conversation_snapshot(follow),N,"")
        self.assertEqual([row["text"] for row in chain],["几号去？","第二天"])
        with self.m.transaction() as db:
            db.execute("PRAGMA user_version=0")
        self.m.close()
        self.start()
        self.assertIn(("第二天",N,1),self.history())

    def test_self_message_is_context_not_permission(self):
        from plugins.mention_chat.conversation_frame import has_anchor,build_scene
        self.ctx.reply(self.group("放首歌"),"想听哪首？")
        self.group("想听哪首？",sender=A,n=N,bot_generated=True)
        follow=self.group("《第一天》")
        self.assertTrue(has_anchor(self.m,follow,None))
        scene=build_scene(self.m,follow,self.m.conversation_snapshot(follow),follow.text,None)
        self.assertIsNotNone(scene)
        self.assertFalse(scene.explicit)
        self.assertEqual(scene.state["机器人此前确实交付的轮次"],[])
        line=next(row for row in scene.state["按真实顺序的群内原话"] if row["原话"]=="想听哪首？")
        self.assertIn("不确定",line["发言人"])

    def test_real_process_exit_before_or_after_fake_handoff_no_restart_resend(self):
        import subprocess,sys
        script = '''
import os,sys
from pathlib import Path
from wxbot_framework.conversation.members import MemberStore
from wxbot_framework.messaging.delivery import ServiceFacade
cfg,flag,when=sys.argv[1:]
m=MemberStore(cfg,'wxid_bot'); service=ServiceFacade(text_delay={'enabled':False}); service.outbound=m.outbound
class Sender:
 session_id='cutoff'
 def send_text(self,*args):
  Path(flag).write_text('once')
  os._exit(73)
service.bind(Sender())
if when=='before':
 prepare=m.outbound.prepare
 def cut(*args):
  prepare(*args)
  os._exit(73)
 m.outbound.prepare=cut
service.send_text('12345@chatroom','马上来')
'''
        self.m.close()
        for when in ("before","after"):
            with self.subTest(when=when):
                flag=self.base/when
                done=subprocess.run([sys.executable,"-B","-c",script,str(self.cfg),str(flag),when],
                                     cwd=Path(__file__).resolve().parents[1],timeout=10)
                self.assertEqual(done.returncode,73)
                self.assertEqual(flag.exists(),when=="after")
                self.start()
                self.assertEqual(self.attempts()[-1],("text","unknown","","马上来"))
                self.assertEqual(self.history(),[])
                self.backend.send_text.assert_not_called()
                self.m.close()

    def test_two_numbers_same_local_counter_are_two_facts_room_and_sender_scoped(self):
        self.group("收到",sender=A,seq=99,n=N)
        self.group("收到",sender=A,seq=99,n=M)
        self.group("另一个群也说收到",room=S,sender=A,seq=99,n=N)
        self.assertEqual(self.history(),[("收到",N,0),("收到",M,0)])
        self.assertEqual(self.history(S),[("另一个群也说收到",N,0)])
        self.m.close(); self.start()
        self.assertEqual(len(self.history()),2)

    def test_hard_clear_then_first_real_number_for_old_event_does_not_restore_it(self):
        self.group("清空前的原话",sender=A,seq=77)
        self.m.clear(R)
        self.group("清空前的原话",sender=A,seq=77,n=N)
        self.group("清空前的原话",sender=A,seq=77,n=N)
        self.assertEqual(self.history(),[])
        self.assertEqual(self.sql("SELECT native_id FROM observed_events"),[(N,)])

    def test_existing_legacy_bot_reply_is_not_represented_as_verified(self):
        from wxbot_framework.conversation.authorship import ACCOUNT, quote_role
        from wxbot_framework.conversation.evidence_tools import ConversationEvidence
        self.m.rollover()
        with self.m.transaction() as db:
            db.execute("PRAGMA user_version=0")
            db.execute('''INSERT INTO messages(account,room,sender_id,text,received_at,session_id,sequence,
                is_self,bot_generated) VALUES(?,?,?,?,?,'bot-reply',0,1,1)''',(A,R,A,"旧版只收到提交",self.m.now().isoformat()))
            db.execute('''INSERT INTO messages(account,room,sender_id,text,received_at,session_id,sequence,
                is_self,bot_generated,context_message_id) VALUES(?,?,?,?,?,?,1,1,1,?)''',
                       (A,R,A,"旧版看到本账号发言",self.m.now().isoformat(),NATIVE_SESSION,N))
            db.executemany('''INSERT INTO messages(account,room,sender_id,text,received_at,session_id,sequence,
                is_self,bot_generated,context_kind) VALUES(?,?,?,?,?,?,0,1,1,?)''',
                [(A,S,sender,text,self.m.now().isoformat(),session,kind) for sender,text,session,kind in (
                    (A,"语音",NATIVE_SESSION,"voice"),(A,"非原生","imported",""),(U,"其他账号",NATIVE_SESSION,""))])
        self.m.close()
        self.start()
        current = self.group("你之前说了什么")
        snapshot = self.m.conversation_snapshot(current)
        evidence = ConversationEvidence(self.m,None,snapshot,current)
        self.assertEqual(evidence.search_messages(speaker="bot",limit=10)["消息"],[])
        self.assertEqual(quote_role(self.m,R,{"chatusr":A,"svrid":N},snapshot.anchor_id),ACCOUNT)
        history = evidence.search_messages(speaker="any",limit=10)["消息"]
        self.assertEqual([row["内容"] for row in history],["旧版看到本账号发言"])
        self.assertEqual(self.sql("SELECT bot_generated FROM messages WHERE room=? ORDER BY id",S),[(1,),(1,),(1,)])
        self.assertEqual(self.sql("PRAGMA user_version"),[(1,)])
        self.assertEqual(self.sql("SELECT count(*) FROM messages WHERE text='旧版只收到提交'"),[(1,)])

    def test_member_image_can_finish_downloading_but_cannot_return_after_clear(self):
        path = self.base / "member-picture.png"
        path.write_bytes(b"offline picture")
        digest = "a"*32
        self.group("图片",kind=3,n=N,seq=90,image_status="pending")
        def ready(number):
            self.group("图片",kind=3,n=number,seq=90,image_status="ready",
                       image_path=str(path),image_metadata={"md5":digest})
        ready(N)
        self.assertEqual(self.images.quoted(R,md5=digest,members=self.m).path,str(path))
        self.m.clear(R)
        ready(N)
        ready("")
        self.assertIsNone(self.images.quoted(R,md5=digest,members=self.m))
        self.assertEqual(self.sql("SELECT native_id,path FROM received_images"),[])

    def test_daily_clear_expires_member_picture_md5_lookup(self):
        from datetime import timedelta
        now = self.m.now()
        self.m._clock = lambda: now
        self.m.daily_clear = True
        path = self.base / "member-picture.png"
        path.write_bytes(b"offline picture")
        digest = "a"*32
        self.group("图片",kind=3,n=N,image_status="ready",
                   image_path=str(path),image_metadata={"md5":digest})
        self.assertIsNotNone(self.images.quoted(R,md5=digest,members=self.m))
        now += timedelta(days=1)
        self.assertIsNone(self.images.quoted(R,md5=digest,members=self.m))

    def test_unknown_self_message_can_be_seen_but_is_not_evidence_for_learning(self):
        from wxbot_framework.memory.worker import MemoryWorker
        from wxbot_framework.memory.knowledge import KnowledgeStore
        kb=KnowledgeStore(self.m); kb.initialize(); self.ctx.send_text(R,"我喜欢用红色")
        self.group("我喜欢用红色",sender=A,n=N,bot_generated=True)
        model=Mock()
        worker=MemoryWorker(kb,model)
        worker.process(R,kb.batch(R))
        model.complete_json.assert_not_called()
        row=self.m.today_group_snapshot(R).messages[-1]
        self.assertEqual(row["text"],"我喜欢用红色")
        self.assertIn("无法区分",row["speaker_name"])
