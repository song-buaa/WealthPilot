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
    assert set(book) == {'AAPL:US', 'MSFT:US'}
    apple = book['AAPL:US']
    assert all(apple[k] == REVIEW[k] for k in ('cik', 'known_at', 'profile_digest'))
    assert {k: (*e[:3], e[5]) for k, e in apple['events'].items()} == REVIEW['events']
    ms = list(book['MSFT:US']['events'].values())
    assert len(ms) == 27 and sum(e[0] == '4' for e in ms) == 25
    assert [e[4] for e in ms if e[0] == '8-K'] == ['5.07']


@pytest.mark.parametrize('symbol', ['AAPL:US', 'MSFT:US'])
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
