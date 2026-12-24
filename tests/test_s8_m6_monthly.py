from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from backend.services.action.m6_monthly import (
    CapitalMovement, ExistingOrder, current_target, legacy_release_plan,
    monthly_signal, net_principal, target_weight,
)
from backend.services.action.spot_sizing import Snapshot

BASE = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()*1000)
WINDOW = BASE + 3_600_000
MONTHS = [(f"2026-{m:02d}-{day}", str(close)) for m,day,close in [
    (3,31,50),(4,30,50),(5,31,50),(6,30,50),(7,31,50),
    (8,31,50),(9,30,50),(10,31,50),(11,30,100),(12,31,90),
]]


def signal(rows=MONTHS):
    return monthly_signal(date(2027, 1, 1), rows, known_at=BASE+60_000)


def test_frozen_month_signal_negative_month_halves_current_g_not_prior_target():
    s = signal()
    assert s.long and s.close == 90 and s.ma10 == 59 and s.monthly_return == Decimal("-.1")
    assert target_weight(s, equity="200", net_external_principal="100") == Decimal(".375")
    assert target_weight(s, equity="80", net_external_principal="100") == Decimal(".5")
    positive = signal(MONTHS[:-1]+[("2026-12-31","110")])
    assert target_weight(positive, equity="200", net_external_principal="100") == Decimal(".75")
    flat = signal(MONTHS[:-1]+[("2026-12-31","100")])
    assert target_weight(flat, equity="200", net_external_principal="100") == Decimal(".75")
    equal = signal([(stamp,"50") for stamp,_ in MONTHS])
    assert not equal.long and target_weight(equal,equity="100",net_external_principal="100") == 0


def test_month_clock_exact_and_missing_month_refused():
    with pytest.raises(ValueError, match="NOT_AVAILABLE"):
        monthly_signal(date(2027,1,1),MONTHS,known_at=BASE+60_001)
    with pytest.raises(ValueError, match="INCOMPLETE"):
        signal(MONTHS[1:])
    with pytest.raises(ValueError, match="NOT_CONTIGUOUS"):
        signal(MONTHS[:-1]+[("2026-12-30","90")])


def test_actual_equity_target_no_midmonth_or_zero_funds():
    snap=Snapshot("fixture","M6",WINDOW,"0","100","4","100",(),True,"50","4")
    out=current_target(signal(),snap,net_external_principal="100",now=WINDOW)
    assert out["signal"].target_weight=="0.5"
    assert current_target(signal(),snap,net_external_principal="100",now=WINDOW-1)["signal"] is None
    assert current_target(signal(),snap,net_external_principal="100",now=WINDOW+300_000)["signal"] is None
    assert current_target(signal(),replace(snap,cash_total="0"),net_external_principal="0",now=WINDOW)["reason"]=="NO_SETTLED_STRATEGY_CAPITAL"
    # Non-strategy BTC is account inventory, not strategy equity or sellable.
    assert current_target(signal(),replace(snap,total_account_btc="100"),net_external_principal="100",now=WINDOW)["signal"]==out["signal"]


def test_dynamic_principal_replay_only_external_flows_confirmed_once():
    opening=CapitalMovement("a","OPENING_ALLOCATION","500",BASE,True)
    deposit=CapitalMovement("b","EXTERNAL_DEPOSIT","100",WINDOW,True)
    events=[opening, deposit, deposit,
        CapitalMovement("c","SALE_PROCEEDS","80",WINDOW,True),
        CapitalMovement("d","ORDER_RELEASE","50",WINDOW,True),
        CapitalMovement("e","PROFIT","25",WINDOW,True),
        CapitalMovement("f","EXTERNAL_DEPOSIT","1000",WINDOW+1,True),
        CapitalMovement("g","EXTERNAL_DEPOSIT","300",WINDOW,False),
        CapitalMovement("h","EXTERNAL_WITHDRAWAL","10",WINDOW,True)]
    assert net_principal(events,as_of=WINDOW)==Decimal("590")
    assert net_principal(events,as_of=WINDOW+1)==Decimal("1590")
    with pytest.raises(ValueError,match="CONFLICT"):
        net_principal(events+[replace(deposit,amount="99")],as_of=WINDOW)


def test_legacy_order_release_only_after_buy_signal_and_full_preflight():
    manual=ExistingOrder("one","account","BUY","USDT","100","LEGACY_MANUAL",False,False,True)
    unrelated=replace(manual,ref="two",owner="OTHER")
    protection=replace(manual,ref="three",protection=True)
    sell=replace(manual,ref="four",side="SELL")
    terminal=replace(manual,ref="five",terminal=True)
    rows=(manual,unrelated,protection,sell,terminal)
    def run(s=signal(),now=WINDOW,qualified=True,orders=rows,target="0.003",current="0.001"):
        return legacy_release_plan(s,now=now,account="account",current_btc=current,
                    projected_target_btc=target,orders=orders,preflight_qualified=qualified)
    assert run()=={"reason":"RECONCILE_THEN_REPLAN","cancel_refs":["one"]}
    assert run(s=replace(signal(),long=False))["cancel_refs"]==[]
    assert run(now=WINDOW+300000)["cancel_refs"]==[]
    assert run(qualified=False)["cancel_refs"]==[]
    assert run(target="0.001")["cancel_refs"]==[]
    assert run(orders=rows+(replace(manual,ref="six",owner="UNKNOWN"),))["cancel_refs"]==[]
    assert run(orders=rows+(replace(manual,ref="six",owner="M6"),))["cancel_refs"]==[]
    assert run(orders=rows+(replace(manual,ref="six",account="other"),))["cancel_refs"]==[]


def test_release_requires_actual_terminal_fills_fees_unlock_and_fresh_balance():
    from backend.services.action.m6_monthly import ReleaseReceipt, released_orders_qualified
    snap=Snapshot("account","M6",WINDOW+2000,"0","20","4","20",(),True,"50","4")
    receipt=ReleaseReceipt("one","account","CANCELED",True,True,True,WINDOW+1000)
    def run(receipts=(receipt,),snapshot=snap):
        return released_orders_qualified(["one"],receipts,account="account",snapshot=snapshot,
                                         now=WINDOW+2500,max_age_ms=5000)
    assert run()
    assert run((replace(receipt,terminal_status="FILLED"),))
    assert not run((replace(receipt,terminal_status="PARTIALLY_FILLED"),))
    assert not run((replace(receipt,fill_coverage_complete=False),))
    assert not run((replace(receipt,fees_reconciled=False),))
    assert not run((replace(receipt,unlocked_confirmed=False),))
    assert not run(snapshot=replace(snap,observed_at=WINDOW))
    assert not run((receipt,receipt))
