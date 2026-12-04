import time
import unittest
from unittest.mock import Mock, patch


class ChatTurnProperties(unittest.TestCase):
    def test_queued_duplicate_is_scoped_by_arrival_person_and_question(self):
        import test_personality as fixtures

        for arrival, other_sender, other_question, expected in (
            (125.0, False, False, 1),
            (130.0, False, False, 1),
            (130.5, False, False, 2),
            (125.0, True, False, 2),
            (125.0, False, True, 2),
        ):
            with self.subTest(arrival=arrival, other_sender=other_sender, other_question=other_question):
                fixture = fixtures.FixedPersonalityTests()
                fixture.setUp()
                try:
                    base = time.monotonic() - 120.0
                    clock = Mock(return_value=base + 120.0)

                    def write(*_, **__):
                        clock.return_value = base + 130.0
                        return "群里可以先试一轮"

                    model = Mock(side_effect=write)
                    plugin = fixture.setup_chat(model)

                    def message(text, sender, sequence, received):
                        item = fixture.message("@机器人\u2005" + text, sender=sender, sequence=sequence,
                                               received_at=base + received,
                                               data={"at_members": (fixtures.ROBOT,), "is_at_self": True})
                        fixture.store.record(item)
                        return item

                    with patch("plugins.mention_chat.time.monotonic", clock):
                        plugin.on_message(message("这个办法行吗", fixtures.CAT, 100, 100), fixture.ctx)
                        clock.return_value = base + 131.0
                        sender = fixtures.OTHER if other_sender else fixtures.CAT
                        text = "那件事怎么办" if other_question else "这个办法行吗"
                        plugin.on_message(message(text, sender, 101, arrival), fixture.ctx)

                    self.assertEqual(model.call_count, expected)
                    self.assertEqual(len(fixture.backend.sent), expected)
                    self.assertEqual(fixture.backend.sent[-1][2], (sender,))
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()
