"""Trade evidence for the V2 report, independent of period return eligibility."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from .daily_state import BJT
from .period_inputs import _canonical_symbol, _opaque
from .query import history_account_ref, query
from .sources import MAX_EVENTS, MAX_REPORT, number, timestamp
from .weekly_returns import boundary

BROKERS = {'IBKR': 'ibkr', 'TIGER': 'tiger', 'GUOJIN': 'guojin', 'BINANCE_SPOT': 'binance'}


def _instant(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(timezone.utc) if stamp.utcoffset() is not None else None
    except ValueError:
        return None


def _covers(intervals, start, end):
    cursor = start
    for left, right in sorted(intervals):
        if left <= cursor < right:
            cursor = right
    return cursor >= end


def _realized(item, moving_pnl):
    if item['side'] != 'SELL':
        return None
    if (item.get('broker_realized_pnl') is not None and item.get('broker') == 'ibkr'
            and any(proof['source'] == 'ibkr_flex' for proof in item.get('evidence_sources', []))
            and (item.get('source') == 'ibkr_flex' or item.get('field_evidence', {}).get('broker_realized_pnl'))):
        return {'amount': item['broker_realized_pnl'], 'currency': item['currency'],
                'status': 'FACT', 'basis': 'BROKER_REPORTED_REALIZED_PNL', 'fee_treatment': 'AS_REPORTED'}
    if moving_pnl is not None:
        return {'amount': moving_pnl, 'currency': item['currency'], 'status': 'ESTIMATED',
                'basis': 'SYSTEM_MOVING_WEIGHTED_AVERAGE', 'fee_treatment': 'KNOWN_TRADE_FEES_INCLUDED'}
    return {'amount': None, 'currency': item['currency'], 'status': 'UNKNOWN', 'basis': 'COST_OR_COVERAGE_UNPROVEN'}


def _flex_quote(folder, native_account, item, cache):
    """Use the exact already-archived Activity Flex receipt; never refresh or import."""
    if folder is None or item.get('broker') != 'ibkr' or not native_account:
        return None
    from app.shared_sqlite import private_file
    amounts = set()
    for proof in item.get('evidence_sources', []):
        digest = proof.get('source_sha256')
        if proof.get('source') != 'ibkr_flex' or not re.fullmatch(r'[0-9a-f]{64}', digest or ''):
            continue
        if digest not in cache:
            try:
                path = private_file(Path(folder).parent / 'data/ibkr-flex-private' / (digest + '.xml'), mode=0o600)
                if path.stat().st_size > MAX_REPORT:
                    continue
                data = path.read_bytes()
                if sha256(data).hexdigest() != digest or b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
                    continue
                cache[digest] = ET.fromstring(data)
            except (OSError, ValueError, RuntimeError, ET.ParseError):
                continue
        for statement in cache[digest].iter('FlexStatement'):
            if statement.get('accountId') != native_account:
                continue
            for row in statement.iter('Trade'):
                if (row.get('ibExecID') != item.get('external_id') or row.get('accountId', native_account) != native_account
                        or row.get('levelOfDetail', '').upper() != 'EXECUTION' or row.get('buySell') != item.get('side')
                        or row.get('currency') != item.get('currency') or not row.get('tradeMoney')
                        or any(row.get(k) not in (None, '', '0') for k in ('origTradeID', 'origOrderID'))
                        or row.get('transactionType', 'ExchTrade') not in {'ExchTrade', 'Trade'}):
                    continue
                try:
                    if (abs(Decimal(row.get('quantity'))) != Decimal(item['quantity'])
                            or Decimal(row.get('tradePrice')) != Decimal(item['price'])
                            or Decimal(row.get('multiplier') or '1') != Decimal(item['multiplier'])
                            or timestamp(row.get('dateTime'), item.get('source_time_evidence', {}).get(proof.get('import_id'), {}).get('source_timezone') or 'America/New_York') != timestamp(item['executed_at'])):
                        continue
                    amounts.add(number(abs(Decimal(row.get('tradeMoney')))))
                except (ValueError, TypeError, InvalidOperation):
                    continue
    return next(iter(amounts)) if len(amounts) == 1 else None


def _trade(event, item, pnl, reported_quote=None):
    when = _instant(event.get('event_at'))
    currency = event.get('currency')
    quantity, price = event.get('quantity'), event.get('price')
    multiplier = event.get('multiplier')
    if quantity is not None and price is not None and multiplier is not None:
        gross = number(abs(Decimal(str(quantity)) * Decimal(str(price)) * Decimal(str(multiplier))))
    else:
        gross = None
    actual_quote = item.get('quote_quantity') if item.get('source_channel') == 'binance_spot' else reported_quote
    return {'event_ref': event['event_ref'], 'source_event_id': event.get('source_event_id'),
            'source': event['source_type'], 'account_ref': event['account_ref'],
            'instrument_ref': event.get('instrument_ref'), 'symbol': event.get('symbol') or item.get('symbol'),
            'direction': event.get('direction'), 'quantity': quantity, 'price': price, 'multiplier': multiplier,
            'currency': currency, 'gross_calculated_amount': gross,
            'source_reported_quote_amount': actual_quote, 'quote_currency': (item.get('quote_asset') or currency) if actual_quote is not None else None,
            'gross_vs_reported_difference': number(Decimal(gross) - Decimal(actual_quote)) if gross is not None and actual_quote is not None else None,
            'amount_basis': 'BROKER_REPORTED_QUOTE' if actual_quote is not None else 'CALCULATED_GROSS_NOT_SETTLEMENT' if gross is not None else 'UNKNOWN',
            'broker_execution_id': item.get('source_trade_id') or item.get('external_id'),
            'source_amount_currency': currency, 'cost_basis_broker_reported': item.get('broker_cost_basis'),
            'fx_reference': item.get('fx') if item.get('fx') and item['fx'].get('rate_date') == item.get('fx_date') else None,
            'source_time_raw': item.get('source_time_raw') or event.get('source_time_raw'),
            'source_timezone': item.get('source_timezone') or event.get('source_timezone'),
            'source_local_date': item.get('source_local_date'), 'time_precision': event.get('date_precision'),
            'executed_at_utc': when.isoformat() if when else None,
            'executed_at_bjt': when.astimezone(BJT).isoformat() if when else None,
            'business_date': event.get('business_date'), 'commission': event.get('commission'),
            'commission_currency': event.get('commission_currency'), 'taxes': event.get('taxes'),
            'fees_status': 'KNOWN' if event.get('commission') is not None and event.get('commission_currency') and event.get('taxes') is not None else 'PARTIAL',
            'source_ref': event.get('source_ref'), 'evidence_refs': event.get('evidence_refs') or [event.get('evidence_ref')],
            'source_sha256': sorted({proof['source_sha256'] for proof in item.get('evidence_sources', [])}),
            'realized_pnl': _realized({**item, 'side': event.get('direction'), 'currency': currency}, pnl),
            'buy_since_fill_pnl': {'status': 'UNKNOWN', 'amount': None, 'reason': 'HISTORICAL_RETENTION_OR_PRICE_UNPROVEN'} if event.get('direction') == 'BUY' else None}


def _buy_marks(trades, raw, complete_accounts, cutoff):
    if raw.closing_boundary is None:
        return
    for group in raw.closing_boundary.payload.sources:
        for account in group.accounts:
            if account.account_ref not in complete_accounts or account.coverage != 'COMPLETE':
                continue
            rows = [r for r in trades if r['account_ref'] == account.account_ref]
            for row in rows:
                if row['direction'] != 'BUY' or not row['instrument_ref'] or not row['executed_at_utc']:
                    continue
                instrument = row['instrument_ref']
                same = [r for r in rows if r['instrument_ref'] == instrument]
                if any(r['direction'] != 'BUY' or not r['executed_at_utc'] or r['quantity'] is None or str(r['multiplier']) != '1' for r in same):
                    continue
                if any(e.account_ref == account.account_ref and e.kind in {'SECURITY_TRANSFER', 'CORPORATE_ACTION', 'SCOPE_CHANGE', 'RECLASSIFICATION'} for e in raw.events):
                    continue
                matches = [c for c in account.components if c.kind == 'SECURITY' and c.instrument_ref == instrument]
                if len(matches) != 1:
                    continue
                mark = matches[0]
                price_at, quantity_at = _instant(mark.price_at), _instant(mark.effective_at)
                if (mark.quality != 'FACT' or mark.currency != row['currency'] or mark.quantity is None
                        or mark.native_market_value is None or mark.quantity <= 0 or not price_at or not quantity_at
                        or not max(_instant(r['executed_at_utc']) for r in same) <= min(price_at, quantity_at)
                        or max(price_at, quantity_at) >= cutoff or not mark.source_ref or row['price'] is None
                        or sum(Decimal(str(r['quantity'])) for r in same) > mark.quantity
                        or any(r['commission_currency'] not in {None, r['currency']} for r in same)):
                    continue
                gain = (mark.native_market_value / mark.quantity - Decimal(str(row['price']))) * Decimal(str(row['quantity']))
                row['buy_since_fill_pnl'] = {'status': 'ESTIMATED', 'amount': number(gain), 'currency': row['currency'],
                    'basis': 'RETAINED_QUANTITY_GROSS_PRICE_CHANGE_EXCLUDING_FEES', 'price_at': mark.price_at,
                    'source_ref': mark.source_ref, 'component_ref': mark.component_ref}


def project(session, pid, raw, document, start, end, aliases, *, folder=None):
    left, right = boundary(start), boundary(end)
    try:
        history = query(session, pid, start=left.isoformat(), end=right.isoformat(), limit=MAX_EVENTS,
                        at=right, include_execution_pnl=True)
    except ValueError as exc:
        if str(exc) != 'HISTORY_QUERY_LIMIT':
            raise
        history = dict(items=[], coverage=[], attribution=[], uncertain_events=[], issues=['HISTORY_QUERY_LIMIT'])
    mapping = {history_account_ref(pid, BROKERS[source], native): (source, next(iter(refs)))
               for (source, native), refs in aliases.items() if source in BROKERS and len(refs) == 1}
    native_accounts = {history_account_ref(pid, BROKERS[source], native): native for (source, native), refs in aliases.items() if source in BROKERS and len(refs) == 1}
    cache = {}
    items = {}
    for item in history['items']:
        owner = mapping.get(item['account_ref'])
        if owner and item['kind'] == 'EXECUTION':
            items[_opaque(*owner, item['external_id'])] = item
    pnl = {(group['account_ref'], key): value for group in history['attribution']
           for key, value in group.get('execution_pnl', {}).items()}
    trades, uncertain = [], []
    seen = set()
    for event in document.get('events', []):
        if event['kind'] != 'EXECUTION' or event.get('source_type') not in BROKERS:
            continue
        if event['quality'] != 'FACT' or event.get('direction') not in {'BUY', 'SELL'}:
            items.pop(event.get('source_event_id'), None)
            seen.add((event['source_type'], event['account_ref'], event.get('source_event_id')))
            uncertain.append({'source': event['source_type'], 'event_ref': event['event_ref'], 'reason': 'EXECUTION_TIME_OR_FACT_UNPROVEN'})
            continue
        identity = (event['source_type'], event['account_ref'], event.get('source_event_id') or event['event_ref'])
        if identity in seen:
            uncertain.append({'source': event['source_type'], 'event_ref': event['event_ref'], 'reason': 'EXECUTION_DUPLICATE_ID_REQUIRES_REVIEW'})
            continue
        seen.add(identity)
        item = items.pop(event.get('source_event_id'), {})
        trades.append(_trade(event, item, pnl.get((item.get('account_ref'), item.get('external_id'))),
                             _flex_quote(folder, native_accounts.get(item.get('account_ref')), item, cache)))
    # A confirmed historical fill can exist before the first common daily boundary.
    # The original history reader already verified its broker account and window.
    # Retain that fact separately when the period calculation has no eligible roster.
    for key, item in items.items():
        source, account = mapping[item['account_ref']]
        seen.add((source, account, key))
        when = _instant(item.get('executed_at')) if item.get('time_precision') == 'instant' else None
        if not when or not left <= when < right or item.get('side') not in {'BUY', 'SELL'}:
            uncertain.append({'source': source, 'reason': 'PERIOD_EXECUTION_IDENTITY_OR_TIME_UNPROVEN'})
            continue
        event = {**item, 'source_type': source, 'account_ref': account, 'event_ref': _opaque(source, account, 'EXECUTION', item['external_id']),
                 'source_event_id': key, 'direction': item['side'], 'instrument_ref': _canonical_symbol(item.get('symbol')),
                 'business_date': when.astimezone(BJT).date().isoformat(), 'event_at': when.isoformat(), 'date_precision': 'INSTANT',
                 'evidence_refs': [proof['import_id'] for proof in item['evidence_sources']], 'source_ref': item['evidence_sources'][0]['import_id'] if item['evidence_sources'] else None}
        trade = _trade(event, item, pnl.get((item['account_ref'], item['external_id'])),
                       _flex_quote(folder, native_accounts.get(item['account_ref']), item, cache))
        trade['basis'] = 'BOUND_HISTORY_FACT_INDEPENDENT_OF_PERIOD_ROSTER'
        trades.append(trade)
    from .tiger_transactions import read_executions
    for event, item in read_executions(folder, pid, aliases, start, end):
        identity = ('TIGER', event['account_ref'], event['source_event_id'])
        if identity in seen:
            continue  # A formal event already owns the broker execution.
        seen.add(identity)
        trade = _trade(event, item, None, item['quote_quantity'])
        trade['basis'] = 'BOUND_BROKER_TRANSACTIONS_PARTIAL'
        trades.append(trade)
    for row in history['uncertain_events']:
        if row['kind'] == 'EXECUTION' and row['account_ref'] in mapping:
            uncertain.append({'source': mapping[row['account_ref']][0], 'reason': row['reason_code']})
    coverage, complete_accounts = [], set()
    for source in raw.sources:
        name = source.source
        if name not in BROKERS:
            coverage.append({'source': name, 'status': 'NOT_APPLICABLE', 'known_execution_count': 0, 'no_execution_confirmed': None})
            continue
        refs = {a.account_ref for a in source.accounts}
        observed_refs = refs | {r['account_ref'] for r in trades if r['source'] == name}
        proofs = []
        intervals = {ref: [] for ref in refs}
        retention_intervals = {ref: [] for ref in refs}
        for row in history['coverage']:
            owner = mapping.get(row['account_ref'])
            if not owner or owner[0] != name or owner[1] not in observed_refs:
                continue
            a, b = _instant(row['coverage_start']), _instant(row['coverage_end'])
            complete = bool(row['complete_executions'] and row['scope'] == 'account')
            proofs.append({'account_ref': owner[1], 'source': row['source'], 'source_sha256': row['source_sha256'],
                           'start': row['coverage_start'], 'end': row['coverage_end'], 'complete_executions': complete,
                           'source_ref': row.get('import_id'), 'imported_at': row.get('imported_at'), 'issues': row.get('issues', [])})
            if complete and a and b and owner[1] in intervals:
                intervals[owner[1]].append((a, b))
        for interval in source.intervals:
            complete = interval.coverage == 'COMPLETE' and 'EXECUTION' in interval.complete_kinds and interval.instrument_ref is None
            proofs.append({'account_ref': interval.account_ref, 'source': interval.source_channel,
                           'source_ref': interval.source_ref, 'source_sha256': interval.source_sha256,
                           'start': interval.start_at.isoformat(), 'end': interval.end_at.isoformat(), 'complete_executions': complete})
            if complete and interval.account_ref in intervals:
                intervals[interval.account_ref].append((interval.start_at, interval.end_at))
                if {'SECURITY_TRANSFER', 'CORPORATE_ACTION', 'SCOPE_CHANGE'} <= set(interval.complete_kinds):
                    retention_intervals[interval.account_ref].append((interval.start_at, interval.end_at))
        count = sum(r['source'] == name for r in trades)
        complete = (bool(refs) and source.identity_coverage == 'COMPLETE' and not history.get('next_offset')
                    and not any(r['source'] == name for r in uncertain)
                    and not any(r['source'] == name and r.get('basis') == 'BOUND_BROKER_TRANSACTIONS_PARTIAL'
                                for r in trades)
                    and not {'HISTORY_OWNER_UNPROVEN', 'HISTORY_QUERY_LIMIT', 'HISTORY_SCHEMA_NOT_AVAILABLE'} & set(history['issues'])
                    and observed_refs == refs and all(_covers(intervals[ref], left, right) for ref in refs))
        if complete:
            complete_accounts.update(ref for ref in refs if _covers(retention_intervals[ref], left, right))
        status = 'COMPLETE' if complete else 'PARTIAL' if proofs or count else 'UNKNOWN'
        coverage.append({'source': name, 'status': status, 'known_execution_count': count,
                         'actual_execution_count': count if complete else None,
                         'no_execution_confirmed': (count == 0) if complete else None,
                         'accounts': [{'account_ref': ref, 'known_execution_count': sum(r['account_ref'] == ref for r in trades),
                                       'status': 'COMPLETE' if complete else 'PARTIAL' if any(p['account_ref'] == ref for p in proofs) or any(r['account_ref'] == ref for r in trades) else 'UNKNOWN'} for ref in sorted(observed_refs)],
                         'reason': None if complete else 'FULL_PERIOD_EXECUTION_COVERAGE_UNPROVEN',
                         'evidence': sorted(proofs, key=lambda p: (p['account_ref'], p['start'], p['end'], str(p.get('source_ref') or p.get('source_sha256'))))})
    _buy_marks(trades, raw, complete_accounts, right)
    return {'period': {'start': start.isoformat(), 'end_exclusive': end.isoformat(), 'timezone': 'Asia/Shanghai'},
            'coverage': coverage, 'status': ('COMPLETE' if all(r['status'] in {'COMPLETE', 'NOT_APPLICABLE'} for r in coverage)
                else 'PARTIAL' if any(r['status'] in {'COMPLETE', 'PARTIAL'} for r in coverage) else 'UNKNOWN'),
            'known_execution_count': len(trades),
            'executions': sorted(trades, key=lambda r: (str(r['business_date']), str(r['executed_at_utc']), r['event_ref'])),
            'uncertain_executions': uncertain, 'issues': history['issues'],
            'semantics': 'Observed executions only; FX, funding, orders and cash ledger sale credits are not fills. Per-fill P&L is not period investment gain.'}
