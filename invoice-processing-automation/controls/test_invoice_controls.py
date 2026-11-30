import csv
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

from invoice_controls import SCHEMA, process, write_report


DEMO = Path(__file__).with_name("demo-decisions.json")


class InvoiceControlsTests(unittest.TestCase):
    def test_demo_routes_and_report(self):
        events = json.loads(DEMO.read_text(encoding="utf-8"))
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(SCHEMA)
            self.assertEqual(
                [process(conn, event) for event in events],
                ["registered", "duplicate", "conflict", "pending", "rejected", "invalid"],
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM invoices").fetchone(), (1,))
            self.assertEqual(
                conn.execute("SELECT reviewer_id FROM audit WHERE outcome = 'registered'").fetchone(),
                ("DEMO-REVIEWER",),
            )
            with tempfile.TemporaryDirectory() as tmp:
                report = Path(tmp) / "report.csv"
                write_report(conn, report)
                with report.open(encoding="utf-8", newline="") as file:
                    result = {row["outcome"]: row for row in csv.DictReader(file)}
                self.assertEqual(result["registered"]["registered_eur"], "145.50")
                self.assertEqual(result["duplicate"]["registered_eur"], "0.00")
                self.assertTrue(all(row["attempt_count"] == "1" for row in result.values()))

    def test_approval_without_reviewer_and_boolean_amount_are_invalid(self):
        base = json.loads(DEMO.read_text(encoding="utf-8"))[0]
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(SCHEMA)
            self.assertEqual(process(conn, dict(base, reviewer=None)), "invalid")
            self.assertEqual(process(conn, dict(base, amount_cents=True)), "invalid")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM invoices").fetchone(), (0,))

    def test_invoice_write_rolls_back_when_audit_write_fails(self):
        base = json.loads(DEMO.read_text(encoding="utf-8"))[0]
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(SCHEMA)
            conn.executescript(
                "CREATE TRIGGER test_audit_failure BEFORE INSERT ON audit "
                "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END;"
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "audit unavailable"):
                process(conn, base)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM invoices").fetchone(), (0,))

    def test_concurrent_submissions_register_once(self):
        event = json.loads(DEMO.read_text(encoding="utf-8"))[0]
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "invoices.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.executescript(SCHEMA)
            ready = Barrier(2)

            def submit(_):
                with closing(sqlite3.connect(db, timeout=5)) as conn:
                    ready.wait(timeout=5)
                    return process(conn, event)

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertCountEqual(pool.map(submit, range(2)), ["registered", "duplicate"])
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM invoices").fetchone(), (1,))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit").fetchone(), (2,))


if __name__ == "__main__":
    unittest.main()
