"""Issuer-specific review of a closed set of SEC filings, never a form exemption."""
import json
from hashlib import sha256
from time import monotonic
from datetime import timedelta

from backend.services import quality_valuation_research as archive
from backend.services.market_data.evidence import stamp

BOOK = 'research_v2/s3_profiles/filing-review-v1.json'
CODE = 'backend/services/s3_filing_review.py'
REJECT = 'S3_REPRICE_NEW_FILING_REQUIRES_RESEARCH'


def alphabet_profile():
    # Pin the exact reviewed dossier and Class C economic bridge together.
    from backend.services import s3_relative_profiles, s3_multimethod
    dossier = s3_relative_profiles.registry()['companies']['GOOG:US']
    method = json.loads((archive.ROOT / s3_multimethod.BOOK).read_text())['GOOG:US']
    return dict(dossier, method_digest=archive.digest(method))


def reviewed_set(symbol, profile, recent, fetched, at):
    from backend.services.s3_relative_value import require_review_clock
    original = require_review_clock(profile['reviewed_at'], at)
    review = json.loads((archive.ROOT/BOOK).read_text()).get(symbol)
    if (not review or review['cik'] != profile['cik']
            or review['profile_digest'] != archive.digest(profile)
            or not stamp(review['known_at']) <= at
            or not original <= fetched <= at):
        raise ValueError(REJECT)
    keys = ('accessionNumber','form','filingDate','acceptanceDateTime','primaryDocument','items')
    if not all(isinstance(recent.get(k), list) for k in keys):
        raise ValueError(REJECT)
    seen = set()
    for accession, form, day, accepted, document, items in zip(*(recent[k] for k in keys), strict=True):
        filed, clock = stamp(day), stamp(accepted)
        if not filed or filed.date().isoformat()!=day or not clock or 'T' not in str(accepted) or clock>fetched:
            raise ValueError(REJECT)
        if filed.date() <= original.date() and clock <= original:
            continue
        event = review['events'].get(accession)
        if not event or event[:5] != [form,day,accepted,document,items] or accession in seen:
            raise ValueError(REJECT)
        seen.add(accession)
    if seen != review['events'].keys():
        raise ValueError(REJECT)
    return review


def url(cik, accession):
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-','')}/{accession}.txt"


def capture(symbol, profile, recent, entry, store, at):
    """Only fetch pre-reviewed originals for a matching fresh professional parent."""
    from research_v2 import sec_disclosures as sec
    try:
        review = reviewed_set(symbol,profile,recent,stamp(entry['submissions']['fetched_at']),at)
    except (ValueError,TypeError,KeyError):
        return
    existing = {row.get('url'):row for row in entry.get('originals',[]) if row.get('path')}
    records = entry['reviewed_events'] = {}
    deadline = monotonic()+20
    for accession,event in review['events'].items():
        target = url(review['cik'],accession)
        rec = existing.get(target)
        if not rec:
            if monotonic() >= deadline:
                return
            data = sec._fetch(target)
            if not data:
                return
            body, fetched = data
            rec = store(body,dict(url=target,sha256=sha256(body).hexdigest(),fetched_at=fetched,
                                  owner='SEC',status='RAW_NOT_YET_QUALIFIED'),f'review-{accession}.txt')
        if rec['sha256'] != event[5]:
            return
        records[accession] = rec


def adjudicate(symbol, profile, recent, fetched, at, latest, *, root=None, entry=None, parent=None):
    """Reprice only against a replayed parent's evidence and exactly the same index events."""
    from backend.services.s3_relative_value import check_recent_filings
    expected = dict(profile['latest_reviewed_filings'])
    try:
        check_recent_filings(recent, stamp(profile['reviewed_at']))
    except ValueError as exc:
        if str(exc) != REJECT:
            raise
    else:
        known = json.loads((archive.ROOT/BOOK).read_text()).get(symbol)
        if (parent or latest != expected or
                (known and known['profile_digest']==archive.digest(profile) and at>=stamp(known['known_at']))):
            raise ValueError(REJECT)
        return None
    review = reviewed_set(symbol,profile,recent,stamp(fetched),at)
    # Match SEC discover_filings order, independent of the review JSON key order.
    updates = [(event[1], accession) for accession, event in review['events'].items()
               if event[0] == '8-K']
    if updates:
        expected['8-K'] = max(updates)[1]
    if latest != expected:
        raise ValueError(REJECT)
    return bind_review(symbol, review, at, root=root, entry=entry, parent=parent)


def bind_review(symbol, review, at, *, root=None, entry=None, parent=None):
    from backend.services.s3_relative_value import source
    receipt = dict(version='s3.event-review.v1',symbol=symbol,known_at=review['known_at'],
                   review_sha256=archive.digest(review),accessions=sorted(review['events']))
    if root is None:
        if parent != receipt:
            raise ValueError(REJECT)
        return receipt
    for accession,event in review['events'].items():
        rec = entry.get('reviewed_events',{}).get(accession)
        if not rec or rec.get('sha256')!=event[5] or rec.get('owner')!='SEC':
            raise ValueError('S3_REVIEWED_EVENT_ORIGINAL_REQUIRED')
        source(root,rec,url(review['cik'],accession),max(stamp(event[2]),at-timedelta(days=2)),at)
    return receipt
