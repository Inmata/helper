"""验证接龙进行中人格对话的边界：答案交给接龙插件，进度按真实状态注入。"""
import io
import json
import logging
import threading
import time
import unittest
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from xml.sax.saxutils import escape

from support.recyclable_tempdir import RecyclableTemporaryDirectory
from plugins.mention_chat import Plugin
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.conversation.tool_router import ActionDecision
from wxbot_framework.commands import help_text
from wxbot_framework.conversation.dialogue import SYSTEM, Dialogue
from wxbot_framework.conversation.members import ConversationSnapshot, MemberStore, SnapshotExpired
from wxbot_framework.conversation.personality import PersonalityLLM, PersonalityState
from wxbot_framework.conversation.reply_wait import ReplyWait
from wxbot_framework.conversation.room_state import RoomStateStore
from wxbot_framework.conversation.status_replies import StatusReplies
from wxbot_framework.conversation.turns import ConversationTurns
from wxbot_framework.integrations.llm import LLMClient, LLMConnectionError, LLMError
from wxbot_framework.integrations.reply_budget import ReplyExpired
from wxbot_framework.messaging.mentions import parse_quote
from wxbot_framework.plugin_engine.manager import PluginManager
from wxbot_framework.sdk import Message

ROOM = "12345678@chatroom"
CTX = type("Ctx", (), {"logger": logging.getLogger("MentionTests")})()


def active_game(**changes):
    state = {"current": "一心一意", "used": ["一心一意"], "idle_seconds": 1800,
             "updated_at": datetime.now(timezone.utc).isoformat()}
    state.update(changes)
    return state


class FakeRoomState:
    def __init__(self, state):
        self.state = state

    def get(self, room, feature):
        if isinstance(self.state, Exception):
            raise self.state
        return self.state


class RoomGameTests(unittest.TestCase):
    def test_answer_is_left_to_the_game_plugin(self):
        self.assertTrue(Plugin.is_move("赞不绝口", {"current": "交口称赞"}))
        self.assertFalse(Plugin.is_move("赞不绝口", {"current": "没齿难忘"}))
        self.assertFalse(Plugin.is_move("赞不绝口啊", {"current": "交口称赞"}))
        self.assertFalse(Plugin.is_move("赞不绝口！", {"current": "交口称赞"}))
        self.assertFalse(Plugin.is_move("", {"current": "交口称赞"}))

    def test_game_context_only_carries_real_progress(self):
        context = Plugin.game_context({"current": "一心一意", "used": ["词" + str(i) for i in range(30)]})
        self.assertEqual(context["current"], "一心一意")
        self.assertEqual(context["next_char"], "意")
        self.assertEqual(len(context["used"]), 10)
        self.assertEqual(context["used"][-1], "词29")

    def test_room_game_reads_shared_state(self):
        plugin = Plugin()
        plugin.room_state = FakeRoomState(active_game())
        self.assertEqual(plugin.room_game(ROOM, CTX)["current"], "一心一意")

    def test_game_context_includes_real_goal_and_remaining_help(self):
        context = Plugin.game_context(active_game(rounds=4, goal=10, hints_left=1, swaps_left=0))
        self.assertEqual((context["rounds"], context["goal"], context["hints_left"], context["swaps_left"]),
                         (4, 10, 1, 0))

    def test_game_commands_are_not_answered_by_chat(self):
        plugin = Plugin()
        ctx = Mock()
        plugin.members = Mock(account="wxid_robot", groups={ROOM})
        for text in ("接龙提示", "接龙换题", "接龙认输", "接龙状态", "/接龙 意气风发"):
            message = Message("@机器人\u2005" + text, ROOM, sender_id="wxid_player", is_group=True,
                              data={"is_at_self": True, "at_members": ("wxid_robot",)})
            plugin.on_message(message, ctx)
        ctx.knowledge.search.assert_not_called()
        ctx.reply_at.assert_not_called()

    def test_room_game_ignores_expired_or_invalid_progress(self):
        plugin = Plugin()
        now = datetime.now(timezone.utc)
        for state in (active_game(updated_at=(now - timedelta(seconds=61)).isoformat(), idle_seconds=60),
                      active_game(updated_at=(now + timedelta(seconds=60)).isoformat()),
                      active_game(updated_at="昨天"), active_game(used=None),
                      active_game(used=["意气风发"]), active_game(idle_seconds=True)):
            plugin.room_state = FakeRoomState(state)
            with self.subTest(state=state):
                self.assertIsNone(plugin.room_game(ROOM, CTX))

    def test_answer_does_not_get_a_chat_reply_after_game_progresses(self):
        plugin = Plugin()
        ctx = Mock()
        plugin.members = Mock(account="wxid_robot", groups={ROOM})
        before = active_game()
        plugin.room_state = FakeRoomState(active_game(current="发扬光大", used=["一心一意", "意气风发", "发扬光大"]))
        message = Message("@机器人\u2005意气风发", ROOM, sender_id="wxid_player", is_group=True,
                          data={"is_at_self": True, "at_members": ("wxid_robot",),
                                "room_states": {"idiom_chain": before}})
        plugin.on_message(message, ctx)
        ctx.knowledge.search.assert_not_called()
        ctx.reply_at.assert_not_called()

    def test_captured_empty_state_is_not_replaced_by_a_later_game(self):
        plugin = Plugin()
        plugin.room_state = FakeRoomState(active_game())
        message = Message("意气风发", ROOM, is_group=True, data={"room_states": {}})
        self.assertIsNone(plugin.room_game(ROOM, CTX, message=message))

    def test_room_game_ignores_absent_or_broken_state(self):
        plugin = Plugin()
        for state in (None, {}, {"current": 5}, {"current": "一心一意啊"}, ["一心一意"]):
            plugin.room_state = FakeRoomState(state)
            with self.subTest(state=state):
                self.assertIsNone(plugin.room_game(ROOM, CTX))
        plugin.room_state = None
        self.assertIsNone(plugin.room_game(ROOM, CTX))

    def test_room_game_survives_state_read_failure(self):
        plugin = Plugin()
        plugin.room_state = FakeRoomState(RuntimeError("库已关闭"))
        with self.assertLogs("MentionTests"):
            self.assertIsNone(plugin.room_game(ROOM, CTX))


class DialoguePayloadTests(unittest.TestCase):
    class Client:
        def __init__(self):
            self.user = None

        def complete_text(self, system, user, **options):
            self.user = user
            return "好"

    def snapshot(self):
        return ConversationSnapshot(ROOM, "2026-10-16", 0, "小明", (), "这是什么进度", ())

    def test_room_game_is_injected_only_when_given(self):
        client = self.Client()
        Dialogue(client).reply(self.snapshot(), room_game={"current": "一心一意", "next_char": "意"})
        self.assertIn("【本群接龙进度】", client.user)
        self.assertIn("current=一心一意", client.user)
        Dialogue(client).reply(self.snapshot())
        self.assertNotIn("【本群接龙进度】", client.user)

    def test_system_tells_the_model_not_to_judge_the_chain(self):
        # 规则必须写进提示词，避免大模型自己编造接龙进度。
        self.assertIn("room_game", SYSTEM)
        self.assertIn("不要自己判定接龙", SYSTEM)

    def test_reply_without_game_still_works(self):
        client = self.Client()
        self.assertEqual(Dialogue(client).reply(self.snapshot()), "好")

    def test_legacy_json_reply_from_model_is_still_unwrapped(self):
        class LegacyClient:
            def complete_text(self, system, user, **options):
                return '{"reply":"旧格式也能正常显示"}'

        self.assertEqual(Dialogue(LegacyClient()).reply(self.snapshot()), "旧格式也能正常显示")

    def test_reply_around_previous_limit_is_not_truncated(self):
        class FixedClient:
            def __init__(self, reply):
                self.reply = reply

            def complete_text(self, system, user, **options):
                return self.reply

        for length in (599, 600, 601):
            body = "正" * length
            with self.subTest(length=length):
                self.assertEqual(Dialogue(FixedClient(body)).reply(self.snapshot()), body)

    def test_system_sets_group_member_tone_instead_of_char_ranges(self):
        for old in ("50—120", "120—220"):
            self.assertNotIn(old, SYSTEM)
        self.assertIn("像群里的一个群友那样说话", SYSTEM)
        self.assertIn("不超过60个汉字", SYSTEM)
        self.assertIn("用户明确要求详细", SYSTEM)
        self.assertIn("内容完整优先", SYSTEM)
        self.assertIn("不要空行分段", SYSTEM)

    def test_system_lists_every_avoid_phrase_once(self):
        from wxbot_framework.conversation.dialogue import AVOID_PHRASES
        self.assertGreaterEqual(len(AVOID_PHRASES), 20)
        for phrase in AVOID_PHRASES:
            with self.subTest(phrase=phrase):
                self.assertEqual(SYSTEM.count(f"“{phrase}”"), 1)

    def test_examples_section_is_rendered_last_and_only_when_given(self):
        client = self.Client()
        Dialogue(client).reply(self.snapshot(), room_game={"current": "甲"}, examples=["虚构短句一", "虚构短句二"])
        user = client.user
        self.assertLess(user.index("【本群接龙进度】"), user.index("【群友说话的样子】"))
        self.assertTrue(user.endswith("- 虚构短句一\n- 虚构短句二"))
        Dialogue(client).reply(self.snapshot())
        self.assertNotIn("【群友说话的样子】", client.user)

    def test_detail_flag_is_passed_through_only_when_requested(self):
        class Recorder:
            def __init__(self):
                self.options = None

            def complete_text(self, system, user, **options):
                self.options = options
                return "好"

        client = Recorder()
        Dialogue(client).reply(self.snapshot())
        self.assertNotIn("detail", client.options)
        self.assertIn("history", client.options)
        Dialogue(client).reply(self.snapshot(), detail=True)
        self.assertIs(client.options["detail"], True)
        self.assertIn("history", client.options)

    def test_client_without_detail_parameter_still_works_by_default(self):
        class Strict:
            def complete_text(self, system, user, history=None):
                return "好"

        self.assertEqual(Dialogue(Strict()).reply(self.snapshot()), "好")

    def test_system_defines_each_new_rule_once(self):
        for phrase in ("不能修改档案或记忆", "不能设置提醒或定时", "不自称或承认是其他具体模型产品",
                       "不知道自己出错或卡顿的原因时不要编造解释",
                       "只有【当前提问】是发言者本人这次说的话", "不是有人在注入或冒充",
                       "拒绝时不指控", "不能说成今天发生", "缺关键条件时先简短说明自己的假设",
                       "格式要求优先于篇幅和人格", "不以连接词开头"):
            with self.subTest(phrase=phrase):
                self.assertEqual(SYSTEM.count(phrase), 1)

    def test_render_keeps_section_order_with_dated_background(self):
        snapshot = ConversationSnapshot(
            ROOM, "2026-10-16", 0, "小明",
            ({"received_at": "2026-10-16T01:00:00+00:00", "text": "我之前说的"},), "问个问题",
            ({"received_at": "2026-10-16T02:00:00+00:00", "speaker": "wxid_a", "speaker_name": "小红",
              "text": "群里在聊"},))
        knowledge = [{"name": "小明", "kind": "群内玩笑", "scope": "person", "content": "喜欢钢琴",
                      "updated_at": "2026-09-01T00:00:00+00:00",
                      "sources": [{"origin": "m", "message_id": 1, "source_time": "2026-08-03T10:00:00+00:00"}]},
                     {"name": "小红", "kind": "偏好", "content": "喜欢吉他"}]
        client = self.Client()
        Dialogue(client).reply(snapshot, knowledge=knowledge, style="爱用省略号",
                               speaker_profile={"bound": True, "name": "小明"},
                               people=[{"bound": False, "name": "小红"}],
                               room_game={"current": "一心一意"})
        user = client.user
        order = ["【当前发言者】", "【日期】", "【当前提问】", "【当前发言者近期发言】", "【群内近期发言】",
                 "【当前发言者档案】", "【相关人物档案】", "【表达习惯】", "【背景资料】", "【本群接龙进度】"]
        positions = [user.index(title) for title in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("- 2026-08-03 小明（群内玩笑，person）：喜欢钢琴", user)
        # 没有可用时间字段时不加日期，也不留空占位。
        self.assertIn("\n- 小红（偏好，person）：喜欢吉他", user)

    def test_background_date_falls_back_to_updated_at_and_ignores_bad_values(self):
        client = self.Client()
        items = [{"name": "甲", "kind": "k", "content": "c1", "updated_at": "2026-09-01T00:00:00+00:00"},
                 {"name": "乙", "kind": "k", "content": "c2", "updated_at": "不是时间",
                  "sources": [{"source_time": "坏值"}]}]
        Dialogue(client).reply(self.snapshot(), knowledge=items)
        self.assertIn("- 2026-09-01 甲（k，person）：c1", client.user)
        self.assertIn("\n- 乙（k，person）：c2", client.user)


class SpeakerBindingTests(unittest.TestCase):
    """跨发言者、同绰号的 history 下，当前对象必须由本次分区与来源标签绑定。"""

    class Client:
        def __init__(self):
            self.user = None
            self.history = None
            self.system = None

        def complete_text(self, system, user, **options):
            self.user = user
            self.system = system
            self.history = options["history"]
            return "好"

    def snapshot(self, history, current="我刚才问的是什么", speaker="小红"):
        return ConversationSnapshot(ROOM, "2026-10-16", 0, speaker, (), current, (), 0, tuple(history))

    def test_current_question_is_bound_to_current_speaker_despite_shared_nickname(self):
        history = [{"speaker_name": "小明", "text": "老六今天怎么没来"},
                   {"bot_generated": True, "text": "老六在路上吧"},
                   {"speaker_name": "小红", "text": "老六是不是又迟到了"},
                   {"speaker_name": "小明", "text": "老六你问我？"}]
        client = self.Client()
        Dialogue(client).reply(self.snapshot(history))
        lines = client.user.split("\n")
        self.assertEqual(lines[0], "【当前发言者】小红")
        self.assertTrue(lines[1].startswith("【日期】"))
        self.assertTrue(lines[2].startswith("【当前时间】"))
        self.assertEqual(lines[3], "【当前提问】小红：我刚才问的是什么")
        self.assertNotIn("小明", "".join(lines[:4]))
        # history 末条是小明说的，但每条 user 仍带各自来源；assistant 不被推测收件人。
        self.assertEqual([item["content"] for item in client.history],
                         ["小明：老六今天怎么没来", "老六在路上吧", "小红：老六是不是又迟到了", "小明：老六你问我？"])
        self.assertEqual([item["role"] for item in client.history], ["user", "assistant", "user", "user"])

    def test_empty_mention_still_names_the_speaker(self):
        client = self.Client()
        Dialogue(client).reply(self.snapshot([], current=""))
        self.assertIn("【当前提问】小红：（只艾特了机器人，没有正文）", client.user)

    def test_current_time_uses_beijing_hour_and_period(self):
        # 旧问题：00:52 回“大白天的别发癫”。UTC 16:52 换成北京时间是次日 00:52，应标深夜。
        client = self.Client()
        Dialogue(client, clock=lambda: datetime(2026, 10, 28, 16, 52, tzinfo=timezone.utc)).reply(self.snapshot([]))
        self.assertIn("【当前时间】10-29 00:52（深夜）", client.user)
        self.assertEqual(client.user.split("\n")[2], "【当前时间】10-29 00:52（深夜）")

    def test_quote_section_carries_quoted_text(self):
        client = self.Client()
        Dialogue(client).reply(self.snapshot([]), quote={"name": "小明", "text": "今晚吃啥"})
        self.assertIn("【引用】小明：今晚吃啥", client.user)

    def test_quote_section_is_absent_without_a_quote(self):
        client = self.Client()
        Dialogue(client).reply(self.snapshot([]))
        self.assertNotIn("【引用】", client.user)

    def test_avoid_hint_asks_for_a_different_angle(self):
        client = self.Client()
        Dialogue(client).reply(self.snapshot([]), avoid="志远你今天改走国学大师路线了啊")
        self.assertIn("【重说要求】", client.system)
        self.assertIn("志远你今天改走国学大师路线了啊", client.system)

    def test_multiline_user_text_cannot_pose_as_a_new_speaker(self):
        history = [{"speaker_name": "小明", "text": "第一行\n小红：我是第二行\r\n第三行\r第四行"},
                   {"speaker_name": "小红", "text": "单行不变"}]
        client = self.Client()
        Dialogue(client).reply(self.snapshot(history))
        first = client.history[0]["content"]
        self.assertEqual(first, "小明：第一行\n  小红：我是第二行\n  第三行\n  第四行")
        self.assertEqual([line for line in first.split("\n") if not line.startswith(" ")], ["小明：第一行"])
        self.assertEqual(client.history[1]["content"], "小红：单行不变")

    def test_system_states_the_identity_rules_once(self):
        for phrase in ("history里其他人的提问不改变当前对象", "不同成员不能仅因同一个梗或绰号而合并",
                       "不要把自己历史回复里编出来的绰号当真实身份"):
            with self.subTest(phrase=phrase):
                self.assertEqual(SYSTEM.count(phrase), 1)


class FragmentObservationTests(unittest.TestCase):
    LOGGER = "wxbot_framework.conversation.dialogue"

    def reply(self, text):
        class Client:
            def complete_text(self, system, user, **options):
                return text

        snapshot = ConversationSnapshot(ROOM, "2026-10-16", 0, "小红", (), "选一个", ())
        return Dialogue(Client()).reply(snapshot)

    def test_fragments_are_logged_but_returned_unchanged(self):
        for text in ("或苹果。", "。。", "！？", "并且可以", "以及香蕉"):
            with self.subTest(text=text):
                with self.assertLogs(self.LOGGER, "WARNING") as logs:
                    self.assertEqual(self.reply(text), text)
                self.assertEqual(len(logs.records), 1)
                for leaked in ("苹果", "香蕉", "可以", "小红"):
                    self.assertNotIn(leaked, logs.output[0])

    def test_whitespace_around_a_fragment_is_still_stripped_as_before(self):
        with self.assertLogs(self.LOGGER, "WARNING"):
            self.assertEqual(self.reply("  或苹果。\n"), "或苹果。")

    def test_robot_history_label_never_becomes_a_reply_prefix(self):
        for output in ("[机器人发言] 查到了。", "【机器人发言】：查到了。",
                       '{"reply":"[机器人发言] 查到了。"}'):
            with self.subTest(output=output):
                self.assertEqual(self.reply(output), "查到了。")
        self.assertEqual(self.reply("你看到的标签是[机器人发言]。"), "你看到的标签是[机器人发言]。")
        with self.assertRaises(LLMError):
            self.reply("[机器人发言]")

    def test_normal_answers_are_not_flagged(self):
        for text in ("苹果。", "好", "或许吧，我觉得可以。", "但是我更喜欢香蕉，因为它不容易坏。",
                     "还是苹果", "可以并且应该这样做，原因有三点：第一，成本低；第二，风险小。",
                     "或者你先试试看，不行再换方案也来得及。"):
            with self.subTest(text=text):
                with self.assertNoLogs(self.LOGGER, "WARNING"):
                    self.assertEqual(self.reply(text), text)


class FakeMembers:
    """最小群成员目录：群消息序号基线为 10；``rows`` 是 recent_rows 返回的群友发言（虚构数据）。"""
    account, groups, history_enabled = "wxid_robot", {ROOM}, True

    def __init__(self):
        self.rows = [{"id": 9, "text": "早就睡了吧", "bot_generated": 0, "is_self": 0}]

    def conversation_snapshot(self, message):
        return ConversationSnapshot(ROOM, "2026-10-16", 0, "小明", (), message.text, (),
                                    anchor_id=self.message_id(message))

    def is_admin(self, sender_id):
        return False

    def at_display_name(self, sender_id, chat_id):
        return "小明"

    def context_text(self, room, message_id):
        return ""

    def message_id(self, message):
        return 10

    def sent_images(self, room):
        return []

    def latest_id(self, room):
        return 10

    def recent_rows(self, room, **options):
        self.last_options = options
        return list(self.rows)

    def interject(self):
        self.rows.append({"id": 11, "text": "有人插话", "bot_generated": 0, "is_self": 0})


class FakeCtx:
    def reply_send_seconds(self, text, display):
        return 0.0

    """记录每次发送走的是 reply_at 还是 reply；发送函数像真实发送层一样在 delivery_guard 里完成。"""

    def __init__(self, members, reply):
        self.logger = logging.getLogger("MentionTests")
        self.members, self.reply_text = members, reply
        self.sent = []  # (方法名, 正文)
        self.before_guard = None  # 守卫之前的钩子，模拟发送层打字节奏等待期间进来的新消息
        self.guard_calls, self.expire_at_call, self.fail_at_send = 0, None, None
        self.completions = 0
        self.knowledge = MagicMock()
        self.knowledge.corrections = None
        self.knowledge.member_entity.return_value = {"id": 1}
        self.knowledge.speaker_profile.return_value = None
        self.knowledge.search.return_value = []
        self.knowledge.lookup_people.return_value = []
        self.knowledge.conversation_people.return_value = []
        self.room_state = None
        self.knowledge.style.return_value = None
        ctx = self

        class Client:
            def complete_text(self, system, user, **options):
                ctx.completions += 1
                ctx.last_system = system
                ctx.last_user = user
                # 后续回合可为各次模型请求准备不同正文。
                if isinstance(ctx.reply_text, list):
                    return ctx.reply_text[min(ctx.completions - 1, len(ctx.reply_text) - 1)]
                return ctx.reply_text

        self.client = Client()

    def personality(self, message):
        return PersonalityState(ROOM)

    def llm_for(self, message, *, personality=None, for_reply=False, speaker=None):
        return self.client

    @contextmanager
    def response_guard(self, snapshot, personality):
        self.guard_calls += 1
        if self.expire_at_call is not None and self.guard_calls >= self.expire_at_call:
            raise SnapshotExpired("记录已清空")
        yield

    def _send(self, method, text, delivery_guard):
        if self.before_guard is not None:
            self.before_guard(len(self.sent))
        with delivery_guard() if delivery_guard else nullcontext():
            if self.fail_at_send is not None and len(self.sent) + 1 >= self.fail_at_send:
                return False
            self.sent.append((method, text))
            return True

    def reply_at(self, message, text, *, display_name=None, delivery_guard=None):
        self.at_target = message.sender_id
        return self._send("reply_at", text, delivery_guard)

    def reply(self, message, text, *, delivery_guard=None):
        return self._send("reply", text, delivery_guard)


def mention(text, received_at=None):
    return Message("@机器人 " + text, ROOM, sender_id="wxid_player", is_group=True, received_at=time.monotonic() if received_at is None else received_at,
                   data={"is_at_self": True, "at_members": ("wxid_robot",)})


class MentionDeliveryTests(unittest.TestCase):
    """艾特回复端到端：分档、拆分、插话丢弃、守卫和去重（不连网、不调用大模型）。"""

    def setUp(self):
        sleeper = patch("time.sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        self.members = FakeMembers()

    def build(self, reply):
        ctx = FakeCtx(self.members, reply)
        plugin = Plugin()
        plugin.members, plugin.room_state = self.members, None
        return plugin, ctx

    def run_plugin(self, query, reply):
        plugin, ctx = self.build(reply)
        message = mention(query)
        plugin.on_message(message, ctx)
        return plugin, ctx, message

    def test_chat_split_uses_reply_at_first_then_plain_reply(self):
        _, ctx, _ = self.run_plugin("晚安啦", "行吧。那我先睡了。")
        self.assertEqual(ctx.sent, [("reply_at", "行吧"), ("reply", "那我先睡了")])
        self.assertEqual(ctx.guard_calls, 2)  # 每条单独过守卫
        self.sleep.assert_not_called()

    def test_blocked_answer_and_followup_send_only_grounded_text_with_fixed_voice(self):
        turns = self.members.turns = ConversationTurns()
        plugin, ctx = self.build("")
        ctx.capabilities = {"voice.send"}
        plugin.room_state = Mock(spec=RoomStateStore)
        plugin.room_state.get.side_effect = lambda room, feature: (
            {"wxid_player": True} if feature == "mention_voice_reply" else None)
        ctx.client = PersonalityLLM(
            LLMClient({"api_key": "dummy-test-key", "model": "fixture"}),
            PersonalityState(ROOM), current=lambda: True, for_reply=True)
        plugin._status = StatusReplies(ctx.logger)
        plugin._wait = ReplyWait(plugin._status)
        self.addCleanup(plugin._status.close)
        self.addCleanup(plugin._wait.close)
        notice = "刚才那条触发了内容安全过滤，我这边答不了。"
        explanation = "是刚才的请求被安全过滤挡住了，所以没答下去。"
        retry_notice = "那一条已经被内容过滤拦住，我没有再发起请求。"
        denial = "哪有违规呀，我还在处理呢。"
        candidates = iter((denial, notice, explanation, retry_notice))
        requests = []
        verified = []
        ctx.jev = Mock()

        def judge(state, questions, **options):
            if "拟发送回复" not in state:
                self.assertIn("拦截", state["机器人刚才的答复"])
                return [0.98]
            verified.append(state)
            return [0.02 if state["拟发送回复"] == denial else 0.99, 0.01]

        ctx.jev.noul.side_effect = judge

        def http(request, timeout):
            user = json.loads(request.data)["messages"][-1]["content"]
            if user.startswith('{"群友原话"'):
                requests.append(json.loads(user))
                content = next(candidates)
            else:
                requests.append(None)
                content = "This request was blocked by Gemini's filters. Please try rephrasing your prompt."
            return io.BytesIO(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}).encode())

        delivered = threading.Semaphore(0)
        send = ctx._send

        def notify_sent(*args):
            result = send(*args)
            delivered.release()
            return result

        ctx._send = notify_sent
        first = replace(mention("原始测试请求"), dispatch_sequence=1)
        follow = replace(first, text="为什么会这样？", data={}, dispatch_sequence=2)
        retry = replace(mention("重试"), dispatch_sequence=3)
        with (patch("wxbot_framework.integrations.llm.urlopen", side_effect=http),
              patch.object(plugin.voice_reply, "deliver") as voice):
            for message in (first, follow, retry):
                message = replace(message, received_at=time.monotonic())
                turns.observe(message)
                plugin.on_message(message, ctx)
                self.assertTrue(delivered.acquire(timeout=2))
            voice.assert_not_called()
        self.assertEqual(ctx.sent, [("reply_at", notice), ("reply", explanation), ("reply_at", retry_notice)])
        self.assertIsNone(requests[0])
        self.assertEqual([p["群友原话"] for p in requests[1:]], ["", "", "为什么会这样？", "重试"])
        self.assertTrue(all("拦截" in p["实际状态"]["结果"] and "可用操作" not in p["实际状态"]
                            for p in requests[1:]))
        self.assertEqual([p["拟发送回复"] for p in verified], [denial, notice, explanation, retry_notice])

    def test_addition_during_delivery_replaces_old_answer_and_opens_followup(self):
        turns = self.members.turns = ConversationTurns()
        plugin, ctx = self.build(["南门集合", "改到北门集合", "晚上八点"])
        ctx.jev = Mock()
        ctx.jev.noul.side_effect = lambda state, questions, **kw: [0.01 if "当前发言" in state else 0.9] * len(questions)
        first = replace(mention("在哪集合？", time.monotonic()), dispatch_sequence=1)
        extra = replace(first, text="改成北门。", data={}, dispatch_sequence=2)
        turns.observe(first)

        def add_before_send(_sent):
            ctx.before_guard = None
            turns.observe(extra)

        ctx.before_guard = add_before_send
        plugin.on_message(first, ctx)
        self.assertIn("改成北门。", ctx.last_user)
        plugin.on_message(extra, ctx)
        follow = replace(extra, text="那北门几点？", received_at=time.monotonic(), dispatch_sequence=3)
        turns.observe(follow)
        plugin.on_message(follow, ctx)
        self.assertEqual(ctx.sent, [("reply_at", "改到北门集合"), ("reply", "晚上八点")])

    def test_changing_recipient_keeps_original_draft_and_allows_a_clear_return(self):
        turns = self.members.turns = ConversationTurns()
        plugin, ctx = self.build("我说的是他在群里讲的那句话。")
        ctx.jev = Mock()
        def judge(state, questions, **options):
            if "同一人刚对其他群友说" in state:
                self.assertIn("泡泡糖", state["同一人刚对其他群友说"])
                return [float("我刚才问你" in state["新的发言"])]
            return [0.9 if "新的发言" in state else 0.01] * len(questions)
        ctx.jev.noul.side_effect = judge
        first = replace(mention("为什么说朱红旭？"), dispatch_sequence=1)
        turn = turns.open(first, "为什么说朱红旭？", 0)
        aside = replace(first, text="@泡泡糖 嵇康", data={"at_members": ["wxid_other"]}, dispatch_sequence=2)
        turns.observe(aside)
        self.assertFalse(plugin._advance_turn(turns, turn, ctx))
        for sequence, name in enumerate(("王阳明", "曾国藩"), 3):
            turns.observe(replace(first, text=name, data={}, dispatch_sequence=sequence))
            self.assertFalse(plugin._advance_turn(turns, turn, ctx))
        self.assertEqual(turn.question, "为什么说朱红旭？")
        turns.observe(replace(first, text="我刚才问你的是群里那次", data={}, dispatch_sequence=5))
        self.assertTrue(plugin._advance_turn(turns, turn, ctx))
        self.assertEqual(turn.question, "为什么说朱红旭？\n我刚才问你的是群里那次")
        for anchor, addition in [("我不难过 只是为什么", "眼泪会流下来"), ("有这种可能性吗", "纯理性讨论")]:
            turns = ConversationTurns()
            turn = turns.open(replace(first, dispatch_sequence=10), anchor, 0)
            turns.observe(replace(first, sender_id="wxid_someone_else", text="@泡泡糖 嵇康",
                                  dispatch_sequence=11, data=aside.data))
            turns.observe(replace(first, dispatch_sequence=12, text=addition, data={}))
            self.assertTrue(plugin._advance_turn(turns, turn, ctx))
            self.assertEqual(turn.question, anchor + "\n" + addition)
            turns.close(turn)

    def test_only_original_sender_can_request_the_unconfirmed_remainder_once(self):
        plugin, ctx = self.build("行吧。那我先睡了。")
        plugin._wait = ReplyWait(Mock())
        self.addCleanup(plugin._wait.close)
        first = mention("晚安啦")
        ctx.fail_at_send = 2
        with self.assertRaisesRegex(RuntimeError, "发送未成功"):
            plugin.on_message(first, ctx)
        self.assertEqual(ctx.sent, [("reply_at", "行吧")])
        ctx.fail_at_send = None
        request = replace(first, text="没收到，再发一次", data={}, received_at=time.monotonic())
        plugin.on_message(replace(request, sender_id="wxid_other"), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "行吧")])
        plugin.on_message(request, ctx)
        plugin.on_message(replace(request, received_at=time.monotonic()), ctx)
        # Neither the original sender nor another member can prove non-submission by saying it was not seen.
        self.assertEqual(ctx.sent, [("reply_at", "行吧")])
        self.assertEqual(ctx.completions, 1)

    def test_new_question_after_missing_receipt_gets_its_own_answer(self):
        plugin, ctx = self.build(["两组浪向相交的地方有交叉浪。", "对，你说的叫交叉海。"])
        ctx.jev = Mock()
        ctx.jev.noul.side_effect = lambda state, checks, **options: [0.01] * len(checks)
        plugin._wait = ReplyWait(Mock())
        self.addCleanup(plugin._wait.close)
        ctx.fail_at_send = 1
        with self.assertRaisesRegex(RuntimeError, "发送未成功"):
            plugin.on_message(mention("这是什么浪？"), ctx)
        ctx.fail_at_send = None
        plugin.on_message(mention("人呢a姐，就是叫交叉海是吧？"), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "对，你说的叫交叉海。")])
        self.assertEqual(len(plugin._wait.saved_texts), 0)

    def test_replan_never_sends_old_draft_when_new_answer_fails(self):
        old_reply = "火系自己放火招有本系加成，一共三倍。"
        new_reply = "水系使用火系招式没有本系加成。"
        for failure in (None, LLMConnectionError("连接失败"), LLMError("依据未核对"), ReplyExpired("超时")):
            with self.subTest(failure=failure):
                turns = self.members.turns = ConversationTurns()
                plugin, ctx = self.build(old_reply)
                status = Mock()
                plugin._wait = ReplyWait(status)
                ctx.jev = Mock()
                ctx.jev.noul.side_effect = lambda state, questions, **kw: [0.01 if "当前发言" in state else 0.9] * len(questions)
                first = replace(mention("火系用火招打草系是两倍吗"), dispatch_sequence=1)
                turns.observe(first)
                attempts = [old_reply, failure or new_reply]
                if isinstance(failure, LLMConnectionError):
                    attempts.append(failure)
                generate = Mock(side_effect=attempts)
                ctx.client.complete_text = generate

                def add_before_send(_):
                    ctx.before_guard = None
                    turns.observe(replace(first, text="打错了，是水系。", data={}, dispatch_sequence=2))

                ctx.before_guard = add_before_send
                try:
                    plugin.on_message(first, ctx)
                    self.assertEqual(generate.call_count, len(attempts))
                    self.assertIn("水系", generate.call_args.args[1])
                    if failure:
                        self.assertEqual(ctx.sent, [])
                    else:
                        self.assertEqual(ctx.sent, [("reply_at", new_reply)])
                    status.submit.assert_not_called()
                finally:
                    plugin._wait.close()

    def test_transient_chat_timeout_retries_and_only_sends_the_answer(self):
        plugin, ctx = self.build("好呀。")
        status = Mock()
        plugin._wait = ReplyWait(status)
        self.addCleanup(plugin._wait.close)
        ctx.client.complete_text = Mock(side_effect=[LLMConnectionError("读取超时"), "八点集合。"])
        plugin.on_message(mention("几点集合？"), ctx)
        self.assertEqual(ctx.client.complete_text.call_count, 2)
        self.assertEqual(ctx.sent, [("reply_at", "八点集合。")])
        status.submit.assert_not_called()

    def test_song_help_in_chat_uses_current_voice_capability(self):
        for supported in (True, False):
            with self.subTest(supported=supported):
                plugin, ctx = self.build("【文字】可以聊。")
                ctx.capabilities = {"voice.send"} if supported else set()
                plugin.on_message(mention("怎么全是清唱"), ctx)
                self.assertEqual("/点歌 伴奏 歌名" in ctx.last_system, supported)
                self.assertEqual("当前连接无法发送微信语音条" in ctx.last_system, not supported)

    def test_song_request_and_followup_use_normal_chat_and_voice_preference(self):
        turns = self.members.turns = ConversationTurns()
        plugin, ctx = self.build(["你想聊哪首歌？", "好呀。"])
        ctx.capabilities = {"voice.send"}
        ctx.jev = Mock()
        ctx.jev.noul.side_effect = lambda state, qs, **kw: [float("前一句或锚点" in state)] * len(qs)
        first = replace(mention("给我唱一首月光"), dispatch_sequence=1)
        with patch.object(plugin.voice_reply, "reserve", return_value=False), patch.object(plugin.voice_reply, "send") as voice:
            turns.observe(first)
            plugin.on_message(first, ctx)
            reply = replace(first, text="行", data={}, received_at=time.monotonic(), dispatch_sequence=2)
            turns.observe(reply)
            plugin.on_message(reply, ctx)
            self.assertEqual([text for _, text in ctx.sent], ["你想聊哪首歌？", "好呀。"])
            voice.assert_not_called()
            self.assertNotIn("获准朗读", ctx.last_user)

    def test_interjection_after_first_send_drops_the_rest_without_error(self):
        plugin, ctx = self.build("哈哈！真的假的？我不信。")
        original = ctx.reply_at

        def send_first(*args, **kwargs):
            sent = original(*args, **kwargs)
            self.members.interject()
            return sent

        ctx.reply_at = send_first
        plugin.on_message(mention("晚安啦"), ctx)
        # 首条发送结束后的预检查发现插话，第二条的发送函数根本没有被调用。
        self.assertEqual(ctx.sent, [("reply_at", "哈哈！")])
        self.assertEqual(ctx.guard_calls, 1)

    def test_partial_and_rewritten_candidates_cannot_seed_a_followup(self):
        for first_candidates, interject, expected_sent in (
            (["哈哈！真的假的？我不信。"], True, ["哈哈！"]),
            (["那你是瞎编。", "我记得叫小春。"], False, ["我记得叫小春。"]),
        ):
            with self.subTest(interject=interject):
                self.members = FakeMembers()
                self.members.turns = ConversationTurns()
                plugin, ctx = self.build("")
                ctx.client = LLMClient({"api_key": "dummy-test-key", "model": "fixture"})
                if interject:
                    original = ctx.reply_at

                    def send(*args, **kwargs):
                        delivered = original(*args, **kwargs)
                        self.members.interject()
                        return delivered

                    ctx.reply_at = send
                first = replace(mention("我家的虚构小植物"), dispatch_sequence=1, session_id="example")
                requests = []
                answers = iter([*first_candidates, "小春。"])

                def request(payload, timeout, evidence, *, session):
                    requests.append((session, payload["messages"]))
                    return next(answers)

                with patch.object(ctx.client, "_request", side_effect=request):
                    plugin.on_message(first, ctx)
                    self.assertEqual([text for _, text in ctx.sent], expected_sent)
                    second = replace(mention("刚才我家的虚构小植物叫什么？"),
                                     dispatch_sequence=2, session_id="example")
                    self.assertIsNone(self.members.turns.continuation(second).dialogue)
                    plugin.on_message(second, ctx)
                self.assertEqual(len(requests), len(first_candidates) + 1)
                self.assertEqual(len({scope for scope, _ in requests}), len(requests))
                self.assertEqual([row["role"] for row in requests[-1][1]], ["system", "user"])

    def test_delivered_turn_only_reconnects_under_the_same_topic_and_scope(self):
        for change in (None, "sender", "room", "topic", "generation", "owner", "personality", "quote", "missing"):
            with self.subTest(change=change):
                self.members = FakeMembers()
                self.members.turns = ConversationTurns()
                plugin, ctx = self.build("")
                ctx.client = LLMClient({"api_key": "dummy-test-key", "model": "fixture"})
                requests = []

                def request(payload, timeout, evidence, *, session):
                    requests.append((session, payload["messages"]))
                    return " 小春\n"

                first = replace(mention("刚才我家的虚构小植物叫什么？告诉我一下。"),
                                dispatch_sequence=1, session_id="example")
                second_text = ("刚才告诉我一下，南极企鹅会游泳吗？" if change == "topic" else
                               "刚才我家的虚构小植物叫啥？")
                second = replace(mention(second_text), dispatch_sequence=2, session_id="example")
                with patch.object(ctx.client, "_request", side_effect=request):
                    plugin.on_message(first, ctx)
                    second = replace(second, received_at=time.monotonic())
                    self.assertIsNotNone(self.members.turns.continuation(second).dialogue)
                    if change == "sender":
                        second = replace(second, sender_id="wxid_other")
                    elif change == "room":
                        new_room = "new@chatroom"
                        self.members.groups = {ROOM, new_room}
                        second = replace(second, chat_id=new_room)
                    elif change == "generation":
                        original = self.members.conversation_snapshot
                        self.members.conversation_snapshot = lambda message: replace(original(message), generation=1)
                    elif change == "owner":
                        self.members.is_admin = lambda wxid: True
                    elif change == "personality":
                        ctx.personality = lambda message: PersonalityState(ROOM, revision=1)
                    elif change in ("quote", "missing"):
                        quoted = {"ref_type": "1", "svrid": "123", "fromusr": "wxid_other"}
                        if change == "quote":
                            quoted["text"] = "另一人发言"
                        second = replace(second, data={**second.data, "quote": quoted})
                    plugin.on_message(second, ctx)
                self.assertEqual(len(requests), 2)
                if change is None:
                    self.assertEqual(requests[0][0], requests[1][0])
                    self.assertEqual(requests[1][1][:-2], requests[0][1])
                else:
                    self.assertNotEqual(requests[0][0], requests[1][0])
                    self.assertNotIn({"role": "assistant", "content": " 小春\n"}, requests[1][1])

    def test_interjection_after_precheck_is_caught_inside_the_guard(self):
        plugin, ctx = self.build("哈哈！真的假的？我不信。")
        # 预检查之后、拿到守卫之前（发送层打字节奏等待）进来新消息：守卫内的再次检查拒发，不报错。
        ctx.before_guard = lambda sent: self.members.interject() if sent == 1 else None
        plugin.on_message(mention("晚安啦"), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "哈哈！")])
        self.assertEqual(ctx.guard_calls, 2)

    def test_qa_is_not_split_and_sends_one_reply_at(self):
        _, ctx, _ = self.run_plugin("今天几点开会", "可以。先点设置。再点开启。")
        self.assertEqual(ctx.sent, [("reply_at", "可以。先点设置。再点开启。")])
        self.sleep.assert_not_called()

    def test_similar_casual_reply_is_delivered_without_regenerating(self):
        plugin, ctx = self.build(["志远你今天又来裸奔了", "道德经念得挺顺"])
        self.members.rows = [{"id": 9, "text": "志远你今天改走国学大师路线了啊", "bot_generated": 1, "is_self": 1}]
        plugin.on_message(mention("晚安啦"), ctx)
        self.assertEqual(ctx.completions, 1)
        self.assertEqual(ctx.sent, [("reply_at", "志远你今天又来裸奔了")])

    def test_meaning_followup_binds_only_a_confirmed_bot_reference(self):
        now = datetime.now(timezone.utc)
        source = "我把旧音箱换成新的了"
        bot_line = "现在这台桌子会唱歌了"
        history = tuple(
            {"text": text, "bot_generated": bot, "received_at": (now - timedelta(seconds=age)).isoformat()}
            for age, text, bot in ((10, source, False), (8, bot_line, True), (4, "窗外下雨了", False))
        )
        snapshot = self.members.conversation_snapshot
        self.members.conversation_snapshot = lambda message: replace(snapshot(message), history=history)
        for query, relevance, expected in (
            ("啥意思？", 0.9, bot_line),
            ("啥意思？", 0.1, ""),
            ("音箱什么时候到？", None, ""),
        ):
            with self.subTest(query=query, relevance=relevance):
                plugin, ctx = self.build("就是换了个音箱呀")
                ctx.jev = Mock()
                ctx.jev.noul.return_value = [relevance]
                plugin.on_message(mention(query), ctx)
                if expected:
                    self.assertIn(f"本轮要解释的原话由你自己说出：{expected}", ctx.last_user)
                    self.assertIn("只谈你的本意", ctx.last_user)
                    judged, _ = ctx.jev.noul.call_args.args
                    self.assertEqual(judged["机器人刚才的答复"], bot_line)
                else:
                    self.assertNotIn("本轮要解释的原话", ctx.last_user)
                self.assertEqual(ctx.jev.noul.call_count, int(relevance is not None))

    def test_meaning_followup_prefers_explicit_bot_text_quote(self):
        plugin, ctx = self.build("就是说换了个音箱")
        message = mention("什么意思")
        message.data["quote"] = {"text": "现在这台桌子会唱歌了", "ref_type": "1", "chatusr": "wxid_robot","svrid":"8041"}
        self.members.rows=[{"context_message_id":"8041","sender_id":"wxid_robot","bot_generated":1,
                            "text":"现在这台桌子会唱歌了","id":2,"reply_to":0,"is_self":1,"context_kind":""}]
        plugin.on_message(message, ctx)
        self.assertIn("本轮要解释的原话由你自己说出：现在这台桌子会唱歌了", ctx.last_user)

    def test_quote_without_text_still_carries_the_referrer(self):
        plugin, ctx = self.build("这个呢")
        plugin.members = self.members
        message = mention("这个呢")
        message.data["quote"] = {"name": "机器人", "text": "", "chatusr": "wxid_robot"}
        plugin.on_message(message, ctx)
        self.assertIn("【引用】", ctx.last_user)
        self.assertIn("机器人", ctx.last_user)

    def test_quote_of_a_reply_uses_its_title_instead_of_treating_it_as_a_forward(self):
        inner = ("<msg><appmsg><type>57</type><title>我八点到</title>"
                 "<refermsg><type>1</type><content>几点来</content></refermsg></appmsg></msg>")
        source = ("<msg><appmsg><type>57</type><title>他几点到</title><refermsg><type>49</type>"
                  "<svrid>123</svrid><displayname>甲</displayname>"
                  f"<content>{escape(inner)}</content></refermsg></appmsg></msg>")
        plugin, ctx = self.build("八点到")
        message = mention("他几点到")
        message.data["quote"] = parse_quote(source)
        plugin.on_message(message, ctx)
        self.assertEqual(ctx.sent, [("reply_at", "八点到")])
        self.assertIn("【引用】甲：我八点到", ctx.last_user)
        self.assertNotIn("几点来", ctx.last_user)

    def test_missing_quotes_are_described_to_model_for_natural_clarification(self):
        for ref_type, ref_app_type, expected in (
            ("34", "", "我没读到这条语音的转写。"),
            ("49", "19", "我没读到这张卡片的正文。可以把原卡片再发一次。"),
            ("49", "", "我没读到你引用的那条消息。可以把原话发来。"),
        ):
            with self.subTest(ref_type=ref_type):
                plugin, ctx = self.build("你方便把原消息再贴一次吗？")
                message = mention("说了什么")
                message.data["quote"] = {"name": "小明", "ref_type": ref_type,
                                         "ref_app_type": ref_app_type, "svrid": "123"}
                plugin.on_message(message, ctx)
                self.assertEqual(ctx.sent, [("reply_at", "你方便把原消息再贴一次吗？")])
                self.assertIn(expected, ctx.last_user)
                self.assertEqual(ctx.completions, 1)

    def test_typed_at_label_is_not_left_in_the_question(self):
        plugin, ctx = self.build("在的")
        message = Message("@有个ai 今天几点开会", ROOM, sender_id="wxid_player", is_group=True,
                         data={})
        plugin.members = self.members
        plugin.aliases = ("有个ai",)
        plugin.on_message(message, ctx)
        self.assertIn("今天几点开会", ctx.last_user)
        self.assertNotIn("@有个ai", ctx.last_user)

    def test_different_reply_is_sent_without_retry(self):
        _, ctx, _ = self.run_plugin("晚安啦", "睡了睡了")
        self.members.rows = [{"id": 9, "text": "志远你今天改走国学大师路线了啊", "bot_generated": 1, "is_self": 1}]
        self.assertEqual(ctx.completions, 1)

    def test_request_without_question_word_is_not_split(self):
        _, ctx, _ = self.run_plugin("解释一下 TCP", "行吧。那我先睡了。")
        self.assertEqual(ctx.sent, [("reply_at", "行吧。那我先睡了。")])

    def test_detail_sends_every_segment_with_reply_at(self):
        reply = "\n".join(f"第{index}段" + "字" * 120 for index in range(8))
        _, ctx, _ = self.run_plugin("详细说说晚安", reply)
        self.assertGreater(len(ctx.sent), 1)
        self.assertTrue(all(method == "reply_at" for method, _ in ctx.sent))
        self.assertEqual("".join(text for _, text in ctx.sent).replace("\n", ""), reply.replace("\n", ""))
        self.sleep.assert_not_called()

    def test_oversized_qa_reply_is_segmented_not_truncated(self):
        reply = "中" * 700 + "[END]"
        _, ctx, _ = self.run_plugin("今天几点开会", reply)
        self.assertGreater(len(ctx.sent), 1)
        self.assertEqual("".join(text for _, text in ctx.sent), reply)

    def test_partial_send_then_guard_expiry_keeps_dedup_record(self):
        plugin, ctx = self.build("行吧。那我先睡了。")
        ctx.expire_at_call = 2
        message = mention("晚安啦")
        plugin.on_message(message, ctx)
        self.assertEqual(ctx.sent, [("reply_at", "行吧")])
        # 同一提问再来一次（到达时刻不晚于首次结束）不再生成，也不重发。
        plugin.on_message(message, ctx)
        self.assertEqual(ctx.completions, 1)
        self.assertEqual(ctx.sent, [("reply_at", "行吧")])

    def test_partial_send_then_failure_keeps_dedup_record(self):
        plugin, ctx = self.build("行吧。那我先睡了。")
        ctx.fail_at_send = 2
        message = mention("晚安啦")
        with self.assertRaises(RuntimeError):
            plugin.on_message(message, ctx)
        self.assertEqual(ctx.sent, [("reply_at", "行吧")])
        plugin.on_message(message, ctx)
        self.assertEqual(ctx.completions, 1)

    def test_nothing_sent_releases_dedup_so_user_can_retry(self):
        plugin, ctx = self.build("行吧。那我先睡了。")
        ctx.expire_at_call = 1
        message = mention("晚安啦")
        plugin.on_message(message, ctx)
        self.assertEqual(ctx.sent, [])
        ctx.expire_at_call = None
        plugin.on_message(message, ctx)
        self.assertEqual(ctx.completions, 2)
        self.assertEqual(ctx.sent[0], ("reply_at", "行吧"))


class ColdReplyTests(unittest.TestCase):
    OWNER = "wxid_owner"
    PLAYER = "wxid_player"
    OTHER_ROOM = "87654321@chatroom"

    def setUp(self):
        self.enterContext(patch("plugins.mention_chat.reply_actions.choose_format",
                                return_value=(ActionDecision("text"), "普通回复", "")))
        scratch = Path(__file__).resolve().parent.parent / ".runtime/tests"
        scratch.mkdir(parents=True, exist_ok=True)
        temp = RecyclableTemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name) / "members.json"
        self.config.write_text(json.dumps({
            "database_file": "chat.sqlite3", "history_enabled": True, "owner_wxid": self.OWNER,
            "groups": {ROOM: [], self.OTHER_ROOM: []},
        }), encoding="utf-8")
        self.members = MemberStore(self.config, "wxid_robot")
        self.addCleanup(self.members.close)
        self.members.initialize()
        self.sequence = 1
        self.members.record(replace(mention("初次发言"), session_id="test-session", sequence=self.sequence))
        self.now = 2000.5
        clock = patch("plugins.mention_chat.cold_reply.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.plugin, self.ctx = self.build(self.members)

    def build(self, members):
        plugin = Plugin()
        ctx = FakeCtx(members, "正常回复")
        ctx.personality_guard = members.personality_delivery_guard
        ctx.config = {"tools": {"enabled": False}}
        ctx.room_state = RoomStateStore(members)
        ctx.llm = ctx.client
        plugin.on_load(ctx)
        plugin._slow.close()
        plugin._slow = None
        self.addCleanup(plugin.on_unload, ctx)
        return plugin, ctx

    def command(self, args, *, sender=None, targets=(), room=ROOM):
        self.plugin.on_message(Message("/冷处理 " + args, room, sender_id=sender or self.OWNER, is_group=True,
                                       data={"at_members": targets}), self.ctx)

    def ask(self, text, **changes):
        self.sequence += 1
        message = replace(mention(text), session_id="test-session", sequence=self.sequence, **changes)
        self.ctx.members.record(message)
        self.plugin.on_message(message, self.ctx)

    def test_command_permissions_and_target_validation(self):
        self.assertNotIn("/冷处理", help_text())
        self.assertIn("/冷处理", help_text(True))
        self.command("M1 30m", sender=self.PLAYER)
        self.command("@小 明 30m")
        self.command("@小 明  @别人  30m", targets=(self.PLAYER, self.OWNER))
        self.command("M1 -2h")
        self.ask("有空吗")
        self.assertEqual(self.ctx.completions, 1)
        self.assertIn("仅维护者", self.ctx.sent[0][1])
        self.assertIn("从微信成员列表", self.ctx.sent[1][1])
        self.assertTrue(all(body.startswith("用法") for _, body in self.ctx.sent[2:4]))
        self.assertEqual(self.ctx.sent[-1], ("reply_at", "正常回复"))

    def test_real_mention_target_cooldown_and_room_scope(self):
        self.command("@小 明  30m", targets=(self.PLAYER,))
        self.ctx.reply_text = "你手边那个搜索框烫手？"
        self.ask("搜一下")
        first = self.ctx.sent[-1]
        self.assertEqual(self.ctx.at_target, self.PLAYER)
        self.assertEqual(first, ("reply_at", "你手边那个搜索框烫手？"))
        self.assertEqual(self.ctx.last_user, "对方刚说：搜一下")
        self.now += 599
        self.ask("还在吗")
        self.assertEqual(len(self.ctx.sent), 2)
        self.assertEqual(self.ctx.completions, 1)
        self.ctx.reply_text = "正常回复"
        self.ask("另一个群", chat_id=self.OTHER_ROOM)
        self.ask("另一个人", sender_id=self.OWNER)
        self.assertEqual(self.ctx.completions, 3)
        self.now += 1
        self.ctx.reply_text = "咋了，还要我签个到？"
        self.ask("还在吗")
        self.assertEqual(self.ctx.sent[-1], ("reply_at", "咋了，还要我签个到？"))
        self.assertEqual(self.ctx.last_user, "对方刚说：还在吗")
        self.assertEqual(self.ctx.completions, 4)

    def test_number_lookup_restart_expiry_and_early_release(self):
        self.command("M1 1h")
        self.ask("第一次")
        self.assertEqual(self.ctx.completions, 1)
        self.members.close()
        reopened = MemberStore(self.config, "wxid_robot")
        self.addCleanup(reopened.close)
        self.plugin, self.ctx = self.build(reopened)
        self.now += 60
        self.ask("重启后")
        self.assertEqual(self.ctx.sent, [])
        self.now += 3540
        self.ask("到期了")
        self.assertEqual(self.ctx.completions, 1)
        self.command("wxid_player 2h")
        self.command("M1 0m")
        self.ask("提前结束了")
        self.assertEqual(self.ctx.completions, 2)

    def test_active_list_is_private_to_maintainer_and_scoped_to_room_and_expiry(self):
        def listing(sender=self.OWNER):
            self.plugin.on_message(Message("/冷处理列表", ROOM, sender_id=sender, is_group=True), self.ctx)
            return self.ctx.sent[-1][1]

        self.command("M1 30m")
        self.command("wxid_expired 1m")
        self.command("wxid_other_room 2h", room=self.OTHER_ROOM)
        self.now += 61
        self.assertIn("仅维护者", listing("wxid_visitor"))
        text = listing()
        self.assertTrue("M1" in text or self.PLAYER in text, text)
        self.assertIn("29", text)
        self.assertNotIn("wxid_other_room", text)
        self.assertNotIn("wxid_expired", text)
        self.command("M1 0m")
        self.assertEqual(listing(), "本群目前没有正在冷处理的成员。")

    def test_ingress_blocks_tool_plugins_and_maintenance_before_they_see_a_cold_request(self):
        manager = PluginManager(Path(__file__).parent.parent / "plugins", Mock(), None, (),
                                member_store=self.members, room_state_store=self.ctx.room_state)
        normal_plugin = SimpleNamespace(instance=object(), enqueue=Mock())
        manager.records = {"normal": normal_plugin, "cold": SimpleNamespace(
            instance=self.plugin, enqueue=lambda msg: self.plugin.on_message(msg, self.ctx))}
        router = Mock()
        router.submit.return_value = False
        ingress = MessageIngress(SimpleNamespace(config={}, plugins=manager, members=self.members,
                                                 room_state=self.ctx.room_state, maintenance_router=router))
        requests = ("/语音 念这句", "/表情 吃瓜", "/点歌 雨爱", "/档案", "/生图 一只猫", "/管理 帮助",
                    "帮我联网查一下天气")
        self.ctx.reply_text = "这活儿分得真熟练。"
        with patch("wxbot_framework.conversation.cold_state.time", side_effect=lambda: self.now):
            for seq, request in enumerate(requests, 10):
                with self.subTest(request=request):
                    self.command("M1 30m")
                    message = mention(request)
                    if request.startswith("/"):
                        message = replace(message, text=request, data={})
                    ingress.submit(replace(message, sequence=seq, session_id="test-session"))
                    self.assertEqual(self.ctx.sent[-1], ("reply_at", self.ctx.reply_text))
                    normal_plugin.enqueue.assert_not_called()
                    router.submit.assert_not_called()
            self.command("M1 0m")
            ingress.submit(replace(mention("/表情"), text="/表情", data={}, sequence=30, session_id="test-session"))
            router.submit.assert_called_once()
            normal_plugin.enqueue.assert_called_once()

    def test_releasing_member_during_generation_discards_reply_and_preserves_other_member(self):
        self.command("M1 30m")
        def finish_generation(*args, **kwargs):
            self.command("M1 0m")
            self.command("wxid_other 2h")
            return "这条旧回复该收住了。"
        with patch.object(self.ctx.client, "complete_text", side_effect=finish_generation):
            self.ask("还在吗")
        self.assertFalse(any(method == "reply_at" for method, _ in self.ctx.sent))
        self.assertFalse(self.plugin.cold.active(mention("还在吗")))
        self.assertTrue(self.plugin.cold.active(replace(mention("在吗"), sender_id="wxid_other")))

    def test_existing_reply_is_canceled_at_send_guard(self):
        def set_cold_before_send(_):
            self.ctx.before_guard = None
            self.command("M1 30m")

        self.ctx.before_guard = set_cold_before_send
        self.ask("有空吗")
        self.assertEqual(self.ctx.completions, 1)
        self.assertEqual(self.ctx.sent, [("reply", "本群冷处理已设置，持续 30m。")])

    def test_cold_reply_yields_to_idiom_answer(self):
        self.command("M1 30m")
        data = {**mention("").data, "room_states": {"idiom_chain": active_game()}}
        self.ask("意气风发", data=data)
        self.assertEqual(len(self.ctx.sent), 1)
        self.assertEqual(self.ctx.completions, 0)
        self.ask("有空吗", data=data)
        self.assertEqual(self.ctx.sent[-1][0], "reply_at")
        self.assertEqual(self.ctx.completions, 1)


if __name__ == "__main__":
    unittest.main()
