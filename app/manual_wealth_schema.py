"""Explicit additive schema for manual wealth mutation receipts."""

from app.b0_schema import _norm

TABLE = "manual_wealth_receipts"
COLUMNS = {TABLE: {
    "portfolio_id": "INTEGER",
    "preview_id": "TEXT",
    "fingerprint": "TEXT",
    "committed_at": "TEXT",
    "receipt_json": "TEXT",
}}
DDL = f"""CREATE TABLE {TABLE} (
    portfolio_id INTEGER NOT NULL,
    preview_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, preview_id)
)"""


def plan(connection):
    row = connection.execute(
        "SELECT type, sql FROM sqlite_master WHERE name=? COLLATE NOCASE",
        (TABLE,),
    ).fetchone()
    if row is None:
        return [DDL]
    if row[0] != "table" or _norm(row[1]) != _norm(DDL):
        raise ValueError("MANUAL_WEALTH_RECEIPTS_TABLE_CONFLICT")
    names = [column[1] for column in connection.execute(f"PRAGMA table_info({TABLE})")]
    if names != list(COLUMNS[TABLE]):
        raise ValueError("MANUAL_WEALTH_RECEIPTS_TABLE_CONFLICT")
    return []


def verify(connection):
    if plan(connection):
        raise ValueError("MANUAL_WEALTH_EXPLICIT_MIGRATION_REQUIRED")
