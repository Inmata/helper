"""使用真实分派入口核对首个插件处理前房间状态的可见性。"""
import copy
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from wxbot_framework.sdk import Message


class DispatchSnapshotProperties(unittest.TestCase):
    def test_queue_consumers_share_the_snapshot_and_still_run_on_read_error(self):
        import test_framework as fixtures

        cases = (("123@chatroom", "一心一意", "发扬光大"), ("456@chatroom", "画龙点睛", "大快人心"))
        for room, before, after in cases:
            for unreadable in (False, True):
                with self.subTest(room=room, unreadable=unreadable):
                    fixture = fixtures.FrameworkTests()
                    fixture.setUp()
                    try:
                        state = {"idiom_chain": {"current": before}}

                        def snapshot(requested_room):
                            self.assertEqual(requested_room, room)
                            if unreadable:
                                raise RuntimeError("无法读取房间状态")
                            return copy.deepcopy(state)

                        first, second = Mock(), Mock()
                        first.enqueue.side_effect = lambda message: state["idiom_chain"].update(current=after)
                        fixture.manager.room_state_store = Mock(snapshot=Mock(side_effect=snapshot))
                        fixture.manager.records = {"first": first, "second": second}
                        message = Message("大家继续聊", room, is_group=True)
                        fixture.manager.dispatch(message)
                        first.enqueue.assert_called_once()
                        second.enqueue.assert_called_once()
                        delivered = second.enqueue.call_args.args[0].data.get("room_states", {})
                        expected = {} if unreadable else {"idiom_chain": {"current": before}}
                        self.assertEqual(delivered, expected)
                        self.assertNotIn("room_states", message.data)
                    finally:
                        fixture.manager.records = {}
                        fixture.tearDown()

    def test_ordinary_chat_replies_but_captured_idiom_answer_is_left_to_the_game(self):
        import test_personality as personality

        cases = (("一心一意", "意气风发", "大家好呀", "发扬光大"),
                 ("大快人心", "心口如一", "晚上吃啥", "一马当先"))
        for current, answer, ordinary, later in cases:
            with self.subTest(current=current, answer=answer):
                fixture = personality.FixedPersonalityTests()
                fixture.setUp()
                try:
                    provider = Mock(return_value="听着呢")
                    plugin = fixture.setup_chat(provider)

                    def state(word):
                        return {"current": word, "used": [word], "idle_seconds": 1800,
                                "updated_at": datetime.now(timezone.utc).isoformat()}

                    plugin.room_state = Mock()
                    plugin.room_state.get.return_value = state(later)
                    for sequence, text in enumerate((answer, ordinary), 1):
                        message = fixture.chat(text, sequence=sequence)
                        message.data["room_states"] = {"idiom_chain": state(current)}
                        plugin.on_message(message, fixture.ctx)
                    provider.assert_called_once()
                    self.assertIn(ordinary, provider.call_args.args[1])
                    self.assertEqual(len(fixture.backend.sent), 1)
                finally:
                    fixture.tearDown()
                    fixture.doCleanups()


class ModelProtocolProperties(unittest.TestCase):
    def test_json_repair_uses_one_followup_or_returns_the_original_valid_object(self):
        import test_llm as llm

        for bad, repaired in (("不是 JSON", '{"answer":"一"}'), ('{"answer":', '{"answer":"二"}'),
                              ('{"answer":"已有"}', None), ("无效一次", "无效两次")):
            with self.subTest(first=bad, next_response=repaired):
                fixture = llm.LLMTests()
                fixture.setUp()
                responses = [fixture.response(bad)]
                if repaired is not None:
                    responses.append(fixture.response(repaired))
                provider = f"{type(fixture.client).__module__}.urlopen"
                with patch(provider, side_effect=responses) as call:
                    if repaired == "无效两次":
                        with self.assertRaises(llm.LLMError):
                            fixture.client.complete_json("仅输出 JSON", "回答问题")
                    else:
                        self.assertEqual(fixture.client.complete_json("仅输出 JSON", "回答问题"), json.loads(repaired or bad))
                self.assertEqual(call.call_count, len(responses))
                if repaired is not None:
                    first, second = call.call_args_list
                    self.assertLessEqual(second.kwargs["timeout"], first.kwargs["timeout"])
                    messages = json.loads(second.args[0].data)["messages"]
                    self.assertEqual(messages[-2], {"role": "assistant", "content": bad})
                    self.assertEqual(messages[-1]["role"], "user")

    def test_authentication_rejections_never_enter_json_repair(self):
        import test_llm as llm

        for code in (401, 403):
            with self.subTest(code=code):
                fixture = llm.LLMTests()
                fixture.setUp()
                provider = f"{type(fixture.client).__module__}.urlopen"
                rejection = HTTPError("https://example.invalid", code, "测试拒绝", {}, None)
                with patch(provider, side_effect=rejection) as call:
                    with self.assertRaises(llm.LLMError):
                        fixture.client.complete_json("仅输出 JSON", "回答问题")
                call.assert_called_once()


class DialogueContextProperties(unittest.TestCase):
    def test_prompt_clock_follows_beijing_day_and_time_period(self):
        import test_mention_chat as chat

        fixture = chat.SpeakerBindingTests()
        cases = ((datetime(2026, 10, 28, 16, 52, tzinfo=timezone.utc), "10-29 00:52（深夜）"),
                 (datetime(2026, 10, 29, 4, 6, tzinfo=timezone.utc), "10-29 12:06（中午）"))
        for moment, expected in cases:
            with self.subTest(moment=moment):
                client = fixture.Client()
                chat.Dialogue(client, clock=lambda: moment).reply(fixture.snapshot([]))
                self.assertIn(f"【当前时间】{expected}", client.user)

    def test_reply_history_is_background_only_while_internal_tasks_keep_protocol(self):
        from wxbot_framework.conversation.personality import PLAYFUL_NAME, PersonalityLLM, PersonalityState

        state = PersonalityState("room", name=PLAYFUL_NAME, supplement="口头禅：兄弟")
        for method, history, active in (
            ("complete_text", [{"role": "assistant", "content": "旧答复说在北馆"}], "本轮确定是南馆"),
            ("complete_json", [{"role": "assistant", "content": "旧答复说是长文"}], "本轮只要一句话"),
        ):
            for for_reply in (True, False):
                with self.subTest(method=method, for_reply=for_reply):
                    client = Mock()
                    model = PersonalityLLM(client, state, current=lambda: True, for_reply=for_reply)
                    getattr(model, method)("保留约定格式", active, history=history)
                    call = getattr(client, method).call_args
                    self.assertIn(active, call.args[1])
                    self.assertIn("保留约定格式", call.args[0])
                    if for_reply:
                        self.assertNotIn("history", call.kwargs)
                        self.assertIn(history[0]["content"], call.args[1])
                    else:
                        self.assertEqual(call.kwargs["history"], history)
                        self.assertEqual(call.args[1], active)


class AddressingProperties(unittest.TestCase):
    def test_typed_alias_only_routes_real_labels_and_removes_the_label_from_the_question(self):
        import test_mention_chat as chat

        cases = (("@讨论助手 今天几点开会", "今天几点开会"), ("问@讨 论助手。什么时候开始", "什么时候开始"),
                 ("邮箱 name@讨论助手 不用回复", None), ("@讨论助手2 今天几点开会", None),
                 ("@讨论助手abc", None), ("@他人 今天几点开会", None))
        for raw, question in cases:
            with self.subTest(raw=raw):
                fixture = chat.MentionDeliveryTests()
                fixture.setUp()
                try:
                    plugin, ctx = fixture.build("八点开会")
                    plugin.aliases = ("讨论助手", "讨 论助手")
                    message = Message(raw, chat.ROOM, sender_id="wxid_player", is_group=True)
                    plugin.on_message(message, ctx)
                    if question is None:
                        self.assertEqual(ctx.sent, [])
                    else:
                        self.assertEqual(ctx.sent, [("reply_at", "八点开会")])
                        self.assertIn(question, ctx.last_user)
                        self.assertNotIn("@讨论助手", ctx.last_user)
                        self.assertNotIn("@讨 论助手", ctx.last_user)
                finally:
                    fixture.doCleanups()

    def test_quote_routes_only_when_it_addresses_the_bot(self):
        import test_mention_chat as chat

        quotes = (("wxid_robot", "上次说在北门见", True),
                  ("wxid_robot", "上一次聊的是校准参数", True),
                  ("wxid_another", "上次说在北门见", False),
                  ("wxid_another", "上一次聊的是校准参数", False))
        for author, original, answered in quotes:
            with self.subTest(author=author, original=original):
                fixture = chat.MentionDeliveryTests()
                fixture.setUp()
                try:
                    plugin, ctx = fixture.build("我看到了")
                    message = Message("那这条呢", chat.ROOM, sender_id="wxid_player", is_group=True,
                                      data={"quote": {"name": "发言者", "text": original,
                                                      "chatusr": author, "ref_type": "1"}})
                    plugin.on_message(message, ctx)
                    self.assertEqual(ctx.sent, [("reply_at", "我看到了")] if answered else [])
                    if answered:
                        self.assertIn(original, ctx.last_user)
                finally:
                    fixture.doCleanups()

    def test_address_learned_from_an_mention_stays_in_its_own_room(self):
        import test_mention_chat as chat
        from wxbot_framework.messaging.mentions import reset_learned_aliases

        other = "45678910@chatroom"
        reset_learned_aliases()
        self.addCleanup(reset_learned_aliases)
        for learned_room, unrelated, label in ((chat.ROOM, other, "会议伙伴"), (other, chat.ROOM, "轮值伙伴")):
            with self.subTest(room=learned_room):
                fixture = chat.MentionDeliveryTests()
                fixture.setUp()
                try:
                    fixture.members.groups = {chat.ROOM, other}
                    plugin, ctx = fixture.build("我在听")
                    structural = Message(f"@{label}\u2005先看一下", learned_room,
                                         sender_id="wxid_player", is_group=True,
                                         data={"is_at_self": True, "at_members": (fixture.members.account,)})
                    plugin.on_message(structural, ctx)
                    self.assertEqual(ctx.sent, [("reply_at", "我在听")])
                    for room in (unrelated, learned_room):
                        typed = Message(f"@{label} 现在有空吗", room, sender_id="wxid_player", is_group=True)
                        plugin.on_message(typed, ctx)
                        self.assertEqual(len(ctx.sent), 2 if room == learned_room else 1)
                    self.assertNotIn("@" + label, ctx.last_user)
                finally:
                    fixture.doCleanups()

    def test_wechat_mention_and_model_profile_keep_each_of_two_names(self):
        import test_personality as personality

        for sender, name, nickname in (
            (personality.OTHER, "示例人物乙", "示例微信昵称"),
            (personality.CAT, "档案人物甲", "微信昵称甲"),
        ):
            with self.subTest(sender=sender):
                fixture = personality.FixedPersonalityTests()
                fixture.setUp()
                try:
                    provider = Mock(return_value="我看到你的群档案了。")
                    plugin = fixture.setup_chat(provider)
                    knowledge = fixture.ctx.knowledge
                    knowledge.entity(personality.ROOM, name, pinned=True)
                    fixture.store.record(fixture.message(
                        "测试发言", sender=sender, sequence=1,
                        data={"sender_wechat_name": nickname, "self_wxid": personality.ROBOT}))
                    knowledge.link(personality.ROOM, sender, name, personality.CAT)
                    plugin.on_message(fixture.chat("我是谁", sender=sender, sequence=2,
                                                   sender_wechat_name=nickname), fixture.ctx)
                    payload = provider.call_args.args[1]
                    if payload.startswith("{"):
                        self.assertEqual(json.loads(payload)["name"], name)
                    else:
                        speaker, = [line for line in payload.splitlines() if line.startswith("【当前发言者】")]
                        self.assertTrue(speaker.endswith(name), speaker)
                    _, text, recipients = fixture.backend.sent[-1]
                    self.assertTrue(text.startswith(f"@{nickname}\u2005\n"))
                    self.assertEqual(recipients, (sender,))
                finally:
                    fixture.tearDown()
                    fixture.doCleanups()
