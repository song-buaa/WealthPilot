"""Rehearse the explicit migration against an isolated shared WAL fixture."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from app.manual_wealth_schema import DDL, TABLE, plan as schema_plan
from app.shared_sqlite import binding_fields, schema_digest, verify

CLI = Path(__file__).resolve().parents[1] / "scripts/migrate_b0_safety.py"


def test_manual_wealth_migration_and_prewrite_restore(tmp_path):
    database = tmp_path / "isolated.db"
    contract = tmp_path / "contract.json"
    plan = tmp_path / "plan.json"
    receipt = tmp_path / "receipt.json"
    backup = tmp_path / "before.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE portfolios (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        conn.execute("INSERT INTO portfolios VALUES (7, 'synthetic')")
        conn.commit()
        digest = schema_digest(conn)
    tmp_path.chmod(0o700)
    database.chmod(0o600)
    original = {
        **binding_fields(database),
        "mode": "shared_wal",
        "database_path": str(database),
        "portfolio_id": 7,
        "schema_sha256": digest,
        "daily_state_migration_receipt": "previous-receipt",
    }
    contract.write_text(json.dumps(original))
    contract.chmod(0o600)
    before_inode = database.stat().st_ino

    def run(mode, *args):
        return subprocess.run(
            [sys.executable, str(CLI), mode, "--stage", "manual_wealth",
             "--database", str(database), "--contract", str(contract), *map(str, args)],
            check=True, capture_output=True, text=True,
        )

    run("plan", "--plan", plan)
    dry_run = json.loads(plan.read_text())
    assert len(dry_run["ddl"]) == 1
    assert dry_run["ddl"][0].startswith(f"CREATE TABLE {TABLE}")
    assert not dry_run["corrections"]
    assert verify(database, contract) == original

    with pytest.raises(subprocess.CalledProcessError) as blocked:
        run("apply", "--plan", plan, "--backup", backup, "--receipt", receipt)
    assert "STOP_ALL_WRITERS" in blocked.value.stderr
    assert not receipt.exists() and not backup.exists()

    run("apply", "--plan", plan, "--backup", backup, "--receipt", receipt, "--writers-stopped")
    run("verify")
    applied = json.loads(receipt.read_text())
    assert applied["status"] == "VERIFIED"
    assert applied["target_inventory"][TABLE]["rows"] == 0
    assert {k: v for k, v in applied["target_inventory"].items() if k != TABLE} == applied["before_inventory"]
    assert verify(database, contract)["daily_state_migration_receipt"] == "previous-receipt"
    assert database.stat().st_ino == before_inode

    run("restore-prewrite", "--receipt", receipt, "--backup", tmp_path / "preserved.db", "--writers-stopped")
    assert verify(database, contract) == original
    assert database.stat().st_ino == before_inode


@pytest.mark.parametrize("ddl", [
    DDL.replace("portfolio_id, preview_id", "preview_id, portfolio_id"),
    DDL.replace("fingerprint", '"finger print"'),
    f"CREATE VIEW {TABLE} AS SELECT 1",
])
def test_conflicting_receipt_schema_is_refused(ddl):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(ddl)
        with pytest.raises(ValueError, match="MANUAL_WEALTH_RECEIPTS_TABLE_CONFLICT"):
            schema_plan(conn)
