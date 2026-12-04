import contextlib
import io
import json
from pathlib import Path
import unittest

from support.recyclable_tempdir import RecyclableTemporaryDirectory
from tools.acceptance.backend import convert, main
from tools.acceptance.report import analyze_case


SOURCE = 654321
MANIFEST = {"schema": 1, "cases": [
    {"case_id": "R01", "source_id": SOURCE, "cohort": "sample", "body": "PRIVATE_MANIFEST_BODY"},
    {"case_id": "H01", "source_id": SOURCE, "cohort": "history"},
]}


def trace(kind, at, *, source=SOURCE, offset=10**15, **fields):
    row = dict(kind=kind, source_id=source, mono_ns=at, utc_ns=offset + at, **fields)
    return (
        "2026-12-05 08:01:01,000 INFO [wxbot_framework.integrations.reply_measure] 回复性能 "
        + json.dumps(row, ensure_ascii=False) + "\n"
    )


class BackendAcceptanceTests(unittest.TestCase):
    def test_progress_and_late_confirmation_preserve_backend_boundaries(self):
        events = list(convert([
            trace("ingress", 130_000_000, start_ns=100_000_000),
            trace("backend_receipt", 160_000_000, boundary_ns=150_000_000, status="submitted",
                  medium="text", purpose="progress", client_message_id="PRIVATE_NATIVE_ID"),
            trace("backend_receipt", 200_000_000, boundary_ns=190_000_000, status="unconfirmed",
                  medium="text", purpose="answer", receipt_id=145),
            trace("turn_closed", 210_000_000, submitted=False),
            trace("backend_receipt", 250_000_000, boundary_ns=240_000_000, status="submitted",
                  medium="text", purpose="answer", receipt_id=145, late=True),
        ], MANIFEST))
        sample = [event for event in events if event["case_id"] == "R01"]
        self.assertEqual([(e["kind"], e["at_ns"]) for e in sample], [
            ("ingress", 100_000_000), ("submitted", 150_000_000), ("receipt_unknown", 190_000_000),
            ("submitted", 240_000_000), ("end", 240_000_000),
        ])
        self.assertEqual(sample[1]["purpose"], "progress")
        self.assertTrue(sample[3]["late"])
        self.assertEqual(len([event for event in events if event["cohort"] == "history"]), len(sample))
        report = analyze_case(sample, {})
        self.assertEqual(report["state"], "backend_only")
        self.assertEqual(report["first_backend_answer_ms"], 140)
        self.assertIsNone(report["first_answer_ns"])
        self.assertIsNone(report["final_answer_ns"])
        self.assertEqual(report["unknown_receipts"], 1)

    def test_missing_and_cross_restart_evidence_do_not_create_an_end(self):
        ingress = trace("ingress", 110, start_ns=100)
        closed = trace("turn_closed", 180, submitted=False)
        watermark = trace("model_start", 220, source=None)
        restarted = "2026-12-05 08:10:00,000 INFO [Bot] 框架已启动；输入 help 查看插件管理命令\n"
        for lines in (
            [ingress, closed],
            [ingress, restarted, closed, watermark],
            [ingress, closed, restarted, watermark],
            [ingress, closed, trace("model_start", 220, source=None, offset=10**15 + 2*10**9)],
            [ingress, ingress, closed, watermark],
            [ingress, trace("turn_closed", 180, submitted=True, interrupted=True), watermark],
        ):
            with self.subTest(lines=len(lines)):
                self.assertNotIn("end", [event["kind"] for event in convert(lines, MANIFEST)])
        duplicate = list(convert([ingress, restarted, ingress, trace("model", 130, start_ns=120),
                                  closed, watermark], MANIFEST))
        self.assertEqual({event["kind"] for event in duplicate}, {"ingress"})

    def test_cli_only_outputs_selected_fields_and_keeps_missing_tokens_unknown(self):
        temporary = RecyclableTemporaryDirectory(prefix="helper-acceptance-backend-")
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        manifest, log, out = (directory / name for name in ("private.json", "bot.log", "trace.jsonl"))
        manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
        log.write_text("".join([
            trace("ingress", 110, start_ns=100, body="PRIVATE_INPUT"),
            trace("stage", 115, start_ns=111, stage="核对回复"),
            trace("model", 130, start_ns=115, provider="provider.example", model="configured-model",
                  response_id="PRIVATE_RESPONSE_ID", body="PRIVATE_RESPONSE",
                  usage={"prompt_tokens": 19, "prompt_tokens_details": {"cached_tokens": 0},
                         "private": "PRIVATE_USAGE"}),
            trace("model", 150, start_ns=140, provider="provider.example", model="configured-model",
                  response_id="PRIVATE_RESPONSE_ID", usage={"prompt_tokens": True}),
            trace("received", 151, text="PRIVATE_FAKE_RECEIPT"),
            trace("turn_closed", 160, submitted=False),
            trace("model_start", 170, source=None),
        ]), encoding="utf-8")
        argv = ["--log", str(log), "--manifest", str(manifest), "--out", str(out)]
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            main(argv)
        data = out.read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE_", data + stdout.getvalue())
        self.assertNotIn(str(SOURCE), data)
        events = [json.loads(line) for line in data.splitlines() if '"R01"' in line]
        self.assertNotIn("received", {event["kind"] for event in events})
        self.assertIn("stage", {event["kind"] for event in events})
        calls = analyze_case(events, {})["calls"]
        self.assertEqual([call["input_tokens"] for call in calls], [19, None])
        self.assertEqual([call["cache_read_tokens"] for call in calls], [0, None])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            main(argv)
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(out.read_text(encoding="utf-8"), data)
