from datetime import date
from decimal import Decimal as D

from backend.services.portfolio_history.bank_balance_estimate import bank_balance_estimate
from backend.services.portfolio_history.period_performance_contracts import Period
from backend.services.portfolio_history.weekly_assets import AssetMark
from backend.services.portfolio_history.weekly_returns import returns

P = Period(start=date(2026, 12, 20), end=date(2026, 12, 24))


def mark(native, rates):
    native, rates = ({k:D(v) for k,v in values.items()} for values in (native,rates))
    return AssetMark(sum(v*rates[k] for k,v in native.items()), 'fixture', {}, False, ('fixture',), native, rates)


def test_cmb_known_flow_and_implied_residual_separate():
    before, after = mark({'CNY':'100'},{'CNY':'1'}),mark({'CNY':'145'},{'CNY':'1'})
    facts = {'observed_flows':[dict(event_ref='observed',currency='CNY',business_date='2026-12-21',native_amount=D(20),cny_amount=D(20))]}
    row, detail = bank_balance_estimate('CMB_CHAOCHAOBAO', P, before, after, facts, endpoints_qualified=True)
    assert row.flows == ((date(2026,12,21),D(20)),(date(2026,12,22),D(25)))
    assert detail['implied_flows'][0]['native_amount'] == D(25)
    assert detail['principal_flow'] is None and not row.principal_reconciled
    assert returns([row], P).net_investment_gain.value == 0


def test_hsbc_internal_fx_not_external_principal_and_fx_gain_separate():
    before=mark({'HKD':'100','USD':'10'},{'HKD':'.8','USD':'7'})
    after=mark({'HKD':'90','USD':'12'},{'HKD':'.9','USD':'7.2'})
    exchange=dict(event_ref='fx',business_date='2026-12-21',legs=[dict(currency='HKD',amount=D(-10)),dict(currency='USD',amount=D(1))],evidence_refs=['fx-proof'])
    row, detail=bank_balance_estimate('HSBC_ONE',P,before,after,{},endpoints_qualified=True,exchange_legs=[exchange])
    assert len(detail['implied_flows']) == 1 and detail['implied_flows'][0]['currency']=='USD'
    assert row.flows == ((date(2026,12,22),D('7.1')),)
    assert detail['fx_gain_cny'] == D('10.30')
    assert returns([row],P).net_investment_gain.value == D('10.30')


def test_unknown_endpoint_or_currency_never_fills_zero():
    before=mark({'HKD':'100'},{'HKD':'.8'})
    after=mark({'HKD':'90','USD':'12'},{'HKD':'.9','USD':'7.2'})
    assert bank_balance_estimate('HSBC_ONE',P,before,after,{},endpoints_qualified=True)[0] is None
    assert bank_balance_estimate('HSBC_ONE',P,before,before,{})[0] is None
    assert bank_balance_estimate('HSBC_ONE',P,None,after,{},endpoints_qualified=True)[0] is None


def test_late_prior_adjustment_only_changes_decision_opening():
    before, after = mark({'CNY':'100'},{'CNY':'1'}),mark({'CNY':'95'},{'CNY':'1'})
    facts = dict(prior_period_adjustment=D(-5),corrected_opening_reference=D(95),
                 prior_period_adjustment_flows=[{'event_ref':'late'}])
    row, detail = bank_balance_estimate('CMB_CHAOCHAOBAO',P,before,after,facts,endpoints_qualified=True)
    assert row.opening == 95 and not row.flows and detail['opening_reference'] == 100
    assert returns([row], P).net_investment_gain.value == 0
    facts['corrected_opening_reference'] = None
    assert bank_balance_estimate('CMB_CHAOCHAOBAO',P,before,after,facts,endpoints_qualified=True)[0] is None
