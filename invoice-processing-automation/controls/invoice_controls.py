"""Record fictional invoice decisions and export an operations report."""

import argparse
import csv
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    supplier_id TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    PRIMARY KEY (supplier_id, invoice_number)
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    supplier_id TEXT,
    invoice_number TEXT,
    reviewer_id TEXT,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL,
    registered_cents INTEGER NOT NULL DEFAULT 0
);
"""
OUTCOMES = ("registered", "duplicate", "conflict", "pending", "rejected", "invalid")


def normalize_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value.upper() if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", value) else None


def process(conn: sqlite3.Connection, event: object) -> str:
    """Record the invoice and its audit row in one transaction."""
    fields = event if isinstance(event, dict) else {}
    supplier = normalize_id(fields.get("supplier_id"))
    number = normalize_id(fields.get("invoice_number"))
    amount = fields.get("amount_cents")
    decision = fields.get("decision")
    reviewer = normalize_id(fields.get("reviewer")) if decision in ("approved", "rejected") else None
    registered_cents = 0

    with conn:
        if not supplier or not number:
            outcome, reason = "invalid", "invalid_invoice_identity"
        elif type(amount) is not int or not 0 < amount <= 1_000_000_000:
            outcome, reason = "invalid", "invalid_eur_amount_cents"
        elif decision == "pending":
            outcome, reason = "pending", "awaiting_human_review"
        elif decision not in ("approved", "rejected"):
            outcome, reason = "invalid", "invalid_decision"
        elif not reviewer:
            outcome, reason = "invalid", "final_decision_requires_reviewer"
        elif decision == "rejected":
            outcome, reason = "rejected", "declined_by_reviewer"
        else:
            result = conn.execute(
                "INSERT INTO invoices VALUES (?, ?, ?) "
                "ON CONFLICT(supplier_id, invoice_number) DO NOTHING",
                (supplier, number, amount),
            )
            if result.rowcount == 1:
                outcome, reason = "registered", "approved_and_saved"
                registered_cents = amount
            else:
                (original_amount,) = conn.execute(
                    "SELECT amount_cents FROM invoices "
                    "WHERE supplier_id = ? AND invoice_number = ?",
                    (supplier, number),
                ).fetchone()
                if amount == original_amount:
                    outcome, reason = "duplicate", "already_registered"
                else:
                    outcome, reason = "conflict", "existing_invoice_has_different_amount"

        conn.execute(
            "INSERT INTO audit "
            "(supplier_id, invoice_number, reviewer_id, outcome, reason, registered_cents) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (supplier, number, reviewer, outcome, reason, registered_cents),
        )
    return outcome


def write_report(conn: sqlite3.Connection, path: Path) -> None:
    totals = {
        outcome: (count, cents)
        for outcome, count, cents in conn.execute(
            "SELECT outcome, COUNT(*), SUM(registered_cents) FROM audit GROUP BY outcome"
        )
    }
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("outcome", "attempt_count", "registered_eur"))
        for outcome in OUTCOMES:
            count, cents = totals.get(outcome, (0, 0))
            writer.writerow((outcome, count, f"{cents // 100}.{cents % 100:02d}"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input", type=Path, default=Path(__file__).with_name("demo-decisions.json")
    )
    parser.add_argument("--db", type=Path, required=True, help="Local SQLite database")
    parser.add_argument("--report", type=Path, required=True, help="Output CSV file")
    args = parser.parse_args()
    if args.report.resolve() in {args.input.resolve(), args.db.resolve()}:
        parser.error("The report path must differ from the input and database paths.")
    if args.db.resolve() == args.input.resolve():
        parser.error("The database path must differ from the input path.")

    try:
        events = json.loads(args.input.read_text(encoding="utf-8"))
        if not isinstance(events, list) or not events:
            parser.error("Input must be a non-empty JSON array of invoice decisions.")
        with closing(sqlite3.connect(args.db)) as conn:
            conn.executescript(SCHEMA)
            for index, event in enumerate(events, start=1):
                print(f"Attempt {index}: {process(conn, event)}")
            write_report(conn, args.report)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Invoice controls failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
