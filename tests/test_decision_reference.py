from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as N

from backend.services.portfolio_history import decision_reference as ref
from backend.services.portfolio_history.period_performance_contracts import Period
from backend.services.portfolio_history.weekly_assets import AssetMark
from backend.services.portfolio_history.weekly_returns import Row
from tests.test_period_performance import cash, inputs


def test_reference_does_not_promote_formal_returns_or_principal(monkeypatch):
    start, end = date(2026, 12, 13), date(2026, 12, 20)
    period = Period(start=start, end=end)
    book = N(account_ref='a')
    result = N(effective_period=period, evidence_digest='formal')
    monkeypatch.setattr(ref, 'read_period_inputs', lambda *_: inputs({'a': [cash(100)]}, {'a': [cash(110)]}, start=start, end=end))
    monkeypatch.setattr(ref, 'bound_books', lambda *_: {'IBKR': ('opaque', book)})
    monkeypatch.setattr(ref, 'marks', lambda s,p,f,o,day,r: {key:AssetMark(D(100 if day == start else 110), 'historical reference', {}) for key in ('IBKR','CMB_CHAOCHAOBAO','HSBC_ONE')})
    monkeypatch.setattr(ref, 'account_rows', lambda *_, **kw: ([Row('IBKR',D(100),D(110),((start,D(5)),),'verified references')], {}))
    monkeypatch.setattr(ref, 'fx', lambda *args:(start,None,D(7)))
    monkeypatch.setattr(ref, 'priced_sources', lambda *_:([('ABC:US','EQUITY',D(100),D(110),D(10),D(0),'price bridge')],['b'*64],[]))
    out = ref.project(None,1,None,result)
    assert len(out['accounts']) == 6 and result.evidence_digest == 'formal'
    ibkr = out['accounts'][0]['conditional_estimate']
    assert ibkr['performance']['net_investment_gain']['value'] == '5'
    assert ibkr['performance']['net_investment_gain']['status'] == 'ESTIMATED'
    bank = out['accounts'][-1]['bank_approximation']
    assert bank['native_investment_gain'] == '0' and bank['principal_flow'] is None
    assert bank['fx_effect_cny'] is None and bank['currency'] == 'NATIVE_CURRENCIES'
    assert out['accounts'][2]['opening']['status'] == 'UNKNOWN'
    assert out['gross_category_contributions']['EQUITY']['value'] == '10'
    assert out['gross_category_contributions']['EQUITY']['quality'] == 'PARTIAL'
    assert out['gross_instrument_ranking'][0]['instrument_ref'] == 'ABC:US'
    assert out['accounts'][0]['unallocated_diagnostic_difference'] == '-5'
    assert out['gross_price_contributions'][0]['qualification'] == 'GROSS_PRICE_ONLY'


def test_bank_fx_kept_separate_from_native_zero():
    opening = AssetMark(D(80),'opening',{},False,native_balances={'HKD': D(100)},fx_rates={'HKD':D('0.8')})
    closing = AssetMark(D(170),'closing',{},False,native_balances={'HKD': D(200)},fx_rates={'HKD':D('0.85')})
    bank = ref._bank_approximation('HSBC_ONE',opening,closing,[])
    assert bank['native_investment_gain'] == '0'
    assert bank['opening_exposure_fx_reference_cny'] == '5.00'
    assert bank['fx_effect_cny'] is None and bank['principal_flow'] is None


def test_full_portfolio_requires_six_qualified_sources_and_cancels_matched_transfer():
    from backend.services.portfolio_history.period_performance_contracts import PeriodEvent
    p = Period(start=date(2026,12,13), end=date(2026,12,20))
    sources = [N(source=s, identity_coverage='COMPLETE', accounts=(N(account_ref=str(i), principal_coverage='COMPLETE'),))
               for i,s in enumerate(ref.SOURCES)]
    day = p.start
    def event(id, account, amount, **fields):
        return PeriodEvent(event_ref=id, account_ref=account, kind='CASH_TRANSFER', business_date=day,
                           cny_amount=D(amount),native_amount=D(amount),currency='CNY',quality='FACT',**fields)
    a=event('a','0','-10',transfer_scope='INTERNAL',transfer_ref='pair',matched_transfer_leg_ref='b',counterparty_account_ref='1')
    b=event('b','1','10',transfer_scope='INTERNAL',transfer_ref='pair',matched_transfer_leg_ref='a',counterparty_account_ref='0')
    rows=[Row(s,D(100),D(105)+ (D(-10) if i==0 else D(10) if i==1 else D(0)),
              ((day,D(-10)),) if i==0 else ((day,D(10)),) if i==1 else (), 'test') for i,s in enumerate(ref.SOURCES)]
    raw=N(sources=sources, events=(a,b))
    full=ref._full_portfolio(p,rows,raw)
    assert full.net_external_flow.value==0 and full.net_investment_gain.value==30
    assert full.modified_dietz.value==D('0.05')
    assert ref._full_portfolio(p,rows[:-1],raw) is None
    raw.events=(a,)
    assert ref._full_portfolio(p,rows,raw) is None
    raw.events=(a,b)
    sources[0].accounts[0].principal_coverage='PARTIAL'
    assert ref._full_portfolio(p,rows,raw) is None


def test_approved_window_preferred_to_later_reference_and_partial_sum_is_not_whole():
    p = Period(start=date(2026,12,1),end=date(2026,12,13))
    w=N(period=p,opening=D(100),closing=D(130),flows=[N(day=p.start,amount=D(20))],opening_date=p.start,closing_date=date(2026,12,12),evidence=('hash',))
    rows=ref._reviewed_rows(p,{'IBKR':('native',N(reviewed=[w]))},[Row('IBKR',D(100),D(140),(), 'proxy')])
    assert rows[0].closing==130 and rows[0].flows==((p.start,D(20)),)
    perf=ref.returns(rows,p).model_dump(mode='json')
    accounts=[{'source':'IBKR','conditional_estimate':{'source_coverage':'BOUND_ACCOUNT','performance':perf}},
              {'source':'CMB_CHAOCHAOBAO','bank_approximation':{'native_investment_gain':'0'}},
              {'source':'HSBC_ONE','bank_approximation':{'native_investment_gain':'0'}}]
    result=ref._portfolio_reference(accounts,p,rows,N(sources=[],events=[]))
    assert result['covered_gain_subtotal']['value']=='10'
    assert [c['source'] for c in result['covered_gain_subtotal']['included']]==['IBKR','CMB_CHAOCHAOBAO']
    assert result['full_six_source_net_gain']['value'] is None
    assert result['covered_gain_subtotal']['modified_dietz']['value'] is None


def test_bank_approximation_alone_does_not_create_zero_portfolio_subtotal():
    p=Period(start=date(2026,12,20),end=date(2026,12,21))
    out=ref._portfolio_reference([{'source':'CMB_CHAOCHAOBAO','bank_approximation':{'native_investment_gain':'0'}}],p,[],N(sources=[],events=[]))
    assert out['covered_gain_subtotal']['value'] is None
    assert out['covered_gain_subtotal']['included'][0]['value']=='0'


def test_same_manual_anchor_and_new_market_observation_qualifies_only_conditional_guojin():
    before=AssetMark(D(100),'manual',{},True,('Run 1',),manual_anchor='a'*64,valuation_day=date(2026,12,18),latest_manual_prices=True)
    after=AssetMark(D(110),'manual',{},True,('Run 2',),manual_anchor='a'*64,valuation_day=date(2026,12,21),latest_manual_prices=True)
    period=Period(start=date(2026,12,21),end=date(2026,12,22))
    state=N(events=[],opening_boundary=True,closing_boundary=True)
    row=ref._manual_guojin_row(N(account_ref='g'),before,after,state,period)
    assert row.opening==100 and row.closing==110 and row.flows==()
    assert 'ASSUMES_NO_UNRECORDED_MANUAL_ACCOUNT_ACTIVITY' in row.assumptions
    result=ref.returns([row],Period(start=date(2026,12,21),end=date(2026,12,22)))
    assert result.net_external_flow.status=='ESTIMATED'
    assert ref._manual_guojin_row(N(account_ref='g'),before,after,N(events=[N(account_ref='g')],opening_boundary=True,closing_boundary=True),period) is None
    weekend=ref._manual_guojin_row(N(account_ref='g'),before,before,state,period)
    assert weekend.flows==() and weekend.opening==weekend.closing
    assert 'PO_MANUAL_LEDGER_ASSUMPTION' in weekend.assumptions
    assert ref._manual_guojin_row(N(account_ref='g'),before,after,N(events=[],opening_boundary=None,closing_boundary=True),period) is None


def test_bound_spot_failure_cannot_reenter_generic_mark_estimate(monkeypatch):
    start, end = date(2026, 12, 13), date(2026, 12, 20)
    period = Period(start=start, end=end)
    book = N(account_ref="d", reviewed=())
    raw = inputs({"d": [cash(100)]}, {"d": [cash(110)]}, start=start, end=end)
    monkeypatch.setattr(ref, "read_period_inputs", lambda *_: raw)
    from backend.services.broker_sync.binance import earn
    monkeypatch.setattr(earn, "period_scope_issue", lambda *args: None)
    monkeypatch.setattr(ref, "bound_books", lambda *_: {"BINANCE_SPOT": ("native", book)})
    monkeypatch.setattr(ref, "marks", lambda *args: {"BINANCE_SPOT": AssetMark(D(100), "reference", {})})
    monkeypatch.setattr(ref, "account_rows", lambda *args, **kwargs: ([], {"BINANCE_SPOT": "wallet conflict"}))
    monkeypatch.setattr(ref, "priced_sources", lambda *args: ([], [], []))

    def fallback(source, *args):
        assert source != "BINANCE_SPOT", "bound wallet rejection must not fall back"
        return None

    monkeypatch.setattr(ref, "_qualified_mark_row", fallback)
    out = ref.project(None, 1, None, N(effective_period=period, evidence_digest="formal"))
    spot = next(x for x in out["accounts"] if x["source"] == "BINANCE_SPOT")
    assert spot["conditional_estimate"] is None and spot["reason"] == "wallet conflict"


def test_spot_earn_bridge_cannot_overwrite_marks_that_include_um(monkeypatch):
    from backend.services.broker_sync.binance import earn
    from backend.services.portfolio_history import flexible_reference, spot_evidence
    start, end = date(2026, 12, 13), date(2026, 12, 20)
    active = Period(start=start, end=end)
    raw = inputs({"d": [cash(100)]}, {"d": [cash(110)]}, start=start, end=end)
    monkeypatch.setattr(ref, "read_period_inputs", lambda *_: raw)
    monkeypatch.setattr(ref, "bound_books", lambda *_: {"BINANCE_SPOT": ("native", N(account_ref="d", reviewed=()))})
    monkeypatch.setattr(ref, "marks", lambda *args: {"BINANCE_SPOT": AssetMark(D(100), "whole", {})})
    monkeypatch.setattr(ref, "account_rows", lambda *args, **kwargs: ([], {}))
    monkeypatch.setattr(ref, "priced_sources", lambda *args: ([], [], []))
    monkeypatch.setattr(earn, "period_scope_issue", lambda *a: "BINANCE_EARN_BOUNDARY_COVERAGE_UNVERIFIED")
    monkeypatch.setattr(earn, "read_boundary_reference", lambda *a: None)
    monkeypatch.setattr(spot_evidence, "wallet_reference", lambda *a, **kw: {"closing":{"registered_wallets_observed":True}})
    subset = (Row("BINANCE_SPOT", D(50), D(60), (), "subset"), AssetMark(D(50), "subset", {}),
              AssetMark(D(60), "subset", {}))
    monkeypatch.setattr(flexible_reference, "combined_reference", lambda *a: (subset, {"quantity_bridge":"RECONCILED_CONDITIONAL_SCOPE"}))
    result = ref.project(None, 1, None, N(effective_period=active, evidence_digest="formal"))
    account = next(x for x in result["accounts"] if x["source"] == "BINANCE_SPOT")
    assert account["opening"]["value"] == account["closing"]["value"] == "100"
    assert account["conditional_estimate"] is None and account["flexible_reference"]["quantity_bridge"]
    assert result["decision_portfolio"]["full_six_source_net_gain"]["value"] is None


def test_bank_observed_deposit_cannot_be_overridden_by_generic_zero_principal():
    p = Period(start=date(2026,12,21), end=date(2026,12,22))
    source="CMB_CHAOCHAOBAO"
    before=AssetMark(D(100),"opening",{},False)
    after=AssetMark(D(200),"closing",{},False)
    generic=Row(source,D(100),D(200),(),"generic")
    facts={"reconciled_observed_flow":D(100), "evidence_refs":["proof"], "assumptions":[],
           "observed_flows":[dict(event_ref="notice",business_date=p.start.isoformat(),currency="CNY",
                                  cny_amount=D(100),native_amount=D(100))]}
    result=ref._bank_row_with_observations(source,before,after,facts,generic,[])
    assert ref.returns([result],p).net_investment_gain.value==0
    assert not result.principal_reconciled
    facts["reconciled_observed_flow"]=None
    assert ref._bank_row_with_observations(source,before,after,facts,generic,[]) is None


def test_fresh_paired_snapshot_references_replace_flat_stale_nav_without_awarding_gain(monkeypatch):
    from backend.services.portfolio_history.decision_snapshot import BrokerObservation
    start,end=date(2026,12,21),date(2026,12,22)
    period=Period(start=start,end=end)
    raw=inputs({"b":[cash(100)]},{"b":[cash(100)]},start=start,end=end)
    monkeypatch.setattr(ref,"read_period_inputs",lambda *_:raw)
    book=N(account_ref="b",reviewed=())
    monkeypatch.setattr(ref,"bound_books",lambda *_:{"TIGER":("native",book)})
    monkeypatch.setattr(ref,"marks",lambda *_:{"TIGER":AssetMark(D(100),"old NAV",{})})
    def observation(session,pid,source,owner,record,day):
        return BrokerObservation(AssetMark(D(110 if day==start else 120),"snapshot",{},False),
                                 1 if day==start else 2,{},{},"2026-12-20T14:00:00",False)
    monkeypatch.setattr(ref,"broker_observation",observation)
    monkeypatch.setattr(ref,"account_rows",lambda *_,**kw:([],{}))
    monkeypatch.setattr(ref,"priced_sources",lambda *_:([],[],[]))
    out=ref.project(None,1,None,N(effective_period=period,evidence_digest="formal"))
    account=next(a for a in out["accounts"] if a["source"]=="TIGER")
    assert account["opening"]["value"]=="110" and account["closing"]["value"]=="120"
    assert account["opening"]["status"]=="PARTIAL" and account["conditional_estimate"] is None


def test_same_amount_different_bank_evidence_id_cannot_certify_full_portfolio():
    from backend.services.portfolio_history.period_performance_contracts import PeriodEvent
    p=Period(start=date(2026,12,21),end=date(2026,12,22))
    sources=[N(source=s,identity_coverage="COMPLETE",
               accounts=(N(account_ref=str(i),principal_coverage="COMPLETE"),))
             for i,s in enumerate(ref.SOURCES)]
    bank=ref.SOURCES.index("CMB_CHAOCHAOBAO")
    raw=N(sources=sources,events=[PeriodEvent(event_ref="other",kind="EXTERNAL_CASH",
          account_ref=str(bank),business_date=p.start,quality="FACT",native_amount=D(100),
          cny_amount=D(100),currency="CNY")])
    rows=[Row(s,D(100),D(100),(),"verified") for s in ref.SOURCES]
    rows[bank]=Row("CMB_CHAOCHAOBAO",D(100),D(200),((p.start,D(100)),),"independent",
                   assumptions=("OBSERVED_BANK_FLOWS_RECONCILED_NOT_FULL_COVERAGE",))
    assert ref._full_portfolio(p,rows,raw) is None


def test_late_prior_period_bank_flow_corrects_only_decision_opening():
    p=Period(start=date(2026,12,21),end=date(2026,12,22))
    before=AssetMark(D("9443.51"),"frozen",{},False)
    after=AssetMark(D("9458.05"),"frozen",{},False)
    facts={"reconciled_observed_flow":D("20.04"),"corrected_opening_reference":D("9438.01"),
           "observed_flows":[dict(business_date=p.start.isoformat(),cny_amount=D("-100")),
                             dict(business_date=p.start.isoformat(),cny_amount=D("120.04"))],
           "evidence_refs":["old","late"],"assumptions":[]}
    row=ref._bank_observed_row("CMB_CHAOCHAOBAO",before,after,facts)
    assert row.opening==D("9438.01") and before.amount==D("9443.51")
    result=ref.returns([row],p)
    assert result.net_external_flow.value==D("20.04") and result.net_investment_gain.value==0
    assert "LATE_PRIOR_PERIOD_CASH_ADJUSTS_DECISION_OPENING_ONLY" in row.assumptions


def test_late_only_bank_adjustment_never_becomes_current_generic_gain():
    p=Period(start=date(2026,12,21),end=date(2026,12,22))
    before=AssetMark(D(100),"frozen",{},False)
    after=AssetMark(D(95),"frozen",{},False)
    generic=Row("CMB_CHAOCHAOBAO",D(100),D(95),(),"old generic")
    facts={"reconciled_observed_flow":D(0),"corrected_opening_reference":D(95),
           "prior_period_adjustment_flows":[{"event_ref":"late","native_amount":D(-5)}],
           "observed_flows":[],"evidence_refs":["old","late"],"assumptions":[]}
    row=ref._bank_row_with_observations("CMB_CHAOCHAOBAO",before,after,facts,generic,[])
    assert row.opening==D(95) and row.flows==()
    assert ref.returns([row],p).net_investment_gain.value==0
    facts["reconciled_observed_flow"]=None
    assert ref._bank_row_with_observations("CMB_CHAOCHAOBAO",before,after,facts,generic,[]) is None


def test_bank_complete_principal_retains_actual_date_in_project(monkeypatch):
    from tests.test_period_performance import event
    from backend.services.portfolio_history.bank_decision_facts import _result
    start, end = date(2026, 12, 13), date(2026, 12, 20)
    period = Period(start=start, end=end)
    wire = inputs({'bank1':[cash(100)]}, {'bank1':[cash(120)]},
        [event('deposit','CASH_TRANSFER',20,account='bank1',day=start,
               currency='CNY',native_amount='20',transfer_scope='EXTERNAL')], start=start,end=end)
    monkeypatch.setattr(ref,'read_period_inputs',lambda *_:wire)
    monkeypatch.setattr(ref,'bound_books',lambda *_:{})
    monkeypatch.setattr(ref,'account_rows',lambda *_,**kw:([],{}))
    monkeypatch.setattr(ref,'marks',lambda s,p,f,o,day,r:{'CMB_CHAOCHAOBAO':AssetMark(
        D(100 if day==start else 120),'mark',{},False,('evidence',),
        {'CNY':D(100 if day==start else 120)},{'CNY':D(1)})})
    monkeypatch.setattr(ref,'bank_decision_facts',lambda *a,**kw:_result('CMB_CHAOCHAOBAO'))
    monkeypatch.setattr(ref,'fx',lambda *a,**kw:(start,None,D(1)))
    def forbidden(*a,**kw):
        raise AssertionError('verified principal must retain original date')
    monkeypatch.setattr(ref,'bank_balance_estimate',forbidden)
    out=ref.project(None,1,None,N(effective_period=period,evidence_digest='formal'))
    cmb=next(a for a in out['accounts'] if a['source']=='CMB_CHAOCHAOBAO')
    assert cmb['conditional_estimate']['performance']['net_external_flow']['value']=='20'
    assert cmb['conditional_estimate']['performance']['net_investment_gain']['value']=='0'


def test_daily_stale_ibkr_mark_is_not_a_second_net_asset(monkeypatch):
    from backend.services.portfolio_history.decision_snapshot import BrokerObservation
    start,end=date(2026,12,21),date(2026,12,22)
    period=Period(start=start,end=end)
    raw=inputs({'a':[cash(100)]},{'a':[cash(100)]},start=start,end=end)
    monkeypatch.setattr(ref,'read_period_inputs',lambda *_:raw)
    monkeypatch.setattr(ref,'bound_books',lambda *_:{'IBKR':('native',N(account_ref='a',reviewed=()))})
    monkeypatch.setattr(ref,'marks',lambda *_:{'IBKR':AssetMark(D(100),'old NAV',{})})
    observation=BrokerObservation(AssetMark(D(105),'old frozen observation',{},False),1,{},{},'2026-12-19T14:00:00',False)
    monkeypatch.setattr(ref,'broker_observation',lambda *a: observation if a[-1]==start else None)
    monkeypatch.setattr(ref,'account_rows',lambda *_,**kw:([],{}))
    monkeypatch.setattr(ref,'priced_sources',lambda *_:([],[],[]))
    out=ref.project(None,1,None,N(effective_period=period,evidence_digest='formal'))
    account=out['accounts'][0]
    assert account['opening']['value']=='105' and account['closing']['value'] is None
    assert account['older_broker_reference']['closing']['value']=='100'
    assert account['conditional_estimate'] is None


def test_hsbc_replay_conflict_blocks_even_generic_formal_candidate(monkeypatch):
    from backend.services.portfolio_history.bank_decision_facts import _result
    start,end=date(2026,12,21),date(2026,12,22)
    period=Period(start=start,end=end)
    raw=inputs({'bank2':[cash(100)]},{'bank2':[cash(100)]},start=start,end=end)
    fixed=AssetMark(D(100),'mark',{},False,('evidence',),{'HKD':D(125)},{'HKD':D('.8')})
    monkeypatch.setattr(ref,'read_period_inputs',lambda *_:raw)
    monkeypatch.setattr(ref,'bound_books',lambda *_:{})
    monkeypatch.setattr(ref,'account_rows',lambda *_,**kw:([],{}))
    monkeypatch.setattr(ref,'marks',lambda *a:{'HSBC_ONE':fixed})
    monkeypatch.setattr(ref,'bank_decision_facts',lambda *a,**kw:_result('HSBC_ONE'))
    monkeypatch.setattr(ref,'hsbc_notice_replay',lambda *a,**kw:(None,(),('HSBC_NOTICE_IDENTITY_CONFLICT',)))
    monkeypatch.setattr(ref,'fx',lambda *a,**kw:(start,None,D(1)))
    out=ref.project(None,1,None,N(effective_period=period,evidence_digest='formal'))
    bank=next(a for a in out['accounts'] if a['source']=='HSBC_ONE')
    assert bank['conditional_estimate'] is None
    assert 'HSBC_NOTICE_IDENTITY_CONFLICT' in bank['bank_funding_reference']['reasons']


def test_independent_midnight_observation_preserves_retained_identity_and_scope(monkeypatch):
    owner = ("native", N(account_ref="ref"))
    account = dict(account_ref="ref", source_coverage="COMPLETE")
    group = dict(source="IBKR", accounts=[account])
    record = {"payload": {"sources":[group]}}
    original = N(near_boundary=False)
    newer = N(near_boundary=True, net_value_certified=True)
    monkeypatch.setattr(ref, "ibkr_boundary_observation", lambda *args: newer)
    def select(retained=original):
        return ref._ibkr_endpoint(None, 1, owner, record, date(2026, 1, 3), retained)
    assert select() is newer
    assert select(None) is None
    assert select(newer) is newer
    newer.net_value_certified=False
    assert select() is original
    newer.net_value_certified=True
    account["source_coverage"]="PARTIAL"
    assert select() is original
    account.update(source_coverage="COMPLETE",account_ref="different")
    assert select() is original
    group["accounts"]=[dict(account_ref="ref",source_coverage="COMPLETE")]*2
    assert select() is original
