from contextlib import closing
from datetime import date, datetime, timedelta, timezone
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



def test_latest_business_date_without_daily_table_through_readonly_authorizer(tmp_path):
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot

    path = tmp_path / "unmigrated.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE portfolios (id INTEGER PRIMARY KEY)")
    with readonly_snapshot(path) as connection:
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            day = date(2026, 12, 13)
            assert latest_business_date(session, 7, day, day) is None


@pytest.mark.parametrize(("kind", "selection", "start", "end", "effective_end"), [
    ("week", "current", date(2037, 12, 7), date(2037, 12, 14), date(2037, 12, 12)),
    ("week", "previous", date(2037, 11, 30), date(2037, 12, 7), date(2037, 12, 7)),
    ("month", "current", date(2037, 12, 1), date(2038, 1, 1), date(2037, 12, 12)),
    ("month", "previous", date(2037, 11, 1), date(2037, 12, 1), date(2037, 12, 1)),
    ("quarter", "current", date(2037, 10, 1), date(2038, 1, 1), date(2037, 12, 12)),
    ("quarter", "previous", date(2037, 7, 1), date(2037, 10, 1), date(2037, 10, 1)),
    ("ytd", "current", date(2037, 1, 1), date(2037, 12, 13), date(2037, 12, 12)),
    ("year", "previous", date(2036, 1, 1), date(2037, 1, 1), date(2037, 1, 1)),
])
def test_presets_resolve_through_production_readonly_authorizer(database, kind, selection, start, end, effective_end):
    from backend.services.portfolio_history.period_performance import query_performance
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot

    path, contract, _ = database
    opening, latest = date(2037, 12, 1), date(2037, 12, 12)
    for day in (opening, latest, date(2037, 12, 14)):
        daily.publish(path, contract, 7, daily.project(day, _view(day)), reason="DAILY_CAPTURE")

    request = {"period": {"preset": {"kind": kind, "selection": selection}}, "dimension": "portfolio"}
    with readonly_snapshot(path, contract) as connection:
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            result = query_performance(session, 7, request, at=datetime(2037, 12, 13, tzinfo=timezone.utc))

    assert (result.requested_period.start, result.requested_period.end) == (start, end)
    assert (result.effective_period.start, result.effective_period.end) == (start, effective_end)
    assert (result.opening_boundary is not None) == (start == opening)
    assert (result.closing_boundary is not None) == (effective_end in (opening, latest))
    assert result.portfolio.net_investment_gain.status == "UNKNOWN"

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
           {"complete_kinds": sorted(KINDS), "definition_sha256": sha256(b"definition").hexdigest(),
            "identity_account_refs": ["wealth:6"]})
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
            assert cmb["identity_coverage"] == "COMPLETE"
            assert any("INTEREST" in receipt["no_activity_kinds"] for receipt in cmb["intervals"])
            assert result["sources"][5]["accounts"][0]["principal_coverage"] == "UNKNOWN"
            legacy = query(session, 7)
            assert legacy["items"] == legacy["accounts"] == legacy["coverage"] == []
    engine.dispose()



def test_instrument_receipt_is_visible_without_upgrading_account_or_roster(database):
    from app.models import Position
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot

    path, contract, _ = database
    start, end = date(2026, 12, 28), date(2026, 12, 29)
    account = stored_account_ref(7, SimpleNamespace(broker="snowball", broker_account_id="fixture", platform="IBKR"))
    for day in (start, end):
        view = _view(day)
        view["data_quality"]["accounts"][0]["account_ref"] = account
        security = view["data_quality"]["security_inputs"][1]
        old = (daily.boundary(day) - timedelta(hours=2)).isoformat()
        view["data_quality"]["security_inputs"] = [
            {**security, "id": i, "account_ref": account, "security_symbol": symbol, "currency": "CNY",
             "price_as_of": old, "original_value": amount, "market_value_cny": amount}
            for i, symbol, amount in [(2, "SPY:US", 500), (3, "QQQ:US", 700)]
        ]
        daily.publish(path, contract, 7, daily.project(day, view), reason="DAILY_CAPTURE")

    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        session.add(Position(portfolio_id=7, name="fixture", platform="IBKR", asset_class="固收",
                             broker="snowball", broker_account_id="fixture", currency="USD", quantity=1))
        session.commit()
    definition = b"synthetic full instrument statement"
    raw = b"synthetic SPY statement"
    kinds = ["EXECUTION", "SECURITY_TRANSFER", "SCOPE_CHANGE", "CORPORATE_ACTION",
             "DIVIDEND", "INTEREST", "FEE", "TAX"]
    coverage = {"definition_sha256": sha256(definition).hexdigest(), "complete_kinds": kinds,
                "instrument_ref": "SPY:US"}

    def ingest(session, proof, events=None):
        return append_period_evidence(session, 7, "ibkr", "fixture", channel="fixture",
                                      source_sha256=sha256(raw).hexdigest(), start=start, end=end,
                                      events=events or [], source_document=raw,
                                      coverage_proof=proof, definition_document=definition)

    with Session(engine) as session:
        with pytest.raises(ValueError, match="PERIOD_COVERAGE_PROOF_INVALID"):
            ingest(session, {**coverage, "identity_account_refs": [account]})
        event = {"kind": "FEE", "economic_id": "fee", "source_event_id": "fee",
                 "business_date": start.isoformat(), "currency": "CNY", "native_amount": "-1",
                 "direction": "OUT", "instrument_ref": "QQQ:US"}
        with pytest.raises(ValueError, match="PERIOD_COVERAGE_PROOF_CONTRADICTS_EVENTS"):
            ingest(session, coverage, [event])
        receipt = ingest(session, coverage)
    engine.dispose()

    with readonly_snapshot(path, contract) as connection:
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            inputs = read_period_inputs(session, 7, start, end)
    ibkr = inputs["sources"][0]
    instrument_receipt, = ibkr["intervals"]
    assert instrument_receipt["source_ref"] == receipt
    assert instrument_receipt["instrument_ref"] == "SPY:US"
    assert instrument_receipt["complete_kinds"] == sorted(kinds)
    assert instrument_receipt["source_sha256"] == sha256(raw).hexdigest()
    assert ibkr["identity_coverage"] == "PARTIAL"
    scoped_account = next(row for row in ibkr["accounts"] if row["account_ref"] == account)
    assert scoped_account["principal_coverage"] == scoped_account["attribution_coverage"] == "UNKNOWN"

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


def test_hsbc_association_needs_shared_reference_and_exact_authoritative_legs():
    from backend.services.portfolio_history.period_inputs import _associate_hsbc_transfers, _matched_transfers

    ref = "hsbc:" + "f" * 64
    bank = dict(kind="CASH_TRANSFER", direction="OUT", source_type="HSBC_ONE",
                account_ref="bank", business_date="2026-12-18", event_ref="bank-leg",
                transfer_ref=ref, transfer_scope="UNKNOWN", native_amount="-110", currency="HKD",
                quality="FACT", issues=[])
    broker = dict(kind="EXTERNAL_CASH", direction="IN", source_type="IBKR",
                  account_ref="ibkr", business_date="2026-12-21", event_ref="broker-leg",
                  transfer_ref=ref, native_amount="110", currency="HKD", quality="FACT", issues=[])
    for override in ({"transfer_ref": None}, {"source_type": "TIGER"}, {"native_amount": "109.99"},
                     {"quality": "UNKNOWN"}, {"business_date": "2026-12-17"}):
        left, right = dict(bank), {**broker, **override}
        _associate_hsbc_transfers([left, right])
        assert left["transfer_scope"] == "UNKNOWN" and right["kind"] == "EXTERNAL_CASH"
    ambiguous = [dict(bank), dict(broker), {**broker, "event_ref": "another-leg"}]
    _associate_hsbc_transfers(ambiguous)
    assert ambiguous[0]["transfer_scope"] == "UNKNOWN"
    legs = [bank, broker]
    _associate_hsbc_transfers(legs)
    _matched_transfers(legs, "2026-12-13", "2026-12-20")
    assert broker["kind"] == "CASH_TRANSFER" and bank["transfer_scope"] == "INTERNAL"
    assert bank["matched_transfer_leg_ref"] == "broker-leg"
    assert bank["issues"] == ["TRANSFER_COUNTERLEG_OUTSIDE_PERIOD"]

    from backend.services.portfolio_history.period_performance import _principal_flows
    from backend.services.portfolio_history.period_performance_contracts import PeriodEvent

    bank["cny_amount"] = broker["cny_amount"] = None
    legs = tuple(PeriodEvent.model_validate(item) for item in legs)
    scope = {"bank", "ibkr"}
    assert _principal_flows(legs, scope, scope, set(), False) == ([], ())
    assert _principal_flows(legs[:1], scope, scope, set(), False)[1] == ("TRANSFER_RECONCILIATION_UNVERIFIED",)
    flows, issues = _principal_flows(legs[:1], {"bank"}, scope, set(), True)
    assert flows == [legs[0]] and issues == ()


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


def test_spot_opening_estimate_reaches_period_reader_without_proving_principal(database, monkeypatch):
    import json
    from hashlib import sha256
    from app import asset_views
    from services.broker_sync.models import PositionSnapshotRun
    from tests.test_daily_asset_state import _snapshot

    path, contract, _ = database
    day = daily.OPENING_DAY
    view = _view(day)
    view["captured_at"] = daily.OPENING_CAPTURE.isoformat()
    view["data_quality"]["accounts"][0].update(broker="binance", source="binance_spot_account")
    _snapshot(database, day, view)
    # Signs and quantities are synthetic. This exercises the original #100
    # byte-pin, B-1 projection, persisted scope, and the same A read path.
    view["data_quality"]["security_inputs"][0].update(broker="binance", ticker="CASH-CNY",
        symbol="CASH-CNY:SH", broker_security_type="CASH", quantity=4, original_value=4, market_value_cny=4)
    view["data_quality"]["security_inputs"][1].update(broker="binance", ticker="BTC",
        symbol="BTC:CRYPTO", broker_security_type="CRYPTO_SPOT", price_as_of="2026-11-30T14:00:00+00:00",
        currency="CNY", original_value=5, market_value_cny=5)
    encoded = asset_views.dumps(view)
    monkeypatch.setattr(daily, "OPENING_HASH", sha256(encoded.encode()).hexdigest())
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE wealth_snapshots SET payload_json=? WHERE id=100", (encoded,))
    daily.retain_opening(path, contract)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        receipt = {"source": "binance_spot_account", "complete": True, "source_completeness": "SPOT_RESPONSE_ONLY",
                   "coverage": ["SPOT_ONLY"], "outside_scope": ["MARGIN", "FUTURES"], "unvalued_assets": [],
                   "published_positions": {"count": 2}, "balance_inventory": [
                       {"asset": "CNY", "quantity": "4", "free": "3", "locked": "1"},
                       {"asset": "BTC", "quantity": "1", "free": "1", "locked": "0"}]}
        session.add(PositionSnapshotRun(id=4, portfolio_id=7, broker="binance",
                         account_id="spot-fixture", status="success", context_json=json.dumps(receipt)))
        session.commit()
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA query_only=ON")
        connection.exec_driver_sql("BEGIN")
        with Session(bind=connection) as session:
            out = read_period_inputs(session, 7, day, day + timedelta(days=1))
    opening = out["opening_boundary"]
    assert opening["status"] == "PARTIAL"
    assert opening["payload"]["reference"]["u1_payload_sha256"] == daily.OPENING_HASH
    qualification, = out["boundary_qualifications"]
    assert qualification["evidence_sha256"] == opening["evidence_sha256"]
    spot = next(r for r in qualification["sources"] if r["source"] == "BINANCE_SPOT")
    assert spot["accounts"][0]["quality"] == "ESTIMATE"
    assert spot["accounts"][0]["net_value_cny"] == "9"
    source = next(r for r in out["sources"] if r["source"] == "BINANCE_SPOT")
    assert source["identity_coverage"] == "PARTIAL"
    assert source["accounts"][0]["principal_coverage"] == "UNKNOWN"
    # Same multiset but quantities assigned to the wrong assets must lose the estimate.
    receipt["balance_inventory"][0] = {"asset": "CNY", "quantity": "1", "free": "1", "locked": "0"}
    receipt["balance_inventory"][1] = {"asset": "BTC", "quantity": "4", "free": "3", "locked": "1"}
    with closing(sqlite3.connect(path)) as fixture_writer, fixture_writer:
        fixture_writer.execute("UPDATE position_snapshot_runs SET context_json=? WHERE id=4", (json.dumps(receipt),))
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA query_only=ON")
        connection.exec_driver_sql("BEGIN")
        with Session(bind=connection) as session:
            rejected = read_period_inputs(session, 7, day, day + timedelta(days=1))
    spot = next(r for r in rejected["boundary_qualifications"][0]["sources"] if r["source"] == "BINANCE_SPOT")
    assert spot["accounts"][0]["net_value_cny"] is None
    assert spot["accounts"][0]["quality"] == "UNKNOWN"
    engine.dispose()


def test_scope_change_cannot_double_count_a_linked_transfer():
    from backend.services.portfolio_history.period_inputs import _link_embedded_events
    event = {"kind": "SCOPE_CHANGE", "included_in_economic_id": "wire-1", "account_ref": "a",
             "direction": "IN", "cny_amount": "20", "quality": "FACT", "issues": []}
    leg = {"kind": "CASH_TRANSFER", "economic_id": "wire-1", "account_ref": "a",
           "event_ref": "transfer-ref", "transfer_scope": "EXTERNAL", "direction": "IN"}
    _link_embedded_events([event, leg])
    assert event["included_in_event_ref"] == leg["event_ref"]
    broken = {**event, "account_ref": "b", "issues": []}
    broken.pop("included_in_event_ref")
    _link_embedded_events([broken, leg])
    assert broken["quality"] == "UNKNOWN" and broken["cny_amount"] is None


@pytest.mark.parametrize(("mode", "expected"), [
    ("valid", "INTERNAL"), ("wrong_date", "UNKNOWN"), ("missing_fx", "UNKNOWN"),
    ("different_cny_values", "UNKNOWN"), ("missing_counterleg", "UNKNOWN"),
])
def test_cross_currency_transfer_requires_exact_common_value_and_authoritative_legs(mode, expected):
    from backend.services.portfolio_history.period_inputs import _matched_transfers

    out = {"kind": "CASH_TRANSFER", "transfer_scope": "INTERNAL", "transfer_ref": "linked-receipt",
           "event_ref": "out", "direction": "OUT", "native_amount": "-10", "cny_amount": "-70",
           "currency": "USD", "business_date": "2027-01-01", "account_ref": "a",
           "fx_ref": {"pair": "USD/CNY", "source": "fixture", "rate_date": "2027-01-01", "rate": "7"},
           "quality": "FACT", "issues": []}
    into = {**out, "currency": "CNY", "event_ref": "into", "direction": "IN", "native_amount": "70",
            "cny_amount": "70", "business_date": "2027-01-02", "fx_ref": None,
            "account_ref": "b", "issues": []}
    if mode == "wrong_date":
        out["fx_ref"]["rate_date"] = "2027-01-03"
    if mode == "missing_fx":
        out["fx_ref"] = None
    if mode == "different_cny_values":
        into.update(cny_amount="69", native_amount="69")
    _matched_transfers([out] if mode == "missing_counterleg" else [out, into], "2027-01-01", "2027-02-01")
    assert out["transfer_scope"] == expected
    if expected == "INTERNAL":
        assert out["matched_transfer_leg_ref"] == "into"
        assert into["matched_transfer_leg_ref"] == "out"
    else:
        assert out["quality"] == "UNKNOWN" and out["cny_amount"] is None


def test_reviewed_boundary_remains_partial_and_is_pinned_to_revision(database):
    from backend.services.portfolio_history.period_events import valuation_owner_binding
    import json
    from hashlib import sha256
    path, contract, _ = database
    start, end = date(2026, 12, 7), date(2026, 12, 9)
    start_view, end_view = _view(start), _view(end)
    daily.publish(path, contract, 7, daily.project(start, start_view), reason="DAILY_CAPTURE")
    daily.publish(path, contract, 7, daily.project(end, end_view), reason="DAILY_CAPTURE")
    last = daily.read_latest(path, contract, end)
    from sqlite3 import connect
    with closing(connect(path)) as db, db:
        db.execute("""INSERT INTO wealth_items (id,portfolio_id,kind,name,item_type,category,source_type,
                   sync_mode,current_value,currency,fx_rate_to_cny,included_in_net_worth,
                   already_investment_accounted,value_as_of,last_verified_at,updated_at,created_at)
                   VALUES (6,7,'ASSET','fixture','bank_cash','bank','MANUAL','MANUAL',100,'CNY',
                   1,1,0,'2026-12-06','2026-12-06','2026-12-06','2026-12-06')""")
    raw = b"fixture private report"
    sha = sha256(raw).hexdigest()
    cutoff = daily.boundary(end)
    proof = {"business_date": end.isoformat(), "revision": last["revision"],
             "evidence_sha256": last["evidence_sha256"], "source_sha256": sha,
             "basis": "RECONCILED_COMPONENTS", "source_ref": "fixture:bank",
             "owner_binding": valuation_owner_binding(7, "CMB_CHAOCHAOBAO", "wealth:6"),
             "valuation_at": (cutoff - timedelta(hours=2)).isoformat(),
             "observed_at": (cutoff + timedelta(hours=1)).isoformat(),
             "finance_coverage": "NOT_APPLICABLE", "settlement_coverage": "COMPLETE",
             "inventory_coverage": "COMPLETE", "continuity": "RECONCILED", "net_value_cny": "123.45"}
    engine = create_engine(f"sqlite:///{path}")

    def write(value):
        with Session(engine) as session:
            return append_period_evidence(session, 7, "CMB_CHAOCHAOBAO", "wealth:6", channel="review",
                source_sha256=sha, start=start, end=end, events=[], source_document=raw,
                reviewed_boundary_document=json.dumps(value).encode())

    with pytest.raises(ValueError, match="OPENING_PROOF_IMMUTABLE"):
        write({**proof, "business_date": daily.OPENING_DAY.isoformat()})
    with pytest.raises(ValueError, match="CLOCK_INVALID"):
        write({**proof, "valuation_at": (cutoff + timedelta(minutes=1)).isoformat()})
    with pytest.raises(ValueError, match="OWNER_MISMATCH"):
        write({**proof, "owner_binding": valuation_owner_binding(7, "HSBC_ONE", "wealth:7")})
    with pytest.raises(ValueError, match="CONTINUITY"):
        write({**proof, "continuity": "UNKNOWN"})
    write(proof)

    def read():
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA query_only=ON")
            connection.exec_driver_sql("BEGIN")
            with Session(bind=connection) as session:
                out = read_period_inputs(session, 7, start, end)
        assert out["closing_boundary"]["status"] == "PARTIAL"
        return next(group["accounts"][0] for group in out["boundary_qualifications"][1]["sources"]
                    if group["source"] == "CMB_CHAOCHAOBAO")

    assert read()["net_value_cny"] == "123.45" and read()["quality"] == "ESTIMATE"
    assert daily.read_latest(path, contract, end)["evidence_sha256"] == last["evidence_sha256"]
    daily.publish(path, contract, 7, daily.project(end, _view(end, cash=-30)),
                  expected_revision=1, reason="LATE_BOUNDARY_EVIDENCE")
    assert read()["net_value_cny"] is None
    engine.dispose()


def test_reviewed_non_applicable_principal_kind_needs_interval_and_yields_to_conflict():
    from backend.services.portfolio_history.period_inputs import _coverage
    from backend.services.portfolio_history.period_events import PRINCIPAL_KINDS
    start, end = date(2026, 12, 1), date(2026, 12, 9)
    a, b = daily.boundary(start).isoformat(), daily.boundary(end).isoformat()
    receipt = {"start_at": a, "end_at": b, "complete_kinds": sorted(PRINCIPAL_KINDS - {"SECURITY_TRANSFER"}),
               "not_applicable_kinds": ["SECURITY_TRANSFER"]}
    assert _coverage("a", [receipt], [], a, b)["principal_coverage"] == "COMPLETE"
    assert _coverage("a", [{**receipt, "not_applicable_kinds": []}], [], a, b)["principal_coverage"] == "PARTIAL"
    fact = {"account_ref": "a", "kind": "SECURITY_TRANSFER", "business_date": "2026-12-04",
            "quality": "FACT", "issues": []}
    assert _coverage("a", [receipt], [fact], a, b)["principal_coverage"] == "PARTIAL"


@pytest.mark.parametrize("r3", [False, True])
def test_bound_earn_reward_reaches_period_inputs_once_without_complete_returns(database, r3):
    import json
    from services.broker_sync.models import PositionSnapshotRun
    from backend.services.portfolio_history.period_performance_contracts import PeriodInputsV1
    path, contract, _ = database
    start, end = date(2026, 12, 21), date(2026, 12, 22)
    engine = create_engine(f'sqlite:///{path}')
    for run, day in ((4, start), (5, end)):
        clock = daily.boundary(day) - timedelta(hours=2)
        view = _view(day)
        view['data_quality']['accounts'][0].update(broker='binance', source='binance_spot_account', last_good_run_id=run)
        for item in view['data_quality']['security_inputs']:
            item['broker']='binance'
        daily.publish(path, contract, 7, daily.project(day, view), reason='DAILY_CAPTURE')
        rewards = [] if run == 4 else [dict(asset='USDT',productId='p',rewardId=1,type='BONUS',rewards='0.1',time=int(daily.boundary(start).timestamp()*1000))]
        receipt = dict(usdt_flexible_observation=dict(endpoints={'position':dict(status='OBSERVED_EMPTY',rows=[],observed_at=clock.isoformat()),
            'history/rewardsRecord':dict(status='OBSERVED' if rewards else 'OBSERVED_EMPTY',rows=rewards,observed_at=clock.isoformat(),page_sha256=['a'*64])}))
        if r3:
            receipt.update(binance_valuation={"schema":"wp.binance.valuation.v1", "status":"PARTIAL",
                              "assets":{coin:dict(source_status="RECONCILED", earn_quantity="1") for coin in ("BTC","USDC")}},
                           balance_inventory=[{"asset":"LDBTC"}, {"asset":"LDUSDC"}, {"asset":"LDUSDC"}])
            for coin in ("BTC", "USDC"):
                product = dict(asset=coin, productId="x")
                rows = [] if run == 4 else [dict(product, rewardId=1, type="REALTIME", rewards=".00007",
                                              time=int(daily.boundary(start).timestamp()*1000))]
                receipt[coin.lower()+"_flexible_observation"] = dict(
                    scope=coin+"_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
                    history_window_ms=dict(startTime=int(daily.boundary(start).timestamp()*1000),
                                           endTime=int(clock.timestamp()*1000)),
                    endpoints={**{kind:dict(rows=[product], status="OBSERVED", observed_at=clock.isoformat(),
                                            total=1, page_sha256=["c"*64]) for kind in ("position","list")},
                               "history/rewardsRecord": dict(rows=rows,total=len(rows),identity_coverage="UNIQUE_OBSERVED",
                                                             observed_at=clock.isoformat(),status="OBSERVED" if rows else "OBSERVED_EMPTY",
                                                             page_sha256=["b"*64])})
        with Session(engine) as session:
            session.add(PositionSnapshotRun(id=run,portfolio_id=7,broker='binance',account_id='fixture',status='success',sync_source='api',finished_at=clock.replace(tzinfo=None),context_json=json.dumps(receipt)))
            session.commit()
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA query_only=ON")
        connection.exec_driver_sql("BEGIN")
        with Session(bind=connection) as session:
            result=read_period_inputs(session,7,start,end)
            again=read_period_inputs(session,7,start,end)
    facts=[event for event in result['events'] if event['source_type']=='BINANCE_SPOT' and event['kind']=='INTEREST']
    assert {e["currency"]: e["native_amount"] for e in facts} == (
        {"USDT": "0.1", "USDC": "0.00007", "BTC":"0.00007"} if r3 else {"USDT": "0.1"})
    assert len({e["event_ref"] for e in facts}) == len(facts) == (3 if r3 else 1)
    assert all(e["cny_amount"] is None for e in facts)
    assert not any(e["kind"] in {"CASH_TRANSFER", "EXTERNAL_CASH"} for e in result["events"])

    assert facts[0]['event_ref'] in {row['event_ref'] for row in again['events']}
    assert PeriodInputsV1.model_validate(result)
    source=next(row for row in result['sources'] if row['source']=='BINANCE_SPOT')
    expected = "BINANCE_EARN_BOUNDARY_COVERAGE_UNVERIFIED" if r3 else "BINANCE_EARN_PERIOD_ACTIVITY_UNVERIFIED"
    assert expected in source["reasons"]
    assert source['accounts'][0]['principal_coverage'] != 'COMPLETE'
    engine.dispose()
