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


def test_wallet_requires_exact_product_and_preserves_open_order(monkeypatch):
    from backend.services.action import m6_earn_runtime as runtime

    calls = []
    def page(*args):
        calls.append(args)
        return {"rows":[{"productId":"USDT001","autoSubscribe":False,"collateralAmount":"0",
                         "totalAmount":"21","canRedeem":True}]}
    monkeypatch.setattr(runtime,"_page",page)
    receipt={"account":"123","observed_at":120,"orders":[],
             "balance_inventory":[{"asset":"USDT","free":"50","locked":"0"}]}
    assert runtime.wallet(None,receipt,"USDT001")["redeemable"]
    with pytest.raises(ValueError,match="SPOT_RESERVED"):
        runtime.wallet(None,receipt | {"orders":[{"native_id":"1"}]},"USDT001")
    assert len(calls) == 1


def test_real_format_redeem_record_binds_both_wallets_and_journal(factory):
    from backend.services.action.m6_earn import journal
    transfer = Transfer(1,"123","USDT001","subscribe","10","2026-12-24","a"*64,200)
    opening={"account":"123","product":"USDT001","observed_at":100,"spot_free":"100","earn_total":"0"}
    closing=opening | {"observed_at":160,"spot_free":"90","earn_total":"10"}
    dispatch_once(factory,transfer,opening=opening,qualify=lambda _:True,
                  send=lambda *_:{"purchaseId":77,"success":True},clock=lambda:101)
    settle(factory,transfer,native_record={"purchaseId":77,"productId":"USDT001","asset":"USDT",
           "amount":"10","sourceAccount":"SPOT","status":"SUCCESS"},opening=opening,closing=closing)
    with factory() as session:
        assert journal(session,1,"123") == (Decimal(10),Decimal(0),"USDT001",None)
    next_transfer = Transfer(1,"123","USDT001","redeem","2","2027-01-01","a"*64,300)
    dispatch_once(factory,next_transfer,opening=closing,qualify=lambda _:True,
                  send=lambda *_:{"redeemId":88,"success":True},clock=lambda:180)
    settle(factory,next_transfer,native_record={"redeemId":88,"projectId":"USDT001","asset":"USDT",
            "amount":"2","destAccount":"SPOT","status":"PAID"},opening=closing,
            closing=closing | {"observed_at":200,"spot_free":"92","earn_total":"8"})
    with factory() as session:
        assert journal(session,1,"123") == (Decimal(8),Decimal(0),"USDT001",None)


def test_existing_reservation_can_be_bound_without_releasing_order():
    from backend.services.action.m6_earn_runtime import reservation
    order = {"native_id": 77,"symbol":"BTCUSDT:SPOT","side":"BUY","order_type":"LIMIT",
             "time_in_force":"GTC","status":"NEW","remaining_quantity":"0.002","limit_price":"50000"}
    receipt = {"orders":[order]}
    cash, sha, refs = reservation(receipt,["77"])
    assert cash == Decimal("100") and refs == ["77"]
    assert reservation({"orders":[order | {"unused":"change"}]},["77"])[1] == sha
    assert reservation({"orders":[order | {"remaining_quantity":"0.001"}]},["77"])[1] != sha
    with pytest.raises(ValueError,match="SPOT_RESERVED"):
        reservation(receipt,[])



def test_trial_mode_is_not_scheduled_and_exact_round_cannot_relaunch(factory, monkeypatch):
    from backend.services.action import m6_earn_runtime as runtime
    from backend.services.action.m6_earn import trial_state
    monkeypatch.setattr(runtime,"authority",lambda *args:{"mode":"TRIAL"})
    assert runtime.idle_tick(factory,1,"123",clock=lambda:500) == "EARN_DISABLED"
    ref="trial:fixed"
    with factory() as session:
        assert trial_state(session,1,"123",ref) == "NEW"
    opening={"account":"123","product":"USDT001","observed_at":100,"spot_free":"20","earn_total":"0"}
    closing=opening | {"observed_at":120,"spot_free":"19","earn_total":"1"}
    sub=Transfer(1,"123","USDT001","subscribe","1",ref,"a"*64,500)
    red=replace(sub,operation="redeem")
    for transfer, before, after, id_field, native in (
        (sub,opening,closing,"purchaseId",{"productId":"USDT001","status":"SUCCESS","sourceAccount":"SPOT"}),
        (red,closing,opening | {"observed_at":140},"redeemId",
         {"projectId":"USDT001","status":"PAID","destAccount":"SPOT"}),
    ):
        dispatch_once(factory,transfer,qualify=lambda _:True,clock=lambda:110,
                      send=lambda *_:{"success":True,id_field:99},opening=before)
        settle(factory,transfer,opening=before,closing=after,
               native_record=native | {id_field:99,"asset":"USDT","amount":"1"})
    with factory() as session:
        assert trial_state(session,1,"123",ref) == "COMPLETE"


def test_one_unit_earn_residual_never_weakens_spot_credit(factory):
    transfer = Transfer(1,"123","USDT001","redeem","0.01","trial:realistic","a"*64,200)
    opening={"account":"123","product":"USDT001","observed_at":100,"spot_free":"10","earn_total":"0.01"}
    closing=opening | {"observed_at":150,"spot_free":"10.01","earn_total":"0.00000001"}
    record={"redeemId":88,"projectId":"USDT001","asset":"USDT","status":"PAID","destAccount":"SPOT","amount":"0.01"}
    dispatch_once(factory,transfer,opening=opening,qualify=lambda _:True,
                  send=lambda *_:{"success":True,"redeemId":88},clock=lambda:110)
    for bad in ({"spot_free":"10.00999999"},{"earn_total":"0.00000002"}):
        with pytest.raises(ValueError,match="SETTLEMENT_UNVERIFIED"):
            settle(factory,transfer,opening=opening,closing=closing|bad,native_record=record)
    receipt=settle(factory,transfer,opening=opening,closing=closing,native_record=record)
    assert (receipt["spot_delta"],receipt["unallocated_earn_residual"]) == ("0.01","1E-8")


def test_full_idle_requires_explicit_auto_mode_with_no_fixed_reserve_or_expiry():
    from backend.services.action.m6_earn_runtime import deadline, sweeps_all_idle
    assert not sweeps_all_idle({"mode":"TRIAL","sweep_all_idle":True})
    assert not sweeps_all_idle({"mode":"AUTO"})
    assert sweeps_all_idle({"mode":"AUTO","sweep_all_idle":True})
    assert deadline({"expires_at_ms":None},100,200)==100
    assert deadline({"expires_at_ms":50},100,200)==50


def test_known_earn_cap_allows_prefund_limited_spot_buy_without_transfer(factory, monkeypatch):
    from types import SimpleNamespace
    from backend.services.action import m6_earn_runtime as earn
    from backend.services.action.m6_monthly import CapitalMovement
    from tests.test_s8_m6_monthly import WINDOW, signal

    handler = "backend.services.broker_sync.binance.sync_service.BinanceSyncService"
    monkeypatch.setattr(handler, lambda: SimpleNamespace(account_id="123", client=object()))
    monkeypatch.setattr("backend.services.action.spot_order_execution.capture_spot_account", lambda _: {})
    monkeypatch.setattr(earn, "projected_buy", lambda *_: Decimal("4"))
    monkeypatch.setattr(earn, "authority", lambda *_: {"mode":"AUTO", "product":"p", "max_transfer":"1"})
    monkeypatch.setattr(earn, "journal", lambda *_: (Decimal("5"), Decimal("0"), "p", None))
    monkeypatch.setattr(earn, "wallet", lambda *_: {"spot_free":"10", "redeemable":True, "earn_total":"5"})
    def forbidden(*args, **kwargs):
        pytest.fail("no funding claim or exchange transport is authorized in this replay")
    monkeypatch.setattr("backend.services.action.spot_order_execution.create_runtime_adapter", forbidden)
    evidence = {"snapshot":SimpleNamespace(account_free_usdt="10"),
                "capital_events":[CapitalMovement("s2-prefund:MAIN_UMFUTURE:77","INTERNAL_TRANSFER","50",WINDOW-100,True)]}
    intent = {"intent":{"side":"BUY"}}
    args = (factory, 1, "123", signal())
    assert earn.redeem_for_buy(*args, evidence, intent, clock=lambda: WINDOW) is None
    assert earn.redeem_for_buy(*args, evidence | {"capital_events":[]}, intent,
                              clock=lambda: WINDOW) == "EARN_REDEMPTION_LIMIT"
    monkeypatch.setattr(earn, "journal", lambda *_: (Decimal("5"), Decimal("0"), "p", object()))
    assert earn.redeem_for_buy(*args, evidence, intent, clock=lambda: WINDOW) == "EARN_RECONCILIATION_PENDING"
