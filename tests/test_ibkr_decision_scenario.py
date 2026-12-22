from datetime import date
from decimal import Decimal as D
from hashlib import sha256
import json
from types import SimpleNamespace as N

import pytest
from backend.services.portfolio_history import ibkr_decision_scenario as service
from backend.services.portfolio_history.period_performance_contracts import Period,PeriodEvent
from backend.services.portfolio_history.weekly_returns import returns


def test_scenario_uses_two_historical_prices_and_separate_hypothetical_arrival(monkeypatch,tmp_path):
    day=date(2026,12,21);p=Period(start=day,end=date(2026,12,22)); key='a'*64
    book=N(portfolio_id=1,account_ref='ib-account',owner_digest='b'*64,daily=[N(day=date(2026,12,18),sha=key)])
    evidence=dict(portfolio_id=1,account_ref='ib-account',owner_digest='b'*64,day=day.isoformat(),
        market_date='2026-12-18',baseline_flex_sha=key,source_evidence_refs=[key,'c'*64,'d'*64,'e'*64],
        schema='ibkr-boundary-scenario-evidence-v1',qualification='CONDITIONAL_SCENARIO_ONLY',
        verification={k:True for k in ('bank_event_bound','current_position_quantities_equal','flex_account_bound',
            'opening_boundary_account_bound','read_only','run_and_flex_position_quantities_equal','source_amount_is_observed_not_proven_at_boundary')},
        bank_receipt_ref='receipt',bank_receipt_digest='f'*64,
        baseline_nav_component_usd={'cash':'10','stock':'100','total':'111','marginFinancingChargeAccruals':'0','cashShort':'0',
            'slbDirectSecuritiesBorrowed':'0','slbCashCollateral':'0','slbDirectSecuritiesLent':'0','interestAccruals':'0','dividendAccruals':'1'},
        earlier_observation={'cash':{'USD':'10','HKD':'100'},'observed_at':'2026-12-22T00:00:00+00:00','raw_record_sha':'d'*64},
        latest_observed_balance={'cash':{'USD':'10','HKD':'120'},'position_count':1,'raw_sha':'e'*64},
        opening_fx={c:{'rate':v,'rate_date':'2026-12-18','fetched_at':'2026-12-20T00:00:00+00:00'} for c,v in {'USD':'7','HKD':'.85'}.items()},
        closing_fx={c:{'rate':v,'rate_date':'2026-12-21','fetched_at':'2026-12-21T00:00:00+00:00'} for c,v in {'USD':'7','HKD':'.85'}.items()},
        opening_cash={'USD':'10','HKD':'0'},opening_net_accrual_usd='1',
        positions=[dict(contract_id=1,quantity='10',opening_price='10',closing_price='11',currency='USD',
                        opening_bar_end='2026-12-18T21:00:00+00:00',closing_bar_end='2026-12-21T16:00:00+00:00')],
        bank_event_ref='bank-out',transfer_currency='HKD',transfer_amount='100')
    def archive():
        raw=json.dumps(evidence)
        return json.dumps(dict(payload=raw,sha256=sha256(raw.encode()).hexdigest())).encode()
    monkeypatch.setattr(service,'_read',lambda *_:archive())
    bank=PeriodEvent(event_ref='bank-out',source_type='HSBC_ONE',account_ref='wealth:7',kind='CASH_TRANSFER',
        business_date=day,cny_amount=D(-85),native_amount=D(-100),currency='HKD',quality='FACT',transfer_scope='UNKNOWN',evidence_refs=['receipt'])
    rates=lambda _,c:D('.85') if c=='HKD' else D(7)
    a,b=service.read_scenarios(tmp_path,book,p,rates,[bank])
    assert a[0].opening==777 and a[0].closing==932 and a[0].flows==((day,D(85)),)
    assert b[0].closing==847 and b[1]['closing_transit_value']==85
    assert returns([a[0]],p).net_investment_gain.value==70
    assert returns([b[0]],p).net_investment_gain.value==70
    with pytest.raises(ValueError,match='TRANSFER_UNVERIFIED'):
        service.read_scenarios(tmp_path,book,p,rates,[bank.model_copy(update={'transfer_scope':'INTERNAL'})])
    fee=PeriodEvent(event_ref='fee',account_ref='ib-account',kind='FEE',business_date=day,
        native_amount=D(-5),currency='USD',quality='FACT',cny_amount=D(-35))
    with pytest.raises(ValueError,match='NEW_ACTIVITY_REQUIRES_RECONCILIATION'):
        service.read_scenarios(tmp_path,book,p,rates,[bank,fee])
    evidence['positions'][0]['closing_bar_end']='2026-12-21T16:15:00+00:00'
    with pytest.raises(ValueError,match='POSITION_INVALID'):
        service.read_scenarios(tmp_path,book,p,rates,[bank])
    evidence['owner_digest']='c'*64
    with pytest.raises(ValueError,match='OWNER_MISMATCH'):
        service.read_scenarios(tmp_path,book,p,rates,[bank])
