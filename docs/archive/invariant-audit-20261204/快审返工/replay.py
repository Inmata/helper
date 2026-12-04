"""只运行指定编号的离线轨迹。路径相对于第二轮执行目录。"""
import csv
import logging
import math
from pathlib import Path
import runpy
import sys
from threading import Event, Thread, current_thread
import time
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.dont_write_bytecode = True
OUT = Path(__file__).resolve().parent
BASE = OUT.parent
sys.path[:0] = [str(BASE / "现场"), str(BASE / "现场" / "native")]
Q = runpy.run_path(str(BASE / "队列复核" / "replay.py"))
from native import filehelper_service
from plugins.mention_chat import Plugin
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.conversation.slow_replies import SlowReplies
from wxbot_framework.integrations.reply_budget import ReplyDraft
from wxbot_framework.integrations.wechat import NativeFileHelperBackend
from wxbot_framework.plugin_engine.manager import PluginManager, PluginRecord

# 让两条导入路径共用同一离线替身。
sys.modules["filehelper_service"] = filehelper_service
LOG, ROOM = Q["LOG"], Q["ROOM"]
message, store, service = Q["message"], Q["store"], Q["service"]
PluginContext, turn_key = Q["PluginContext"], Q["turn_key"]


def wait(event):
    assert event.wait(5), "离线线程未抵达观测点"


def receive():
    count = 100_000
    clock = [time.monotonic() for _ in range(count)]
    deltas = [b - a for a, b in zip(clock, clock[1:])]
    events = []
    raw = filehelper_service.NativeFileHelperService()
    backend = object.__new__(NativeFileHelperBackend)
    backend.raw, backend.session_id = raw, "离线连接"
    data = {"room_wxid": ROOM, "msg": "离线文字"}
    samples = iter(range(count))

    def poll():
        if next(samples, None) is None:
            raw._stop.set()
            return None
        return data

    raw._channel = NS(poll=poll)
    raw._map_message = lambda value: value
    worker = Thread(target=raw._receive_loop, name="离线接收")
    with patch.object(raw, "start", worker.start):
        backend.start(lambda msg: events.append((msg.received_at, current_thread())))
        worker.join(10)
    assert not worker.is_alive() and raw.last_error is None and len(events) == count
    assert all(thread is worker for _, thread in events)
    arrivals = [b[0] - a[0] for a, b in zip(events, events[1:])]
    assert min(deltas) >= 0 and min(arrivals) >= 0
    return (f"各 {count} 次，分辨率 {time.get_clock_info('monotonic').resolution * 1e9:g} ns，"
            f"浮点步距 {math.ulp(clock[0]) * 1e9:.3f} ns，裸钟同值 {deltas.count(0)}，"
            f"接收同值 {arrivals.count(0)}，接收最小正间隔 {min(v for v in arrivals if v > 0)*1e9:.0f} ns")


def draft():
    for equal in (True, False):
        members = store()
        entered, resume, done = Event(), Event(), Event()
        ctx = PluginContext("合成", {}, service(send_at_text=lambda *_: True), (), member_store=members)
        timer = ReplyWait(None)
        at = time.monotonic()
        old, new = message(1, "旧问题", received=at), message(2, "新问题", received=at + (0 if equal else .01))
        turns = members.turns
        original = ctx.reply_at
        threads = []

        def after_submit(*args, **kwargs):
            receipt = original(*args, **kwargs)
            threads.append(current_thread())
            entered.set()
            wait(resume)
            return receipt

        def register(text):
            try:
                turns.sent(old_turn, text, allow_closed=True)
            finally:
                done.set()

        try:
            assert members.record(old) and members.record(new)
            old_turn = turns.open(old, old.text, 0)
            ctx.reply_at = after_submit
            budget = timer.accept(old, ctx, 1)
            with budget.lock:
                budget.ready = ReplyDraft(0, "旧答", None, register)
                budget.deadline = at - 1
            wait(entered)
            assert threads == [timer.thread] and current_thread() is not timer.thread
            turns.close(old_turn)
            fresh = turns.open(new, new.text, 0)
            assert original(new, "新答", display_name="群友")
            turns.sent(fresh, "新答")
            turns.close(fresh)
            resume.set()
            wait(done)
            assert turns.continuation(message(3)).text == ("旧答" if equal else "新答")
        finally:
            resume.set()
            timer.close()
            members.close()
    return receive() + "；真实到期线程两轨迹，同值覆盖、严格较新保留"


def record(name, plugin, ctx):
    return PluginRecord(NS(name=name, api="v1"), plugin, ctx, "offline_" + name, 8)


def shutdown():
    from wxbot_framework.app.bootstrap import release
    for mode in ("停用", "按名重载", "整包禁用重载", "应用退出", "取消先于门面", "管理器单独强停"):
        members = store()
        entered, resume, submitted, finished = (Event() for _ in range(4))
        facade = service(send_image=lambda *_: submitted.set() or True)
        ctx = PluginContext("合成", {}, facade, {"group.image.send"}, member_store=members)
        ctx._magpie = object()
        plugin = Plugin()
        plugin.members = members
        images = plugin.image_reply
        status = NS(submit=lambda *a, **k: None)
        images._status = status
        settings = NS(load=lambda: {"plugins": {"mention_chat": {"enabled": mode != "整包禁用重载"}}})
        manager = PluginManager(BASE / "现场" / "plugins", settings, facade, ())
        worker = record("mention_chat", plugin, ctx)
        manager.records["mention_chat"] = worker
        manager.discover = lambda: {"mention_chat": worker.spec}
        stopping = None
        original_send = ctx.reply_image

        def active(_):
            if current_thread() is images._thread:
                entered.set()
                wait(resume)
            return False

        plugin.cold = NS(active=active)
        # 仅在发送守卫前停住，生成阶段的冷处理判断照常通过。
        plugin.cold.active = lambda msg: active(msg) if ready.is_set() else False
        ready, disconnected, shutdown_done = Event(), Event(), Event()

        def send(*args, **kwargs):
            ready.set()
            if mode == "取消先于门面":
                entered.set()
                wait(resume)
            return original_send(*args, **kwargs)

        ctx.reply_image = send
        original_finish = images._finish

        def finish(job):
            original_finish(job)
            finished.set()

        old = message(1, "/生图 水彩橘猫")
        try:
            assert members.record(old)
            with patch.object(images, "_finish", finish), patch("plugins.mention_chat.image_reply.MagpieImages",
                    return_value=NS(submit=lambda *a, **k: NS(path=OUT / "合成图片.png"))):
                plugin.on_message(old, ctx)
                job = images._jobs[turn_key(old)]
                job.plan = NS(instruction="合成", references=(), edit=False)
                images.start(ctx, status)
                worker.thread.start()
                wait(entered)
                assert images.busy() and not images.stopped.is_set()
                if mode == "停用":
                    try:
                        manager.disable("mention_chat")
                    except RuntimeError as error:
                        assert "正在处理" in str(error)
                    else:
                        raise AssertionError("忙碌记录被停用")
                elif mode == "按名重载":
                    candidate = record("mention_chat", NS(), ctx)
                    manager._prepare = lambda _: candidate
                    manager.reload("mention_chat")
                    assert candidate.thread.ident is None and manager.records["mention_chat"] is worker
                    assert "正在处理" in manager.load_errors["mention_chat"]
                elif mode == "整包禁用重载":
                    manager.reload()
                    assert "正在处理" in manager.load_errors["mention_chat"]
                elif mode in ("应用退出", "取消先于门面"):
                    def disconnect():
                        facade.close()
                        disconnected.set()
                        return True

                    app = NS(stop_event=Event(), service=facade, _disconnect=disconnect,
                             plugins=manager, members=None, maintenance_router=None,
                             hourly_scheduler=None, memory_worker=None, last_cleanup=True)
                    def exit_app():
                        release(app)
                        shutdown_done.set()

                    stopping = Thread(target=exit_app)
                    stopping.start()
                    wait(app.stop_event)
                    if mode == "取消先于门面":
                        wait(disconnected)
                        wait(images.stopped)
                else:
                    stopping = Thread(target=manager.shutdown)
                    stopping.start()
                    wait(images.stopped)
                    wait(job.cancelled)
                if mode not in ("管理器单独强停", "取消先于门面"):
                    assert worker.active and not job.cancelled.is_set()
                resume.set()
                wait(finished)
                assert submitted.is_set() == (mode != "取消先于门面")
                if mode in ("应用退出", "取消先于门面"):
                    wait(shutdown_done)
        finally:
            resume.set()
            if stopping is not None:
                stopping.join(5)
                assert not stopping.is_alive()
            if worker.thread.ident is not None:
                assert manager.shutdown() == []
            else:
                images.close()
            members.close()
    return "六轨迹；非强制三分支拒绝忙碌，应用退出两种锁顺序，独立强停可在取消后提交"


def deadline():
    scope = Q["FIRST"]["媒体"].__globals__
    scope["行"].clear()
    Q["FIRST"]["媒体"]()
    assert any(row[0] == "额20" for row in scope["行"])
    return "首批六轨迹复跑；成品持真实发送锁，人工钟越界后本地提交且 complete"


def serial():
    from plugins.knowledge import Plugin as Knowledge

    for name, plugin, command in (("mention_chat", Plugin(), ""),
                                  ("knowledge", Knowledge(), "/档案 ")):
        entered, resume, done, offered = (Event() for _ in range(4))
        seen, consumer_threads = [], []
        plugin.members = NS(groups={ROOM}, profile_queries=NS(clear=lambda: None))
        plugin._slow = SlowReplies(LOG)

        def task(msg, *_a, **_k):
            seen.append(msg.sequence)
            if msg.sequence == 1:
                entered.set()
                wait(resume)
                raise ValueError("合成业务失败")
            done.set()
            yield

        if name == "mention_chat":
            plugin._source = lambda _: None
            plugin._process_message = task
        else:
            plugin._profile_turn = task
        original = plugin.on_message

        def observe(msg, ctx):
            consumer_threads.append(current_thread())
            original(msg, ctx)
            if msg.sequence == 2:
                offered.set()

        plugin.on_message = observe
        worker = record(name, plugin, NS(logger=LOG))
        worker.thread.start()
        try:
            worker.enqueue(message(1, command + "甲"))
            wait(entered)
            worker.enqueue(message(2, command + "乙"))
            wait(offered)
            assert seen == [1] and consumer_threads == [worker.thread, worker.thread]
            resume.set()
            wait(done)
        finally:
            resume.set()
            worker.deactivate(force=True)
            assert worker.join()
        assert seen == [1, 2] and worker.errors == 0

    first = Q["FIRST"]["队列"]
    first()
    assert {item[0] for item in first.__globals__["行"]} >= {"额06", "额07"}
    return "艾特与档案各两次正式回调，首项失败后同键后继才执行；首批组件双生产者、容量、关闭与新实例对照"


def stale_retry_occupancy():
    members = store()
    plugin = Plugin()
    plugin.members = members
    images = plugin.image_reply
    status = NS(submit=lambda *_a, **_kw: None)
    images._status = status
    waiting, release, initial_done, new_done, stale_done = (Event() for _ in range(5))
    sends = []
    old, retry, new = (message(1, "/生图 水彩橘猫"), message(2, "重试"),
                       message(3, "/生图 另一张水彩树"))
    ctx = PluginContext("合成", {}, service(send_image=lambda _room, path: sends.append(path) or False),
                        {"group.image.send"}, member_store=members)
    ctx._magpie = object()
    original_finish = images._finish
    plugin.room_state = None
    plugin._slow = SlowReplies(LOG)
    worker = record("mention_chat", plugin, ctx)
    worker.thread.start()
    queued = Event()
    original_callback = plugin.on_message

    def dispatch(msg, context):
        original_callback(msg, context)
        if msg is new:
            queued.set()

    plugin.on_message = dispatch

    def judge(*_args, **_kwargs):
        waiting.set()
        assert release.wait(5)
        return [1.0]

    def finish(job):
        original_finish(job)
        if job.stage == "expired":
            initial_done.set()
        elif job.stage == "delivery_unknown":
            new_done.set()
        elif job.stage == "cancelled":
            stale_done.set()

    def remote(instruction, **_kwargs):
        if instruction == "旧图":
            return NS(path=None, task_id="旧任务号")
        return NS(path=OUT / "合成新图.png")

    def expire(*_args, **_kwargs):
        raise TimeoutError("合成超时")

    ctx._jev = NS(noul=judge)
    try:
        assert members.record(old) and members.record(retry) and members.record(new)
        with patch("plugins.mention_chat.image_reply.MagpieImages",
                   return_value=NS(submit=remote, result=expire)), patch.object(images, "_finish", finish):
            plugin.on_message(old, ctx)
            old_job = images._jobs[turn_key(old)]
            old_job.plan = NS(instruction="旧图", references=(), edit=False)
            images.start(ctx, status)
            assert initial_done.wait(5)
            worker.enqueue(retry)
            assert waiting.wait(5)
            # 暂停工作队列取出新任务前先设好合成计划。
            with patch.object(images._queue, "put", wraps=images._queue.put) as enqueue:
                def planned(item):
                    item.plan = NS(instruction="新图", references=(), edit=False)
                    enqueue._mock_wraps(item)
                enqueue.side_effect = planned
                worker.enqueue(new)
                wait(queued)
            fresh = images._jobs[turn_key(old)]
            assert fresh is not old_job
            assert new_done.wait(5) and not images.busy()
            release.set()
            assert stale_done.wait(5)
            assert images.busy()
            assert images._jobs[turn_key(old)] is fresh and len(sends) == 1
    finally:
        release.set()
        worker.deactivate(force=True)
        assert worker.join()
        members.close()
    return "真实插件主回调与慢回复交错；旧任务超时、新任务提交一次、旧查询复排再取消，同成员残留忙碌"





def idiom():
    D = runpy.run_path(str(BASE / "交付" / "replay.py"))
    memory = D["Memory"]()
    state = D["RoomStateStore"](memory)
    tracker = D["MessageWatermarks"]()
    room = D["ROOM"]
    plugin = D["Plugin"]()
    replies = []
    outcome = True

    def reply(msg, text, **_):
        replies.append(text)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def ctx():
        return NS(config={}, room_state=state, logger=LOG, message_epoch=tracker.epoch,
                  message_watermark=tracker.latest, personality=lambda _: NS(name="熟人损友"),
                  llm_for=lambda *a, **k: None, reply=reply, reply_at=reply)

    def capture(body):
        return tracker.capture(D["Message"](body, room, sender_id=D["PLAYER"], is_group=True))

    def play(body):
        plugin.on_message(capture(body), ctx())

    with patch("plugins.idiom_chain.judge.Lexicon",
               return_value=D["Lexicon"](words=["一心一意", "意气风发", "发扬光大", "大公无私"])):
        plugin.on_load(ctx())
        old = [capture(body) for body in ("接龙提示", "接龙换题")]
        play("成语接龙")
        initial = plugin.games[room]
        assert initial.chain.ready_sequence == 3
        for item in old:
            plugin.on_message(item, ctx())
        assert len(replies) == 1 and plugin.games[room] is initial
        play("/help")
        assert len(replies) == 1 and plugin.games[room] is initial
        for result in (False, D["SnapshotExpired"]("合成取消")):
            outcome = result
            count = len(replies)
            play("接龙提示")
            assert len(replies) == count + 1 and plugin.games[room] is initial
            assert state.get(room, "idiom_chain")["ready_sequence"] == 3
        outcome = True
        play("接龙提示")
        cut = tracker.latest(room)
        assert plugin.games[room].chain.ready_sequence == cut
        assert plugin.games[room].hints_left == initial.hints_left - 1
        plugin.on_unload(ctx())
        plugin = D["Plugin"]()
        plugin.on_load(ctx())
        play("接龙状态")
        assert plugin.games[room].chain.ready_sequence == cut
        tracker = D["MessageWatermarks"]()
        plugin = D["Plugin"]()
        plugin.on_load(ctx())
        play("接龙状态")
        assert plugin.games[room].chain.ready_sequence == 0
        play("退出接龙")
        assert room not in plugin.games and state.get(room, "idiom_chain") is None
    memory.db.close()
    return "一群一局，10 条消息回调；旧提示/换题、帮助、发送失败/取消、成功重试、同域重载、换域和退出"



def alternate_receivers():
    from text_service import NativeTextService, ReceivedMediaMessageV5
    raw = object.__new__(NativeTextService)
    raw._stop, raw.pid, raw.msg_handlers = Event(), None, []
    raw.transcriber = NS(transcribe=lambda *_: "合成语音")
    raw._sender_wechat_name = lambda _: None
    backend = object.__new__(NativeFileHelperBackend)
    backend.raw, backend.session_id = raw, "离线连接"
    media = ReceivedMediaMessageV5()
    media.payload_size = 1
    data = {"room_wxid": ROOM, "chat_id": ROOM, "sender_id": "wxid_alpha", "msg": "原始"}
    seen = []
    with patch.object(raw, "start", lambda: True):
        backend.start(lambda msg: seen.append((current_thread(), msg)))
    image = Thread(target=raw._deliver_image, args=({**data, "wx_type": 3},))
    voice = Thread(target=raw._deliver_voice, args=(media, dict(data)))
    for thread in (image, voice):
        thread.start()
        thread.join(5)
        assert not thread.is_alive()
    assert [thread for thread, _ in seen] == [image, voice]
    assert seen[0][1].type == 3 and seen[1][1].type == 1
    assert seen[1][1].data["context_kind"] == "voice"
    return "图片和语音回调各一次，经同一构造器；语音可见为文字，跨线程自然同刻及完整覆盖次序仍待观测"


CASES = {
    "快审01": ("仅有界通过", "正常同刻可达性与异线程收口", draft),
    "快审02": ("仅有界通过", "停用与退出的发送边界", shutdown),
    "快审03": ("实现反例", "生成截止后仍能本地提交", deadline),
    "快审04": ("已证明", "单记录主回调串行及同键交接约束", serial),
    "快审05": ("实现反例", "慢回复进度重试与命令确可交错", stale_retry_occupancy),
    "快审06": ("仅有界通过", "接龙帮助及失败动作保留水位", idiom),
    "快审07": ("未决", "跨接收线程自然同刻", alternate_receivers),
}


REFERENCES = {
    "快审01": "message.py:32,51–72；reply_wait.py:247–295；turns.py:233–248",
    "快审02": "manager.py:85–108,208–269,310–328；bootstrap.py:82–113；image_reply.py:222–233,419–426",
    "快审03": ".spec/mention-reply/spec.md:404,411–414；image_reply.py:726–755；delivery.py:115–120",
    "快审04": "manager.py:25–108；slow_replies.py:25–86；mention_chat/__init__.py:394–453；knowledge/__init__.py:14–41",
    "快审05": "mention_chat/__init__.py:409–412,595–616；image_reply.py:164–193,419–426,533–603",
    "快审06": "idiom_chain/__init__.py:120–158,198–254,267–303",
    "快审07": "native/text_service.py:178–193,238,307–312,373–393；wechat.py:81–84",
}


def main():
    logging.getLogger("Plugins").addHandler(logging.NullHandler())
    logging.getLogger("Plugins").propagate = False
    selected = sys.argv[1:] or list(CASES)
    assert len(selected) == len(set(selected))
    rows = []
    for id_ in selected:
        status, rule, check = CASES[id_]
        value = check()
        rows.append((id_, status, rule, value + "；" + REFERENCES[id_]))
        print(*rows[-1], sep="\t", flush=True)
    if not sys.argv[1:]:
        with (OUT / "results.tsv").open("w", encoding="utf-8", newline="") as target:
            writer = csv.writer(target, delimiter="\t", lineterminator="\n")
            writer.writerow(("id", "status", "rule", "evidence"))
            writer.writerows(rows)


if __name__ == "__main__":
    main()
