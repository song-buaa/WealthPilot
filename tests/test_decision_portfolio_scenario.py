from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as N

from backend.services.portfolio_history.daily_state import SOURCES
from backend.services.portfolio_history.decision_portfolio_scenario import external_flow_scenario
from backend.services.portfolio_history.period_performance_contracts import Period, PeriodEvent
from backend.services.portfolio_history.weekly_returns import Row


def test_daily_scenario_requires_all_scope_and_cancels_reciprocal_flows_once():
    p=Period(start=date(2026,12,21),end=date(2026,12,22))
    sources=[N(source=s,accounts=[N(account_ref=str(i))]) for i,s in enumerate(SOURCES)]
    boundary=N(payload=N(sources=sources,transit=()))
    def event(ref,account,amount,**fields):
        return PeriodEvent(event_ref=ref,account_ref=account,kind='CASH_TRANSFER',business_date=p.start,
                           native_amount=D(amount),currency='HKD',cny_amount=D(amount),quality='FACT',**fields)
    a=event('a','0','-10',transfer_scope='INTERNAL',transfer_ref='pair',matched_transfer_leg_ref='b',counterparty_account_ref='1')
    b=event('b','1','10',transfer_scope='INTERNAL',transfer_ref='pair',matched_transfer_leg_ref='a',counterparty_account_ref='0')
    unknown=event('c','2','20',transfer_scope='UNKNOWN')
    raw=N(sources=sources,opening_boundary=boundary,closing_boundary=boundary,events=[a,b,unknown])
    flows=[((p.start,D(-10)),),((p.start,D(10)),),((p.start,D(20)),),(),(),((p.start,D(10)),)]
    rows=[Row(s,D(100),D(101)+sum(v for _,v in flows[i]),flows[i],'fixture',('proof',),
              midpoint_flow_indices=(0,) if i==5 else ()) for i,s in enumerate(SOURCES)]
    scenario=external_flow_scenario(p,rows,raw,lambda *_:D(1))
    perf=scenario['performance']
    assert perf['net_external_flow']['value']=='30'
    assert D(perf['net_investment_gain']['value'])==6
    assert D(perf['modified_dietz']['value'])==D(6)/625
    assert scenario['matched_internal_event_refs']==[['a','b']]
    assert len(scenario['unclassified_flows'])==2
    assert scenario['difference_vs_account_gain_sum']=='0'
    assert external_flow_scenario(p,rows[:-1],raw,lambda *_:D(1)) is None
    a2=a.model_copy(update={'event_ref':'a2','transfer_ref':'pair2','matched_transfer_leg_ref':'b2'})
    b2=b.model_copy(update={'event_ref':'b2','transfer_ref':'pair2','matched_transfer_leg_ref':'a2'})
    raw.events=[a,b,a2,b2,unknown]
    assert external_flow_scenario(p,rows,raw,lambda *_:D(1)) is None
    raw.events=[a,unknown]
    assert external_flow_scenario(p,rows,raw,lambda *_:D(1)) is None
    raw.events=[a,b,unknown]
    raw.closing_boundary=N(payload=N(sources=sources,transit=('unvalued',)))
    assert external_flow_scenario(p,rows,raw,lambda *_:D(1)) is None


def test_assumed_arrival_and_in_transit_produce_same_portfolio_without_double_count():
    p=Period(start=date(2026,12,21),end=date(2026,12,22))
    sources=[N(source=s,accounts=[N(account_ref=str(i))]) for i,s in enumerate(SOURCES)]
    boundary=N(payload=N(sources=sources,transit=()))
    bank=PeriodEvent(event_ref='bank',account_ref='5',kind='CASH_TRANSFER',business_date=p.start,
                     native_amount=D(-10),currency='HKD',cny_amount=D(-10),quality='FACT',transfer_scope='UNKNOWN')
    raw=N(sources=sources,opening_boundary=boundary,closing_boundary=boundary,events=[bank])
    base=[Row(s,D(100),D(101)-(D(10) if i==5 else 0),((p.start,D(-10)),) if i==5 else (), 'fixture',('proof',))
          for i,s in enumerate(SOURCES)]
    arrived=base.copy();arrived[0]=Row('IBKR',D(100),D(111),((p.start,D(10)),),'hypothetical',('proof',),midpoint_flow_indices=(0,))
    assumptions=dict(bank_event_ref='bank',amount_cny=D(10),closing_transit_value=D(10))
    a=external_flow_scenario(p,arrived,raw,lambda *_:D(1),assumed_transfer=dict(assumptions,state='ARRIVED_BEFORE_CUTOFF'))
    b=external_flow_scenario(p,base,raw,lambda *_:D(1),assumed_transfer=dict(assumptions,state='IN_TRANSIT_AT_CUTOFF'))
    assert a['performance']==b['performance']
    assert D(a['performance']['net_investment_gain']['value'])==6
    assert a['closing_transit_cny']=='0' and b['closing_transit_cny']=='10'
    assert external_flow_scenario(p,arrived,raw,lambda *_:D(1),assumed_transfer=dict(assumptions,state='IN_TRANSIT_AT_CUTOFF')) is None
