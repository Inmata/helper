import json
import logging
from support.observed_reply import observed_reply
import unittest
from contextlib import nullcontext
from unittest.mock import Mock


class IdentityEvidenceProperties(unittest.TestCase):
    def test_precise_history_count_uses_all_matching_records_not_the_sample(self):
        import test_answer_material as fixtures
        from wxbot_framework.conversation.answer_material import gather_answer_material

        for expected in (25, 49):
            with self.subTest(matching_rows=expected):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                try:
                    members = evidence.fixture.members
                    for number in range(expected):
                        evidence.fixture.message(f"验证记录 {number}。", sender="wxid_qing")
                    evidence.fixture.message("随便聊点别的。", sender="wxid_qing")
                    observed_reply(members, fixtures.ROOM, "机器人也说了一句验证。")
                    message = evidence.fixture.message("统计本群旧记录中群友提到验证的总次数")
                    model = Mock()
                    observations = []

                    def plan(system, user, **options):
                        task = json.loads(user)
                        if "当前日期" in task:
                            return {"需要群内资料": True, "人物": [], "来源": ["原话"], "发言范围": "成员原话"}
                        if task["取材记录"]:
                            record = task["取材记录"][0][0]["结果"]
                            observations.append(record)
                            return {"完成": True, "依据": [r["来源编号"] for r in record.get("资料", [])]}
                        return {"工具调用": [{"名称": "history_stats",
                                             "参数": {"group_by": "total", "keywords": ["验证"]}}]}

                    model.complete_json.side_effect = plan
                    result = gather_answer_material(
                        model, members, evidence.ctx.knowledge, message, members.conversation_snapshot(message),
                        message.text, None, current=False, search=None, guard=nullcontext,
                        logger=logging.getLogger(__name__),
                    )
                    self.assertEqual([entry.get("总条数") for entry in observations], [expected])
                    statistics = [entry["总条数"] for entry in result.local if entry["类别"] == "群聊统计"]
                    self.assertEqual(statistics, [expected])
                finally:
                    evidence.doCleanups()
                    evidence.tearDown()

    def test_model_cannot_expand_unknown_initials_into_another_members_history(self):
        import test_answer_material as fixtures
        from wxbot_framework.conversation.answer_material import gather_answer_material

        for expression in ("wck", "zky", "阿青"):
            with self.subTest(expression=expression):
                evidence = fixtures.ChatEvidenceTests()
                evidence.setUp()
                try:
                    members = evidence.fixture.members
                    members.register("阿青", fixtures.ROOM, "wxid_qing")
                    original = evidence.fixture.message("只有阿青说过预算定五百。", sender="wxid_qing")
                    message = evidence.fixture.message(f"按本群旧记录看{expression}平时有什么建议？")
                    model = Mock()

                    def plan(system, user, **options):
                        parsed = json.loads(user)
                        if "当前日期" in parsed:
                            return {"需要群内资料": True, "人物": ["阿青"], "来源": ["原话"]}
                        if parsed.get("取材记录"):
                            return {"完成": True, "依据": ["E1"]}
                        return {"工具调用": [{"名称": "search_messages", "参数": {"person": "阿青"}}]}

                    model.complete_json.side_effect = plan
                    result = gather_answer_material(
                        model, members, evidence.ctx.knowledge, message, members.conversation_snapshot(message),
                        message.text, None, current=False, search=None, guard=nullcontext,
                        logger=logging.getLogger(__name__),
                    )
                    actual = tuple((row.get("消息编号"), row.get("发言人"), row["内容"])
                                   for row in result.local) if result else ()
                    expected = ((members.message_id(original), "阿青", "只有阿青说过预算定五百。"),)
                    self.assertEqual(actual, expected if expression == "阿青" else ())
                finally:
                    evidence.doCleanups()
                    evidence.tearDown()
