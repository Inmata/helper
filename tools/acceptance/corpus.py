"""Freeze private offline replay inputs from the admitted-request log and SQLite."""

import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from wxbot_framework.commands import is_control


LOG_ZONE = timezone(timedelta(hours=8))
ADMISSION = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"INFO \[wxbot_framework\.conversation\.reply_wait\] 艾特受理：消息=(\d+)(?=\s|$)"
)


def admitted_requests(log_path, day):
    admitted = {}
    prefix = day.isoformat()
    with log_path.open(encoding="utf-8-sig", errors="replace") as log:
        for line in log:
            if line.startswith(prefix) and (match := ADMISSION.match(line)):
                stamp = datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S,%f")
                admitted.setdefault(int(match[2]), stamp.replace(tzinfo=LOG_ZONE).isoformat())
    return admitted


def recent_snapshot(db, source):
    arrived = datetime.fromisoformat(source["received_at"])
    recent = []
    # Use Julian time to prune by the room/time anchor, then preserve full timestamp precision.
    rows = db.execute(
        """SELECT id AS source_id,sender_id AS sender,text,received_at,is_self,bot_generated,
                  context_message_id,context_kind,reply_to,julianday(received_at) AS clock
           FROM messages
           WHERE account=? AND room=? AND id<? AND julianday(received_at)<=julianday(?)
           ORDER BY clock DESC,id DESC""",
        (source["account"], source["room"], source["id"], source["received_at"]),
    )
    for row in rows:
        if len(recent) >= 40 and row["clock"] < recent[-1][1]["clock"]:
            break
        stamp = datetime.fromisoformat(row["received_at"])
        if stamp <= arrived:
            recent.append((stamp, row))
    recent.sort(key=lambda item: (item[0], item[1]["source_id"]))
    return [{key: row[key] for key in row.keys() if key != "clock"} for _, row in recent[-40:]]


def load_case(db, source, *, case_id, cohort, admitted_at, runtime_root):
    scope = source["account"], source["room"], source["id"]
    receipts = [dict(row) for row in db.execute(
        """SELECT id,kind,status,output,created_at,generation,revision FROM reply_receipts
           WHERE account=? AND room=? AND source_id=? ORDER BY id""", scope
    )]
    case = {
        "case_id": case_id,
        "cohort": cohort,
        "source_id": source["id"],
        "arrived_at": source["received_at"],
        "admitted_at": admitted_at,
        "account": source["account"],
        "room": source["room"],
        "sender": source["sender_id"],
        "body": source["text"],
        "mode": "mention" if admitted_at or not is_control(source["text"]) else "command",
        "receipts": receipts,
        "snapshot": recent_snapshot(db, source),
        "context_message_id": source["context_message_id"] or "",
        "context_kind": source["context_kind"] or "",
        "reply_to": source["reply_to"] or 0,
        "quote_envelope_available": False,
    }
    if any(row["kind"] == "image" and row["status"] == "submitted" for row in receipts):
        for row in db.execute(
            """SELECT s.path FROM sent_images s
               JOIN reply_receipts r ON r.account=s.account AND r.room=s.room
                   AND r.source_id=s.source_id AND r.output=s.md5
               WHERE s.account=? AND s.room=? AND s.source_id=?
                   AND r.kind='image' AND r.status='submitted' ORDER BY r.id""", scope
        ):
            path = runtime_root / row["path"]
            if path.is_file():
                case["image_path"] = str(path.resolve())
                break
    return case


def build_manifest(db_path, log_path, *, day, count=50, seed=0, history_ids=()):
    history_ids = tuple(dict.fromkeys(history_ids))
    admitted = admitted_requests(log_path, day)
    cases = []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        sources = {}
        for source_id in sorted(admitted.keys() | set(history_ids)):
            row = db.execute(
                """SELECT id,account,room,sender_id,text,received_at,context_message_id,context_kind,reply_to
                   FROM messages WHERE id=? AND is_self=0 AND bot_generated=0""", (source_id,)
            ).fetchone()
            if row:
                sources[source_id] = row
        pool = sorted(admitted.keys() & sources.keys())
        if not 0 <= count <= len(pool):
            raise ValueError(f"所需抽样数为 {count}，可匹配受理池共 {len(pool)} 条")
        sampled = sorted(random.Random(seed).sample(pool, count),
                         key=lambda source_id: (datetime.fromisoformat(sources[source_id]["received_at"]), source_id))
        for cohort, prefix, selected in (("sample", "R", sampled), ("history", "H", history_ids)):
            for index, source_id in enumerate(selected, 1):
                if source_id in sources:
                    cases.append(load_case(db, sources[source_id], case_id=f"{prefix}{index:02}",
                                           cohort=cohort, admitted_at=admitted.get(source_id),
                                           runtime_root=db_path.resolve().parent.parent))
    return {
        "schema": 1,
        "date": day.isoformat(),
        "seed": seed,
        "admitted_count": len(admitted),
        "matched_count": len(pool),
        "missing_history_count": len(history_ids) - sum(case["cohort"] == "history" for case in cases),
        "limitations": [
            "抽样框只包含日志记载的已受理艾特，不覆盖受理前丢失的入站。",
            "回执原样保留。文字回执可能是提示，created_at 也可能早于迟到确认。",
            "历史快照取同群、原请求前最多四十条持久化消息。原始引用事件外壳未保存。",
        ],
        "cases": cases,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="将离线回放语料写入本机私有 JSON，终端只输出计数")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="受理日志日期，使用本机日志的 +08:00 时区")
    parser.add_argument("--history-id", type=int, action="append", default=[], help="附加固定故障原消息编号，可重复传入")
    args = parser.parse_args(argv)
    if args.out.exists():
        parser.exit(2, "输出文件已存在，未覆盖。\n")
    manifest = build_manifest(args.db, args.log, count=args.count, seed=args.seed, day=args.date,
                              history_ids=args.history_id)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        parser.exit(2, "输出文件已存在，未覆盖。\n")
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        json.dump(manifest, output, ensure_ascii=False, indent=2)
        output.write("\n")
    for cohort, label in (("sample", "抽样"), ("history", "历史")):
        selected = [case for case in manifest["cases"] if case["cohort"] == cohort]
        no_receipt = sum(not case["receipts"] for case in selected)
        print(f"{label} {len(selected)} 条，其中 {no_receipt} 条无回执记录")
    print(f"受理日志 {manifest['admitted_count']} 条，匹配入站 {manifest['matched_count']} 条")


if __name__ == "__main__":
    main()
