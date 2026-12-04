"""队列和发送契约的离线重放。所有服务回调均为进程内合成边界。"""
from contextlib import nullcontext
import json
import logging
from pathlib import Path
import runpy
import sqlite3
import sys
from threading import Event, Thread, current_thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

OUT = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(OUT.parent / "现场"))

from plugins.mention_chat import Plugin
from wxbot_framework.conversation.members import MemberStore, SnapshotExpired
from wxbot_framework.conversation.planner import SpeakBudget
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.conversation.slow_replies import SlowReplies
from wxbot_framework.conversation.turns import turn_key
from wxbot_framework.integrations.reply_budget import ReplyDraft
from wxbot_framework.messaging.delivery import ServiceFacade
from wxbot_framework.messaging.message import Message
from wxbot_framework.messaging.text_receipts import PendingText
from wxbot_framework.plugin_engine.context import PluginContext

FIRST = runpy.run_path(str(OUT.parent / "额度" / "replay.py"))
ROOM, SESSION = "123@chatroom", "合成连接"
LOG = logging.getLogger("队列复核")
LOG.addHandler(logging.NullHandler())
logging.getLogger("Plugin.合成").addHandler(logging.NullHandler())
ROWS = []


def row(number, status, rule, evidence):
    ROWS.append((f"队复{number:02}", status, rule, evidence))


def message(seq, text="合成请求", *, received=None):
    return Message(text, ROOM, sender_id="wxid_alpha", session_id=SESSION, sequence=seq,
                   dispatch_sequence=seq, dispatch_epoch="合成代次", is_group=True,
                   received_at=monotonic() if received is None else received)


def store():
    with patch.object(Path, "read_text", return_value=json.dumps(
            {"groups": {ROOM: []}, "history_enabled": True})):
        members = MemberStore(OUT / "仅作标识.json", "wxid_robot")
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    members.database._db = connection
    members.initialize()
    return members


def service(**backend):
    facade = ServiceFacade()
    facade.bind(SimpleNamespace(session_id=SESSION, stop=lambda: True, **backend))
    facade.text_delay = SimpleNamespace(seconds_for=lambda _: 0)
    return facade


def source_probes():
    for probe in ("额度", "计时", "队列"):
        FIRST[probe]()
    material_trial()
    search_trial()
    row(1, "生产有条件可达", "同一更正编号同偏移可以返回不同可见正文", "更正 53–82、取材 283–316；同参缓存作对照，换限额实际重读，字节账仍为三")
    row(2, "组件反例降级", "搜索入口串行占用本轮暂停标记", "mention_tools.py:231–267,301–309；首批探针与真实搜索退出后旧工具线程仍活跃的轨迹均重跑")
    row(3, "组件反例降级", "正式同键交接只有插件主回调生产者", "manager.py:25–72、艾特入口 394–453；下列真实入口重放与组件负对照")


def plugin_queue():
    plugin = Plugin()
    plugin.members = SimpleNamespace(groups={ROOM})
    plugin._source = lambda _: None
    plugin._slow = SlowReplies(LOG)
    entered, resume, done = Event(), Event(), Event()
    trace = []

    def process(msg, *_args, **_kwargs):
        trace.append(msg.sequence)
        if msg.sequence == 1:
            entered.set()
            assert resume.wait(5)
            raise RuntimeError("合成失败")
        done.set()
        yield

    plugin._process_message = process
    try:
        plugin.on_message(message(1), None)
        assert entered.wait(5)
        plugin.on_message(message(2), None)
        assert trace == [1]
        resume.set()
        assert done.wait(5)
    finally:
        resume.set()
        plugin._slow.close()
    assert trace == [1, 2]


def draft_trials():
    for case in ("同刻", "较新", "新轮活跃", "重置", "物理删除", "未确认", "重置后迟确认", "删除后迟确认", "停止"):
        members = store()
        submitted, unblock, finished = Event(), Event(), Event()
        pending = PendingText(ROOM, "", (), monotonic())
        attempts = []

        def backend(room, text, mentions):
            attempts.append(text)
            return pending if case == "未确认" or case.endswith("迟确认") else True

        ctx = PluginContext("合成", {}, service(send_at_text=backend), (), member_store=members)
        wait = ReplyWait(None)
        at = monotonic()
        old = message(1, "旧问题", received=at)
        new = message(2, "新问题", received=at + (0.01 if case == "较新" else 0))
        worker = None
        try:
            assert members.record(old) and members.record(new)
            turns = members.turns
            old_turn = turns.open(old, old.text, 0)
            budget = wait.accept(old, ctx, 90)
            budget.ready = ReplyDraft(0, "旧答", None,
                                      lambda text: turns.sent(old_turn, text, allow_closed=True))
            original = ctx.reply_at

            def reply_at(*args, **kwargs):
                receipt = original(*args, **kwargs)
                submitted.set()
                assert unblock.wait(5)
                return receipt

            def finish():
                try:
                    wait.finish(budget, "合成到期", quiet=True)
                finally:
                    finished.set()

            ctx.reply_at = reply_at
            worker = Thread(target=finish, daemon=True)
            worker.start()
            assert submitted.wait(5) and len(attempts) == 1
            turns.close(old_turn)
            if case in ("同刻", "较新", "新轮活跃"):
                new_turn = turns.open(new, new.text, 0)
                assert original(new, "新答", display_name="群友")
                turns.sent(new_turn, "新答")
                if case != "新轮活跃":
                    turns.close(new_turn)
            elif case in ("重置", "重置后迟确认"):
                members.reset_context(ROOM)
            elif case in ("物理删除", "删除后迟确认"):
                members.clear(ROOM)
            elif case == "停止":
                wait.close()
            unblock.set()
            assert finished.wait(5)
            if case == "未确认" or case.endswith("迟确认"):
                pending.confirm()
                pending.confirm()
                state = members.connection().execute("SELECT status FROM reply_receipts").fetchone()
                assert state[0] == ("submitted" if case == "未确认" else "unconfirmed")
            last = turns.continuation(message(3))
            expected = {"同刻": "旧答", "较新": "新答", "新轮活跃": "新答"}.get(case)
            assert (last.text if last else None) == expected, case
            if case == "物理删除":
                # 已登记的缓存是物理删除入口的另一个独立命题。
                retained = turns.open(new, new.text, 0)
                turns.sent(retained, "已有答")
                turns.close(retained)
                members.clear(ROOM)
                assert turns.continuation(message(3)).text == "已有答"
        finally:
            unblock.set()
            if worker is not None:
                worker.join(5)
            wait.close()
            members.close()
    row(4, "生产反例", "不同事件同刻时到期回调可覆盖新轮缓存", "reply_wait.py:150–182,246–276；turns.py:233–248；九条轨迹见报告")
    row(5, "已证明", "群内重置后到期回调不能恢复旧轮；物理删除保留既有轮次", "members.py:295–296,404–408；history.py:55–66,163–168；真实库重跑")
    row(6, "已证明", "迟到文字确认只走回执登记，不能补写轮次", "context.py:157–203；text_receipts.py:31–61；三条待确认轨迹各确认两次，覆盖重置与删除")


def image_trials():
    from plugins.mention_chat.image_reply import ImageReply
    for case in ("替换", "清空", "换连接", "关闭后进入", "关停窗口", "失败", "正常"):
        members = store()
        remote, release, sent, checked, allow, done = (Event() for _ in range(6))
        sends = []
        old, new = message(1, "/生图 水彩橘猫"), message(2, "/生图 背景换蓝色")
        facade = service(send_image=lambda _room, _path: sends.append(_path) or False)
        ctx = PluginContext("合成", {}, facade, {"group.image.send"}, member_store=members)
        ctx._jev = SimpleNamespace(noul=lambda *_a, **_kw: [1.0])
        ctx._magpie = object()
        plugin = Plugin()
        plugin.members = members
        images = plugin.image_reply
        status = SimpleNamespace(submit=lambda *_a, **_kw: None)
        images._status = status
        original = ctx.reply_image

        def reply_image(*args, **kwargs):
            sent.set()
            return original(*args, **kwargs)

        def active(_):
            if case == "关停窗口" and sent.is_set() and current_thread() is images._thread:
                checked.set()
                assert allow.wait(5)
            return False

        def render(*_a, **_kw):
            remote.set()
            assert release.wait(5)
            if case == "失败":
                raise TimeoutError("合成超时")
            return SimpleNamespace(path=OUT / "合成图片.png")

        original_finish = images._finish

        def finish(job):
            original_finish(job)
            done.set()

        ctx.reply_image = reply_image
        plugin.cold = SimpleNamespace(active=active)
        close_worker = None
        try:
            assert members.record(old) and members.record(new)
            with patch("plugins.mention_chat.image_reply.MagpieImages",
                       return_value=SimpleNamespace(submit=render)), patch.object(images, "_finish", finish):
                plugin.on_message(old, ctx)
                job = images._jobs[turn_key(old)]
                job.plan = SimpleNamespace(instruction="合成", references=(), edit=False)
                images.start(ctx, status)
                assert remote.wait(5)
                if case == "替换":
                    plugin.on_message(new, ctx)
                    replacement = images._jobs[turn_key(old)]
                    assert replacement is not job and job.cancelled.is_set()
                    assert replacement.revisions == ("背景换蓝色",)
                    # 单工人正在旧任务内。观察旧任务拒绝后再关停新任务。
                    assert images.busy()
                    replacement.plan = SimpleNamespace(instruction="替换", references=(), edit=False)
                elif case == "清空":
                    members.reset_context(ROOM)
                elif case == "换连接":
                    facade.close()
                    facade.bind(SimpleNamespace(session_id="新合成连接", send_image=lambda *_: sends.append("错误")))
                elif case == "关闭后进入":
                    images.close()
                release.set()
                if case == "关停窗口":
                    assert checked.wait(5)
                    close_worker = Thread(target=images.close, daemon=True)
                    close_worker.start()
                    assert images.stopped.wait(5) and job.cancelled.wait(5)
                    allow.set()
                assert done.wait(5)
                if case == "替换":
                    assert job.stage == "cancelled"
                else:
                    assert len(sends) == int(case in ("正常", "关停窗口")), case
                    assert job.stage == {"清空": "cancelled", "换连接": "delivery_unknown",
                                         "关闭后进入": "cancelled", "关停窗口": "delivery_unknown",
                                         "失败": "expired", "正常": "delivery_unknown"}[case], case
        finally:
            release.set()
            allow.set()
            if close_worker:
                close_worker.join(5)
            images.close()
            members.close()
    assert not ImageReply().busy()
    row(7, "已证明", "生图替换后旧对象无法通过本地图片守卫", "image_reply.py:419–426,533–580,593–603；七轨迹重跑含补图与真实门面")
    row(8, "生产反例", "插件停止检查与任务锁之间可放行已取消图片", "image_reply.py:226–233,419–426；delivery.py:115–120；真线程观察一次后端调用")
    row(9, "合并首批反例", "成品等发送锁跨过截止时间仍可提交", "image_reply.py:726–750；delivery.py:115–120；首批六条真门面轨迹重跑")


def retry_image():
    members = store()
    plugin = Plugin()
    plugin.members = members
    images = plugin.image_reply
    status = SimpleNamespace(submit=lambda *_a, **_kw: None)
    images._status = status
    calls, sends = [], []
    first_finished, second_finished = Event(), Event()
    old, retry = message(1, "/生图 水彩橘猫"), message(2, "重试")
    ctx = PluginContext("合成", {}, service(send_image=lambda _room, path: sends.append(path) or False),
                        {"group.image.send"}, member_store=members)
    ctx._magpie = object()
    ctx._jev = SimpleNamespace(noul=lambda *_a, **_kw: [1.0])
    original_finish = images._finish

    def finish(job):
        original_finish(job)
        (first_finished if not first_finished.is_set() else second_finished).set()

    def submit(*_a, **_kw):
        calls.append("提交")
        return SimpleNamespace(path=None, task_id="同一远端任务")

    def result(task, **_kw):
        assert task == "同一远端任务"
        calls.append("查询")
        if calls.count("查询") == 1:
            raise TimeoutError("合成首次超时")
        return SimpleNamespace(path=OUT / "合成重试结果.png")

    try:
        assert members.record(old) and members.record(retry)
        with patch("plugins.mention_chat.image_reply.MagpieImages",
                   return_value=SimpleNamespace(submit=submit, result=result)), patch.object(images, "_finish", finish):
            plugin.on_message(old, ctx)
            job = images._jobs[turn_key(old)]
            job.plan = SimpleNamespace(instruction="合成", references=(), edit=False)
            images.start(ctx, status)
            assert first_finished.wait(5) and job.stage == "expired" and not images.busy()
            assert images.status(retry, ctx, "重试")
            assert second_finished.wait(5) and job.stage == "delivery_unknown" and not images.busy()
            assert calls == ["提交", "查询", "查询"] and len(sends) == 1
            assert images.status(retry, ctx, "重试")
            assert calls == ["提交", "查询", "查询"]
    finally:
        images.close()
        members.close()



def stale_retry_occupancy():
    members = store()
    plugin = Plugin()
    plugin.members = members
    images = plugin.image_reply
    status = SimpleNamespace(submit=lambda *_a, **_kw: None)
    images._status = status
    waiting, release, initial_done, new_done, stale_done = (Event() for _ in range(5))
    sends = []
    old, retry, new = (message(1, "/生图 水彩橘猫"), message(2, "重试"),
                       message(3, "/生图 另一张水彩树"))
    ctx = PluginContext("合成", {}, service(send_image=lambda _room, path: sends.append(path) or False),
                        {"group.image.send"}, member_store=members)
    ctx._magpie = object()
    original_finish = images._finish
    retry_thread = None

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
            return SimpleNamespace(path=None, task_id="旧任务号")
        return SimpleNamespace(path=OUT / "合成新图.png")

    def expire(*_args, **_kwargs):
        raise TimeoutError("合成超时")

    ctx._jev = SimpleNamespace(noul=judge)
    try:
        assert members.record(old) and members.record(retry) and members.record(new)
        with patch("plugins.mention_chat.image_reply.MagpieImages",
                   return_value=SimpleNamespace(submit=remote, result=expire)), patch.object(images, "_finish", finish):
            plugin.on_message(old, ctx)
            old_job = images._jobs[turn_key(old)]
            old_job.plan = SimpleNamespace(instruction="旧图", references=(), edit=False)
            images.start(ctx, status)
            assert initial_done.wait(5)
            retry_thread = Thread(target=lambda: images.status(retry, ctx, retry.text), daemon=True)
            retry_thread.start()
            assert waiting.wait(5)
            # 暂停工作队列取出新任务前先设好合成计划。
            with patch.object(images._queue, "put", wraps=images._queue.put) as enqueue:
                def planned(item):
                    item.plan = SimpleNamespace(instruction="新图", references=(), edit=False)
                    enqueue._mock_wraps(item)
                enqueue.side_effect = planned
                plugin.on_message(new, ctx)
            fresh = images._jobs[turn_key(old)]
            assert fresh is not old_job
            assert new_done.wait(5) and not images.busy()
            release.set()
            assert stale_done.wait(5)
            retry_thread.join(5)
            assert not retry_thread.is_alive() and images.busy()
            assert images._jobs[turn_key(old)] is fresh and len(sends) == 1
    finally:
        release.set()
        if retry_thread is not None:
            retry_thread.join(5)
        images.close()
        members.close()
    row(14, "生产反例", "过时的进度重试可在新任务收尾后留下同成员占位", "image_reply.py:164–193,533–580,593–603；旧任务未提交，单占位滞留")



def shared_budget():
    for first_sent, release_sent in ((False, False), (False, True), (True, True), (True, False)):
        members = store()
        try:
            budget = members.speak_budget
            budget.configure(limit=50, window_seconds=600, gap_seconds=0, max_streak=50,
                             streak_reset_messages=1)
            for _ in range(3):
                assert members.speak_budget is budget and budget.reserve(ROOM) is None
                rejected = []
                contender = Thread(target=lambda: rejected.append(members.speak_budget.reserve(ROOM)))
                contender.start()
                contender.join(5)
                assert rejected == ["busy"]
                before = budget.count(ROOM)
                if first_sent:
                    budget.mark_sent(ROOM)
                    budget.mark_sent(ROOM)
                budget.human_message(ROOM)
                budget.release(ROOM, sent=release_sent)
                assert budget.count(ROOM) == before + int(first_sent or release_sent)
            assert SpeakBudget().count(ROOM) == 0
        finally:
            members.close()
    row(10, "已证明", "主动事件与定时共享同群唯一占位且每次至多记一笔", "planner.py:219–269、members.py:347–353、hourly.py:264–299；十二次占位")


def command_duplicates():
    from plugins.mention_chat.song_request import Song
    from wxbot_framework.app.ingress import MessageIngress
    for command in ("/点歌 橘猫", "/语音 合成测试"):
        members = store()
        sends = []
        two = Event()
        def submit_voice(_room, path):
            sends.append(path)
            if len(sends) == 2:
                two.set()
            return False
        plugin = Plugin()
        plugin.members = members
        plugin._source = lambda _: None
        plugin._slow = SlowReplies(LOG)
        plugin.voice_reply.read_pause_seconds = lambda *_: 0
        plugin.voice_reply._synthesize = lambda *_a, **_kw: ("合成.wav", "合成音色")
        plugin.songs.catalog = lambda: [Song("橘猫", "", "", (), Path("伴奏.wav"), Path("清唱.wav"))]
        ctx = PluginContext("合成", {}, service(send_voice=submit_voice),
                            {"voice.send"}, member_store=members)
        msg = message(1, command)
        manager = SimpleNamespace(capture=lambda item: item, is_active=lambda _: False,
                                  dispatch=lambda item: plugin.on_message(item, ctx))
        ingress = MessageIngress(SimpleNamespace(config={}, members=members, plugins=manager))
        try:
            with patch("plugins.mention_chat.song_request.song_voice_clip", return_value="片段.wav"):
                ingress.submit(msg)
                ingress.submit(msg)
                assert two.wait(5)
                assert len(sends) == 2
                assert members.connection().execute("SELECT count(*) FROM messages WHERE is_self=0").fetchone()[0] == 1
        finally:
            plugin._slow.close()
            members.close()
    row(11, "入口反例", "同一控制事件若重复分发，点歌与手动语音各自可重复提交", "艾特入口 424–453,455–483,524–538,658–673；song_request.py:230–244；每条两分发")


def relay_and_draft():
    members = store()
    plugin = Plugin()
    plugin.members = members
    plugin._source = lambda _: "typed"
    plugin._clean_query = lambda incoming, _: incoming.text
    plugin._turn_judge = lambda *_a, **_kw: True
    wait = ReplyWait(None)
    attempts = []
    ctx = PluginContext("合成", {}, service(send_at_text=lambda *_: attempts.append(True) or True),
                        (), member_store=members)
    try:
        old, extra = message(1, "旧问"), message(2, "补话")
        assert members.record(old)
        turns = members.turns
        turn = turns.open(old, old.text, 0)
        budget = wait.accept(old, ctx, 90)
        budget.ready = ReplyDraft(0, "旧草稿", lambda: turns.has_addition(turn), None)
        assert members.record(extra)
        assert turns.has_addition(turn)
        wait.finish(budget, "合成到期", quiet=True)
        assert not attempts and budget.closed
        assert plugin._advance_turn(turns, turn, ctx)
        assert turn.message is extra and turn.question.splitlines() == ["旧问", "补话"], (turn.message, extra, turn.question)
        assert turns.merged(extra) and turns.claimed(extra) and not turns.additions(turn)
        plugin.on_message(extra, ctx)
        assert not attempts
        turns.close(turn)
    finally:
        wait.close()
        members.close()
    row(12, "仅有界通过", "补话使旧到期草稿失效，合并后同事件不再另答", "turns.py:174–231、reply_budget.py:154–166、reply_wait.py:150–182、艾特入口 347–392,524–525；一轮一补话")


def material_trial():
    from wxbot_framework.conversation.evidence_tools import ConversationEvidence
    from wxbot_framework.conversation.tool_loop import run_tools
    from wxbot_framework.memory.corrections import VerifiedCorrections

    db = FIRST["候选库"]()
    from threading import RLock
    mutex = RLock()
    members = SimpleNamespace(account="合成账号", config_file=OUT / "仅作标识.json", database=SimpleNamespace(lock=mutex),
                              connection=lambda: db, transaction=lambda: db)
    corrections = VerifiedCorrections(members)
    evidence = ConversationEvidence(members, SimpleNamespace(corrections=corrections),
                                    SimpleNamespace(room=ROOM, anchor_id=3), message(3), profiles=True)
    fields = dict(scope="本群", subject_key="合成人", subject="合成人", relation="试验", kind="说明",
                  statement="甲", names=(), phrases=(), effective_on="2026-12-03", observed_on="2026-12-03",
                  source={"消息编号": 1})
    old = corrections.record(ROOM, fields, 1)
    step = 0

    def model(_system, payload, **_options):
        nonlocal step
        step += 1
        previous = json.loads(payload)["取材记录"]
        if step == 1:
            return {"工具调用": [{"名称": "read_corrections", "参数": {"limit": 1}}]}
        if step == 2:
            assert previous[0][0]["结果"]["资料"][0]["详情"]["事实"] == "甲"
            assert corrections.record(ROOM, dict(fields, statement="乙", source={"消息编号": 2}), 2) == old
            return {"工具调用": [{"名称": "read_corrections", "参数": {"limit": n}} for n in (1, 2)]}
        assert [item["结果"]["资料"][0]["详情"]["事实"] for item in previous[1]] == ["甲", "乙"]
        return {"完成": True}

    try:
        assert run_tools(SimpleNamespace(complete_json=model), "", {}, evidence.tools,
                         guard=nullcontext, logger=LOG) == {"完成": True}
        assert evidence.reading.used_bytes == 3
    finally:
        db.close()


def search_trial():
    from wxbot_framework.conversation.mention_tools import MentionTools, _within
    from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget

    stopped, entered, blocked, exited, done = (Event() for _ in range(5))
    budget = ReplyBudget(monotonic())
    observed = []

    def backend(*_args, **_kwargs):
        entered.set()
        assert blocked.wait(5)
        exited.set()
        return SimpleNamespace(text="合成结果")

    tools = MentionTools(router=None, magpie=lambda: SimpleNamespace(search=backend, max_result_chars=100),
                         images=None, image_supported=False, logger=LOG, stopped=stopped)

    def run():
        token = CURRENT.set(budget)
        try:
            tools.search("合成")
        except SnapshotExpired:
            observed.append("停止")
        finally:
            CURRENT.reset(token)
            done.set()

    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        assert entered.wait(5) and budget._search_started is not None
        stopped.set()
        assert done.wait(5) and observed == ["停止"]
        assert budget._search_started is None and not exited.is_set()
        assert _within(lambda: "另一工具已运行", 1) == "另一工具已运行"
    finally:
        blocked.set()
        thread.join(5)
    assert exited.wait(5)


def saved_text_retry():
    for case in ("已确认", "还未确认", "已重置", "新问题"):
        members = store()
        wait = ReplyWait(None)
        attempts = []
        ctx = PluginContext("合成", {}, service(send_text=lambda _room, text: attempts.append(text) or True),
                            (), member_store=members)
        try:
            old, retry = message(1, "旧问"), message(2, "再发一次", received=monotonic() + 1)
            assert members.record(old) and members.record(retry)
            budget = wait.accept(old, ctx, 90)
            snapshot = members.conversation_snapshot(old)
            pending = PendingText(ROOM, "首段", (), monotonic())
            wait.keep_text(old, budget, 0, lambda: ctx.response_guard(snapshot, ctx.personality(old)),
                           (("首段", False), ("次段", False)), pending)
            if case == "已确认":
                pending.confirm()
            elif case == "已重置":
                members.reset_context(ROOM)
            elif case == "新问题":
                wait.new_question(retry)
            accepted = wait.resend(retry, ctx, retry.text)
            assert accepted == (case != "新问题")
            assert attempts == {"已确认": ["次段"], "还未确认": ["首段", "次段"]}.get(case, [])
            assert wait.resend(retry, ctx, retry.text) == accepted
            assert attempts == {"已确认": ["次段"], "还未确认": ["首段", "次段"]}.get(case, [])
        finally:
            wait.close()
            members.close()
    row(13, "仅有界通过", "主动补发至多认领一次，已确认首段跳过", "reply_wait.py:65–117；四种首段与快照条件各请求两次")



if __name__ == "__main__":
    source_probes()
    plugin_queue()
    draft_trials()
    image_trials()
    FIRST["媒体"]()
    retry_image()
    shared_budget()
    command_duplicates()
    relay_and_draft()
    saved_text_retry()
    stale_retry_occupancy()
    assert len({item[0] for item in ROWS}) == len(ROWS) == 14
    (OUT / "results.tsv").write_text("id\tstatus\trule\tevidence\n" +
                                    "".join("\t".join(item) + "\n" for item in ROWS), encoding="utf-8")
    print(f"{len(ROWS)} 项离线复跑完成")
