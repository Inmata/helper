"""Convert local backend timing traces to redacted acceptance events."""

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from wxbot_framework.integrations.reply_measure import usage_metadata


TRACE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} )?"
    r"INFO \[wxbot_framework\.integrations\.reply_measure\] 回复性能 (\{.*\})\s*$"
)
RESTART = re.compile(r"^\d{4}-\d{2}-\d{2} .* INFO \[Bot\] 框架已启动；")
CASE_ID = re.compile(r"[RH][0-9]{2,4}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
STAGES = frozenset({
    "排队", "插件开始执行", "理解问题", "理解新条件", "看图", "查群聊资料", "确认取材范围",
    "查已核实的纠错", "核对纠错来源", "联网查资料", "写回复", "核对回复", "合成语音",
    "准备发送文字", "判断语音偏好", "理解这句在接什么", "整理绘图要求", "组织回答", "核对上下文", "检索资料",
})


def timestamp(value):
    return type(value) is int and value >= 0


def known(value, choices):
    return isinstance(value, str) and value in choices


def redacted_event(row):
    kind = row.get("kind")
    logged = row["mono_ns"]
    if kind == "ingress":
        start = row.get("start_ns")
        if timestamp(start) and start <= logged:
            return dict(kind="ingress", at_ns=start)
    elif kind == "backend_receipt":
        status, boundary = row.get("status"), row.get("boundary_ns")
        if not timestamp(boundary) or boundary > logged:
            return None
        if status == "submitted":
            event = dict(kind="submitted", at_ns=boundary, status=status)
        elif status == "unconfirmed":
            event = dict(kind="receipt_unknown", at_ns=boundary, status=status)
        else:
            return None
        for key, choices in (("purpose", ("answer", "progress", "status")),
                             ("medium", ("text", "voice", "image"))):
            if known(row.get(key), choices):
                event[key] = row[key]
        if row.get("late") is True:
            event["late"] = True
        return event
    elif kind in ("stage", "model"):
        event = dict(kind=kind, at_ns=logged)
        start = row.get("start_ns")
        if timestamp(start) and start <= logged:
            event["start_ns"] = start
        if kind == "stage":
            if known(row.get("stage"), STAGES):
                event["stage"] = row["stage"]
        else:
            event.update(usage_metadata({key: row.get(key) for key in ("usage", "usageMetadata")}))
            for key in ("provider", "model", "response_model"):
                value = row.get(key)
                if isinstance(value, str) and LABEL.fullmatch(value) and "://" not in value:
                    event[key] = value
            if known(row.get("purpose"), STAGES):
                event["purpose"] = row["purpose"]
        return event
    return None


def convert(log, manifest):
    if manifest.get("schema") != 1:
        raise ValueError("需要第 1 版验收清单。")
    by_source = defaultdict(list)
    for case in manifest["cases"]:
        case_id = case.get("case_id")
        if not isinstance(case_id, str) or not CASE_ID.fullmatch(case_id) or not known(
            case.get("cohort"), ("sample", "history")
        ):
            raise ValueError("验收清单含无效的脱敏案例编号或分组。")
        by_source[case["source_id"]].append((case_id, case["cohort"]))

    events = defaultdict(list)
    watermark = {}
    epoch = 0
    anchor = None
    for line in log:
        if RESTART.match(line):
            epoch += 1
            anchor = None
            continue
        match = TRACE.match(line)
        if not match:
            continue
        try:
            row = json.loads(match[1])
        except json.JSONDecodeError:
            continue
        wall, mono = row.get("utc_ns"), row.get("mono_ns")
        if not timestamp(wall) or not timestamp(mono):
            continue
        offset = wall - mono
        # Samples may be written slightly out of order by different threads.
        if anchor is not None and abs(offset - anchor) > 1_000_000_000:
            epoch += 1
            anchor = None
        if anchor is None:
            anchor = offset
        watermark[epoch] = max(mono, watermark.get(epoch, 0))
        source_id = row.get("source_id")
        if type(source_id) is int and source_id in by_source:
            events[source_id].append((epoch, row, redacted_event(row)))

    for source_id, cases in by_source.items():
        rows = events[source_id]
        starts = [(epoch, event) for epoch, _, event in rows if event and event["kind"] == "ingress"]
        signal = starts[0] if len(starts) == 1 else None
        segments = {epoch for epoch, _, _ in rows}
        if signal is None and len(segments) > 1:
            visible = [event for _, event in starts]
        else:
            visible = [event for epoch, _, event in rows if event and (
                signal is None or (epoch == signal[0] and event["at_ns"] >= signal[1]["at_ns"])
            )]
        closes = [(epoch, row) for epoch, row, _ in rows if row.get("kind") == "turn_closed"]
        if signal is not None and len(closes) == 1:
            segment, close = closes[0]
            closed_at = close["mono_ns"]
            latest_receipt = max((event["at_ns"] for event in visible if
                                  event["kind"] in ("submitted", "receipt_unknown")), default=closed_at)
            end = max(closed_at, latest_receipt)
            if (segment == signal[0] and close.get("interrupted") is not True
                    and type(close.get("submitted")) is bool and len(segments) == 1
                    and closed_at >= signal[1]["at_ns"] and watermark[segment] > end):
                visible.append(dict(kind="end", at_ns=end))
        for case_id, cohort in cases:
            for event in sorted(visible, key=lambda item: item["at_ns"]):
                yield dict(source="history", case_id=case_id, cohort=cohort, **event)


def main(argv=None):
    parser = argparse.ArgumentParser(description="将后台时序日志转换成已脱敏的验收事件")
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.out.exists():
        parser.exit(2, "输出文件已存在，未覆盖。\n")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    with args.log.open(encoding="utf-8-sig", errors="replace") as log:
        events = list(convert(log, manifest))
    try:
        descriptor = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        parser.exit(2, "输出文件已存在，未覆盖。\n")
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        for event in events:
            output.write(json.dumps(event, ensure_ascii=False) + "\n")
    print(f"已转换 {len(events)} 条脱敏后台事件")


if __name__ == "__main__":
    main()
