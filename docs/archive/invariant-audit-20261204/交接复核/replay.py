"""冻结现场的业务契约复跑。只使用合成事件、进程内线程和本地 SQLite。"""
import csv
import json
import logging
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

OUT = Path(__file__).resolve().parent
ROOT = OUT.parent / "现场"
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT), str(ROOT / "native")]

import text_service as native
from tests.test_image_receiver import PNG, XML_WITH_ORIGINAL
from wxbot_framework.app.announcements import AnnouncementQueue, StartupGreeting
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.app.maintenance import MaintenanceRouter, MaintenanceService
from wxbot_framework.app.runtime import BotApplication
from wxbot_framework.config import ConfigStore
from wxbot_framework.conversation.members import MemberStore
from wxbot_framework.integrations.wechat import NativeTextBackend
from wxbot_framework.memory.knowledge import KnowledgeStore
from wxbot_framework.messaging import text_receipts
from wxbot_framework.messaging.delivery import ServiceFacade
from wxbot_framework.messaging.message import Message
from wxbot_framework.messaging.ordering import MessageWatermarks
from wxbot_framework.plugin_engine.context import PluginContext
from wxbot_framework.plugin_engine.manager import PluginManager

ROOM, BOT, PLAYER, OWNER = "111@chatroom", "wxid_robot", "wxid_player", "wxid_owner"
CAPS = {"group.text.receive", "group.text.send", "text.receive", "text.send"}
ROWS = []


def result(*row):
    ROWS.append(row)


def json_file(directory, name, value):
    path = directory / name
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


@contextmanager
def members_at(directory):
    directory.mkdir(parents=True, exist_ok=True)
    path = json_file(directory, "members.json", {
        "groups": {ROOM: []}, "owner_wxid": OWNER, "history_enabled": True,
        "database_file": "members.sqlite3",
    })
    members = MemberStore(path, BOT)
    try:
        yield members
    finally:
        members.close()


def query(members, sql):
    return [tuple(row) for row in members.connection().execute(sql)]


def ingress(members, *, router=None, dispatch=None):
    messages, learned = [], []
    plugins = SimpleNamespace(capture=MessageWatermarks().capture,
                              dispatch=dispatch or messages.append, is_active=lambda _: False)
    app = SimpleNamespace(config={"chat_allowlist": [ROOM]}, members=members, plugins=plugins,
                          maintenance_router=router,
                          memory_worker=SimpleNamespace(notify=lambda: learned.append(True)))
    return MessageIngress(app), messages, learned


def raw_event(seq, text, *, sender=BOT, kind=1, at=PLAYER):
    framed = (sender + ":\n" + text).encode()
    return native.ReceivedMediaMessageV4(type=kind, sender=ROOM.encode(), receiver=BOT.encode(), text=framed,
                           image_xml=framed, mention_source=f"<atuserlist>{at}</atuserlist>".encode(),
                           sequence=seq, thread_id=1, native_message_id=1000 + seq)


@contextmanager
def backend_for(entry, directory, *, runner=None, paced=False):
    config = {"wechat_pid": 1}
    with patch.object(native, "text_message_binding", return_value=(native.V4_EXPORT, native.ReceivedMediaMessageV4)):
        backend = NativeTextBackend(ROOT, config)
    raw = backend.raw
    raw.media_directory = directory.resolve()
    raw.router.set_account(BOT)
    raw._owns_bridge = True
    facade = ServiceFacade(text_delay=None if paced else {"enabled": False})
    facade.bind(backend)
    # 公开适配器只注册转换回调，替换实际启动动作。
    with patch.object(raw, "start", return_value=True):
        backend.start(entry)
    with patch.object(raw, "_read_account", return_value=BOT), \
         patch.object(raw, "_sender_wechat_name", return_value=None), \
         patch.object(raw, "_run", side_effect=runner or AssertionError("意外原生调用")):
        yield backend, facade
    raw._stop.set()


def receive(raw, event):
    # 真实接收循环收到一条事件后退出。清除的仅是回放用停止标记。
    events = iter((event,))

    def poll():
        packet = next(events, None)
        if packet is None:
            raw._stop.set()
        return packet

    raw._channel = SimpleNamespace(poll=poll)
    raw._receive_loop()
    assert raw.last_error is None
    raw._stop.clear()


def source(backend, seq, who=PLAYER, body="问题"):
    return Message(body, ROOM, sender_id=who, is_group=True, session_id=backend.session_id, sequence=seq)


def receipt_case(directory, count, *, clear=False, mismatched=False):
    with members_at(directory) as members:
        submit, dispatched, learned = ingress(members)
        clock = SimpleNamespace(seconds=1000.0)
        clock.monotonic = lambda: clock.seconds
        calls = []

        def run(mode, **options):
            assert mode == "--dispatch" and options["keep_loaded"]
            calls.append((clock.seconds, options))
            endpoint = len(calls) in (1, count)
            clock.seconds += 15 if endpoint else 0.2
            response = {"mode": mode, "pid": options["pid"], "target": ROOM, "code": 0,
                        "report_path": str(directory / f"原生报告-{len(calls)}.json"),
                        "wechat_version": "4.1.15.13", "cleanup_code": 0, "dll_unloaded": False,
                        "success": not endpoint}
            if not endpoint:
                response["report"] = {"completion_success": True, "target": ROOM,
                                      "text": options["text"], "at_members": ",".join(options["mentions"])}
                response["report_retained"] = False
            return response

        with backend_for(submit.submit, directory, runner=run, paced=True) as (backend, facade):
            def wait(seconds):
                clock.seconds += seconds
                return False

            context = PluginContext("复核", {}, facade, CAPS, member_store=members)
            pending, ids, callbacks = {}, [], []
            with patch.object(native, "time", clock), patch.object(text_receipts, "monotonic", clock.monotonic), \
                 patch.object(facade._cancel, "wait", side_effect=wait), \
                 patch("wxbot_framework.messaging.pacing.random.uniform", side_effect=lambda a, b: (a + b) / 2):
                for index in range(1, count + 1):
                    message = source(backend, index)
                    submit.submit(message)
                    ids.append(members.message_id(message))
                    body = "同文" if index in (1, count) else f"填充{index}"
                    output = context.reply_at(message, body, display_name="甲")
                    if index in (1, count):
                        assert isinstance(output, text_receipts.PendingText)
                        pending[index] = output
                        callback = output._callback
                        assert callable(callback)
                        output.on_confirmation(lambda i=index, fn=callback: (callbacks.append(i), fn()))
                    else:
                        assert output is True
                assert query(members, "SELECT source_id,status,output FROM reply_receipts WHERE output='' ORDER BY id") == [
                    (ids[0], "unconfirmed", ""), (ids[-1], "unconfirmed", "")]
                if clear:
                    (members.reset_context if clear == "上下文" else members.clear)(ROOM)
                # 只取首笔实际提交给原生入口的正文与艾特。接收序号独立于发送序号。
                first = calls[0][1]
                echo = raw_event(900, first["text"], at="wxid_other" if mismatched else first["mentions"][0])
                assert clock.seconds - calls[0][0] < 120
                receive(backend.raw, echo)
                assert len(dispatched) == count
                expected = count == 65 and not mismatched
                assert callbacks == ([count] if expected else [])
                assert not pending[1].confirmed and pending[count].confirmed == expected
                assert query(members, "SELECT source_id,status,output FROM reply_receipts WHERE source_id IN "
                             f"({ids[0]},{ids[-1]}) ORDER BY id") == [
                    (ids[0], "unconfirmed", ""),
                    (ids[-1], "submitted" if expected and not clear else "unconfirmed",
                     "同文" if expected and not clear else ""),
                ]
                stored = query(members, "SELECT session_id,sequence,reply_to,bot_generated FROM messages "
                               "WHERE bot_generated=1 AND (sequence=900 OR text='同文')")
                if expected and not clear:
                    assert stored == [("bot-reply", 0, ids[-1], 1)] and len(learned) == count
                else:
                    assert stored == [(backend.session_id, 900, 0, 1)] and len(learned) == count + 1
                receive(backend.raw, echo)
                assert callbacks == ([count] if expected else [])
                assert query(members, "SELECT COUNT(*) FROM messages WHERE bot_generated=1 AND "
                             "(sequence=900 OR text='同文')") == [(1,)]
                return round(clock.seconds - calls[0][0], 2)


def receipts(directory):
    observed = [receipt_case(directory / str(n), n) for n in (64, 65)]
    result("交接-一", "实现反例", "同一条迟到的首笔自身回显不得确认末笔",
           f"64/65 笔分别耗时 {observed} 秒；真实 SQLite 回执与正文归属；见报告交接一")
    receipt_case(directory / "清空", 65, clear=True)
    receipt_case(directory / "上下文", 65, clear="上下文")
    receipt_case(directory / "艾特不符", 65, mismatched=True)
    result("交接-二", "已证明局部规则", "艾特完全匹配才确认；清空封存旧回执更新",
           "各 65 笔，分别改变回显艾特、物理清空或重置上下文；见报告交接二")


def announcements(directory):
    with members_at(directory) as members:
        k = KnowledgeStore(members)
        k.initialize()
        sent = []
        first = text_receipts.PendingText(ROOM, "甲", (), 0)
        outcomes = iter((first, True, False, True, False, True))

        def send(room, body):
            assert room == ROOM
            sent.append(body.strip())
            return next(outcomes)

        facade = ServiceFacade(text_delay={"enabled": False})
        notices = [{"id": "甲", "room": ROOM, "text": "甲"}, {"id": "乙", "room": ROOM, "text": "乙"}]

        def app_for(queue, greeting):
            app = object.__new__(BotApplication)
            app.service, app.members = facade, members
            app.backend_factory = lambda: SimpleNamespace(session_id=uuid4().hex, start=lambda _: True,
                                                          pid=1, stop=lambda: True, send_text=send)
            app._startup_messages_attempted = False
            app.startup_notice, app.startup_greeting = queue, greeting
            return app

        q = AnnouncementQueue(k, facade, notices, run_id="一")
        assert q.status("甲")["status"] == "waiting"
        app = app_for(q, StartupGreeting(k, facade, {"room": ROOM, "text": "问候"}))
        app._connect()
        assert sent == ["甲", "乙"] and app._connection_ready
        first.confirm()
        assert first.confirmed and q.status("甲")["status"] == "unknown" and q.status("乙")["status"] == "sent"
        facade.close()
        app._connect()
        assert sent == ["甲", "乙"] and not q.send("甲")
        assert not q.resend("乙") and q.status("乙")["status"] == "unknown"
        q2 = AnnouncementQueue(k, facade, notices, run_id="二")
        facade.close()
        app_for(q2, None)._connect()
        assert sent == ["甲", "乙", "乙", "甲", "乙"]
        assert q2.status("甲")["status"] == "sent" and q2.status("乙")["status"] == "unknown"
        q3 = AnnouncementQueue(k, facade, notices[:1], run_id="三")
        greeting = StartupGreeting(k, facade, {"room": ROOM, "text": "问候"})
        app3 = app_for(q3, greeting)
        facade.close()
        app3._connect()
        facade.close()
        app3._connect()
        assert sent[-1] == "问候" and len(sent) == 6 and not greeting.send()
        assert query(members, "SELECT notice_id,run_id,status FROM startup_notice_attempts ORDER BY id") == [
            ("甲", "一", "unknown"), ("乙", "一", "sent"), ("乙", "一", "unknown"),
            ("甲", "二", "sent"), ("乙", "二", "unknown")]
        result("交接-三", "实现反例", "迟到确认未推进公告账本；同群公告按编号独立重试",
               "真实启动入口和 SQLite；五次公告、一条问候；见报告交接三")

        failed = AnnouncementQueue(k, facade, [{"id": "丙", "room": ROOM, "text": "丙"}], run_id="四")
        app4 = app_for(failed, None)
        with members.transaction() as db:
            db.execute("""CREATE TRIGGER reject_attempt BEFORE INSERT ON startup_notice_attempts
                          BEGIN SELECT RAISE(ABORT,'合成写失败'); END""")
        try:
            facade.close()
            app4._connect()
        except Exception as error:
            assert "合成写失败" in str(error)
        else:
            raise AssertionError("应传播登记失败")
        assert app4._connection_ready and app4._startup_messages_attempted
        facade.close()
        app4._connect()
        assert len(sent) == 6 and failed.status("丙")["last_attempt"] is None
        with members.transaction() as db:
            db.execute("DROP TRIGGER reject_attempt")
            db.execute("""CREATE TRIGGER reject_completion BEFORE UPDATE ON startup_notice_attempts
                          BEGIN SELECT RAISE(ABORT,'合成收尾写失败'); END""")
        facade.close()
        attempts = []

        def successful_send(room, body):
            attempts.append((room, body.strip()))
            return True

        q4 = AnnouncementQueue(k, facade, notices[:1], run_id="五")
        app5 = app_for(q4, None)
        factory = app5.backend_factory
        def make_successful():
            backend = factory()
            backend.send_text = successful_send
            return backend
        app5.backend_factory = make_successful
        # 甲已有历史 sent，维护者强制重发才触发此次写失败。
        app5._connect()
        try:
            q4.resend("甲")
        except Exception as error:
            assert "合成收尾写失败" in str(error)
        else:
            raise AssertionError("收尾写失败应传播")
        assert attempts == [(ROOM, "甲")] and q4.status("甲")["status"] == "sending"
        with members.transaction() as db:
            db.execute("DROP TRIGGER reject_completion")
        facade.close()
        q5 = AnnouncementQueue(k, facade, notices[:1], run_id="六")
        app6 = app_for(q5, None)
        app6.backend_factory = make_successful
        app6._connect()
        assert attempts == [(ROOM, "甲"), (ROOM, "甲")] and q5.status("甲")["status"] == "sent"

        result("交接-四", "实现反例", "公告首次登记写失败会离开连接入口并消耗启动机会",
               "真实 SQLite 注入首写与收尾失败，重连和新运行复试；见报告交接四")


def plugins(directory):
    directory.mkdir()
    store = ConfigStore(json_file(directory, "bot.json", {"plugins": {"echo": {"enabled": True}}}))
    manager = PluginManager(ROOT / "plugins", store, ServiceFacade(), CAPS)
    manager.load_one("echo")
    old = manager.records["echo"]
    try:
        with patch.object(old.instance, "has_pending_callbacks", return_value=True, create=True):
            manager.reload("echo")
            assert manager.records["echo"] is old and old.active and "echo" in manager.load_errors
            try:
                manager.disable("echo")
            except RuntimeError:
                pass
            else:
                raise AssertionError("忙碌停用应拒绝")
            assert store.load()["plugins"]["echo"]["enabled"] and old.active
        unloading, release_unload = threading.Event(), threading.Event()

        def hold_unload(_):
            unloading.set()
            release_unload.wait(4)

        with patch.object(old.instance, "on_unload", side_effect=hold_unload, create=True):
            reload_thread = threading.Thread(target=manager.reload, args=("echo",))
            reload_thread.start()
            try:
                assert unloading.wait(2)
                current = manager.records["echo"]
                assert current is not old and current.active and current.thread.is_alive()
                assert old.thread.is_alive() and not old.active
            finally:
                release_unload.set()
                reload_thread.join(4)
        assert not reload_thread.is_alive() and not old.thread.is_alive()
        with patch.object(current.instance, "on_unload", side_effect=RuntimeError("合成卸载异常"), create=True) as unload:
            manager.disable("echo")
        assert unload.call_count == 1 and not current.thread.is_alive()
        assert current.module_name not in sys.modules and not manager.is_active("echo")
        assert not store.load()["plugins"]["echo"]["enabled"]
        fresh = PluginManager(ROOT / "plugins", store, ServiceFacade(), CAPS)
        fresh.reload("echo")
        assert not fresh.is_active("echo")
        manager.enable("echo")
        active = manager.records["echo"]
        with patch.object(store, "save", side_effect=OSError("合成保存失败")):
            try:
                manager.disable("echo")
            except OSError:
                pass
            else:
                raise AssertionError("保存失败应传播")
        assert active.join() and not manager.is_active("echo") and store.load()["plugins"]["echo"]["enabled"]
        fresh.reload("echo")
        assert fresh.is_active("echo")
        assert not fresh.shutdown()
    finally:
        assert not manager.shutdown()
    result("交接-五", "已证明局部规则", "忙碌保留旧实例；保存失败造成运行态与磁盘分叉",
           "真实 echo 生命周期及配置，注入后台忙、卸载重叠、卸载异常与配置写失败；见报告交接五")


def commands_forward_images(directory):
    with members_at(directory) as members:
        k = KnowledgeStore(members)
        k.initialize()
        replies, dispatched, learned = [], [], []
        facade = ServiceFacade(text_delay={"enabled": False})
        mock = SimpleNamespace(session_id="指令", stop=lambda: True,
                               send_text=lambda chat, body: replies.append((chat, body)) or True)
        facade.bind(mock)
        router = MaintenanceRouter(MaintenanceService(k, options={"default_room": ROOM}), facade)
        from plugins.knowledge import Plugin
        plugin = Plugin()
        plugin.members, plugin.knowledge = members, k
        context = PluginContext("知识", {}, facade, CAPS, member_store=members)

        def dispatch(message):
            dispatched.append(message)
            plugin.on_message(message, context)

        entry, _, notices = ingress(members, router=router, dispatch=dispatch)
        router.start()
        try:
            entry.submit(source(mock, 1, body="@机器人\u2005 /画图 合成"))
            entry.submit(source(mock, 2, body="/成员"))
            entry.submit(Message("/成员", OWNER, sender_id=OWNER, session_id=mock.session_id, sequence=3))
            entry.submit(source(mock, 4, body="/help"))
            with router.queue.all_tasks_done:
                assert router.queue.all_tasks_done.wait_for(lambda: router.queue.unfinished_tasks == 0, timeout=3)
            assert [m.sequence for m in dispatched] == [1, 4]
            assert any("没认出来" in body or "是不是想用" in body for _, body in replies)
            assert any("维护" in body for _, body in replies)
            assert any(chat == OWNER for chat, _ in replies)
            assert query(members, "SELECT COUNT(*) FROM messages WHERE sequence=3") == [(0,)]
        finally:
            router.close()
        result("交接-六", "已证明局部规则", "维护指令先被路由；知识插件处理未知指令和帮助",
               "四条消息进入真实入口与维护线程；见报告交接六")

        entry, delivered, learned = ingress(members)
        card = ("<appmsg><type>19</type><title>样例</title><recorditem><![CDATA["
                "<recordinfo><datalist><dataitem datatype='1'><sourcename>原作者</sourcename>"
                "<datadesc>/管理 帮助</datadesc></dataitem></datalist></recordinfo>"
                "]]></recorditem></appmsg>")
        with backend_for(entry.submit, directory / "媒体") as (backend, _):
            raw = backend.raw
            receive(raw, raw_event(31, card, sender=PLAYER, kind=49))
            receive(raw, raw_event(32, "<appmsg><type>7</type></appmsg>", sender=PLAYER, kind=49))
            assert query(members, "SELECT sender_id,context_kind,text FROM messages WHERE sequence=31") == [
                (PLAYER, "forwarded", "[合并转发] 样例\n原作者：/管理 帮助")]
            assert not delivered and len(learned) == 1
            result("交接-七", "已证明局部规则", "合并转发仅编号入库与通知学习",
                   "真实原生映射两事件、SQLite 一行、插件零次；见报告交接七")

            proceed, started = threading.Event(), threading.Event()
            calls = []

            def download(metadata, path):
                calls.append(bool(metadata.cdnbigimgurl))
                if len(calls) == 1:
                    return False
                if len(calls) == 3:
                    started.set()
                    assert proceed.wait(3)
                path.write_bytes(PNG)
                return True

            with patch.object(raw, "_download_image", side_effect=download):
                # _map_message 在 receive loop 中要求当前连接仍有效，故用单个真实映射调用投递媒体。
                assert raw._map_message(raw_event(33, XML_WITH_ORIGINAL, sender=PLAYER, kind=3)) is None
                receiver = raw._image_receiver
                try:
                    with receiver._queue.all_tasks_done:
                        assert receiver._queue.all_tasks_done.wait_for(lambda: receiver._queue.unfinished_tasks == 0, 3)
                    assert calls == [True, False] and len(delivered) == 1
                    event = delivered[0]
                    assert event.type == 3 and event.image_status == "ready"
                    assert Path(event.data["image_path"]).read_bytes() == PNG
                    assert not query(members, "SELECT id FROM messages WHERE sequence=33")
                    assert len(learned) == 1
                    assert raw._map_message(raw_event(34, XML_WITH_ORIGINAL, sender=PLAYER, kind=3)) is None
                    assert started.wait(3)
                    receiver.close(timeout=0)
                    proceed.set()
                finally:
                    proceed.set()
                    receiver.close(timeout=4)
                assert calls == [True, False, True] and not receiver.is_alive and len(delivered) == 1
                assert not query(members, "SELECT id FROM messages WHERE sequence=34")
            result("交接-八", "已证明局部规则", "图片 ready 可入文件库和插件，消息历史只接收类型 1",
                   "真实异步接收和文件提交；一条完成、一条取消，三次下载调用；见报告交接八")



def reports_and_cancel(directory):
    with members_at(directory) as members:
        entry, _, _ = ingress(members)
        calls = []
        report = directory / "迟到报告.json"

        def runner(mode, **options):
            calls.append(options)
            code = 170 if len(calls) == 1 else 0
            return {"mode": mode, "pid": options["pid"], "target": ROOM, "code": code,
                    "report_path": str(report), "wechat_version": "4.1.15.13",
                    "cleanup_code": 0, "dll_unloaded": False, "success": False}

        with backend_for(entry.submit, directory, runner=runner) as (backend, facade):
            context = PluginContext("复核", {}, facade, CAPS, member_store=members)
            message = source(backend, 1)
            entry.submit(message)
            with patch.object(facade._cancel, "wait", return_value=False) as waits:
                pending = context.reply_at(message, "报告正文", display_name="甲")
            assert [call.args[0] for call in waits.call_args_list] == [0, 0.3]
            assert len(calls) == 2 and query(members, "SELECT status FROM reply_receipts") == [("unconfirmed",)]
            payload = {"completion_success": True, "target": ROOM, "text": calls[-1]["text"],
                       "at_members": "wxid_other"}
            report.write_text(json.dumps(payload), encoding="utf-8")
            started = pending.started
            with patch.object(text_receipts, "monotonic", side_effect=[started + 1, started + 2, started + 3]):
                backend.raw._after_poll()
                assert not pending.confirmed
                payload["at_members"] = PLAYER
                report.write_text(json.dumps(payload), encoding="utf-8")
                backend.raw._after_poll()
                backend.raw._after_poll()
            assert pending.confirmed and query(members, "SELECT status,output FROM reply_receipts") == [
                ("submitted", "报告正文")]
            assert query(members, "SELECT COUNT(*) FROM messages WHERE session_id='bot-reply'") == [(1,)]
            # 取消发生在节奏等待期，尚未到原生提交和回执创建。
            cancelled = source(backend, 2)
            entry.submit(cancelled)
            def cancel(_):
                facade.cancel_pending()
                return True
            with patch.object(facade._cancel, "wait", side_effect=cancel):
                try:
                    context.reply(cancelled, "取消")
                except RuntimeError as error:
                    assert "取消" in str(error)
                else:
                    raise AssertionError("等待期取消应阻止提交")
            assert len(calls) == 2 and query(members, "SELECT COUNT(*) FROM reply_receipts") == [(1,)]
    with members_at(directory) as reopened:
        assert query(reopened, "SELECT status,output FROM reply_receipts") == [("submitted", "报告正文")]
    result("交接-九", "已证明局部规则", "独立精确报告可确认；已取消的待发请求不建回执",
           "一次忙碌重试、三次报告轮询、一次等待取消与一次重开；见报告交接九")


def main():
    logging.basicConfig(level=logging.CRITICAL)
    work = OUT / ("复跑-" + uuid4().hex[:10])
    work.mkdir()
    receipts(work / "回执")
    announcements(work / "公告")
    plugins(work / "插件")
    commands_forward_images(work / "接收")
    reports_and_cancel(work / "报告")
    assert len(ROWS) == len({row[0] for row in ROWS}) == 9
    with (OUT / "results.tsv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, delimiter="\t", lineterminator="\n")
        writer.writerow(("id", "status", "rule", "evidence"))
        writer.writerows(ROWS)
    print(f"通过 {len(ROWS)} 项断言组，证据目录 {work.name}")


if __name__ == "__main__":
    main()
