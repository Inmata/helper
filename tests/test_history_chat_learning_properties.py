import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch


class LearningBatchProperties(unittest.TestCase):
    def test_second_learning_write_failure_leaves_no_partial_batch(self):
        for failing_index in (2, 3):
            with self.subTest(failing_index=failing_index):
                def extract(fixture, result):
                    return result

                def process(fixture, knowledge, worker, room):
                    put = knowledge.put
                    attempted = []

                    def write(*args, **kwargs):
                        attempted.append(args)
                        if len(attempted) == failing_index:
                            raise sqlite3.OperationalError("数字化模拟写入失败")
                        return put(*args, **kwargs)

                    with patch.object(knowledge, "put", side_effect=write):
                        with self.assertRaises(sqlite3.OperationalError):
                            worker.process(room, knowledge.batch(room))
                    self.assertEqual(len(attempted), failing_index)

                self.check_batch(extract, process)

    def test_clearing_while_learning_discards_the_stale_batch(self):
        for stage in ("empty-after-clear", "new-message-after-clear"):
            with self.subTest(stage=stage):
                def extract(fixture, result):
                    fixture.store.clear(fixture.room)
                    if stage == "new-message-after-clear":
                        new = fixture.message("清空以后再补一条", sender=fixture.sender, sequence=2)
                        fixture.store.record(new)
                    return result

                def process(fixture, knowledge, worker, room):
                    worker.process(room, knowledge.batch(room))

                self.check_batch(extract, process)

    def test_outer_rollback_also_rolls_back_the_learning_batch(self):
        def extract(fixture, result):
            return result

        def process(fixture, knowledge, worker, room):
            db = knowledge.database.transaction()
            with self.assertRaisesRegex(RuntimeError, "外层事务失败"):
                with db:
                    worker.process(room, knowledge.batch(room))
                    self.assertEqual(len(knowledge.search(room, "")), 3)
                    self.assertGreater(knowledge.cursor(room), 0)
                    self.assertEqual(knowledge.connection().execute(
                        "SELECT COUNT(*) FROM knowledge_sources").fetchone()[0], 3)
                    raise RuntimeError("外层事务失败")

        self.check_batch(extract, process)

    def check_batch(self, extract, process):
        import test_chat_summary as daily

        from wxbot_framework.memory.knowledge import KnowledgeStore
        from wxbot_framework.memory.worker import MemoryWorker

        fixture = daily.DailySummaryTests()
        fixture.setUp()
        try:
            room, sender = daily.ROOM, daily.CAT
            fixture.room, fixture.sender = room, sender
            knowledge = KnowledgeStore(fixture.store)
            knowledge.initialize()
            message = fixture.message("我喜欢吉他、爬山和帆船", sender=sender, sequence=1)
            fixture.store.record(message)
            message_id = fixture.store.message_id(message)
            model = Mock()
            material = {"entities": [], "memories": [
                {"subject_type": "speaker", "subject": "P1", "key": style, "kind": "本人陈述",
                 "content": f"喜欢{style}", "tags": [], "message_ids": [message_id],
                 "receipts": ["我喜欢吉他、爬山和帆船"]}
                for style in ("吉他", "爬山", "帆船")]}
            model.complete_json.side_effect = lambda *args, **kwargs: extract(fixture, material)
            worker = MemoryWorker(knowledge, model)
            process(fixture, knowledge, worker, room)
            db = knowledge.connection()
            stored = [row["content"] for row in knowledge.search(room, "")]
            item_count = db.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0]
            source_count = db.execute("SELECT COUNT(*) FROM knowledge_sources").fetchone()[0]
            self.assertEqual((stored, knowledge.cursor(room), item_count, source_count), ([], 0, 0, 0))
        finally:
            fixture.tearDown()
            fixture.doCleanups()

    def test_reading_unwired_knowledge_does_not_create_the_member_database(self):
        from support.recyclable_tempdir import RecyclableTemporaryDirectory
        from wxbot_framework.conversation.members import MemberStore
        from wxbot_framework.sdk import CapabilityError, PluginContext, ServiceFacade

        with RecyclableTemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "members.json"
            config.write_text(json.dumps({"database_file": "data.sqlite3", "history_enabled": True, "groups": {}}),
                              encoding="utf-8")
            members = MemberStore(config, "wxid_robot")
            service = ServiceFacade()
            try:
                context = PluginContext("probe", {}, service, frozenset(), member_store=members)
                self.assertFalse(members.path.exists())
                error = None
                try:
                    context.knowledge
                except CapabilityError as unavailable:
                    error = unavailable
                self.assertFalse(members.path.exists(), "读取未装配的知识库创建了 SQLite 文件")
                self.assertIsInstance(error, CapabilityError)
            finally:
                service.close()
                members.close()
