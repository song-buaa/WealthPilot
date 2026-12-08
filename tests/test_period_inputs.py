from contextlib import closing
from datetime import date, timedelta
import sqlite3
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.action.ownership import stored_account_ref
from backend.services.portfolio_history import daily_state as daily
from backend.services.portfolio_history.period_events import append_period_evidence, economic_revision, KINDS
from backend.services.portfolio_history.period_inputs import latest_business_date, read_period_inputs
from backend.services.portfolio_history.query import query
from tests.test_daily_asset_state import database, _view  # noqa: F401


def test_namespaced_events_shared_read_and_revision(database):
    path, contract, _ = database
    start, end = date(2026, 12, 30), date(2027, 1, 2)
    view = _view(start)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""INSERT INTO wealth_items (id,portfolio_id,kind,name,item_type,category,source_type,
                   sync_mode,current_value,currency,fx_rate_to_cny,included_in_net_worth,
                   already_investment_accounted,value_as_of,last_verified_at,updated_at,created_at)
                   VALUES (6,7,'ASSET','fixture','bank_cash','bank','MANUAL','MANUAL',100,'CNY',
                   1,1,0,'2026-12-28','2026-12-28','2026-12-28','2026-12-28')""")
    daily.publish(path, contract, 7, daily.project(start, view), reason="DAILY_CAPTURE")
    event = {"kind": "EXTERNAL_CASH", "economic_id": "cash1", "source_event_id": "bank-1",
             "business_date": "2026-12-31", "currency": "CNY", "native_amount": "8", "direction": "IN"}
    engine = create_engine(f"sqlite:///{path}")

    def ingest(events, sha, coverage=None):
        raw = sha.encode()
        with Session(engine) as session:
            return append_period_evidence(session, 7, "CMB_CHAOCHAOBAO", "wealth:6", channel="fixture",
                                          source_sha256=sha256(raw).hexdigest(), start=start, end=end, events=events,
                                          source_document=raw, coverage_proof=coverage, definition_document=b"definition")

    ref = ingest([event], "a")
    assert ref == ingest([event], "a")
    ingest([{**event, "source_event_id": "secondary"}], "b")
    with pytest.raises(ValueError, match="REVISION_CONFLICT"):
        ingest([{**event, "native_amount": "9"}], "c")
    ingest([{**event, "native_amount": "9", "supersedes_sha256": economic_revision(event)}], "c",
           {"complete_kinds": sorted(KINDS), "definition_sha256": sha256(b"definition").hexdigest()})
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA query_only=ON")
        connection.exec_driver_sql("BEGIN")
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            result = read_period_inputs(session, 7, start, end)
            assert latest_business_date(session, 7, start, end) == start
            assert result["opening_boundary"]["revision"] == 1 and result["closing_boundary"] is None
            assert len(result["events"]) == 1
            assert result["events"][0]["cny_amount"] == "9"
            assert [x["source"] for x in result["sources"]] == list(daily.SOURCES)
            cmb = result["sources"][4]
            assert cmb["accounts"][0]["principal_coverage"] == "COMPLETE"
            assert cmb["coverage"] == "PARTIAL"
            assert any("INTEREST" in receipt["no_activity_kinds"] for receipt in cmb["intervals"])
            assert result["sources"][5]["accounts"][0]["principal_coverage"] == "UNKNOWN"
            legacy = query(session, 7)
            assert legacy["items"] == legacy["accounts"] == legacy["coverage"] == []
    engine.dispose()


def test_ibkr_fx_dedup_retains_both_currency_legs_and_zero_commission(database):
    from app.models import Position
    from backend.services.portfolio_history.imports import import_batch
    path, contract, _ = database
    start = date(2026, 12, 31)
    end = start + timedelta(days=2)
    view = _view(start)
    ref = stored_account_ref(7, SimpleNamespace(broker="snowball", broker_account_id="fixture", platform="IBKR"))
    view["data_quality"]["accounts"][0]["account_ref"] = ref
    daily.publish(path, contract, 7, daily.project(start, view), reason="DAILY_CAPTURE")
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        session.add(Position(portfolio_id=7, name="fixture", platform="IBKR", asset_class="固收",
                             broker="snowball", broker_account_id="fixture", currency="USD", quantity=1))
        session.commit()
    proof = {"coverage_start": daily.boundary(start).isoformat(),
             "coverage_end": daily.boundary(end).isoformat(), "source_timezone": "UTC",
             "scope": "account", "evidence_ref": "fixture"}
    for channel, sha, fee in (("ibkr_flex", "a", None), ("ibkr_trade_confirmation", "b", "0")):
        with Session(engine) as session:
            import_batch(session, 7, "ibkr", "fixture", channel, sha * 64, [], proof, {
                "fx_conversions": [{"kind": "FX_CONVERSION", "external_id": "same-fee", "side": "BUY",
                                    "executed_at": "2026-12-31T18:00:00+00:00", "pair": "USD.CNH",
                                    "quantity": "1", "price": "7", "commission": fee,
                                    "commission_currency": "USD" if fee is not None else None}]})
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA query_only=ON")
        connection.exec_driver_sql("BEGIN")
        with Session(bind=connection) as session:
            event, = read_period_inputs(session, 7, start, end)["events"]
            assert event["business_date"] == "2027-01-01"
            assert event["legs"] == [{"currency": "USD", "amount": "1"}, {"currency": "CNH", "amount": "-7"}]
            assert event["commission"] == "0" and event["commission_currency"] == "USD"
            assert query(session, 7)["items"] == []
    engine.dispose()


def test_transfer_counterleg_across_period_is_evidence_not_a_second_event():
    from backend.services.portfolio_history.period_inputs import _matched_transfers
    out = {"kind": "CASH_TRANSFER", "transfer_scope": "INTERNAL", "transfer_ref": "wire-1",
           "event_ref": "out", "direction": "OUT", "native_amount": "-12", "cny_amount": "-12",
           "currency": "CNY", "business_date": "2026-12-31", "account_ref": "a",
           "quality": "FACT", "issues": []}
    incoming = {**out, "event_ref": "in", "direction": "IN", "native_amount": "12",
                "business_date": "2027-01-01", "account_ref": "b", "issues": []}
    _matched_transfers([out, incoming], "2026-12-01", "2027-01-01")
    assert out["matched_transfer_leg_ref"] == "in"
    assert out["issues"] == ["TRANSFER_COUNTERLEG_OUTSIDE_PERIOD"]
    sole = {**out, "transfer_ref": "wire-2", "issues": []}
    _matched_transfers([sole], "2026-12-01", "2027-01-01")
    assert sole["quality"] == sole["transfer_scope"] == "UNKNOWN"
    assert sole["cny_amount"] is None


def test_historical_alias_can_resolve_retired_position_from_exact_owner_run(database):
    from services.broker_sync.models import PositionSnapshotRun
    from backend.services.portfolio_history.period_inputs import _account_aliases
    path, contract, _ = database
    day = date(2026, 12, 31)
    daily.publish(path, contract, 7, daily.project(day, _view(day)), reason="DAILY_CAPTURE")
    record = daily.read_latest(path, contract, day)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        session.add(PositionSnapshotRun(id=4, portfolio_id=7, broker="snowball",
                                        account_id="retired-fixture", status="success"))
        session.commit()
    with Session(engine) as session:
        assert _account_aliases(session, 7, record)[("IBKR", "retired-fixture")] == {"a"}
        assert _account_aliases(session, 8, record) == {}
    engine.dispose()


@pytest.mark.parametrize(("symbol", "key", "expected"), [
    ("NVDA:US", "conid:4815747", "NVDA:US"),
    ("NVDA", "conid:4815747", None),
    ("BTC:CRYPTO", "listing:BTC:CRYPTO:USD:CRYPTO_SPOT", "BTC:CRYPTO"),
    ("IB01:LSE", "conid:354802220", "IB01:LSE"),
])
def test_execution_matches_boundary_standard_symbol_only_when_proven(symbol, key, expected):
    from backend.services.portfolio_history.period_inputs import _project
    row = SimpleNamespace(kind="EXECUTION", currency="USD", instrument_key=key, import_id="receipt",
                          symbol=symbol, external_id="fixture")
    event = _project(row, {"symbol": symbol, "price": "3", "quantity": "1", "multiplier": "1",
                           "executed_at": "2026-12-31T06:00:00+00:00", "side": "BUY"},
                     "account", "IBKR", uncertain=False)
    assert event["instrument_ref"] == expected
    assert event["native_instrument_ref"] == key
    assert ("EVENT_CANONICAL_INSTRUMENT_UNPROVEN" in event["issues"]) is (expected is None)
