from copy import deepcopy
from datetime import timedelta
import hashlib
import json

import pytest

from backend.services.s3_qualification_view import explain
from backend.services.market_data.evidence import stamp
from scripts.s3_requalification_pilot import REVIEW, verify_events


def test_frozen_view_local_rejections_no_valuation_change(tmp_path):
    recent = dict(accessionNumber=['x'], form=['4'], filingDate=['2026-12-10'],
                  acceptanceDateTime=['2026-12-10T12:00:00Z'])
    raw = json.dumps(dict(filings=dict(recent=recent))).encode()
    (tmp_path/'index.json').write_bytes(raw)
    rec = dict(path='index.json',sha256=hashlib.sha256(raw).hexdigest(),fetched_at='2026-12-11T00:00:00Z')
    (tmp_path/'manifest.json').write_text(json.dumps({'companies':{'AAPL:US':{'submissions':rec}}}))
    result = dict(decision_at='2026-12-14T00:00:00Z',cards=[
        dict(symbol='AAPL:US',failure_reason='S3_REPRICE_NEW_FILING_REQUIRES_RESEARCH'),
        dict(symbol='META:US',failure_reason='KNOWN_CAPITAL_STRUCTURE_CHANGE_REQUIRES_ENTITLEMENT_BRIDGE'),
        dict(symbol='NVDA:US',failure_reason='OPERATING_BRIDGE_OWNER_EPS_REQUIRED'),
        dict(symbol='BRK.B:US',scenarios={'base':{}},holder_return_scope='FULL_CONDITIONAL'),
        dict(symbol='MSFT:US',scenarios={'base':{}},holder_return_scope='BOUNDED')],
        quality_dossier={'AAPL:US':dict(reviewed_at=REVIEW['operating_review']),
                         'META:US':dict(reason='S3_QUALITY_DISCLOSURE_NOT_QUALIFIED')},
        professional_qualification=dict(current_financial_qualification={'NVDA:US':dict(receipt=dict(
            pending_latest_release=True,missing_periods=['2026-07-26'],eps_missing_periods=[]))}))
    before = deepcopy(result)
    a,m,n,b,s = explain(result,root=tmp_path)['rows']
    assert a['index_event']['form']=='4' and '不一定' in a['recovery'][0]
    assert len(m['reasons'])==2 and m['scope']=='UNKNOWN'
    assert n['pending_latest_release'] and n['missing_eps_periods']==[] and n['missing_flow_or_eps_periods']
    assert not b['reasons'] and b['scope']=='FULL_CONDITIONAL' and s['scope']=='BOUNDED'
    assert explain(result,root=tmp_path,child=True)['rows'][0]['index_event'] is None
    (tmp_path/'index.json').write_bytes(raw+b' ')
    assert explain(result,root=tmp_path)['rows'][0]['index_event'] is None
    assert before==result


def test_only_exact_reviewed_events_with_original_expiry(tmp_path,monkeypatch):
    data = dict(accessionNumber=['one'],form=['4'],filingDate=['2026-12-10'],
                acceptanceDateTime=['2026-12-10T21:00:00Z'])
    doc = tmp_path/'one.txt'
    doc.write_bytes(b'test')
    row = ('4',data['filingDate'][0],data['acceptanceDateTime'][0],hashlib.sha256(b'test').hexdigest())
    monkeypatch.setitem(REVIEW,'events',{'one':row})
    profile = dict(cik=REVIEW['cik'],reviewed_at=REVIEW['operating_review'])
    at = stamp(REVIEW['known_at'])
    def verify(rows=data,symbol='AAPL:US',clock=at):
        verify_events(tmp_path,rows,symbol,profile,clock)
    verify()
    for name,new in [('form','4/A'),('accessionNumber','two'),('filingDate','2026-12-11'),
                     ('acceptanceDateTime','2026-12-11T01:00:00Z')]:
        with pytest.raises(ValueError):
            verify(data|{name:[new]})
    for invalid in ({k:[] for k in data},{k:v+v for k,v in data.items()},data|{'form':[]}):
        with pytest.raises(ValueError):
            verify(invalid)
    with pytest.raises(ValueError):
        verify(symbol='MSFT:US')
    with pytest.raises(ValueError):
        verify(clock=at-timedelta(seconds=1))
    with pytest.raises(ValueError,match='EXPIRED'):
        verify(clock=stamp(profile['reviewed_at'])+timedelta(days=30,seconds=1))
    doc.write_bytes(b'revision')
    with pytest.raises(ValueError,match='HASH'):
        verify()


def test_native_view_does_not_publish_a_common_five_year_return():
    from backend.services.s3_qualification_view import phase2_view
    card = dict(symbol='GOOG:US',scenarios={},native_professional=dict(
        symbol='GOOG:US',failure_reason='GOOG_CLASS_C_ORDINARY_ECONOMIC_BRIDGE_UNQUALIFIED'))
    obj = dict(conclusion='unchanged',professional_result=dict(cards=[card,dict(symbol='QQQ')],
        native_professional_reference=dict(parent_artifact_id='parent')))
    processed = phase2_view(deepcopy(obj))
    view = processed['professional_result'].pop('native_qualification_view')
    assert processed == obj
    assert len(view['rows']) == 1 and view['rows'][0]['scope']=='UNKNOWN'
    assert view['reference']['parent_artifact_id']=='parent'


def test_production_profile_and_pilot_review_cannot_drift(tmp_path,monkeypatch):
    from scripts import s3_requalification_pilot as pilot
    original = pilot.owner.registry(relative=True)
    profile = original['companies']['AAPL:US']
    assert pilot.archive.digest(profile)==REVIEW['profile_digest']
    profile['profile']['base']['terminal_pe']='25'
    monkeypatch.setattr(pilot.owner,'registry',lambda **kwargs:original)
    with pytest.raises(ValueError,match='PROFILE_CHANGED'):
        pilot.run(tmp_path,stamp(REVIEW['known_at']))


def test_phase2_diagnostics_follow_only_bound_parent_and_child(tmp_path):
    from backend.services import quality_valuation_research as archive
    from backend.services.s3_qualification_view import phase2_view
    t0, t1 = '2026-12-14T00:00:00Z', '2026-12-15T00:00:00Z'
    policy = dict(reference={'bundle_id':'scope'})
    provenance = dict(synthetic=True, policy_pool=policy, research_method='professional')
    context = dict(failures={'NVDA:US':'OWNER'},current_financial_qualification={
        'NVDA:US':dict(receipt=dict(missing_periods=['2026-07-26'],eps_missing_periods=[]))})
    cards = [dict(symbol='NVDA:US',failure_reason='PROFILE',listed_eps_blocker='EVENT'),
             dict(symbol='MSFT:US',scenarios={'base':{}},holder_return_scope='BOUNDED_CONDITIONAL',
                  nonoperating_materiality=dict(exit_case_limit='private waterfall unknown')),
             dict(symbol='AAPL:US',scenarios={'base':{}},holder_return_scope='FULL_CONDITIONAL')]
    def save(payload):
        key = archive.digest(payload)
        (tmp_path/key).mkdir(exist_ok=True)
        (tmp_path/key/'bundle.json').write_text(json.dumps(dict(artifact_id=key,payload=payload)))
        return key
    initial = dict(cards=cards,decision_at=t0,method_version='s3-p2.test',professional_qualification=context)
    parent = save(dict(result=initial,professional_context=context,entry_provenance=provenance,source_files={}))
    fixed = dict(cards=[cards[1], cards[0], dict(symbol='AAPL:US',failure_reason='PRICE_EXPIRED')],
                 method_version='fixed',decision_at=t1,original_decision_at=t0,forecast_endpoint='2031')
    child = save(dict(result=fixed,entry_provenance=dict(provenance,operation='price_revaluation'),
                      parent_artifact_id=parent,parent_result_sha256=archive.digest(initial)))
    def project(key, data, mode, **extra):
        ref = dict(artifact_id=key,mode=mode,method=data['method_version'],decision_at=data['decision_at'],
                   verification=dict(verified=True,artifact_id=key,result_sha256=archive.digest(data)),**extra)
        return dict(synthetic=True, queried_at=t1, evidence=dict(policy_reference=policy['reference'],
                    verification=dict(verified=True)), professional_result=dict(
                    native_professional_reference=ref,cards=[dict(symbol=c['symbol'],scenarios={},
                    rank_reason='NO_COMMON',native_professional=c) for c in data['cards']]))
    def view(obj):
        return phase2_view(obj,root=tmp_path)['professional_result']['native_qualification_view']
    obj = project(child, fixed, 'ORIGINAL_FIXED_ENDPOINT', parent_artifact_id=parent, endpoint='2031')
    ms, nv, apple = view(deepcopy(obj))['rows']
    assert apple['original_professional']['scope']=='FULL_CONDITIONAL'
    assert apple['fixed_endpoint']['scope']==apple['scope']=='UNKNOWN'
    assert apple['reasons']==['PRICE_EXPIRED']
    assert ms['scope']=='BOUNDED_CONDITIONAL' and ms['common_five_year']['scope']=='UNKNOWN'
    assert 'waterfall' in ms['original_professional']['exit_case_limit']
    assert nv['missing_flow_or_eps_periods']==['2026-07-26'] and nv['missing_eps_periods']==[]
    assert set(nv['reasons'])=={'PROFILE','EVENT','OWNER'}
    fresh = view(project(parent,initial,'FRESH_OWNER_REQUALIFICATION'))
    assert fresh['rows'][0]['original_professional'] and fresh['rows'][0]['fixed_endpoint'] is None
    for case in ('wrong_parent','unverified','cross_policy','clock','synthetic','unknown_mode','corrupt','missing'):
        candidate = deepcopy(obj)
        ref = candidate['professional_result']['native_professional_reference']
        if case=='wrong_parent': ref['parent_artifact_id']=child
        if case=='unverified': candidate['evidence']['verification']['verified']=False
        if case=='cross_policy': candidate['evidence']['policy_reference']={'bundle_id':'other'}
        if case=='clock': candidate['queried_at']=t0
        if case=='synthetic': candidate['synthetic']=False
        if case=='unknown_mode': ref['mode']='OLD'
        if case=='corrupt': (tmp_path/parent/'bundle.json').write_text('{}')
        if case=='missing': (tmp_path/parent/'bundle.json').unlink()
        fallback = view(candidate)
        assert fallback['diagnostic_source']=='NATIVE_SUMMARY_ONLY'
        assert all(not r['original_professional'] and not r['fixed_endpoint'] for r in fallback['rows'])
        assert fallback['rows'][2]['scope']=='UNKNOWN'


@pytest.mark.parametrize('link', ['artifact', 'sources', 'baseline', 'inputs', 'nested', 'index.json'])
def test_optional_event_never_follows_archive_links(tmp_path, link, monkeypatch):
    from pathlib import Path
    from backend.services.s3_qualification_view import frozen_event
    anchor = tmp_path/'private'
    folder = anchor/'artifact/sources/baseline/sources/inputs'
    (folder/'nested').mkdir(parents=True)
    raw = json.dumps(dict(filings=dict(recent=dict(accessionNumber=['one'], form=['4'],
        filingDate=['2026-12-10'],acceptanceDateTime=['2026-12-10T12:00:00Z'])))).encode()
    index = folder/'nested/index.json'
    index.write_bytes(raw)
    record = dict(path='nested/index.json',sha256=hashlib.sha256(raw).hexdigest(),fetched_at='2026-12-11T00:00:00Z')
    manifest = json.dumps(dict(companies={'AAPL:US':dict(submissions=record)})).encode()
    (folder/'manifest.json').write_bytes(manifest)
    def lookup():
        return frozen_event(folder,'AAPL:US',REVIEW['operating_review'],'2026-12-14T00:00:00Z',
                            anchor=anchor,manifest_sha=hashlib.sha256(manifest).hexdigest())
    assert lookup()['accession']=='one'
    target = next(p for p in [index,*index.parents] if p.name==link)
    outside = tmp_path/'elsewhere'
    target.rename(outside)
    target.symlink_to(outside)
    read = Path.read_bytes
    def guarded(path):
        assert not path.resolve().is_relative_to(outside)
        return read(path)
    monkeypatch.setattr(Path,'read_bytes',guarded)
    assert lookup() is None


def test_archive_read_requires_local_relative_file(tmp_path):
    from backend.services.s3_qualification_view import _read_json
    folder = tmp_path/'folder'
    folder.mkdir()
    (tmp_path/'outside.json').write_text('{}')
    for path in ('../outside.json',tmp_path/'outside.json'):
        with pytest.raises(ValueError):
            _read_json(tmp_path,folder,path)
