"""Read-only bank account cash evidence for conditional period decisions.

The confirmed balance and notification replay are not independent coverage
proofs. Observed cash legs and reconciliation are therefore kept separate from
full-period principal and realized currency returns.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json

from sqlalchemy import text

from app.models import WealthItem, WealthItemSnapshot
from .bank_history_reference import _before, _clock, cmb_historical_reference, hsbc_historical_reference
from .daily_state import BANK_ITEMS, BJT
from .models import HistoryEvent, HistoryImport, PERIOD_NAMESPACE
from .native_bank_binding import EVENT_PREFIX
from .period_inputs import _opaque
from .weekly_returns import boundary, fx


def _result(source):
    return dict(source=source, qualification="REFERENCE_PARTIAL", principal_flow=None,
                observed_flows=[], reconciled_observed_flow=None, native_balance_bridge=None,
                prior_period_adjustment=None, prior_period_adjustment_flows=[], corrected_opening_reference=None,
                original_opening_reference=None, original_closing_reference=None,
                opening_exposure_fx_reference_cny=None, flow_fx_reference_cny=None,
                evidence_refs=[], reasons=["BANK_NOTICE_COVERAGE_UNVERIFIED"],
                assumptions=["NOTICE_FACTS_ONLY", "IGNORE_ROUTINE_CASH_MANAGEMENT_INTEREST",
                             "NO_INFERENCE_OF_UNOBSERVED_PRINCIPAL"])


def _cmb(session, item, period, result):
    start, end = boundary(period.start), boundary(period.end)
    before = cmb_historical_reference(session, item, start)
    after = cmb_historical_reference(session, item, end)
    if after is None:
        result['reasons'].append('CMB_CLOSING_ANCHOR_UNAVAILABLE')
        return
    result['evidence_refs'].extend([after['audit_ref'], *after['observed_receipt_hashes']])
    if before is None or before['audit_ref'] != after['audit_ref']:
        result['reasons'].append('CMB_SAME_ANCHOR_UNAVAILABLE')
    else:
        result['evidence_refs'].extend(before['observed_receipt_hashes'])
    selected = set(after['observed_receipt_hashes'])
    applied = set(after['applied'])
    opening_applied = set(before['applied']) if before else set()
    same_anchor = before is not None and before['audit_ref'] == after['audit_ref']
    new_applied = applied - opening_applied
    matched_applied = set()
    seen = {}
    conflict = False
    for raw, committed_at in session.execute(text(
        "SELECT receipt_json, committed_at FROM manual_wealth_receipts WHERE portfolio_id=:pid "
        "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.baseline_ref')=:anchor"),
        dict(pid=item.portfolio_id, prefix=EVENT_PREFIX+'%', anchor=after['audit_ref'])):
        digest = sha256(raw.encode()).hexdigest()
        if digest not in selected:
            continue
        row = json.loads(raw)
        when = _clock(row['business_at'])
        if row['kind'] not in {'EXTERNAL_IN', 'EXTERNAL_OUT'}:
            continue
        ref = row['source_ref']
        if ref in seen:
            conflict |= seen[ref] != digest
            continue
        seen[ref] = digest
        amount = Decimal(row['amount']) * (1 if row['kind'] == 'EXTERNAL_IN' else -1)
        fact = dict(event_ref=digest, business_date=when.astimezone(BJT).date().isoformat(),
                    event_at=when.isoformat() if row['time_precision'] == 'MINUTE' else None,
                    date_precision=row['time_precision'], currency='CNY', native_amount=amount, cny_amount=amount,
                    applied_to_closing=ref in applied, transfer_scope='UNKNOWN', evidence_refs=[digest])
        if start <= when < end:
            result['observed_flows'].append(fact)
            if ref in new_applied:
                matched_applied.add(ref)
        elif same_anchor and when < start and ref in new_applied:
            observed = _clock(row.get('observed_at'))
            committed = _clock(committed_at)
            # A pre-period business fact was not available at the opening.
            # Either observation or durable receipt must have arrived during
            # the period, and both must be strictly before its close.
            if (observed and committed and observed < end and committed < end
                    and (start <= observed or start <= committed)):
                result['prior_period_adjustment_flows'].append(dict(fact,
                    observed_at=observed.isoformat(), committed_at=committed.isoformat()))
                matched_applied.add(ref)
    if conflict:
        result['reasons'].append('CMB_SOURCE_IDENTITY_CONFLICT')
        return

    if after['pending'] or after['withheld'] or (before and (before['pending'] or before['withheld'])):
        result['reasons'].append('CMB_PENDING_OR_WITHHELD_NOTICES')
        return
    if before is None or before['audit_ref'] != after['audit_ref']:
        return
    flows = result['observed_flows']
    prior = result['prior_period_adjustment_flows']
    delta = after['amount'] - before['amount']
    result['native_balance_bridge'] = {'CNY': delta}
    result['original_opening_reference'] = before['amount']
    result['original_closing_reference'] = after['amount']
    current_total = sum((f['native_amount'] for f in flows), Decimal(0))
    adjustment = sum((f['native_amount'] for f in prior), Decimal(0))
    if (all(f['applied_to_closing'] for f in flows)
            and opening_applied <= applied
            and new_applied == matched_applied
            and len(new_applied) == len(flows) + len(prior)
            and current_total + adjustment == delta
            and before['amount'] + adjustment >= 0):
        # The late evidence adjusts the reference opening only. It is not
        # period principal and does not revise the archived boundary.
        if prior:
            result['prior_period_adjustment'] = adjustment
            result['corrected_opening_reference'] = before['amount'] + adjustment
            result['assumptions'].append('LATE_PRIOR_PERIOD_EVIDENCE_CORRECTS_REFERENCE_OPENING_ONLY')
        if flows or prior:
            result['reconciled_observed_flow'] = current_total
    else:
        result['reasons'].append('CMB_PERIOD_REPLAY_NOT_RECONCILED')


def _hsbc_endpoint(session, item, day):
    snapshot = session.query(WealthItemSnapshot).filter(
        WealthItemSnapshot.item_id == item.id, WealthItemSnapshot.value_as_of < day,
        WealthItemSnapshot.created_at < boundary(day).replace(tzinfo=None),
    ).order_by(WealthItemSnapshot.value_as_of.desc(), WealthItemSnapshot.created_at.desc(),
               WealthItemSnapshot.id.desc()).first()
    return hsbc_historical_reference(session, item, snapshot, boundary(day)) if snapshot else None


def _hsbc(session, item, period, owners, period_events, opening, closing, result, *, include_late_observed=False):
    before = _hsbc_endpoint(session, item, period.start)
    after = _hsbc_endpoint(session, item, period.end)
    end = boundary(period.end)
    # Match exact source event IDs already qualified by the period reader. The
    # bank notice alone never identifies the other side of a portfolio transfer.
    matched = {e.event_ref: e for e in period_events
               if e.source_type == 'HSBC_ONE' and e.quality == 'FACT' and e.kind == 'CASH_TRANSFER'}
    rows = session.query(HistoryEvent, HistoryImport).join(HistoryImport, HistoryEvent.import_id == HistoryImport.id).filter(
        HistoryEvent.portfolio_id == item.portfolio_id, HistoryImport.portfolio_id == item.portfolio_id,
        HistoryEvent.broker == 'HSBC_ONE', HistoryImport.broker == 'HSBC_ONE',
        HistoryEvent.account_id == 'wealth:7', HistoryImport.account_id == 'wealth:7',
        HistoryImport.source == PERIOD_NAMESPACE+'hsbc-gmail').limit(1001).all()
    if len(rows) > 1000:
        result['reasons'].append('HSBC_NOTICE_SCAN_LIMIT')
        return
    seen = set()
    for row, receipt in rows:
        raw = json.loads(row.payload_json)
        day = raw.get('business_date')
        if not day or not period.start.isoformat() <= day < period.end.isoformat():
            continue
        if not _before(raw.get('observed_at'), end):
            result['reasons'].append('HSBC_NOTICE_NOT_AVAILABLE_AT_BOUNDARY')
            continue
        late = not _before(receipt.imported_at, end)
        if late:
            result['reasons'].append('HSBC_NOTICE_NOT_AVAILABLE_AT_BOUNDARY')
            if not include_late_observed:
                continue
        if raw.get('kind') != 'CASH_TRANSFER' or raw.get('currency') != 'HKD':
            continue
        native = Decimal(raw['native_amount'])
        if not native.is_finite() or not native or (native > 0) != (raw.get('direction') == 'IN') or raw.get('direction') not in {'IN', 'OUT'}:
            result['reasons'].append('HSBC_NOTICE_DIRECTION_UNVERIFIED')
            continue
        event_ref = _opaque('HSBC_ONE', 'wealth:7', raw['kind'], raw['economic_id'])
        if event_ref in seen:
            result['reasons'].append('HSBC_DUPLICATE_NOTICE_IDENTITY')
            continue
        seen.add(event_ref)
        event = matched.get(event_ref)
        if event is not None and (event.native_amount != native or event.currency != 'HKD'
                                  or event.business_date is None or event.business_date.isoformat() != day):
            result['reasons'].append('HSBC_PERIOD_EVENT_CONFLICT')
            event = None
        refs = [receipt.id, receipt.digest, sha256(row.payload_json.encode()).hexdigest()]
        if event:
            refs.extend(event.evidence_refs)
        amount_cny = None
        try:
            rate_day, captured, rate = fx(session, item.portfolio_id, owners, date.fromisoformat(day), currency='HKD')
            amount_cny = native * rate
            refs.append(f'fx:HKD:{rate_day}:{captured.isoformat()}:{rate}')
        except (ValueError, TypeError, AttributeError):
            result['reasons'].append('HSBC_FLOW_FX_UNAVAILABLE')
        result['evidence_refs'].extend(refs)
        result['observed_flows'].append(dict(event_ref=event_ref, business_date=day, event_at=None,
            date_precision='DATE', native_amount=native, currency='HKD', cny_amount=amount_cny,
            observed_at=raw.get('observed_at'), committed_at=receipt.imported_at, late_evidence=late,
            transfer_scope=event.transfer_scope if event else 'UNKNOWN',
            matched_transfer_leg_ref=event.matched_transfer_leg_ref if event else None,
            applied_to_closing=after is not None and sha256(raw['economic_id'].encode()).hexdigest() in after.get('applied', []),
            evidence_refs=refs))
    if before is None or after is None:
        result['reasons'].append('HSBC_HISTORICAL_COMPONENTS_UNAVAILABLE')
        return
    for endpoint in (before, after):
        result['evidence_refs'].extend([endpoint['audit_ref'], endpoint['receipt_sha256']])
        result['reasons'].extend(endpoint['issues'])
    if before['snapshot_id'] == after['snapshot_id']:
        result['reasons'].append('HSBC_SAME_SNAPSHOT_NOT_INDEPENDENT_ENDPOINT')
    def components(endpoint):
        amounts = defaultdict(Decimal)
        for component in endpoint['components']:
            amounts[component['currency']] += Decimal(component['amount'])
        return dict(amounts)
    initial, final = components(before), components(after)
    def component_values(endpoint):
        return {(c['ref'], c['currency'], c['kind']): Decimal(c['amount'])
                for c in endpoint['components'] if 'ref' in c and 'kind' in c}
    initial_components, final_components = component_values(before), component_values(after)
    hk_savings = [key for key in initial_components if key[1:] == ('HKD', 'SAVINGS')]
    same_components = (len(initial_components) == len(before['components'])
                       and len(final_components) == len(after['components'])
                       and initial_components.keys() == final_components.keys()
                       and len(hk_savings) == 1
                       and all(initial_components[k] == final_components[k]
                               for k in initial_components if k not in hk_savings))
    delta = {c: final.get(c, Decimal(0))-initial.get(c, Decimal(0)) for c in set(initial)|set(final)}
    result['native_balance_bridge'] = delta
    flows = result['observed_flows']
    if (before['snapshot_id'] != after['snapshot_id'] and same_components and flows and all(f['applied_to_closing'] for f in flows)
            and all(not v for c,v in delta.items() if c != 'HKD')
            and sum((f['native_amount'] for f in flows), Decimal(0)) == delta.get('HKD', Decimal(0))
            and all(f['cny_amount'] is not None for f in flows)
            and not any(e['recorded_quality'] == 'GAP_OR_STALE' for e in (before, after))
            and not any(r in result['reasons'] for r in ('HSBC_NOTICE_NOT_AVAILABLE_AT_BOUNDARY',
                     'HSBC_PERIOD_EVENT_CONFLICT', 'HSBC_DUPLICATE_NOTICE_IDENTITY',
                     'HSBC_NOTICE_DIRECTION_UNVERIFIED'))):
        result['reconciled_observed_flow'] = sum(f['cny_amount'] for f in flows)
    else:
        result['reasons'].append('HSBC_NOTICE_COMPONENT_BRIDGE_UNVERIFIED')
    if (opening and closing and opening.native_balances == initial and closing.native_balances == final
            and opening.fx_rates and closing.fx_rates and initial.keys() <= opening.fx_rates.keys()
            and initial.keys() <= closing.fx_rates.keys()):
        result['opening_exposure_fx_reference_cny'] = sum(
            initial[c]*(closing.fx_rates[c]-opening.fx_rates[c]) for c in initial)
        result['evidence_refs'].extend([*opening.evidence_refs, *closing.evidence_refs])
        if (result['reconciled_observed_flow'] is not None and 'HKD' in closing.fx_rates):
            result['flow_fx_reference_cny'] = sum(f['native_amount']*closing.fx_rates['HKD']-f['cny_amount'] for f in flows)
        result['assumptions'].append('FX_ESTIMATED_OPENING_EXPOSURE_AND_OBSERVED_LEGS_ONLY')


def bank_decision_facts(session, pid, source, period, *, owners, period_events=(), opening=None, closing=None,
                        include_late_observed=False):
    """Return observed legs and conditional reconciliation, never formal principal.

    Amounts are Decimal (CNY fields in yuan), dates are BJT, and end is exclusive.
    `opening`, `closing` are existing AssetMark objects; no external FX fetch.
    """
    result = _result(source)
    item_id, = BANK_ITEMS[source]
    item = session.get(WealthItem, item_id)
    if (item is None or item.portfolio_id != pid or item.kind != 'ASSET' or item.item_type != 'bank_cash'
            or not item.included_in_net_worth or item.already_investment_accounted):
        result['reasons'].append('BANK_OWNER_UNVERIFIED')
        return result
    if period.start >= period.end:
        raise ValueError('INVALID_PERIOD')
    if source == 'CMB_CHAOCHAOBAO':
        _cmb(session, item, period, result)
    else:
        _hsbc(session, item, period, owners, period_events, opening, closing, result,
              include_late_observed=include_late_observed)
    for key in ('observed_flows', 'prior_period_adjustment_flows'):
        result[key].sort(key=lambda f: (f['business_date'], f['event_ref']))
    for key in ('evidence_refs', 'reasons', 'assumptions'):
        result[key] = sorted(set(result[key]))
    return result
