import hashlib
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
import time
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Portfolio, Position
from backend.api import action
from backend.core import demo_mode
from backend.services.action import open_orders
from services.broker_sync.models import PositionSnapshotRun  # noqa: F401


@pytest.fixture
def service(tmp_path, monkeypatch):
    path = tmp_path / "orders.db"
    engine = create_engine("sqlite:///" + str(path))
    Base.metadata.create_all(engine)
    monkeypatch.delenv("WEALTHPILOT_SQLITE_CONTRACT", raising=False)
    def sessions():
        return Session(engine, info={"portfolio_id": 7})

    with sessions() as db:
        db.add_all([Portfolio(id=7, name="Synthetic"), Portfolio(id=8, name="Other")])
        for broker in ("snowball", "tiger", "binance"):
            db.add(Position(portfolio_id=7, name="Sample", platform=broker, broker=broker,
                            broker_account_id=broker + "-private-account", asset_class="equity", sync_source="api"))
        db.commit()
    yield sessions, path
    engine.dispose()


def equity(native_id=11, **changes):
    return dict(native_id=native_id, symbol="NVDA:US", ticker="NVDA", con_id=999,
                side="BUY", order_type="LMT", quantity="12.50", filled_quantity="2.25",
                remaining_quantity="10.25", limit_price="150", currency="USD",
                average_fill_price="149.25", time_in_force="GTC", status="Submitted") | changes


def test_three_sources_independent_scope_failure_empty_and_partial_fill(service, monkeypatch):
    sessions, path = service
    ibkr = Mock(return_value=([equity(), equity(12), equity(13, symbol="AAPL:US"),
                               equity(14, status="Cancelled")], False))
    tiger = Mock(side_effect=PermissionError("DO_NOT_EXPOSE"))
    binance = Mock(return_value=([], False))
    monkeypatch.setattr(open_orders, "_source", lambda broker, _factory: {
        "ibkr": ("snowball-private-account", ibkr), "tiger": ("tiger-private-account", tiger),
        "binance": ("binance-private-account", binance),
    }[broker])
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with sessions() as db:
        result = open_orders.query(db, open_orders.OpenOrdersQuery(), None, deadline=time.monotonic()+2)
        by_broker = {item.broker: item for item in result.brokers}
        assert result.status == "PARTIAL"
        assert by_broker["tiger"].status == "UNAVAILABLE" and by_broker["tiger"].orders is None
        assert by_broker["tiger"].issues == ["BROKER_QUERY_PERMISSION_DENIED"]
        assert by_broker["binance"].scope == "BTCUSDT_SPOT" and by_broker["binance"].orders == []
        assert by_broker["binance"].coverage == "COMPLETE"
        assert by_broker["guojin"].status == "NOT_CONNECTED" and by_broker["guojin"].orders is None
        orders = by_broker["ibkr"].orders
        assert len(orders) == 3 and len({order.order_ref for order in orders}) == 3
        assert orders[0].remaining_quantity == Decimal("10.25")
        assert "DO_NOT_EXPOSE" not in result.model_dump_json() and "private-account" not in result.model_dump_json()

        filtered = open_orders.query(db, open_orders.OpenOrdersQuery(broker="ibkr", symbol="NVDA:US"),
                                     None, deadline=time.monotonic()+2)
        assert [order.order_ref for order in filtered.brokers[0].orders] == [o.order_ref for o in orders[:2]]
        assert binance.call_count == 1
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_missing_identity_and_duplicate_refs_remain_partial(service, monkeypatch):
    sessions, _ = service
    rows = [equity(), equity(), equity(12, symbol=None)]
    monkeypatch.setattr(open_orders, "_source", lambda *_: ("snowball-private-account", lambda _: (rows, False)))
    with sessions() as db:
        result = open_orders.query(db, open_orders.OpenOrdersQuery(broker="ibkr", symbol="NVDA:US"),
                                   None, deadline=time.monotonic()+2)
    item = result.brokers[0]
    assert result.status == item.status == "PARTIAL"
    assert len(item.orders) == 2 and all(order.order_ref is None for order in item.orders)
    assert item.issues == ["ORDER_IDENTITY_AMBIGUOUS", "SYMBOL_FILTER_COVERAGE_UNVERIFIED"]


def test_scope_conflict_prevents_gateway_io(service, monkeypatch):
    sessions, _ = service
    fetch = Mock(side_effect=AssertionError("must not contact gateway"))
    monkeypatch.setattr(open_orders, "_source", lambda *_: ("snowball-private-account", fetch))
    with sessions() as db:
        db.add(Position(portfolio_id=8, name="Other", platform="other", broker="snowball",
                        broker_account_id="snowball-private-account", asset_class="equity"))
        db.commit()
        result = open_orders.query(db, open_orders.OpenOrdersQuery(broker="ibkr"), None,
                                   deadline=time.monotonic()+2)
    assert result.brokers[0].issues == ["ACCOUNT_SCOPE_UNVERIFIED"]
    fetch.assert_not_called()


def test_bridge_requires_token_and_checks_inputs_before_query(service, tmp_path, monkeypatch):
    sessions, _ = service
    token = tmp_path / "token"
    token.write_text("a"*32)
    token.chmod(0o600)
    monkeypatch.setenv("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE", str(token))
    monkeypatch.setattr(demo_mode, "PUBLIC_DEMO_MODE", False)
    monkeypatch.setattr(action, "get_session", sessions)
    fetch = Mock(return_value=([], False))
    monkeypatch.setattr(open_orders, "_source", lambda *_: ("snowball-private-account", fetch))
    app = FastAPI()
    app.include_router(action.router, prefix="/api/action")
    with TestClient(app) as client:
        assert client.post("/api/action/open-orders", json={"broker": "ibkr"}).status_code == 403
        headers = {"Authorization": "Bearer " + "a"*32}
        assert client.post("/api/action/open-orders", headers=headers,
                           json={"broker": "ibkr", "account_id": "other"}).status_code == 422
        fetch.assert_not_called()
        valid = client.post("/api/action/open-orders", headers=headers, json={"broker": "ibkr"}).json()
        assert valid["brokers"][0]["orders"] == [] and valid["brokers"][0]["coverage"] == "COMPLETE"
    fetch.assert_called_once()


def test_binance_only_btc_and_decimal_remaining_after_verified_spot():
    client = Mock()
    client.get.side_effect = [{"uid": 7, "accountType": "SPOT"}, [
        dict(symbol="BTCUSDT", orderId=12, side="SELL", type="LIMIT", origQty="0.01000001",
             executedQty="0.00100001", cummulativeQuoteQty="100.001", price="100000",
             timeInForce="GTC", status="PARTIALLY_FILLED"),
    ]]
    rows, truncated = open_orders._binance_rows(client, "7")
    row = open_orders._order("binance", (7, "synthetic"), rows[0])
    assert not truncated and row.currency == "USDT"
    assert row.remaining_quantity == Decimal("0.00900000")
    assert row.average_fill_price == Decimal("100000")
    assert client.get.call_args_list[1].args == ("/api/v3/openOrders", {"symbol": "BTCUSDT"})

    client.reset_mock()
    client.get.side_effect = None
    client.get.return_value = {"uid": 8, "accountType": "SPOT"}
    with pytest.raises(ValueError, match="BINANCE_UID_MISMATCH"):
        open_orders._binance_rows(client, "7")
    client.get.assert_called_once()


def test_tiger_account_rows_and_api_failures_are_not_empty():
    account = "synthetic-account"
    order = SimpleNamespace(account=account, id=12, action="BUY", order_type="LMT",
                            quantity=5, filled=2, remaining=3, limit_price=149.25, avg_fill_price=149,
                            time_in_force="DAY", status=SimpleNamespace(name="PARTIALLY_FILLED"),
                            contract=SimpleNamespace(symbol="700", market="HK", currency="HKD", sec_type="STK"))
    service = Mock()
    service.list_active_orders.return_value = [order]
    rows, truncated = open_orders._tiger_rows(service, account)
    assert not truncated and rows[0]["symbol"] == "0700:HK" and rows[0]["remaining_quantity"] == 3
    with pytest.raises(ValueError, match="ACCOUNT_SCOPE_UNVERIFIED"):
        open_orders._tiger_rows(service, "another-account")
    service.list_active_orders.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        open_orders._tiger_rows(service, account)


def test_slow_source_does_not_discard_other_brokers_or_queue_retries(service, monkeypatch):
    sessions, _ = service
    release = Event()
    started = Event()

    def slow(_):
        started.set()
        release.wait(3)
        return [], False

    monkeypatch.setattr(open_orders, "_source", lambda broker, _factory: {
        "ibkr": ("snowball-private-account", lambda _: ([], False)),
        "tiger": ("tiger-private-account", slow),
        "binance": ("binance-private-account", lambda _: ([], False)),
    }[broker])
    try:
        with sessions() as db:
            result = open_orders.query(db, open_orders.OpenOrdersQuery(), None, deadline=time.monotonic()+0.5)
            assert started.is_set()
            assert [item.status for item in result.brokers] == ["OK", "UNAVAILABLE", "OK", "NOT_CONNECTED"]
            second = open_orders.query(db, open_orders.OpenOrdersQuery(broker="tiger"), None,
                                       deadline=time.monotonic()+1)
            assert second.brokers[0].issues == ["BROKER_QUERY_BUSY"]
    finally:
        release.set()


def ibkr_contract_fact(con_id=2001, perm_id=11, **changes):
    row = equity(con_id=con_id)
    row.pop("native_id")
    row.pop("symbol")
    return row | dict(perm_id=perm_id, sec_type="STK", primary_exchange="", exchange="SMART", is_whatif=False) | changes


def ibkr_catalog(con_id=2001, **changes):
    return {"instrument": dict(con_id=con_id, symbol="NVDA", local_symbol="NVDA",
                               sec_type="STK", currency="USD", exchange="SMART",
                               primary_exchange="NASDAQ") | changes}


def test_ibkr_catalog_uses_one_deadline_and_one_lookup_per_conid():
    adapter = Mock()
    adapter.list_active_order_facts.return_value = [
        ibkr_contract_fact(perm_id=11), ibkr_contract_fact(perm_id=12),
        ibkr_contract_fact(perm_id=13, ticker="OTHER"),
        ibkr_contract_fact(2002, perm_id=14),
    ]
    adapter.instrument_details.side_effect = [ibkr_catalog(), ibkr_catalog(2002)]
    deadline = time.monotonic() + 8
    rows, truncated = open_orders._ibkr_rows(adapter, deadline)
    assert not truncated
    assert [r["symbol"] for r in rows] == ["NVDA:US", "NVDA:US", None, "NVDA:US"]
    assert [r["native_id"] for r in rows] == [11, 12, 13, 14]
    adapter.list_active_order_facts.assert_called_once_with(deadline=deadline)
    calls = adapter.instrument_details.call_args_list
    assert [c.args for c in calls] == [({"con_id": 2001},), ({"con_id": 2002},)]
    assert calls[0].kwargs["deadline"] == calls[1].kwargs["deadline"] <= deadline - 1.0


def test_ibkr_existing_listing_and_trusted_london_etf_need_no_catalog():
    adapter = Mock()
    adapter.list_active_order_facts.return_value = [
        ibkr_contract_fact(primary_exchange="NASDAQ"),
        ibkr_contract_fact(354802220, ticker="IB01"),
        ibkr_contract_fact(2003, primary_exchange="NYSE", exchange="SEHK"),
        ibkr_contract_fact(0),
        ibkr_contract_fact(2004, status="Filled"),
        ibkr_contract_fact(2005, is_whatif=True),
    ]
    rows, _ = open_orders._ibkr_rows(adapter, time.monotonic() + 8)
    assert [r["symbol"] for r in rows] == ["NVDA:US", "IB01:LSE", None, None, None]
    adapter.instrument_details.assert_not_called()


@pytest.mark.parametrize("details", [
    {},
    {"instrument": ["ambiguous"]},
    ibkr_catalog(2002),
    ibkr_catalog(symbol="OTHER", local_symbol="OTHER"),
    ibkr_catalog(sec_type="OPT"),
    ibkr_catalog(currency="HKD"),
    ibkr_catalog(primary_exchange=""),
    ibkr_catalog(primary_exchange="SMART"),
])
def test_ibkr_catalog_unknown_or_conflicting_identity_remains_partial(details):
    adapter = Mock()
    adapter.list_active_order_facts.return_value = [ibkr_contract_fact()]
    adapter.instrument_details.return_value = details
    rows, _ = open_orders._ibkr_rows(adapter, time.monotonic() + 8)
    assert len(rows) == 1 and rows[0]["symbol"] is None


def test_ibkr_catalog_timeout_keeps_orders_and_filter_coverage(service):
    sessions, _ = service
    adapter = Mock(broker_name="ibkr", _account_id="snowball-private-account")
    adapter.list_active_order_facts.return_value = [
        ibkr_contract_fact(2001, 11), ibkr_contract_fact(2001, 12),
        ibkr_contract_fact(2002, 13), ibkr_contract_fact(2003, 14, ticker="OTHER", primary_exchange="NASDAQ"),
    ]
    def lookup(identity, *, deadline):
        if identity["con_id"] == 2001:
            raise TimeoutError
        return ibkr_catalog(2002)

    adapter.instrument_details.side_effect = lookup
    with sessions() as db:
        full = open_orders.query(db, open_orders.OpenOrdersQuery(broker="ibkr"),
                                 lambda: adapter, deadline=time.monotonic() + 8).brokers[0]
        assert full.status == "PARTIAL" and len(full.orders) == 4 and "ORDER_FACTS_PARTIAL" in full.issues
        assert [row.symbol for row in full.orders] == [None, None, "NVDA:US", "OTHER:US"]
        assert adapter.instrument_details.call_count == 2
        scoped = open_orders.query(db, open_orders.OpenOrdersQuery(broker="ibkr", symbol="NVDA:US"),
                                   lambda: adapter, deadline=time.monotonic() + 8).brokers[0]
    assert scoped.status == "PARTIAL" and [item.symbol for item in scoped.orders] == ["NVDA:US"]
    assert scoped.issues == ["SYMBOL_FILTER_COVERAGE_UNVERIFIED"]


def test_ibkr_near_deadline_returns_snapshot_without_new_lookup():
    adapter = Mock()
    adapter.list_active_order_facts.return_value = [ibkr_contract_fact(), ibkr_contract_fact(primary_exchange="NASDAQ")]
    rows, _ = open_orders._ibkr_rows(adapter, time.monotonic() + 1)
    assert [r["symbol"] for r in rows] == [None, "NVDA:US"]
    adapter.instrument_details.assert_not_called()
