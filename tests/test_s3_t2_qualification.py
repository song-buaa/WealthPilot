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
