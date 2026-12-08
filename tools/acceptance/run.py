"""用同一份冻结语料回放两版代码，核对路由并汇总测试发送回执。"""

import argparse
from collections import defaultdict
import csv
from dataclasses import asdict
from hashlib import sha256
import io
import json
from math import ceil, isfinite
from pathlib import Path
import subprocess
import sys
from time import monotonic

from tools.acceptance.gateway import add_route_options, reconcile_billing, route_from_args
from tools.acceptance.replay import read_cases, write_json
from tools.acceptance.report import build_report, quantiles, read_events, write_report


ROOT = Path(__file__).resolve().parents[2]
SIDES = ("baseline", "candidate")


def schedule(cases, batch_size):
    by_cohort = defaultdict(list)
    for case in cases:
        by_cohort[case["cohort"]].append(case)
    for cohort, group in by_cohort.items():
        split = (len(group) // 2 // batch_size) * batch_size
        blocks = (group[:split], group[split:]) if split else (group,)
        for index, block in enumerate(blocks, 1):
            order = SIDES if index == 1 else SIDES[::-1]
            yield cohort, index, block, order


def route_audit(events_by_side, route):
    summaries = {}
    accounts = set()
    effective = set()
    judge_models = set()
    for side, events in events_by_side.items():
        calls = [e for e in events if e["kind"] == "model" and e.get("pinned_route")]
        success = [e for e in calls if e.get("status") == "ok"]
        confirmed = [e for e in success if route.verified(e)]
        missing = sorted({e["case_id"] for e in calls if e.get("route_mismatch")
                          or (e.get("status") == "ok" and not route.verified(e))})
        accounts.update(e["provider_account_key"] for e in confirmed if e.get("provider_account_key"))
        effective.update((e.get("reasoning_effort"), e.get("tier_sent")) for e in confirmed)
        judge_models.update(e["served_model"] for e in events if e["kind"] == "model" and not e.get("pinned_route")
                            and e.get("status") == "ok" and e.get("served_model"))
        summaries[side] = dict(successful=len(success), verified=len(confirmed), unverified_cases=missing,
                               failed_calls=sum(e.get("status") != "ok" for e in calls),
                               account_evidence=sum(bool(e.get("provider_account_key")) for e in confirmed))
    valid = (all(s["verified"] > 0 and not s["unverified_cases"] for s in summaries.values())
             and len(accounts) <= 1 and len(effective) == 1 and len(judge_models) <= 1)
    return dict(valid=valid, fixed_route=asdict(route), sides=summaries, known_account_count=len(accounts),
                judge_models=sorted(judge_models))


def run_legs(args, cases):
    output = args.out
    sources = {side: getattr(args, side) for side in SIDES}
    events = {side: [] for side in SIDES}
    provenance = []
    for cohort, block, group, order in schedule(cases, args.batch_size):
        part = f"{cohort}-{block}"
        manifest = output / f"{part}.json"
        write_json(manifest, dict(schema=1, cases=group))
        expected = {case["case_id"] for case in group}
        for side in order:
            label = f"{part}-{side}"
            leg = output / label
            command = [sys.executable, "-B", "-X", "utf8", "-m", "tools.acceptance.replay",
                       "--source", str(sources[side]), "--manifest", str(manifest), "--out", str(leg),
                       "--limit", str(len(group)), "--batch-size", str(args.batch_size), "--timeout", str(args.timeout)]
            if args.gateway_config:
                command.extend(("--gateway-config", str(args.gateway_config), "--fixed-model", args.route.model))
                if args.route.effort:
                    command.extend(("--reasoning-effort", args.route.effort))
                if args.route.tier:
                    command.extend(("--service-tier", args.route.tier))
            else:
                command.append("--recorded-response")
            if args.local_voice:
                command.append("--local-voice")
            if args.song_catalog:
                command.extend(("--song-catalog", str(args.song_catalog)))
            print(f"回放 {label}，{len(group)} 条", flush=True)
            log = output / f"{label}.log"
            with log.open("x", encoding="utf-8") as stream:
                result = subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
            if result.returncode:
                raise RuntimeError(f"回放进程退出码 {result.returncode}，详见 {log}")
            by_case = read_events(leg / "events.jsonl")
            if (set(by_case) != expected
                    or any(sum(e["kind"] == "end" for e in case_events) != 1 for case_events in by_case.values())):
                raise RuntimeError(f"回放结果缺少案例终点，详见 {leg}")
            events[side].extend(e for group in by_case.values() for e in group)
            provenance.append(dict(leg=label, **json.loads((leg / "run.json").read_text(encoding="utf-8"))))
    return events, provenance


def billing_rows(elapsed):
    export = subprocess.run(["magpie", "usage", "--csv", "--last", f"{ceil(elapsed / 60) + 5}m"],
                            capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
    return list(csv.DictReader(io.StringIO(export.stdout)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "candidate", "manifest", "out"):
        parser.add_argument(f"--{name}", type=lambda path: Path(path).resolve(), required=True)
    parser.add_argument("--cohort", action="append", choices=("sample", "history"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--batch-size", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=240)
    parser.add_argument("--local-voice", action="store_true")
    parser.add_argument("--song-catalog", type=lambda path: Path(path).resolve())
    model = parser.add_mutually_exclusive_group(required=True)
    model.add_argument("--gateway-config", type=lambda path: Path(path).resolve())
    model.add_argument("--recorded-response", action="store_true")
    add_route_options(parser)
    args = parser.parse_args(argv)
    args.route = route_from_args(parser, args)
    if args.gateway_config and args.route is None:
        parser.error("真实模型对比须指定 --fixed-model 或 --codex-fast")
    if args.batch_size < 1 or (args.limit is not None and args.limit < 1) or not isfinite(args.timeout) or args.timeout <= 0:
        parser.error("样本数、并发数量和等待上限须为正数")
    cases = [c for c in read_cases(args.manifest, None) if not args.cohort or c["cohort"] in args.cohort][:args.limit]
    if not cases:
        parser.error("没有选到案例")
    args.out.mkdir(parents=True, exist_ok=False)
    started = monotonic()
    events, provenance = run_legs(args, cases)
    audit = None
    if args.route:
        ledger_error = None
        try:
            ledger = billing_rows(monotonic() - started)
        except (OSError, subprocess.SubprocessError) as exc:
            ledger = []
            ledger_error = type(exc).__name__
        first = len(events["baseline"])
        measured = list(reconcile_billing(events["baseline"] + events["candidate"], ledger))
        events = {"baseline": measured[:first], "candidate": measured[first:]}
        audit = route_audit(events, args.route)
        if ledger_error:
            audit["ledger_error"] = ledger_error
    groups = {side: defaultdict(list) for side in SIDES}
    for side, rows in events.items():
        for row in rows:
            groups[side][row["case_id"]].append(row)
    report = build_report(groups["baseline"], groups["candidate"], {c["case_id"]: c for c in cases})
    report.update(measurement="测试入站到隔离收件端发送确认", route_audit=audit, runs=provenance,
                  manifest_sha256=sha256(args.manifest.read_bytes()).hexdigest())
    if audit is not None and not audit["valid"]:
        for pair in report["pairs"]:
            pair.update(comparable=False, first_answer_delta_ms=None, final_answer_delta_ms=None)
    else:
        received = defaultdict(list)
        for pair in report["pairs"]:
            if all(pair[side]["first_backend_answer_ms"] is not None
                   and pair[side]["answer_correct"] is not False for side in SIDES):
                received[pair["baseline"]["cohort"]].append(pair)
        report["paired_confirmations"] = {
            cohort: {side: dict(first_ms=quantiles(p[side]["first_backend_answer_ms"] for p in pairs),
                                last_ms=quantiles(p[side]["last_submission_ms"] for p in pairs)) for side in SIDES}
            for cohort, pairs in received.items()}
    target = args.out / "report"
    write_report(report, target)
    if audit is not None and not audit["valid"]:
        parser.exit(2, f"路由核验失败，已保存逐条记录供排查。{target}\n")
    print(f"已完成 {len(cases)} 条双版本回放。报告位于 {target}")


if __name__ == "__main__":
    main()
