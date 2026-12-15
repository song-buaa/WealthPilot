"""Frozen filing identity, applicability, parent and price-only replay."""
import json
from datetime import timedelta
from hashlib import sha256

import pytest

from backend.services import s3_current_financial as current
from backend.services import s3_filing_review as review
from backend.services.s3_professional_research import registry
from scripts.s3_requalification_pilot import REVIEW


def test_review_scope():
    book = json.loads((review.archive.ROOT / review.BOOK).read_text())
    assert set(book) == {'AAPL:US', 'MSFT:US', 'GOOG:US', 'TSLA:US'}
    goog = book['GOOG:US']
    assert goog['profile_digest'] == review.archive.digest(review.alphabet_profile())
    assert sorted(e[0] for e in goog['events'].values()) == ['144'] + ['4'] * 8
    apple = book['AAPL:US']
    assert all(apple[k] == REVIEW[k] for k in ('cik', 'known_at', 'profile_digest'))
    assert {k: (*e[:3], e[5]) for k, e in apple['events'].items()} == REVIEW['events']
    ms = list(book['MSFT:US']['events'].values())
    assert len(ms) == 27 and sum(e[0] == '4' for e in ms) == 25
    assert [e[4] for e in ms if e[0] == '8-K'] == ['5.07']


@pytest.mark.parametrize('symbol', ['AAPL:US', 'MSFT:US', 'TSLA:US'])
def test_exact_set_and_parent_replay(symbol, tmp_path, monkeypatch):
    profile = registry(True)['companies'][symbol]
    book = json.loads((review.archive.ROOT / review.BOOK).read_text())
    row = book[symbol]
    at = review.stamp(row['known_at']) + timedelta(minutes=10)
    items = row['events']
    keys = ['accessionNumber','form','filingDate','acceptanceDateTime','primaryDocument','items']
    recent = dict(zip(keys, map(list, zip(*[[k, *e[:5]] for k,e in items.items()]))))
    latest = dict(profile['latest_reviewed_filings'])
    for k, e in items.items():
        if e[0] == '8-K':
            latest['8-K'] = k
        e[5] = sha256(review.url(row['cik'], k).encode()).hexdigest()
    if symbol == 'TSLA:US':
        assert sorted(e[4] for e in items.values() if e[0] == '8-K') == ['5.07', '8.01']
        latest['8-K'] = '0001628280-26-077532'
    monkeypatch.setattr(review, 'BOOK', tmp_path/'book.json')
    review.BOOK.write_text(json.dumps(book))
    entry = {'submissions': {'fetched_at': at.isoformat()}}
    def store(body, record, path):
        (tmp_path/path).write_bytes(body)
        return dict(record, path=path)
    monkeypatch.setattr('research_v2.sec_disclosures._fetch', lambda url: (url.encode(), at.isoformat()))
    review.capture(symbol, profile, recent, entry, store, at)
    monkeypatch.setattr('research_v2.sec_disclosures._fetch', lambda url: pytest.fail('network'))
    def settle(index=recent, pointer=latest, **kw):
        return review.adjudicate(symbol, profile, index, at.isoformat(), at, pointer, **kw)
    parent = settle(root=tmp_path, entry=entry)
    assert settle(parent=parent) == parent
    with pytest.raises(ValueError):
        settle(parent=None)
    with pytest.raises(ValueError):
        settle(parent=dict(parent, review_sha256='changed'))
    with pytest.raises(ValueError):
        settle(pointer=dict(latest, **{'10-Q':'other'}), parent=parent)
    if symbol == 'TSLA:US':
        with pytest.raises(ValueError):
            settle(pointer=dict(latest, **{'8-K':'0001628280-26-077324'}), parent=parent)
    for name in keys:
        with pytest.raises(ValueError):
            settle(dict(recent, **{name: ['other', *recent[name][1:]]}), parent=parent)
    for index in ({k:v[1:] for k,v in recent.items()}, {k:v+v[:1] for k,v in recent.items()}):
        with pytest.raises(ValueError):
            settle(index, parent=parent)
    with pytest.raises(ValueError):
        review.reviewed_set(symbol, dict(profile, cik='wrong'), recent, at, at)
    with pytest.raises(ValueError):
        review.reviewed_set(symbol, dict(profile, extra=1), recent, at, at)
    with pytest.raises(ValueError):
        review.reviewed_set(symbol, profile, recent, at, at-timedelta(hours=1))
    with pytest.raises(ValueError, match='WINDOW_EXPIRED'):
        review.reviewed_set(symbol, profile, recent, at, at+timedelta(days=31))
    record = entry['reviewed_events'].pop(next(iter(items)))
    with pytest.raises(ValueError, match='ORIGINAL_REQUIRED'):
        settle(root=tmp_path, entry=entry)
    entry['reviewed_events'][next(iter(items))] = record
    (tmp_path/record['path']).write_bytes(b'tampered')
    with pytest.raises(ValueError, match='SOURCE_CLOCK_OR_IDENTITY'):
        settle(root=tmp_path, entry=entry)


def test_only_new_nvda_capture_and_explicit_replay():
    opt = dict(nvda_calendar_v1=True)
    assert current._calendar_options('NVDA:US') == current._calendar_options('NVDA:US', opt) == opt
    assert current._calendar_options('NVDA:US', {}) == current._calendar_options('TSLA:US') == {}
    with pytest.raises(ValueError):
        current._calendar_options('TSLA:US', opt)
    with pytest.raises(ValueError):
        current._calendar_options('NVDA:US', dict(nvda_calendar_v1='yes'))


def test_class_c_review_requires_exact_originals_and_replayed_parent(tmp_path, monkeypatch):
    from backend.services import s3_method_research as identity, s3_relative_value as rv
    from research_v2 import sec_disclosures as sec

    symbol = 'GOOG:US'
    profile = review.alphabet_profile()
    book = json.loads((review.archive.ROOT / review.BOOK).read_text())
    row = book[symbol]
    at = review.stamp(row['known_at']) + timedelta(minutes=2)
    keys = ['accessionNumber','form','filingDate','acceptanceDateTime','primaryDocument','items']
    items = row['events']
    recent = dict(zip(keys, map(list, zip(*[[k, *e[:5]] for k,e in items.items()]))))
    for accession, event in items.items():
        event[5] = sha256(review.url(row['cik'], accession).encode()).hexdigest()
    monkeypatch.setattr(review, 'BOOK', tmp_path/'book.json')
    review.BOOK.write_text(json.dumps(book))
    issuer = dict(cik=row['cik'], sec_ticker='GOOG', registered_tickers=row['registered_tickers'])
    monkeypatch.setattr(identity, 'identity_projection', lambda *args: (issuer, None, None))
    monkeypatch.setattr(rv, 'listed_close', lambda *args: dict(price='100'))

    def store(body, record, path):
        (tmp_path/path).write_bytes(body)
        return dict(record, path=path, sha256=sha256(body).hexdigest(), fetched_at=at.isoformat())

    def index(data):
        return store(json.dumps({'filings':{'recent':data}}).encode(),
                     dict(url='https://data.sec.gov/submissions/CIK0001652044.json'), 'sub.json')

    entry = dict(directory=store(b'{}', dict(url=sec.DIRECTORY), 'directory.json'), submissions=index(recent))
    monkeypatch.setattr(sec, '_fetch', lambda url: (url.encode(), at.isoformat()))
    review.capture(symbol, profile, recent, entry, store, at)
    monkeypatch.setattr(sec, '_fetch', lambda url: pytest.fail('network'))

    def settle(time=at, **kwargs):
        return rv.qualify_class_c_close(tmp_path, entry, symbol, profile['reviewed_at'],
                                        at-timedelta(hours=1), time, **kwargs)

    parent = settle()['event_review']
    assert len(parent['accessions']) == 9
    assert settle(refresh=True, parent=parent)['event_review'] == parent
    for bad in (None, dict(parent, review_sha256='changed')):
        with pytest.raises(ValueError):
            settle(refresh=True, parent=bad)
    with pytest.raises(ValueError, match='WINDOW_EXPIRED'):
        settle(time=at+timedelta(days=31))
    with pytest.raises(ValueError):
        settle(time=at-timedelta(hours=1))
    for data in ({k:v[1:] for k,v in recent.items()}, {k:v+v[:1] for k,v in recent.items()},
                 dict(recent, accessionNumber=['other', *recent['accessionNumber'][1:]])):
        entry['submissions'] = index(data)
        with pytest.raises(ValueError):
            settle(refresh=True, parent=parent)
    entry['submissions'] = index(recent)
    for key, value in [('sec_ticker','GOOGL'), ('cik','wrong'), ('registered_tickers',['GOOG'])]:
        with monkeypatch.context() as patch:
            patch.setitem(issuer, key, value)
            with pytest.raises(ValueError):
                settle()
    rec = entry['reviewed_events'].pop(next(iter(items)))
    with pytest.raises(ValueError, match='ORIGINAL_REQUIRED'):
        settle()
    entry['reviewed_events'][next(iter(items))] = rec
    (tmp_path/rec['path']).write_bytes(b'altered')
    with pytest.raises(ValueError, match='SOURCE_CLOCK_OR_IDENTITY'):
        settle()


def test_last_sec_only_symbol_persists_review_without_ir(tmp_path, monkeypatch):
    from backend.services import s3_professional_research as pro
    symbol = 'TSLA:US'
    profile = registry(True)['companies'][symbol]
    row = json.loads((review.archive.ROOT / review.BOOK).read_text())[symbol]
    at = review.stamp(row['known_at']) + timedelta(minutes=1)
    keys = ['accessionNumber','form','filingDate','acceptanceDateTime','primaryDocument','items']
    recent = dict(zip(keys, map(list, zip(*[[k, *e[:5]] for k,e in row['events'].items()]))))
    for accession, event in row['events'].items():
        event[5] = sha256(review.url(row['cik'], accession).encode()).hexdigest()
    monkeypatch.setattr(review, 'BOOK', tmp_path/'book.json')
    review.BOOK.write_text(json.dumps({symbol: row}))
    monkeypatch.setattr('backend.services.s3_relative_profiles.capture', lambda *args: None)
    monkeypatch.setattr('backend.services.s3_pool_capture.now', lambda: at.isoformat())
    monkeypatch.setattr(pro, 'identity_projection', lambda *a: (
        dict(cik=profile['cik'], registered_tickers=['TSLA']), None, None))
    monkeypatch.setattr(pro.sec, 'discover_filings', lambda *a: [])
    monkeypatch.setattr(pro.sec, '_fetch', lambda url: (url.encode(), at.isoformat()))
    monkeypatch.setattr(pro.official, 'fetch_current_issuer_context', lambda *a: pytest.fail('IR'))
    (tmp_path/'sub.json').write_text(json.dumps({'filings':{'recent':recent}}))
    ref = dict(path='sub.json', fetched_at=at.isoformat())
    entry = dict(directory=ref, submissions=ref, originals=[dict(url=r['url']) for r in profile['sources']])
    manifest = tmp_path/'manifest.json'
    manifest.write_text(json.dumps(dict(companies={symbol:entry}, requests=[])))
    pro.capture_context(tmp_path, [symbol], relative=True)
    saved = json.loads(manifest.read_text())
    assert len(saved['requests']) == 8
    assert saved['companies'][symbol]['reviewed_events'].keys() == row['events'].keys()
