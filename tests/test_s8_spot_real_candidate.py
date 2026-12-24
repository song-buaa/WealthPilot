"""All requests intercepted locally. No key environment or network required."""
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import hmac
import json
from urllib.parse import parse_qs
from dataclasses import replace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base
from app.models import Portfolio
from backend.services.action.models import OrderRecord, SymbolStrategy
from backend.services.action.order_manager import OrderManager
from backend.services.action.brokers.binance_spot_execution import BinanceSpotExecution, SpotClaim
from backend.services.broker_sync.binance.client import Configuration
from backend.services.action.spot_sizing import FrozenSignal, Snapshot, Quote, Limits, fingerprint
from backend.services.action.spot_order_execution import prepare, AllocationEvidence
from backend.services.action.risk_engine import RiskCheckResult

NOW = int(datetime(2027, 1, 1, 1, 1, tzinfo=timezone.utc).timestamp()*1000)


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    import socket
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("network forbidden"))


class Exchange:
    def __init__(self):
        self.calls = []
        self.fail = False

    def __call__(self, method, path, query, headers):
        self.calls.append((method, path))
        if path == "/api/v3/time":
            response = {"serverTime": NOW}
        elif path == "/api/v3/exchangeInfo":
            response = {"symbols": [{"symbol":"BTCUSDT","status":"TRADING","isSpotTradingAllowed":True,
                         "orderTypes":["LIMIT"],"filters":[
                             {"filterType":"LOT_SIZE","minQty":".00001","maxQty":"100","stepSize":".00001"},
                             {"filterType":"PRICE_FILTER","minPrice":".01","maxPrice":"1000000","tickSize":".01"},
                             {"filterType":"MIN_NOTIONAL","minNotional":"5"}]}]}
        else:
            raw, sig = query.rsplit("&signature=", 1)
            assert hmac.compare_digest(sig, hmac.new(b"fake-secret", raw.encode(), sha256).hexdigest())
            assert headers["X-MBX-APIKEY"] == "fake-key"
            args = parse_qs(raw)
            assert args["timestamp"] == [str(NOW)] and args["recvWindow"] == ["5000"]
            if path == "/api/v3/account":
                response = {"uid": 123, "accountType": "SPOT", "canTrade": True, "balances":[{"asset":"USDT","free":"10000"},{"asset":"BTC","free":"1"}]}
            elif path == "/sapi/v1/account/apiRestrictions":
                response = {"enableSpotAndMarginTrading": True, "enableFutures": True}
            elif path == "/api/v3/order":
                assert args["symbol"] == ["BTCUSDT"]
                if method == "POST":
                    assert args["type"] == ["LIMIT"] and args["timeInForce"] == ["GTC"]
                    if self.fail:
                        raise TimeoutError()
                response = {"symbol": "BTCUSDT"}
            elif path == "/api/v3/myTrades":
                response = []
            else:
                pytest.fail(path)
        return 200, {}, json.dumps(response).encode()


def adapter(exchange, validator=lambda claim, action, *refs: True):
    return BinanceSpotExecution(Configuration("123", "fake-key", "fake-secret", 1),
                                transport=exchange, validate_claim=validator, clock=lambda: NOW/1000)


def proof(snapshot):
    return AllocationEvidence(snapshot.account,"a"*64,snapshot.observed_at,snapshot.allocated_btc,snapshot.cash_total,True)


def candidate():
    signal = FrozenSignal("M6", "frozen", "2027-01", NOW-125000, NOW-120000, NOW+60000, True, "0.5")
    snapshot = Snapshot("123", "M6", NOW-1000, ".1", "10000", ".2", "8000", (), True, "50000", ".4")
    quote = Quote(NOW-1000, "49999.99", "50000.00", ".01", ".00001", ".00001", "5", True)
    limits = Limits("v10", True, True, False, "10000", "10000", ".0015", "51000", "49000", 5000)
    return signal, snapshot, quote, limits


def test_prepare_guard_and_real_request(monkeypatch):
    monkeypatch.setattr("backend.services.action.brokers.binance_spot_execution.normalized_optional_env",
                        lambda name: pytest.fail("credentials may not be read"))
    with pytest.raises(ValueError, match="DISABLED"):
        BinanceSpotExecution.from_runtime(validate_claim=lambda *args: True)
    s, b, q, l = candidate()
    def p(s=s, b=b, q=q, l=l, now=NOW, proof=proof(b), policy="v10"):
        return prepare(s,b,q,l,now,allocation_proof=proof,risk_result=RiskCheckResult(),policy_ref=policy)
    assert p()["reason"] == "INTENT_ONLY"
    assert p(proof=None)["intent"] is None
    assert p(policy="v9")["intent"] is None
    assert p(s=replace(s,known_at=NOW))["intent"] is None
    assert p(now=NOW+240000)["intent"] is None
    ex=Exchange()
    c=SpotClaim("123","s8-"+"a"*28,"BUY",".01","50000",NOW+1000,"v10","approved","600",".001")
    tr=adapter(ex)
    tr.place(c)
    tr.query(c)
    tr.trades(c,"9")
    tr.cancel(c,order_id="9",cancel_client_id="s8c-"+"b"*28)
    assert ex.calls.count(("POST","/api/v3/order")) == 1
    ex.fail=True
    with pytest.raises(ConnectionError,match="UNKNOWN"):
        tr.place(c)
    assert ex.calls.count(("POST","/api/v3/order")) == 2
    with pytest.raises(ValueError,match="UNQUALIFIED"):
        adapter(ex,lambda *args: False).place(c)


def test_durable_claim_partial_replay_and_fee(tmp_path):
    engine=create_engine("sqlite:///"+str(tmp_path/"spot.sqlite"))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as session:
        session.add(Portfolio(id=2,name="fixture"))
        session.add(SymbolStrategy(id="strategy",symbol="BTCUSDT",side="BUY",status="active"))
    s,b,q,l=candidate()
    intent=prepare(s,b,q,l,NOW,allocation_proof=proof(b),risk_result=RiskCheckResult(),policy_ref="v10")["intent"]
    ex=Exchange()
    with factory() as session:
        session.info["portfolio_id"]=2
        manager=OrderManager(session,adapter(ex))
        review=manager.review_spot_order("strategy",intent,RiskCheckResult(),NOW)
        session.commit()
        approval={"review_id":review,"confirmed":True}
        oid,claim=manager.claim_spot_order("strategy",intent,approval,NOW)
        assert manager.claim_spot_order("strategy",intent,approval,NOW)==(oid,None)
    with factory() as session:
        session.info["portfolio_id"]=2
        assert session.get(OrderRecord,oid).spot_quantity==intent["quantity"]
        manager=OrderManager(session,adapter(ex))
        observed={"symbol":"BTCUSDT","clientOrderId":claim.client_id,"side":"BUY","orderId":9,
                  "origQty":claim.quantity,"price":claim.price,"executedQty":"0.003","cummulativeQuoteQty":"150","status":"PARTIALLY_FILLED"}
        fills=[{"id":j,"orderId":9,"symbol":"BTCUSDT","isBuyer":True,"qty":".001","quoteQty":"50","price":"50000",
                "commission":fee,"commissionAsset":asset}
               for j,(asset,fee) in enumerate([("BTC",".000001"),("USDT",".05"),("BNB",".0002")])]
        with pytest.raises(ValueError,match="SPOT_FILL_COVERAGE_UNKNOWN"):
            manager.reconcile_spot_order(oid,claim,observed,fills[:-1])
        row=manager.reconcile_spot_order(oid,claim,observed,fills)
        assert row.spot_filled_quantity=="0.003"
        assert json.loads(row.fill_sync_json)["fees"]=={"BTC":"0.000001","USDT":"0.05","BNB":"0.0002"}
        manager.reconcile_spot_order(oid,claim,observed,fills)
        session.expire_all()
        from backend.services.action.spot_order_execution import spot_strategy_progress
        assert spot_strategy_progress(session,"strategy")["cumulative_filled_quantity"]=="0.003"
        with pytest.raises(ValueError,match="CONFLICT"):
            manager.reconcile_spot_order(oid,claim,observed,[dict(fills[0],commission=".1")])


def test_existing_stock_schema_requires_no_migration(tmp_path):
    from sqlalchemy import inspect
    engine = create_engine("sqlite:///" + str(tmp_path / "original.sqlite"))
    Base.metadata.create_all(engine)
    assert not {"spot_quantity", "spot_filled_quantity"} & {c["name"] for c in inspect(engine).get_columns("order_records")}
    assert not {"spot_target_quantity", "spot_cumulative_filled_quantity"} & {c["name"] for c in inspect(engine).get_columns("symbol_strategies")}
    factory = sessionmaker(engine)
    with factory.begin() as session:
        session.add(SymbolStrategy(id="stock", symbol="TEST", side="BUY", target_quantity=7))
        session.add(OrderRecord(id="stock", strategy_id="stock", broker_name="mock", symbol="TEST", side="BUY", quantity=7))
    with factory() as session:
        row = session.get(OrderRecord, "stock")
        assert row.quantity == 7 and row.spot_quantity is None and not row.is_exact_spot_order
    corrupt = OrderRecord(broker_name="binance", symbol="BTCUSDT", quantity=0, submission_payload_json="{}")
    assert corrupt.is_exact_spot_order
    with pytest.raises(KeyError):
        _ = corrupt.spot_quantity


def test_dispatch_timeout_durable_no_resend(tmp_path):
    engine=create_engine("sqlite:///"+str(tmp_path/"timeout.sqlite"))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as session:
        session.add(Portfolio(id=2,name="fixture"))
        session.add(SymbolStrategy(id="strategy",symbol="BTCUSDT",side="BUY",status="active"))
    s,b,q,l=candidate()
    intent=prepare(s,b,q,l,NOW,allocation_proof=proof(b),risk_result=RiskCheckResult(),policy_ref="v10")["intent"]
    ex=Exchange()
    ex.fail=True
    with factory() as session:
        session.info["portfolio_id"]=2
        manager=OrderManager(session,adapter(ex))
        review=manager.review_spot_order("strategy",intent,RiskCheckResult(),NOW)
        session.commit()
        approval={"review_id":review,"confirmed":True}
        with pytest.raises(ConnectionError,match="UNKNOWN"):
            manager.dispatch_spot_order("strategy",intent,approval,NOW)
    with factory() as session:
        session.info["portfolio_id"]=2
        row=session.query(OrderRecord).one()
        assert row.status=="unknown"
        manager=OrderManager(session,adapter(ex))
        assert manager.dispatch_spot_order("strategy",intent,approval,NOW)==row.id
        assert ex.calls.count(("POST","/api/v3/order"))==1


def test_concurrent_claim_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    engine=create_engine("sqlite:///"+str(tmp_path/"concurrent.sqlite"))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as session:
        session.add(Portfolio(id=2,name="fixture"))
        session.add(SymbolStrategy(id="strategy",symbol="BTCUSDT",side="BUY",status="active"))
    s,b,q,l=candidate()
    intent=prepare(s,b,q,l,NOW,allocation_proof=proof(b),risk_result=RiskCheckResult(),policy_ref="v10")["intent"]
    ex=Exchange()
    with factory() as session:
        session.info["portfolio_id"]=2
        manager=OrderManager(session,adapter(ex))
        review=manager.review_spot_order("strategy",intent,RiskCheckResult(),NOW)
        session.commit()
    def run(_):
        with factory() as session:
            session.info["portfolio_id"]=2
            return OrderManager(session,adapter(ex)).claim_spot_order(
                "strategy",intent,{"review_id":review,"confirmed":True},NOW)
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows=list(pool.map(run,range(4)))
    assert len({row[0] for row in rows})==1
    assert sum(row[1] is not None for row in rows)==1


@pytest.mark.parametrize("lose_receipt,lose_query,crash_reserved,timeout_still_active,preflight_failure", [(False,False,False,False,False),(True,False,False,False,False),(False,True,False,False,False),(False,False,True,False,False),(False,False,False,True,False),(False,False,False,False,True)])
def test_dispatch_query_cancel_late_fill(tmp_path, lose_receipt, lose_query, crash_reserved, timeout_still_active, preflight_failure):
    engine=create_engine("sqlite:///"+str(tmp_path/"fullflow.sqlite"))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as session:
        session.add(Portfolio(id=2,name="fixture"))
        session.add(SymbolStrategy(id="strategy",symbol="BTCUSDT",side="BUY",status="active"))
    s,b,q,l=candidate()
    intent=prepare(s,b,q,l,NOW,allocation_proof=proof(b),risk_result=RiskCheckResult(),policy_ref="v10")["intent"]
    class FillingExchange(Exchange):
        cancelled=False
        late=False
        cancel_id=None
        query_failed=False
        def __call__(self,method,path,query,headers):
            response=super().__call__(method,path,query,headers)
            if path=="/api/v3/order":
                args=parse_qs(query)
                if method=="DELETE":
                    assert args["orderId"] == ["9"]
                    if timeout_still_active:
                        raise TimeoutError()
                    self.cancelled=True
                    self.cancel_id=args["newClientOrderId"][0]
                    if lose_receipt:
                        raise TimeoutError()
                if method=="GET" and self.cancelled:
                    assert args["orderId"] == ["9"]
                    if lose_query and not self.query_failed:
                        self.query_failed=True
                        raise TimeoutError()
                value={"symbol":"BTCUSDT","clientOrderId":self.cancel_id if self.cancelled else intent["client_id"],"side":"BUY","orderId":9,
                       "origQty":intent["quantity"],"price":intent["limit"],
                       "executedQty":".002" if self.late else ".001",
                       "cummulativeQuoteQty":"100" if self.late else "50",
                       "status":"CANCELED" if self.cancelled else "PARTIALLY_FILLED"}
                if method=="DELETE":
                    value["origClientOrderId"]=intent["client_id"]
                return 200,{},json.dumps(value).encode()
            if path=="/api/v3/myTrades":
                trades=[{"id":j,"orderId":9,"symbol":"BTCUSDT","isBuyer":True,
                         "qty":".001","quoteQty":"50","price":"50000","commission":".05","commissionAsset":"USDT"}
                        for j in range(2 if self.late else 1)]
                return 200,{},json.dumps(trades).encode()
            return response
    ex=FillingExchange()
    from backend.services.action.spot_order_execution import durable_claim_validator, _reserve_cancel
    validator=durable_claim_validator(factory,2,policy_reader=lambda _: "v10",clock=lambda:NOW,require_authority=False)
    with factory() as session:
        session.info["portfolio_id"]=2
        manager=OrderManager(session,adapter(ex,validator))
        review=manager.review_spot_order("strategy",intent,RiskCheckResult(),NOW)
        session.commit()
        oid=manager.dispatch_spot_order("strategy",intent,{"review_id":review,"confirmed":True},NOW)
        assert session.get(OrderRecord,oid).status=="partially_filled"
        session.rollback()
        if crash_reserved:
            row=session.get(OrderRecord,oid)
            claim=SpotClaim(**json.loads(row.submission_payload_json)["spot"])
            reserved=_reserve_cancel(manager,oid,claim)
            assert reserved and not ex.cancelled
            session.rollback()
            # Persisted reservation survived the crash, but no DELETE was sent.
        if preflight_failure:
            row=session.get(OrderRecord,oid)
            claim=SpotClaim(**json.loads(row.submission_payload_json)["spot"])
            reserved=_reserve_cancel(manager,oid,claim)
            session.rollback()
            original_transport=manager.broker_adapter._transport
            def fail_cancel_clock(method,path,query,headers):
                if path=="/api/v3/time" and ex.calls[-1]==("GET","/sapi/v1/account/apiRestrictions"):
                    raise TimeoutError()
                return original_transport(method,path,query,headers)
            manager.broker_adapter._transport=fail_cancel_clock
            with pytest.raises(ConnectionError,match="UNKNOWN"):
                manager.broker_adapter.cancel(claim,order_id="9",cancel_client_id=reserved)
            manager.broker_adapter._transport=original_transport
            session.rollback()
            assert json.loads(session.get(OrderRecord,oid).fill_sync_json).get("cancel_attempted", False) is False
            assert ex.calls.count(("DELETE","/api/v3/order"))==0
            session.rollback()
        if lose_receipt or lose_query or timeout_still_active:
            with pytest.raises(ConnectionError,match="UNKNOWN"):
                manager.recover_spot_order(oid,cancel=True)
            session.rollback()
        from backend.services.action.spot_order_execution import recover_due
        if timeout_still_active:
            assert recover_due(manager,NOW+60000)==[{"order_id":oid,"status":"RECONCILIATION_REQUIRED"}]
            assert recover_due(manager,NOW+61000)==[{"order_id":oid,"status":"RECONCILIATION_REQUIRED"}]
            assert ex.calls.count(("DELETE","/api/v3/order"))==1
            assert json.loads(session.get(OrderRecord,oid).fill_sync_json)["reconciliation_pending"] is True
            return
        from backend.services.action.order_poller import OrderPoller
        def recover():
            return recover_due(manager,NOW+60000)
        poller=OrderPoller(factory,lambda:pytest.fail("spot must not enter stock polling"),
                           recover_spot=recover)
        assert poller._poll_once()==1
        assert session.get(OrderRecord,oid).status=="cancelled"
        assert session.get(OrderRecord,oid).broker_order_id=="9"
        assert json.loads(session.get(OrderRecord,oid).fill_sync_json)["cancel_client_id"]==ex.cancel_id
        session.rollback()
        ex.late=True
        assert recover_due(manager,NOW+61000)==[{"order_id":oid,"status":"cancelled"}]
        final=session.get(OrderRecord,oid)
        assert final.status=="cancelled" and final.spot_filled_quantity=="0.002"
        assert json.loads(final.fill_sync_json)["asset_deltas"]=={"BNB":"0","BTC":"0.002","USDT":"-100.10"}
        from backend.services.action.spot_order_execution import read_spot_order
        exact=read_spot_order(manager,oid)
        assert exact["filled_quantity"]=="0.002" and exact["exchange_order_id"]=="9"
        assert ex.calls.count(("POST","/api/v3/order"))==1
        assert ex.calls.count(("DELETE","/api/v3/order"))==1


@pytest.mark.parametrize("total", [999,1000,1002])
def test_trade_pagination_requires_strict_progress(total):
    class Pages(Exchange):
        def __call__(self, method, path, query, headers):
            result = super().__call__(method, path, query, headers)
            if path == "/api/v3/myTrades":
                args = parse_qs(query)
                assert args["orderId"] == ["9"]
                start = int(args.get("fromId", [str(max(0, total-1000))])[0])
                page = [{"id": i} for i in range(start, min(start + 1000, total))]
                return 200, {}, json.dumps(page).encode()
            return result
    claim = SpotClaim("123", "s8-"+"a"*28, "BUY", ".01", "50000", NOW+1000, "v10", "approved")
    ex = Pages()
    assert [t["id"] for t in adapter(ex).trades(claim, "9")] == list(range(total))
    assert ex.calls.count(("GET", "/api/v3/myTrades")) == (1 if total<1000 else 2)


def test_cancel_requires_verified_order_id():
    claim = SpotClaim("123", "s8-"+"a"*28, "BUY", ".01", "50000", NOW+1000, "v10", "approved")
    ex = Exchange()
    with pytest.raises(ValueError, match="SPOT_CANCEL_IDENTITY_REQUIRED"):
        adapter(ex).cancel(claim)
    assert ("DELETE", "/api/v3/order") not in ex.calls


def test_runtime_validator_claim_one_shot_and_policy_change(tmp_path):
    from backend.services.action.spot_order_execution import durable_claim_validator
    engine=create_engine("sqlite:///"+str(tmp_path/"runtime-claim.sqlite"))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as session:
        session.add(Portfolio(id=2,name="fixture"))
        session.add(SymbolStrategy(id="strategy",symbol="BTCUSDT",side="BUY",status="active"))
    s,b,q,l=candidate()
    intent=prepare(s,b,q,l,NOW,allocation_proof=proof(b),risk_result=RiskCheckResult(),policy_ref="v10")["intent"]
    current=["v10"]
    ex=Exchange()
    validator=durable_claim_validator(factory,2,policy_reader=lambda _:current[0],clock=lambda:NOW,require_authority=False)
    tr=adapter(ex,validator)
    with factory() as session:
        session.info["portfolio_id"]=2
        manager=OrderManager(session,tr)
        review=manager.review_spot_order("strategy",intent,RiskCheckResult(),NOW)
        session.commit()
        oid,claim=manager.claim_spot_order("strategy",intent,{"review_id":review,"confirmed":True},NOW)
    strict=durable_claim_validator(factory,2,policy_reader=lambda _:current[0],clock=lambda:NOW)
    assert not strict(claim,"submit")
    current[0]="v11"
    with pytest.raises(ValueError,match="SPOT_CLAIM_UNQUALIFIED"):
        tr.place(claim)
    assert ex.calls.count(("POST","/api/v3/order"))==0
    current[0]="v10"
    tr.place(claim)
    with pytest.raises(ValueError,match="SPOT_CLAIM_UNQUALIFIED"):
        tr.place(claim)
    assert ex.calls.count(("POST","/api/v3/order"))==1
    with factory() as session:
        assert json.loads(session.get(OrderRecord,oid).fill_sync_json)["submit_attempted"] is True
        assert not validator(claim,"query","999")
        assert not validator(claim,"cancel","999","s8c-"+"b"*28)


# Original PolicySession synthetic release fixture; no production store.
from tests.test_policy_integration import active, session as policy_fixture, metric


def test_policy_budget_uses_active_qualified_denominator(active):
    from backend.services.action.risk_engine import qualified_spot_budget
    policy=policy_fixture()
    policy.assets=policy.assets.model_copy(update={"bucket_weights":{"cash":metric("0.007")}})
    digest=policy.context["policy_reference"]["bundle_sha256"]
    risk,room=qualified_spot_budget(policy,policy_ref=digest,
        allocated_btc_value_cny=Decimal("0"),allocated_cash_cny=Decimal("700"),
        other_pending_buy_cny=Decimal("0"),allocated_budget_cny=Decimal("1000"))
    assert risk.passed and room==Decimal("1000")
    bad,room=qualified_spot_budget(policy,policy_ref="changed",
        allocated_btc_value_cny=Decimal("0"),allocated_cash_cny=Decimal("700"),
        other_pending_buy_cny=Decimal("0"),allocated_budget_cny=Decimal("1000"))
    assert not bad.passed and room is None
    policy.assets=policy.assets.model_copy(update={"complete_inventory":False})
    bad,room=qualified_spot_budget(policy,policy_ref=digest,
        allocated_btc_value_cny=Decimal("0"),allocated_cash_cny=Decimal("700"),
        other_pending_buy_cny=Decimal("0"),allocated_budget_cny=Decimal("1000"))
    assert not bad.passed and room is None


def test_policy_bound_prepare_and_cash_gate(active, monkeypatch):
    from backend.services.action.spot_order_execution import prepare_from_policy
    from backend.services.investment_policy import runtime
    stamp=datetime.fromtimestamp((NOW-1000)/1000,timezone.utc).isoformat()
    monkeypatch.setattr(runtime,"utc_now",lambda:datetime.fromtimestamp(NOW/1000,timezone.utc).isoformat())
    policy=policy_fixture()
    policy.assets=policy.assets.model_copy(update={"as_of":stamp,"btc_weight":metric("0.004"),
        "bucket_weights":{"cash":metric("0.007")}})
    digest=policy.context["policy_reference"]["bundle_sha256"]
    s,b,q,l=candidate()
    s=replace(s,target_weight="1")
    b=replace(b,allocated_btc=".001",cash_total="50",account_free_usdt="50")
    l=replace(l,policy_ref=digest)
    result=prepare_from_policy(s,b,q,l,NOW,allocation_proof=proof(b),policy_session=policy,
        fx_usdt_cny="7",other_pending_buy_cny="0",allocated_budget_cny="1000")
    assert result["intent"]["policy_asset_snapshot_id"]==policy.assets.snapshot_id
    assert result["intent"]["side"]=="BUY"
    policy.assets=policy.assets.model_copy(update={"bucket_weights":{"cash":metric("0.50")}})
    assert prepare_from_policy(s,b,q,l,NOW,allocation_proof=proof(b),policy_session=policy,
        fx_usdt_cny="7",other_pending_buy_cny="0",allocated_budget_cny="1000")["intent"] is None


def test_runtime_quantity_key_mapping_without_real_secrets(monkeypatch):
    import backend.services.action.brokers.binance_spot_execution as transport
    fake={"ENABLE_BINANCE_QUANT_SPOT_TRADING":"true","BINANCE_UID":"123",
          "BINANCE_QUANT_API_KEY":"quant-fixture","BINANCE_QUANT_API_SECRET":"quant-secret"}
    requested=[]
    def env(name):
        requested.append(name)
        return fake.get(name)
    monkeypatch.setattr(transport,"normalized_optional_env",env)
    monkeypatch.setattr(transport,"connect_port",lambda:1)
    with pytest.raises(ValueError,match="DISABLED"):
        BinanceSpotExecution.from_runtime(validate_claim=lambda *args:False)
    assert not requested
    runner=BinanceSpotExecution.from_runtime(validate_claim=lambda *args:False,runtime_authorized=True)
    assert runner._config.api_key=="quant-fixture" and runner._account_id=="123"
    fake.pop("BINANCE_QUANT_API_SECRET")
    with pytest.raises(ValueError,match="CONFIG_REQUIRED"):
        BinanceSpotExecution.from_runtime(validate_claim=lambda *args:False,runtime_authorized=True)
    assert "BINANCE_API_KEY" not in requested and "BINANCE_API_SECRET" not in requested


def test_trade_pagination_rejects_repeated_boundary():
    class DuplicatePage(Exchange):
        def __call__(self, method, path, query, headers):
            result = super().__call__(method, path, query, headers)
            if path == "/api/v3/myTrades":
                start = int(parse_qs(query)["fromId"][0])
                page = [{"id": i} for i in range(1000)] if start == 0 else [{"id": 999}]
                return 200, {}, json.dumps(page).encode()
            return result
    claim = SpotClaim("123", "s8-"+"a"*28, "BUY", ".01", "50000", NOW+1000, "v10", "approved")
    with pytest.raises(ValueError, match="SPOT_FILL_PAGE_INVALID"):
        adapter(DuplicatePage()).trades(claim, "9")


def test_sell_budget_requires_price_ceiling_and_unsettled_credit(active, monkeypatch):
    from backend.services.action.spot_order_execution import prepare_from_policy
    from backend.services.investment_policy import runtime
    stamp=datetime.fromtimestamp((NOW-1000)/1000,timezone.utc).isoformat()
    monkeypatch.setattr(runtime,"utc_now",lambda:datetime.fromtimestamp(NOW/1000,timezone.utc).isoformat())
    policy=policy_fixture()
    policy.assets=policy.assets.model_copy(update={"as_of":stamp,"btc_weight":metric("0.004"),
        "bucket_weights":{"cash":metric("0.007")}})
    digest=policy.context["policy_reference"]["bundle_sha256"]
    s,b,q,l=candidate()
    s=replace(s,target_weight="0")
    b=replace(b,allocated_btc=".001",cash_total="50",account_free_usdt="50")
    l=replace(l,policy_ref=digest)
    def planned(**kwargs):
        return prepare_from_policy(s,b,q,l,NOW,allocation_proof=proof(b),policy_session=policy,
            fx_usdt_cny="7",other_pending_buy_cny="0",allocated_budget_cny="1000",**kwargs)
    assert planned()["reason"]=="TEMPORARY_CASH_EXIT_REVIEW_REQUIRED"
    assert planned(sell_price_ceiling="1000000",unsettled_credit_cny="0")["intent"] is None
    assert planned(sell_price_ceiling="51000",unsettled_credit_cny="10000")["intent"] is None
    out=planned(sell_price_ceiling="51000",unsettled_credit_cny="0")
    assert out["intent"]["side"]=="SELL" and out["intent"]["sell_price_ceiling"]=="51000"


def test_cancel_reservation_has_one_concurrent_send_authority(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from backend.services.action.spot_order_execution import durable_claim_validator, _save_observation, _reserve_cancel
    engine=create_engine("sqlite:///"+str(tmp_path/"cancel-concurrent.sqlite"))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as db:
        db.add(Portfolio(id=2,name="fixture"))
        db.add(SymbolStrategy(id="strategy",symbol="BTCUSDT",side="BUY",status="active"))
    s,b,q,l=candidate()
    intent=prepare(s,b,q,l,NOW,allocation_proof=proof(b),risk_result=RiskCheckResult(),policy_ref="v10")["intent"]
    validator=durable_claim_validator(factory,2,policy_reader=lambda _:"v10",clock=lambda:NOW,require_authority=False)
    ex=Exchange()
    with factory() as db:
        db.info["portfolio_id"]=2
        manager=OrderManager(db,adapter(ex,validator))
        review=manager.review_spot_order("strategy",intent,RiskCheckResult(),NOW)
        db.commit()
        oid,claim=manager.claim_spot_order("strategy",intent,{"review_id":review,"confirmed":True},NOW)
        _save_observation(manager,oid,claim,{"symbol":"BTCUSDT","clientOrderId":claim.client_id,
            "side":claim.side,"orderId":9,"origQty":claim.quantity,"price":claim.price,
            "executedQty":"0","cummulativeQuoteQty":"0","status":"NEW"})
        reserved=_reserve_cancel(manager,oid,claim)
        assert _reserve_cancel(manager,oid,claim)==reserved
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes=list(pool.map(lambda _:validator(claim,"cancel_send","9",reserved),range(4)))
    assert outcomes.count(True)==1
    with factory() as db:
        db.info["portfolio_id"]=2
        manager=OrderManager(db,adapter(ex,validator))
        assert _reserve_cancel(manager,oid,claim) is None
        assert json.loads(db.get(OrderRecord,oid).fill_sync_json)["cancel_attempted"] is True


def test_current_policy_consumes_owner_budget_and_exact_allocation(active, monkeypatch, tmp_path):
    from contextlib import contextmanager
    from backend.services.action.spot_order_execution import prepare_from_current_policy
    from backend.services.investment_policy.btc_governance import (
        ExposureEvidence, Funding, Position as BtcPosition, StrategyBudgetEvidence)
    from backend.services.investment_policy import runtime

    stamp = datetime.fromtimestamp((NOW-1000)/1000, timezone.utc)
    monkeypatch.setattr(runtime, "utc_now", lambda: datetime.fromtimestamp(NOW/1000, timezone.utc).isoformat())
    policy = policy_fixture()
    policy.assets = policy.assets.model_copy(update={"as_of": stamp.isoformat(), "btc_weight": None,
                                                     "bucket_weights": {}})
    policy.allocation_hierarchy = {"secondary": {
        "btc": {"current_ratio": "0.004", "amount_cny": "400"},
        "cash": {"current_ratio": "0.007", "amount_cny": "700"},
    }}
    @contextmanager
    def assemble(portfolio_id, *, strategic):
        assert portfolio_id == 7 and strategic is False
        yield policy
    monkeypatch.setattr("backend.services.allocation_service._assembled_policy_assets", assemble)
    s,b,q,l = candidate()
    s = replace(s,target_weight="1")
    b = replace(b,allocated_btc=".001",cash_total="50",account_free_usdt="50")
    l = replace(l,policy_ref=policy.context["policy_reference"]["bundle_sha256"])
    account_receipt={"account":b.account,"observed_at":b.observed_at,"orders_observed_at":NOW-500,"balance_inventory":[
        {"asset":"BTC","free":b.account_free_btc,"quantity":b.total_account_btc},
        {"asset":"USDT","free":b.account_free_usdt,"quantity":"50"}],"orders":[]}
    allocation_proof=replace(proof(b), receipt_sha256=fingerprint(account_receipt))
    budget = StrategyBudgetEvidence(as_of=stamp,authorization_ref="approved-fixture",
        ownership_ref=allocation_proof.receipt_sha256,authorized_cny=Decimal("1000"),
        occupied_principal_cny=Decimal("350"),remaining_deployable_cny=Decimal("350"),
        position_ids={"strategy-btc","strategy-usdt"},funding_balances_cny={"cash-slice":Decimal("350")})
    exposure = ExposureEvidence(as_of=stamp,denominator_cny=Decimal("100000"),
        denominator_qualified=True,positions_complete=True,funding_complete=True,orders_complete=True,
        positions=(BtcPosition(identity="strategy-btc",asset="BTC",sleeve="STRATEGY",capital_id="btc-slice",
                              qualified=True,value_cny=Decimal("350")),
                   BtcPosition(identity="strategy-usdt",asset="USDT",sleeve="STRATEGY",capital_id="cash-slice",
                              qualified=True,value_cny=Decimal("350")),
                   BtcPosition(identity="long-term",asset="BTC",sleeve="LONG_TERM",capital_id="lt-slice",
                              qualified=True,value_cny=Decimal("50"))),
        uninvested_funding=(Funding(identity="cash",capital_id="cash-slice",sleeve="STRATEGY",
                                   qualified=True,value_cny=Decimal("350")),),
        strategy_budget_cny=Decimal("1000"),strategy_budget_evidence=budget)
    def run(e=exposure, receipt=account_receipt):
        return prepare_from_current_policy(7,s,b,q,l,NOW,allocation_proof=allocation_proof,
                                           account_receipt=receipt,exposure=e,fx_usdt_cny="7")
    out = run()
    assert out["intent"]["side"] == "BUY"
    assert out["intent"]["strategy_authorization_ref"] == "approved-fixture"
    assert out["intent"]["strategy_budget_digest"]
    from backend.services.action.m6_monthly import CapitalMovement, monthly_signal
    from backend.services.action.spot_order_execution import prepare_monthly_policy
    from tests.test_s8_m6_monthly import MONTHS, BASE
    month=monthly_signal(datetime(2027,1,1,tzinfo=timezone.utc).date(),
        MONTHS[:-1]+[("2026-12-31","110")],known_at=BASE+60_000)
    monthly=prepare_monthly_policy(7,month,b,q,l,NOW,
        capital_events=[CapitalMovement("opening","OPENING_ALLOCATION","100",BASE,True)],
        allocation_proof=allocation_proof,account_receipt=account_receipt,exposure=exposure,fx_usdt_cny="7")
    assert monthly["intent"]["side"]=="BUY"
    assert monthly["intent"]["net_external_principal"]=="100"
    assert monthly["intent"]["capital_event_digest"]
    assert monthly["intent"]["market_signal_digest"]

    # Exact private prepare -> human-confirmation record -> durable one-shot
    # claim. The transport is the same intercepted, no-network exchange.
    from backend.services.action.spot_order_execution import durable_claim_validator
    engine=create_engine("sqlite:///"+str(tmp_path/"authority.sqlite"))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as db:
        db.add(Portfolio(id=7,name="fixture"))
        db.add(SymbolStrategy(id="strategy",symbol="BTCUSDT",side="BUY",status="active"))
    ex=Exchange()
    strict=durable_claim_validator(factory,7,policy_reader=lambda _:l.policy_ref,clock=lambda:NOW)
    tr=adapter(ex,strict)
    with factory() as db:
        db.info["portfolio_id"]=7
        manager=OrderManager(db,tr)
        intent=out["intent"]
        review=manager.review_spot_order("strategy",intent,RiskCheckResult(),NOW)
        db.commit()
        with pytest.raises(ValueError,match="SPOT_DURABLE_CONFIRMATION_REQUIRED"):
            manager.claim_spot_order("strategy",intent,{"review_id":review,"confirmed":True},NOW)
        approval=manager.confirm_spot_review(review,intent,NOW,confirmed=True)
        db.commit()
        oid,claim=manager.claim_spot_order("strategy",intent,approval,NOW)
        assert strict(claim,"submit")
        with factory.begin() as changed:
            changed.get(SymbolStrategy,"strategy").status="paused"
        assert not strict(claim,"submit")
        with factory.begin() as changed:
            changed.get(SymbolStrategy,"strategy").status="active"
        tr.place(claim)
        assert not strict(claim,"submit")
        assert ex.calls.count(("POST","/api/v3/order")) == 1

    assert run(exposure.model_copy(update={"strategy_budget_evidence":None}))["intent"] is None
    assert run(exposure.model_copy(update={"orders_complete":False}))["intent"] is None
    assert run(receipt={**account_receipt,"account":"other"})["intent"] is None
    assert run(exposure.model_copy(update={"denominator_cny":Decimal("101000")}))["intent"] is None
    policy.allocation_hierarchy["secondary"]["cash"]["current_ratio"] = None
    assert run()["reason"] == "POLICY_RISK_UNQUALIFIED"


def test_capture_spot_account_reuses_readonly_balance_and_order_source():
    from backend.services.action.spot_order_execution import capture_spot_account
    from backend.services.broker_sync.binance.sync_service import BinanceSyncService
    from tests.test_binance_spot import Source
    class ReadonlySource(Source):
        def transport(self,path,query,headers):
            if path == "/api/v3/openOrders":
                self.calls.append((path,parse_qs(query)))
                return 200,{},b"[]"
            return super().transport(path,query,headers)
    source=ReadonlySource()
    service=BinanceSyncService(source.config,client=source.client())
    receipt=capture_spot_account(service)
    assert receipt["account"] == source.config.account_id
    assert receipt["balance_inventory"][0]["asset"] == "BTC"
    assert receipt["orders"] == []
    assert set(path for path,_ in source.calls) == {"/api/v3/time","/api/v3/account","/api/v3/openOrders"}


def test_independent_strategy_authority_revocable(tmp_path, monkeypatch):
    from backend.services.action.m6_authorization import METHOD
    from backend.services.action.spot_order_execution import authorize_strategy_review, durable_claim_validator
    engine=create_engine('sqlite:///' + str(tmp_path/'authority.sqlite'))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as db:
        db.add(Portfolio(id=2,name='fixture'))
        db.add(SymbolStrategy(id='strategy',symbol='BTCUSDT',side='BUY',status='active'))
    authority={'authorization_ref':'a'*64, 'account':'123', 'strategy':'M6', 'method':METHOD,
               'symbol':'BTCUSDT', 'approved_at':'2026-12-24T00:00:00+00:00'}
    current=[authority]
    monkeypatch.setattr('backend.services.action.m6_authorization.runtime_reader',lambda *args, **kwargs: current[0])
    signal, balance, quote, limits=candidate()
    intent=prepare(signal,balance,quote,limits,NOW,allocation_proof=proof(balance),risk_result=RiskCheckResult(),policy_ref='v10')['intent']
    intent.update(strategy_authorization_ref='a'*64,strategy_method=METHOD,capital_event_digest='b'*64,market_signal_digest='c'*64,strategy_budget_digest='d'*64,
                  policy_asset_snapshot_id='fixture-snapshot',policy_evidence_digest='e'*64)
    validator=durable_claim_validator(factory,2,policy_reader=lambda _: 'v10',clock=lambda:NOW)
    with factory() as db:
        db.info['portfolio_id']=2
        manager=OrderManager(db,adapter(Exchange(),validator))
        review=manager.review_spot_order('strategy',intent,RiskCheckResult(),NOW)
        approval=authorize_strategy_review(manager,review,intent,NOW)
        assert approval['approval_mode']=='INDEPENDENT_STRATEGY' and 'confirmed' not in approval
        db.commit()
        _,claim=manager.claim_spot_order('strategy',intent,approval,NOW)
        assert validator(claim,'submit')
        current[0]=None
        assert not validator(claim,'submit')


def test_existing_futures_permission_does_not_expand_spot_transport():
    exchange = Exchange()
    broker = adapter(exchange)
    assert broker.authenticate(None)
    before = list(exchange.calls)
    for path in ("/fapi/v1/order", "/dapi/v1/order", "/sapi/v1/margin/order", "/sapi/v1/asset/transfer"):
        with pytest.raises(ValueError, match="SPOT_ROUTE_UNQUALIFIED"):
            broker._send("POST", path, {"symbol": "BTCUSDT"})
    assert exchange.calls == before


def test_m6_automatic_full_policy_review_claim_and_transport(active, monkeypatch, tmp_path):
    from contextlib import contextmanager
    from backend.services.action import m6_execution_job
    from backend.services.action.m6_owner_inputs import exposure_from_policy
    from backend.services.action.m6_monthly import METHOD, CapitalMovement, monthly_signal
    from backend.services.action.spot_order_execution import durable_claim_validator
    from backend.services.investment_policy import runtime
    from tests.test_s8_m6_monthly import MONTHS, BASE
    from backend.services.action.m6_inventory import inventory
    stamp=datetime.fromtimestamp((NOW-1000)/1000,timezone.utc)
    monkeypatch.setattr(runtime,'utc_now',lambda:datetime.fromtimestamp(NOW/1000,timezone.utc).isoformat())
    policy=policy_fixture()
    policy.assets=policy.assets.model_copy(update={'as_of':stamp.isoformat(),'btc_weight':None,'bucket_weights':{}})
    policy.allocation_hierarchy={'secondary':{'btc':{'current_ratio':'0.004','amount_cny':'400'},
                                            'cash':{'current_ratio':'0.007','amount_cny':'700'}}}
    @contextmanager
    def assemble(portfolio_id,*,strategic):
        assert portfolio_id==7 and not strategic
        yield policy
    monkeypatch.setattr('backend.services.allocation_service._assembled_policy_assets',assemble)
    method=monthly_signal(datetime(2027,1,1,tzinfo=timezone.utc).date(),MONTHS[:-1]+[("2026-12-31","110")],known_at=BASE+1000)
    monkeypatch.setattr(m6_execution_job,'read_frozen',lambda *a:method)
    _,balance,quote,limits=candidate()
    balance=replace(balance,allocated_btc='0',cash_total='50',account_free_btc='.001',total_account_btc='.001',account_free_usdt='50')
    ref=policy.context['policy_reference']['bundle_sha256']
    limits=replace(limits,policy_ref=ref)
    authority={'authorization_ref':'approved-fixture','account':'123','strategy':'M6','method':METHOD,
               'symbol':'BTCUSDT','approved_at':'2026-12-24T00:00:00+00:00'}
    authority_reader=lambda *a,**k:authority
    monkeypatch.setattr('backend.services.action.m6_authorization.runtime_reader',authority_reader)
    receipt={'account':'123','observed_at':balance.observed_at,'orders_observed_at':NOW-500,
             'balance_inventory':[{'asset':'BTC','free':'.001','quantity':'.001'},
                                  {'asset':'USDT','free':'50','quantity':'50'}],'orders':[]}
    allocation=replace(proof(balance),receipt_sha256=fingerprint(receipt))
    exposure=exposure_from_policy(policy,balance,authority,allocation,Decimal('7'),Decimal('50'))
    evidence=dict(snapshot=balance,quote=quote,limits=limits,capital_events=[CapitalMovement('opening','OPENING_ALLOCATION','50',BASE,True)],
                  allocation_proof=allocation,account_receipt=receipt,exposure=exposure,fx_usdt_cny='7')
    engine=create_engine('sqlite:///'+str(tmp_path/'automatic.sqlite'))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory.begin() as db:
        db.add(Portfolio(id=7,name='fixture'))
    class AutoExchange(Exchange):
        def __init__(self):
            super().__init__(); self.order=None
        def __call__(self,method,path,query,headers):
            if path=='/api/v3/order':
                args=parse_qs(query)
                self.calls.append((method,path))
                if method=='POST':
                    self.order={'symbol':'BTCUSDT','clientOrderId':args['newClientOrderId'][0],'side':'BUY','orderId':9,
                                'origQty':args['quantity'][0],'price':args['price'][0],'executedQty':'0',
                                'cummulativeQuoteQty':'0','status':'NEW'}
                    return 200,{},json.dumps(self.order).encode()
                order={**self.order,'status':'FILLED','executedQty':self.order['origQty'],
                       'cummulativeQuoteQty':str(Decimal(self.order['origQty'])*Decimal(self.order['price']))}
                return 200,{},json.dumps(order).encode()
            if path=='/api/v3/myTrades':
                self.calls.append((method,path))
                order=self.order
                return 200,{},json.dumps([{'id':1,'symbol':'BTCUSDT','orderId':9,'isBuyer':True,
                           'qty':order['origQty'],'price':order['price'],'quoteQty':str(Decimal(order['origQty'])*Decimal(order['price'])),
                           'commission':'0','commissionAsset':'USDT'}]).encode()
            return super().__call__(method,path,query,headers)
    ex=AutoExchange()
    validator=durable_claim_validator(factory,7,policy_reader=lambda _:ref,clock=lambda:NOW)
    def adapter_factory(*args,**kwargs):
        return adapter(ex,validator)
    params=dict(evidence_reader=lambda *a:evidence,adapter_factory=adapter_factory,authority_reader=authority_reader,clock=lambda:NOW)
    assert m6_execution_job.execute_once(factory,7,'123',**params)=='M6_OPPORTUNITY_DISPATCHED'
    assert m6_execution_job.execute_once(factory,7,'123',**params)=='M6_OPPORTUNITY_ALREADY_CLAIMED'
    assert ex.calls.count(('POST','/api/v3/order'))==1
    m6_execution_job.recover(factory,7,'123',adapter_factory=adapter_factory,clock=lambda:NOW)
    with factory() as db:
        assert inventory(db,7,'123')['allocated_btc']>0


def test_approved_independent_scope_unknown_portfolio_keeps_existing_risk_blocks(active,monkeypatch):
    from types import SimpleNamespace
    from backend.services.action import independent_spot_risk as scope
    from backend.services.investment_policy.independent_spot import IndependentSpotStrategy
    from backend.services.investment_policy.contracts import parse_snapshot
    from backend.services.action.m6_monthly import METHOD
    policy=policy_fixture()
    snapshot_policy=parse_snapshot(policy.context['snapshot'])
    scoped=SimpleNamespace(independent_spot_strategy=IndependentSpotStrategy(),rules=snapshot_policy.rules,allocation=snapshot_policy.allocation)
    context=policy.context
    ref=context['policy_reference']['bundle_sha256']
    monkeypatch.setattr(scope,'active_scope',lambda _: (context,scoped))
    authorization={'authorization_ref':'approved'}
    monkeypatch.setattr('backend.services.action.m6_authorization.runtime_reader',lambda *a,**k:authorization)
    signal,balance,quote,limits=candidate()
    signal=replace(signal,target_weight='1',version=METHOD)
    balance=replace(balance,allocated_btc='0',cash_total='50',account_free_usdt='50')
    limits=replace(limits,policy_ref=ref,max_exposure_usdt='50',max_order_usdt='50')
    receipt={'account':'123','observed_at':balance.observed_at,'orders_observed_at':NOW-500,
             'balance_inventory':[{'asset':'BTC','free':balance.account_free_btc,'quantity':balance.total_account_btc},
                                  {'asset':'USDT','free':'50','quantity':'50'}],'orders':[]}
    allocation=replace(proof(balance),receipt_sha256=fingerprint(receipt))
    risk={'policy_reference':context['policy_reference'],'risk_diagnostic':{'status':'UNKNOWN','asset_issues':['POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED'],'existing_safety_blocks':[],'triggers':[]},
          'concentration':{'snapshot_id':'current','denominator_cny':None,'btc':{'policy_hits':[],'known_spot_cny':None}}}
    def run():
        return scope.prepare_independent(7,signal,balance,quote,limits,NOW,allocation_proof=allocation,account_receipt=receipt,
                 authority=authorization,risk_context=risk,fx_usdt_cny='7',sell_price_ceiling='1000000')
    out=run()
    assert out['intent']['side']=='BUY' and out['intent']['aggregate_policy_risk_status']=='UNKNOWN_INDEPENDENT_SCOPE'
    risk['concentration']['btc']['policy_hits']=[{'rule_id':'known-btc-warning'}]
    assert run()['intent'] is None
    monkeypatch.setattr(scope,'active_scope',lambda _:None)
    assert run()['reason']=='M6_INDEPENDENT_POLICY_NOT_ACTIVE'


def test_quant_credentials_reuse_private_file_without_normal_key(tmp_path,monkeypatch):
    from backend.services.action.brokers.binance_spot_execution import BinanceSpotExecution
    contract=tmp_path/'database-contract.json'
    contract.write_text('{}')
    creds=tmp_path/'binance-quant-credentials.json'
    creds.write_text(json.dumps({'BINANCE_QUANT_API_KEY':'a'*16,'BINANCE_QUANT_API_SECRET':'b'*16}))
    creds.chmod(0o600)
    monkeypatch.setenv('WEALTHPILOT_SQLITE_CONTRACT',str(contract))
    monkeypatch.setenv('BINANCE_UID','123')
    monkeypatch.setenv('BINANCE_HTTPS_CONNECT_PORT','9999')
    monkeypatch.setenv('ENABLE_BINANCE_QUANT_SPOT_TRADING','true')
    monkeypatch.delenv('BINANCE_QUANT_API_KEY',raising=False); monkeypatch.delenv('BINANCE_QUANT_API_SECRET',raising=False)
    broker=BinanceSpotExecution.from_runtime(validate_claim=lambda *a:False,runtime_authorized=True)
    assert broker._config.api_key=='a'*16
    creds.chmod(0o644)
    with pytest.raises(ValueError,match='SHARED_PRIVATE_OWNER_REQUIRED'):
        BinanceSpotExecution.from_runtime(validate_claim=lambda *a:False,runtime_authorized=True)


def test_m6_prefund_changes_spendable_cash_not_target_or_sell_direction(active, monkeypatch):
    from types import SimpleNamespace
    from backend.services.action import independent_spot_risk as scope
    from backend.services.action.m6_monthly import CapitalMovement
    from backend.services.action.spot_order_execution import prepare_monthly_policy
    from tests.test_s8_m6_monthly import BASE, signal

    context = policy_fixture().context
    auth = {"authorization_ref": "approved"}
    monkeypatch.setattr(scope, "active_scope", lambda _: (context, SimpleNamespace()))
    monkeypatch.setattr("backend.services.action.m6_authorization.runtime_reader", lambda *a, **k: auth)
    risk = {"policy_reference": context["policy_reference"], "risk_diagnostic": {
        "status": "UNKNOWN", "asset_issues": ["POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED"]},
        "concentration": {"snapshot_id": "current", "btc": {}}}
    _, b, q, l = candidate()
    l = replace(l, policy_ref=context["policy_reference"]["bundle_sha256"])
    q = replace(q, min_notional="5")
    frozen = signal()
    base = CapitalMovement("opening", "OPENING_ALLOCATION", "200", BASE, True)
    sent = CapitalMovement("s2-prefund:MAIN_UMFUTURE:11", "INTERNAL_TRANSFER", "100", NOW-2000, True)

    def run(cash, held, events, frozen_signal=frozen):
        balance = replace(b, allocated_btc=held, cash_total=cash, account_free_usdt=cash)
        equity = Decimal(cash)+Decimal(held)*Decimal(b.mark)
        limits = replace(l, max_exposure_usdt=str(equity), max_order_usdt=str(equity))
        receipt = {"account": balance.account, "observed_at": balance.observed_at, "orders_observed_at": NOW-500,
                   "balance_inventory": [
                       {"asset": "BTC", "free": balance.account_free_btc, "quantity": balance.total_account_btc},
                       {"asset": "USDT", "free": cash, "quantity": cash}], "orders": []}
        allocation = replace(proof(balance), receipt_sha256=fingerprint(receipt))
        return prepare_monthly_policy(7, frozen_signal, balance, q, limits, NOW,
            capital_events=events, allocation_proof=allocation, account_receipt=receipt,
            exposure=None, fx_usdt_cny="7", sell_price_ceiling="1000000",
            independent_context=risk, strategy_authority=auth)

    before = run("110", ".0018", [base])
    after = run("10", ".0018", [base, sent])
    for result in (before, after):
        assert result["intent"]["side"] == "BUY"
        assert Decimal(result["intent"]["desired_btc"]) == Decimal(".002")
        assert result["intent"]["net_external_principal"] == "200"
        assert result["intent"]["market_signal_digest"] == before["intent"]["market_signal_digest"]
    assert Decimal(after["intent"]["quantity"]) < Decimal(before["intent"]["quantity"])
    assert Decimal(after["intent"]["reserve_usdt"]) <= 10
    assert run("100", ".0020", [base])["reason"] == "AT_TARGET"
    assert run("0", ".0020", [base, sent])["reason"] == "AT_TARGET"
    assert run("0", ".0020", [base])["intent"]["side"] == "SELL"
    assert run("0", ".0020", [base, sent], replace(frozen, long=False))["intent"]["side"] == "SELL"
    print("legacy intent -> full BUY -> cash-limited BUY:", before["intent"]["quantity"], after["intent"]["quantity"],
          "reserved", after["intent"]["reserve_usdt"], "; same existing BTC -> AT_TARGET")
