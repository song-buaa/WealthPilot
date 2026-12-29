from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as N

from backend.services.portfolio_history.daily_state import SOURCES
from backend.services.portfolio_history.decision_attribution import aligned_attribution
from backend.services.portfolio_history.decision_flow_plan import conditional_portfolio
from backend.services.portfolio_history.period_performance_contracts import Period, PeriodEvent
from backend.services.portfolio_history.weekly_assets import AssetMark, ComponentMark
from backend.services.portfolio_history.weekly_returns import Row, returns, dietz_details


def test_receipt_requires_bound_bank_leg_and_unique_midpoint(monkeypatch):
    from backend.services.portfolio_history import tiger_hsbc
    from backend.services.portfolio_history.decision_flow_plan import verified_route_pairs

    day = date(2026, 6, 3)
    period = Period(start=day, end=date(2026, 6, 4))
    accounts = [N(source=s, accounts=[N(account_ref=s)]) for s in SOURCES]
    state = N(payload=N(sources=accounts, transit=()))
    bank = PeriodEvent(event_ref="bank", source_ref="original", account_ref="HSBC_ONE",
                       source_type="HSBC_ONE", business_date=day, currency="HKD",
                       native_amount=D(-100), cny_amount=D(-85), kind="CASH_TRANSFER",
                       transfer_ref="route", quality="FACT", transfer_scope="UNKNOWN")
    raw = N(sources=accounts, opening_boundary=state, closing_boundary=state, events=(bank,))
    notice = dict(event=dict(transfer_ref="route", native_amount="-100", business_date=str(day),
                             direction="OUT", observed_at="2026-06-03T09:00:00+08:00"),
                  counterparty="INTERACTIVE BROKERS LLC", archive_sha256="mail")
    monkeypatch.setattr(tiger_hsbc, "_notices", lambda *_: [notice])
    receipt = dict(event_ref="receipt", bank_event_ref="bank", bank_source_ref="original",
                   counterparty_route="HSBC_ONE", business_date=str(day), currency="HKD",
                   amount="100", amount_cny="85", evidence_refs=["receipt-proof"])
    flows = {"HSBC_ONE": ((day, D(-85)),), "IBKR": ((day, D(85)),)}
    rows = [Row(s, D(200), D(201) + sum(v for _, v in flows.get(s, ())),
                flows.get(s, ()), "observed", ("proof",),
                midpoint_flow_indices=(0,) if s == "IBKR" else ()) for s in SOURCES]

    def evaluate(*entries):
        activity = {"IBKR": {"principal": entries}}
        pairs, routes = verified_route_pairs(None, None, {"TIGER": (None, None)}, period, raw, activity)
        return conditional_portfolio(period, rows, raw, lambda *_: D(".85"), activity, {},
                                     pairs, registered_routes=routes)

    result = evaluate(receipt)
    assert D(result["performance"]["net_external_flow"]["value"]) == 0
    assert D(result["performance"]["net_investment_gain"]["value"]) == 6
    pair, = result["matched_internal_transfers"]
    assert pair["qualification"].endswith("DATE_ONLY")
    assert not result["external_flow_evidence"]
    assert evaluate(receipt, receipt) is None
    for conflict in (dict(bank_source_ref="other"), dict(currency="USD"), dict(amount="99"),
                     dict(business_date="2026-06-02"), dict(evidence_refs=[])):
        assert evaluate({**receipt, **conflict}) is None


def test_multi_day_native_pair_with_different_account_fx_and_weighted_external_flows():
    p=Period(start=date(2026,1,1),end=date(2026,1,5))
    accounts=[N(source=s,accounts=[N(account_ref=s)]) for s in SOURCES]
    state=N(payload=N(sources=accounts,transit=()))
    def flow(ref,source,day,native,cny,scope=None):
        return PeriodEvent(event_ref=ref,account_ref=source,source_type=source,kind="CASH_TRANSFER",
            business_date=day,currency="HKD",native_amount=D(native),cny_amount=D(cny),
            quality="FACT",transfer_scope=scope)
    day=p.start
    bank=flow("out","HSBC_ONE",day,-100,-85)
    broker=flow("in","IBKR",day,100,"85.08")
    dep=flow("dep","GUOJIN",date(2026,1,3),20,20,"EXTERNAL")
    raw=N(sources=accounts,opening_boundary=state,closing_boundary=state,events=(bank,broker,dep))
    flows={"HSBC_ONE":((day,D(-85)),),"IBKR":((day,D("85.05")),),
           "GUOJIN":((date(2026,1,3),D(20)),)}
    rows=[Row(s,D(100),D(101)+sum(v for _,v in flows.get(s,())),flows.get(s,()),
              "reference",("proof",),("NEW_YORK_DAILY_NAV_PROXY",) if s=="IBKR" else ()) for s in SOURCES]
    pairs=[("out","in",("mail","flex"))]
    result=conditional_portfolio(p,rows,raw,lambda *_:D(1),{}, {},pairs)
    assert D(result["performance"]["net_external_flow"]["value"])==20
    assert D(result["performance"]["net_investment_gain"]["value"])==D("6.05")
    assert result["dietz"]["denominator_cny"]=="610"
    assert D(result["performance"]["modified_dietz"]["value"])==D("6.05")/610
    assert D(result["difference_vs_account_gain_sum"])==D(".05")
    assert conditional_portfolio(p,rows,raw,lambda *_:D(1),{}, {},()) is None
    assert conditional_portfolio(p,rows,raw,lambda *_:D(1),{}, {},pairs+pairs) is None
    assert conditional_portfolio(p,rows,raw,lambda *_:D(1),{}, {},pairs,registered_routes={"missing"}) is None
    # Even a single unmatched bank payment cannot become known portfolio principal.
    raw.events=(bank.model_copy(update={"transfer_scope": "UNKNOWN"}),dep)
    one_leg=[Row("IBKR",D(100),D(101),(),"cash",("a",)) if r.source=="IBKR" else r for r in rows]
    why=[]
    assert conditional_portfolio(p,one_leg,raw,lambda *_:D(1),{}, {},(),diagnostics=why) is None
    assert why==["UNVERIFIED_HSBC_COUNTERLEG"]
    raw.events=(bank,broker,dep)
    raw.closing_boundary=N(payload=N(sources=accounts,transit=("unvalued",)))
    assert conditional_portfolio(p,rows,raw,lambda *_:D(1),{}, {},pairs) is None


def test_midpoint_dietz_and_unusable_denominator_preserve_gain():
    p=Period(start=date(2026,1,1),end=date(2026,1,5))
    r=Row("A",D(100),D(105),((p.start,D(-200)),),"test",midpoint_flow_indices=(0,))
    assert D(dietz_details([r],p)["denominator_cny"])==0
    assert returns([r],p).net_investment_gain.value==205
    assert returns([r],p).modified_dietz.value is None


def mark(amount,qty,price,rate,category="EQUITY",refs=("one",),cash=None):
    q,p,r=map(D,(qty,price,rate))
    return AssetMark(D(amount),"same inventory",{},evidence_refs=refs,
        native_balances=cash,fx_rates={"USD":r},instruments={"ABC:US":ComponentMark("USD",q,p,q*p,r,category,"identity")})


def test_same_endpoint_components_price_fx_and_nav_residual():
    a=mark(100,2,10,5,refs=("a",))
    b=mark(135,2,11,6,refs=("b",))
    row=Row("TIGER",D(100),D(135),(),"test",("a","b"))
    d=aligned_attribution(row,a,b,[])
    assert D(d["instruments"][0]["gross_price_contribution"])==12
    assert D(d["instruments"][0]["fx_contribution"])==20
    assert D(d["unexplained_difference"])==3
    assert D(d["covered_contribution"])+D(d["unexplained_difference"])==35
    assert aligned_attribution(row,a,mark(135,2,11,6,refs=("other",)),[])["quality"]=="UNKNOWN"
    assert aligned_attribution(row,a,mark(135,2,11,6,"GOLD",refs=("b",)),[])["instruments"]==[]


def test_execution_bridge_is_not_stock_profit_when_quantity_unexplained():
    day=date(2026,1,2)
    a=mark(100,2,10,5,refs=("a",))
    b=mark(198,3,11,6,refs=("b",))
    row=Row("GUOJIN",D(100),D(198),(),"test",("a","b"))
    missing=aligned_attribution(row,a,b,[])
    assert missing["instruments"]==[] and missing["uncovered_instruments"]==["ABC:US"]
    trade=PeriodEvent(event_ref="buy",account_ref="a",kind="EXECUTION",quality="FACT",
        business_date=day,instrument_ref="ABC:US",quantity_delta=D(1),currency="USD",
        native_amount=D(-10),cny_amount=D(-55),direction="BUY")
    d=aligned_attribution(row,a,b,[trade])
    assert D(d["instruments"][0]["covered_contribution"])==43
    assert d["instruments"][0]["quantity_change"]=="1"


def test_authoritative_cross_currency_requires_explicit_fx_and_reciprocal_identity():
    p=Period(start=date(2026,1,1),end=date(2026,1,5))
    sources=[N(source=s,accounts=[N(account_ref=s)]) for s in SOURCES]
    state=N(payload=N(sources=sources,transit=()))
    a=PeriodEvent(event_ref="a",account_ref="IBKR",source_type="IBKR",kind="CASH_TRANSFER",
        business_date=p.start,currency="USD",native_amount=D(-10),cny_amount=D(-70),
        fx_ref="quote-usd",quality="FACT",transfer_scope="INTERNAL",transfer_ref="pair",matched_transfer_leg_ref="b")
    b=PeriodEvent(event_ref="b",account_ref="GUOJIN",source_type="GUOJIN",kind="CASH_TRANSFER",
        business_date=date(2026,1,2),currency="CNY",native_amount=D(70),cny_amount=D(70),
        quality="FACT",transfer_scope="INTERNAL",transfer_ref="pair",matched_transfer_leg_ref="a")
    raw=N(sources=sources,opening_boundary=state,closing_boundary=state,events=(a,b))
    flows={"IBKR":((p.start,D(-70)),),"GUOJIN":((b.business_date,D(70)),)}
    rows=[Row(s,D(100),D(101)+sum(v for _,v in flows.get(s,())),flows.get(s,()),"bound",("proof",)) for s in SOURCES]
    result=conditional_portfolio(p,rows,raw,lambda *_:D(1),{}, {})
    assert result["matched_internal_transfers"][0]["currencies"]==["USD","CNY"]
    assert D(result["performance"]["net_external_flow"]["value"])==0
    raw.events=(a.model_copy(update={"fx_ref":None}),b)
    assert conditional_portfolio(p,rows,raw,lambda *_:D(1),{}, {}) is None


def test_bound_sale_receipts_match_each_booking_once_and_only_bridge_observed_inventory():
    a=mark(100,2,10,5,refs=("a",))
    b=mark(140,1,11,6,refs=("b",))
    row=Row("TIGER",D(100),D(140),(),"test",("a","b"))
    day=date(2026,1,5)
    ledger=dict(entries=[dict(kind="SALE_CREDIT", amount=str(v), currency="USD", symbol="ABC",
        source_business_date=day.isoformat(),event_ref=str(v)) for v in (4,8)],unresolved=[])
    fills=[(dict(instrument_ref="ABC:US",event_ref=str(v),currency="USD",direction="SELL",
            quantity=qty,business_date=day.isoformat(),source_ref="receipt"),dict(quote_quantity=str(v)))
           for v,qty in [(4,"0.25"),(8,"0.75")]]
    def project():
        return aligned_attribution(row,a,b,[],cash_activity=ledger,bound_fills=fills)
    result=project()
    assert result["instruments"][0]["proof"]=="BROKER_SALES_AT_CLOSING_FX"
    assert D(result["instruments"][0]["gross_price_contribution"])==18
    assert result["evidence_refs"].count("receipt")==1
    assert D(result["unexplained_difference"])==2
    ledger["entries"][0]["amount"]="5"
    assert project()["instruments"]==[]
    ledger["entries"][0]["amount"]="4"
    assert aligned_attribution(row,a,a,[],cash_activity=ledger,bound_fills=fills)["quality"]=="UNKNOWN"
    fills.append(fills[0])
    assert project()["instruments"]==[]


def test_unsigned_flex_receipt_requires_bound_opaque_sale_credit():
    a=mark(100,2,10,5,refs=("a",))
    b=mark(140,1,11,6,refs=("b",))
    row=Row("IBKR",D(100),D(140),(),"test",("a","b"))
    trade=PeriodEvent(event_ref="sell",source_event_id="key",account_ref="a",kind="EXECUTION",
        direction="SELL",quality="FACT",business_date=date(2026,1,5),instrument_ref="ABC:US",
        quantity=D(1),currency="USD",native_amount=D(12),cny_amount=None)
    ledger=dict(entries=[dict(kind="SALE_CREDIT",currency="USD",event_ref="key:SALE_CREDIT",amount="12")],unresolved=[])
    assert aligned_attribution(row,a,b,[trade],cash_activity=ledger)["instruments"][0]["covered_contribution"]=="38"
    ledger["entries"][0]["event_ref"]="different:SALE_CREDIT"
    assert aligned_attribution(row,a,b,[trade],cash_activity=ledger)["instruments"]==[]
