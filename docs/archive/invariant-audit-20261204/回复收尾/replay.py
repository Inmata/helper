"""八项冻结现场的离线见证。业务断言失败时退出非零。"""
from contextlib import contextmanager
import logging
from dataclasses import replace
from itertools import product
from pathlib import Path
import runpy
import sys
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "现场"
sys.path.insert(0, str(ROOT))

from plugins._shared.stickers import sticker_catalog
from plugins.mention_chat import Plugin
from plugins.mention_chat.song_request import SIMPLE_TITLE, command_song
from wxbot_framework.commands import command_text
from wxbot_framework.conversation.answer_material import gather_answer_material
from wxbot_framework.conversation.context_tools import ContextTool, ContextTools
from wxbot_framework.conversation.evidence_tools import ConversationEvidence
from wxbot_framework.conversation.members import SnapshotExpired
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.conversation.tool_loop import run_tools
from wxbot_framework.integrations.llm import LLMContentBlocked, LLMError
from wxbot_framework.integrations.reply_budget import ReplyDraft
from wxbot_framework.messaging.message import VoiceSubmission
from wxbot_framework.messaging.text_receipts import PendingText, TextNotSubmitted
from wxbot_framework.plugin_engine.context import PluginContext

QUEUE = runpy.run_path(str(HERE.parent / "队列复核" / "replay.py"))
message, store, service = (QUEUE[key] for key in ("message", "store", "service"))
ROOM = QUEUE["ROOM"]
LOG = logging.getLogger("回复收尾")


def check57():
    QUEUE["stale_retry_occupancy"]()


def check62():
    example_titles = ("雨爱", "《雨爱》", "《雨爱》清唱版", "《雨爱》伴奏版", "《雨爱》带伴奏版", "")
    prefixes = ("", "清唱", "伴奏", "带伴奏", "未知词")
    for title, prefix in product(example_titles, prefixes):
        raw = "@机器人\u2005 /点歌   " + " ".join(filter(None, (prefix, title)))
        parts = command_text(raw).split(maxsplit=1)
        assert parts[0] == "/点歌"
        args = parts[1] if len(parts) == 2 else ""
        action = command_song(args)
        assert action.a_cappella is (prefix not in {"伴奏", "带伴奏"} and
                                     (prefix == "未知词" or title not in example_titles[3:5]))
        assert action.mode == ("song_any" if not title and prefix != "未知词" else "song")
        if prefix != "未知词" and title.startswith("《"):
            assert SIMPLE_TITLE.fullmatch(title) and action.title == "雨爱"


def check63():
    from tests.test_voice_reply import VoiceTests

    fixture = VoiceTests()
    members = store()
    plugin = Plugin()
    plugin.members = members
    voice = plugin.voice_reply
    heard = []
    backend = service(send_voice=lambda _room, wav: heard.append(wav) or VoiceSubmission("离线语音"))
    ctx = PluginContext("收尾", {}, backend, {"voice.send"}, member_store=members,
                        room_state_store=SimpleNamespace(get=lambda *_: {}))
    ctx._jev = SimpleNamespace(noul=lambda *_a, **_kw: [0.0])
    incoming = message(1, "/语音 一句话")
    try:
        assert members.record(incoming)
        local = fixture.worker()
        voice._local = local
        personality = ctx.personality(incoming)
        voice._voices = (personality.voice,)
        synthesize = local.synthesize

        def close_after_audio(*args):
            wav = synthesize(*args)
            assert wav == b"audio" and not voice._stopped
            voice.close()
            assert voice._stopped and voice._local is None and local._process.poll() is not None
            return wav

        with patch.object(local, "synthesize", side_effect=close_after_audio):
            for _ in plugin._read_voice_command(incoming, ctx, "一句话"):
                pass
        assert heard == [b"audio"]
        assert voice.send(incoming, ctx, "下一句", voice=personality.voice,
                          guard=lambda: ctx.personality_guard(personality)) is None
        assert heard == [b"audio"]
    finally:
        voice.close()
        fixture.doCleanups()
        members.close()


def check64():
    expected = "这对吗 给您鼓掌 笑死 笑不活了 猫猫震惊 我裂开了 我看看怎么个事 我先化了 懂了 当场去世 就这 小丑竟是我 吃瓜 你继续 一句都不想说".split()
    catalog = sticker_catalog()
    directory = ROOT / "plugins" / "_shared" / "stickers"
    assert catalog == {name: directory / f"{name}.png" for name in expected}
    assert all(path.is_file() for path in catalog.values())


def check66():
    members = store()
    wait = ReplyWait(None)
    sends = []
    ctx = PluginContext("收尾", {}, service(send_at_text=lambda _r, body, _at: sends.append(body) or True),
                        (), member_store=members)
    try:
        old, extra = message(1, "旧问"), message(2, "补充一个条件")
        assert members.record(old)
        turns = members.turns
        turn = turns.open(old, old.text, 0)
        budget = wait.accept(old, ctx, 3600)
        budget.ready = ReplyDraft(0, "只回答旧问的草稿", lambda: turns.has_addition(turn), None)
        assert members.record(extra) and turns.has_addition(turn)
        size = turns._seen.maxlen
        assert size == 128
        for offset in range(size):
            unrelated = replace(message(3 + offset, f"其他人第 {offset} 条"), sender_id="wxid_beta")
            assert members.record(unrelated)
            assert turns.has_addition(turn) is (offset + 1 < size)
        assert turn.cursor == 1 and turns.active(old) is turn
        assert not turns.additions(turn) and budget.draft_is_current(budget.ready)
        wait.finish(budget, "离线触发到期", quiet=True)
        assert len(sends) == 1 and sends[0].endswith("只回答旧问的草稿")
    finally:
        wait.close()
        members.close()


def check67():
    members = store()
    wait = ReplyWait(None)
    sends = []
    pending = PendingText(ROOM, "首段", (), monotonic())

    def send(_room, part):
        sends.append(part)
        if part == "首段":
            pending.confirm()
            raise TextNotSubmitted("首个本地入口明确未接收")
        return True

    ctx = PluginContext("收尾", {}, service(send_text=send), (), member_store=members)
    try:
        old, retry = message(1, "旧问"), message(2, "再发一次")
        assert members.record(old) and members.record(retry)
        budget = wait.accept(old, ctx, 90)
        snapshot, personality = members.conversation_snapshot(old), ctx.personality(old)
        guard = lambda: ctx.response_guard(snapshot, personality)
        wait.keep_text(old, budget, 0, guard, (("首段", False), ("次段", False)), pending)
        assert wait.resend(retry, ctx, retry.text)
        assert pending.confirmed and sends == ["首段", "次段"]
        assert wait.resend(retry, ctx, retry.text) and sends == ["首段", "次段"]
        wait.keep_text(old, budget, 0, guard, (("替换对象的段", False),), None)
        assert wait.resend(retry, ctx, retry.text) and sends == ["首段", "次段", "替换对象的段"]
    finally:
        wait.close()
        members.close()


def check72():
    for cut in ("模型", "工具"):
        members = store()
        incoming = message(1)
        trace = []
        try:
            assert members.record(incoming)
            ctx = PluginContext("收尾", {}, service(), (), member_store=members)
            snapshot, personality = members.conversation_snapshot(incoming), ctx.personality(incoming)
            checked = 0

            @contextmanager
            def guard():
                nonlocal checked
                with ctx.response_guard(snapshot, personality):
                    checked += 1
                    yield
                if checked == (1 if cut == "模型" else 2):
                    members.reset_context(ROOM)
                    trace.append("清空")

            def complete(*_args, **_options):
                trace.append("模型")
                if cut == "模型":
                    return {"完成": True}
                return {"工具调用": [{"名称": "读资料", "参数": {}}]}

            def fetch():
                trace.append("工具")
                return {"资料": ["离线"]}

            tools = ContextTools([ContextTool("读资料", "", {"properties": {}}, fetch)])
            model = SimpleNamespace(complete_json=complete)
            if cut == "模型":
                assert run_tools(model, "", {}, tools, guard=guard, logger=LOG) == {"完成": True}
                assert trace == ["清空", "模型"]
            else:
                try:
                    run_tools(model, "", {}, tools, guard=guard, logger=LOG)
                except SnapshotExpired:
                    assert trace == ["模型", "清空", "工具"]
                else:
                    raise AssertionError("下一次模型入口应拦截旧快照")
        finally:
            members.close()


def check73():
    members = store()
    incoming = message(1, "核对近期资料")
    try:
        assert members.record(incoming)
        backend = service()
        ctx = PluginContext("收尾", {}, backend, (), member_store=members)
        snapshot, personality = members.conversation_snapshot(incoming), ctx.personality(incoming)
        guard = lambda: ctx.response_guard(snapshot, personality)
        evidence = ConversationEvidence(members, None, snapshot, incoming, guard=guard)
        old = evidence.record("公开搜索结果", "取材进入前的旧资料")
        fetch = {"工具调用": [{"名称": "search_public", "参数": {"query": "合成查询"}}]}

        def run(*steps):
            responses = iter(steps)

            def complete(*_args, **_options):
                value = next(responses)
                if isinstance(value, Exception):
                    raise value
                return value

            return gather_answer_material(
                SimpleNamespace(complete_json=complete), members, None, incoming, snapshot, incoming.text, None,
                current=True, search=lambda _query: SimpleNamespace(ok=True, text="本轮登记"),
                guard=guard, logger=LOG, evidence=evidence)

        assert run(LLMError("首轮失败")) is None
        result = run(fetch, LLMError("登记后失败"))
        assert [row["内容"] for row in result.public] == ["本轮登记"]
        assert old in result.sources and old not in result.public
        for error in (LLMContentBlocked("阻断"), SnapshotExpired("取消"), OSError("落地依赖故障")):
            try:
                run(error)
            except type(error) as raised:
                assert raised is error
            else:
                raise AssertionError(f"应原样传播 {type(error).__name__}")
        assert run(TimeoutError("同一证据对象的下一次调用")) is None
    finally:
        members.close()


if __name__ == "__main__":
    checks = {f"终核{number}": globals()[f"check{number}"] for number in (57, 62, 63, 64, 66, 67, 72, 73)}
    for key in sys.argv[1:] or checks:
        checks[key]()
        print(f"{key} 离线断言通过", flush=True)
