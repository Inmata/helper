"""Release boundary tests: packet-only speaker tags, scoped context floors and real SQLite."""
import unittest
from unittest.mock import Mock
from test_learning_proposal import LearningProposalTests as Base, ROOM, CAT, memory, response
from wxbot_framework.memory.worker import MemoryWorker

class ReleaseBoundary(unittest.TestCase):
    setUp,tearDown,new_store,message,record,model=Base.setUp,Base.tearDown,Base.new_store,Base.message,Base.record,Base.model
    def check_label(self, content):
        text='我整理邮票一律用无酸卡套。'
        i=self.record(text);item=memory([i],content,key='邮票',receipts=[text])
        MemoryWorker(self.knowledge,Mock(complete_json=Mock(return_value=response(item)))).process(ROOM,self.knowledge.batch(ROOM))
        return [r['content'] for r in self.knowledge.search(ROOM,'邮票')]

    def test_verified_sender_prefix_only(self):
        self.assertEqual(self.check_label('P1整理邮票一律用无酸卡套。'),['整理邮票一律用无酸卡套。'])
    def test_wrong_sender_prefix_rejected(self):
        self.assertEqual(self.check_label('P11整理邮票一律用无酸卡套。'),[])
    def test_prefix_does_not_bypass_value_check(self):
        self.assertEqual(self.check_label('P1每次整理20张邮票，一律用无酸卡套。'),[])
    def test_earlier_cannot_cross_reset(self):
        old=self.record('过去的私人安排',sequence=1)
        self.store.reset_context(ROOM)
        new=self.record('我整理邮票一律用无酸卡套。',sequence=2)
        from wxbot_framework.memory.receipts import prior
        rows=self.knowledge.batch(ROOM)
        self.assertEqual(prior(self.knowledge,ROOM,[r for r in rows if r['id']==new]),[])
    def test_earlier_cannot_cross_person_learning_floor(self):
        old=self.record('过去的私人安排',sequence=1)
        e=self.knowledge.member_entity(ROOM,CAT)
        with self.knowledge.database.transaction() as db:db.execute("UPDATE knowledge_entities SET epoch=epoch+1,learning_floor=? WHERE id=?",(old,e['id']))
        new=self.record('我整理邮票一律用无酸卡套。',sequence=2)
        from wxbot_framework.memory.receipts import prior
        self.assertEqual(prior(self.knowledge,ROOM,[r for r in self.knowledge.batch(ROOM) if r['id']==new]),[])

    def test_quiet_restart_consumes_once_without_touching_next_start(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from wxbot_framework.app.runtime import BotApplication
        folder=self.root/".runtime";folder.mkdir()
        (folder/"silent_start.once").touch()
        app=SimpleNamespace(root=self.root,_startup_messages_attempted=False,startup_notice=object(),startup_greeting=object())
        with patch("wxbot_framework.app.runtime.send_startup_messages") as send:
            BotApplication._send_startup_messages(app);send.assert_not_called()
            self.assertTrue((folder/"silent_start.consumed").is_file())
            self.assertFalse((folder/"silent_start.once").exists())
            app._startup_messages_attempted=False
            BotApplication._send_startup_messages(app);send.assert_called_once()
del Base

