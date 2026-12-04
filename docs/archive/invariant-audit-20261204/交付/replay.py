"""冻结现场的离线重放。仅使用合成输入和内存数据库。"""
import csv
import json
import logging
import sqlite3
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

OUTPUT = Path(__file__).resolve().parent
ROOT = OUTPUT.parent / "现场"
sys.path[:0] = [str(ROOT), str(ROOT / "native")]

import text_service as native
from plugins.idiom_chain import Plugin
from plugins.idiom_chain.lexicon import Lexicon
from wxbot_framework.app.announcements import AnnouncementQueue, StartupGreeting, send_startup_messages
from wxbot_framework.app.bootstrap import release
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.app.runtime import BotApplication
from wxbot_framework.conversation.members import SnapshotExpired
from wxbot_framework.conversation.room_state import RoomStateStore
from wxbot_framework.integrations.llm import LLMError
from wxbot_framework.integrations.wechat import NativeTextBackend
from wxbot_framework.messaging import text_receipts
from wxbot_framework.messaging.delivery import ServiceFacade
from wxbot_framework.messaging.message import Message
from wxbot_framework.messaging.ordering import MessageWatermarks
from wxbot_framework.messaging.text_receipts import PendingText, TextNotSubmitted
from wxbot_framework.plugin_engine.context import PluginContext
from wxbot_framework.plugin_engine.manager import PluginManager, PluginRecord
from wxbot_framework.storage.migrations import MEMORY_SCHEMA, initialize_base_schema

ROOM, OTHER, BOT, PLAYER = "111@chatroom", "222@chatroom", "wxid_robot", "wxid_player"
LOG = logging.getLogger("离线重放")


class Clock:
    def __init__(self):
        self.seconds = 1000.0
        self.waits = []

    def monotonic(self):
        return self.seconds

    def advance(self, seconds):
        self.seconds += seconds


def native_case(count, *, slow=False, mismatched=False):
    clock = Clock()
    starts, calls, guards, echoed, received = [], [], [], [], []
    facade = ServiceFacade()
    with patch.object(native, "text_message_binding", return_value=(native.V2_EXPORT, native.ReceivedTextMessageV2)):
        backend = NativeTextBackend(ROOT, {"wechat_pid": 1})
    raw = backend.raw
    raw.router.set_account(BOT)
    raw._owns_bridge = True
    facade.bind(backend)
    cancel = facade._cancel

    def wait(seconds):
        assert facade._send_lock.locked()
        clock.waits.append(seconds)
        clock.advance(seconds)
        return cancel.is_set()

    @contextmanager
    def guard():
        guards.append(clock.seconds)
        yield

    def dispatch(mode, **options):
        assert mode == "--dispatch" and facade._send_lock.locked()
        starts.append(clock.seconds)
        calls.append(options)
        endpoint = len(calls) in (1, count)
        clock.advance(15 if slow or endpoint else 0.2)
        success = not (slow or endpoint)
        report = ({"completion_success": True, "target": options["target"], "text": options["text"],
                   "at_members": ",".join(options["mentions"])} if success else {})
        return {"code": 0, "success": success, "cleanup_code": 0, "report": report}

    def publish(_pid, protocol, data, _raw):
        received.append(Message.from_native(protocol, data, backend.session_id))
        raw._stop.set()

    def poll():
        assert not echoed
        echoed.append(True)
        last = calls[-1]
        at = "wxid_other" if mismatched else last["mentions"][0]
        return SimpleNamespace(type=1, sender=ROOM.encode(), receiver=BOT.encode(),
                               text=(BOT + ":\n" + last["text"]).encode(),
                               mention_source=f"<atuserlist>{at}</atuserlist>".encode(),
                               sequence=1, thread_id=1)
    raw.register_msg_handler(publish)
    with patch.object(native, "time", clock), patch.object(text_receipts, "monotonic", clock.monotonic), \
            patch.object(cancel, "wait", side_effect=wait), patch.object(raw, "_read_account", return_value=BOT), \
            patch.object(raw, "_sender_wechat_name", return_value=None), patch.object(raw, "_run", side_effect=dispatch), \
            patch("wxbot_framework.messaging.pacing.random.uniform", side_effect=lambda low, high: (low + high) / 2):
        items = []
        for index in range(count):
            body = "同文" if index in (0, count - 1) else f"填充{index}"
            items.append(facade.send_at_text(ROOM, body, [PLAYER], expected_session=backend.session_id,
                                             display_names=["甲"], delivery_guard=guard))
        assert len(guards) == len(clock.waits) == len(calls) == count
        assert all(0.1 <= delay <= 0.6 for delay in clock.waits)
        assert isinstance(items[0], PendingText) and isinstance(items[-1], PendingText)
        confirmations = []
        items[-1].on_confirmation(lambda: confirmations.append("末笔"))
        raw._channel = SimpleNamespace(poll=poll)
        raw._receive_loop()
        assert raw.last_error is None and len(received) == 1
        assert not items[0].confirmed
        assert len(confirmations) == int(items[-1].confirmed)
        return items[-1].confirmed, clock.seconds - starts[0], received[0]


def send_guards():
    attempts = []
    guards = []

    def send(room, text):
        attempts.append(text)
        if len(attempts) < 3:
            raise TextNotSubmitted("忙")
        return True

    @contextmanager
    def guard():
        guards.append(True)
        yield

    backend = SimpleNamespace(session_id="甲", send_text=send, stop=lambda: True)
    facade = ServiceFacade(text_delay={"enabled": False})
    facade.bind(backend)
    cancel = facade._cancel
    receipts = []
    with patch.object(cancel, "wait", return_value=False) as wait:
        result = facade.send_text(ROOM, "正文", expected_session="甲", delivery_guard=guard, receipt=receipts.append)
        assert isinstance(result, TextNotSubmitted) and receipts == [result]
        assert [entry.args[0] for entry in wait.call_args_list] == [0, 0.3]
    assert len(guards) == len(attempts) == 2
    with patch.object(cancel, "wait", side_effect=lambda _: (facade.cancel_pending() or True)):
        try:
            facade.send_text(ROOM, "取消")
        except RuntimeError:
            pass
        else:
            raise AssertionError("取消后仍成功")
    assert len(attempts) == 2
    facade.close()
    facade.bind(SimpleNamespace(session_id="乙", send_text=send, stop=lambda: True))
    try:
        facade.send_text(ROOM, "旧消息", expected_session="甲")
    except RuntimeError:
        pass
    else:
        raise AssertionError("旧连接仍可发送")
    assert len(attempts) == 2 and facade.send_text(ROOM, "新消息", expected_session="乙")
    facade.close()


class Memory:
    def __init__(self):
        self.account = BOT
        self.groups = {ROOM, OTHER}
        self.database = SimpleNamespace(lock=threading.RLock())
        self.lock = self.database.lock
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        initialize_base_schema(self.db)
        self.db.executescript(MEMORY_SCHEMA)
        self.members = self
        self.replies = []

    def connection(self):
        return self.db

    @contextmanager
    def transaction(self):
        with self.lock, self.db:
            yield self.db

    def _room(self, room):
        assert room in self.groups

    def now(self):
        return datetime.now(timezone.utc)

    def message_id(self, _message):
        return 8

    def record_bot_reply(self, room, text, **_options):
        self.replies.append((room, text))


def late_receipt():
    memory = Memory()
    ctx = PluginContext("合成", {}, None, (), member_store=memory)
    msg = Message("提问", ROOM, is_group=True)
    first, second = (PendingText(ROOM, "回复", (), 1) for _ in range(2))
    ctx._receipt(msg, "text", text="有效")(first)
    first.confirm()
    first.confirm()
    ctx._receipt(msg, "text", text="过期")(second)
    db = memory.connection()
    db.execute("INSERT INTO chat_buffers(account,room,generation,context_floor,local_day) VALUES(?,?,1,8,'2026-12-04')",
               (BOT, ROOM))
    second.confirm()
    assert [row[0] for row in db.execute("SELECT status FROM reply_receipts ORDER BY id")] == ["submitted", "unconfirmed"]
    assert memory.replies == [(ROOM, "有效")]
    db.close()


def watermark():
    first = MessageWatermarks()
    room = first.capture(Message("甲", ROOM, sequence=900))
    other = first.capture(Message("乙", OTHER, sequence=1))
    assert first.capture(room) is room and first.latest(ROOM) == 1 and first.latest(OTHER) == 2
    restarted = MessageWatermarks()
    assert restarted.latest(ROOM) == 0
    new = restarted.capture(room)
    assert new.dispatch_sequence == 1 and new.dispatch_epoch != room.dispatch_epoch
    return first, restarted


def idioms():
    memory = Memory()
    store = RoomStateStore(memory)
    tracker = MessageWatermarks()

    class Context:
        config = {"bot_rescues": 1}
        room_state = store
        logger = LOG
        outcome = True
        acted = 0

        @property
        def message_epoch(self):
            return tracker.epoch

        def message_watermark(self, room):
            return tracker.latest(room)

        def personality(self, _message):
            return SimpleNamespace(name="熟人损友")

        def llm_for(self, *args, **kwargs):
            def unavailable(*_args):
                raise LLMError("合成判定失败")
            return SimpleNamespace(complete_json=unavailable)

        def reply(self, *args, **kwargs):
            self.acted += 1
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

        reply_at = reply

    ctx = Context()
    game = Plugin()

    def message(body):
        return tracker.capture(Message(body, ROOM, sender_id=PLAYER, is_group=True))

    def play(body):
        game.on_message(message(body), ctx)

    lexicon = Lexicon(words=["一心一意", "意气风发", "发扬光大", "大公无私"])
    with patch("plugins.idiom_chain.judge.Lexicon", return_value=lexicon):
        game.on_load(ctx)
        old = message("意气风发")
        play("成语接龙")
        assert game.games[ROOM].chain.ready_sequence == 2
        assert ctx.config["bot_rescues"] == 1 and game.games[ROOM].rescues_left == 3
        game.on_message(old, ctx)
        assert ctx.acted == 1
        ctx.outcome = False
        play("意气风发")
        ctx.outcome = SnapshotExpired("取消")
        play("意气风发")
        assert (game.games[ROOM].rounds, store.get(ROOM, "idiom_chain")["ready_sequence"]) == (0, 2)
        ctx.outcome = True
        play("意味深长")
        assert game.games[ROOM].rounds == 0
        play("意气风发")
        assert game.games[ROOM].rounds == 1
        cut = game.games[ROOM].chain.ready_sequence
        game.on_unload(ctx)
        game = Plugin()
        game.on_load(ctx)
        play("接龙状态")
        assert game.games[ROOM].chain.ready_sequence == cut
        tracker = MessageWatermarks()
        game = Plugin()
        game.on_load(ctx)
        play("接龙状态")
        assert (game.games[ROOM].rounds, game.games[ROOM].chain.ready_sequence) == (1, 0)
        play("大公无私")
        state = store.get(ROOM, "idiom_chain")
        assert state["rounds"] == 2 and state["rescues_left"] == 2 and state["used"] == ["一心一意"]
        play("意气风发")
        assert game.games[ROOM].rounds == 3 and game.games[ROOM].scores == {PLAYER: 3}
        ctx.outcome = False
        play("退出接龙")
        assert store.get(ROOM, "idiom_chain") is not None
        ctx.outcome = True
        with patch.object(store, "clear", side_effect=sqlite3.OperationalError("写入失败")):
            play("退出接龙")
            assert ROOM not in game.games
        tracker = MessageWatermarks()
        game = Plugin()
        game.on_load(ctx)
        play("接龙状态")
        assert game.games[ROOM].rounds == 3
        play("退出接龙")
        assert store.get(ROOM, "idiom_chain") is None
    memory.db.close()


def announcements():
    memory = Memory()
    sent = []

    def send(room, body, *, expected_session):
        body = body.strip()
        sent.append((body, expected_session))
        return body != "甲公告" or expected_session == "乙连接"

    service = SimpleNamespace(session_id=None, send_text=send)
    notices = [{"id": "甲", "room": ROOM, "text": "甲公告"}, {"id": "乙", "room": ROOM, "text": "乙公告"}]
    queue = AnnouncementQueue(memory, service, notices, run_id="甲运行")
    greeting = StartupGreeting(memory, service, {"room": ROOM, "text": "问候"})
    assert queue.status("甲")["status"] == "waiting" and not send_startup_messages(queue, greeting)
    service.session_id = "甲连接"
    assert not send_startup_messages(queue, greeting)
    assert [name for name, _ in sent] == ["甲公告", "乙公告"]
    assert queue.status("甲")["status"] == "unknown" and queue.status("乙")["status"] == "sent"
    service.session_id = "乙连接"
    assert not send_startup_messages(queue, greeting) and len(sent) == 2
    assert queue.resend("甲") and len(sent) == 3
    assert send_startup_messages(queue, greeting) and len(sent) == 4
    queue = AnnouncementQueue(memory, service, notices, run_id="乙运行")
    greeting = StartupGreeting(memory, service, {"room": ROOM, "text": "问候"})
    assert send_startup_messages(queue, greeting) and len(sent) == 5
    assert not send_startup_messages(queue, greeting) and len(sent) == 5
    assert queue.status("甲")["last_attempt"]["status"] == "sent"
    with patch.object(queue, "_record_attempt", side_effect=sqlite3.OperationalError("写入失败")):
        try:
            queue.resend("甲")
        except sqlite3.OperationalError:
            pass
        else:
            raise AssertionError("登记失败未传播")
    assert len(sent) == 5
    runtime_queue = AnnouncementQueue(memory, service, [{"id": "丙", "room": ROOM, "text": "丙公告"}])
    app = object.__new__(BotApplication)
    app.service = service
    service.bind = lambda _candidate: None
    app.backend_factory = lambda: SimpleNamespace(start=lambda _emit: True, pid=1)
    app.sync_wechat_directory = lambda: None
    app._startup_messages_attempted = False
    app.startup_notice, app.startup_greeting = runtime_queue, None
    with patch.object(runtime_queue, "_record_attempt", side_effect=sqlite3.OperationalError("写入失败")):
        try:
            app._connect()
        except sqlite3.OperationalError:
            pass
        else:
            raise AssertionError("启动公告登记失败未离开连接入口")
    assert app._connection_ready and app._startup_messages_attempted and len(sent) == 5
    app._send_startup_messages()
    assert len(sent) == 5
    memory.db.close()


def lifecycle():
    actions = []
    fail = True

    def disconnect():
        actions.append("断开")
        return not fail

    app = SimpleNamespace(stop_event=SimpleNamespace(set=lambda: actions.append("停止")),
                          service=SimpleNamespace(cancel_pending=lambda: actions.append("取消")),
                          _disconnect=disconnect, maintenance_router=None, hourly_scheduler=None,
                          memory_worker=SimpleNamespace(close=lambda: actions.append("后台")),
                          plugins=SimpleNamespace(shutdown=lambda: actions.append("插件") or ()),
                          members=SimpleNamespace(close=lambda: actions.append("数据库")), last_cleanup=None)
    try:
        release(app)
    except RuntimeError:
        pass
    else:
        raise AssertionError("清理失败未报告")
    assert actions == ["停止", "取消", "断开", "后台", "插件"]
    fail = False
    release(app)
    assert actions[5:] == ["停止", "取消", "断开", "后台", "插件", "数据库"]


def ingress():
    tracker = MessageWatermarks()
    events = []

    def record(message):
        events.append(("落库", tracker.latest(ROOM), message.dispatch_sequence))
        raise sqlite3.OperationalError("合成失败")

    app = SimpleNamespace(config={"chat_allowlist": [ROOM]},
                          plugins=SimpleNamespace(capture=tracker.capture, is_active=lambda name: False,
                                                  dispatch=lambda msg: events.append(("分发", msg.dispatch_sequence))),
                          members=SimpleNamespace(record=record, groups={ROOM}, profile_queries=SimpleNamespace(prepare=lambda msg: msg)))
    entry = MessageIngress(app)
    entry.submit(Message("过滤", OTHER, is_group=True))
    entry.submit(Message("仅记录", ROOM, is_group=True, data={"dispatch_to_plugins": False}))
    entry.submit(Message("继续分发", ROOM, is_group=True))
    assert events == [("落库", 1, 1), ("落库", 2, 2), ("分发", 2)] and tracker.latest(OTHER) == 0


def plugin_dispatch():
    snapshots, deliveries = [], []
    directory = ROOT / "plugins"
    service = ServiceFacade(text_delay={"enabled": False})
    backend = SimpleNamespace(session_id="甲", stop=lambda: True,
                              send_text=lambda room, text: deliveries.append((room, text)) or True)
    service.bind(backend)
    store = SimpleNamespace(path=ROOT / "bot_config.example.json", load=lambda: {})
    state = SimpleNamespace(snapshot=lambda room: snapshots.append(room) or {})
    manager = PluginManager(directory, store, service, {"group.text.receive", "group.text.send", "text.receive", "text.send"})
    manager.room_state_store = state
    manager.load_one("echo")
    record = manager.records["echo"]
    try:
        manager.dispatch(Message("echo 合成", ROOM, sender_id=PLAYER, is_group=True, session_id="甲"))
        assert record.queue.unfinished_tasks == 0 or record.thread.is_alive()
        with record.queue.all_tasks_done:
            assert record.queue.all_tasks_done.wait_for(lambda: record.queue.unfinished_tasks == 0, timeout=3)
        assert snapshots == [ROOM] and manager._message_watermarks.latest(ROOM) == 1
        assert deliveries == [(ROOM, "合成")] and record.handled == 1
    finally:
        assert not manager.shutdown()
        assert not manager.shutdown()
        service.close()


def bounded_queue():
    started, unblock = threading.Event(), threading.Event()
    observed = []

    def callback(message, _context):
        observed.append(message.text)
        if message.text == "堵塞":
            started.set()
            assert unblock.wait(3), "合成屏障超时"
        if message.text == "失败":
            raise ValueError("合成插件错误")

    def unload(_context):
        observed.append("卸载")

    record = PluginRecord(SimpleNamespace(name="合成插件", api="v1"),
                          SimpleNamespace(on_message=callback, on_unload=unload),
                          SimpleNamespace(logger=LOG), "离线合成记录", queue_size=1)
    record.thread.start()
    try:
        record.enqueue(Message("堵塞", ROOM))
        assert started.wait(3)
        record.enqueue(Message("失败", ROOM))
        record.enqueue(Message("丢弃", ROOM))
        assert record.dropped == 1
        unblock.set()
        with record.queue.all_tasks_done:
            assert record.queue.all_tasks_done.wait_for(lambda: record.queue.unfinished_tasks == 0, timeout=3)
        record.enqueue(Message("继续", ROOM))
        with record.queue.all_tasks_done:
            assert record.queue.all_tasks_done.wait_for(lambda: record.queue.unfinished_tasks == 0, timeout=3)
        assert record.handled == 2 and record.errors == 1
    finally:
        unblock.set()
        record.deactivate(force=True)
        assert record.join()
    assert observed == ["堵塞", "失败", "继续", "卸载"]


def main():
    logging.disable(logging.CRITICAL)
    for count in (64, 65):
        confirm, elapsed, message = native_case(count)
        assert confirm == (count == 65) and elapsed < 120 and message.data["bot_generated"]
        print(f"{count} 笔串行发送，首笔到回显 {elapsed:.1f} 秒，末笔确认={confirm}")
    confirm, elapsed, message = native_case(65, slow=True)
    assert confirm and 15 <= elapsed and not (elapsed <= 120) and message.data["bot_generated"]
    print(f"全慢对照，首笔到回显 {elapsed:.1f} 秒，末笔确认={confirm}")
    confirm, _, message = native_case(2, mismatched=True)
    assert not confirm and message.data["bot_generated"] and not message.data["dispatch_to_plugins"]
    for check in (send_guards, late_receipt, watermark, idioms, announcements, lifecycle, ingress, plugin_dispatch, bounded_queue):
        check()
    with (OUTPUT / "results.tsv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file, delimiter="\t"))
    assert rows and list(rows[0]) == ["id", "status", "rule", "evidence"]
    assert len({row["id"] for row in rows}) == len(rows)
    assert {row["status"] for row in rows} == {"已证明", "实现反例", "仅有界通过", "未决"}
    coverage = json.loads((OUTPUT / "coverage.json").read_text(encoding="utf-8"))
    required = (OUTPUT / "负责文件.txt").read_text(encoding="utf-8-sig").splitlines()
    assert list(coverage) == [path for path in required if path.strip()]
    ids = {row["id"] for row in rows}
    assert all(isinstance(value, str) and (value in ids or value.startswith("无直接关联，")) for value in coverage.values())
    report = (OUTPUT / "report.md").read_text(encoding="utf-8")
    assert all(f"### {row['id']}　" in report for row in rows)
    print(f"重放通过，覆盖表 {len(coverage)} 个路径，结果 {len(rows)} 条")


if __name__ == "__main__":
    main()
