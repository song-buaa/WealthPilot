"""Explicit additive schema for B-1 daily boundary evidence."""
from app.b0_schema import _norm
from app.u1_schema import verify as verify_u1

TABLE = "portfolio_daily_asset_states"
COLUMNS = {TABLE: {
    "portfolio_id": "INTEGER", "business_date": "TEXT", "revision": "INTEGER",
    "boundary_at_utc": "TEXT", "captured_at_utc": "TEXT", "schema_version": "TEXT",
    "scope_revision": "TEXT", "status": "TEXT", "evidence_sha256": "TEXT",
    "payload_json": "TEXT", "revision_reason": "TEXT",
}}
DDL = f"""CREATE TABLE {TABLE} (
    portfolio_id INTEGER NOT NULL,
    business_date TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    boundary_at_utc TEXT NOT NULL,
    captured_at_utc TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    scope_revision TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('COMPLETE','PARTIAL','UNKNOWN')),
    evidence_sha256 TEXT NOT NULL CHECK (length(evidence_sha256) = 64),
    payload_json TEXT NOT NULL,
    revision_reason TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, business_date, revision)
)"""


def plan(connection):
    verify_u1(connection)
    row = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
    if row is None:
        return [DDL]
    if _norm(row[0]) != _norm(DDL):
        raise ValueError("DAILY_STATE_TABLE_CONFLICT")
    return []


def verify(connection):
    if plan(connection):
        raise ValueError("DAILY_STATE_EXPLICIT_MIGRATION_REQUIRED")
