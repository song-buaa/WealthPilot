"""Native synthetic units. GETs are isolated and never use an exchange credential."""
from copy import deepcopy
from datetime import date, timedelta, datetime, timezone
from decimal import Decimal as D
import json
from types import SimpleNamespace
from urllib.parse import parse_qsl

import pytest

from backend.services.broker_sync.binance.client import (
    BinanceReadonlyClient, UM_INCOME, UM_TRADES, Configuration)
from backend.services.portfolio_history import um_income_archive as archive
from backend.services.portfolio_history.um_bridge import reconcile
from backend.services.portfolio_history.period_estimates import owner_digest

ASSET = "SAMPLEUSDT"
AT = 1750000000000


def snapshot(ms, balance, floating, qty):
    return dict(observed_at=datetime.fromtimestamp(ms/1000,timezone.utc).isoformat(),
                wallet_balance=balance, unrealized_pnl=floating, equity=str(D(balance)+D(floating)),
                positions_open=bool(D(qty)),
                contracts=[dict(symbol=ASSET, positionSide="BOTH", positionAmt=qty,
                                unrealizedProfit=floating)] if D(qty) else [])


def posting(kind, value, key, stamp=AT):
    return dict(time=stamp, incomeType=kind, asset="USDT", symbol=ASSET, tranId=key, income=value,
                tradeId="8" if kind in ("REALIZED_PNL","COMMISSION") else "")


def execution():
    return dict(time=AT, id=8, symbol=ASSET, qty="2", price="5.00", realizedPnl="3.5",
                commissionAsset="USDT", marginAsset="USDT", commission="0.1",
                side="SELL", buyer=False, positionSide="BOTH")


def bridge():
    opening = snapshot(AT-1000, "100", "2", "4")
    closing = snapshot(AT+1000, "123.2", "1", "2")
    events = [posting("COMMISSION","-0.10",1), posting("REALIZED_PNL","3.5",2),
              posting("FUNDING_FEE","-0.2",3), posting("TRANSFER","20",4)]
    leg = dict(time=datetime.fromtimestamp(AT/1000,timezone.utc).isoformat(),currency="USDT",
               native_amount="-20")
    return opening, closing, events, [execution()], [leg]


def test_partial_close_signed_fee_funding_and_internal_transfer():
    # Account gain = margin delta minus the Spot counterleg. Do not append ledger gain twice.
    a,b,events,trades,legs = bridge()
    r = reconcile(a,b,events,trades,legs)
    assert D(r["native_gain"]) == D("2.20") == D(b["equity"])-D(a["equity"])-20
    assert D(r["floating_change"]) == -1 and D(r["internal_change"]) == 20
    assert r["position_coverage"]=="PAIR_RECONCILED" and r["fills"]==1
    assert D(r["settled"]["COMMISSION"])==D("-0.10")
    assert r["qualification"]=="CONDITIONAL_EQUITY_BRIDGE"


@pytest.mark.parametrize("case", [
    "cash", "float", "qty", "missing_pnl", "missing_fill", "fee", "duplicate", "trade_duplicate",
    "fee_asset", "unknown", "one_leg", "clock", "duplicate_transfer", "symbol", "duplicate_leg",
    "rebate", "nonfinite", "side", "position", "clock_skew", "fractional_id",
])
def test_reject_broken_native_bridges(case):
    a,b,rows,fills,legs = bridge()
    if case=="cash": b.update(wallet_balance="123.3",equity="124.3")
    if case=="float": b["unrealized_pnl"]="2"
    if case=="qty": fills[0]["qty"]="1"
    if case=="missing_pnl": rows.pop(1)
    if case=="missing_fill": fills.clear()
    if case=="fee": rows[0]["income"]="0.1"
    if case=="duplicate": rows.append(rows[0])
    if case=="trade_duplicate": fills.append(fills[0])
    if case=="fee_asset": fills[0]["commissionAsset"]="BNB"
    if case=="unknown": rows.append(posting("UNKNOWN","0",6))
    if case=="one_leg": legs.clear()
    if case=="clock": rows[-1]["time"]+=1
    if case=="duplicate_transfer": rows.append(posting("TRANSFER","20",5))
    if case=="symbol": fills[0]["symbol"]="OTHERUSDT"
    if case=="duplicate_leg": legs.append(legs[0])
    if case=="rebate": rows.append(posting("COMMISSION_REBATE","1",6))
    if case=="nonfinite": fills[0]["commission"]="NaN"
    if case=="side": fills[0]["buyer"]=True
    if case=="position": b["contracts"][0]["positionAmt"]="4"
    if case=="clock_skew": rows[0]["time"]=AT-1000
    if case=="fractional_id": rows[0]["tranId"]=True
    with pytest.raises(ValueError):
        reconcile(a,b,rows,fills,legs)


def test_open_holding_rolls_pnl_and_funding_once_without_trades():
    left,right=snapshot(AT-1,"10","-1","-2"),snapshot(AT+1,"10.1","0.2","-2")
    e=posting("FUNDING_FEE","0.1",9)
    out=reconcile(left,right,[e],[],[])
    assert D(out["native_gain"])==D("1.30") and not out["fills"]
    assert D(out["settled"]["REALIZED_PNL"])==0


def test_historical_unsigned_detail_never_invents_units():
    a,b,rows,fills,legs=bridge()
    a.pop("contracts")
    b.pop("contracts")
    assert reconcile(a,b,rows,fills,legs)["position_coverage"]=="HISTORICAL_AGGREGATE_ONLY"


def owner(uid="12345"):
    return SimpleNamespace(portfolio_id=7, source="BINANCE_SPOT", account_ref="own",
                           owner_digest=owner_digest(7,"BINANCE_SPOT",uid,"own"))


@pytest.fixture
def feed():
    config = Configuration("12345","syntheticapi012345678","syntheticsecret012345678")
    pages={UM_INCOME:bridge()[2], UM_TRADES:[execution()]}
    calls=[]
    def send(path, query, headers):
        params=dict(parse_qsl(query))
        if path=="/api/v3/time":
            return 200,{},json.dumps(dict(serverTime=int(datetime.now(timezone.utc).timestamp()*1000))).encode()
        assert "signature" in params and headers["X-MBX-APIKEY"]==config.api_key
        calls.append(path)
        response=pages.get(path,dict(uid=config.account_id,accountType="SPOT",permissions=["SPOT"],balances=[]))
        return 200,{},json.dumps(response).encode()
    c=BinanceReadonlyClient(config,transport=send,attempts=1)
    c.get("/api/v3/account",{"omitZeroBalances":"false"})
    return c, pages, calls


END=datetime.fromtimestamp(AT/1000,timezone.utc).date()+timedelta(days=1)


def test_history_exact_owner_native_pages_and_replay(tmp_path,feed):
    client,pages,calls=feed
    doc=archive.collect(client,owner(),END)
    assert calls==[archive.IDENTITY,archive.IDENTITY,UM_INCOME,UM_TRADES]
    assert archive.publish(tmp_path,owner(),"12345",END,doc)
    assert not archive.publish(tmp_path,owner(),"12345",END,doc)
    path,=tmp_path.iterdir()
    assert path.stat().st_mode & 0o777 == 0o600
    assert not any(tag in path.read_text() for tag in ("syntheticsecret","syntheticapi","signature="))
    assert archive.load(tmp_path,owner(),"12345",END)[:2]==(pages[UM_INCOME],pages[UM_TRADES])
    path.write_bytes(path.read_bytes().replace(b"schema",b"skhema"))
    with pytest.raises(ValueError):
        archive.load(tmp_path,owner(),"12345",END)


@pytest.mark.parametrize("scenario", ["owner","page","clock","trade","extra","hash","query","seal"])
def test_no_lossy_or_cross_account_pages(feed,scenario):
    c,p,_=feed
    packet=archive.collect(c,owner(),END)
    if scenario=="page":p[UM_INCOME]*=250
    if scenario=="trade":p[UM_TRADES]*=1000
    if scenario in ("page","trade"):
        with pytest.raises(ValueError):
            archive.collect(c,owner(),END)
        return
    if scenario=="clock": packet["pages"][-1]["observed_at"]="2020-01-01T00:00:00Z"
    if scenario=="extra": packet["pages"].append(packet["pages"][-1])
    if scenario=="hash": packet["pages"][-1]["sha256"]="a"*64
    if scenario=="query": packet["pages"][-1]["params"]["symbol"]="XUSDT"
    if scenario=="seal":packet["owner"]="0"*64
    with pytest.raises(ValueError):
        archive.verify(packet,owner(),"other" if scenario=="owner" else "12345",END)


@pytest.mark.parametrize('bad',[{},{"startTime":True},{"limit":999},{"orderId":1},
    {"incomeType":"COMMISSION"},{"symbol":"BTCUSDT&side=SELL"},{"endTime":AT+8*86400000}])
def test_um_get_guard(feed,bad):
    c,_,calls=feed
    params=dict(startTime=AT,endTime=AT+1,limit=1000,symbol=ASSET)
    with pytest.raises(ValueError):
        c.get(UM_TRADES,dict(params,**bad)if bad else {})
    c.owner_verified=False
    with pytest.raises(ValueError):
        c.get(UM_INCOME,{k:v for k,v in params.items()if k!="symbol"})
    assert calls==[archive.IDENTITY]


def test_natural_close_retries_only_missing_evidence(monkeypatch, tmp_path, feed):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from backend.services.portfolio_history import wallet_close as close, weekly_returns
    import backend.services.action.ownership as scope
    import pocs.poc02_wealth_mcp.reader as reader
    import services.broker_sync.binance.client as api

    client, pages, calls = feed
    day = datetime.now(close.BJT).date()
    # The observation is active. Spot already has a complete independent page.
    native, book = client.config.account_id, owner()
    engine = create_engine("sqlite://")
    with engine.connect() as db:
        db.exec_driver_sql("""CREATE TABLE position_snapshot_runs (
            broker TEXT, account_id TEXT, portfolio_id INT, status TEXT, sync_source TEXT,
            finished_at DATETIME, context_json TEXT)""")
        with Session(db) as session:
            assert not archive.needed(session, tmp_path, (native, book), day)
            db.exec_driver_sql("INSERT INTO position_snapshot_runs VALUES ('binance',?,7,'success','api',?,?)",
                (native, archive.boundary(day).astimezone(timezone.utc).replace(tzinfo=None)-timedelta(hours=1),
                 json.dumps({"um_observation": {}})))
            assert archive.needed(session, tmp_path, (native, book), day)
        monkeypatch.setattr(reader, "readonly_snapshot", lambda *_: nullcontext(db))
        monkeypatch.setattr(close, "enabled", lambda *_: True)
        monkeypatch.setenv("WEALTHPILOT_ENABLED_SYNC_BROKERS", "binance")
        monkeypatch.setattr(scope, "portfolio_scope", lambda *_: 7)
        monkeypatch.setattr(weekly_returns, "bound_books", lambda *_: {"BINANCE_SPOT": (native, book)})
        monkeypatch.setattr(api, "configuration", lambda: client.config)
        monkeypatch.setattr(api, "BinanceReadonlyClient", lambda *a, **kw: client)
        monkeypatch.setattr(close, "read_wallet_window", lambda *_: {"covered": True})
        writer = Mock()
        monkeypatch.setattr(close, "archive", writer)
        saved = pages[UM_INCOME]
        stamp = int(archive.boundary(day).timestamp()*1000)-1000
        pages[UM_INCOME] = [dict(saved[0], time=stamp)] * 1000
        with pytest.raises(ValueError):
            close.close_wallet(None, None, tmp_path, 7, day)
        assert not list(tmp_path.iterdir())
        pages[UM_INCOME] = [dict(r, time=stamp) for r in saved]
        pages[UM_TRADES] = [dict(execution(), time=stamp)]
        assert close.close_wallet(None, None, tmp_path, 7, day) == "CLOSED"
        before = calls.copy()
        assert close.close_wallet(None, None, tmp_path, 7, day) == "ALREADY_COVERED"
        assert before == calls and calls.count(UM_INCOME) == 2 and calls.count(UM_TRADES) == 1
        writer.assert_not_called()
        assert archive.load(tmp_path, book, native, day)[:2] == (pages[UM_INCOME],pages[UM_TRADES])


def test_second_open_day_rolls_two_sides_of_same_symbol_without_notional():
    a = snapshot(AT-5, "100", "0", "0")
    b = snapshot(AT+5, "99.8", "2", "0")
    b.update(positions_open=True, contracts=[
        dict(symbol=ASSET, positionSide=mode, positionAmt=qty, unrealizedProfit="1")
        for mode, qty in (("LONG", "2"), ("SHORT", "-2"))])
    fills = [dict(execution(), id=k, positionSide=mode, side=side, buyer=side=="BUY", realizedPnl="0")
             for k, mode, side in ((8,"LONG","BUY"), (9,"SHORT","SELL"))]
    fees = [dict(posting("COMMISSION", "-0.10", k), tradeId=str(k)) for k in (8,9)]
    today = reconcile(a, b, fees, fills, [])
    assert today["closing_contract_count"] == 2 and D(today["native_gain"]) == D("1.8")
    c = deepcopy(b)
    c["observed_at"] = snapshot(AT+1000,"0","0","0")["observed_at"]
    tomorrow = reconcile(b, c, fees, fills, [])
    assert tomorrow["fills"] == 0 and not D(tomorrow["native_gain"])
    c["contracts"][1]["positionAmt"] = "-3"
    with pytest.raises(ValueError):
        reconcile(b, c, fees, fills, [])
