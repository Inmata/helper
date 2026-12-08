import contextlib
import io
import json
from pathlib import Path
import unittest

from support.recyclable_tempdir import RecyclableTemporaryDirectory
from tools.acceptance.report import build_report, main, normalize_usage, quantiles


def event(case, kind, ms, **fields):
    return dict(case_id=case, kind=kind, at_ns=ms * 1_000_000, **fields)


class AcceptanceReportTest(unittest.TestCase):
    def test_accounting_preserves_failed_retried_and_background_calls_and_unknown_input(self):
        known_usage = {"prompt_tokens": 20, "prompt_tokens_details": {"cached_tokens": 0}}
        events = [
            event("case", "ingress", 0),
            event("case", "model", 2, phase="preparation", status="ok", usage=known_usage),
            event("case", "model", 3, purpose="写回复", start_ns=2_000_000, status="failed",
                  attempt_kind="writing", error="TimeoutError"),
            event("case", "model", 4, attempt_kind="retry", status="failed", error="TimeoutError"),
            event("case", "model", 5, attempt_kind="fallback", status="ok", usage=known_usage),
            event("case", "model", 6, accounting_scope="background_memory", status="ok", usage=known_usage),
            event("case", "received", 7, purpose="answer", medium="text"),
            event("case", "end", 8, answer_correct=False),
        ]
        pair = build_report({"case": events}, {"case": events})["pairs"][0]
        self.assertFalse(pair["comparable"])
        self.assertEqual(pair["baseline"]["state"], "passed")
        self.assertFalse(pair["baseline"]["answer_correct"])
        accounting = pair["baseline"]["accounting"]
        self.assertEqual(accounting["preparation"]["calls"], 1)
        self.assertEqual(accounting["failures"]["calls"], 2)
        self.assertEqual(accounting["retries"]["calls"], 1)
        self.assertEqual(accounting["fallbacks"]["calls"], 1)
        self.assertEqual(accounting["background_memory"]["uncached_input_tokens"], 20)
        self.assertEqual(accounting["foreground"]["known_uncached_input_tokens"], 40)
        self.assertEqual(accounting["foreground"]["uncached_input_unknown_calls"], 2)
        self.assertIsNone(accounting["foreground"]["uncached_input_tokens"])
        self.assertEqual(quantiles(range(1, 21)), {"n": 20, "p50": 10.5, "p90": 18, "p95": 19, "worst": 20})
        self.assertIsNone(quantiles([])["p90"])

    def test_receipt_boundaries_and_overlapping_work(self):
        events = [
            event("sample", "ingress", 100),
            event("sample", "progress", 102),
            event("sample", "received", 105, purpose="progress", medium="text"),
            event("sample", "submitted", 106, purpose="answer"),
            event("sample", "received", 107, purpose="answer", medium="text", verified=False),
            event("sample", "received", 120, purpose="answer", medium="text", verified=True),
            event("sample", "received", 131, purpose="answer", medium="text", verified=True),
            event("sample", "stage", 111, stage="queue", start_ns=101_000_000),
            event("sample", "stage", 123, stage="prepare", start_ns=107_000_000),
            event("sample", "model", 119, start_ns=112_000_000, model="group/bot",
                  provider="gateway", purpose="answer", fixture=True,
                  usage=dict(prompt_tokens=100, prompt_tokens_details=dict(cached_tokens=80))),
            event("sample", "model", 122, start_ns=117_000_000, model="group/bot",
                  provider="gateway", purpose="answer", fixture=False),
            event("sample", "end", 130, status="ok", expectation="text"),
        ]
        result = build_report({"sample": events}, {"sample": events})
        before = result["pairs"][0]["baseline"]
        self.assertEqual(before["state"], "passed")
        self.assertEqual(before["first_progress_signal_ms"], 2)
        self.assertEqual(before["first_progress_ms"], 5)
        self.assertEqual(before["first_answer_ms"], 20)
        self.assertEqual(before["final_answer_ms"], 20)
        self.assertEqual(before["last_submission_ms"], 6)
        self.assertEqual(before["late_receipts"], 1)
        self.assertEqual(before["unverified_receipts"], 1)
        coverage = before["first_answer_coverage"]
        self.assertEqual(coverage["covered_ms"], 19)
        self.assertEqual(coverage["unlocated_ms"], 1)
        self.assertGreater(sum(coverage["stage_ms"].values()), coverage["covered_ms"])
        buckets = {bucket["evidence"]: bucket for bucket in before["model_cache"]}
        self.assertEqual(buckets["fixture"]["cache_token_numerator"], 80)
        self.assertEqual(buckets["fixture"]["cache_token_denominator"], 100)
        self.assertEqual(buckets["live"]["cache_unknown_calls"], 1)
        self.assertIsNone(buckets["live"]["cache_token_denominator"])

    def test_missing_end_duplicate_ingress_and_failed_delivery_remain_visible(self):
        baseline = {"missing": [event("missing", "ingress", 1)],
                    "duplicate": [event("duplicate", "ingress", 1), event("duplicate", "ingress", 2),
                                  event("duplicate", "end", 3)],
                    "failed": [event("failed", "ingress", 1),
                               event("failed", "received", 2, purpose="answer", medium="voice"),
                               event("failed", "end", 3, expectation="voice", status="wrong_recipient")],
                    "unknown": [event("unknown", "ingress", 1),
                                event("unknown", "submitted", 2, purpose="answer"),
                                event("unknown", "receipt_unknown", 3),
                                event("unknown", "end", 4, expectation="text")]}
        result = build_report(baseline, {})
        pairs = {pair["case_id"]: pair for pair in result["pairs"]}
        self.assertEqual(pairs["missing"]["baseline"]["gaps"], ["missing_end"])
        self.assertEqual(pairs["duplicate"]["baseline"]["gaps"], ["duplicate_ingress"])
        self.assertEqual(pairs["failed"]["baseline"]["state"], "failed")
        self.assertEqual(pairs["failed"]["baseline"]["first_answer_ms"], 1)
        self.assertIsNone(pairs["failed"]["baseline"]["final_answer_ms"])
        self.assertIsNone(pairs["failed"]["first_answer_delta_ms"])
        self.assertEqual(pairs["unknown"]["baseline"]["state"], "receipt_unknown")
        self.assertEqual(result["summary"]["baseline"][0]["first_answer_ms"]["n"], 0)
        self.assertEqual(result["summary"]["baseline"][0]["total"], 4)

    def test_provider_input_totals_and_unknown(self):
        anthropic = normalize_usage(dict(usage=dict(input_tokens=10, cache_read_input_tokens=30,
                                                    cache_creation_input_tokens=60)))
        self.assertEqual((anthropic["input_tokens"], anthropic["cache_read_tokens"]), (100, 30))
        gemini = normalize_usage(dict(usageMetadata=dict(promptTokenCount=40, cachedContentTokenCount=0)))
        self.assertEqual((gemini["input_tokens"], gemini["cache_read_tokens"]), (40, 0))
        deepseek = normalize_usage(dict(prompt_cache_hit_tokens=8, prompt_cache_miss_tokens=12))
        self.assertEqual((deepseek["input_tokens"], deepseek["cache_read_tokens"]), (20, 8))
        self.assertIsNone(normalize_usage(dict(input_tokens=20))["cache_read_tokens"])

    def test_unavailable_replay_keeps_its_reason_and_missing_boundaries(self):
        events = [event("H01", "end", 2, status="blocked", expectation="image",
                        reasons=["未提供经核对的图片生成或接收替身"])]
        report = build_report({"H01": events}, {"H01": events})
        pair = report["pairs"][0]
        self.assertEqual(pair["baseline"]["state"], "blocked")
        self.assertEqual(pair["baseline"]["reasons"], ["未提供经核对的图片生成或接收替身"])
        self.assertEqual(pair["baseline"]["gaps"], ["missing_ingress"])
        self.assertFalse(pair["comparable"])

    def test_text_fixture_mismatch_remains_visible_without_exporting_content(self):
        events = [event("R05", "ingress", 1),
                  event("R05", "received", 2, purpose="answer", medium="text", content="private"),
                  event("R05", "end", 3, status="failed", expectation="answer", text_matches_fixture=False,
                        historical_text_parts=1, actual_text_parts=2, historical_answer_roles_known=False)]
        row = build_report({"R05": events}, {})["pairs"][0]["baseline"]
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["text_check"], dict(text_matches_fixture=False, historical_text_parts=1,
                                                actual_text_parts=2, historical_answer_roles_known=False))
        self.assertNotIn("private", json.dumps(row))

    def test_wrong_delivery_medium_preserves_observed_end_to_end_time(self):
        events = [event("R01", "ingress", 1),
                  event("R01", "received", 11, purpose="answer", medium="text"),
                  event("R01", "end", 12, status="failed", expectation="voice")]
        row = build_report({"R01": events}, {})["pairs"][0]["baseline"]
        self.assertIsNone(row["first_answer_ms"])
        self.assertEqual(row["first_observed_answer_ms"], 10)
        self.assertEqual(row["last_answer_ms"], 10)

    def test_history_separates_backend_success_from_status_and_receiver(self):
        history = [
            event("H01", "ingress", 1, source="history"),
            event("H01", "submitted", 2, purpose="status", status="submitted"),
            event("H01", "received", 3, purpose="status", medium="text"),
            event("H01", "submitted", 4, purpose="answer", status="failed"),
            event("H01", "submitted", 5, purpose="answer", status="submitted"),
            event("H01", "end", 6, status="submitted", expectation="text"),
        ]
        row = build_report({"H01": history}, {})["pairs"][0]["baseline"]
        self.assertEqual(row["state"], "backend_only")
        self.assertEqual(row["gaps"], ["missing_receiver_confirmation"])
        self.assertEqual(row["first_backend_answer_ms"], 4)
        self.assertEqual(row["first_submission_ns"], 5_000_000)
        self.assertEqual(row["last_submission_ns"], 5_000_000)
        self.assertIsNone(row["first_answer_ms"])
        self.assertIsNone(row["final_answer_ms"])

    def test_cost_coverage_only_counts_explicit_amounts_and_usage_sources(self):
        events = [
            event("R01", "ingress", 1),
            event("R01", "model", 2, model="gemini", fixture=False, cost_usd=0.002,
                  cost_source="matched export", price_source="reported",
                  usageMetadata=dict(promptTokenCount=40, cachedContentTokenCount=12)),
            event("R01", "model", 3, model="gemini", fixture=False,
                  usage=dict(usageMetadata=dict(promptTokenCount=20, cachedContentTokenCount=0))),
            event("R01", "model", 4, model="gemini", fixture=True, usage_source="fixture"),
            event("R01", "end", 5),
        ]
        row = build_report({"R01": events}, {})["pairs"][0]["baseline"]
        buckets = {bucket["evidence"]: bucket for bucket in row["model_cache"]}
        live = buckets["live"]
        self.assertEqual((live["cache_token_numerator"], live["cache_token_denominator"]), (12, 60))
        self.assertEqual((live["cost_known_calls"], live["cost_unknown_calls"]), (1, 1))
        self.assertEqual((live["cost_source_known_calls"], live["price_source_known_calls"]), (1, 1))
        self.assertEqual(live["known_cost_usd"], 0.002)
        self.assertIsNone(buckets["fixture"]["known_cost_usd"])

    def test_cli_keeps_simulation_and_history_separate_without_output_content(self):
        with RecyclableTemporaryDirectory() as directory:
            root = Path(directory)
            cases = []
            for key, simulated in (("T01", False), ("T02", True)):
                cases.extend([
                    event(key, "ingress", 10),
                    event(key, "received", 22, purpose="answer", medium="text", simulated=simulated,
                          message_id="private-message-id", content="private message"),
                    event(key, "end", 23, expectation="text"),
                ])
            for filename in ("baseline.jsonl", "candidate.jsonl"):
                (root / filename).write_text("\n".join(map(json.dumps, cases)), encoding="utf8")
            (root / "manifest.json").write_text(json.dumps({"cases": [
                dict(case_id="T01", source="history", cohort="history"),
                dict(case_id="T02", source="wechat", cohort="sample"),
            ]}), encoding="utf8")
            with contextlib.redirect_stdout(io.StringIO()) as console:
                main(["--baseline", str(root / "baseline.jsonl"), "--candidate", str(root / "candidate.jsonl"),
                      "--manifest", str(root / "manifest.json"), "--out", str(root / "out")])
            payload = (root / "out" / "report.json").read_text(encoding="utf8")
            table = (root / "out" / "paired.tsv").read_text(encoding="utf8")
            self.assertNotIn("private", payload + table)
            report = json.loads(payload)
            self.assertEqual([(r["source"], r["cohort"]) for r in report["summary"]["baseline"]],
                             [("history", "history"), ("offline", "sample")])
            self.assertEqual(report["pairs"][0]["first_answer_delta_ms"], 0)
            self.assertIn("2", console.getvalue())


if __name__ == "__main__":
    unittest.main()
