"""真实成员库中的本人检索及同一问题的补充线索。"""
from contextlib import nullcontext
from datetime import timedelta
import unittest
from unittest.mock import Mock

import test_chat_summary as daily
from wxbot_framework.conversation.answer_material import gather_answer_material
from wxbot_framework.conversation.context_tools import ContextToolError
from wxbot_framework.conversation.evidence_tools import ConversationEvidence
from wxbot_framework.conversation.person_context import person_context


class PersonSearchTests(unittest.TestCase):
    setUp = daily.DailySummaryTests.setUp
    tearDown = daily.DailySummaryTests.tearDown
    new_store = daily.DailySummaryTests.new_store
    message = daily.DailySummaryTests.message
    model = daily.DailySummaryTests.model

    def say(self, text, sender=daily.CAT, *, room=daily.ROOM, **data):
        message = self.message(text, sender=sender, room=room, data=data)
        self.store.record(message)
        return message

    def evidence(self, question, **data):
        message = self.say(question, daily.OTHER, **data)
        return ConversationEvidence(self.store, self.knowledge, self.store.conversation_snapshot(message), message)

    def test_bound_nickname_and_account_scope_before_ranking(self):
        self.say('我当时定的入口是北门', sender_wechat_name='确实')
        self.say('[合并转发]\n旁人：我坚持走南门', context_kind='forwarded')
        for i in range(18):
            self.say(f'确实建议南门 {i}', daily.OTHER)
        evidence = self.evidence('测试成员在群里的名字叫确实，根据他的聊天记录分析')
        self.say('提问后才改口')
        self.say('外群说过的话', room=daily.OTHER_ROOM)
        self.assertEqual(evidence.find_people('确实')['候选'], evidence.find_people('测试成员')['候选'])
        result, = evidence.requested_history(evidence.message.text)
        self.assertEqual([m['内容'] for m in result['消息']], ['我当时定的入口是北门'])
        self.assertEqual(result['对象'], '测试成员')
        miss = evidence.tools.call('search_messages', person='确实', keywords=['南门'])
        self.assertEqual((miss['状态'], miss['消息']), ('关键词未命中', []))
        self.assertTrue(evidence.search_messages(keywords=['南门'], speaker='member')['消息'])

    def test_former_unbound_member_and_older_record_without_ignoring_explicit_range(self):
        person = 'wxid_former'
        self.say('当年我负责校准电机', person, sender_wechat_name='确实')
        self.store.sync_room_directory(daily.ROOM, [daily.OTHER])
        self.now += timedelta(days=35)
        evidence = self.evidence('他的微信昵称叫确实')
        found, = evidence.requested_history(evidence.message.text)
        self.assertEqual([m['内容'] for m in found['消息']], ['当年我负责校准电机'])
        self.assertIn('保留', found['范围'])
        explicit = evidence.search_messages(person='确实', days=7)
        self.assertEqual(explicit['状态'], '没有本人原话')
        self.assertFalse(explicit['消息'])
        self.store.reset_context(daily.ROOM)
        cleared, = self.evidence('他的微信昵称叫确实').requested_history('他的微信昵称叫确实')
        self.assertFalse(cleared['消息'])

    def test_identical_nickname_fuzzy_and_conflicting_clues_never_read_someone_else(self):
        self.say('第一位原话', 'wxid_first', sender_wechat_name='小明同学')
        self.say('第二位原话', 'wxid_second', sender_wechat_name='小明同学')
        self.say('第三位原话', sender_wechat_name='确实')
        evidence = self.evidence('他的微信昵称叫小明同学')
        ambiguous, = evidence.requested_history(evidence.message.text)
        self.assertEqual((ambiguous['状态'], ambiguous['消息']), ('需要消歧', []))
        fuzzy = evidence.find_people('小明同')
        self.assertEqual(fuzzy['状态'], '需要消歧')
        with self.assertRaises(ContextToolError):
            evidence.search_messages(speaker=fuzzy['候选'][0]['人物编号'])
        conflict, = evidence.requested_history('别人在群里的名字叫确实，根据他的聊天记录分析')
        self.assertEqual((conflict['状态'], conflict['消息']), ('需要消歧', []))
        self.assertIsNone(evidence.requested_history('你说得确实有道理'))
        self.assertIsNone(evidence.requested_history('他的微信昵称叫什么？'))

    def test_homonym_record_order_cannot_choose_an_account_without_a_clue(self):
        for index, reverse in enumerate((False, True)):
            bound = f'wxid_bound_{index}'
            unbound = f'wxid_unbound_{index}'
            name = f'重名同学{index}'
            old_name = f'旧称呼{index}'
            self.store.register(name, daily.ROOM, bound)
            words = {
                bound: (f'绑定账号原话{index}', f'绑定账号后来原话{index}'),
                unbound: (f'未绑定账号原话{index}',),
            }
            native_ids = {bound: str(800 + index * 2), unbound: str(801 + index * 2)}
            accounts = (unbound, bound) if reverse else (bound, unbound)
            for account in accounts:
                self.say(words[account][0], account, sender_wechat_name=old_name if account == bound else name,
                         native_message_id=native_ids[account])
            self.say(words[bound][1], bound, sender_wechat_name=name)

            for clue, target in ((name, None), ('本次艾特', bound), ('本次艾特', unbound),
                                 ('引用作者', bound), ('引用作者', unbound)):
                with self.subTest(reverse=reverse, clue=clue, target=target):
                    data = {}
                    if clue == '本次艾特':
                        data['at_members'] = [daily.ROBOT, target] if reverse else [target, daily.ROBOT]
                    elif clue == '引用作者':
                        data['quote'] = {'svrid': native_ids[target], 'chatusr': target}
                    evidence = self.evidence(f'查查{clue}以前的原话', **data)
                    result = evidence.find_people(clue)
                    if target is None:
                        self.assertEqual(result['状态'], '需要消歧')
                        self.assertEqual({evidence.people[c['人物编号']]['wxid'] for c in result['候选']},
                                         {bound, unbound})
                        for candidate in result['候选']:
                            with self.assertRaises(ContextToolError):
                                evidence.search_messages(speaker=candidate['人物编号'])
                    else:
                        self.assertEqual(result['状态'], '唯一')
                        candidate, = result['候选']
                        speaker = candidate['人物编号']
                        self.assertEqual(evidence.people[speaker]['wxid'], target)
                        self.assertEqual([r['内容'] for r in evidence.search_messages(speaker=speaker)['消息']],
                                         list(words[target]))

    def test_actual_mention_and_quote_author_are_available_without_a_name(self):
        self.say('无昵称成员亲口说的', 'wxid_unnamed', native_message_id='21098')
        mentioned = self.evidence('查一下他的聊天记录', at_members=[daily.ROBOT, 'wxid_unnamed'])
        quoted = self.evidence('翻翻引用作者以前的发言', quote={'svrid': '21098', 'chatusr': 'wxid_unnamed'})
        for evidence in (mentioned, quoted):
            found, = evidence.requested_history(evidence.message.text)
            self.assertEqual([r['内容'] for r in found['消息']], ['无昵称成员亲口说的'])
        self.say('[合并转发]\n别人：我是原作者', 'wxid_unnamed', native_message_id='21099', context_kind='forwarded')
        card = self.evidence('引用作者之前说过什么？', quote={'svrid':'21099','chatusr':'wxid_unnamed','ref_app_type':'19'})
        self.assertFalse(card.requested_history(card.message.text)[0]['消息'])
        self.assertEqual(card.requested_history('转发者之前说过什么？')[0]['消息'][0]['内容'], '无昵称成员亲口说的')

    def test_pronoun_follows_same_asker_and_explicit_new_subject_wins(self):
        self.say('我常去看展', sender_wechat_name='确实')
        self.say('我会去徒步', 'wxid_b', sender_wechat_name='小雨')
        self.say('@机器人 分析测试成员的性格画像', daily.OTHER)
        self.say('分析小雨的性格画像', 'wxid_neighbor')
        evidence = self.evidence('你不根据他自己的聊天记录分析？')
        found, = evidence.requested_history(evidence.message.text)
        self.assertEqual(found['对象'], '测试成员')
        switched, = evidence.requested_history('看看小雨的聊天记录')
        self.assertEqual(switched['对象'], '小雨')

    def test_renamed_accounts_homonyms_and_a_real_quote_confirming_the_account(self):
        self.say('第一位的原话', 'wxid_first', sender_wechat_name='旧昵称', native_message_id='734')
        self.say('第一位改名后的原话', 'wxid_first', sender_wechat_name='新昵称')
        evidence = self.evidence('他的微信昵称叫旧昵称')
        self.assertEqual(evidence.find_people('新昵称')['候选'], evidence.find_people('旧昵称')['候选'])
        self.say('第二位的原话', 'wxid_second', sender_wechat_name='旧昵称')
        ambiguous = self.evidence('分析旧昵称的性格')
        self.assertEqual(ambiguous.requested_history(ambiguous.message.text)[0]['状态'], '需要消歧')
        clue = self.evidence('就是他', quote={'svrid': '734', 'chatusr': 'wxid_first'})
        found, = clue.requested_history(clue.message.text)
        self.assertEqual(found['承接的问题'], '分析旧昵称的性格')
        self.assertEqual([r['内容'] for r in found['消息']], ['第一位的原话', '第一位改名后的原话'])

    def test_formal_alias_and_wechat_name_normalize_and_count_protected_collisions(self):
        self.store.register('青哥', daily.ROOM, 'wxid_x')
        self.store.register('阿青', daily.ROOM, 'wxid_x')
        self.say('阿青的原话', 'wxid_x', sender_wechat_name='Alice')
        self.say('另一个人的原话', 'wxid_y', sender_wechat_name='阿青')
        evidence = self.evidence('查查阿青的聊天记录')
        self.assertEqual(evidence.find_people('阿青')['状态'], '需要消歧')
        self.assertEqual(evidence.find_people('@Ａｌｉｃｅ')['候选'], evidence.find_people('青哥')['候选'])
        self.assertEqual(evidence.search_messages(person='青哥')['消息'][0]['内容'], '阿青的原话')

    def test_ordinary_word_does_not_load_either_homonymous_speakers_history(self):
        self.say('第一位的原话', 'wxid_first', sender_wechat_name='确实')
        self.say('第二位的原话', 'wxid_second', sender_wechat_name='确实')
        question = '这方案确实挺离谱的，你怎么看？'
        judge = Mock()
        judge.noul.side_effect = lambda state, questions, **kw: [0.99] * len(questions)
        self.assertEqual(person_context(self.store, self.knowledge, judge, daily.ROOM, question), [])
        judge.noul.assert_not_called()

    def test_search_window_at_original_question_and_message_types(self):
        self.say('边界内的语音', context_kind='voice')
        self.now += timedelta(days=14) - timedelta(minutes=30)
        self.say('人工从机器人号发的话', daily.ROBOT)
        self.say('[合并转发]\n别人：周末去南门')
        evidence = self.evidence('按测试成员的聊天记录分析')
        self.now += timedelta(hours=2)
        late = ConversationEvidence(self.store, self.knowledge, evidence.snapshot, evidence.message)
        scoped = late.search_messages(person='测试成员', days=14)
        self.assertEqual([(r['内容'], r['形式']) for r in scoped['消息']], [('边界内的语音', '语音转写')])
        self.assertFalse(late.search_messages(keywords=['人工'], speaker='member')['消息'])
        self.assertEqual(late.search_messages(keywords=['南门'])['消息'][0]['类别'], '转发材料')

    def test_multiple_people_are_sampled_separately_and_name_clue_resumes_original_topic(self):
        self.say('我准备了电机校准方案', sender_wechat_name='确实')
        self.say('另一个人喜欢弓箭', 'wxid_b', sender_wechat_name='小雨')
        evidence = self.evidence('分别看看测试成员和小雨的聊天记录')
        results = evidence.requested_history(evidence.message.text)
        self.assertEqual({r['对象']:r['消息'][0]['内容'] for r in results},
                         {'测试成员':'我准备了电机校准方案','小雨':'另一个人喜欢弓箭'})
        self.evidence('分析wck的性格画像')
        clue = self.evidence('他的微信昵称叫确实')
        self.assertEqual(clue.requested_history(clue.message.text)[0]['承接的问题'], '分析wck的性格画像')

    def test_explicit_calendar_period_and_keyword_outside_recent_samples(self):
        self.say('本月校准电机', sender_wechat_name='蓝帽')
        for n in range(15):
            self.say(f'闲聊 {n}')
        self.now += timedelta(days=32)
        self.say('下个月又在校准电机')
        evidence = self.evidence('蓝帽上个月提过电机吗？')
        result, = evidence.requested_history(evidence.message.text)
        self.assertEqual([r['内容'] for r in result['消息']], ['本月校准电机'])

    def test_quarantined_unbound_profile_cannot_hide_a_real_archived_speaker(self):
        entity = self.knowledge.entity(daily.ROOM, '确实', pinned=True)
        with self.store.transaction() as db:
            db.execute("UPDATE knowledge_entities SET status='quarantined' WHERE id=?", (entity["id"],))
        self.say('我来负责对接', 'wxid_old', sender_wechat_name='确实')
        evidence = self.evidence('确实之前说过什么？')
        planner = Mock()
        planner.complete_json.side_effect = [{"需要群内资料": True, "来源": ["原话"], "人物": ["确实"]},
            {"工具调用": [{"名称": "search_messages", "参数": {}}]}, {"完成": True}]
        material = gather_answer_material(planner, self.store, self.knowledge, evidence.message, evidence.snapshot,
            evidence.message.text, None, current=False, search=None, guard=nullcontext, logger=Mock())
        self.assertEqual([r['内容'] for r in material.local], ['我来负责对接'])
        self.assertEqual(planner.complete_json.call_count, 3)
