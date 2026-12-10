"""维护权限、私聊入口、资料迁移及清空后重新学习；全部使用假微信和假模型。"""
import json
import unittest
from datetime import timedelta
from unittest.mock import Mock

import test_chat_summary as daily
from wxbot_framework.authorization import LOCAL_EDITOR
from wxbot_framework.config import ConfigStore
from wxbot_framework.memory.knowledge import KnowledgeStore
from wxbot_framework.locking import InstanceLock
from wxbot_framework.app.control import RuntimeControl
from wxbot_framework.app.maintenance import MaintenanceRouter, MaintenanceService
from wxbot_framework.feature_config import maintenance_options
from wxbot_framework.conversation.members import MemberError, MemberStore
from wxbot_framework.memory.worker import MemoryWorker
from wxbot_framework.app.runtime import BotApplication
from wxbot_framework.sdk import Message
from wxbot_framework.app.announcements import (
    AnnouncementQueue, StartupGreeting, StartupNotice, send_startup_messages)
from wxbot_framework.app.bootstrap import open_knowledge
from wxbot_framework.app.upgrades import apply_upgrade
from wxbot_framework.plugin_engine.manifest import announcement_contributions

ROOM, OTHER_ROOM, OWNER, OTHER, ROBOT = daily.ROOM, daily.OTHER_ROOM, daily.CAT, daily.OTHER, daily.ROBOT


class MaintenanceTests(unittest.TestCase):
    setUp = daily.DailySummaryTests.setUp
    tearDown = daily.DailySummaryTests.tearDown
    new_store = daily.DailySummaryTests.new_store
    message = daily.DailySummaryTests.message
    model = daily.DailySummaryTests.model

    def kb(self):
        k = KnowledgeStore(self.store)
        k.initialize()
        return k

    def person_memory(self, k):
        entity = k.entity(ROOM, "示例甲", pinned=True)
        item = k.add_memory(ROOM, entity["id"], "爱好", "人工确认", "喜欢吉他", OWNER)
        return entity, item

    def record(self, text, sender=OWNER):
        message = self.message(text, sender=sender)
        self.store.record(message)
        return self.store.message_id(message)

    def test_owner_only_includes_other_members_own_records_and_robot(self):
        k = self.kb()
        self.record("别人的发言", OTHER)
        entity = k.member_entity(ROOM, OTHER)
        with k.connection():
            item = k.put(ROOM, entity["id"], "爱好", "本人陈述", "喜欢鼓")
        service = MaintenanceService(k)
        for author in (OTHER, ROBOT, "local-cli", "维护者昵称"):
            with self.assertRaises(MemberError):
                k.edit(ROOM, item, author, content="越权修改")
            with self.assertRaises(MemberError):
                service.execute("人物 清空 别人", author)
        k.edit(ROOM, item, OWNER, content="喜欢鼓和贝斯")
        self.assertIn("贝斯", service.execute(f"记忆 列表 #{entity['id']}", LOCAL_EDITOR, current_room=ROOM))

    def test_legacy_admin_list_and_robot_do_not_grant_permission(self):
        config = json.loads(self.path.read_text(encoding="utf-8"))
        config.pop("owner_wxid")
        config["admin_wxids"] = [OTHER]
        self.path.write_text(json.dumps(config), encoding="utf-8")
        store = MemberStore(self.path, ROBOT)
        self.stores.append(store)
        self.assertFalse(store.is_admin(OTHER))
        self.assertFalse(store.is_admin(ROBOT))
        self.assertTrue(store.is_admin(LOCAL_EDITOR))

    def test_self_binding_never_links_same_name_person_or_grants_access(self):
        k = self.kb()
        person = k.entity(ROOM, "普通昵称", pinned=True)
        self.record("我要登记昵称", OTHER)
        self.store.register("普通昵称", ROOM, OTHER)
        self.assertIsNone(k.find_person(ROOM, "普通昵称")["wxid"])
        self.assertNotEqual(k.member_entity(ROOM, OTHER)["id"], person["id"])
        self.assertFalse(self.store.is_admin(OTHER))

    def test_private_owner_route_bypasses_group_allowlist_and_does_not_archive(self):
        config = {"wechat_account": ROBOT, "members_config_file": "members.json", "chat_allowlist": [ROOM],
                  "console": False, "plugins": {}, "maintenance": {"default_room": ROOM},
                  "text_send_delay": {"enabled": False}}
        path = self.root / "bot.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        app = BotApplication(daily.ROOT, ConfigStore(path))
        try:
            app.members.initialize()
            app.knowledge.initialize()
            app.service.bind(self.backend)
            app._emit(Message("/管理 状态", OWNER, sender_id=OWNER, session_id="test"))
            queued = app.maintenance_router.queue.get_nowait()
            app.maintenance_router.process(queued)
            self.assertEqual(self.backend.sent[-1][0], OWNER)
            self.assertIn(ROOM, self.backend.sent[-1][1])
            self.assertEqual(app.members.connection().execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
            app._emit(Message("/管理 状态", OTHER, sender_id=OTHER, session_id="test"))
            self.assertTrue(app.maintenance_router.queue.empty())
        finally:
            app.stop()

    def test_private_forged_chat_and_nonowner_commands_are_denied(self):
        router = MaintenanceRouter(MaintenanceService(self.kb(), options={"default_room": ROOM}), self.service)
        router.process(Message("/管理 状态", OTHER, sender_id=OWNER, session_id="test"))
        self.assertIn("不匹配", self.backend.sent[-1][1])
        router.process(Message("/管理 状态", OTHER, sender_id=OTHER, session_id="test"))
        self.assertIn("维护者", self.backend.sent[-1][1])
        self.assertNotIn(ROOM, self.backend.sent[-1][1])

    def test_group_cannot_silently_manage_another_group(self):
        service = MaintenanceService(self.kb())
        with self.assertRaises(MemberError):
            service.execute(f"--群 {OTHER_ROOM} 人物 列表", OWNER, current_room=ROOM)

    def test_identity_alias_changes_persist_across_old_seed_import(self):
        k = self.kb()
        entity = k.entity(ROOM, "示例甲", aliases=["旧别名"], pinned=True)
        k.change_identity(ROOM, entity["id"], OWNER, alias="旧别名", remove=True)
        k.change_identity(ROOM, entity["id"], OWNER, name="新名字")
        seed = self.root / "seed.json"
        seed.write_text(json.dumps({"groups": {ROOM: [{"name": "示例甲", "aliases": ["旧别名"], "memories": []}]}}), encoding="utf-8")
        k.import_seed(seed)
        self.assertEqual(k.find_person(ROOM, "新名字")["id"], entity["id"])
        with self.assertRaises(MemberError):
            k.find_person(ROOM, "旧别名")
        with self.assertRaises(MemberError):
            k.entity(ROOM, "另一个人", aliases=["新名字"])

    def test_clear_archives_preserves_sources_and_relearns_same_topic_from_new_messages(self):
        k = self.kb()
        entity, old_item = self.person_memory(k)
        old_message = self.record("示例甲以前喜欢吉他")
        snapshot = self.store.recent_snapshot(ROOM)
        _, _, code = k.prepare_clear(ROOM, entity["id"], OWNER)
        k.confirm_clear(ROOM, code, OWNER)
        self.assertFalse(self.store.snapshot_is_current(snapshot))
        self.assertEqual(k.search(ROOM, "示例甲"), [])
        with k.connection():
            rejected = k.put(ROOM, entity["id"], "爱好", "他人提及", "旧话重提",
                             sources=[dict(k.connection().execute("SELECT * FROM messages WHERE id=?", (old_message,)).fetchone())])
            stale = k.put(ROOM, entity["id"], "爱好", "他人提及", "旧任务", expected_epoch=0)
            seeded = k.put(ROOM, entity["id"], "爱好", "群内玩笑", "旧种子", origin="seed:old")
        self.assertIsNone(rejected)
        self.assertIsNone(stale)
        self.assertIsNone(seeded)
        new_message = self.record("示例甲现在喜欢钢琴")
        with k.connection():
            current = k.put(ROOM, entity["id"], "爱好", "他人提及", "喜欢钢琴",
                            sources=[dict(k.connection().execute("SELECT * FROM messages WHERE id=?", (new_message,)).fetchone())])
        self.assertNotEqual(old_item, current)
        self.assertEqual(k.search(ROOM, "示例甲")[0]["content"], "喜欢钢琴")
        self.assertEqual(k.admin_item(ROOM, old_item)["status"], "archived")
        self.assertEqual(k.connection().execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
        self.assertTrue(k.connection().execute("SELECT 1 FROM knowledge_sources WHERE item_id=?", (old_item,)).fetchone())

    def test_clear_confirmation_checks_owner_room_expiry_and_changed_records(self):
        k = self.kb()
        entity, item = self.person_memory(k)
        _, _, code = k.prepare_clear(ROOM, entity["id"], OWNER)
        for author, room in ((OTHER, ROOM), (OWNER, OTHER_ROOM)):
            with self.assertRaises(MemberError):
                k.confirm_clear(room, code, author)
        k.edit(ROOM, item, OWNER, content="修改过的内容")
        with self.assertRaises(MemberError):
            k.confirm_clear(ROOM, code, OWNER)
        _, _, code = k.prepare_clear(ROOM, entity["id"], OWNER)
        self.now += timedelta(minutes=6)
        with self.assertRaises(MemberError):
            k.confirm_clear(ROOM, code, OWNER)

    def test_inflight_learning_is_discarded_after_clear(self):
        k = self.kb()
        entity, _ = self.person_memory(k)
        message_id = self.record("示例甲喜欢吉他")
        def model(*args, **kwargs):
            _, _, code = k.prepare_clear(ROOM, entity["id"], OWNER)
            k.confirm_clear(ROOM, code, OWNER)
            return {"entities": [], "memories": [{"subject_type": "person", "subject": "示例甲", "key": "爱好",
                    "kind": "他人提及", "content": "喜欢吉他", "message_ids": [message_id]}]}
        worker = MemoryWorker(k, Mock(complete_json=model))
        worker.process(ROOM, k.batch(ROOM))
        self.assertEqual(k.cursor(ROOM), 0)
        self.assertEqual(k.search(ROOM, "示例甲"), [])

    def test_move_restore_classify_and_audit(self):
        k = self.kb()
        entity, item = self.person_memory(k)
        other = k.entity(ROOM, "示例乙", pinned=True)
        service = MaintenanceService(k)
        service.execute(f"记忆 移动 {item} 示例乙", OWNER, current_room=ROOM)
        self.assertEqual(k.admin_item(ROOM, item)["entity_id"], other["id"])
        service.execute(f"记忆 分类 {item} 群内玩笑", OWNER, current_room=ROOM)
        service.execute(f"记忆 停用 {item}", OWNER, current_room=ROOM)
        service.execute(f"记忆 恢复 {item}", OWNER, current_room=ROOM)
        self.assertEqual(k.admin_item(ROOM, item)["status"], "active")
        self.assertEqual(k.admin_item(ROOM, item)["kind"], "群内玩笑")
        _, _, code = k.prepare_clear(ROOM, other["id"], OWNER)
        k.confirm_clear(ROOM, code, OWNER)
        new_item = k.restore_memory(ROOM, item, OWNER)
        self.assertNotEqual(new_item, item)
        self.assertTrue(k.connection().execute("SELECT 1 FROM knowledge_entity_edits WHERE action='restore-archive'").fetchone())

    def test_startup_notice_sent_once_across_recreated_service(self):
        k = self.kb()
        options = {"id": "test-version", "room": ROOM, "text": "机器人更新完成，大家好。"}
        notice = StartupNotice(k, self.service, options)
        self.assertTrue(notice.send())
        self.assertFalse(StartupNotice(k, self.service, options).send())
        self.assertEqual(notice.status(), "sent")
        self.assertEqual(len(self.backend.sent), 1)

    def test_startup_notice_reannounces_after_text_changes(self):
        k = self.kb()
        cases = ((ROOM, "第一版更新说明。", "第二版更新说明，这次修好了成语接龙。"),
                 (OTHER_ROOM, "更新完成。", "更新完成！"))
        for room, before, after in cases:
            with self.subTest(room=room):
                self.backend.sent.clear()
                options = {"id": "test-version", "room": room, "text": before}
                self.assertTrue(StartupNotice(k, self.service, options).send())
                self.assertFalse(StartupNotice(k, self.service, options).send())
                changed = {**options, "text": after}
                self.assertEqual(StartupNotice(k, self.service, changed).status(), "pending")
                self.assertTrue(StartupNotice(k, self.service, changed).send())
                self.assertFalse(StartupNotice(k, self.service, changed).send())
                self.assertEqual(self.backend.sent, [(room, before), (room, after)])

    def test_notice_status_and_retry_use_the_text_version_key(self):
        k = self.kb()
        options = {"id": "test-version", "room": ROOM, "text": "第一版更新说明。"}
        notice = StartupNotice(k, self.service, options)
        self.assertEqual(notice.status(), "pending")
        self.assertTrue(notice.send())
        self.assertEqual(notice.status(), "sent")
        notice.retry()
        self.assertEqual(notice.status(), "pending")
        self.assertTrue(notice.send())
        self.assertEqual(len(self.backend.sent), 2)

    def test_notice_unknown_result_does_not_repeat_within_one_run(self):
        k = self.kb()
        options = {"id": "uncertain", "room": ROOM, "text": "更新完成。"}
        facade = Mock(session_id="test", send_text=Mock(side_effect=RuntimeError("断线")))
        notice = StartupNotice(k, facade, options)
        self.assertFalse(notice.send())
        self.assertEqual(notice.status(), "unknown")
        self.assertFalse(notice.send())
        self.assertEqual(facade.send_text.call_count, 1)
        facade.send_text = Mock(return_value=True)
        notice.retry()
        self.assertTrue(notice.send())
        self.assertEqual(notice.status(), "sent")

    def test_notice_retries_unconfirmed_result_on_next_start(self):
        k = self.kb()
        for room, outcome in ((ROOM, RuntimeError("断线")), (OTHER_ROOM, False)):
            with self.subTest(room=room):
                self.backend.sent.clear()
                options = {"id": "uncertain", "room": room, "text": "更新完成。"}
                broken = Mock(session_id="test", send_text=Mock(side_effect=[outcome]))
                notice = StartupNotice(k, broken, options)
                self.assertFalse(notice.send())
                self.assertEqual(notice.status(), "unknown")
                self.assertFalse(notice.send())
                self.assertEqual(broken.send_text.call_count, 1)
                self.assertTrue(StartupNotice(k, self.service, options).send())
                self.assertEqual(StartupNotice(k, self.service, options).status(), "sent")
                self.assertEqual(self.backend.sent, [(room, options["text"])])

    def test_notice_waits_for_connection_without_spending_the_attempt(self):
        k = self.kb()
        options = {"id": "waiting", "room": ROOM, "text": "更新完成。"}
        offline = Mock(session_id=None)
        notice = StartupNotice(k, offline, options)
        self.assertFalse(notice.send())
        self.assertEqual(notice.status(), "pending")
        notice.service = self.service
        self.assertTrue(notice.send())
        self.assertEqual(notice.status(), "sent")
        self.assertEqual(len(self.backend.sent), 1)

    def test_announcement_queue_appends_contributors_in_declared_order(self):
        k = self.kb()
        notices = [
            {"id": "first", "room": ROOM, "text": "第一项", "plugins": ["zeta", "alpha"]},
            {"id": "second", "room": OTHER_ROOM, "text": "第二项", "plugins": []},
        ]
        queue = AnnouncementQueue(
            k, self.service, notices, run_id="announcement-run",
            contributors=[
                {"plugin": "alpha", "author": "作者甲", "pull_request_author": "提交乙",
                 "contributors": ["贡献丙", "贡献丁"]},
                {"plugin": "zeta", "author": "作者戊", "pull_request_author": "提交己",
                 "contributors": ["贡献庚"]},
            ])
        self.assertTrue(queue.send())
        self.assertEqual([item[0] for item in self.backend.sent], [ROOM, OTHER_ROOM])
        first = self.backend.sent[0][1]
        self.assertLess(first.index("zeta："), first.index("alpha："))
        self.assertIn("提交乙", first)
        self.assertIn("贡献丙、贡献丁", first)
        self.assertFalse(queue.send())
        self.assertEqual([state["status"] for state in queue.all_status()], ["sent", "sent"])

    def test_announcement_contributors_fallback_without_mutating_request_order(self):
        lines = announcement_contributions(
            ["unknown", "zeta"],
            [{"plugin": "zeta", "author": "作者", "pull_request_author": "提交者",
              "contributors": ["贡献者"]}])
        self.assertTrue(lines.startswith("unknown：作者 Inmata；PR 提交者 Inmata"))
        self.assertTrue(lines.endswith("zeta：作者 作者；PR 提交者 提交者；实际贡献者 贡献者"))

    def test_published_idiom_manifest_supplies_the_pr_author_and_contributors(self):
        k = self.kb()
        idiom, member = "idiom_chain", "member_identity"
        for index, plugins in enumerate(([idiom, member], [member, idiom])):
            with self.subTest(plugins=plugins):
                notice = {"id": f"credits-{index}", "room": ROOM, "text": "功能更新", "plugins": plugins}
                queue = AnnouncementQueue(k, self.service, [notice], run_id=f"credits-{index}")
                self.assertTrue(queue.send())
                _, body = self.backend.sent[-1]
                summary, *credits = body.splitlines()
                self.assertEqual(summary, "功能更新")
                self.assertEqual([line.split("：", 1)[0] for line in credits], plugins)
                self.assertEqual(credits[plugins.index(idiom)],
                                 "idiom_chain：作者 Inmata；PR 提交者 Acetab；实际贡献者 Inmata、Acetab")

    def test_announcement_queue_continues_after_unknown_and_keeps_attempt_history(self):
        k = self.kb()
        notices = [
            {"id": "uncertain", "room": ROOM, "text": "第一项", "plugins": []},
            {"id": "next", "room": ROOM, "text": "第二项", "plugins": []},
        ]
        facade = Mock(session_id="test", send_text=Mock(side_effect=[False, True, True]))
        queue = AnnouncementQueue(k, facade, notices, run_id="same-run")
        self.assertTrue(queue.send())
        self.assertEqual(facade.send_text.call_count, 2)
        self.assertEqual([state["status"] for state in queue.all_status()], ["unknown", "sent"])
        self.assertFalse(queue.send())
        self.assertEqual(facade.send_text.call_count, 2)
        self.assertTrue(queue.resend("uncertain"))
        self.assertEqual(facade.send_text.call_count, 3)
        attempts = k.connection().execute("""SELECT status FROM startup_notice_attempts
            WHERE account=? AND room=? AND notice_id='uncertain' ORDER BY id""",
            (ROBOT, ROOM)).fetchall()
        self.assertEqual([row[0] for row in attempts], ["unknown", "sent"])

    def test_announcement_already_sent_is_skipped_on_next_run_and_can_be_resent(self):
        k = self.kb()
        for index, room in enumerate((ROOM, OTHER_ROOM)):
            with self.subTest(room=room):
                self.backend.sent.clear()
                notice = {"id": f"once-{index}", "room": room, "text": "只发一次", "plugins": []}
                first = AnnouncementQueue(k, self.service, [notice], run_id="run-1")
                self.assertTrue(first.send())
                second = AnnouncementQueue(k, self.service, [notice], run_id="run-2")
                self.assertFalse(second.send())
                expected = (room, notice["text"] + "\n")
                self.assertEqual(self.backend.sent, [expected])
                self.assertTrue(second.resend(notice["id"]))
                self.assertEqual(self.backend.sent, [expected, expected])

    def test_announcement_unknown_result_pauses_on_next_run_until_manual_resend(self):
        k = self.kb()
        notice = {"id": "retry", "room": ROOM, "text": "需要重试", "plugins": []}
        facade = Mock(session_id="test", send_text=Mock(side_effect=[False, True]))
        first = AnnouncementQueue(k, facade, [notice], run_id="run-1")
        self.assertFalse(first.send())
        second = AnnouncementQueue(k, facade, [notice], run_id="run-2")
        self.assertFalse(second.send())
        self.assertEqual(facade.send_text.call_count, 1)
        self.assertTrue(second.resend("retry"))
        self.assertEqual(facade.send_text.call_count, 2)

    def test_late_notice_confirmation_updates_only_its_attempt_and_restores_greeting(self):
        from time import monotonic
        from wxbot_framework.messaging.text_receipts import PendingText
        notice = {"id": "late", "room": ROOM, "text": "本次更新", "plugins": []}
        tickets = [PendingText(ROOM, "本次更新\n", (), monotonic()) for _ in range(2)]
        self.backend.send_text = Mock(side_effect=tickets)
        k = self.kb()
        queue = AnnouncementQueue(k, self.service, [notice])
        self.assertFalse(queue.send())
        self.assertFalse(queue.resend("late"))
        tickets[0].confirm()
        self.assertTrue(queue.pending())
        self.assertEqual(queue.status()["status"], "unknown")
        history = k.connection().execute(
            "SELECT status FROM startup_notice_attempts WHERE notice_id='late' ORDER BY id")
        self.assertEqual([row[0] for row in history], ["sent", "unknown"])
        tickets[1].confirm()
        self.assertEqual(queue.status()["status"], "sent")
        self.assertFalse(queue.pending())
        next_run = AnnouncementQueue(k, self.service, [notice])
        greeting = Mock()
        self.assertTrue(send_startup_messages(next_run, greeting))
        greeting.send.assert_called_once()
        self.assertEqual(self.backend.send_text.call_count, 2)

    def test_announcement_definitely_not_submitted_can_retry_on_next_run(self):
        from wxbot_framework.messaging.text_receipts import TextNotSubmitted
        notice = {"id":"declined","room":ROOM,"text":"接口未接单","plugins":[]}
        k = self.kb()
        facade = Mock(session_id="test",send_text=Mock(side_effect=lambda *a,**kw: next(results)))
        results = iter((TextNotSubmitted("未进队"),True))
        self.assertFalse(AnnouncementQueue(k,facade,[notice],run_id="a").send())
        self.assertTrue(AnnouncementQueue(k,facade,[notice],run_id="b").send())
        self.assertEqual(facade.send_text.call_count,2)

    def test_announcement_resend_requires_id_when_multiple_notices_configured(self):
        notices = [
            {"id": "one", "room": ROOM, "text": "一", "plugins": []},
            {"id": "two", "room": ROOM, "text": "二", "plugins": []},
        ]
        queue = AnnouncementQueue(self.kb(), self.service, notices)
        with self.assertRaisesRegex(ValueError, "必须指定公告 ID"):
            queue.resend()
        self.assertEqual(self.backend.sent, [])

    def test_announcement_length_validation_uses_actual_rendered_text(self):
        contributors = [{"plugin": "alpha", "author": "作者", "pull_request_author": "提交者",
                         "contributors": ["贡献者"]}]
        notice = {"id": "limit", "room": ROOM, "text": "正" * 280, "plugins": ["alpha"]}
        config = {"maintenance": {"announcements": [notice]}}
        with self.assertRaisesRegex(ValueError, "含插件贡献后超过 900"):
            maintenance_options(config, contributors=contributors)

    def test_announcement_options_reject_legacy_conflict_duplicate_id_and_double_bytes(self):
        base = {"id": "same", "room": ROOM, "text": "公告", "plugins": []}
        with self.assertRaisesRegex(ValueError, "不能同时配置"):
            maintenance_options({"maintenance": {"announcement": base, "announcements": [base]}})
        with self.assertRaisesRegex(ValueError, "ID 不正确/重复"):
            maintenance_options({"maintenance": {"announcements": [base, {**base, "room": OTHER_ROOM}]}})
        with self.assertRaisesRegex(ValueError, "900 个 UTF-8 字节"):
            maintenance_options({"maintenance": {"announcements": [{**base, "text": "正" * 301}]}})

    def test_announcement_queue_waits_while_offline_without_history(self):
        k = self.kb()
        offline = Mock(session_id=None)
        notice = {"id": "waiting", "room": ROOM, "text": "等待连接", "plugins": []}
        queue = AnnouncementQueue(k, offline, [notice], run_id="waiting-run")
        self.assertFalse(queue.send())
        self.assertEqual(queue.status("waiting")["status"], "waiting")
        attempts = k.connection().execute("SELECT COUNT(*) FROM startup_notice_attempts").fetchone()[0]
        self.assertEqual(attempts, 0)

    def test_startup_greeting_sends_once_when_no_announcement(self):
        k = self.kb()
        greeting = StartupGreeting(k, self.service, {"room": ROOM, "text": "你们好呀"})
        self.assertTrue(send_startup_messages(None, greeting))
        self.assertFalse(send_startup_messages(None, greeting))
        self.assertEqual(self.backend.sent, [(ROOM, "你们好呀")])

    def test_startup_greeting_is_replaced_by_pending_announcement(self):
        k = self.kb()
        notice = {"id": "new", "room": ROOM, "text": "更新", "plugins": []}
        queue = AnnouncementQueue(k, self.service, [notice], run_id="run-1")
        greeting = StartupGreeting(k, self.service, {"room": ROOM, "text": "你们好呀"})
        self.assertFalse(send_startup_messages(queue, greeting))
        self.assertEqual([(room, text.strip()) for room, text in self.backend.sent], [(ROOM, "更新")])

    def test_startup_greeting_returns_after_all_announcements_sent(self):
        k = self.kb()
        notice = {"id": "once", "room": ROOM, "text": "更新", "plugins": []}
        first = AnnouncementQueue(k, self.service, [notice], run_id="run-1")
        self.assertFalse(send_startup_messages(
            first, StartupGreeting(k, self.service, {"room": ROOM, "text": "你们好呀"})))
        second = AnnouncementQueue(k, self.service, [notice], run_id="run-2")
        self.assertFalse(second.pending())
        greeting = StartupGreeting(k, self.service, {"room": ROOM, "text": "你们好呀"})
        self.assertTrue(send_startup_messages(second, greeting))
        self.assertEqual([text.strip() for _, text in self.backend.sent], ["更新", "你们好呀"])

    def test_startup_greeting_is_deferred_when_announcement_result_unknown(self):
        k = self.kb()
        notice = {"id": "uncertain", "room": ROOM, "text": "更新", "plugins": []}
        facade = Mock(session_id="test", send_text=Mock(return_value=False))
        queue = AnnouncementQueue(k, facade, [notice], run_id="run-1")
        greeting = StartupGreeting(k, facade, {"room": ROOM, "text": "你们好呀"})
        self.assertFalse(send_startup_messages(queue, greeting))
        self.assertEqual(facade.send_text.call_count, 1)
        self.assertTrue(queue.pending())

    def test_startup_greeting_options_default_room_and_text(self):
        options = maintenance_options(
            {"maintenance": {"default_room": ROOM, "startup_greeting": {}}})
        self.assertEqual(options["startup_greeting"], {"room": ROOM, "text": "你们好呀"})

    def test_startup_greeting_options_require_group_and_limit_text(self):
        with self.assertRaisesRegex(ValueError, "需要 room"):
            maintenance_options({"maintenance": {"startup_greeting": {"text": "你们好呀"}}})
        with self.assertRaisesRegex(ValueError, "群 ID"):
            maintenance_options(
                {"maintenance": {"default_room": ROOM, "startup_greeting": {"room": "12345678"}}})
        with self.assertRaisesRegex(ValueError, "900"):
            maintenance_options(
                {"maintenance": {"default_room": ROOM, "startup_greeting": {"text": "正" * 301}}})

    def test_profile_upgrade_splits_people_and_preserves_item_ids_and_sources(self):
        k = self.kb()
        old = k.entity(ROOM, "示例甲", aliases=["示例乙", "示例丙", "待确认外号"], pinned=True)
        item = k.add_memory(ROOM, old["id"], "配音", "群内玩笑", "示例甲喜欢配音", OWNER)
        path = self.root / "upgrade.json"
        payload = {"id": "test-split", "account": ROBOT, "room": ROOM,
                   "remove_aliases": {"示例甲": ["示例乙", "示例丙", "待确认外号"]},
                   "profiles": [{"name": "示例甲", "aliases": ["待确认外号"],
                                 "memories": [{"key": "背景", "content": "喜欢运动"}]},
                                {"name": "示例乙"}, {"name": "示例丙"}],
                   "moves": [{"from": "示例甲", "to": "示例乙", "slots": ["配音"]}]}
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertTrue(apply_upgrade(k, path))
        self.assertFalse(apply_upgrade(k, path))
        self.assertIsNone(k.resolve_person(ROOM, "待确认外号"))
        self.assertEqual(k.admin_item(ROOM, item)["entity_id"], k.find_person(ROOM, "示例乙")["id"])
        self.assertIn("示例乙", k.admin_item(ROOM, item)["content"])
        self.assertTrue(k.connection().execute("SELECT 1 FROM knowledge_sources WHERE item_id=?", (item,)).fetchone())
        self.assertIsNone(k.find_person(ROOM, "示例丙")["wxid"])
        self.assertTrue(list((self.root / "backups").glob("*-before-profile-fix-*.sqlite3")))

    def test_offline_lock_excludes_running_process(self):
        path = self.root / "bot.lock"
        with InstanceLock(path):
            with self.assertRaises(RuntimeError):
                InstanceLock(path).acquire()

    def test_v1_schema_migration_keeps_item_number_and_source(self):
        # 真实旧结构没有 epoch；该编号已被使用者记住，升级后必须仍能查询。
        config_path = self.root / "v1-members.json"
        config_path.write_text(json.dumps({
            "database_file": "v1.sqlite3",
            "history_enabled": True,
            "daily_clear": False,
            "owner_wxid": OWNER,
            "groups": {ROOM: []},
        }), encoding="utf-8")
        legacy_members = MemberStore(config_path, ROBOT, now=lambda: self.now)
        self.stores.append(legacy_members)
        db = legacy_members.connection()
        db.executescript("""
            CREATE TABLE knowledge_entities(id INTEGER PRIMARY KEY,account TEXT NOT NULL,room TEXT NOT NULL,
                entity_key TEXT NOT NULL,name TEXT NOT NULL,aliases TEXT NOT NULL DEFAULT '[]',wxid TEXT,
                pinned INTEGER NOT NULL DEFAULT 0,UNIQUE(account,room,entity_key));
            CREATE TABLE knowledge_items(id INTEGER PRIMARY KEY,account TEXT NOT NULL,room TEXT NOT NULL,
                entity_id INTEGER NOT NULL,slot TEXT NOT NULL,kind TEXT NOT NULL,content TEXT NOT NULL,
                tags TEXT NOT NULL DEFAULT '[]',status TEXT NOT NULL DEFAULT 'active',manual INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0,updated_at TEXT NOT NULL,UNIQUE(account,room,entity_id,slot));
            CREATE TABLE knowledge_sources(item_id INTEGER NOT NULL,origin TEXT NOT NULL,message_id INTEGER,
                speaker_id TEXT,source_time TEXT NOT NULL,PRIMARY KEY(item_id,origin));
        """)
        with db:
            db.execute("INSERT INTO knowledge_entities VALUES(7,?,?,'person:示例','示例','[]',NULL,1)", (ROBOT, ROOM))
            db.execute("INSERT INTO knowledge_items VALUES(42,?,?,7,'爱好','他人提及','喜欢吉他','[]','active',0,2,'2026-01-01')", (ROBOT, ROOM))
            db.execute("INSERT INTO knowledge_sources VALUES(42,'seed:test',NULL,NULL,'2026-01-01')")
        k = KnowledgeStore(legacy_members)
        k.initialize()
        self.assertEqual(k.admin_item(ROOM, 42)["epoch"], 0)
        self.assertEqual(k.admin_item(ROOM, 42)["revision"], 2)
        self.assertEqual(k.search(ROOM, "示例")[0]["sources"][0]["origin"], "seed:test")
        self.assertEqual(len(list((self.root / "backups").glob("*-before-maintenance-*.sqlite3"))), 1)
        k.initialize()
        self.assertEqual(len(list((self.root / "backups").glob("*-before-maintenance-*.sqlite3"))), 1)

    def test_runtime_feature_settings_persist_and_reject_invalid_hours(self):
        config = {"wechat_account": ROBOT, "members_config_file": "members.json", "console": False,
                  "memory": {"enabled": False}, "hourly_chat": {"enabled": False}}
        path = self.root / "bot.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        app = BotApplication(daily.ROOT, ConfigStore(path))
        try:
            app.members.initialize()
            app.knowledge.initialize()
            app.maintenance.execute("定时 设置 10 22 300", OWNER, current_room=ROOM)
            self.assertEqual(ConfigStore(path).load()["hourly_chat"]["context_limit"], 300)
            with self.assertRaises(ValueError):
                app.maintenance.execute("定时 设置 24 22 300", OWNER, current_room=ROOM)
            self.assertEqual(ConfigStore(path).load()["hourly_chat"]["start_hour"], 10)
        finally:
            app.stop()

    def test_upgrade_on_empty_database_and_private_content_sanitization(self):
        k = self.kb()
        path = self.root / "fresh-upgrade.json"
        payload = {"id": "fresh", "account": ROBOT, "room": ROOM,
                   "remove_aliases": {"示例甲": ["错误别名"]},
                   "profiles": [{"name": "示例甲", "memories": [
                       {"key": "联系方式", "content": "邮箱 example@example.invalid，喜欢吉他", "tags": ["吉他"]}]}]}
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertTrue(apply_upgrade(k, path))
        result = k.search(ROOM, "吉他")[0]
        self.assertNotIn("example@", result["content"])
        self.assertEqual(json.loads(result["tags"]), ["吉他"])

    def test_startup_removes_alias_from_person_first_created_by_seed(self):
        path = self.root / "upgrade.json"
        path.write_text(json.dumps({"id": "restore", "account": ROBOT, "room": ROOM,
                                    "remove_aliases": {"示例甲": ["错误别名"]}}), encoding="utf-8")
        seed = self.root / "seed.json"
        seed.write_text(json.dumps({"groups": {ROOM: [
            {"name": "示例甲", "aliases": ["错误别名", "保留别名"]}]}}), encoding="utf-8")
        config = {"wechat_account": ROBOT, "members_config_file": self.path.name,
                  "maintenance": {"upgrade_file": path.name}, "memory": {"seed_file": seed.name}}
        for _ in range(2):
            members, k = open_knowledge(config, self.root)
            try:
                self.assertIsNone(k.resolve_person(ROOM, "错误别名"))
                self.assertEqual(k.find_person(ROOM, "保留别名")["name"], "示例甲")
                self.assertIsNotNone(k.connection().execute(
                    "SELECT 1 FROM applied_upgrades WHERE upgrade_id='restore'").fetchone())
            finally:
                members.close()

    def test_upgrade_repairs_legacy_completion_without_replaying_applied_profiles(self):
        k = self.kb()
        entity, item = self.person_memory(k)
        unrelated = k.entity(ROOM, "旧名甲", aliases=["错误别名"], pinned=True)
        path = self.root / "upgrade.json"
        path.write_text(json.dumps({"id": "restore", "account": ROBOT, "room": ROOM,
                                    "remove_aliases": {"示例甲": ["错误别名"]},
                                    "profiles": [{"name": "示例甲", "memories": [
                                        {"key": "爱好", "content": "旧版认为喜欢钢琴"}]}]}), encoding="utf-8")
        with k.connection() as db:
            db.execute("INSERT INTO applied_upgrades(account,upgrade_id,applied_at) VALUES(?,?,?)",
                       (ROBOT, "restore", k.now()))
        with self.assertLogs("Upgrade", level="WARNING"):
            apply_upgrade(k, path)
            self.assertIsNone(k.connection().execute(
                "SELECT 1 FROM applied_upgrades WHERE upgrade_id='restore'").fetchone())
        self.assertEqual(k.find_person(ROOM, "错误别名")["id"], unrelated["id"])
        k.change_identity(ROOM, unrelated["id"], OWNER, alias="错误别名", remove=True)
        k.change_identity(ROOM, entity["id"], OWNER, alias="错误别名")
        self.assertTrue(apply_upgrade(k, path))
        self.assertIsNone(k.resolve_person(ROOM, "错误别名"))
        self.assertEqual(k.admin_item(ROOM, item)["content"], "喜欢吉他")
        k.change_identity(ROOM, entity["id"], OWNER, alias="错误别名")
        self.assertFalse(apply_upgrade(k, path))
        self.assertEqual(k.find_person(ROOM, "错误别名")["id"], entity["id"])

    def test_startup_leaves_unlinked_old_identity_pending_after_seeding_new_name(self):
        k = self.kb()
        old = k.entity(ROOM, "旧名甲", aliases=["错误别名"], pinned=True)
        path = self.root / "upgrade.json"
        path.write_text(json.dumps({"id": "restore", "account": ROBOT, "room": ROOM,
                                    "remove_aliases": {"新名甲": ["错误别名"]}}), encoding="utf-8")
        seed = self.root / "seed.json"
        seed.write_text(json.dumps({"groups": {ROOM: [{"name": "新名甲"}]}}), encoding="utf-8")
        config = {"wechat_account": ROBOT, "members_config_file": self.path.name,
                  "maintenance": {"upgrade_file": path.name}, "memory": {"seed_file": seed.name}}
        with self.assertLogs("Upgrade", level="WARNING"):
            members, k = open_knowledge(config, self.root)
            try:
                self.assertNotEqual(k.find_person(ROOM, "新名甲")["id"], old["id"])
                self.assertEqual(k.find_person(ROOM, "错误别名")["id"], old["id"])
                self.assertIsNone(k.connection().execute(
                    "SELECT 1 FROM applied_upgrades WHERE upgrade_id='restore'").fetchone())
            finally:
                members.close()

    def test_upgrade_preserves_deliberately_readded_alias_on_legacy_completion(self):
        k = self.kb()
        entity = k.entity(ROOM, "示例甲", aliases=["旧别名"], pinned=True)
        path = self.root / "upgrade.json"
        path.write_text(json.dumps({"id": "legacy", "account": ROBOT, "room": ROOM,
                                    "remove_aliases": {"示例甲": ["旧别名"]}}), encoding="utf-8")
        k.change_identity(ROOM, entity["id"], OWNER, alias="旧别名", remove=True)
        with k.connection() as db:
            k.entity_audit(ROOM, entity["id"], "local-upgrade", "remove-aliases", entity, [])
            db.execute("INSERT INTO applied_upgrades(account,upgrade_id,applied_at) VALUES(?,?,?)",
                       (ROBOT, "legacy", k.now()))
        k.change_identity(ROOM, entity["id"], OWNER, alias="旧别名")
        self.assertFalse(apply_upgrade(k, path))
        self.assertEqual(k.find_person(ROOM, "旧别名")["id"], entity["id"])

    def test_legacy_completion_repairs_only_unaudited_aliases_across_restarts(self):
        k = self.kb()
        room_config = {"wechat_account": ROBOT, "members_config_file": self.path.name}
        for index, reverse in enumerate((False, True)):
            path = self.root / f"legacy-{index}.json"
            name_kept, name_pending = f"甲{index}", f"乙{index}"
            kept, pending = f"手工补回{index}", f"漏修称呼{index}"
            shared = f"保留称呼{index}"
            removals = [(name_kept, [kept]), (name_pending, [pending])]
            if reverse:
                removals.reverse()
            path.write_text(json.dumps({"id": path.stem, "account": ROBOT, "room": ROOM,
                                        "remove_aliases": dict(removals)}), encoding="utf-8")
            preserved = k.entity(ROOM, name_kept, aliases=[kept], pinned=True)
            repaired = k.entity(ROOM, name_pending, aliases=[pending, shared], pinned=True)
            k.change_identity(ROOM, preserved["id"], OWNER, alias=kept, remove=True)
            self.now += timedelta(seconds=1)
            with k.connection() as db:
                k.entity_audit(ROOM, preserved["id"], "local-upgrade", "remove-aliases", preserved, [])
                db.execute("INSERT INTO applied_upgrades(account,upgrade_id,applied_at) VALUES(?,?,?)",
                           (ROBOT, path.stem, k.now()))
            k.change_identity(ROOM, preserved["id"], OWNER, alias=kept)

            for startup in range(2):
                with self.subTest(reverse=reverse, startup=startup):
                    members, reopened = open_knowledge(
                        {**room_config, "maintenance": {"upgrade_file": path.name}}, self.root)
                    try:
                        self.assertIsNone(reopened.resolve_person(ROOM, pending))
                        self.assertEqual(reopened.find_person(ROOM, kept)["id"], preserved["id"])
                        self.assertEqual(reopened.find_person(ROOM, shared)["id"], repaired["id"])
                        self.assertIsNotNone(reopened.connection().execute(
                            "SELECT 1 FROM applied_upgrades WHERE account=? AND upgrade_id=?",
                            (ROBOT, path.stem)).fetchone())
                    finally:
                        members.close()

    def test_verified_nickname_denial_cleans_directory_memory_and_restored_seed(self):
        k = self.kb()
        entity = k.entity(ROOM, "示例甲", aliases=["错误外号", "保留别名"], pinned=True)
        source = self.record("我不是错误外号", sender=OTHER)
        k.link(ROOM, OTHER, "示例甲", OWNER)
        memory = k.add_memory(ROOM, entity["id"], "过去称呼", "群内玩笑", "示例甲就是错误外号", OWNER)
        other_group = k.entity(OTHER_ROOM, "示例乙", aliases=["错误外号"], pinned=True)
        path = self.root / "upgrade.json"
        path.write_text(json.dumps({"id": "nickname-denial", "account": ROBOT, "room": ROOM,
                                    "nickname_denials": [{"wxid": OTHER, "person_key": "person:示例甲",
                                                          "message_id": source, "aliases": ["错误外号"],
                                                          "effective_on": "2026-10-10"}]}), encoding="utf-8")
        seed = self.root / "seed.json"
        seed.write_text(json.dumps({"groups": {ROOM: [{"name": "示例甲", "aliases": ["错误外号"],
                                    "memories": [{"key": "另一个槽位", "content": "叫他错 误 外 号"}]}]}}), encoding="utf-8")
        for _ in range(2):
            apply_upgrade(k, path, seed_path=seed)
            with self.assertRaises(MemberError):
                self.store.recent_snapshot(ROOM, name="错误外号")
            self.assertEqual(self.store.resolve("保留别名", ROOM).wxid, OTHER)
            self.assertEqual(k.find_person(OTHER_ROOM, "错误外号")["id"], other_group["id"])
            self.assertEqual(k.admin_item(ROOM, memory)["status"], "forgotten")
            self.assertEqual(k.search(ROOM, "错误外号"), [])
            self.assertNotIn("错误外号", k.profile_candidates(ROOM)[0]["aliases"])
            with k.connection():
                self.assertIsNone(k.put(ROOM, entity["id"], "新的主题", "他人提及", "适合叫错误外号"))
            saved, = k.corrections.list(ROOM)
            self.assertEqual(saved.source["消息编号"], source)
        self.assertEqual(self.store.recent_rows(ROOM, limit=1)[0]["id"], source)

    def test_removed_alias_in_ordinary_description_does_not_retire_confirmed_name(self):
        k = self.kb()
        entity = k.entity(ROOM, "示例助手", aliases=["机器人本人"], pinned=True)
        item = k.add_memory(ROOM, entity["id"], "档案姓名", "人工确认",
                            "本群机器人本人的档案姓名是「示例助手」。", OWNER)
        k.change_identity(ROOM, entity["id"], OWNER, alias="机器人本人", remove=True)
        self.assertIsNone(k.resolve_person(ROOM, "机器人本人"))
        self.assertEqual(k.admin_item(ROOM, item)["status"], "active")

    def test_restore_new_database_replays_verified_nickname_journal_before_serving(self):
        k = self.kb()
        entity = k.entity(ROOM, "示例甲", aliases=["错误外号"], pinned=True)
        k.link(ROOM, OTHER, "示例甲", OWNER)
        source = self.record("别叫我错误外号", sender=OTHER)
        k.confirm_nickname_denial(ROOM, k.find_person(ROOM, "示例甲"),
            dict(scope="本群", subject_key="member:" + OTHER, subject="示例甲", relation="不接受的称呼",
                 object_key="错误外号", kind="状态", statement="示例甲不接受错误外号", names=("示例甲",), phrases=(),
                 effective_on="2026-10-10", observed_on="2026-10-10", source={"消息编号": source, "正文": "别叫我错误外号"}),
            source, persist=True)
        self.assertIn("错误外号", k.blocked_aliases(entity["id"]))
        config = json.loads(self.path.read_text(encoding="utf-8"))
        self.path.write_text(json.dumps({**config,"database_file":"restored.sqlite3"}), encoding="utf-8")
        seed = self.root / "old-seed.json"
        seed.write_text(json.dumps({"groups": {ROOM: [{"name": "示例甲", "aliases": ["错误外号"],
                                    "memories": [{"key": "外号", "content": "示例甲就是错误外号"}]}]}}), encoding="utf-8")
        members, restored = open_knowledge({"wechat_account": ROBOT, "members_config_file": self.path.name,
                                            "memory": {"seed_file": seed.name}}, self.root)
        try:
            self.assertIsNone(restored.resolve_person(ROOM, "错误外号"))
            self.assertEqual(restored.search(ROOM, "错误外号"), [])
            self.assertEqual(restored.corrections.list(ROOM)[0].source["消息编号"], source)
        finally:
            members.close()

    def test_failed_upgrade_rolls_back_identity_changes(self):
        k = self.kb()
        entity = k.entity(ROOM, "示例甲", aliases=["旧别名"], pinned=True)
        k.entity(ROOM, "示例乙", aliases=["占用的别名"], pinned=True)
        path = self.root / "bad-upgrade.json"
        payload = {"id": "bad", "account": ROBOT, "room": ROOM,
                   "remove_aliases": {"示例甲": ["旧别名"]},
                   "profiles": [{"name": "示例丙", "aliases": ["占用的别名"]}]}
        path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(MemberError):
            apply_upgrade(k, path)
        self.assertEqual(k.find_person(ROOM, "旧别名")["id"], entity["id"])
        self.assertIsNone(k.connection().execute("SELECT 1 FROM applied_upgrades WHERE upgrade_id='bad'").fetchone())

    def test_disconnected_queue_cannot_execute_old_management(self):
        k = self.kb()
        router = MaintenanceRouter(MaintenanceService(k, options={"default_room": ROOM}), self.service)
        router.process(Message("/管理 人物 新建 旧连接人物", OWNER, sender_id=OWNER, session_id="old"))
        with self.assertRaises(MemberError):
            k.find_person(ROOM, "旧连接人物")

    def test_flat_admin_commands_bind_alias_rename_remember_and_unbind(self):
        k = self.kb()
        service = MaintenanceService(k, options={"default_room": ROOM})
        router = MaintenanceRouter(service, self.service)
        self.store.record(self.message("大家好", sender=OTHER, data={"sender_wechat_name": "示例微信昵称", "self_wxid": ROBOT}))
        # 1. /成员 查看 M 编号
        router.process(Message("/成员", OWNER, sender_id=OWNER, session_id="test"))
        self.assertIn("示例微信昵称", self.backend.sent[-1][1])
        # 2. /绑定 通过微信昵称一步绑定并自动创建人物，同时同步 people 与 aliases
        router.process(Message("/绑定 示例微信昵称 示例人物乙", OWNER, sender_id=OWNER, session_id="test"))
        self.assertIn("已绑定", self.backend.sent[-1][1])
        self.assertEqual(self.store.display_name(OTHER, ROOM), "示例人物乙")
        self.assertEqual(self.store.at_display_name(OTHER, ROOM), "示例微信昵称")
        # 3. /别名 添加外号并同步到 MemberStore.resolve
        router.process(Message("/别名 示例人物乙 +乙哥", OWNER, sender_id=OWNER, session_id="test"))
        self.assertEqual(self.store.resolve("乙哥", ROOM).wxid, OTHER)
        # 4. /记住 新增人工记忆
        router.process(Message('/记住 示例人物乙 长语音 群内玩笑 "喜欢发超长语音"', OWNER, sender_id=OWNER, session_id="test"))
        self.assertEqual(k.search(ROOM, "长语音")[0]["name"], "示例人物乙")
        # 5. /人物 查看详情
        router.process(Message("/人物 示例人物乙", OWNER, sender_id=OWNER, session_id="test"))
        self.assertIn("示例微信昵称", self.backend.sent[-1][1])
        # 6. /解绑 解除微信绑定，保留人物资料
        router.process(Message("/解绑 示例人物乙", OWNER, sender_id=OWNER, session_id="test"))
        self.assertIsNone(k.find_person(ROOM, "示例人物乙")["wxid"])
        self.assertIsNone(self.store.find_by_wxid(OTHER, ROOM))

    def test_status_reply_is_grouped_chinese_without_raw_dump(self):
        k = self.kb()
        app = Mock(
            _connection_ready=True,
            config={"display_timezone": "Asia/Shanghai"},
            memory_options={"enabled": True, "batch_size": 50, "flush_seconds": 600},
            hourly_options={
                "enabled": True,
                "start_hour": 9,
                "end_hour": 23,
                "active_min_minutes": 120,
                "active_max_minutes": 180,
                "evening_min_minutes": 180,
                "evening_max_minutes": 300,
                "activity_window_minutes": 180,
                "daily_limit": 6,
                "cooldown_minutes": 45,
                "min_messages": 2,
                "min_speakers": 2,
                "context_limit": 200,
            })
        service = MaintenanceService(k, control=RuntimeControl(app), options={"default_room": ROOM})
        text = service.execute("状态", LOCAL_EDITOR, current_room=ROOM)
        self.assertIn(ROOM, text)
        self.assertIn("长期记忆", text)
        self.assertIn("主动发言：已开启", text)
        self.assertIn("静默", text)
        self.assertIn("日上限 6 次", text)
        self.assertIn("冷却 45 分钟", text)
        self.assertNotIn("{", text)

    def test_person_quarantine_restore_and_merge_keep_memories(self):
        k = self.kb()
        service = MaintenanceService(k, options={"default_room": ROOM})
        wrong = k.entity(ROOM, "误建人物", pinned=True)
        keep = k.entity(ROOM, "保留人物", aliases=["老名"], pinned=True)
        item = k.add_memory(ROOM, wrong["id"], "爱好", "人工确认", "喜欢吉他", OWNER)
        out = service.execute("人物 隔离 误建人物", LOCAL_EDITOR, current_room=ROOM)
        self.assertIn("已隔离", out)
        self.assertIsNone(k.resolve_person(ROOM, "误建人物"))
        self.assertEqual(k.search(ROOM, "吉他"), [])
        self.assertEqual(k.admin_item(ROOM, item)["content"], "喜欢吉他")
        self.assertIn("待补绑", service.execute("人物 列表", LOCAL_EDITOR, current_room=ROOM))
        self.assertIn("已恢复", service.execute(f"人物 恢复 #{wrong['id']}", LOCAL_EDITOR, current_room=ROOM))
        merged, moved = k.merge_person(ROOM, "误建人物", "保留人物", LOCAL_EDITOR)
        self.assertEqual(merged["name"], "保留人物")
        self.assertEqual(moved, 1)
        self.assertEqual(k.admin_item(ROOM, item)["entity_id"], merged["id"])
        self.assertIn("误建人物", json.loads(merged["aliases"]))
        self.assertEqual(k.find_person(ROOM, "误建人物")["id"], merged["id"])
        self.assertEqual(k.search(ROOM, "吉他")[0]["name"], "保留人物")

    def test_group_memory_is_listed_separately_from_people(self):
        k = self.kb()
        service = MaintenanceService(k, options={"default_room": ROOM})
        k.group_entity(ROOM)
        listing = service.execute("人物 列表", LOCAL_EDITOR, current_room=ROOM)
        self.assertNotIn("本群", listing)
        self.assertIn("本群", service.execute("人物 查看 本群", LOCAL_EDITOR, current_room=ROOM))


if __name__ == "__main__":
    unittest.main()
