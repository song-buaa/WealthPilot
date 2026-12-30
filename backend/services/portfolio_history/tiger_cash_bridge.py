"""Private SEC ledger cash bridge; booking clocks are conditional observations."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re

from .broker_reference import NEW_YORK, _instant, _ledger_day, _read
from .daily_state import BJT
from .period_estimates import owner_digest
from .sources import dumps, number
from .tiger_ledger import _project, _pairs


def _receipt(path, owner):
    outer = json.loads(_read(path))
    digest = sha256(outer['payload'].encode()).hexdigest()
    data = json.loads(outer['payload'], parse_float=Decimal)
    if digest != outer['sha256'] or data['owner'] != owner:
        raise ValueError('TIGER_CASH_RECEIPT_UNVERIFIED')
    return data, digest


def _validate_page(rows, start, end):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError('TIGER_CASH_PAGE_UNVERIFIED')
    seen = set()
    for row in rows:
        key = row['id']
        if (not isinstance(key, str) or not key or key in seen or row['seg_type'] != 'SEC'
                or row['page'] != 1 or row['page_count'] != 1 or row['item_count'] != len(rows)
                or not start <= _ledger_day(row['business_date']) <= end):
            raise ValueError('TIGER_CASH_PAGE_UNVERIFIED')
        seen.add(key)


def _stable(row):
    # SEC timestamp changes when the same booking is retrieved again; updated_at
    # is the booking clock and must still agree across complete pages.
    return {k: row.get(k) for k in ('id', 'seg_type', 'business_date', 'type',
                                    'currency', 'amount', 'updated_at', 'desc', 'contract_name', 'account', 'account_id')}


def _coverage(folder, owner, native, required, closing_at, *, candidate=None):
    """Reconcile the same complete SEC pages before and after a supplemental read."""
    coverage, found, evidence = set(), {}, set()
    pages = sorted(Path(folder).glob(f'tiger-sec-{owner}-*.json'))
    pages += sorted(Path(folder).glob(f'tiger-sec-window-{owner}-*.json'))
    pages += sorted(Path(folder).glob(f'tiger-sec-close-{owner}-*.json'))
    verified = []
    for path in pages:
        data, digest = _receipt(path, owner)
        fetched = datetime.fromisoformat(data['fetched_at'])
        if fetched.utcoffset() is None:
            raise ValueError('TIGER_CASH_FETCH_CLOCK_UNVERIFIED')
        verified.append((fetched, path, data, digest))
    if candidate:
        path, data = candidate
        data = json.loads(dumps(data), parse_float=Decimal)  # identical precision as the receipt reader
        verified.append((datetime.fromisoformat(data["fetched_at"]), path, data, None))
    for fetched, path, data, digest in sorted(verified, key=lambda entry: entry[0]):
        last = date.fromisoformat(data['end'])
        first = date.fromisoformat(data['start']) if 'start' in data else last-timedelta(days=13)
        expected = (f'tiger-sec-window-{owner}-{first.isoformat()}-{last.isoformat()}.json' if 'start' in data
                    else f'tiger-sec-{owner}-{last.isoformat()}.json')
        if path.name.startswith("tiger-sec-close-"):
            issued = datetime.fromisoformat(data["issued_at"])
            expected = f'tiger-sec-close-{owner}-{(last+timedelta(days=1)).isoformat()}.json'
            if (issued.utcoffset() is None or first > last
                    or issued.astimezone(BJT).date() != last+timedelta(days=1)
                    or not issued <= fetched < datetime.combine(last+timedelta(days=1), time(6), BJT)
                    or any(_instant(r['updated_at'], milliseconds=True) > fetched for r in data['rows'])):
                raise ValueError("TIGER_SEC_CLOSE_CLOCK_CONFLICT")
        if path.name != expected or first > last or last-first > timedelta(days=13):
            raise ValueError('TIGER_CASH_WINDOW_UNVERIFIED')
        covered = {d for d in required if first <= d <= last and fetched >= min(
            closing_at, datetime.combine(d + timedelta(days=1), time.min, NEW_YORK))}
        if not covered:
            continue
        _validate_page(data['rows'], first, last)
        rows = {row['id']: row for row in data['rows'] if _ledger_day(row['business_date']) in covered}
        if any(str(row[k]) != native for row in data["rows"] for k in ('account','account_id') if k in row):
            raise ValueError('TIGER_CASH_OWNER_UNVERIFIED')
        # A later complete overlapping page cannot silently lose or alter a row.
        if any(_ledger_day(row['business_date']) in covered and
               (key not in rows or _stable(rows[key]) != _stable(row)) for key, (row, _) in found.items()):
            raise ValueError('TIGER_CASH_PAGE_CONFLICT')
        for key, row in rows.items():
            if key in found and _stable(found[key][0]) != _stable(row):
                raise ValueError('TIGER_CASH_PAGE_CONFLICT')
            found.setdefault(key, (row, digest))
        evidence.add(digest); coverage |= covered
    return coverage, found, evidence


def read_tiger_cash_bridge(folder, portfolio_id, account_ref, aliases, opening_at, closing_at):
    """Read reconciled private pages covering both possible source date labels.

    The whole result remains conditional, even if the caller closes its observed
    quantity and cash bridge. Funding corroborates principal, not all activity.
    """
    if opening_at.utcoffset() is None or closing_at.utcoffset() is None or not 0 < (closing_at-opening_at).days+1 <= 367 or closing_at <= opening_at:
        return None
    native = [a for (src, a), refs in aliases.items() if src == 'TIGER' and refs == {account_ref}]
    if len(native) != 1 or any(account_ref in refs and refs != {account_ref} for (src, _), refs in aliases.items() if src == 'TIGER'):
        return None
    owner = owner_digest(portfolio_id, 'TIGER', native[0], account_ref)
    start = min(opening_at.astimezone(z).date() for z in (BJT, NEW_YORK))
    end = max(closing_at.astimezone(z).date() for z in (BJT, NEW_YORK))
    required = {start+timedelta(days=i) for i in range((end-start).days+1)}
    try:
        coverage, found, evidence = _coverage(folder, owner, native[0], required, closing_at)
        if coverage != required:
            return None
        selected = []
        for row, digest in found.values():
            stamp = _instant(row['updated_at'], milliseconds=True)
            if opening_at < stamp <= closing_at:
                selected.append((row, _project(row, owner, account_ref, digest)))
        _pairs(selected, owner)
        funding = {}
        for path in sorted(Path(folder).glob(f'tiger-funding-{owner}-*.json')):
            data, digest = _receipt(path, owner)
            if path.name != f'tiger-funding-{owner}-{data["day"]}.json':
                raise ValueError('TIGER_CASH_FUNDING_UNVERIFIED')
            for row in data['rows']:
                stamp = _instant(row['updated_at'], milliseconds=True)
                if opening_at < stamp <= closing_at:
                    key = str(row['id'])
                    if not key or key in funding and funding[key][0] != row:
                        raise ValueError('TIGER_CASH_FUNDING_CONFLICT')
                    funding.setdefault(key, (row, digest))
        changes, principal, unknown, items = defaultdict(Decimal), [], [], []
        used = set()
        for row, item in selected:
            amount = Decimal(item['amount']); kind = item['kind']; stamp = _instant(row['updated_at'], milliseconds=True)
            if kind == 'UNKNOWN' and row['type'] == '交易' and amount < 0 and re.fullmatch(r'买入-[A-Z][A-Z0-9.]{0,14}', row.get('desc') or ''):
                kind = 'BUY_DEBIT'
                item['symbol'] = row['desc'].split('-', 1)[1]
            elif kind == 'UNKNOWN' and row['type'] in {'平台费','结算费','佣金','证监会费','交易费'} and amount < 0 and re.fullmatch(r'买入-[A-Z][A-Z0-9.]{0,14}', row.get('desc') or ''):
                kind = 'FEE'
                item['symbol'] = row['desc'].split('-', 1)[1]
            if kind == 'UNKNOWN' or kind == 'FX_LEG' and not item['fx_pair_ref']:
                unknown.append(item['event_ref'])
            if kind == 'CASH_TRANSFER':
                matches = [(key, record, digest) for key, (record, digest) in funding.items()
                           if record.get('completed_status') is True and record.get('type_desc') == row['type']
                           and record['currency'] == row['currency'] and number(record['amount']) == item['amount']
                           and record['updated_at'] == row['updated_at'] and _ledger_day(record['business_date']) == _ledger_day(row['business_date'])]
                if len(matches) != 1 or matches[0][0] in used:
                    unknown.append(item['event_ref'])
                else:
                    key, record, digest = matches[0]; used.add(key); evidence.add(digest)
                    from .tiger_hsbc import _outgoing, _compatible
                    route = "HSBC_ONE" if _outgoing(row) and _compatible(row,record) else None
                    principal.append(dict(counterparty_route=route, event_ref=sha256(dumps([owner,'funding',key]).encode()).hexdigest(),
                                          business_date=stamp.astimezone(BJT).date().isoformat(),
                                          source_business_date=item['source_business_date'], currency=item['currency'],
                                          amount=item['amount'], observed_at=stamp.isoformat(), transfer_scope='UNKNOWN',
                                          funding_sha256=digest, ledger_sha256=item['source_sha256']))
            changes[item['currency']] += amount
            items.append(dict(item, kind=kind, booked_at=stamp.isoformat()))
        if any(record.get('completed_status') is True and key not in used for key,(record,_) in funding.items()):
            unknown.append('TIGER_FUNDING_NOT_MATCHED_TO_LEDGER')
        return dict(cash_changes=dict(changes), principal=principal, entries=items,
                    evidence_sha256=sorted(evidence), unresolved=sorted(set(unknown)),
                    source_date_start=start.isoformat(),source_date_end=end.isoformat(),
                    quality='REFERENCE_PARTIAL', coverage='OBSERVED_BOOKING_CLOCK_ONLY')
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, OverflowError):
        return None
