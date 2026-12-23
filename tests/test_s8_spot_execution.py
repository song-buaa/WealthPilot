from dataclasses import replace
from decimal import Decimal as D
import sqlite3

import pytest

from research_backtest.spot_execution import (
    FrozenSignal, Snapshot, PendingOrder, Quote, Limits, SimulationApproval,
    SimulationJournal, SimulatedSpotTransport, fingerprint, plan, OrderStatus,
)
from backend.services.execution_batch.calculator import calculate_fixed_quantity
from backend.services.action.brokers.base import OrderRequest

NOW = 1800000060000
def signal(weight="0.5", **kwargs):
    return replace(FrozenSignal("M6", "frozen-m6", "2027-01",
                                NOW-61000, NOW-60000, NOW+60000, True, weight), **kwargs)
def snapshot(**kwargs):
    return replace(Snapshot("SIM:btc", "M6", NOW-1000, "0.1", "10000",
                            "0.6", "10000", (), True, "50000", "1.0"), **kwargs)
def quote(**kwargs):
    return replace(Quote(NOW-1000, "49999.99", "50000.00", "0.01",
                         "0.00001", "0.00001", "5", True), **kwargs)
def limits(**kwargs):
    return replace(Limits("SIM:policy", True, True, False, "20000", "20000",
                           "0.0015", "51000", "49000", 5000), **kwargs)
def make_intent(sig=None, snap=None, q=None, lim=None):
    result = plan(sig or signal(), snap or snapshot(), q or quote(), lim or limits(), NOW)
    assert result["reason"] == "INTENT_ONLY", result
    return result["intent"]
def approve(intent, **kwargs):
    return replace(SimulationApproval(fingerprint(intent), intent["policy_ref"], NOW+5000, True), **kwargs)
def fill(fid, qty, price, fee):
    return {"id": fid, "qty": qty, "price": price, "fee": fee, "fee_asset": "USDT"}
def observe(transport, key, status, fills):
    t = transport.orders[key]
    t.update(status=status, fills=fills, cumulative_qty=str(sum(D(f["qty"]) for f in fills)))
    return transport.query_result(key)

def test_monthly_m6_target_and_non_decision():
    # Frozen target outputs from known M6 rule (no production strategy re-run):
    # equity 15000, paid 10000 => M3 budget 12500; M6 half 6250.
    half = make_intent(signal(str(D("6250")/D("15000"))))
    assert half["side"] == "BUY" and D(half["quantity"]) <= D(".025")
    normal = make_intent(signal(str(D("12500")/D("15000"))))
    assert normal["side"] == "BUY" and D(normal["quantity"]) > D(half["quantity"])
    off = make_intent(signal("0"))
    assert off["side"] == "SELL" and D(off["quantity"]) == D(".1")
    assert plan(signal(decision_day=False), snapshot(), quote(), limits(), NOW)["reason"] == "NO_DECISION"
    assert plan(signal(known_at=NOW+1), snapshot(), quote(), limits(), NOW)["reason"] == "SIGNAL_CLOCK_INVALID"

def test_open_order_remaining_and_no_double_cash_deduction():
    own = PendingOrder("open1", "SIM:btc", "M6", "BUY", ".02", "50000", ".0015",
                       OrderStatus.PARTIALLY_FILLED)
    other = PendingOrder("foreign", "SIM:btc", "other", "BUY", ".01", "50000", ".0015",
                         OrderStatus.BROKER_PENDING)
    x = plan(signal("1"), snapshot(pending=(own, other), account_free_usdt="8000"), quote(), limits(), NOW)
    assert x["reason"] == "WAIT_EXISTING_ORDER"
    assert D(x["projected_btc"]) == D(".12")
    assert D(x["reserved_usdt"]) == D("1001.5")
    assert D(x["available_usdt"]) == D("8000")  # not 6998.5
    assert D(x["residual_btc"]) == D(".18")
    x = plan(signal("0"), snapshot(pending=(replace(own,side="SELL"),)), quote(), limits(), NOW)
    assert x["reason"] == "WAIT_EXISTING_ORDER" and D(x["strategy_sellable"]) == D(".08")
    assert plan(signal(),snapshot(pending=(replace(own,status=OrderStatus.UNKNOWN),)),quote(),limits(),NOW)["reason"]=="ORDER_RECONCILIATION_REQUIRED"

def test_cash_minimum_and_other_holdings():
    x = make_intent(signal("1"), snapshot(account_free_usdt="601"))
    assert D(x["reserve_usdt"]) <= 601
    assert D(x["quantity"]) % D(".00001") == 0
    assert plan(signal("1"),snapshot(account_free_usdt="4"),quote(),limits(),NOW)["reason"]=="INSUFFICIENT_BALANCE_OR_MINIMUM"
    sell = make_intent(signal("0"),snapshot(allocated_btc=".05",account_free_btc=".7",total_account_btc="1"))
    assert D(sell["quantity"]) == D(".05")
    assert plan(signal("0"),snapshot(allocated_btc="0"),quote(),limits(),NOW)["reason"]=="AT_TARGET"
    assert plan(signal("0"),snapshot(account_free_btc=".000001"),quote(),limits(),NOW)["reason"]=="INSUFFICIENT_BALANCE_OR_MINIMUM"

def test_hard_guards():
    assert plan(signal("1"),snapshot(),quote(),limits(stop_new_risk=True),NOW)["reason"]=="STOP_NEW_RISK"
    assert make_intent(signal("0"),lim=limits(stop_new_risk=True))["side"]=="SELL"
    assert plan(signal("1"),snapshot(),quote(),limits(policy_qualified=False),NOW)["reason"]=="EVIDENCE_OR_RISK_UNKNOWN"
    assert plan(signal("1"),snapshot(),quote(observed_at=NOW-5001),limits(),NOW)["reason"]=="EVIDENCE_OR_RISK_UNKNOWN"
    assert plan(signal("1"),snapshot(),quote(observed_at=NOW+1),limits(),NOW)["reason"]=="EVIDENCE_OR_RISK_UNKNOWN"
    assert plan(signal("1"),snapshot(complete=False),quote(),limits(),NOW)["reason"]=="EVIDENCE_OR_RISK_UNKNOWN"
    assert plan(signal("1"),snapshot(account="live"),quote(),limits(),NOW)["reason"]=="SYNTHETIC_SCOPE_REQUIRED"
    assert plan(signal("1"),snapshot(),quote(),limits(max_buy_limit="49999"),NOW)["reason"]=="LIMIT_OUTSIDE_AUTHORIZED_RANGE"
    intent=make_intent(signal("1"),lim=limits(max_exposure_usdt="5100"))
    assert (D(".1")+D(intent["quantity"]))*D("50000")<=D("5100")
    # Existing stock helper/request unchanged.
    assert calculate_fixed_quantity(D("1000"),D("123"))==(8,D("984"))
    assert OrderRequest.__annotations__["quantity"] == "int"

def test_approval_and_no_production_transport(tmp_path):
    j=SimulationJournal(tmp_path/"sim.sqlite");t=SimulatedSpotTransport();i=make_intent()
    with pytest.raises(ValueError,match="SIMULATION_APPROVAL_REQUIRED"):
        j.dispatch(i,approve(i,simulation_only=False),NOW,t)
    with pytest.raises(ValueError,match="SIMULATION_APPROVAL_REQUIRED"):
        j.dispatch(i,approve(i,intent_hash="other"),NOW,t)
    with pytest.raises(ValueError,match="SIMULATION_APPROVAL_REQUIRED"):
        j.dispatch(i,approve(i),NOW+10000,t)
    with pytest.raises(TypeError,match="SYNTHETIC_TRANSPORT_ONLY"):
        j.dispatch(i,approve(i),NOW,object())
    assert t.submit_calls==0 and j.order(i["client_id"]) is None
    j.close()

def test_partial_fill_fees_and_restart(tmp_path):
    p=tmp_path/"sim.sqlite";j=SimulationJournal(p);t=SimulatedSpotTransport();i=make_intent(signal("1"))
    key=i["client_id"];total=D(i["quantity"]);assert total>D(".01")
    assert j.dispatch(i,approve(i),NOW,t)["status"]==OrderStatus.BROKER_PENDING
    f1=fill("t1",".01","50000",".75")
    rec=j.observe(key,observe(t,key,OrderStatus.PARTIALLY_FILLED,[f1]))
    assert D(rec["cumulative_qty"])==D(".01") and D(rec["fees_usdt"])==D(".75")
    assert D(rec["usdt_delta"])==-D("500.75")
    assert D(rec["reserved_usdt"])==(total-D(".01"))*D("50000")*D("1.0015")
    before=j.db.execute("select count(*) from audit").fetchone()[0]
    assert j.observe(key,observe(t,key,OrderStatus.PARTIALLY_FILLED,[f1]))==rec
    assert j.db.execute("select count(*) from audit").fetchone()[0]==before
    j.close();j=SimulationJournal(p)
    assert j.dispatch(i,approve(i),NOW,t)==rec and t.submit_calls==1
    # Confirm cancellation preserves already filled quantities/fees.
    rec=j.observe(key,observe(t,key,OrderStatus.CANCELLED,[f1]))
    assert D(rec["reserved_usdt"])==0 and D(rec["btc_delta"])==D(".01")
    altered=make_intent(signal("1",opportunity="next"))
    with pytest.raises(ValueError,match="ACCOUNT_RECONCILIATION_REQUIRED"):
        j.dispatch(altered,approve(altered),NOW,t)
    assert not j.verify_balances(key,"9500",".11")
    assert j.verify_balances(key,"9499.25",".11")
    j.close()

def test_timeout_accepted_query_not_resend(tmp_path):
    p=tmp_path/"sim.sqlite";j=SimulationJournal(p);t=SimulatedSpotTransport();i=make_intent();t.timeout_after_accept=True
    key=i["client_id"]
    assert j.dispatch(i,approve(i),NOW,t)["status"]==OrderStatus.UNKNOWN
    j.close();j=SimulationJournal(p)
    assert j.dispatch(i,approve(i),NOW,t)["status"]==OrderStatus.UNKNOWN
    assert t.submit_calls==1 and t.query_calls==0
    assert j.reconcile(key,t)["status"]==OrderStatus.BROKER_PENDING
    assert t.submit_calls==1 and t.query_calls==1
    j.close()

def test_absent_query_unknown_and_no_blind_replacement(tmp_path):
    j=SimulationJournal(tmp_path/"sim.sqlite");t=SimulatedSpotTransport();i=make_intent()
    t.timeout_after_accept=True;key=i["client_id"];j.dispatch(i,approve(i),NOW,t);t.orders.clear()
    assert j.reconcile(key,t)["status"]==OrderStatus.UNKNOWN
    x=make_intent(signal(opportunity="another"))
    with pytest.raises(ValueError,match="ACCOUNT_RECONCILIATION_REQUIRED"):j.dispatch(x,approve(x),NOW,t)
    assert t.submit_calls==1
    j.close()

def test_reject_conflicting_trade_and_recover(tmp_path):
    j=SimulationJournal(tmp_path/"sim.sqlite");t=SimulatedSpotTransport();i=make_intent();key=i["client_id"]
    j.dispatch(i,approve(i),NOW,t)
    f=fill("t1",".01","50000",".50")
    r=j.observe(key,observe(t,key,OrderStatus.PARTIALLY_FILLED,[f]))
    other=dict(f,fee=".60")
    bad=j.observe(key,observe(t,key,OrderStatus.PARTIALLY_FILLED,[other]))
    assert bad["fault"] and bad["usdt_delta"]==r["usdt_delta"]
    good=j.observe(key,observe(t,key,OrderStatus.PARTIALLY_FILLED,[f]))
    assert "fault" not in good and good["usdt_delta"]==r["usdt_delta"]
    # Fee asset not modeled -> blocked; cannot pretend a complete reconciliation.
    bad=j.observe(key,observe(t,key,OrderStatus.PARTIALLY_FILLED,[dict(f,fee_asset="BNB")]))
    assert bad["fault"]
    j.close()

def test_exact_sell_fill_then_balance_reconciliation(tmp_path):
    j=SimulationJournal(tmp_path/"sim.sqlite");t=SimulatedSpotTransport();i=make_intent(signal("0"));key=i["client_id"]
    j.dispatch(i,approve(i),NOW,t)
    f=fill("sell",".1","50000","7.5")
    result=j.observe(key,observe(t,key,OrderStatus.FILLED,[f]))
    assert D(result["btc_delta"])==D("-.1") and D(result["usdt_delta"])==D("4992.5")
    assert j.verify_balances(key,"14992.5","0")
    j.close()

def test_existing_non_sim_db_rejected(tmp_path):
    p=tmp_path/"other.sqlite";db=sqlite3.connect(p);db.execute("create table unrelated(id integer)");db.commit();db.close()
    before=p.read_bytes()
    with pytest.raises(ValueError,match="NOT_ISOLATED_SIMULATION_DB"):SimulationJournal(p)
    assert p.read_bytes()==before

def test_claim_interruption_no_resend(tmp_path):
    p=tmp_path/"sim.sqlite";j=SimulationJournal(p);t=SimulatedSpotTransport();i=make_intent()
    assert j._claim(i,approve(i),NOW)
    j.close();j=SimulationJournal(p)
    assert j.dispatch(i,approve(i),NOW,t)["status"]==OrderStatus.UNKNOWN
    assert j.reconcile(i["client_id"],t)["status"]==OrderStatus.UNKNOWN
    assert t.submit_calls==0 and t.query_calls==1
    j.close()

def test_query_timeout_preserves_reserve_and_halts(tmp_path):
    j=SimulationJournal(tmp_path/"sim.sqlite");t=SimulatedSpotTransport();i=make_intent()
    first=j.dispatch(i,approve(i),NOW,t)
    t.timeout_query=True
    after=j.reconcile(i["client_id"],t)
    assert after["status"]==OrderStatus.UNKNOWN
    assert after["reserved_usdt"]==first["reserved_usdt"]
    assert t.submit_calls==1
    x=make_intent(signal(opportunity="next"))
    with pytest.raises(ValueError,match="ACCOUNT_RECONCILIATION_REQUIRED"):
        j.dispatch(x,approve(x),NOW,t)
    t.timeout_query=False
    assert j.reconcile(i["client_id"],t)["status"]==OrderStatus.BROKER_PENDING
    j.close()

def test_stop_new_risk_existing_buy_requires_review():
    o=PendingOrder("waiting","SIM:btc","M6","BUY",".01","50000",".0015",OrderStatus.BROKER_PENDING)
    x=plan(signal("1"),snapshot(pending=(o,)),quote(),limits(stop_new_risk=True),NOW)
    assert x["reason"]=="STOP_NEW_RISK_REVIEW_PENDING_BUY" and x["intent"] is None

def test_existing_readonly_transport_does_not_allow_order_route():
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient,Configuration
    from unittest.mock import Mock
    t=Mock()
    client=BinanceReadonlyClient(Configuration("7","dummy_key","dummy_secret"),transport=t)
    with pytest.raises(ValueError,match="BINANCE_READONLY_ENDPOINT_REQUIRED"):
        client.get("/api/v3/order",{"symbol":"BTCUSDT"})
    t.assert_not_called()

def test_exact_fill_grid_and_no_dispatch_before_intent_clock(tmp_path):
    j=SimulationJournal(tmp_path/"sim.sqlite");t=SimulatedSpotTransport();i=make_intent()
    with pytest.raises(ValueError,match="SIMULATION_APPROVAL_REQUIRED"):
        j.dispatch(i,approve(i),NOW-1,t)
    assert t.submit_calls==0
    j.dispatch(i,approve(i),NOW,t)
    bad=j.observe(i["client_id"],observe(t,i["client_id"],OrderStatus.PARTIALLY_FILLED,
                  [fill("odd",".010000001","50000",".5")]))
    assert bad["fault"] and D(bad["cumulative_qty"])==0
    j.close()

def test_original_risk_engine_warning_is_not_execution_authority(monkeypatch):
    import sys
    from types import SimpleNamespace
    from backend.services.action.risk_engine import check_order_risk, validate_confirmation
    # Only synthetic facts; do not load the actual policy runtime or portfolio.
    monkeypatch.setitem(sys.modules,"backend.services.investment_policy.runtime",
                        SimpleNamespace(current=lambda:SimpleNamespace(mode="LEGACY"), diagnose=lambda **_:{}))
    risk=check_order_risk("BTCUSDT","BUY",D(".1"),D("50000"),D("50000"),D("0"),
                          fx_rate_to_cny=D("1"))
    assert risk.requires_confirmation and not validate_confirmation(risk,"")
    assert plan(signal("1"),snapshot(),quote(),limits(risk_qualified=False),NOW)["reason"]=="EVIDENCE_OR_RISK_UNKNOWN"
