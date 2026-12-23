"""Preview/isolated SQLite additive migration for the future spot release."""
import argparse
import sqlite3
from pathlib import Path

COLUMNS = {
    "symbol_strategies": ("spot_target_quantity", "spot_cumulative_filled_quantity"),
    "order_records": ("spot_quantity", "spot_filled_quantity"),
}


def migrate(connection):
    with connection:
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        for table, columns in COLUMNS.items():
            existing = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if not existing:
                raise ValueError("ORIGINAL_TABLE_REQUIRED")
            for column in columns:
                if column not in existing:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("isolated_copy", type=Path)
    parser.add_argument("--isolated-copy", action="store_true", required=True)
    args = parser.parse_args()
    with sqlite3.connect(f"file:{args.isolated_copy.resolve()}?mode=rw", uri=True) as db:
        migrate(db)
