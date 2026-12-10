"""Focused offline contract tests for the proposed learning worker. No provider/WeChat."""
import json
import unittest
from datetime import timedelta
from unittest.mock import Mock

import test_chat_summary as daily
from wxbot_framework.memory.worker import MemoryWorker, STYLE_SYSTEM


CAT, OTHER, OTHER_ROOM, ROOM = daily.CAT, daily.OTHER, daily.OTHER_ROOM, daily.ROOM


def response(*items):
    return {"entities": [], "memories": list(items)}


def memory(ids, content, *, key="集合地点", subject="P1", subject_type="speaker",
           kind="本人陈述", **fields):
    return {"subject_type": subject_type, "subject": subject, "key": key, "kind": kind,
            "content": content, "tags": [], "message_ids": ids, **fields}


class LearningProposalTests(unittest.TestCase):
    setUp = daily.DailySummaryTests.setUp
    tearDown = daily.DailySummaryTests.tearDown
    message = daily.DailySummaryTests.message
    new_store = daily.DailySummaryTests.new_store
    model = daily.DailySummaryTests.model

    def record(self, text, sender=CAT, room=ROOM, **unused):
        msg = self.message(text, sender=sender, room=room, **unused)
        self.store.record(msg)
        return self.store.message_id(msg)

    def run_batch(self, *items, room=ROOM):
        for item in items:
            item["receipts"] = [self.knowledge.connection().execute("SELECT text FROM messages WHERE id=? AND room=?", (i, room)).fetchone()[0] for i in item["message_ids"]]
        model = Mock(complete_json=Mock(return_value=response(*items)))
        MemoryWorker(self.knowledge, model).process(room, self.knowledge.batch(room))
        return model

    def items(self, room=ROOM):
        return self.knowledge.search(room, "", limit=100, char_limit=100000)

    def test_first_oldest_due_despite_restart_and_empty_poll_never_extracts(self):
        model = Mock(complete_json=Mock(return_value=response()))
        mark = self.now
        worker = MemoryWorker(self.knowledge, model, clock=lambda: (self.now - mark).total_seconds())
        worker.tick()
        self.assertEqual(model.complete_json.call_count, 0)
        first = self.record("我长期负责晚班交接")
        self.now += timedelta(seconds=7199)
        worker.tick()
        self.assertEqual(model.complete_json.call_count, 0)
        self.assertEqual(self.knowledge.cursor(ROOM), 0)
        fresh = self.new_store()
        # 停进程后的新连接和新的单调时钟不影响消息的等待年龄。
        self.knowledge = type(self.knowledge)(fresh)
        self.knowledge.initialize()
        restarted = MemoryWorker(self.knowledge, model, clock=lambda: 0)
        restarted.tick()
        self.assertEqual(model.complete_json.call_count, 0)
        self.now += timedelta(seconds=1)
        restarted.tick()
        self.assertEqual(model.complete_json.call_count, 1)
        self.assertEqual(self.knowledge.cursor(ROOM), first)

    def test_fifty_and_manual_override_are_immediate_and_not_style_cadence(self):
        packets = []
        def complete(system, user, **options):
            packets.append((system, json.loads(user)))
            return response()
        worker = MemoryWorker(self.knowledge, Mock(complete_json=complete), clock=lambda: 0)
        for sequence in range(1, 50):
            self.record(f"学习触发样本 {sequence}", sender=CAT if sequence % 2 else OTHER, sequence=sequence)
        self.record("/help", sequence=50)
        worker.tick()
        self.assertFalse(packets)
        self.record("第50条有效", sender=OTHER, sequence=51)
        worker.tick()
        self.assertEqual(len(packets), 1)
        self.assertEqual(len(packets[0][1]["messages"]), 50)
        mid = self.record("紧急请求学习现有积压", sequence=52)
        worker.request_immediate()
        worker.tick()
        self.assertEqual(len(packets), 2)
        self.assertEqual(self.knowledge.cursor(ROOM), mid)

    def test_style_maintenance_runs_for_eligible_author_before_sixty_minutes(self):
        packets = []
        def complete(system, user, **options):
            packets.append(system)
            return {"style": "示例表达习惯"} if system.endswith(STYLE_SYSTEM) else response()
        worker = MemoryWorker(self.knowledge, Mock(complete_json=complete), clock=lambda: 0)
        for sequence in range(1, 31):
            self.record(f"表达样本 {sequence}", sequence=sequence)
        worker.tick()
        self.assertEqual(len(packets), 1)
        self.assertTrue(packets[0].endswith(STYLE_SYSTEM))
        self.assertEqual(self.knowledge.cursor(ROOM), 0)
        self.assertIsNotNone(self.knowledge.style(ROOM, CAT))

    def test_same_semantic_item_adds_source_without_changes(self):
        a = self.record("我长期维护吉他音色表")
        self.run_batch(memory([a], "长期维护吉他音色表", key="爱好"))
        old = self.items()[0]
        b = self.record("吉他预设库一直由我更新", sequence=2)
        model = self.run_batch(memory([b], "一直更新吉他预设库", key="吉他习惯",
                                      target=old["id"], operation="same"))
        self.assertEqual(len(self.items()), 1)
        row = self.items()[0]
        self.assertEqual((row["id"], row["content"]), (old["id"], old["content"]))
        self.assertEqual({s["message_id"] for s in row["sources"]}, {a, b})
        payload = json.loads(model.complete_json.call_args.args[1])
        self.assertNotIn(CAT, model.complete_json.call_args.args[1])
        self.assertTrue(any(t["id"] == old["id"] and t["content"] == old["content"]
                            for entity in payload["existing_topics"] for t in entity["topics"]))

    def test_two_dated_events_do_not_collide_and_correction_preserves_history(self):
        d1, d2 = "2026-10-11", "2026-10-18"
        a = self.record(f"{d1}我在东门集合")
        self.run_batch(memory([a], "东门集合", event_date=d1))
        first = self.items()[0]
        b = self.record(f"{d2}我在西门集合", sequence=2)
        self.run_batch(memory([b], "西门集合", event_date=d2))
        self.assertEqual({item["kind"] for item in self.items()}, {"本人陈述"})
        self.assertEqual(len(self.items()), 2)
        quote = f"更正，{d1}改成北门集合"
        c = self.record(quote, sequence=3)
        self.run_batch(memory([c], "北门集合", event_date=d1, operation="correct",
                              target=first["id"], correction_evidence=quote))
        self.assertEqual({item["content"] for item in self.items()},
                         {f"({d1}) 北门集合", f"({d2}) 西门集合"})
        row = next(item for item in self.items() if d1 in item["content"])
        self.assertEqual([s["message_id"] for s in row["sources"]], [c])
        self.assertEqual(self.knowledge.admin_item(ROOM, first["id"])["status"], "archived")
        self.assertEqual([s["message_id"] for s in self.knowledge.item_sources(first["id"])], [a])
        self.assertEqual(self.knowledge.item_edits(row["id"])[0]["action"], "correct-with-source")

    def test_correction_rejects_new_date_cross_subject_invalid_citation_and_quote(self):
        day = "2026-10-11"
        a = self.record(f"{day}我去东门")
        self.run_batch(memory([a], "东门集合", event_date=day))
        item = self.items()[0]
        quote = "更正，我去西门"
        b = self.record(quote, sequence=2)
        c = self.record("更正，我去北门", sender=OTHER, sequence=3)
        d = self.record("听说：本人喜欢赌博", sequence=4)
        self.run_batch(memory([b], "西门集合", event_date="2026-10-12", target=item["id"],
                              operation="correct", correction_evidence=quote),
                       memory([c], "北门集合", subject="P2", event_date=day, target=item["id"],
                              operation="correct", correction_evidence="更正，我去北门"),
                       memory([b], "南门集合", event_date=day, target=item["id"],
                              operation="correct", correction_evidence="我没有说过的更正"),
                       memory([d], "喜欢赌博", key="爱好"))
        self.assertEqual([row["id"] for row in self.items()], [item["id"]])

    def test_rollback_group_correction_with_three_repeats_then_accept_independent_evidence(self):
        day = "2026-10-11"
        refs = [self.record(f"{day}旧约定东门，消息{i}", sender=CAT if i % 2 else OTHER, sequence=i)
                for i in range(1, 4)]
        group = dict(subject="本群", subject_type="group", kind="他人提及", event_date=day)
        self.run_batch(memory(refs, "东门集合", **group))
        active = self.items()[0]
        cue = f"更正，{day}改成北门集合"
        repeats = [self.record(cue, sender=CAT if i % 2 else OTHER, sequence=i) for i in range(4, 7)]
        kwargs = dict(**group, target=active["id"], operation="correct", correction_evidence=cue)
        self.run_batch(memory(repeats, "北门集合", **kwargs))
        self.assertEqual([row["id"] for row in self.items()], [active["id"]])
        self.assertEqual(self.knowledge.connection().execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0], 1)
        cue = f"再次更正，{day}改成南门集合"
        refs = [self.record(cue, sequence=7), self.record(f"收到，{day}我去南门", sender=OTHER, sequence=8),
                self.record("大家别再去东门，改去南门", sequence=9)]
        self.run_batch(memory(refs, "南门集合", **{**kwargs, "correction_evidence": cue}))
        self.assertEqual([row["content"] for row in self.items()], [f"({day}) 南门集合"])

    def test_manual_forget_blocks_replay_under_alias_with_original_messages(self):
        a = self.record("我喜欢吉他")
        self.run_batch(memory([a], "喜欢吉他", key="爱好"))
        old = self.items()[0]
        self.knowledge.edit(ROOM, old["id"], CAT, forget=True)
        # 故意构造一个重放/重新扫描旧消息，验证同人改名也不能复活。
        raw = [dict(self.knowledge.connection().execute("SELECT * FROM messages WHERE id=?", (a,)).fetchone())]
        model = Mock(complete_json=Mock(return_value=response(memory([a], "弹六弦琴", key="另一名字", receipts=["我喜欢吉他"]))))
        MemoryWorker(self.knowledge, model).process(ROOM, raw)
        self.assertFalse(self.items())
        # 同一文本即便在后来重新发送，也不因空格或换 key 再激活。
        b = self.record("我是真的爱吉他", sequence=2)
        model = self.run_batch(memory([b], "喜欢  吉他", key="吉他偏好"))
        self.assertFalse(self.items())
        model.complete_json.assert_not_called()  # 被遗忘人的非授权新消息连模型都不应见到。

    def test_isolation_keeps_cross_room_target_from_leaking(self):
        a = self.record("我喜欢吉他")
        self.run_batch(memory([a], "喜欢吉他", key="爱好"))
        old = self.items()[0]
        b = self.record("更正，我喜欢爬山", room=OTHER_ROOM, sequence=2)
        self.run_batch(memory([b], "喜欢爬山", key="爱好", operation="correct", target=old["id"],
                              correction_evidence="更正，我喜欢爬山"), room=OTHER_ROOM)
        self.assertEqual(self.items(OTHER_ROOM), [])
        self.assertEqual([item["content"] for item in self.items()], ["喜欢吉他"])


    def test_dated_correction_cannot_rewrite_unrelated_same_day_speaker_topic(self):
        day = "2026-10-11"
        a = self.record(f"{day}我在东门踢球", sequence=1)
        b = self.record(f"{day}我在西门排合唱", sequence=2)
        self.run_batch(memory([a], "东门踢球", key="足球活动", event_date=day),
                       memory([b], "西门排合唱", key="合唱活动", event_date=day))
        soccer = next(item for item in self.items() if "足球活动" in item["slot"])
        choir = next(item for item in self.items() if "合唱活动" in item["slot"])
        quote = f"更正，{day}合唱活动改成南门排练"
        c = self.record(quote, sequence=3)
        self.run_batch(memory([c], "南门排合唱", key="合唱活动", event_date=day,
                              operation="correct", target=soccer["id"], correction_evidence=quote))
        self.assertEqual({item["id"] for item in self.items()}, {soccer["id"], choir["id"]})
        self.assertEqual(self.knowledge.admin_item(ROOM, soccer["id"])["status"], "active")

    def test_undated_correction_cannot_rewrite_unrelated_speaker_topic(self):
        a = self.record("我长期负责整理足球队训练表", sequence=1)
        b = self.record("我维护合唱队报名表", sequence=2)
        self.run_batch(memory([a], "长期整理足球队训练表", key="足球工作"),
                       memory([b], "维护合唱队报名表", key="合唱工作"))
        soccer = next(item for item in self.items() if item["slot"] == "足球工作")
        choir = next(item for item in self.items() if item["slot"] == "合唱工作")
        quote = "更正，我不再维护合唱队报名表"
        c = self.record(quote, sequence=3)
        self.run_batch(memory([c], "不再维护合唱队报名表", key="合唱工作",
                              operation="correct", target=soccer["id"], correction_evidence=quote))
        self.assertEqual({item["id"] for item in self.items()}, {soccer["id"], choir["id"]})
        self.assertEqual(self.knowledge.admin_item(ROOM, soccer["id"])["status"], "active")

    def test_dated_group_correction_cannot_rewrite_unrelated_same_day_group_topic(self):
        day = "2026-10-11"
        scope = dict(subject="本群", subject_type="group", kind="他人提及", event_date=day)
        refs_a = [self.record(f"{day}足球在东门，具体确认 {i}", sender=CAT if i % 2 else OTHER, sequence=i)
                  for i in range(1, 4)]
        refs_b = [self.record(f"{day}合唱在北门，细节补充 {i}", sender=CAT if i % 2 else OTHER, sequence=i)
                  for i in range(4, 7)]
        self.run_batch(memory(refs_a, "足球活动东门集合", key="足球活动", **scope),
                       memory(refs_b, "合唱活动北门集合", key="合唱活动", **scope))
        old = {item["id"] for item in self.items()}
        self.assertEqual(len(old), 2)
        soccer = next(item for item in self.items() if "足球活动" in item["slot"])
        quote = f"更正，{day}合唱活动改成西门集合"
        c = self.record(quote, sequence=7)
        d = self.record("收到，合唱我会直接去西门", sender=OTHER, sequence=8)
        e = self.record("对，排合唱不要走北门，西门见", sequence=9)
        self.run_batch(memory([c, d, e], "合唱活动西门集合", key="合唱活动",
                              operation="correct", target=soccer["id"], correction_evidence=quote, **scope))
        self.assertEqual({item["id"] for item in self.items()}, old)


if __name__ == "__main__":
    unittest.main()

