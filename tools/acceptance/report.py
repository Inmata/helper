"""Read-only aggregation of paired helper acceptance event streams."""
import argparse
from collections import Counter, defaultdict
import csv
import json
from math import ceil, fsum, isfinite
from pathlib import Path
from statistics import median


def read_events(path):
    cases = defaultdict(list)
    with path.open(encoding="utf-8-sig") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            event = json.loads(line)
            if (not isinstance(event, dict) or not isinstance(event.get("case_id"), str)
                    or not event["case_id"].strip()):
                raise ValueError(f"{path}:{line_number}: 缺少有效 case_id")
            cases[event["case_id"]].append(event)
    return cases


def count_value(*values):
    return next((value for value in values if type(value) is int and value >= 0), None)


def record(value):
    return value if isinstance(value, dict) else {}


def normalize_usage(payload):
    usage = record(payload.get("usage", payload))
    gemini = record(payload.get("usageMetadata") or usage.get("usageMetadata"))
    if not gemini and ("promptTokenCount" in usage or "cachedContentTokenCount" in usage):
        gemini = usage
    if gemini:
        return dict(input_tokens=count_value(gemini.get("promptTokenCount")),
                    output_tokens=count_value(gemini.get("candidatesTokenCount")),
                    cache_read_tokens=count_value(gemini.get("cachedContentTokenCount")),
                    cache_write_tokens=None, usage_format="gemini")

    details = record(usage.get("prompt_tokens_details") or usage.get("input_tokens_details"))
    read = count_value(details.get("cached_tokens"), usage.get("prompt_cache_hit_tokens"),
                       usage.get("cache_read_input_tokens"), usage.get("cache_read_tokens"))
    write = count_value(details.get("cache_write_tokens"), details.get("cache_creation_tokens"),
                        usage.get("cache_creation_input_tokens"), usage.get("cache_write_tokens"))
    total = count_value(usage.get("prompt_tokens"), usage.get("input_tokens"))
    if "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage:
        scheme = "anthropic"
        total = total + (read or 0) + (write or 0) if total is not None else None
    elif "prompt_cache_hit_tokens" in usage or "prompt_cache_miss_tokens" in usage:
        scheme = "deepseek"
        miss = count_value(usage.get("prompt_cache_miss_tokens"))
        if total is None and read is not None and miss is not None:
            total = read + miss
    elif details or "prompt_tokens" in usage:
        scheme = "openai-compatible"
    else:
        scheme = "generic" if total is not None or read is not None else None
    return dict(input_tokens=total, output_tokens=count_value(usage.get("completion_tokens"),
                usage.get("output_tokens")), cache_read_tokens=read, cache_write_tokens=write,
                usage_format=scheme)


def model_call(event, source):
    payload = record(event.get("usage"))
    usage = normalize_usage({"usage": payload, "usageMetadata": event.get("usageMetadata")})
    declared = event.get("usage_source")
    if event.get("fixture") is True or declared == "fixture":
        evidence = "fixture"
    elif source == "history" or declared in ("stored", "gateway", "history"):
        evidence = "stored"
    elif event.get("fixture") is False or declared in ("live", "response", "response.usage"):
        evidence = "live"
    else:
        evidence = "unspecified"
    amount = event.get("cost_usd", event.get("calculated_cost_usd"))
    if type(amount) not in (int, float) or amount < 0 or not isfinite(amount):
        amount = None
    return dict(model=event.get("model"), provider=event.get("provider"),
                served_model=event.get("served_model") or event.get("response_model") or payload.get("model"),
                reasoning_effort=event.get("reasoning_effort"), requested_tier=event.get("requested_tier"),
                tier_sent=event.get("tier_sent"), tier_served=event.get("tier_served"),
                gateway_tries=event.get("gateway_tries"),
                purpose=event.get("purpose"), evidence=evidence, usage_source=declared,
                response_id=event.get("response_id"), start_ns=event.get("start_ns"),
                end_ns=event.get("at_ns"), status=event.get("status"), error=event.get("error"),
                attempt=event.get("attempt"), attempt_kind=event.get("attempt_kind"), phase=event.get("phase"),
                helper_session_reused=event.get("helper_session_reused"),
                accounting_scope=event.get("accounting_scope"),
                usage_present=any(usage[key] is not None for key in ("input_tokens", "output_tokens",
                                  "cache_read_tokens", "cache_write_tokens")), cost_usd=amount,
                cost_source=event.get("cost_source"), price_source=event.get("price_source"), **usage)


def sum_or_none(numbers):
    return sum(numbers) if numbers else None


def cache_summary(calls):
    known_input = [c["input_tokens"] for c in calls if c["input_tokens"] is not None]
    known_cache = [c["cache_read_tokens"] for c in calls if c["cache_read_tokens"] is not None]
    write = [c["cache_write_tokens"] for c in calls if c["cache_write_tokens"] is not None]
    both = [c for c in calls if c["cache_read_tokens"] is not None and c["input_tokens"] is not None]
    paired = [c for c in both if c["cache_read_tokens"] <= c["input_tokens"]]
    denominator = sum_or_none([c["input_tokens"] for c in paired])
    numerator = sum_or_none([c["cache_read_tokens"] for c in paired])
    hits = sum(tokens > 0 for tokens in known_cache)
    priced = [c for c in calls if c["cost_usd"] is not None]
    return dict(calls=len(calls), input_known_calls=len(known_input), input_tokens=sum_or_none(known_input),
                cache_known_calls=len(known_cache), cache_unknown_calls=len(calls) - len(known_cache),
                cache_read_tokens=sum_or_none(known_cache), cache_write_known_calls=len(write),
                cache_write_tokens=sum_or_none(write), cache_hit_calls=hits,
                cache_call_rate=hits / len(known_cache) if known_cache else None,
                paired_calls=len(paired), inconsistent_calls=len(both) - len(paired),
                cache_token_numerator=numerator, cache_token_denominator=denominator,
                cache_token_rate=numerator / denominator if denominator else None,
                known_uncached_input_tokens=denominator - numerator if denominator is not None else None,
                uncached_input_unknown_calls=len(calls) - len(paired),
                uncached_input_tokens=(denominator - numerator
                                       if paired and len(paired) == len(calls) else None),
                cost_known_calls=len(priced), cost_unknown_calls=len(calls) - len(priced),
                known_cost_usd=fsum(c["cost_usd"] for c in priced) if priced else None,
                cost_source_known_calls=sum(bool(c["cost_source"]) for c in priced),
                price_source_known_calls=sum(bool(c["price_source"]) for c in priced))


def cache_groups(calls):
    groups = defaultdict(list)
    keys = ("evidence", "provider", "model", "served_model", "purpose")
    for call in calls:
        groups[tuple(call[key] for key in keys)].append(call)
    return [dict(zip(keys, key), **cache_summary(group))
            for key, group in sorted(groups.items(), key=lambda item: str(item[0]))]


def account_calls(calls):
    foreground = []
    background = []
    for call in calls:
        if call["accounting_scope"] == "background_memory":
            background.append(call)
        else:
            foreground.append(call)
    return {
        "foreground": cache_summary(foreground),
        "background_memory": cache_summary(background),
        "preparation": cache_summary([call for call in foreground if call["phase"] == "preparation" or call["attempt_kind"] == "preparation"]),
        "failures": cache_summary([call for call in foreground if call["error"]
                                   or call["status"] in ("failed", "blocked")]),
        "retries": cache_summary([call for call in foreground if call["attempt_kind"] == "retry"]),
        "fallbacks": cache_summary([call for call in foreground if call["attempt_kind"] == "fallback"]),
    }


def union_ns(intervals):
    total = 0
    end = 0
    for start, stop in sorted(intervals):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total


def elapsed_ms(start, stop):
    return (stop - start) / 1e6 if start is not None and stop is not None else None


def coverage(events, start, stop):
    if start is None or stop is None:
        return None
    spans = defaultdict(list)
    for event in events:
        if event["kind"] not in ("stage", "model"):
            continue
        begin = event.get("start_ns")
        if type(begin) is not int or begin > event["at_ns"]:
            continue
        left, right = max(start, begin), min(stop, event["at_ns"])
        if left < right:
            name = event.get("stage") or event["kind"]
            spans[name].append((left, right))
    covered = union_ns(span for intervals in spans.values() for span in intervals)
    return dict(covered_ms=covered / 1e6, unlocated_ms=(stop - start - covered) / 1e6,
                stage_ms={name: union_ns(intervals) / 1e6 for name, intervals in sorted(spans.items())})


def expectation_met(expected, answers):
    if isinstance(expected, int) and not isinstance(expected, bool):
        return len(answers) == expected
    if expected == "silence":
        return not answers
    if not answers:
        return False
    if expected == "answer" or expected is None:
        return True
    if isinstance(expected, str):
        expected = [expected.removeprefix("media:")]
    if isinstance(expected, list):
        return [event.get("medium") for event in answers] == expected
    return False


def analyze_case(events, plan):
    gaps = []
    valid = []
    for event in events:
        if (type(event.get("at_ns")) is int and event["at_ns"] >= 0
                and event.get("kind") in ("ingress", "end", "progress", "submitted",
                                         "receipt_unknown", "received", "stage", "model")):
            valid.append(event)
        else:
            gaps.append("invalid_event")
    valid.sort(key=lambda event: event["at_ns"])
    starts = [event for event in valid if event["kind"] == "ingress"]
    ends = [event for event in valid if event["kind"] == "end"]
    for name, entries in (("ingress", starts), ("end", ends)):
        if len(entries) != 1:
            gaps.append(("missing_" if not entries else "duplicate_") + name)
    opening = starts[0] if len(starts) == 1 else {}
    closing = ends[0] if len(ends) == 1 else {}
    start, end = opening.get("at_ns"), closing.get("at_ns")
    if start is not None and end is not None and end < start:
        gaps.append("end_before_ingress")
    has_window = start is not None and end is not None and start <= end
    source = closing.get("source", opening.get("source", plan.get("source", "offline")))
    cohort = closing.get("cohort", opening.get("cohort", plan.get("cohort", "sample")))
    if any(event.get("simulated") is True for event in valid):
        source = "offline"
    if source not in ("offline", "history", "wechat"):
        source = "unknown"
        gaps.append("unknown_source")
    if cohort not in ("sample", "history"):
        cohort = "unknown"
        gaps.append("unknown_cohort")
    calls = [model_call(event, source) for event in valid if event["kind"] == "model"]
    expected = closing.get("expectation", plan.get("expectation"))
    reported_status = closing.get("status")
    in_window = [event for event in valid if start <= event["at_ns"] <= end] if has_window else []
    confirmed = [event for event in in_window if event["kind"] == "received"
                 and event.get("verified") is not False]
    answers = [event for event in confirmed if event.get("purpose") == "answer"]
    progress = [event for event in confirmed if event.get("purpose") == "progress"]
    progress_signal = [event for event in in_window if event["kind"] == "progress"]
    submitted = [event for event in in_window if event["kind"] == "submitted"
                 and event.get("purpose") == "answer"
                 and event.get("verified") is not False
                 and event.get("status") in (None, "ok", "success", "submitted", "confirmed")]
    unknown = [event for event in in_window if event["kind"] == "receipt_unknown"]
    unverified = [event for event in in_window if event["kind"] == "received"
                  and event.get("verified") is False]
    late = sum(event["kind"] == "received" and event["at_ns"] > end for event in valid) if end is not None else 0
    matching_medium = expected.removeprefix("media:") if isinstance(expected, str) else None
    first_candidates = [event for event in answers if event.get("medium") == matching_medium] \
        if matching_medium in ("text", "voice", "image") else answers
    first = first_candidates[0]["at_ns"] if first_candidates else None
    first_observed = answers[0]["at_ns"] if answers else None
    latest = answers[-1]["at_ns"] if answers else None
    matches = expectation_met(expected, answers) and not (expected == "silence" and (submitted or unknown))
    if reported_status == "blocked":
        state = "blocked"
    elif gaps:
        state = "evidence_gap"
    elif reported_status not in (None, "ok", "pass", "passed", "success", "complete", "completed") \
            and not (source == "history" and reported_status in ("submitted", "backend_only", "receipt_unknown")):
        state = "failed"
    elif matches:
        state = "passed"
    elif answers:
        state = "expectation_mismatch"
    elif source == "history":
        state = "backend_only" if submitted else "receiver_evidence_missing"
    elif submitted or unknown or unverified:
        state = "receipt_unknown"
    elif progress or progress_signal:
        state = "progress_only"
    else:
        state = "no_answer"
    if source == "history" and not answers and expected != "silence":
        gaps.append("missing_receiver_confirmation")
    final = latest if state == "passed" else None
    first_submission = submitted[0]["at_ns"] if submitted else None
    last_submission = submitted[-1]["at_ns"] if submitted else None
    text_check = {key: closing[key] for key in ("text_matches_fixture", "historical_text_parts",
                                                "actual_text_parts", "historical_answer_roles_known")
                  if key in closing}
    correctness = closing.get("answer_correct", plan.get("answer_correct"))
    if correctness is None:
        correctness = text_check.get("text_matches_fixture")
    if type(correctness) is not bool:
        correctness = None
    return dict(source=source, cohort=cohort, expectation=expected, reported_status=reported_status,
                answer_correct=correctness,
                reasons=closing.get("reasons", []), text_check=text_check, state=state, gaps=sorted(set(gaps)),
                ingress_ns=start, end_ns=end,
                first_answer_ns=first, final_answer_ns=final,
                first_submission_ns=first_submission, last_submission_ns=last_submission,
                first_progress_ms=elapsed_ms(start, progress[0]["at_ns"] if progress else None),
                first_progress_signal_ms=elapsed_ms(start, progress_signal[0]["at_ns"] if progress_signal else None),
                first_answer_ms=elapsed_ms(start, first), final_answer_ms=elapsed_ms(start, final),
                first_observed_answer_ms=elapsed_ms(start, first_observed),
                first_backend_answer_ms=elapsed_ms(start, first_submission),
                last_answer_ms=elapsed_ms(start, latest),
                last_submission_ms=elapsed_ms(start, last_submission),
                observed_ms=elapsed_ms(start, end) if has_window else None,
                confirmed_answers=len(answers), unknown_receipts=len(unknown), unverified_receipts=len(unverified),
                late_receipts=late, first_answer_coverage=coverage(valid, start, first),
                final_answer_coverage=coverage(valid, start, final),
                calls=calls, model_cache=cache_groups(calls), accounting=account_calls(calls),
                preparation_coverage=coverage(valid, start, min(
                    (call["start_ns"] for call in calls if call["purpose"] == "写回复"
                     and type(call["start_ns"]) is int and start is not None and call["start_ns"] >= start),
                    default=None)))


def quantiles(values):
    ordered = sorted(value for value in values if value is not None)
    return dict(n=len(ordered), p50=median(ordered), p90=ordered[ceil(.90 * len(ordered)) - 1], p95=ordered[ceil(.95 * len(ordered)) - 1],
                worst=ordered[-1]) if ordered else dict(n=0, p50=None, p90=None, p95=None, worst=None)


def variant_summary(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["source"], row["cohort"]].append(row)
    reports = []
    for (source, cohort), group in sorted(groups.items()):
        passed = [row for row in group if row["state"] == "passed"]
        calls = [call for row in group for call in row["calls"]]
        reports.append(dict(source=source, cohort=cohort, total=len(group), passed=len(passed),
                            states=dict(sorted(Counter(row["state"] for row in group).items())),
                            first_progress_ms=quantiles(row["first_progress_ms"] for row in group),
                            first_backend_answer_ms=quantiles(row["first_backend_answer_ms"] for row in group),
                            first_answer_ms=quantiles(row["first_answer_ms"] for row in passed),
                            final_answer_ms=quantiles(row["final_answer_ms"] for row in passed),
                            model_cache=cache_groups(calls), accounting=account_calls(calls),
                            correct_answer_accounting=account_calls([
                                call for row in passed if row["answer_correct"] is True for call in row["calls"]
                            ]),
                            answer_correct=sum(row["answer_correct"] is True for row in group),
                            answer_incorrect=sum(row["answer_correct"] is False for row in group),
                            answer_correctness_unknown=sum(row["answer_correct"] is None for row in group)))
    return reports


def build_report(baseline, candidate, manifest=None):
    manifest = manifest or {}
    pairs = []
    for case_id in sorted(baseline.keys() | candidate.keys() | manifest.keys()):
        before = analyze_case(baseline.get(case_id, []), manifest.get(case_id, {}))
        after = analyze_case(candidate.get(case_id, []), manifest.get(case_id, {}))
        comparable = (before["state"] == after["state"] == "passed"
                      and False not in (before["answer_correct"], after["answer_correct"])
                      and before["source"] == after["source"] and before["cohort"] == after["cohort"])
        first_before, first_after = before["first_answer_ms"], after["first_answer_ms"]
        final_before, final_after = before["final_answer_ms"], after["final_answer_ms"]
        pairs.append(dict(case_id=case_id, baseline=before, candidate=after, comparable=comparable,
                          first_answer_delta_ms=first_after - first_before if comparable
                          and first_before is not None and first_after is not None else None,
                          final_answer_delta_ms=final_after - final_before if comparable
                          and final_before is not None and final_after is not None else None))
    return dict(pairs=pairs, summary={variant: variant_summary([pair[variant] for pair in pairs])
                                    for variant in ("baseline", "candidate")})


def read_manifest(path):
    if path is None:
        return {}
    records = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(records, dict) and "cases" in records:
        records = records["cases"]
    if isinstance(records, list):
        return {item["case_id"]: item for item in records}
    return records


def write_report(report, output):
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf-8")
    fields = ("source", "cohort", "state", "ingress_ns", "first_answer_ns", "final_answer_ns", "end_ns",
              "first_submission_ns", "last_submission_ns", "first_progress_ms",
              "first_answer_ms", "final_answer_ms", "first_observed_answer_ms", "last_answer_ms",
              "first_backend_answer_ms", "last_submission_ms",
              "unknown_receipts", "gaps", "reasons")
    with (output / "paired.tsv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow(["case_id", *[f"{side}_{field}" for side in ("baseline", "candidate")
                                      for field in fields], "first_answer_delta_ms", "final_answer_delta_ms"])
        for pair in report["pairs"]:
            values = [pair[side][field] for side in ("baseline", "candidate") for field in fields]
            writer.writerow([pair["case_id"], *[",".join(value) if isinstance(value, list) else value
                                                for value in values], pair["first_answer_delta_ms"],
                             pair["final_answer_delta_ms"]])


def main(argv=None):
    parser = argparse.ArgumentParser(description="汇总两组验收事件，逐条配对耗时与缓存证据。")
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args(argv)
    report = build_report(read_events(args.baseline), read_events(args.candidate),
                          read_manifest(args.manifest))
    write_report(report, args.out)
    for side, title in (("baseline", "基线"), ("candidate", "候选")):
        for group in report["summary"][side]:
            values = group["first_answer_ms"]
            print(f"{title} {group['source']}/{group['cohort']} 通过 {group['passed']}/{group['total']}，"
                  f"首答样本 {values['n']}，P50/P95/最大毫秒 "
                  f"{values['p50']}/{values['p95']}/{values['worst']}")
    print(f"已配对 {len(report['pairs'])} 条，详见 report.json 和 paired.tsv。")


if __name__ == "__main__":
    main()
