import contextlib
from datetime import date
import io
import json
from pathlib import Path
import sqlite3
import unittest

from support.recyclable_tempdir import RecyclableTemporaryDirectory
from tools.acceptance.corpus import build_manifest, main


DAY = date(2026, 12, 4)


class AcceptanceCorpusTests(unittest.TestCase):
    def setUp(self):
        temporary = RecyclableTemporaryDirectory(prefix="helper-acceptance-corpus-")
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        runtime = directory / ".runtime"
        runtime.mkdir()
        self.image = runtime / "fixture.png"
        self.image.write_bytes(b"synthetic fixture")
        self.database = runtime / "members.sqlite3"
        self.log = directory / "bot.log"
        self.out = runtime / "private.json"
        logger = "INFO [wxbot_framework.conversation.reply_wait]"
        self.log.write_text(
            f"2026-12-04 20:00:01,200 {logger} 艾特受理：消息=12\n"
            f"2026-12-04 20:00:01,200 {logger} 艾特受理：消息=12\n"
            f"2026-12-04 20:00:02,400 {logger} 艾特受理：消息=60529\n"
            f"2026-12-04 20:00:02,600 {logger} 艾特受理：消息=9999\n"
            f"2026-12-05 00:00:00,000 {logger} 艾特受理：消息=99\n"
            "2026-12-04 20:00:03,000 INFO [other] 艾特受理：消息=99\n",
            encoding="utf-8",
        )
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.executescript(
                """CREATE TABLE messages(id,account,room,sender_id,text,received_at,is_self,bot_generated,
                                         context_message_id,context_kind,reply_to);
                   CREATE TABLE reply_receipts(id,account,room,source_id,kind,status,output,created_at,generation,revision);
                   CREATE TABLE sent_images(account,room,md5,path,source_id);"""
            )
            db.executemany(
                "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (8, "bot", "room", "other", "prior", "2026-12-04T12:00:01.050000Z", 0, 0, "n8", "", 0),
                    (9, "bot", "other", "other", "foreign room", "2026-12-04T12:00:01Z", 0, 0, None, "", 0),
                    (10, "other", "room", "other", "foreign account", "2026-12-04T12:00:01Z", 0, 0, None, "", 0),
                    (11, "bot", "room", "other", "future", "2026-12-04T12:00:01.100100Z", 0, 0, None, "", 0),
                    (12, "bot", "room", "user", "PRIVATE_QUESTION", "2026-12-04T12:00:01.100000Z", 0, 0, "n12", "voice", 8),
                    (99, "bot", "room", "user", "not admitted", "2026-12-04T12:00:02Z", 0, 0, None, "", 0),
                    (60529, "bot", "room", "user", "PRIVATE_IMAGE_QUESTION", "2026-12-04T12:00:02.050000Z", 0, 0, None, "", 0),
                    (60632, "bot", "room", "user", "/语音 测试", "2026-12-04T12:00:03Z", 0, 0, None, "", 0),
                ],
            )
            db.executemany(
                "INSERT INTO reply_receipts VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (1, "bot", "room", 60529, "text", "submitted", "PRIVATE_ACK", "2026-12-04T12:00:03Z", 1, 0),
                    (2, "bot", "room", 60529, "image", "submitted", "match-md5", "2026-12-04T12:00:08Z", 1, 0),
                    (3, "bot", "room", 60529, "text", "unconfirmed", "", "2026-12-04T12:00:09Z", 1, 1),
                    (4, "bot", "other", 12, "text", "submitted", "foreign room", "2026-12-04T12:00:06Z", 1, 0),
                ],
            )
            db.executemany(
                "INSERT INTO sent_images VALUES (?,?,?,?,?)",
                [
                    ("bot", "room", "other-md5", ".runtime/fixture.png", 60529),
                    ("bot", "room", "match-md5", ".runtime/fixture.png", 60529),
                ],
            )

    def test_freezes_requests_and_preserves_evidence_without_inventing_a_finish(self):
        before = self.database.read_bytes()
        result = build_manifest(self.database, self.log, day=DAY, count=2, history_ids=(60529, 60632, 9999, 60529))
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual((result["schema"], result["admitted_count"], result["matched_count"]), (1, 3, 2))
        self.assertEqual(result["missing_history_count"], 1)
        by_case = {case["case_id"]: case for case in result["cases"]}
        self.assertEqual(list(by_case), ["R01", "R02", "H01", "H02"])
        self.assertEqual(by_case["R01"]["receipts"], [])
        self.assertEqual([row["source_id"] for row in by_case["R01"]["snapshot"]], [8])
        self.assertEqual(by_case["R01"]["reply_to"], 8)
        self.assertFalse(by_case["R01"]["quote_envelope_available"])
        self.assertEqual(by_case["R02"]["source_id"], by_case["H01"]["source_id"])
        self.assertEqual(by_case["H02"]["mode"], "command")
        image = by_case["R02"]
        self.assertEqual(image["image_path"], str(self.image.resolve()))
        self.assertEqual([row["status"] for row in image["receipts"]], ["submitted", "submitted", "unconfirmed"])
        self.assertEqual(image["receipts"][0]["output"], "PRIVATE_ACK")
        self.assertNotIn("first_answer_at", image)
        self.assertNotIn("finished_at", image)

    def test_cli_keeps_payload_private_and_refuses_overwrite(self):
        args = ["--db", str(self.database), "--log", str(self.log), "--out", str(self.out), "--count", "1",
                "--date", DAY.isoformat()]
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            main(args)
        original = self.out.read_bytes()
        self.assertNotIn("PRIVATE_", stdout.getvalue())
        self.assertEqual(sum(case["cohort"] == "sample" for case in json.loads(original)["cases"]), 1)
        self.assertFalse(any(case["cohort"] == "history" for case in json.loads(original)["cases"]))
        self.assertEqual(
            build_manifest(self.database, self.log, day=DAY, count=1),
            build_manifest(self.database, self.log, day=DAY, count=1),
        )
        with contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error:
            main(args)
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.out.read_bytes(), original)
        self.assertNotIn("PRIVATE_", stderr.getvalue())
