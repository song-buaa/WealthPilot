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


def test_hsbc_late_import_original_notice_updates_reference_only(monkeypatch):
    import json
    from datetime import datetime
    from hashlib import sha256
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from types import SimpleNamespace
    from backend.services.portfolio_history import bank_decision_facts
    from backend.services.portfolio_history.bank_balance_estimate import hsbc_notice_replay
    from backend.services.portfolio_history.models import HistoryEvent, HistoryImport, PERIOD_NAMESPACE
    endpoint = dict(recorded_quality='USER_CONFIRMED', issues=['BANK_NOTICE_COVERAGE_UNVERIFIED'],
        balance_date='2026-12-18', statement_date='2026-12-18', components=[dict(kind='SAVINGS',currency='HKD',amount='100')],
        applied=[sha256(b'already-applied').hexdigest()])
    monkeypatch.setattr(bank_decision_facts, '_hsbc_endpoint', lambda *a: endpoint)
    engine=create_engine('sqlite://')
    HistoryImport.__table__.create(engine); HistoryEvent.__table__.create(engine)
    before=mark({'HKD':'100'},{'HKD':'.8'})
    with Session(engine) as s:
        monkeypatch.setattr(s,'get',lambda *a: SimpleNamespace(portfolio_id=1))
        for i, (identity, native) in enumerate([('already-applied','2'),('new-in','3'),('new-out','-3.02')]):
            raw=dict(kind='CASH_TRANSFER',currency='HKD',business_date='2026-12-21',observed_at='2026-12-21T12:00:00+08:00',
                native_amount=native,direction='OUT' if native.startswith('-') else 'IN',economic_id=identity)
            s.add(HistoryImport(id=str(i),portfolio_id=1,broker='HSBC_ONE',account_id='wealth:7',source=PERIOD_NAMESPACE+'hsbc-gmail',
                digest=str(i),imported_at='2026-12-22T08:00:00+08:00',coverage_start='2026-12-21',coverage_end='2026-12-22',evidence_json='{}'))
            s.add(HistoryEvent(portfolio_id=1,broker='HSBC_ONE',account_id='wealth:7',kind='event',external_id=str(i),instrument_key='',symbol='',
                currency='HKD',executed_at='2026-12-21',import_id=str(i),payload_json=json.dumps(raw)))
        s.flush()
        revised, flows, reasons=hsbc_notice_replay(s,1,date(2026,12,22),before,read_at=datetime.fromisoformat('2026-12-22T09:00:00+08:00'))
        assert not reasons and len(flows)==2
        assert revised.native_balances['HKD']==D('99.98') and before.native_balances['HKD']==100
        assert revised.amount==D('79.984')


def test_single_day_implied_principal_has_half_weight_and_no_claimed_date():
    period = Period(start=date(2026,12,21),end=date(2026,12,22))
    before=mark({'HKD':'100'},{'HKD':'.8'})
    after=mark({'HKD':'200'},{'HKD':'.9'})
    row, detail=bank_balance_estimate('HSBC_ONE',period,before,after,{},endpoints_qualified=True)
    assert detail['implied_flows'][0]['weight_date'] is None
    assert detail['implied_flows'][0]['dietz_weight']==D('.5')
    performance=returns([row],period)
    assert performance.net_investment_gain.value==15
    assert performance.modified_dietz.value==D(15)/D('122.5')


def test_bank_identity_or_baseline_conflict_disallows_residual_inference():
    before=mark({'HKD':'100'},{'HKD':'.8'})
    after=mark({'HKD':'200'},{'HKD':'.9'})
    for reason in ('HSBC_NOTICE_IDENTITY_CONFLICT','HSBC_NOTICE_BASELINE_OVERLAP_UNVERIFIED',
                   'HSBC_HISTORICAL_COMPONENTS_UNQUALIFIED'):
        row, detail=bank_balance_estimate('HSBC_ONE',P,before,after,{'reasons':[reason]},endpoints_qualified=True)
        assert row is None and 'BANK_FACT_CONFLICT_UNRESOLVED' in detail['reasons']
