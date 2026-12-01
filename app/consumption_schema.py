"""Offline schema gate for atomic consumption Gmail import and review receipts."""

TABLE = "consumption_gmail_import_receipts"
REVIEW_TABLE = "consumption_gmail_ccb_reviews"
QUALITY_TABLE = "consumption_gmail_ccb_quality_decisions"

_SHAPES = {
    TABLE: (("cycle_key", "VARCHAR(64)", 1, 1), ("facts_hash", "VARCHAR(64)", 1, 0)),
    REVIEW_TABLE: (
        ("source_hash", "VARCHAR(64)", 1, 1),
        ("statement_date", "VARCHAR(10)", 0, 0),
        ("reason", "VARCHAR(160)", 1, 0),
    ),
    QUALITY_TABLE: (
        ("source_hash", "VARCHAR(64)", 1, 1),
        ("statement_date", "VARCHAR(10)", 1, 0),
        ("status", "VARCHAR(24)", 1, 0),
        ("reason", "VARCHAR(160)", 1, 0),
        ("evidence", "VARCHAR", 1, 0),
    ),
}
COLUMNS = {table: tuple(name for name, *_ in shape) for table, shape in _SHAPES.items()}


def _verify_table(connection, table, expected):
    columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
    shape = tuple((name, kind.upper(), required, pk) for _, name, kind, required, _, pk in columns)
    if shape != expected:
        raise ValueError(
            "CONSUMPTION_RECEIPT_SCHEMA_MISMATCH" if table == TABLE else "CONSUMPTION_CCB_SCHEMA_MISMATCH"
        )


def verify(connection):
    for table, shape in _SHAPES.items():
        _verify_table(connection, table, shape)


def plan(connection):
    statements = []
    for table, shape in _SHAPES.items():
        if connection.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (table,)).fetchone():
            _verify_table(connection, table, shape)
            continue
        columns = [
            f"{name} {kind}" + (" NOT NULL" if required else "") + (" PRIMARY KEY" if pk else "")
            for name, kind, required, pk in shape
        ]
        statements.append(f"CREATE TABLE {table} ({', '.join(columns)})")
    return statements
