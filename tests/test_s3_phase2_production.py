from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest

from backend.services.investment_policy import runtime
from backend.services.s3_phase2 import entry, research, sources
from backend.services.s3_research_entry import CompanyPoolRequest, read_company_pool, run_company_pool

T0 = datetime(2026, 12, 12, 8, tzinfo=timezone.utc)
REQUEST = dict(scope='active_cross_asset',method='phase2',purpose='复验跨资产研究')


def policy():
    allocation = dict(
        direct_equity={label:'.04' for label in (
            'AAPL（苹果）','ANT（Anthropic, PBC；Nasdaq Class A普通股）',
            'Alphabet（GOOG、GOOGL合并）','BRK.B（伯克希尔）','META',
            'MSFT（微软）','NVDA（NVIDIA）','TSLA（特斯拉）')},
        etf_internal={'QQQ':'.5','VOO':'.3','SPMO':'.2'},
        neutral=dict(us_direct='.3', china='.05',gold='.03',btc='.02',ib01='.2',cbu3='.1'),
        source_clauses={'3.3':{'text':'美团、拼多多长期逐步退出；理想汽车分阶段降低集中度'}})
    return dict(status='ACTIVE',snapshot={'allocation':allocation},effective_at='2026-12-10T00:00:00Z',
        policy_reference=dict(bundle_version=9,bundle_id='policy-test',scope='portfolio:7'))


def quote(symbol,value,*,isin=None):
    return dict(symbol=symbol,price=value,provider='owner',status='AVAILABLE',price_type='CLOSE',
                freshness='RECENT_CLOSE',currency='USD',trading_date='2026-12-11',
                time_precision='DATE',fetched_at='2026-12-12T07:58:00Z',quote_time=None,isin=isin)


def inputs():
    return dict(quotes={'BTC:USD':quote('BTC:USD',47000),'QQQ:US':quote('QQQ:US',640),
                        'IB01:LSE':quote('IB01:LSE',123,isin='IE00BGSF1X88')},
        profiles={'QQQ:US':dict(fetched_at='2026-12-12T07:58:00Z',status='PARTIAL',
                               data={'net_expense_ratio':.0018})},official={},
        bonds={'IB01':dict(isin='IE00BGSF1X88',fee=.0007,ytm=.0436,duration=.35,as_of='2026-12-08',
                          fetched_at='2026-12-12T07:58:00Z')},
        history=dict(cards={},original_endpoint='2031-11-28T01:53:01.323224Z',d10={'count':810}),
        calls=dict(model_calls=0,full_peer_calls=0))


@pytest.mark.parametrize('extra',[{'symbols':['AAPL']},{'scope':'explicit'},{'method':'professional'},
                                   {'parent_artifact_id':'f'*64}])
def test_phase2_conflicting_requests_rejected(extra):
    with pytest.raises(ValueError,match='S3_PHASE2_ACTIVE_SCOPE_REQUIRED'):
        CompanyPoolRequest.model_validate(REQUEST|extra)


def test_old_default_preserved():
    assert CompanyPoolRequest(symbols=['AAPL'],purpose='old').method=='standard'


def test_phase2_archive_replays_report_and_19_cards_without_sources(tmp_path,monkeypatch):
    monkeypatch.setattr(runtime,'resolve',lambda portfolio_id: policy() if portfolio_id==7 else {'status':'NOT_ACTIVE'})
    monkeypatch.setattr(sources,'utcnow',lambda:T0)
    seen = []
    def capture(root,scope,path,**kwargs):
        seen.append(scope['reference'])
        return inputs()
    monkeypatch.setattr(sources,'capture',capture)
    archive = tmp_path/'archive'
    result = run_company_pool(REQUEST,archive_root=archive,portfolio_id=7)
    assert result['evidence']['verification']['verified']
    assert len(result['professional_result']['cards']) == 19
    assert result['conclusion'].count('\n### ') == 19
    assert result['professional_result']['common_five_year_endpoint'].startswith('2031-12-12T08:00')
    assert not result['execution_authorized'] and not result['order_created']
    assert result['scope']['holdings_used'] is False
    assert result['evidence']['policy_reference']['bundle_version']==9
    def forbidden(*args):
        pytest.fail('Archive read called a data owner')
    monkeypatch.setattr(runtime,'resolve',forbidden)
    monkeypatch.setattr(sources,'capture',forbidden)
    read = read_company_pool(result['evidence']['artifact_id'],archive_root=archive)
    assert read==result and len(seen)==1
    pdd = next(c['current_financial'] for c in read['professional_result']['cards'] if c['symbol']=='PDD:US')
    assert pdd['method']=='OWNER_CASH' and pdd['annual'] is None
    path=archive/result['evidence']['artifact_id']/'comparison.md'
    path.write_text('tampered')
    with pytest.raises(ValueError,match='ARCHIVED_VIEW_HASH_MISMATCH'):
        read_company_pool(result['evidence']['artifact_id'],archive_root=archive)


def test_changed_price_yield_and_partial_source_are_recomputed():
    source=inputs()
    scoped=research.active_scope(policy())
    profile=json.loads((entry.archive.ROOT/entry.PROFILE).read_bytes())
    original=research.build(REQUEST,scoped,source,profile,T0.isoformat())
    changed=deepcopy(source)
    changed['quotes']['BTC:USD']['price']=56000
    changed['bonds']['IB01']['ytm']=.04
    changed['profiles'].clear()
    update=research.build(REQUEST,scoped,changed,profile,T0.isoformat())
    a,b=(v['books']['cases']['base'] for v in (original,update))
    assert b['BTC']['annual'] < a['BTC']['annual']
    assert a['IB01']['modes']!=b['IB01']['modes']
    assert 'QQQ' not in b and a['QQQ']['modes']['COMMON_IB01_REINVESTMENT'] is not None
    assert len(update['cards'])==19


def test_policy_changes_during_capture_fail_before_archive(tmp_path,monkeypatch):
    first=policy()
    second=deepcopy(first)
    second['policy_reference']['bundle_version']=10
    candidates=iter([first,second])
    monkeypatch.setattr(runtime,'resolve',lambda _:next(candidates))
    monkeypatch.setattr(sources,'capture',lambda *a,**kw:inputs())
    archive=tmp_path/'archive'
    with pytest.raises(ValueError,match='ACTIVE_POLICY_CHANGED'):
        run_company_pool(REQUEST,archive_root=archive,portfolio_id=7)
    assert list(archive.iterdir())==[]


def test_scope_changes_and_future_market_receipts_fail_closed():
    altered=policy()
    altered['snapshot']['allocation']['etf_internal']['OTHER']='0.001'
    with pytest.raises(ValueError,match='UNSUPPORTED_SCOPE'):
        research.active_scope(altered)
    q=quote('QQQ:US',640)|{'fetched_at':'2026-12-12T08:00:01Z'}
    assert research.price_check(q,'QQQ:US','USD',T0)=='MARKET_QUOTE_CLOCK_UNQUALIFIED'
    assert research.price_check(quote('QQQ:US',640),'QQQ:US','HKD',T0)=='MARKET_QUOTE_IDENTITY_OR_CURRENCY_UNQUALIFIED'


def test_btc_exact_completed_utc_candle_has_no_open_day_fallback():
    day=int(datetime(2026,12,11,tzinfo=timezone.utc).timestamp())
    result=sources.btc_close(json.dumps([[day,1,6,3,4,15],[day+86400,1,9,3,8,20]]).encode(),T0)
    assert result['price']==4 and result['quote_time']=='2026-12-12T00:00:00+00:00'
    with pytest.raises(ValueError,match='COMPLETED_DAY_UNAVAILABLE'):
        sources.btc_close(json.dumps([[day+86400,1,9,3,8,20]]).encode(),T0)


def test_pdd_binding_uses_completed_session_date_and_preserves_exact_source_clock(monkeypatch):
    from backend.services.market_data import evidence, financial_research, l1_valuation

    captured = {}
    monkeypatch.setattr(evidence,'assess',lambda market,**kwargs:
        captured.update({kwargs['symbol']:market}) or
        {'symbol':kwargs['symbol'],'as_of':T0.isoformat(),'records':[],'issues':[]})
    monkeypatch.setattr(financial_research,'build_current',lambda _: {'records':[]})
    monkeypatch.setattr(financial_research,'annual_owner_cash_history',lambda _: [])
    monkeypatch.setattr(financial_research,'build_valuation_inputs',lambda _: {})
    from backend.services.market_data import quality_valuation
    monkeypatch.setattr(quality_valuation,'propose_foreign_ads_conditional_research',
                        lambda _: {'status':'INSUFFICIENT_EVIDENCE'})
    monkeypatch.setattr(l1_valuation,'bind_inputs',lambda assessment,_:
        assessment.update(l1_valuation_sources={'treasury':{'status':'MISSING'}}))
    source=inputs()
    source['quotes']['PDD:US'] = quote('PDD:US',90)|{
        'quote_time':'2026-12-11T21:00:00Z','time_precision':'MILLISECOND'}
    result=research.financial_views(source,T0)
    assert captured['PDD:US']['quote']['data_as_of']=='2026-12-11'
    assert source['quotes']['PDD:US']['quote_time']=='2026-12-11T21:00:00Z'
    assert result['PDD:US']['annual'] is None

def test_real_owner_projection_isolated_from_common_five_year(monkeypatch):
    scoped=research.active_scope(policy())
    profile=json.loads((entry.archive.ROOT/entry.PROFILE).read_bytes())
    source=inputs()
    receipt=dict(decision_at='2026-12-12T07:58:00Z',endpoint='2031-11-28T01:53:01.323224Z',
        artifact_id='a'*64,method='existing-owner',mode='ORIGINAL_FIXED_ENDPOINT',
        cards=[dict(symbol='AAPL:US',scenarios={'base':{'annualized_return':'.05'}},
                    holder_return_scope='BOUNDED_CONDITIONAL')],verification={'verified':True})
    source['fixed_endpoint_professional']=receipt
    result=research.build(REQUEST,scoped,source,profile,T0.isoformat())
    card=next(c for c in result['cards'] if c['symbol']=='AAPL:US')
    assert card['native_professional']['scenarios']['base']['annualized_return']=='.05'
    assert not card['current_cases'] and card['rank'] is None
    assert '5.00%' in entry.render(result)
    assert entry.comparisons(result)['us_vs_us_etfs']['difference'].startswith('UNKNOWN')
    for bad in ({'decision_at':'2026-12-13T00:00:00Z'},{'mode':'RECENT_REQUALIFICATION_REFERENCE'},
                {'verification':{'verified':False}}):
        again=research.build(REQUEST,scoped,source | {'fixed_endpoint_professional':receipt|bad},profile,T0.isoformat())
        assert all(not c['native_professional'] for c in again['cards'])


def test_historical_risk_no_future_or_gap_returns():
    from datetime import timedelta
    from backend.services.s3_phase2.history import historical_risk
    start = T0.date()-timedelta(days=1)
    samples = []
    for i in reversed(range(25)):
        if i==5:
            continue
        day = (start-timedelta(weeks=i)).isoformat()
        samples.append([day,day+'T21:00:00Z',100+i*(-1)**i])
    a=dict(status='AVAILABLE',currency='USD',source='alphavantage',price_basis='VENDOR_ADJUSTED_CLOSE',
           fetched_at=T0.isoformat(),observations=samples)
    b=a|dict(observations=[[d,t,v*2] for d,t,v in samples])
    risk=historical_risk({'AAPL:US':a,'QQQ:US':b,'SPY:US':a|dict(fetched_at='2026-12-13T00:00:00Z')},T0)
    assert risk['summaries']['3Y']['AAPL:US']['n']==22
    assert risk['summaries']['3Y']['AAPL:US']['coverage']=='PARTIAL'
    assert risk['pairs']['3Y'][0]['correlation'] == pytest.approx(1)
    assert risk['source_issues']['SPY:US']=='INSUFFICIENT_QUALIFIED_WEEKS'


def test_professional_archive_discovery_preserves_policy_and_review_cutoff(tmp_path,monkeypatch):
    from backend.services.s3_phase2 import professional

    current=research.active_scope(policy())['us_direct']
    inspected=[]
    parents={}
    def parent(name, policy_ref, decision, review):
        folder=tmp_path/name
        folder.mkdir()
        result=dict(decision_at=decision,cards=[{'symbol':'AAPL:US','scenarios':{'base':{'annualized_return':'.05'}}}])
        payload=dict(entry_provenance=dict(synthetic=False,policy_pool=policy_ref),result=result,
            professional_context=dict(reviewed_at=review,companies={}))
        parents[name]=dict(artifact_id=name,payload=payload)
        (folder/'bundle.json').write_text(json.dumps(parents[name]))

    stale, mismatch, eligible='1'*64,'2'*64,'3'*64
    parent(stale,current,'2026-11-01T10:00:00Z','2026-11-01T10:00:00Z')
    parent(mismatch,{'different_policy':True},'2026-12-11T10:00:00Z','2026-12-11T10:00:00Z')
    parent(eligible,current,'2026-12-11T18:00:00Z','2026-12-10T10:00:00Z')
    monkeypatch.setattr(professional.original,'verified_parent',lambda root,name:inspected.append(name) or parents[name])
    assert professional.parent_option(tmp_path,current,T0,[mismatch,stale,eligible]) == (eligible,eligible)
    assert inspected == [stale,eligible]


def test_active_history_priority_dedup_budget_and_local_failures(monkeypatch):
    import pandas as pd
    from backend.services.s3_phase2 import history
    from backend.services.market_data import public_kline as owner
    scope = research.active_scope(policy())
    requested = []

    def bars(symbol, period, *, adjusted, full, deadline):
        requested.append(symbol)
        assert period == '1d' and full and adjusted == symbol.endswith(':US')
        if symbol == 'TSLA:US':
            raise ValueError('AV_RATE_LIMITED')
        return owner.KlineResult(pd.DataFrame({'date':['2026-12-11']}), 'alphavantage',
                                 diagnostics={'fetched_at':T0.isoformat()},period=period)

    def observed(data,market,at):
        return [dict(trading_date='2026-12-11',end_at='2026-12-11T21:00:00Z',
                     adjusted_close=1,close=1,complete=True)], 'UTC', market

    monkeypatch.setattr(owner,'av_rows',bars)
    monkeypatch.setattr(owner,'observed_bars',observed)
    receipts = history.capture(T0,scope['assets']+scope['assets'])
    assert len(receipts)==19 and len(requested)==len(set(requested))==17
    assert list(receipts)[:9]==[*history.REFERENCE,'NVDA:US']
    assert receipts['TSLA:US']['reason']=='AV_RATE_LIMITED'
    for key in ('BTC:USD','3690:HK'):
        assert not receipts[key]['attempted'] and key not in requested
    assert all(receipts[k]['status']=='AVAILABLE' for k in history.REFERENCE)
    assert history.coverage(receipts['ANT:US'],{})['status']=='UNAVAILABLE'
    assert history.coverage(receipts['NVDA:US'],{'3Y':{'coverage':'PARTIAL'}})['status']=='PARTIAL'
    clock=iter([0,21])
    monkeypatch.setattr(history,'monotonic',lambda:next(clock))
    assert history.capture(T0,[dict(quote_symbol='NVDA:US')])['NVDA:US']['status']=='NOT_ATTEMPTED'


def test_qualified_history_card_does_not_promote_current_return():
    from datetime import timedelta
    source=inputs()
    scoped=research.active_scope(policy())
    params=json.loads((entry.archive.ROOT/entry.PROFILE).read_bytes())
    baseline=research.build(REQUEST,scoped,source,params,T0.isoformat())
    assert all('history_qualification' not in c for c in baseline['cards'])
    dates=[T0-timedelta(days=7*i+1) for i in range(260)]
    rows={a['quote_symbol']:dict(attempted=False,status='NOT_ATTEMPTED',reason='HISTORY_BATCH_DEADLINE')
          for a in scoped['assets']}
    rows['NVDA:US']=dict(attempted=True,status='AVAILABLE',currency='USD',source='test',
        price_basis='VENDOR_ADJUSTED_CLOSE',fetched_at=T0.isoformat(),
        observations=[[t.date().isoformat(),t.isoformat(),100+i] for i,t in enumerate(dates)])
    result=research.build(REQUEST,scoped,source|dict(history_observations=rows),params,T0.isoformat())
    assert result['books']==baseline['books']
    cards={c['symbol']:c for c in result['cards']}
    assert len(cards)==19 and all('history_qualification' in c for c in cards.values())
    assert cards['NVDA:US']['history_qualification']['status']=='QUALIFIED'
    assert not cards['NVDA:US']['current_cases']
    assert '历史日线 NVDA:US · QUALIFIED' in entry.render(result)
