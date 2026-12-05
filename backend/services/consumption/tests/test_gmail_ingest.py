from datetime import date
from decimal import Decimal
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.scripts.ingest_gmail_statements import import_sandbox
from backend.services.consumption import gmail_ingest
from backend.services.consumption.adapters.cmb_credit_card_pdf import parse_cmb_credit_card_pdf
from backend.services.consumption.classification import ClassificationResolver
from backend.services.consumption.classification_design import EligibilityStatus, PrimaryCategory
from backend.services.consumption.contracts import source_file_hash
from backend.services.consumption.import_runner import BootstrapSource, prepare_sources
from backend.services.consumption.manual_events import ManualConsumptionSpec, upsert_manual_consumption
from backend.services.consumption.models import ConsumptionEventNote, EconomicEvent


def _archive(path, content, kind="CMB_CREDIT", folder="originals"):
    directory = path / kind / folder
    directory.mkdir(parents=True, exist_ok=True)
    suffix = ".pdf" if kind == "CMB_CREDIT" else ".eml"
    (directory / (source_file_hash(content) + suffix)).write_bytes(content)


@pytest.fixture
def parser(monkeypatch):
    def prepare(sources):
        return prepare_sources(
            BootstrapSource(source.kind, source.source_bytes, source.source_name,
                            lambda content: parse_cmb_credit_card_pdf(content, text_extractor=bytes.decode))
            for source in sources
        )

    monkeypatch.setattr(gmail_ingest, "prepare_sources", prepare)


def _pdf(day, section, row, variation=""):
    return f"%PDF-synthetic\n账单日\n{day}\n{section}\n{row}\n{variation}".encode()


def _db(path):
    return path / "p2-sandbox/gmail-consumption.sqlite3"


def test_gmail_ingest_cross_statement_refund_duplicate_conflict_and_user_data(tmp_path, parser):
    purchase = "07/31 07/31 样本商户 50.00 4321 50.00"
    _archive(tmp_path, _pdf("2026-08-12", "消费", purchase))
    assert import_sandbox(tmp_path)["import"] == {"new": 1, "duplicate": 0, "review": 0, "inserted_raw": 1}
    engine = create_engine(f"sqlite:///{_db(tmp_path)}")
    with Session(engine) as session, session.begin():
        event = session.query(EconomicEvent).filter_by(event_type="CONSUMPTION").one()
        interpretation = ClassificationResolver().confirm_event(
            session, event.id, eligibility_status=EligibilityStatus.ELIGIBLE,
            primary_category=PrimaryCategory.DAILY, secondary_category="SHOPPING",
        )
        original_id, interpretation_id = event.id, interpretation.id
        session.add(ConsumptionEventNote(event_id=event.id, note="existing note"))
        upsert_manual_consumption(session, ManualConsumptionSpec(
            id="manual-test", occurred_on=date(2026, 7, 1), description="manual rent",
            amount=Decimal("10"), primary_category=PrimaryCategory.HOUSING, secondary_category="RENT",
        ))
    engine.dispose()

    _archive(tmp_path, _pdf("2026-08-12", "消费", purchase, "resend"))
    _archive(tmp_path, _pdf("2026-08-12", "消费", purchase.replace("50.00", "55.00")))
    _archive(tmp_path, _pdf("2026-09-12", "退款", "08/20 08/20 样本商户 -50.00 4321 -50.00"))
    _archive(tmp_path, b"forwarded sample", kind="CCB_CREDIT")
    result = import_sandbox(tmp_path)
    assert result["import"] == {"new": 1, "duplicate": 2, "review": 2, "inserted_raw": 1}
    assert Decimal(result["before"]["monthly_net_cny"]["2026-07"]) == Decimal("60")
    assert Decimal(result["after"]["monthly_net_cny"]["2026-07"]) == Decimal("10")
    with sqlite3.connect(_db(tmp_path)) as db:
        assert db.execute("SELECT note FROM consumption_event_notes WHERE event_id=?", (original_id,)).fetchone() == ("existing note",)
        assert db.execute("SELECT id FROM consumption_interpretations WHERE event_id=? AND is_active=1", (original_id,)).fetchone() == (interpretation_id,)
        assert db.execute("SELECT COUNT(*) FROM consumption_manual_entries").fetchone() == (1,)
        revisions = db.execute("SELECT COUNT(*) FROM consumption_event_projection_revisions").fetchone()
    second = import_sandbox(tmp_path)
    assert second["import"] == {"new": 0, "duplicate": 3, "review": 2, "inserted_raw": 0}
    assert second["before"] == second["after"]
    with sqlite3.connect(_db(tmp_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM consumption_event_projection_revisions").fetchone() == revisions


def test_gmail_ingest_rolls_back_batch_when_pipeline_fails(tmp_path, parser, monkeypatch):
    _archive(tmp_path, _pdf("2026-08-12", "消费", "07/31 07/31 样本商户 50.00 4321 50.00"))
    original = gmail_ingest.bootstrap_prepared_sources

    def fail_after_pipeline(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected after nested writes")

    monkeypatch.setattr(gmail_ingest, "bootstrap_prepared_sources", fail_after_pipeline)
    with pytest.raises(RuntimeError):
        import_sandbox(tmp_path)
    with sqlite3.connect(_db(tmp_path)) as db:
        for table in ("import_batches", "raw_transactions", "economic_events", "gmail_import_receipts"):
            assert db.execute(f"SELECT COUNT(*) FROM consumption_{table}").fetchone() == (0,)
    monkeypatch.setattr(gmail_ingest, "bootstrap_prepared_sources", original)
    assert import_sandbox(tmp_path)["import"]["new"] == 1


def test_gmail_ingest_holds_first_cycle_when_two_versions_disagree(tmp_path, parser):
    row = "07/31 07/31 样本商户 50.00 4321 50.00"
    _archive(tmp_path, _pdf("2026-08-12", "消费", row))
    _archive(tmp_path, _pdf("2026-08-12", "消费", row.replace("50.00", "55.00")), folder="review")
    assert import_sandbox(tmp_path)["import"] == {"new": 0, "duplicate": 0, "review": 2, "inserted_raw": 0}


def test_production_import_is_opt_in_and_cannot_write_outside_consumption(tmp_path, parser, monkeypatch):
    import json
    import os
    import subprocess
    import sys
    from contextlib import closing

    from sqlalchemy import insert
    from sqlalchemy.exc import DatabaseError

    from app import database
    from app.consumption_schema import plan, verify
    from app.shared_sqlite import binding_fields, schema_digest
    from backend.services.consumption.gmail_sync import SyncRuntime

    archive = tmp_path / "archive"
    archive.mkdir(mode=0o700)
    import_sandbox(archive)
    business = _db(archive)
    business.parent.chmod(0o700)
    business.chmod(0o600)
    with closing(sqlite3.connect(business)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE IF NOT EXISTS portfolios (id INTEGER PRIMARY KEY)")
        db.execute("INSERT OR IGNORE INTO portfolios VALUES (1)")
        db.commit()
        digest = schema_digest(db)
    contract = tmp_path / "contract.json"
    identity = binding_fields(business)
    contract.write_text(json.dumps(dict(
        identity, mode="shared_wal", portfolio_id=1, database_path=str(business), schema_sha256=digest,
    )))
    contract.chmod(0o600)
    migration = Path(__file__).resolve().parents[4] / "scripts/migrate_b0_safety.py"
    plan_path = tmp_path / "plan.json"
    receipt_path = tmp_path / "receipt.json"
    args = [
        "--stage", "consumption", "--database", str(business),
        "--contract", str(contract), "--plan", str(plan_path),
    ]
    subprocess.run([sys.executable, str(migration), "plan", *args], check=True)
    upgrade = json.loads(plan_path.read_text())
    assert {statement.split()[2] for statement in upgrade["ddl"]} == {
        "consumption_gmail_ccb_reviews", "consumption_gmail_ccb_quality_decisions",
        "consumption_gmail_wechat_receipts",
        "consumption_recurring_rent_audit",
    }
    subprocess.run([
        sys.executable, str(migration), "apply", *args,
        "--backup", str(tmp_path / "backup.db"), "--receipt", str(receipt_path), "--writers-stopped",
    ], check=True)
    assert json.loads(receipt_path.read_text())["status"] == "VERIFIED"
    updated = json.loads(contract.read_text())
    assert {key: updated[key] for key in identity} == identity
    with closing(sqlite3.connect(business)) as db:
        verify(db)
        assert plan(db) == []
        assert schema_digest(db) == updated["schema_sha256"] == upgrade["target_schema_sha256"]
    monkeypatch.setattr(database, "DB_PATH", str(business))
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT", str(contract))
    config = dict(archive=str(archive), oauth_state=str(archive), manual_cmb=[],
                  production_db=str(business), cron_enabled=True)
    runtime = SyncRuntime(config)
    assert runtime.start("test-disabled", trigger="mcp")["state"] == "DISABLED"
    assert not runtime.cron
    with pytest.raises(ValueError, match="ISOLATED_DB_REQUIRED"):
        SyncRuntime({k: v for k, v in config.items() if k != "production_db"} | {"isolated_db": str(business)})
    config["production_sync_enabled"] = True
    with pytest.raises(ValueError, match="MANUAL_BASELINE_REQUIRED"):
        SyncRuntime(config)
    config["manual_cmb"] = [str(contract)]
    runtime = SyncRuntime(config)
    assert runtime.cron
    runtime = SyncRuntime(config | {"ccb_auto_import": True})
    _archive(archive, _pdf("2026-08-12", "消费", "07/31 07/31 样本商户 50.00 4321 50.00"))
    with runtime.session(write=True) as session:
        assert gmail_ingest.ingest_archive(session, archive)["new"] == 1
        session.execute(insert(gmail_ingest.CCB_REVIEWS), {
            "source_hash": "synthetic-review", "reason": "TEST_REVIEW",
        })
        session.execute(insert(gmail_ingest.CCB_QUALITY_DECISIONS), {
            "source_hash": "synthetic-warning", "statement_date": "2026-08-12",
            "status": "PASS_WITH_WARNING", "reason": "TEST_WARNING", "evidence": "{}",
        })
    with runtime.session(write=True) as session:
        assert gmail_ingest.ingest_archive(session, archive)["new"] == 0
        for forbidden in ("DELETE FROM portfolios", "DELETE FROM consumption_event_notes", "CREATE TABLE forbidden (id INTEGER)"):
            with pytest.raises(DatabaseError, match="not authorized"):
                session.connection().exec_driver_sql(forbidden)
    replacement = business.with_name("replacement.sqlite3")
    os.link(business, replacement)
    with pytest.raises(ValueError, match="CONSUMPTION_PRODUCTION_DB_MISMATCH"):
        SyncRuntime(config)
