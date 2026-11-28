"""Offline schema gate for atomic consumption Gmail import receipts."""

TABLE = "consumption_gmail_import_receipts"
COLUMNS = {TABLE: ("cycle_key", "facts_hash")}


def verify(connection):
    columns = connection.execute(f"PRAGMA table_info({TABLE})").fetchall()
    shape = [(name, kind.upper(), required, pk) for _, name, kind, required, _, pk in columns]
    if shape != [("cycle_key", "VARCHAR(64)", 1, 1), ("facts_hash", "VARCHAR(64)", 1, 0)]:
        raise ValueError("CONSUMPTION_RECEIPT_SCHEMA_MISMATCH")


def plan(connection):
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (TABLE,)).fetchone():
        verify(connection)
        return []
    return [f"CREATE TABLE {TABLE} (cycle_key VARCHAR(64) NOT NULL PRIMARY KEY,"
            " facts_hash VARCHAR(64) NOT NULL)"]
