"""Acquire existing owner inputs before the Phase 2 decision clock is sealed."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
import re
from hashlib import sha256
from decimal import Decimal
import json
from time import monotonic

from backend.services import quality_valuation_research as archive

BTC_URL = 'https://api.exchange.coinbase.com/products/BTC-USD/candles'
BOND_BASE = 'https://www.ishares.com/gls-download/literature/fact-sheet/'
BOND_FILES = {
    'IB01': ('ib01-ishares-treasury-bond-0-1yr-ucits-etf-fund-fact-sheet-en-gb.pdf','IE00BGSF1X88'),
    'CBU3': ('csbgu3-ishares-treasury-bond-1-3yr-ucits-etf-usd-acc-b-fund-fact-sheet-en-gb.pdf','IE00B3VWN179'),
}


def bond_facts(body, symbol, fetched_at):
    from pypdf import PdfReader

    filename, isin = BOND_FILES[symbol]
    if not body.startswith(b'%PDF'):
        raise ValueError('BOND_FACTSHEET_NOT_PDF')
    text = PdfReader(BytesIO(body),strict=True).pages[0].extract_text()
    text = ' '.join(text.split())
    def one(pattern):
        matches = re.findall(pattern,text)
        if len(matches)!=1:
            raise ValueError('BOND_FACTSHEET_FIELD_UNQUALIFIED')
        return matches[0]
    if (one(r'ISIN\s*:\s*([A-Z0-9]{12})')!=isin
            or 'U.S. Dollar (Accumulating)' not in text
            or one(r'Use of Income\s*:\s*([A-Za-z]+)')!='Accumulating'):
        raise ValueError('BOND_FACTSHEET_IDENTITY_UNQUALIFIED')
    as_of = datetime.strptime(one(r'All other data as at (\d{2}-[A-Za-z]{3}-\d{4})'),'%d-%b-%Y').date()
    if not 0 <= (fetched_at.date()-as_of).days <= 45:
        raise ValueError('BOND_FACTSHEET_CLOCK_UNQUALIFIED')
    ytm = float(Decimal(one(r'Average Yield to Maturity\s*:\s*(-?\d+\.\d+)%'))/100)
    duration = float(one(r'Effective Duration\s*:\s*(\d+\.\d+)\s*yrs'))
    fee = float(Decimal(one(r'Total Expense Ratio\s*:\s*(\d+\.\d+)%'))/100)
    if not (-.1 < ytm < .3 and 0 < duration < 4 and 0 < fee < .05):
        raise ValueError('BOND_FACTSHEET_RANGE_UNQUALIFIED')
    return dict(ytm=ytm,duration=duration,fee=fee,isin=isin,currency='USD',as_of=as_of.isoformat(),
                time_precision='DATE',fetched_at=fetched_at.isoformat(),source_url=BOND_BASE+filename,
                raw_sha256=sha256(body).hexdigest())


def capture_bond(directory, symbol):
    import requests

    filename, _ = BOND_FILES[symbol]
    with requests.get(BOND_BASE+filename, allow_redirects=False, stream=True, timeout=(3, 6)) as response:
        if response.status_code!=200:
            raise ValueError('BOND_FACTSHEET_UNAVAILABLE')
        body = response.raw.read(1_500_001,decode_content=True)
        if len(body)>1_500_000:
            raise ValueError('BOND_FACTSHEET_TOO_LARGE')
    observation = bond_facts(body,symbol,utcnow())
    (directory/(symbol+'.pdf')).write_bytes(body)
    return observation


def utcnow():
    return datetime.now(timezone.utc)


def btc_close(body, fetched_at):
    """Use only the last completed UTC BTC/USD candle, with no USDT conversion."""
    end = fetched_at.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=1)
    rows = json.loads(body)
    if not isinstance(rows, list) or len(rows) > 6:
        raise ValueError('BTC_USD_RESPONSE_INVALID')
    candles = [row for row in rows if isinstance(row, list) and len(row) == 6 and row[0] == start.timestamp()]
    if len(candles) != 1:
        raise ValueError('BTC_USD_COMPLETED_DAY_UNAVAILABLE')
    from backend.services.s3_phase2.research import positive
    return dict(symbol='BTC:USD', price=positive(candles[0][4]), currency='USD',
                trading_date=start.date().isoformat(), quote_time=end.isoformat(),
                time_precision='UTC_BUCKET_END', fetched_at=fetched_at.isoformat(),
                status='AVAILABLE', freshness='RECENT_CLOSE', price_type='CLOSE', provider='coinbase',
                source_url=BTC_URL, raw_sha256=sha256(body).hexdigest())


def capture_btc(directory):
    import requests

    end = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    params = dict(granularity=86400, start=(end-timedelta(days=2)).isoformat(), end=end.isoformat())
    with requests.get(BTC_URL, params=params, allow_redirects=False, stream=True, timeout=(3, 4)) as response:
        if response.status_code != 200:
            raise ValueError('BTC_USD_HTTP_UNAVAILABLE')
        body = response.raw.read(16385, decode_content=True)
        if len(body) > 16384:
            raise ValueError('BTC_USD_RESPONSE_TOO_LARGE')
    quote = btc_close(body, utcnow())
    (directory/'btc-usd.json').write_bytes(body)
    return quote


def signed_history(root):
    from backend.services.s3_v11 import research
    from backend.services.s3_v11_entry import bundle_path
    from backend.services.s3_v11_report import reference

    ref = reference()
    history = dict(original_endpoint=research.END.isoformat(), signed_decision_at=research.ORIGIN.isoformat(),
                   professional_id=research.A_ID, signed_receipt_id=research.PRICE_RECEIPT_ID,
                   d10={k:ref['d10'][k] for k in ('artifact_id','result_sha256','count','origin')}, cards={})
    # Use the signed archive if it exists on this server; the reference contains
    # the verified historical report identity, not current valuation inputs.
    accepted_root = '0dceb77cefbd17e1e6a14e2e33dcd9b35f580450b113e83546f65fbb480330f1'
    for parent_id in (accepted_root, research.ORIGINAL_PARENT_ID):
        try:
            bundle = archive.read_bundle(bundle_path(root, parent_id))
            if bundle['artifact_id'] != parent_id:
                raise ValueError('S3_ARTIFACT_INVALID')
            result = bundle['payload']['result']
            projection = {}
            for symbol, cases in result['valuation']['triples'].items():
                projection[symbol+':US'] = dict(scope=cases['base']['scope'], quality=cases['base']['quality'],
                    cases={c:{channel:{k:case[channel].get(k) for k in ('status','annual','wealth','pv')}
                              for channel in ('M','E')} for c,case in cases.items()})
            history.pop('signed_archive_status', None)
            history.update(signed_artifact_id=parent_id, cards=projection,
                           alternatives=[{k:case[k] for k in ('symbol','alternative','M','E','scope')}
                                         for case in result['valuation']['alternatives']])
            break
        except (OSError, KeyError, ValueError):
            history['signed_archive_status'] = 'SIGNED_ARCHIVE_UNAVAILABLE_ON_HOST'
    return history


def capture(root, policy, directory):
    from backend.services.market_data.quote_service import market_quotes
    from backend.services.market_data.standalone import get_market_data
    from research_v2 import official_disclosures
    from backend.services import s3_relative_value
    from backend.services.s3_v11.research import A_ID

    started = monotonic()
    symbols = [item['quote_symbol'] for item in policy['assets'] if item['quote_symbol'] and item['id'] != 'BTC']
    symbols.append('2015:HK')
    receipt = dict(quotes={}, profiles={}, official={}, bonds={}, history=signed_history(root), calls={})
    try:
        result = market_quotes(symbols, allow_network=True)
        receipt['quotes'] = {row['symbol']:row for row in result['quotes']}
        receipt['calls']['quote_batches'] = 1
        receipt['calls']['quote_owner_elapsed_ms'] = result['elapsed_ms']
    except (ValueError, OSError):
        receipt['quote_failure'] = 'QUOTE_OWNER_UNAVAILABLE'
    receipt['calls']['etf_profile_batches'] = 1
    try:
        profiles = get_market_data(dict(data_type='etf_profile', symbols=['QQQ:US','VOO:US','SPMO:US']),
                                   allow_network=True)
        receipt['profiles'] = {row['symbol']:row for row in profiles['results'] if row['symbol']}
    except (ValueError, OSError):
        receipt['profile_failure'] = 'ETF_PROFILE_OWNER_UNAVAILABLE'

    receipt['calls']['btc_usd_requests'] = 1
    try:
        receipt['quotes']['BTC:USD'] = capture_btc(directory)
    except Exception:
        # The public endpoint may fail independently of the other data owners.
        receipt['btc_failure'] = 'BTC_USD_CLOSE_UNAVAILABLE'

    receipt['calls']['bond_factsheet_requests'] = 0
    receipt['bond_issues'] = {}
    for symbol in BOND_FILES:
        receipt['calls']['bond_factsheet_requests'] += 1
        try:
            receipt['bonds'][symbol] = capture_bond(directory,symbol)
        except Exception:
            receipt['bond_issues'][symbol] = 'ISSUER_FACTSHEET_UNAVAILABLE_OR_UNQUALIFIED'

    from backend.services.market_data.l1_valuation import read_inputs
    pdd_quote = receipt['quotes'].get('PDD:US') or {}
    pdd_inputs = read_inputs('PDD:US',pdd_quote.get('trading_date'))
    receipt['pdd_value_sources'] = {k:{n:(v.hex() if n=='original' else v) for n,v in value.items()}
                                    for k,value in pdd_inputs.items()}
    for value in receipt['pdd_value_sources'].values():
        if 'original' in value:
            value['original_hex'] = value.pop('original')

    receipt['calls']['official_disclosure_owner_calls'] = 0
    for symbol in ('LI:US','PDD:US','3690:HK'):
        receipt['calls']['official_disclosure_owner_calls'] += 1
        try:
            rows, _ = official_disclosures.collect(symbol)
            receipt['official'][symbol] = rows
        except (ValueError, OSError):
            receipt['official'][symbol] = []

    # The Phase 1 Owner validates policy, archive identity, age, filings and rights.
    # Its historical model must not be rebound to a changed ACTIVE reference.
    try:
        parent = s3_relative_value.verified_parent(root, A_ID)
        parent_payload = parent['payload']
        if parent_payload['entry_provenance']['policy_pool'] != policy['us_direct']:
            raise ValueError('S3_REPRICE_POLICY_CHANGED_REBUILD_POOL')
        age = utcnow() - datetime.fromisoformat(parent_payload['professional_context']['reviewed_at'])
        if age > s3_relative_value.MAX_REVIEW_AGE:
            raise ValueError('S3_REPRICE_REVIEW_WINDOW_EXPIRED')
        value = s3_relative_value.run(root, A_ID, policy['us_direct'])
        receipt['fixed_endpoint_professional'] = dict(
            artifact_id=value['evidence']['artifact_id'],
            decision_at=value['queried_at'], result=value['professional_result'],
            provider_counts=value['evidence'].get('execution',{}).get('provider_call_counts',{}))
    except (ValueError, KeyError, OSError) as error:
        known = {'S3_REPRICE_POLICY_CHANGED_REBUILD_POOL','S3_REPRICE_REVIEW_WINDOW_EXPIRED'}
        receipt['fixed_endpoint_status'] = str(error) if str(error) in known else 'S3_PROFESSIONAL_PARENT_UNAVAILABLE'
    receipt['calls']['model_calls'] = 0
    receipt['calls']['full_peer_calls'] = 0
    receipt['calls']['elapsed_seconds'] = round(monotonic()-started, 3)
    receipt['calls']['provider_transport_count'] = None
    return receipt
