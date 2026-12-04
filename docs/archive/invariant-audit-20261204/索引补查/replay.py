"""在冻结现场复跑业务规则，所有生成文件写入本目录。"""
import argparse
import csv
import ctypes
import json
import logging
import sys
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
from uuid import uuid4

OUT = Path(__file__).resolve().parent
ROOT = OUT.parent / "现场"
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT), str(ROOT / "native")]

import filehelper_service
import text_service as native
from plugins.idiom_chain import Plugin
from plugins.idiom_chain.lexicon import Lexicon
from plugins.mention_chat import cold_reply
from wxbot_framework.app.checks import required_services
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.config import ConfigStore
from wxbot_framework.conversation import answer_material, cold_state, planner
from wxbot_framework.conversation.context_tools import ContextTool, ContextTools
from wxbot_framework.conversation.members import MemberStore, SnapshotExpired
from wxbot_framework.conversation.repetition import similarity, too_similar
from wxbot_framework.conversation.tool_loop import run_tools
from wxbot_framework.integrations.llm import LLMContentBlocked, LLMError, LLMFormatError
from wxbot_framework.integrations.wechat import NativeTextBackend, text_capabilities
from wxbot_framework.messaging import text_receipts
from wxbot_framework.messaging.delivery import ServiceFacade
from wxbot_framework.messaging.message import Message
from wxbot_framework.messaging.ordering import MessageWatermarks
from wxbot_framework.plugin_engine.context import PluginContext
from wxbot_framework.plugin_engine.manager import PluginManager

ROOM, OTHER, BOT, PLAYER, OWNER = "111@chatroom", "222@chatroom", "wxid_robot", "wxid_player", "wxid_owner"
LOG = logging.getLogger("索引补查")
ROWS = {}


def case(suffix, status, rule):
    def register(fn):
        ROWS["补查-" + suffix] = (status, rule, fn)
        return fn
    return register


def expect(kind, operation):
    try:
        operation()
    except kind:
        return
    raise AssertionError(f"应出现 {kind.__name__}")


def json_file(directory, name, value):
    path = directory / name
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


@contextmanager
def members_at(directory):
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / "members.json"
    if not file.exists():
        json_file(directory, file.name, {"groups": {ROOM: [], OTHER: []}, "owner_wxid": OWNER,
                                        "history_enabled": True, "database_file": "members.sqlite3"})
    members = MemberStore(file, BOT)
    try:
        yield members
    finally:
        members.close()


class Model:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)
        self.calls = []

    def complete_json(self, system, payload, **options):
        self.calls.append((system, payload, options))
        value = next(self.outputs)
        if isinstance(value, Exception):
            raise value
        return value() if callable(value) else value


@case("一", "通过", "相似候选仅让主动发言重试一次，再重复则跳过")
def repetition(_directory):
    old = "春风又绿!"
    assert similarity("丙丁", "乙丙丁") == .5
    assert too_similar("丙丁", ["乙丙丁"]) == "乙丙丁"
    assert too_similar("春，风又绿甲乙丙丁", [old]) == old
    assert too_similar("春风又绿", [old, "新词一", "新词二", "新词三", "新词四", "新词五"]) is None
    assert too_similar("春风又绿", [old, "春风又绿?"]) == "春风又绿?"
    assert too_similar("春", ["春"]) is None
    assert too_similar("……", ["……"]) is None
    fresh = {"speak": True, "text": "今晚吃火锅"}
    repeat = {"speak": True, "text": "春风又绿"}
    skip = {"speak": False}
    for outputs, result, count in (((fresh,), fresh["text"], 1), ((skip,), "", 1),
                                   ((repeat, fresh), fresh["text"], 2), ((repeat, repeat), "", 2),
                                   ((repeat, skip), "", 2), ((repeat, {"speak": True, "text": "@甲"}), "", 2)):
        model = Model(*outputs)
        assert planner.generate_proactive(model, [], recent_bot=[old]) == result
        assert len(model.calls) == count
        if count == 2:
            assert old in model.calls[1][0] and model.calls[0][1:] == model.calls[1][1:]
    for outputs in ((LLMError("首轮失败"),), (repeat, SnapshotExpired("失效"))):
        model = Model(*outputs)
        expect(type(outputs[-1]), lambda: planner.generate_proactive(model, [], recent_bot=[old]))
        assert len(model.calls) == len(outputs)
    assert planner.generate_proactive(Model(repeat), [], recent_bot=[]) == repeat["text"]
    return "repetition.py:12–47、planner.py:296–348；9 条轨迹，每条至多 2 次模型调用，0 次写入"


@case("二", "通过", "冷处理按群员和严格期限生效，失效时拦截迟到回话")
def cold(directory):
    clock = NS(now=1000)
    user = Message("合成消息", ROOM, sender_id=PLAYER, is_group=True)
    admin = Message("", ROOM, sender_id=OWNER, is_group=True)
    sent = []
    with members_at(directory) as members, patch.object(cold_reply, "time", lambda: clock.now):
        store = members.room_state
        feature = cold_state.FEATURE
        worker = cold_reply.ColdReply(members, store)
        ctx = NS(logger=LOG, reply=lambda *_: True)
        entry = lambda: store.get(ROOM, feature)
        set_until = lambda minutes: worker.command(admin, ctx, cold_reply.COMMAND, f"{PLAYER} {minutes}m")
        assert not worker.active(user)
        worker.command(user, ctx, cold_reply.COMMAND, f"{PLAYER} 30m")
        assert entry() is None
        set_until(30)
        assert worker.active(user)
        for message in (Message("", OTHER, sender_id=PLAYER, is_group=True),
                        Message("", ROOM, sender_id=OWNER, is_group=True),
                        Message("", ROOM, sender_id=PLAYER, is_group=False),
                        Message("", ROOM, sender_id=PLAYER, is_group=True, is_self=True)):
            assert not worker.active(message)
        assert cold_state.active(store, user, now=2799)
        assert not cold_state.active(store, user, now=2800)
        ingress_point, dispatched, _ = ingress(members, room_state=store)
        with patch.object(cold_state, "time", lambda: clock.now):
            ingress_point.submit(user)
            assert dispatched[-1].data["cold_at_ingress"] is True
            clock.now = 2800
            ingress_point.submit(user)
            assert "cold_at_ingress" not in dispatched[-1].data
            clock.now = 1000

        def deliver(_msg, body, *, delivery_guard):
            with delivery_guard():
                sent.append(body)
            return False

        def generate(value):
            ctx.llm_for = lambda *_a, **_k: NS(complete_text=lambda *_a, **_k: value())

        def fail():
            raise LLMError("离线模型失败")

        ctx.reply_at = deliver
        generate(fail)
        worker.reply(user, ctx, "", lambda: None)
        assert entry()[PLAYER]["next_reply"] == 1600 and not sent
        generate(lambda: "离线  文本")
        clock.now = 1599
        worker.reply(user, ctx, "", lambda: None)
        assert not sent
        clock.now = 1600
        worker.reply(user, ctx, "", lambda: None)
        assert sent == ["离线 文本"] and entry()[PLAYER]["next_reply"] == 2200
        generate(lambda: (set_until(0), "迟到文本")[1])
        clock.now = 2200
        worker.reply(user, ctx, "", lambda: None)
        assert entry() is None and len(sent) == 1
        set_until(30)
        generate(lambda: (set_until(40), "旧设定文本")[1])
        worker.reply(user, ctx, "", lambda: None)
        assert entry()[PLAYER]["until"] == 4600 and len(sent) == 1

        def release_before_send(*args, **kwargs):
            set_until(0)
            return deliver(*args, **kwargs)

        ctx.reply_at = release_before_send
        generate(lambda: "生成后解除")
        worker.reply(user, ctx, "", lambda: None)
        assert entry() is None and len(sent) == 1
        ctx.reply_at = deliver
        set_until(30)
        generate(lambda: "快照取消")
        def cancelled():
            raise SnapshotExpired("离线取消")
        worker.reply(user, ctx, "", cancelled)
        assert len(sent) == 1 and entry()[PLAYER]["next_reply"] == 2800
        members.clear(ROOM)
        members.reset_context(ROOM)
        assert worker.active(user)
    with members_at(directory) as reopened:
        assert cold_state.active(reopened.room_state, user, now=3999)
        assert not cold_state.active(reopened.room_state, user, now=4000)
    return "cold_state.py:8–15、cold_reply.py:33–136、members.py:295–296,404–408；一名目标，最多 8 次冷态命令写、7 次回话尝试、2 次入站、1 次开库重启"


def tool_call(name="读资料", **args):
    return {"名称": name, "参数": args}


def tool_request(*calls, **extra):
    return {"工具调用": list(calls), **extra}


@case("三", "通过", "工具循环按本轮参数去重，校验批次并按上限收口")
def tool_limits(_directory):
    invoked, windows = [], []
    def read(**args):
        invoked.append(args)
        return {"资料": [args]}

    tools = ContextTools([ContextTool("读资料", "", {"properties": {"x": {}, "y": {}}, "required": ["x"]}, read)])
    same = tool_call(x=1, y=2)
    other_order = tool_call(y=2, x=1)
    unknown = tool_call("无此工具")
    for rounds in (0, 2, 4):
        invoked.clear()
        model = Model(*[tool_request(*(tool_call(x=5*i+j) for j in range(5))) for i in range(rounds)], {"完成": True})
        assert run_tools(model, "", {}, tools, guard=nullcontext, logger=LOG, rounds=rounds) == {"完成": True}
        assert len(invoked) == 5 * rounds and len(model.calls) == rounds + 1
        assert [json.loads(call[1])["剩余取材次数"] for call in model.calls] == list(range(rounds, -1, -1))

    @contextmanager
    def window():
        windows.append("进入")
        try:
            yield
        finally:
            windows.append("退出")

    invoked.clear()
    model = Model(tool_request(same, other_order, unknown), tool_request(unknown, same), {"完成": True})
    run_tools(model, "", {}, tools, guard=nullcontext, logger=LOG, allocate=lambda calls: [window() for _ in calls])
    last = json.loads(model.calls[-1][1])["取材记录"]
    assert invoked == [{"x": 1, "y": 2}] and windows == ["进入", "退出"] * 2
    assert last[0][0]["结果"] == last[0][1]["结果"] == last[1][1]["结果"]
    assert last[0][2]["结果"] == last[1][0]["结果"] == {"状态": "工具或参数无效，请参照工具目录调整"}
    early = Model(tool_request(same, plan="备用", 取完直接作答=True))
    expect(LLMFormatError, lambda: run_tools(early, "", {}, tools, guard=nullcontext, logger=LOG, allow_plan=True))
    assert run_tools(Model(tool_request(same, 计划="核对", 取完直接作答=True)), "", {}, tools,
                     guard=nullcontext, logger=LOG, allow_plan=True) == {"完成": True}
    for outputs, rounds in (((tool_request(),), 2), ((tool_request(*[same]*6),), 2),
                            ((tool_request(same, {"名称": "读资料", "参数": []}),), 2), ((tool_request(same),), 0)):
        size = len(invoked)
        expect(LLMFormatError, lambda: run_tools(Model(*outputs), "", {}, tools, guard=nullcontext, logger=LOG, rounds=rounds))
        assert len(invoked) == size
    run_tools(Model(tool_request(same), {"完成": True}), "", {}, tools, guard=nullcontext, logger=LOG)
    assert len(invoked) == 3
    return "tool_loop.py:17–61、context_tools.py:47–94；11 次调用，单次最多 5 次模型、20 次工具、0 次磁盘写"


@case("四", "实现边界", "取消拦截下一次工作，模型最终返回与早收口由调用方再守卫")
def tool_cancel(_directory):
    marks = []
    stopped = False
    @contextmanager
    def guard():
        marks.append("检查")
        if stopped:
            raise SnapshotExpired("关闭")
        yield

    def stop_with(output):
        nonlocal stopped
        stopped = True
        return output

    def read(**_args):
        marks.append("执行")
        return {"资料": ["甲"]}

    call = tool_call("读资料", x=1)
    tools = ContextTools([ContextTool("读资料", "", {"properties": {"x": {}}}, read)])
    stopped = True
    model = Model({"完成": True})
    expect(SnapshotExpired, lambda: run_tools(model, "", {}, tools, guard=guard, logger=LOG))
    assert not model.calls
    stopped = False
    expect(SnapshotExpired, lambda: run_tools(Model(lambda: stop_with(tool_request(call))), "", {}, tools,
                                              guard=guard, logger=LOG))
    assert "执行" not in marks
    stopped = False
    assert run_tools(Model(lambda: stop_with({"完成": True})), "", {}, tools, guard=guard, logger=LOG) == {"完成": True}
    expect(SnapshotExpired, lambda: next_guard(guard))

    def read_and_stop(**_args):
        marks.append("停止工具")
        return stop_with({"资料": ["甲"]})

    tools = ContextTools([ContextTool("读资料", "", {"properties": {"x": {}}}, read_and_stop)])
    stopped = False
    expect(SnapshotExpired, lambda: run_tools(Model(tool_request(call, tool_call("读资料", x=2))), "", {},
                                              tools, guard=guard, logger=LOG))
    assert marks.count("停止工具") == 1
    stopped = False
    assert run_tools(Model(tool_request(call, 取完直接作答=True)), "", {}, tools, guard=guard,
                     logger=LOG, allow_plan=True) == {"完成": True}
    expect(SnapshotExpired, lambda: next_guard(guard))
    with members_at(_directory) as members:
        backend_calls = []
        backend = NS(session_id="离线连接", send_text=lambda *args: backend_calls.append(args) or True)
        facade = ServiceFacade(text_delay={"enabled": False})
        facade.bind(backend)
        ctx = PluginContext("复核", {}, facade, text_capabilities({native.V2_EXPORT}), member_store=members)
        source_message = Message("取材", ROOM, sender_id=PLAYER, is_group=True,
                                 session_id=backend.session_id, sequence=1)
        assert members.record(source_message)
        snapshot = members.conversation_snapshot(source_message)
        personality = ctx.personality(source_message)
        live_guard = lambda: ctx.response_guard(snapshot, personality)

        def stale_material():
            members.reset_context(ROOM)
            return {"完成": True}

        assert run_tools(Model(stale_material), "", {}, tools, guard=live_guard, logger=LOG) == {"完成": True}
        expect(SnapshotExpired, lambda: ctx.reply(source_message, "迟到资料", delivery_guard=live_guard))
        assert not backend_calls
    return "tool_loop.py:24–31,46–61、context.py:111–121、delivery.py:57–98；6 条轨迹，每条至多 1 次模型、1 次工具；真实守卫轨迹写 1 条入站消息、1 次上下文重置、0 次出站"


def next_guard(guard):
    with guard():
        pass


@case("五", "通过", "普通取材失败可回收已登记来源，阻断与快照取消向上传播")
def material(_directory):
    clock = datetime.now(timezone.utc)
    def run(*outputs, search_ok=True):
        records = {}
        def record(kind, body):
            key = f"资料{len(records) + 1}"
            records[key] = {"类别": kind, "内容": body}
            return key
        evidence = NS(records=records, person_queries=(), record=record, messages=lambda _: (),
                      snapshot=NS(anchor_id=2))
        search = lambda _: NS(ok=search_ok, note="合成失败", text="离线资料")
        return answer_material.gather_answer_material(
            Model(*outputs), NS(now=lambda: clock), None, None, NS(history=(), anchor_id=2), "近期测试", None,
            current=True, search=search, guard=nullcontext, logger=LOG, evidence=evidence)

    fetch = tool_request(tool_call("search_public", query="查询甲"))
    assert run(LLMError("首轮失败")) is None
    assert run(fetch, TimeoutError("取材超时"), search_ok=False) is None
    for error in (LLMError("失败"), TimeoutError("超时"), LLMFormatError("坏格式")):
        result = run(fetch, error)
        assert tuple(row["内容"] for row in result.public) == ("离线资料",)
    for error in (LLMContentBlocked("阻断"), SnapshotExpired("清空")):
        expect(type(error), lambda: run(fetch, error))
    assert run(fetch, {"依据": ["资料1", "资料1", "无效"]}).public[0]["内容"] == "离线资料"
    return "answer_material.py:514–563；8 条轨迹，每条至多 2 次模型、1 次合成查询、0 次磁盘写"

@case("六", "通过", "必需服务预检和后端能力门禁独立装配")
def capability(directory):
    directory.mkdir()
    plugins = directory / "plugins"
    for name in ("required", "old", "bad", "broken"):
        folder = plugins / name
        folder.mkdir(parents=True)
        source = "class Plugin:\n    def on_message(self, *_): pass\n"
        if name == "broken":
            source += "    def on_load(self, _): raise RuntimeError('合成装配失败')\n"
        (folder / "__init__.py").write_text(source, encoding="utf-8")
    full = {"requires": ["group.image.receive"], "services": ["llm", "llm"], "optional_services": ["knowledge"]}
    json_file(plugins / "required", "plugin.json", full)
    json_file(plugins / "bad", "plugin.json", {"services": "llm"})
    store = ConfigStore(json_file(directory, "config.json", {"plugins": {"required": {"enabled": False}}}))
    old_caps = text_capabilities({native.V2_EXPORT})
    assert "group.image.receive" not in old_caps
    assert "group.image.receive" not in text_capabilities({native.V4_EXPORT})
    assert "group.image.receive" not in text_capabilities({b"WxDownloadImage"})
    new_caps = text_capabilities({native.V4_EXPORT, b"WxDownloadImage"})
    assert "group.image.receive" in new_caps
    mgr = PluginManager(plugins, store, object(), old_caps)
    try:
        specs = mgr.discover()
        assert set(specs) == {"required", "old", "broken"}
        assert specs["old"].requires == {"text.receive"} and not specs["old"].services
        assert specs["required"].optional_services == {"knowledge"}
        assert required_services(specs, store.load()) == set()
        mgr.load_one("old")
        expect(RuntimeError, lambda: mgr.enable("required"))
        assert not mgr.is_active("required") and mgr.is_active("old")
        assert store.load()["plugins"]["required"]["enabled"] is True
        assert required_services(specs, store.load()) == {"llm"}
        expect(RuntimeError, lambda: mgr.load_one("broken"))
        assert not mgr.is_active("broken")
    finally:
        mgr.shutdown()
    mgr = PluginManager(plugins, store, object(), new_caps)
    try:
        mgr.load_one("required")
        assert mgr.is_active("required")
        mgr.disable("required")
        mgr.reload("required")
        assert not mgr.is_active("required")
        mgr.enable("required")
        assert mgr.is_active("required")
    finally:
        mgr.shutdown()
    return "manifest.py:31–84、checks.py:15–26,59–72、manager.py:130–145,165–261、wechat.py:36–51；4 插件、2 实例、最多 4 次持久启停写"


@case("七", "通过", "配置拒绝非法保存并支持保留同节其他字段后重读")
def config(directory):
    directory.mkdir()
    store = ConfigStore(json_file(directory, "config.json", {"plugins": {"old": {"mode": "正常"}}}))
    original = store.path.read_bytes()
    for bad in ({"plugins": {"old": {"enabled": 1}}}, {"wechat_pid": True},
                {"reconnect_seconds": .09}, {"plugin_queue_size": 10001}):
        expect(ValueError, lambda: store.save(bad))
        assert store.path.read_bytes() == original
    with patch("wxbot_framework.config.tempfile.mkstemp", side_effect=OSError("合成写入失败")):
        expect(OSError, lambda: store.set_enabled("old", False))
    assert store.path.read_bytes() == original
    store.set_enabled("old", False)
    store.update_section("plugins", {"new": {"enabled": True}})
    expected = {"old": {"mode": "正常", "enabled": False}, "new": {"enabled": True}}
    assert ConfigStore(store.path).load()["plugins"] == expected
    store.set_enabled("old", False)
    assert ConfigStore(store.path).load()["plugins"] == expected
    return "config.py:21–107；4 次校验拒绝、1 次写前故障、3 次成功替换、2 次新实例读回"


@case("八", "通过，修订原判", "当前段玩家与机器人共享已用词，续接换段允许旧段词")
def idioms(directory):
    words = ["一心一意", "意气风发", "发扬光大", "大公无私"]
    with members_at(directory) as members:
        tracker = MessageWatermarks()
        replies, outcome = [], True

        def reply(_msg, body, **_options):
            replies.append(body)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def unavailable(*_args):
            raise LLMError("合成表外判定故障")

        ctx = NS(config={}, room_state=members.room_state, logger=LOG, reply=reply, reply_at=reply,
                 message_epoch=tracker.epoch, message_watermark=tracker.latest,
                 personality=lambda _: NS(name="离线人格"),
                 llm_for=lambda *_a, **_k: NS(complete_json=unavailable))
        game = Plugin()
        with patch("plugins.idiom_chain.judge.Lexicon", return_value=Lexicon(words=words)):
            game.on_load(ctx)
        def play(body):
            game.on_message(tracker.capture(Message(body, ROOM, sender_id=PLAYER, is_group=True)), ctx)

        state = lambda: members.room_state.get(ROOM, "idiom_chain")
        assert state() is None
        play("成语接龙")
        assert state()["used"] == ["一心一意"] and state()["rounds"] == 0
        for negative in (False, SnapshotExpired("取消")):
            outcome = negative
            play("意气风发")
            assert state()["used"] == ["一心一意"] and state()["rounds"] == 0
        outcome = True
        play("意味深长")
        assert state()["rounds"] == 0
        play("意气风发")
        assert state()["used"] == words[:3] and state()["rounds"] == 1
        # 当前字「大」的段内拒绝用词库判定器的真实入口构造，排除首字错误造成的假阳性。
        verdict = game.judge.evaluate("发扬光意", "意气风发", tuple(state()["used"]))
        assert not verdict.accepted and "已经用过" in verdict.reason
        members.clear(ROOM)
        game.on_unload(ctx)
        tracker = MessageWatermarks()
        ctx.message_epoch, ctx.message_watermark = tracker.epoch, tracker.latest
        game = Plugin()
        with patch("plugins.idiom_chain.judge.Lexicon", return_value=Lexicon(words=words)):
            game.on_load(ctx)
        play("接龙状态")
        assert state()["used"] == words[:3] and game.games[ROOM].rounds == 1
        play("大公无私")
        assert state()["used"] == words[:1] and state()["rounds"] == 2 and state()["rescues_left"] == 2
        play("意气风发")
        assert state()["rounds"] == 3 and state()["scores"] == {PLAYER: 3}
        play("退出接龙")
        assert state() is None
        play("成语接龙")
        assert state()["rounds"] == 0 and state()["used"] == words[:1]
    with members_at(directory / "最短跨段") as members:
        tracker = MessageWatermarks()
        ctx.room_state = members.room_state
        ctx.message_epoch, ctx.message_watermark = tracker.epoch, tracker.latest
        game = Plugin()
        with patch("plugins.idiom_chain.judge.Lexicon", return_value=Lexicon(words=words[:2])):
            game.on_load(ctx)
        play("成语接龙")
        play("意气风发")
        minimal = members.room_state.get(ROOM, "idiom_chain")
        assert minimal["rounds"] == 1 and minimal["used"] == words[:1] and minimal["rescues_left"] == 2
        play("意气风发")
        minimal = members.room_state.get(ROOM, "idiom_chain")
        assert minimal["rounds"] == 2 and minimal["scores"] == {PLAYER: 2} and minimal["rescues_left"] == 1
    return "README.md:26,28、judge.py:32–50、__init__.py:120–185,208–242,246–350；两条轨迹分别 10 和 3 次群输入、另 1 次判定器直测；合计至多 11 次群态写"


def query(members, sql):
    return [tuple(row) for row in members.connection().execute(sql)]


def ingress(members, *, room_state=None):
    messages, learned = [], []
    plugins = NS(capture=MessageWatermarks().capture, dispatch=messages.append, is_active=lambda _: False)
    app = NS(config={"chat_allowlist": [ROOM]}, members=members, plugins=plugins,
             maintenance_router=None, room_state=room_state, memory_worker=NS(notify=lambda: learned.append(True)))
    return MessageIngress(app), messages, learned


def raw_event(message_type, seq, text, *, at):
    fields = {"size": ctypes.sizeof(message_type), "present": 1, "type": 1, "sequence": seq, "thread_id": 1,
              "sender": ROOM.encode(), "receiver": BOT.encode(), "text": (BOT + ":\n" + text).encode(),
              "mention_source": f"<atuserlist>{at}</atuserlist>".encode()}
    if message_type is native.ReceivedMediaMessageV4:
        fields["native_message_id"] = 1000 + seq
    return message_type(**fields)


@contextmanager
def backend_for(entry, directory, version, export, runner):
    expected_type = native.ReceivedMediaMessageV4 if export == native.V4_EXPORT else native.ReceivedTextMessageV2
    def make_channel(pid, *, dll, poll_export, message_type):
        assert pid == 1 and poll_export == export and message_type is expected_type
        return NS(poll=None)

    with patch.object(native, "bridge_exports", return_value={export}):
        assert native.text_message_binding() == (export, expected_type)
        backend = NativeTextBackend(ROOT, {"wechat_pid": 1, "image_directory": str(directory)})
    raw = backend.raw
    facade = ServiceFacade()
    facade.bind(backend)
    with patch.object(raw, "_read_account", return_value=BOT), \
         patch.object(raw, "_sender_wechat_name", return_value=None), \
         patch.object(raw, "_run", side_effect=runner):
        with patch.object(filehelper_service, "ReceiveChannel", side_effect=make_channel), \
             patch.object(filehelper_service.threading, "Thread", return_value=NS(start=lambda: None)):
            assert backend.start(entry)
        assert raw.wechat_version == version and raw._message_type is expected_type
        yield backend, facade
    raw._stop.set()


def receive(raw, event):
    assert type(event) is raw._message_type and event.size == ctypes.sizeof(event) and event.present
    events = iter((event,))
    def poll():
        packet = next(events, None)
        if packet is None:
            raw._stop.set()
        return packet
    raw._channel.poll = poll
    raw._receive_loop()
    assert raw.last_error is None
    raw._stop.clear()


def source(backend, seq):
    return Message("问题", ROOM, sender_id=PLAYER, is_group=True, session_id=backend.session_id, sequence=seq)
def receipt_case(directory, count, version, export, *, clear=False, mismatched=False, reconnect=False):
    with members_at(directory) as members:
        submit, dispatched, learned = ingress(members)
        clock = NS(seconds=1000.0)
        clock.monotonic = lambda: clock.seconds
        calls = []

        def run(mode, **options):
            if mode == "--listen":
                return {"pid": 1, "code": 0, "wechat_version": version}
            assert mode == "--dispatch" and options["keep_loaded"]
            calls.append((clock.seconds, options))
            endpoint = len(calls) in (1, count)
            clock.seconds += 15 if endpoint else 0.2
            response = {"mode": mode, "pid": options["pid"], "target": ROOM, "code": 0,
                        "report_path": str(directory / f"原生报告-{len(calls)}.json"),
                        "wechat_version": version, "cleanup_code": 0, "dll_unloaded": False,
                        "success": not endpoint}
            if not endpoint:
                response["report"] = {"completion_success": True, "target": ROOM,
                                      "text": options["text"], "at_members": ",".join(options["mentions"])}
                response["report_retained"] = False
            return response

        with backend_for(submit.submit, directory, version, export, run) as (backend, facade):
            def wait(seconds):
                clock.seconds += seconds
                return False

            context = PluginContext("复核", {}, facade, text_capabilities({export}), member_store=members)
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
                echo = raw_event(backend.raw._message_type, 900, first["text"], at="wxid_other" if mismatched else first["mentions"][0])
                assert clock.seconds - calls[0][0] < 120
                if reconnect:
                    with backend_for(submit.submit, directory, version, export, run) as (new_backend, _):
                        backend = new_backend
                        receive(backend.raw, echo)
                        receive(backend.raw, echo)
                else:
                    receive(backend.raw, echo)
                assert len(dispatched) == count
                expected = count == 65 and not mismatched and not reconnect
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
                if reconnect:
                    assert not stored and len(learned) == count + 1
                    assert query(members, "SELECT session_id,sequence,reply_to,bot_generated FROM messages WHERE sequence=900") == [(backend.session_id, 900, 0, 0)]
                elif expected and not clear:
                    assert stored == [("bot-reply", 0, ids[-1], 1)] and len(learned) == count
                else:
                    assert stored == [(backend.session_id, 900, 0, 1)] and len(learned) == count + 1
                if not reconnect:
                    receive(backend.raw, echo)
                assert callbacks == ([count] if expected else [])
                assert query(members, "SELECT COUNT(*) FROM messages WHERE bot_generated=1 AND "
                             "(sequence=900 OR text='同文')") == [(0 if reconnect else 1,)]
                return round(clock.seconds - calls[0][0], 2)



def versions_and_exports():
    profiles = json.loads((ROOT / "native" / "compatibility.json").read_text(encoding="utf-8"))["profiles"]
    versions = [profile["wechat_version"] for profile in profiles]
    assert {"4.1.15.13", "4.2.0.12", "4.2.0.13"} <= set(versions) and "4.1.9.0" not in versions
    return [(version, export) for version in versions for export in (native.V4_EXPORT, native.V2_EXPORT)]


@case("九", "实现反例", "同会话首笔迟到回显不得确认同键的末笔")
def receipt_boundary(directory):
    observed = []
    for index, (version, export) in enumerate(versions_and_exports(), 1):
        observed.append([receipt_case(directory / f"{index}-{n}", n, version, export) for n in (64, 65)])
    assert observed == [[55.0, 55.4]] * 6
    return "text_receipts.py:65–99、native/text_service.py:42–53,287–349,475–497；3 版本×2 结构×64/65 笔，均为 55.0/55.4 秒"


@case("十", "通过局部规则", "艾特不符、清空与重开分别隔离误确认或账本写入")
def receipt_controls(directory):
    for index, (version, export) in enumerate(versions_and_exports(), 1):
        for name, options in (("艾特", {"mismatched": True}), ("清空", {"clear": True}),
                              ("上下文", {"clear": "上下文"}), ("重开", {"reconnect": True})):
            assert receipt_case(directory / f"{index}-{name}", 65, version, export, **options) == 55.4
    return "native/text_service.py:195–212,287–349、text_receipts.py:35–48,79–87、members.py:295–296,404–408；24 条轨迹，各 65 笔、2 次回显"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", choices=list(ROWS), help="仅复跑指定编号")
    identifier = parser.parse_args().id
    logging.basicConfig(level=logging.CRITICAL)
    run = OUT / ("复跑-" + uuid4().hex[:10])
    run.mkdir()
    rows = []
    for key, (status, rule, replay) in ROWS.items():
        if identifier and identifier != key:
            continue
        evidence = replay(run / key)
        rows.append((key, status, rule, evidence))
        print(key, status, evidence, flush=True)
    if not identifier:
        with (OUT / "results.tsv").open("w", encoding="utf-8", newline="") as file:
            writer = csv.writer(file, delimiter="\t", lineterminator="\n")
            writer.writerow(("id", "status", "rule", "evidence"))
            writer.writerows(rows)


if __name__ == "__main__":
    main()
