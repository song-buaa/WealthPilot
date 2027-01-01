from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import sqlite3

import pytest
from sqlalchemy import create_engine

from app import asset_views, models  # noqa: F401
from app.database import Base
from app.shared_sqlite import schema_digest, verify
from backend.services.action import models as action_models  # noqa: F401
from backend.services.portfolio_history import daily_state as daily
from scripts import migrate_b0_safety
from services.broker_sync import models as sync_models  # noqa: F401


@pytest.fixture
def database(tmp_path, monkeypatch):
    # Avoid changing the migration stage in other tests or production.
    for name in ("MIGRATION_STAGE", "RECEIPT_KEY", "SCHEMA_COLUMNS", "ddl_plan", "verify_shape"):
        monkeypatch.setattr(migrate_b0_safety, name, getattr(migrate_b0_safety, name))
    migrate_b0_safety.select_stage("daily_state")
    tmp_path.chmod(0o700)
    path = tmp_path / "shared.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    path.chmod(0o600)
    contract = tmp_path / "contract.json"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO portfolios(id,name) VALUES (7,'synthetic')")
        old_digest = schema_digest(conn)
    info = path.stat()
    migrate_b0_safety.write_private(contract, {
        "schema": "wealthpilot.shared-sqlite.v1", "mode": "shared_wal", "portfolio_id": 7,
        "database_path": str(path), "file_identity": [info.st_dev, info.st_ino], "schema_sha256": old_digest,
    })
    plan = migrate_b0_safety.make_plan(path, contract)
    assert len(plan["ddl"]) == 1 and plan["old_schema_sha256"] != plan["target_schema_sha256"]
    migrate_b0_safety.apply_plan(path, contract, plan, tmp_path / "before.db", tmp_path / "receipt.json",
                                writers_stopped=True)
    assert migrate_b0_safety.make_plan(path, contract)["ddl"] == []
    assert verify(path, contract, integrity=True)["portfolio_id"] == 7
    return path, contract, plan


def _view(day, *, cash=-20, future=False):
    cutoff = daily.boundary(day)
    old = (cutoff - timedelta(hours=2)).isoformat()
    change = (cutoff + timedelta(minutes=4)).isoformat()
    return {"schema_version": asset_views.VERSION, "pipeline": asset_views.PIPELINE, "state": "ready",
            "portfolio_id": 7, "snapshot_id": daily.OPENING_REF,
            "internal": {"registered_bank_scope": {"portfolio_id": 7, "snapshot_id": daily.OPENING_REF,
                         "dispositions": {"wealth:6": {}, "wealth:7": {}}}},
            "captured_at": (cutoff + timedelta(minutes=10)).isoformat(),
            "data_quality": {"status": "partial", "accounts": [
                {"account_ref": "a", "broker": "snowball", "publication_status": "matched",
                 "complete": True, "account_synced_at": change if future else old,
                 "cash_as_of": old, "positions_as_of": old, "last_good_run_id": 4},
                {"account_ref": "b", "broker": "snowball", "publication_status": "matched",
                 "account_synced_at": old, "last_attempt_status": "failed"},
            ], "security_inputs": [
                {"id": 1, "account_ref": "a", "segment": "投资", "vehicle_type": "CASH", "currency": "CNY",
                 "quantity": cash, "original_value": cash, "market_value_cny": cash},
                {"id": 2, "account_ref": "a", "segment": "投资", "vehicle_type": "ETF", "currency": "USD",
                 "symbol": "SPY:US", "quantity": 1, "current_price": 500, "original_value": 500,
                 "market_value_cny": 3500, "price_as_of": change, "fx_rate_to_cny": 7,
                 "fx_rate_date": (day - timedelta(days=1)).isoformat()},
            ]}, "views": {"get_manual_wealth_items": {"items": [
                {"id": 6, "kind": "asset", "item_type": "bank_cash", "currency": "CNY",
                 "current_value": 100, "original_value": 100, "value_as_of": old[:10], "updated_at": old},
                {"id": 7, "kind": "asset", "item_type": "bank_cash", "currency": "CNY",
                 "current_value": 500, "original_value": 500, "value_as_of": old[:10], "updated_at": change},
            ]}}}


def _snapshot(database, day, view):
    path = database[0]
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("""INSERT INTO wealth_snapshots
          (id,portfolio_id,recorded_at,total_assets,total_liabilities,net_worth,investment_assets,
           non_investment_assets,pension_benefit_value,analysis_request_id,payload_json)
           VALUES (100,7,?,0,0,0,0,0,0,'opening',?)""",
                  (daily._sql_time(daily.boundary(day) - timedelta(minutes=7)), asset_views.dumps(view)))


def test_boundary_holiday_weekend_and_six_sources():
    day = date(2026, 12, 26)  # Saturday following Christmas.
    out = daily.project(day, _view(day))
    assert out["boundary_at_utc"] == "2026-12-25T16:00:00+00:00"
    assert out["captured_at_utc"] == "2026-12-25T16:10:00+00:00"
    assert [s["source"] for s in out["sources"]] == list(daily.SOURCES)
    ibkr, tiger, _, _, cmb, hsbc = out["sources"]
    assert len(ibkr["accounts"]) == 2 and "QUERY_FAILED" in ibkr["reasons"]
    cash, equity = ibkr["accounts"][0]["components"]
    assert cash["cny_value"] == "-20"
    assert equity["quantity"] == "1" and equity["native_price"] is None and equity["cny_value"] is None
    assert tiger["coverage"] == "UNKNOWN" and tiger["reasons"] == ["UNCONNECTED"]
    assert cmb["accounts"][0]["components"][0]["cny_value"] == "100"
    assert hsbc["accounts"][0]["components"][0]["cny_value"] is None
    late = daily.project(day, _view(day, future=True))
    assert late["sources"][0]["accounts"][0]["components"][0]["cny_value"] is None


def test_atomic_idempotence_history_and_revision(database):
    db, contract, _ = database
    day = date(2026, 12, 8)
    first = daily.project(day, _view(day))
    def attempt(_):
        return daily.publish(db, contract, 7, first, reason="DAILY_CAPTURE")
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(8)))
    assert results.count(("PUBLISHED", 1)) == 1
    assert results.count(("UNCHANGED", 1)) == 7
    same_facts = {**first, "captured_at_utc": "2026-12-07T17:00:00+00:00"}
    assert daily.publish(db, contract, 7, same_facts, reason="DAILY_CAPTURE") == ("UNCHANGED", 1)
    second = daily.project(day, _view(day, cash=-18))
    assert daily.publish(db, contract, 7, second, reason="LATE_BOUNDARY_EVIDENCE") == ("REVISION_CONFLICT", 1)
    assert daily.publish(db, contract, 7, second, expected_revision=1,
                         reason="LATE_BOUNDARY_EVIDENCE") == ("PUBLISHED", 2)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""INSERT INTO wealth_items (id,portfolio_id,kind,name,item_type,category,
                     source_type,sync_mode,current_value,currency,fx_rate_to_cny,
                     included_in_net_worth,already_investment_accounted,value_as_of,last_verified_at,updated_at,created_at)
                     VALUES (6,7,'ASSET','synthetic','bank_cash','bank','MANUAL','MANUAL',100,'CNY',1,
                     1,0,'2026-12-06','2026-12-06','2026-12-06','2026-12-06')""")
        assert conn.execute("DELETE FROM wealth_items WHERE id=6").rowcount == 1
        stored = conn.execute("SELECT revision FROM portfolio_daily_asset_states ORDER BY revision").fetchall()
    assert stored == [(1,), (2,)]
    assert daily.read_latest(db, contract, day)["payload"]["previous_revision"] == 1


def test_opening_pin_missed_days_and_disabled_scheduler(database, monkeypatch):
    day = daily.OPENING_DAY
    view = {**_view(day), "captured_at": daily.OPENING_CAPTURE.isoformat()}
    _snapshot(database, day, view)
    db, contract, _ = database
    with pytest.raises(ValueError, match="OPENING_U1_MISMATCH"):
        daily.retain_opening(db, contract)
    monkeypatch.setattr(daily, "OPENING_HASH", hashlib.sha256(asset_views.dumps(view).encode()).hexdigest())
    assert daily.retain_opening(db, contract) == ("PUBLISHED", 1)
    record = daily.read_latest(db, contract, day)
    assert record["status"] == "PARTIAL" and record["payload"]["captured_at_utc"] == view["captured_at"]
    assert record["payload"]["reference"]["u1_ref"] == daily.OPENING_REF
    assert daily.run_retention(db, contract) == []
    migrate_b0_safety.write_private(daily._gate_path(contract), {
        "portfolio_id": 7, "opening_evidence_sha256": record["evidence_sha256"]})
    boom = lambda *_: pytest.fail("No current read outside the capture window")
    monkeypatch.setattr(daily, "_current_observation", boom)
    today = date(2026, 12, 8)
    result = daily.run_retention(db, contract, at=daily.boundary(today) + timedelta(hours=5))
    assert result == [(f"2026-12-0{d}", "NO_BOUNDARY_EVIDENCE") for d in (6, 7, 8)]


def test_backup_independent_restore_and_original_data(database, tmp_path):
    from snapshot import restore, verify as verify_backup
    import json
    db, contract, plan = database
    backup = db.with_name("before.db")
    manifest = json.loads(backup.with_suffix(".db.manifest.json").read_text())
    restored = db.with_name("restored.db")
    restore(backup, restored, manifest, services_stopped=True)
    verify_backup(restored, manifest)
    with closing(sqlite3.connect(restored)) as conn:
        assert schema_digest(conn) == plan["old_schema_sha256"]
        assert conn.execute("SELECT id FROM portfolios").fetchall() == [(7,)]
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name=?", (daily.TABLE,)).fetchall()


def test_scheduler_has_one_shanghai_cron_and_bounded_recovery(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    from subprocess import TimeoutExpired

    scheduler = BackgroundScheduler()
    daily.register_scheduler(scheduler, "fixture.db", "/tmp/unconfigured-contract.json")
    daily.register_scheduler(scheduler, "fixture.db", "/tmp/unconfigured-contract.json")
    scheduler.start(paused=True)
    try:
        only, = scheduler.get_jobs()
        assert only.id == daily.JOB_ID and only.coalesce and only.max_instances == 1
        assert only.misfire_grace_time == 2700
        saturday = datetime(2026, 12, 26, tzinfo=daily.BJT)
        assert only.trigger.get_next_fire_time(None, saturday).isoformat() == "2026-12-26T00:10:00+08:00"
        calls = []
        def fails_once(*_):
            calls.append(True)
            if len(calls) == 1:
                raise TimeoutExpired("frozen worker", 30)
            return [("2026-12-26", "PUBLISHED")]
        monkeypatch.setattr(daily, "run_retention", fails_once)
        monkeypatch.setattr(daily, "sleep", lambda seconds: None)
        only.func()
        assert calls == [True, True]
    finally:
        scheduler.shutdown()


def test_midnight_is_exclusive_and_bank_bindings_are_per_capture():
    day = date(2026, 12, 8)
    cut = daily.boundary(day).isoformat()
    view = _view(day)
    view["data_quality"]["accounts"][0]["account_synced_at"] = cut
    manual = view["views"]["get_manual_wealth_items"]["items"]
    manual[0]["updated_at"] = cut
    view["internal"]["registered_bank_scope"]["dispositions"].pop("wealth:7")
    out = daily.project(day, view)
    assert out["sources"][0]["accounts"][0]["components"][0]["cny_value"] is None
    assert out["sources"][4]["accounts"][0]["components"][0]["cny_value"] is None
    assert out["sources"][5]["accounts"] == []
    assert out["sources"][5]["reasons"] == ["BANK_IDENTITY_BINDING_UNVERIFIED"]


def test_distinct_accounts_preserved_but_duplicate_owner_is_ambiguous():
    day = date(2026, 12, 8)
    view = _view(day)
    accounts = view["data_quality"]["accounts"]
    accounts.append({**accounts[0], "last_good_run_id": 5})
    ibkr = daily.project(day, view)["sources"][0]
    assert [a["account_ref"] for a in ibkr["accounts"]] == ["a", "b"]
    assert ibkr["accounts"][0]["reason"] == "ACCOUNT_SCOPE_AMBIGUOUS"
    assert ibkr["accounts"][0]["components"] == []


def test_annual_boundary_is_shared_and_prior_revision_remains_readable(database, monkeypatch):
    db, contract, _ = database
    day = daily.ANNUAL_BOUNDARY_DAY
    cutoff = daily.boundary(day)
    assert cutoff.astimezone(daily.BJT).isoformat() == "2027-01-01T00:00:00+08:00"
    assert daily.read_annual_transition(db, contract)["annual_opening"] is None
    with pytest.raises(ValueError, match="ANNUAL_BOUNDARY_NOT_REACHED"):
        daily.retain_late_annual_evidence(db, contract, at=cutoff - timedelta(seconds=1))

    view = _view(day)
    cmb = view["views"]["get_manual_wealth_items"]["items"][0]
    cmb.update(current_value=120, original_value=120, value_as_of="2026-12-31",
               updated_at=(cutoff - timedelta(hours=1)).isoformat())
    first = daily.project(day, view)
    assert first["sources"][4]["accounts"][0]["components"][0]["cny_value"] == "120"
    assert first["sources"][5]["coverage"] == "UNKNOWN"
    assert daily.publish(db, contract, 7, first, reason="DAILY_CAPTURE") == ("PUBLISHED", 1)
    result = daily.read_annual_transition(db, contract)
    assert result["december_closing"] is result["annual_opening"]
    assert result["annual_opening"]["revision"] == 1

    candidate_view = {**view, "captured_at": (cutoff - timedelta(minutes=7)).isoformat()}
    _snapshot(database, day, candidate_view)
    monkeypatch.setattr(daily, "enabled", lambda *_: True)
    assert daily.retain_late_annual_evidence(db, contract, at=cutoff + timedelta(days=45)) == ("PUBLISHED", 2)
    result = daily.read_annual_transition(db, contract)
    assert result["december_closing"] is result["annual_opening"]
    assert result["annual_opening"]["revision"] == 2
    assert result["annual_opening"]["payload"]["previous_revision"] == 1
    with daily._reader(db, contract) as (conn, pid):
        assert daily.read_boundary(conn, pid, day, revision=1)["evidence_sha256"] != result[
            "annual_opening"]["evidence_sha256"]
    assert daily.retain_late_annual_evidence(db, contract, at=cutoff + timedelta(days=46)) == (
        "NO_BETTER_BOUNDARY_EVIDENCE", 2)


def test_late_annual_uses_only_proven_boundary_facts_from_exact_u1(database, monkeypatch):
    db, contract, _ = database
    day = daily.ANNUAL_BOUNDARY_DAY
    cutoff = daily.boundary(day)
    initial_view = _view(day)
    first = daily.project(day, initial_view)
    daily.publish(db, contract, 7, first, reason="DAILY_CAPTURE")
    monkeypatch.setattr(daily, "enabled", lambda *_: True)
    late = _view(day)
    late["captured_at"] = (cutoff + timedelta(days=2)).isoformat()
    late["snapshot_id"] = "asset-view:v1:105"
    late["internal"]["registered_bank_scope"]["snapshot_id"] = late["snapshot_id"]
    manual = late["views"]["get_manual_wealth_items"]["items"]
    manual[0]["current_value"] = 101
    manual[1]["current_value"] = 999  # Updated after midnight, still ineligible.
    raw = asset_views.dumps(late)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("""INSERT INTO wealth_snapshots
          (id,portfolio_id,recorded_at,total_assets,total_liabilities,net_worth,investment_assets,
           non_investment_assets,pension_benefit_value,analysis_request_id,payload_json)
           VALUES (105,7,?,0,0,0,0,0,0,'late-test',?)""",
          (daily._sql_time(cutoff + timedelta(days=2)), raw))
    with pytest.raises(ValueError, match="ANNUAL_SOURCE_INVALID"):
        daily.retain_late_annual_evidence(db, contract, snapshot_id=105, evidence_sha256="f" * 64,
                                          expected_revision=1, at=cutoff + timedelta(days=3))
    args = {"snapshot_id": 105, "evidence_sha256": hashlib.sha256(raw.encode()).hexdigest(),
            "at": cutoff + timedelta(days=3)}
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, dry_run=True,
                                             **args) == ("WOULD_APPEND_REVISION", 1)
    assert daily.read_latest(db, contract, day)["revision"] == 1
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=9,
                                             **args) == ("REVISION_CONFLICT", 1)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1,
                                             **args) == ("PUBLISHED", 2)
    result = daily.read_annual_transition(db, contract)
    assert result["december_closing"] is result["annual_opening"]
    sources = result["annual_opening"]["payload"]["sources"]
    assert sources[4]["accounts"][0]["components"][0]["cny_value"] == "101"
    assert sources[5]["accounts"][0]["components"][0]["cny_value"] is None


def test_exact_annual_restatement_corrects_complete_boundary_without_automatic_rewrite(database, monkeypatch):
    db, contract, _ = database
    day = daily.ANNUAL_BOUNDARY_DAY
    cut = daily.boundary(day)
    original = _view(day)
    first = {**daily.project(day, original), "status": "COMPLETE"}  # Synthetic existing closed revision.
    assert daily.publish(db, contract, 7, first, reason="DAILY_CAPTURE") == ("PUBLISHED", 1)
    monkeypatch.setattr(daily, "enabled", lambda *_: True)

    def freeze(view_id, value, *, late_effective=False):
        view = _view(day)
        ref = f"asset-view:v1:{view_id}"
        view.update(snapshot_id=ref, captured_at=(cut + timedelta(days=2)).isoformat())
        view["internal"]["registered_bank_scope"]["snapshot_id"] = ref
        item = view["views"]["get_manual_wealth_items"]["items"][0]
        item["current_value"] = value
        if late_effective:
            item["updated_at"] = (cut + timedelta(hours=1)).isoformat()
        encoded = asset_views.dumps(view)
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("""INSERT INTO wealth_snapshots
              (id,portfolio_id,recorded_at,total_assets,total_liabilities,net_worth,investment_assets,
               non_investment_assets,pension_benefit_value,analysis_request_id,payload_json)
               VALUES (?,7,?,0,0,0,0,0,0,?,?)""",
                (view_id, daily._sql_time(cut + timedelta(days=2)), ref, encoded))
        return {"snapshot_id": view_id, "evidence_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
                "at": cut + timedelta(days=3)}

    valid = freeze(109, 120)
    unavailable = freeze(110, 130, late_effective=True)
    unchanged = freeze(111, 100)
    assert not daily._improves_boundary(daily.read_latest(db, contract, day), daily.project(day, _view(day)))
    assert daily.retain_late_annual_evidence(db, contract, **valid) == (
        "ANNUAL_RESTATEMENT_EXPECTED_REVISION_REQUIRED", 1)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, **unavailable) == (
        "NO_BETTER_BOUNDARY_EVIDENCE", 1)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, **unchanged) == (
        "NO_BETTER_BOUNDARY_EVIDENCE", 1)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, dry_run=True, **valid) == (
        "WOULD_APPEND_REVISION", 1)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, **valid) == ("PUBLISHED", 2)
    shared = daily.read_annual_transition(db, contract)
    assert shared["december_closing"] is shared["annual_opening"]
    assert shared["annual_opening"]["revision"] == 2
    assert shared["annual_opening"]["status"] == "PARTIAL"
    with daily._reader(db, contract) as (connection, pid):
        old = daily.read_boundary(connection, pid, day, revision=1)
    assert old["status"] == "COMPLETE" and old["evidence_sha256"] != shared["annual_opening"]["evidence_sha256"]


def test_annual_observation_publishes_linked_u1_once(database, monkeypatch):
    db, contract, plan = database
    day = daily.ANNUAL_BOUNDARY_DAY
    view = _view(day)
    view["totals"] = dict.fromkeys(daily.WEALTH_TOTALS, 0)
    monkeypatch.setattr("backend.services.wealth_service.freeze_investable_scope", lambda _: None)

    assert daily._retain_annual_observation(db, contract, 7, day, view) == ("PUBLISHED", 1)
    assert daily._retain_annual_observation(db, contract, 7, day, view) == ("UNCHANGED", 1)
    state = daily.read_annual_transition(db, contract)
    record = state["annual_opening"]
    assert record is state["december_closing"]
    ref = record["payload"]["reference"]
    frozen = asset_views.load_view(db, 7, ref["u1_ref"], contract)
    assert ref["wealth_binding"] == daily.ANNUAL_BINDING
    assert ref["u1_payload_sha256"] == hashlib.sha256(asset_views.dumps(frozen).encode()).hexdigest()
    assert frozen["annual_wealth_boundary"]["revision"] == record["revision"] == 1
    assert verify(db, contract)["schema_sha256"] == plan["target_schema_sha256"]
    with pytest.raises(ValueError, match="ASSET_VIEW_NOT_FOUND"):
        asset_views.latest_view(db, 7, contract)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE wealth_snapshots SET payload_json=payload_json || ' ' WHERE id=?",
                     (asset_views.snapshot_number(ref["u1_ref"]),))
    with pytest.raises(ValueError, match="DAILY_STATE_RECORD_INVALID"):
        daily.read_latest(db, contract, day)


def test_annual_registered_wealth_keeps_ineligible_balances_as_observations():
    day = daily.ANNUAL_BOUNDARY_DAY
    view = _view(day)
    items = view["views"]["get_manual_wealth_items"]["items"]
    items.append({**items[0], "id": 8, "updated_at": items[0]["updated_at"][:19]})
    items.append({**items[0], "id": 9, "already_investment_accounted": True})
    items.append({**items[0], "id": 10, "last_verified_at": items[0]["updated_at"][:19]})
    report = daily._annual_registered_wealth(view, day)
    entries = {item["source_ref"]: item for item in report["items"]}

    assert report["status"] == "PARTIAL"
    assert report["settlement_coverage"] == "UNKNOWN"
    assert entries["wealth:6"]["boundary_cny_amount"] == "100"
    assert entries["wealth:6"]["boundary_quality"] == "ESTIMATE"
    for key in ("wealth:7", "wealth:8", "wealth:9", "wealth:10"):
        assert entries[key]["boundary_cny_amount"] is None
        assert entries[key]["boundary_quality"] == "UNKNOWN"
        assert entries[key]["registered_cny_amount"] is not None
    assert "REGISTERED_UPDATE_TIMEZONE_UNVERIFIED" in entries["wealth:8"]["issues"]
    assert "REGISTERED_AMOUNT_ALREADY_ACCOUNTED" in entries["wealth:9"]["issues"]


def test_annual_wealth_only_revision_keeps_original_investment_qualification(database, monkeypatch):
    from backend.api import asset_analysis
    from backend.services.portfolio_history import period_inputs

    def wealth_view(view):
        view["data_quality"]["issues"] = []
        view["totals"] = dict.fromkeys(daily.WEALTH_TOTALS, 0)
        projection = {"status": "ok", "issues": [], "total_assets": 100, "total_liabilities": 100, "net_worth": 0}
        view["views"]["wealth_summary"] = projection
        view["views"]["get_wealth_overview"] = dict(
            schema_version="poc02.wealth-overview.v1", synthetic=True, currency="CNY", amount_unit="minor",
            minor_unit_scale=2, total_assets_minor=10000, total_liabilities_minor=10000, net_worth_minor=0,
            queried_at=view["captured_at"], data_updated_date=None, oldest_component_date=None, status="ok",
            issues=[], sources={}, scope="fixture", notice="isolated")
        view["views"]["get_manual_wealth_items"].update(status="ok", issues=[], synthetic=True,
                                                        queried_at=view["captured_at"], scope="fixture")
        return view

    db, contract, _ = database
    day = daily.ANNUAL_BOUNDARY_DAY
    cutoff = daily.boundary(day)
    original = wealth_view(_view(day))
    items_key = "get_manual_wealth_items"
    items = original["views"][items_key]["items"]
    items.append({**items[0], "id": 8, "kind": "liability", "item_type": "loan", "included_in_net_worth": True})
    def bind_scope(view):
        view["internal"]["registered_bank_scope"]["snapshot_id"] = view["snapshot_id"]

    monkeypatch.setattr("backend.services.wealth_service.freeze_investable_scope", bind_scope)
    monkeypatch.setattr(daily, "enabled", lambda *_: True)
    assert daily._retain_annual_observation(db, contract, 7, day, original) == ("PUBLISHED", 1)
    first = daily.read_latest(db, contract, day)

    def source(view_id, *, amount, late=False, item_id=8):
        candidate = wealth_view(_view(day))
        rows = candidate["views"][items_key]["items"]
        rows[0].update(current_value=999, original_value=999)
        rows.append({**items[2], "id": item_id, "current_value": amount, "original_value": amount})
        if late:
            rows[-1]["updated_at"] = (cutoff + timedelta(hours=1)).isoformat()
        ref = f"asset-view:v1:{view_id}"
        candidate.update(snapshot_id=ref, captured_at=(cutoff + timedelta(days=1)).isoformat())
        bind_scope(candidate)
        encoded = asset_views.dumps(candidate)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""INSERT INTO wealth_snapshots
              (id,portfolio_id,recorded_at,total_assets,total_liabilities,net_worth,investment_assets,
               non_investment_assets,pension_benefit_value,analysis_request_id,payload_json)
               VALUES (?,7,?,0,0,0,0,0,0,?,?)""",
                         (view_id, daily._sql_time(cutoff + timedelta(days=1)), ref, encoded))
        return {"snapshot_id": view_id, "evidence_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
                "at": cutoff + timedelta(days=2)}

    late = source(109, amount=110, late=True)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, **late) == (
        "NO_BETTER_BOUNDARY_EVIDENCE", 1)
    valid = source(110, amount=120)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, dry_run=True, **valid) == (
        "WOULD_APPEND_REVISION", 1)
    assert daily.read_latest(db, contract, day) == first
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, **valid) == ("PUBLISHED", 2)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=1, **valid) == ("REVISION_CONFLICT", 2)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=2, **valid) == (
        "NO_BETTER_BOUNDARY_EVIDENCE", 2)
    shared = daily.read_annual_transition(db, contract)
    second = shared["annual_opening"]
    assert second == shared["december_closing"]
    assert second["payload"]["sources"] == first["payload"]["sources"]
    assert second["payload"]["reference"]["investment_anchor_sha256"] == first["evidence_sha256"]
    assert second["evidence_sha256"] != first["evidence_sha256"]
    frozen = asset_views.load_view(db, 7, second["payload"]["reference"]["u1_ref"], contract)
    adopted = {row["source_ref"]: row for row in frozen["annual_registered_wealth"]["items"]}
    assert adopted["wealth:6"]["boundary_cny_amount"] == "100"
    assert adopted["wealth:8"]["boundary_cny_amount"] == "120"
    assert adopted["wealth:8"]["amendment_source"]["u1_payload_sha256"] == valid["evidence_sha256"]

    identities = {source: {"coverage": "UNKNOWN", "refs": set()} for source in daily.SOURCES}
    reviewed = {("IBKR", "a", day.isoformat(), 1, first["evidence_sha256"]): [
        ({"source_ref": "evidence:test", "net_value_cny": "150", "quality": "ESTIMATE"}, "receipt:test")
    ]}
    before = period_inputs._qualify_boundary(first, identities, reviewed=reviewed)
    after = period_inputs._qualify_boundary(second, identities, reviewed=reviewed)
    assert before["sources"] == after["sources"]
    assert after["sources"][0]["accounts"][0]["net_value_cny"] == "150"
    # A registered activity file remains sealed to its original investment cut.
    # A fresh reader must trust the retained revision, not an in-memory anchor.
    from sqlalchemy.orm import Session
    from backend.services.portfolio_history.registered_activity import _check_binding
    from copy import deepcopy
    seal = [1, first["evidence_sha256"]]
    cut = dict(date=day.isoformat(), revision=2, boundary_sha256=second["evidence_sha256"])
    engine = create_engine(f"sqlite:///{db}")
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        _check_binding(cut, seal, session, 7, second)
        _check_binding(cut, [2, cut["boundary_sha256"]], None, 7, None)
        forged = deepcopy(second)
        forged["payload"]["sources"].clear()
        for changed, binding, pid, record in (
            (cut, seal, 7, forged), (cut, seal, 8, second), (cut, [1, "f"*64], 7, second),
            ({**cut, "revision": 3}, seal, 7, second), ({**cut, "date": (day-timedelta(days=1)).isoformat()}, seal, 7, second),
            ({**cut, "boundary_sha256": "f"*64}, seal, 7, second),
        ):
            with pytest.raises(ValueError):
                _check_binding(changed, binding, session, pid, record)
        assert session.connection().connection.driver_connection.total_changes == 0
    engine.dispose()

    altered = {**second["payload"], "status": "UNKNOWN"}
    with daily._reader(db, contract) as (conn, pid):
        assert daily.read_boundary(conn, pid, day, revision=1) == first
        with pytest.raises(ValueError, match="DAILY_STATE_RECORD_INVALID"):
            daily.verify_annual_binding(conn, pid, 2, altered)



    monkeypatch.setattr(asset_analysis, "fixed_view",
                        lambda ref: asset_views.load_view(db, 7, ref, contract))
    ref = second["payload"]["reference"]["u1_ref"]
    web = asset_analysis.fixed_projection(ref, "wealth_summary")
    mcp = asset_views.frozen_result(frozen, "get_wealth_overview", {})
    from pocs.chatgpt_skills.contracts import Details
    assert web["data_quality"]["annual_wealth"] == mcp["data_quality"]["annual_wealth"]
    assert web["total_liabilities"] * 100 == mcp["total_liabilities_minor"]
    assert web["data_quality"]["annual_wealth"]["revision"] == 2
    assert web["data_quality"]["annual_wealth"]["observation_basis"] == "FROZEN_OBSERVATION"
    assert web["total_liabilities"] == 100  # Original frozen presentation.
    assert web["data_quality"]["annual_wealth"]["registered"]["coverage_by_scope"]["LIABILITY"]["qualified_subtotal_cny"] == "120.00"
    assert web["data_quality"]["annual_wealth"]["boundary_core_net_worth_cny"] is None
    filtered = asset_views.frozen_result(frozen, "get_manual_wealth_items", {"item_id": 8})
    assert Details.model_validate(filtered).data_quality["annual_wealth"] == filtered["data_quality"]["annual_wealth"]
    assert [item["source_ref"] for item in filtered["data_quality"]["annual_wealth"]["registered"]["items"]] == ["wealth:8"]

    new = source(112, amount=35, late=True, item_id=9)
    proof = {"portfolio_id": 7, "business_date": day.isoformat(), "u1_ref": "asset-view:v1:112",
             "u1_payload_sha256": new["evidence_sha256"], "items": [{
                 "source_ref": "wealth:9", "source_sha256": "a"*64, "amount_cny": "35",
                 "effective_at": cutoff.isoformat(), "observed_at": (cutoff + timedelta(hours=1)).isoformat(),
             }]}
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=2, **new) == (
        "NO_BETTER_BOUNDARY_EVIDENCE", 2)
    assert daily.retain_late_annual_evidence(db, contract, expected_revision=2, wealth_review=proof, **new) == (
        "PUBLISHED", 3)
    third = daily.read_annual_transition(db, contract)["annual_opening"]
    assert third["payload"]["sources"] == first["payload"]["sources"]
    third_view = asset_views.load_view(db, 7, third["payload"]["reference"]["u1_ref"], contract)
    read = asset_views.frozen_result(third_view, "get_manual_wealth_items", {"item_id": 9})
    amended, = read["data_quality"]["annual_wealth"]["registered"]["items"]
    assert amended["boundary_cny_amount"] == "35"
    assert amended["source_effective_at"] == cutoff.isoformat()
    assert amended["source_observed_at"] != amended["source_effective_at"]

    assert daily.retain_late_annual_evidence(db, contract, expected_revision=3, investment=True, **valid) == (
        "PUBLISHED", 4)
    fourth = daily.read_annual_transition(db, contract)
    assert fourth["annual_opening"] == fourth["december_closing"]
    assert fourth["annual_opening"]["payload"]["sources"] != first["payload"]["sources"]
    assert "investment_anchor_sha256" not in fourth["annual_opening"]["payload"]["reference"]


def test_annual_job_reuses_one_frozen_view_and_never_backdates_a_missed_capture(database, monkeypatch):
    from backend.services.portfolio_history import period_inputs
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    db, contract, _ = database
    day = daily.ANNUAL_BOUNDARY_DAY
    cutoff = daily.boundary(day)
    calls = []
    view = _view(day)
    view["totals"] = dict.fromkeys(daily.WEALTH_TOTALS, 0)
    monkeypatch.setattr(daily, "enabled", lambda *_: True)
    monkeypatch.setattr("backend.services.wealth_service.freeze_investable_scope", lambda _: None)
    monkeypatch.setattr(daily, "_snapshot", lambda *_: None)

    def capture(*args):
        calls.append(args)
        return view

    monkeypatch.setattr(daily, "_capture_observation", capture)
    assert (day.isoformat(), "NO_ANNUAL_BOUNDARY_EVIDENCE") in daily.run_retention(
        db, contract, at=cutoff + timedelta(hours=1))
    assert not calls and daily.read_latest(db, contract, day) is None
    assert daily.run_retention(db, contract, at=cutoff + timedelta(minutes=10))[0] == (
        day.isoformat(), "PUBLISHED")
    assert len(calls) == 1
    daily.run_retention(db, contract, at=cutoff + timedelta(minutes=11))
    assert len(calls) == 1

    with Session(create_engine(f"sqlite:///{db}")) as session:
        session.connection().exec_driver_sql("BEGIN")
        december = period_inputs.read_period_inputs(session, 7, daily.OPENING_DAY, day)
        january = period_inputs.read_period_inputs(session, 7, day, day + timedelta(days=1))
    shared = daily.read_annual_transition(db, contract)["annual_opening"]
    assert december["closing_boundary"] == january["opening_boundary"] == shared
    annual = asset_views.load_view(db, 7, shared["payload"]["reference"]["u1_ref"], contract)
    assert annual["captured_at"] == view["captured_at"]
    assert annual["views"] == view["views"]
    assert annual["totals"] == view["totals"]


def test_annual_observation_rolls_back_u1_when_boundary_write_fails(database, monkeypatch):
    db, contract, _ = database
    day = daily.ANNUAL_BOUNDARY_DAY
    view = _view(day)
    view["totals"] = dict.fromkeys(daily.WEALTH_TOTALS, 0)
    monkeypatch.setattr("backend.services.wealth_service.freeze_investable_scope", lambda _: None)

    def reject(*_):
        raise RuntimeError("simulated boundary failure")

    monkeypatch.setattr(daily, "_insert_revision", reject)
    with pytest.raises(RuntimeError, match="simulated boundary failure"):
        daily._retain_annual_observation(db, contract, 7, day, view)
    assert daily.read_latest(db, contract, day) is None
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM wealth_snapshots").fetchone()[0] == 0


def test_native_live_reference_cannot_replace_confirmed_boundary():
    day = daily.ANNUAL_BOUNDARY_DAY
    cutoff = daily.boundary(day)
    view = _view(day)
    cmb = view["views"]["get_manual_wealth_items"]["items"][0]
    cmb.update(current_value=999, original_value=None, stored_current_value=120,
               bank_balance={"scope": "CMB_COMBINED", "quality": "REFERENCE_PARTIAL"},
               value_as_of="2026-12-31", updated_at=(cutoff-timedelta(hours=1)).isoformat())
    projected = daily.project(day, view)
    assert projected["sources"][4]["accounts"][0]["components"][0]["cny_value"] == "120"
    assert cmb["current_value"] == 999


def test_guojin_manual_boundary_preserves_security_and_unknown_cash():
    day = date(2026, 12, 19)
    cutoff = daily.boundary(day)
    old = (cutoff - timedelta(hours=2)).isoformat()
    view = _view(day)
    a = view["data_quality"]["accounts"][0]
    a.update(broker="guojin", source="guojin_manual_market", complete=False,
             account_synced_at=old, positions_as_of=old, cash_as_of=None)
    item = view["data_quality"]["security_inputs"][1]
    item.update(price_as_of=old, currency="CNY", market_value_cny=500)
    result = daily.project(day, view)["sources"][2]["accounts"][0]
    assert result["source_coverage"] == "PARTIAL"
    assert result["reason"] == "MANUAL_MARKET_ACCOUNT_INCOMPLETE"
    assert [c["kind"] for c in result["components"]] == ["SECURITY"]
    assert result["components"][0]["cny_value"] == "500"
    a["positions_as_of"] = (cutoff + timedelta(minutes=1)).isoformat()
    result = daily.project(day, view)["sources"][2]["accounts"][0]
    assert result["components"][0]["quantity"] is None


@pytest.mark.parametrize("day", [date(2026, 12, 20), daily.ANNUAL_BOUNDARY_DAY])
def test_wealth_hook_shares_frozen_database_without_changing_boundary(database, monkeypatch, day):
    from contextlib import contextmanager

    db, contract, _ = database
    at = daily.boundary(day) + timedelta(minutes=10)
    original = _view(day)
    original["totals"] = dict.fromkeys(daily.WEALTH_TOTALS, 0)
    calls = []

    @contextmanager
    def freeze(*args):
        calls.append("freeze")
        yield "frozen-fixture.db", original
        calls.append("release")

    def retirement(path, pid, operation, args, *, frozen):
        assert (path, pid, operation, frozen) == ("frozen-fixture.db", 7, "get_retirement_overview", True)
        calls.append("retirement")
        return {"status": "partial"}

    def report(path, key, date, view):
        assert (path, key, date) == (db, contract, day)
        published = daily.read_latest(db, contract, day)
        assert published["revision"] == 1
        assert view["views"]["get_retirement_overview"] == {"status": "partial"}
        if day == daily.ANNUAL_BOUNDARY_DAY:
            link = view["daily_wealth_annual_u1"]
            assert link["u1_ref"] == published["payload"]["reference"]["u1_ref"]
            annual = asset_views.load_view(db, 7, link["u1_ref"], contract)
            assert "get_retirement_overview" not in annual["views"]
        else:
            assert "daily_wealth_annual_u1" not in view
            expected = daily.project(day, {**original, "snapshot_id": "current-observation"})
            assert published["evidence_sha256"] == daily._digest(expected)
        calls.append("report")
        raise RuntimeError("isolated report error")

    monkeypatch.setattr(daily, "enabled", lambda *_: True)
    monkeypatch.setattr(daily, "_snapshot", lambda *_: None)
    monkeypatch.setattr(daily, "_frozen_observation", freeze)
    monkeypatch.setattr("backend.services.asset_analysis.worker_call", retirement)
    monkeypatch.setattr("backend.services.wealth_service.freeze_investable_scope", lambda view: None)
    outcomes = daily.run_retention(db, contract, at=at, wealth_report_capture=report)
    assert (day.isoformat(), "PUBLISHED") in outcomes
    assert calls == ["freeze", "retirement", "report", "release"]
    assert "get_retirement_overview" not in original["views"]

    def catch_up(path, key, date, view):
        assert "daily_wealth_annual_u1" not in view
        calls.append("catch_up")

    catch_up.needs_capture = lambda _: True
    assert (day.isoformat(), "PUBLISHED") not in daily.run_retention(
        db, contract, at=at, wealth_report_capture=catch_up)
    assert calls[-4:] == ["freeze", "retirement", "catch_up", "release"]
    catch_up.needs_capture = lambda _: False
    daily.run_retention(db, contract, at=at, wealth_report_capture=catch_up)
    daily.run_retention(db, contract, at=at + timedelta(hours=1), wealth_report_capture=catch_up)
    assert calls.count("freeze") == 2


def test_annual_retry_stays_in_shared_window_and_preserves_existing(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    from unittest.mock import Mock

    clock = datetime(2027, 1, 1, 0, 10, tzinfo=daily.BJT)

    class Local(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(daily, "datetime", Local)
    monkeypatch.setattr(daily, "enabled", lambda *_: True)
    monkeypatch.setattr(daily, "read_latest", Mock(side_effect=[None, {"revision": 1}, {"revision": 1}]))
    retention = Mock(side_effect=[RuntimeError("capture failed"), []])
    monkeypatch.setattr(daily, "run_retention", retention)
    scheduler = BackgroundScheduler()
    daily.register_scheduler(scheduler, "fixture.db", "/tmp/unconfigured-contract.json")
    task, = scheduler.get_jobs()
    for minute in (10, 20, 40, 53):
        clock = clock.replace(minute=minute)
        assert task.trigger.get_next_fire_time(None, clock) == clock
        assert daily.pending_window(clock.date(), clock)
        task.func()
    assert retention.call_count == 2
    assert task.trigger.get_next_fire_time(clock, clock) == datetime(2027, 1, 2, 0, 10, tzinfo=daily.BJT)
