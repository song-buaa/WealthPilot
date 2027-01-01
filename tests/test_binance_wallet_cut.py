"""Synthetic SQLite boundary replay with no provider or app runtime."""
from datetime import date
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.broker_sync.binance.flexible_evidence import _position
from backend.services.portfolio_history.period_estimates import owner_digest


DAY = date(2025, 1, 1)
BOOK = SimpleNamespace(account_ref="local", owner_digest=owner_digest(7, "BINANCE_SPOT", "demo", "local"))


def document(run):
    account = dict(source="binance_spot_account", account_ref=BOOK.account_ref,
                   source_ref=f"position-sync-run:{run}")
    return dict(revision=1, evidence_sha256="c"*64,
                payload=dict(sources=[dict(source="BINANCE_SPOT", accounts=[account])]))


def observation(hour, *, with_page=True, registered=False):
    clock = f"2024-12-31T{hour:02d}:00:00+00:00"
    meta = dict(source="binance_spot_account", source_completeness="SPOT_RESPONSE_ONLY",
                account_response_at=clock, balance_inventory=[
                    dict(asset=asset, free=value, locked="0", quantity=value)
                    for asset, value in (("BTC", "0"), ("USDT", "5"), ("LDBTC", "9"))],
                fx=dict(USDT=dict(rate="7", quality="current", rate_date="2024-12-31",
                                  fetched_at=clock, convention="USDT_USD_PARITY_APPROVED")),
                btc_underlying_reference=dict(pair="BTCUSDT", price="30", price_as_of=clock,
                                              qualification="UNDERLYING_ONLY_NOT_RECEIPT_VALUE"))
    if not with_page:
        return meta
    rows = [dict(asset="BTC", productId="BTC001", totalAmount="1", collateralAmount="0")]
    digest = sha256(json.dumps(dict(total=1, rows=rows), sort_keys=True, separators=(",", ":")).encode())
    page = dict(observed_at=clock, total=1, rows=rows, status="OBSERVED",
                identity_coverage="UNIQUE_OBSERVED", page_sha256=[digest.hexdigest()])
    empty = dict(observed_at=clock, total=0, rows=[], status="OBSERVED_EMPTY",
                 identity_coverage="UNIQUE_OBSERVED")
    meta.update(usdt_flexible_observation=dict(scope="USDT_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
                spot_observation=dict(free="5", locked="0"), endpoints=dict(position=empty)),
                btc_flexible_observation=dict(scope="BTC_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
                                               endpoints=dict(position=page)))
    if registered:
        meta.update(complete=True, outside_scope=[], wallet_flexible_positions=dict(BTC=page),
                    binance_valuation=dict(schema="wp.binance.valuation.v1", status="RECONCILED",
                        positions_counted_once=True, receipt_basis="REFERENCE_ONLY", price_complete=True,
                        scope="REGISTERED_WALLETS", scope_completeness="REGISTERED_WALLETS_RECONCILED",
                        spot_opened_at=clock, wallet_checked_at=clock, observed_at=clock,
                        assets=dict(BTC=dict(earn_quantity="1", earn_observed_at=clock))))
    return meta


@pytest.fixture
def store():
    engine = create_engine("sqlite://")
    with Session(engine) as session:
        session.execute(text("""CREATE TABLE position_snapshot_runs (
            id INTEGER PRIMARY KEY, portfolio_id INTEGER, account_id TEXT, broker TEXT,
            sync_source TEXT, status TEXT, triggered_by TEXT, finished_at TEXT, context_json TEXT)"""))

        def save(run, meta, at, **changes):
            fields = dict(id=run, pid=7, native="demo", status="success", trigger="cron",
                          clock="2024-12-31 "+at, raw=json.dumps(meta))
            fields.update(changes)
            session.execute(text("""INSERT INTO position_snapshot_runs VALUES
                (:id,:pid,:native,'binance','api',:status,:trigger,:clock,:raw)"""), fields)
            return sha256(fields["raw"].encode()).hexdigest()

        save(1, observation(12, with_page=False), "12:10:00", trigger="analysis")
        yield session, save
    engine.dispose()


def point(session, doc):
    return _position(session, 7, "demo", BOOK, doc, DAY, {})[0]


def test_early_freeze_can_consume_separate_receipt_without_changing_the_frozen_source(store):
    db, save = store
    doc = document(1)
    digest = save(2, observation(14), "14:01:00")
    save(3, observation(15), "15:01:00", native="another")
    save(4, observation(15), "15:02:00", pid=8)
    save(5, observation(15), "15:10:00", trigger="manual")
    save(6, observation(15), "15:11:00", status="failed")
    save(7, observation(15), "16:00:00")
    result = point(db, doc)
    proof = result["wallet_cut"]
    assert doc == document(1) and point(db, doc) == result
    assert proof["original_run_id"] == 1 and proof["run_id"] == result["run_id"] == 2
    assert proof["boundary_sha256"] == doc["evidence_sha256"] and proof["source_sha256"] == digest
    assert proof["scope"] == "SPOT_FLEXIBLE_ONLY" and set(proof["products"]) == {"BTC"}
    assert proof["available_at"] == "2024-12-31T14:01:00+00:00"
    assert result["observed_at"] == "2024-12-31T14:00:00+00:00"
    assert point(db, document(2))["wallet_cut"]["source_sha256"] == digest
    assert not db.new and not db.dirty and not db.deleted


def test_no_day_after_backfill_or_unknown_as_zero(store):
    db, save = store
    save(2, observation(15), "16:00:00")
    with pytest.raises(ValueError, match="OBSERVATION_MISSING"):
        point(db, document(1))
    with pytest.raises(ValueError, match="ACCOUNT_UNVERIFIED"):
        point(db, document(2))


def test_registered_source_kept_on_its_own_clock_and_never_replaced(store):
    db, save = store
    save(2, observation(14, registered=True), "14:01:00")
    save(3, observation(15), "15:01:00")
    result = point(db, document(2))
    assert result["run_id"] == 2 and result["wallet_cut"]["scope"] == "REGISTERED_WALLETS"
    assert "um_equity" not in result  # Only the independent wallet mark can qualify equity.


@pytest.mark.parametrize("fault", ["page", "conflict", "rate", "clock", "incomplete", "absent", "different_spot", "drop_scope"])
def test_no_cherry_picking_around_conflicting_latest_receipt(store, fault):
    db, save = store
    save(2, observation(14), "14:01:00")
    data = observation(15, registered=True)
    if fault == "page":
        data["wallet_flexible_positions"]["BTC"]["rows"][0]["productId"] = "OTHER"
    elif fault == "conflict":
        data["binance_valuation"]["assets"]["BTC"]["earn_quantity"] = "9"
    elif fault == "rate":
        data["btc_flexible_observation"]["rate_limited"] = True
    elif fault == "clock":
        data["binance_valuation"]["observed_at"] = "2024-12-31T15:01:01Z"
    elif fault == "incomplete":
        data["complete"] = False
    elif fault == "absent":
        del data["btc_flexible_observation"]
    elif fault == "different_spot":
        data["usdt_flexible_observation"]["spot_observation"]["free"] = "4"
    elif fault == "drop_scope":
        del data["binance_valuation"]
    save(3, data, "15:02:00")
    with pytest.raises(ValueError, match="WALLET_CUT_UNVERIFIED"):
        point(db, document(1))

def test_missing_product_is_explicitly_dependent_on_history_and_not_zero(store):
    db, save = store
    partial = observation(14)
    del partial["btc_flexible_observation"]
    save(2, partial, "14:01:00")
    cut = point(db, document(2))["wallet_cut"]
    assert cut["requires_history"] == ["BTC"] and not cut["products"]


def test_both_authoritative_edges_keep_distinct_source_digests(store):
    db, save = store
    first = save(2, observation(14, registered=True), "14:01:00")
    second = save(3, observation(15, registered=True), "15:01:00")
    a, b = (point(db, document(i))["wallet_cut"] for i in (2, 3))
    assert a["scope"] == b["scope"] == "REGISTERED_WALLETS"
    assert a["source_sha256"] == first != second == b["source_sha256"]
    assert a["products"]["BTC"]["product_sha256"] == b["products"]["BTC"]["product_sha256"]


@pytest.mark.parametrize("error", [None, "digest", "late", "amount", "duplicate", "missing"])
def test_registered_inventory_only_uses_own_position_never_adjacent_clock(store, error):
    db, save = store
    save(2, observation(14, registered=True), "14:01:00")
    held = observation(14, registered=True)
    del held["btc_flexible_observation"], held["usdt_flexible_observation"]
    page = held["wallet_flexible_positions"]["BTC"]
    if error == "digest":
        page["page_sha256"] = ["f"*64]
    elif error == "late":
        page["observed_at"] = "2025-01-01T00:00:00Z"
    elif error == "amount":
        held["binance_valuation"]["assets"]["BTC"]["earn_quantity"] = "2"
    elif error == "duplicate":
        page["rows"] *= 2
    elif error == "missing":
        del held["wallet_flexible_positions"]["BTC"]
    digest = save(3, held, "14:02:00", trigger="analysis")
    if error:
        with pytest.raises(ValueError):
            point(db, document(3))
        return
    ref = point(db, document(3))
    assert ref["run_id"] == 3 and ref["wallet_cut"]["source_sha256"] == digest
    assert ref["wallet_cut"]["products"]["BTC"]["position_sha256"] == page["page_sha256"][0]
    assert ref["earn"] == {} and "account_gain" not in ref
