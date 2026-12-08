"""实际验收三轮普通艾特与中途 HTTP 失败。"""

import json
from pathlib import Path
import subprocess
import sys
import unittest

from support.recyclable_tempdir import RecyclableTemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]


class SequentialAcceptanceTest(unittest.TestCase):
    def run_series(self, fail_turn=False, playful=False, echo_first=False):
        temporary = RecyclableTemporaryDirectory(prefix="helper-acceptance-series-")
        self.addCleanup(temporary.cleanup)
        output = Path(temporary.name) / "series"
        if not fail_turn:
            command = ["-m", "tools.acceptance.series", "--out", str(output)]
            if playful:
                command.append("--playful")
            if echo_first:
                command.append("--echo-first")
        else:
            command = ["-c", "import sys; from pathlib import Path; from tools.acceptance.series import run; "
                       "run(Path.cwd(), Path(sys.argv[1]), fail_turn=2)", str(output)]
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", *command],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=25)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        results = json.loads((output / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(results["offline_http_fixture"])
        events = [json.loads(line) for line in (output / "replay/events.jsonl").read_text(encoding="utf-8").splitlines()]
        return results["rounds"], events

    def test_receives_generated_answer_before_injecting_next_mention(self):
        rounds, events = self.run_series()
        self.assertEqual([row["ok"] for row in rounds], [True, True, True])
        self.assertEqual(len({row["response_id"] for row in rounds}), 3)
        first = next(row["body"] for row in events if row["kind"] == "received" and row["purpose"] == "answer")
        writes = [row for row in events if row.get("write_attempt")]
        self.assertEqual(len(writes), 3)
        self.assertFalse(any(first in row["content"] for row in writes[0]["http_request"]["messages"]))
        for row in writes[1:]:
            self.assertTrue(any(first in message["content"] for message in row["http_request"]["messages"]))
        self.assertTrue(all(row["fixture"] and row["usage_source"] == "fixture" for row in writes))

    def test_both_personalities_repeat_the_wire_packet_and_untrimmed_answer(self):
        for playful in (False, True):
            with self.subTest(playful=playful):
                rounds, events = self.run_series(playful=playful)
                writes = [row for row in events if row.get("write_attempt")]
                self.assertEqual([row["ok"] for row in rounds], [True, True, True])
                self.assertEqual([row["exact_append"] for row in rounds], [False, True, True])
                self.assertEqual(len({row["system_sha256"] for row in rounds}), 1)
                for row in writes:
                    headers = row["http_session_headers"]
                    self.assertEqual(headers, {"x-magpie-session": rounds[0]["session_scope"]})
                    self.assertEqual(row["http_response"]["fixture_session"], rounds[0]["session_scope"])
                    self.assertTrue(row["http_response"]["choices"][0]["message"]["content"].startswith(" "))
                if playful:
                    self.assertTrue(any(row.get("case_id") == "P0" and row.get("kind") == "received"
                                        and "俏皮损友" in row["body"] for row in events))

    def test_failed_write_stops_followup_even_if_other_events_exist(self):
        rounds, events = self.run_series(fail_turn=True)
        self.assertEqual([row["ok"] for row in rounds], [True, False, False])
        self.assertTrue(any(row["case_id"] == "T2" and row.get("write_attempt") and row["status"] == "failed"
                            for row in events))
        self.assertFalse(any(row["case_id"] == "T3" and row["kind"] == "ingress" for row in events))

    def test_echo_first_does_not_replace_the_write_or_its_actual_receipt(self):
        rounds, events = self.run_series(echo_first=True)
        echo = next(row for row in events if row["kind"] == "echo_before_confirm")
        self.assertEqual(echo["reply_to"], 0)
        first_confirm = next(row for row in events if row["kind"] == "send_result" and row["case_id"] == "T1")
        self.assertLess(echo["at_ns"], first_confirm["at_ns"])
        self.assertEqual([row["exact_append"] for row in rounds], [False, True, True])
