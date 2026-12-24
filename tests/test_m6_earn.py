from dataclasses import replace
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from backend.services.action.m6_earn import Transfer, buy_redemption, dispatch_once, idle_subscription, settle


@pytest.fixture
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'earn.sqlite'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_reserve_and_exact_buy_gap():
    assert idle_subscription(band_open=True, spot_free="100", owned_settled="60",
                             reserve="50.01", venue_minimum="1", quota="100", cap="15") == Decimal("9.99")
    arguments = dict(qualified_buy=True, in_window=True, spot_free="70", required_cash="71.01",
                     owned_redeemable="5", quota="20", cap="10")
    assert buy_redemption(**arguments) == Decimal("1.01")
    for change in ({"in_window": False}, {"qualified_buy": False}, {"spot_free": "80"}, {"quota": "0.5"}):
        assert buy_redemption(**(arguments | change)) == 0


def test_lost_response_survives_restart_and_prevents_another_post(factory):
    transfer = Transfer(1, "123", "USDT001", "subscribe", "2.10", "2026-12-24", "a" * 64, 200)
    calls = []

    def send(*args):
        calls.append(args)
        raise TimeoutError()

    options = dict(qualify=lambda _: True, send=send, clock=lambda: 100)
    assert dispatch_once(factory, transfer, **options) == ("CLAIMED", None)
    assert dispatch_once(factory, transfer, **options) == ("CLAIMED", None)
    assert dispatch_once(factory, replace(transfer, opportunity="next"), **options) == (
        "PRIOR_TRANSFER_REQUIRES_RECONCILIATION", None)
    assert calls == [("POST", "/sapi/v1/simple-earn/flexible/subscribe",
                      {"productId": "USDT001", "amount": "2.10", "sourceAccount": "SPOT", "autoSubscribe": "false"})]


def test_redeem_ack_does_not_prove_spot_credit(factory):
    transfer = Transfer(1, "123", "USDT001", "redeem", "2", "2027-01-01", "a" * 64, 200)
    assert dispatch_once(factory, transfer, qualify=lambda _: True, clock=lambda: 100,
                         send=lambda *_: {"success": True, "redeemId": 88}) == ("ACCEPTED", "88")
    record = {"redeemId": 88, "productId": "USDT001", "amount": "2", "asset": "USDT",
              "status": "PAID", "destAccount": "SPOT"}
    opening = {"account": "123", "product": "USDT001", "observed_at": 100, "spot_free": "8", "earn_total": "10"}
    closing = opening | {"observed_at": 150, "spot_free": "10", "earn_total": "8"}
    with pytest.raises(ValueError, match="SETTLEMENT_UNVERIFIED"):
        settle(factory, transfer, native_record=record, opening=opening, closing=closing | {"spot_free": "8"})
    with pytest.raises(ValueError, match="SETTLEMENT_IDENTITY"):
        settle(factory, transfer, native_record=record | {"redeemId": 99}, opening=opening, closing=closing)
    receipt = settle(factory, transfer, native_record=record, opening=opening, closing=closing)
    assert receipt["state"] == "SETTLED" and receipt["spot_delta"] == "2"
    assert settle(factory, transfer, native_record=record, opening=opening, closing=closing) == receipt


def test_dedicated_transport_reuses_owner_and_refuses_unbound_post(factory):
    import json
    from urllib.parse import parse_qs
    from backend.services.action.brokers.binance_spot_execution import BinanceSpotExecution
    from backend.services.broker_sync.binance.client import Configuration

    calls = []

    def transport(method, path, query, headers):
        calls.append((method, path, parse_qs(query)))
        response = {
            "/api/v3/time": {"serverTime": 1000},
            "/api/v3/account": {"uid": 123, "accountType": "SPOT", "canTrade": True},
            "/sapi/v1/account/apiRestrictions": {"enableSpotAndMarginTrading": True},
            "/sapi/v1/simple-earn/flexible/redeem": {"success": True, "redeemId": 77},
        }[path]
        return 200, {}, json.dumps(response).encode()

    adapter = BinanceSpotExecution(Configuration("123", "test", "test"), transport=transport,
                                  validate_claim=lambda *_: False, clock=lambda: 1)
    transfer = Transfer(1, "123", "USDT001", "redeem", "2", "2027-01-01", "a" * 64, 2000)
    with pytest.raises(ValueError, match="ROUTE_UNQUALIFIED"):
        adapter._send("POST", transfer.route(), transfer.parameters())
    assert adapter.transfer_earn_cash(factory, transfer, qualify=lambda _: True) == ("ACCEPTED", "77")
    assert adapter.transfer_earn_cash(factory, transfer, qualify=lambda _: True) == ("ACCEPTED", "77")
    writes = [values for method, _, values in calls if method == "POST"]
    assert len(writes) == 1 and writes[0]["destAccount"] == ["SPOT"] and writes[0]["redeemAll"] == ["false"]


def test_subscription_terms_pins_one_live_product_and_reads_quota():
    from backend.services.action.m6_earn import subscription_terms
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient, Configuration, EARN_PREFIX

    def transport(path, query, headers):
        import json
        from urllib.parse import parse_qs
        if path == "/api/v3/time":
            payload = {"serverTime": 1000}
        elif path == EARN_PREFIX + "list":
            payload = {"total": 1, "rows": [{"asset": "USDT", "productId": "USDT001", "status": "PURCHASING",
                       "canPurchase": True, "canRedeem": True, "isSoldOut": False, "minPurchaseAmount": "0.01"}]}
        else:
            assert path == EARN_PREFIX + "personalLeftQuota"
            assert parse_qs(query)["productId"] == ["USDT001"]
            payload = {"leftPersonalQuota": "100"}
        return 200, {}, json.dumps(payload).encode()

    client = BinanceReadonlyClient(Configuration("123", "test", "test"), transport=transport, clock=lambda: 1)
    assert subscription_terms(client) == ("USDT001", Decimal("0.01"), Decimal("100"))
    with pytest.raises(ValueError, match="PARAMETER_REJECTED"):
        client.get(EARN_PREFIX + "personalLeftQuota", {"productId": "BTC001"})
