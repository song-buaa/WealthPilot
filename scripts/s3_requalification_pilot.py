"""One-symbol offline T2 adjudication. No production archive, network or rank."""
import argparse
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.services import quality_valuation_research as archive
from backend.services import s3_professional_research as owner
from backend.services import s3_relative_profiles as profiles
from backend.services import s3_relative_value as relative
from backend.services import s3_operating_research as operating
from backend.services.market_data.evidence import stamp

# Individually reviewed secondary sales, not a Form 4 exemption. Review is
# separate from the operating clock and never resets its 30-day limit.
REVIEW = {
    'symbol': 'AAPL:US', 'cik': '0000320193',
    'operating_review': '2026-11-27T23:21:27.486755+00:00',
    'known_at': '2026-12-14T08:49:31.698266+00:00',
    'profile_digest': 'cbaee50d64c7392237b3fa87e90c5ca47fd0653292fb1a7d42555c3882a0cdca',
    'events': {
        '0001140361-26-047716': ('4','2026-12-10','2026-12-10T23:30:25.000Z','b101fa4ba0c0b52af4c9e1d357411d5a7c12b469ddc44c6757d0e609e18c13e1'),
        '0001140361-26-046868': ('4','2026-12-03','2026-12-03T23:35:15.000Z','6a82547eeb83163490ddf5dad13538671276a4eaf93e6334843aa6137236486c'),
        '0001140361-26-046128': ('4','2026-11-30','2026-11-30T23:30:38.000Z','54d37191cad1cc01902ee528c58213532b153b9e6bc541067bac1b49d973d65f'),
    },
}


def verify_events(root, recent, symbol, reviewed, at):
    original = relative.require_review_clock(reviewed['reviewed_at'], at)
    if (symbol != REVIEW['symbol'] or reviewed['cik'] != REVIEW['cik']
            or original != stamp(REVIEW['operating_review']) or at < stamp(REVIEW['known_at'])):
        raise ValueError('REVIEW_NOT_APPLICABLE')
    seen = set()
    if not recent.get('accessionNumber'):
        raise ValueError('INCOMPLETE_EVENT_HISTORY')
    keys = ('accessionNumber','form','filingDate','acceptanceDateTime')
    for accession, form, day, accepted in zip(*(recent[k] for k in keys), strict=True):
        filed, clock = stamp(day), stamp(accepted)
        if not filed or not clock or 'T' not in accepted or clock > at or filed.date() > at.date():
            raise ValueError('EVENT_CLOCK_REJECTED')
        if filed.date() <= original.date() and clock <= original:
            continue
        item = REVIEW['events'].get(accession)
        if not item or item[:3] != (form,day,accepted) or accession in seen:
            raise ValueError('UNREVIEWED_EVENT')
        if archive.file_hash(archive.safe_file(root, accession+'.txt')) != item[3]:
            raise ValueError('EVENT_HASH_MISMATCH')
        seen.add(accession)
    if seen != REVIEW['events'].keys():
        raise ValueError('INCOMPLETE_EVENT_HISTORY')


def run(root, at):
    symbol = REVIEW['symbol']
    reviewed = owner.registry(relative=True)['companies'][symbol]
    if archive.digest(reviewed) != REVIEW['profile_digest']:
        raise ValueError('OPERATING_PROFILE_CHANGED')
    manifest = archive._load(root, 'manifest.json')
    entry = manifest['companies'][symbol]
    earliest = at - timedelta(days=2)
    directory = relative.source(root, entry['directory'], owner.sec.DIRECTORY, earliest, at)
    sub = relative.source(root, entry['submissions'],
                          'https://data.sec.gov/submissions/CIK'+reviewed['cik']+'.json', earliest, at)
    issuer, _, _ = owner.identity_projection(symbol, directory, sub)
    if issuer['cik'] != reviewed['cik'] or issuer['registered_tickers'] != [symbol[:-3]]:
        raise ValueError('ISSUER_CHANGED')
    submissions = json.loads(sub[0])
    recent = submissions['filings']['recent']
    verify_events(root, recent, symbol, reviewed, at)
    if any(stamp(clock)>stamp(sub[1]) for clock in recent['acceptanceDateTime']):
        raise ValueError('INDEX_BEFORE_ACCEPTANCE')
    filings = owner.sec.discover_filings(issuer, submissions)
    latest = {form:next((f['accession'] for f in filings if f['form']==form),None)
              for form in reviewed['latest_reviewed_filings']}
    if latest != reviewed['latest_reviewed_filings']:
        raise ValueError('FINANCIAL_FILINGS_CHANGED')
    req = dict(pool_id='s3_t2',pool_version='v1',purpose='Offline single issuer event qualification',
               decision_at=at.isoformat(), companies={symbol:None},
               source_manifest_sha256=archive.file_hash(root/'manifest.json'))
    parent, files = operating.pool.make_bundle(root, req)
    p = parent['payload']
    card = p['result']['cards'][0]
    if card['comparison_status'] != 'COMPARABLE':
        raise ValueError(card.get('failure_reason') or 'PARENT_REJECTED')
    relative.listed_close(root,entry,symbol,card['price_qualification']['eps_interval_start'],earliest,at)
    signature = owner.signature(owner.operating_bridge(p['assessments'][symbol]))
    if signature != owner.expected_signature(reviewed['financial_signature']):
        raise ValueError('FINANCIAL_WINDOW_CHANGED')
    quality = profiles.quality_cards(root,manifest,req['decision_at'],{'companies':{symbol:profiles.registry()['companies'][symbol]},'version':profiles.VERSION})
    if quality[symbol]['status'] != 'EVIDENCE_BOUND_RESEARCH_JUDGMENTS_NOT_VALUATION_QUALIFICATION':
        raise ValueError('QUALITY_REJECTED')
    notes, proofs = [], []
    for src in reviewed['sources']:
        ir = src['role']=='OFFICIAL_IR_CONTEXT'
        rows = manifest['requests'] if ir else entry['originals']
        rec = next(r for r in reversed(rows) if r.get('url')==src['url'] and r.get('path'))
        body, fetched = relative.source(root,rec,src['url'],earliest,at)
        if ir:
            proof = owner.official.verify_current_issuer_context(body,rec,issuer,req['decision_at'])
            if owner.official.research_context_fingerprint(body,issuer['cik']) != src['visible_context_sha256']:
                raise ValueError('IR_CHANGED')
        else:
            filing = next(f for f in filings if f['full_url']==src['url'])
            proof = owner.sec.verify_filing_envelope((body,fetched),issuer,filing)
            if not proof or rec['sha256'] != src['sha256']:
                raise ValueError('SOURCE_CHANGED')
        proofs.append(proof)
        notes.append(dict(path=rec['path'],url=rec['url'],sha256=rec['sha256'],begin=0,end=len(body),
                          excerpt_sha256=rec['sha256'],summary=src['summary'],role=src['role']))
    profile = deepcopy(reviewed['profile'])
    profile['source_notes'] = notes
    facts = card['quality']['financial_inputs']['facts']
    for name, fields in dict(revenue=['revenue'],operating_margin=['revenue','operating_income'],
                             conversion=['net_income','operating_income'],shares=['diluted_shares','sbc','repurchases'],
                             terminal_pe=['revenue','operating_income','net_income']).items():
        profile['notes'][name]['evidence_refs'] = sorted({ref for f in facts if f['field'] in fields for ref in f['evidence_refs']})
    dossier = dict(version='s3-p2.research-dossier.v1',parent_artifact_id=parent['artifact_id'],
                   research_recorded_at=req['decision_at'],companies={symbol:profile})
    context = dict(profile_version=profiles.VERSION,relative_policy=True,quality_dossier=quality,failures={},companies={symbol:dict(
        reviewed_at=reviewed['reviewed_at'],evidence=proofs)},annual_eps_snapshots={symbol:reviewed['annual_eps_snapshots']})
    with TemporaryDirectory() as tmp:
        saved = archive.save_bundle(Path(tmp),parent,files)
        result,_ = operating.make_bundle(saved/'bundle.json',dossier,professional_context=context,_frozen_owner=True)
    candidate = result['payload']['result']['cards'][0]
    if not candidate.get('scenarios'):
        raise ValueError(candidate.get('failure_reason') or 'MODEL_REJECTED')
    return dict(price=card['cross_checks']['observed_price']['values']['observed_price'],
                operating_review=reviewed['reviewed_at'], evidence_cutoff=sub[1],
                source_digest=entry['submissions']['sha256'], review_only=True, execution_authorized=False,
                scope='OFFLINE_REVIEW_ONLY_NOT_PRODUCTION',symbol=symbol,review=REVIEW,
                assessment_at=at.isoformat(),endpoint=relative.endpoint(at).isoformat(),
                signature=signature,source_manifest_sha256=req['source_manifest_sha256'],
                method_files=result['payload']['method_files'],pilot_sha256=archive.file_hash(Path(__file__)),
                holder_scope=candidate['holder_return_scope'],scenarios=candidate['scenarios'],
                blockers=candidate.get('research_method_blockers'),cash=candidate.get('cash_return_contract'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('assessment_at')
    args = parser.parse_args()
    print(json.dumps(run(args.root,stamp(args.assessment_at)),sort_keys=True,ensure_ascii=False))
