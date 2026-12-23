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
from scripts.migrate_s8_spot_decimal import migrate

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
                response = {"enableSpotAndMarginTrading": True}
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


def adapter(exchange, validator=lambda claim, action: True):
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
    tr.cancel(c)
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
                  "executedQty":"0.003","cummulativeQuoteQty":"150","status":"PARTIALLY_FILLED"}
        fills=[{"id":j,"orderId":9,"symbol":"BTCUSDT","isBuyer":True,"qty":".001","quoteQty":"50","price":"50000",
                "commission":fee,"commissionAsset":asset}
               for j,(asset,fee) in enumerate([("BTC",".000001"),("USDT",".05"),("BNB",".0002")])]
        row=manager.reconcile_spot_order(oid,claim,observed,fills)
        assert row.spot_filled_quantity=="0.003"
        assert json.loads(row.fill_sync_json)["fees"]=={"BTC":"0.000001","USDT":"0.05","BNB":"0.0002"}
        manager.reconcile_spot_order(oid,claim,observed,fills)
        session.expire_all()
        assert session.get(SymbolStrategy,"strategy").spot_cumulative_filled_quantity=="0.003"
        with pytest.raises(ValueError,match="CONFLICT"):
            manager.reconcile_spot_order(oid,claim,observed,[dict(fills[0],commission=".1")])


def test_additive_migration(tmp_path):
    import sqlite3
    with sqlite3.connect(tmp_path/"old.sqlite") as db:
        db.execute("create table symbol_strategies(id text, target_quantity integer)")
        db.execute("create table order_records(id text, quantity integer)")
        db.execute("insert into symbol_strategies values('stock',7)")
        db.execute("insert into order_records values('stock',7)")
        migrate(db)
        migrate(db)
        assert db.execute("select quantity,spot_quantity from order_records").fetchone()==(7,None)
        assert db.execute("select target_quantity,spot_target_quantity from symbol_strategies").fetchone()==(7,None)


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


def test_dispatch_query_cancel_late_fill(tmp_path):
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
        def __call__(self,method,path,query,headers):
            response=super().__call__(method,path,query,headers)
            if path=="/api/v3/order":
                if method=="DELETE":
                    self.cancelled=True
                value={"symbol":"BTCUSDT","clientOrderId":intent["client_id"],"side":"BUY","orderId":9,
                       "executedQty":".002" if self.late else ".001",
                       "cummulativeQuoteQty":"100" if self.late else "50",
                       "status":"CANCELED" if self.cancelled else "PARTIALLY_FILLED"}
                return 200,{},json.dumps(value).encode()
            if path=="/api/v3/myTrades":
                trades=[{"id":j,"orderId":9,"symbol":"BTCUSDT","isBuyer":True,
                         "qty":".001","quoteQty":"50","price":"50000","commission":".05","commissionAsset":"USDT"}
                        for j in range(2 if self.late else 1)]
                return 200,{},json.dumps(trades).encode()
            return response
    ex=FillingExchange()
    with factory() as session:
        session.info["portfolio_id"]=2
        manager=OrderManager(session,adapter(ex))
        review=manager.review_spot_order("strategy",intent,RiskCheckResult(),NOW)
        session.commit()
        oid=manager.dispatch_spot_order("strategy",intent,{"review_id":review,"confirmed":True},NOW)
        assert session.get(OrderRecord,oid).status=="partially_filled"
        session.rollback()
        assert manager.recover_spot_order(oid,cancel=True).status=="cancelled"
        ex.late=True
        final=manager.recover_spot_order(oid)
        assert final.status=="cancelled" and final.spot_filled_quantity=="0.002"
        assert json.loads(final.fill_sync_json)["asset_deltas"]=={"BNB":"0","BTC":"0.002","USDT":"-100.10"}
        assert ex.calls.count(("POST","/api/v3/order"))==1
        assert ex.calls.count(("DELETE","/api/v3/order"))==1
