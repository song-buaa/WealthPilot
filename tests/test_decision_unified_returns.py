from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as N

from backend.services.portfolio_history.daily_state import SOURCES
from backend.services.portfolio_history.decision_attribution import aligned_attribution
from backend.services.portfolio_history.decision_flow_plan import conditional_portfolio
from backend.services.portfolio_history.period_performance_contracts import Period, PeriodEvent
from backend.services.portfolio_history.weekly_assets import AssetMark, ComponentMark
from backend.services.portfolio_history.weekly_returns import Row, returns, dietz_details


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
    broker=flow("in","IBKR",day,100,85.08)
    dep=flow("dep","GUOJIN",date(2026,1,3),20,20,"EXTERNAL")
    raw=N(sources=accounts,opening_boundary=state,closing_boundary=state,events=(bank,broker,dep))
    flows={"HSBC_ONE":((day,D(-85)),),"IBKR":((day,D("85.05")),),
           "GUOJIN":((date(2026,1,3),D(20)),)}
    rows=[Row(s,D(100),D(101)+sum(v for _,v in flows.get(s,())),flows.get(s,()),
              "纽约 reference" if s=="IBKR" else "bound",("proof",)) for s in SOURCES]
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
