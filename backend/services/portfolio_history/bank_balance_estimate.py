"""PO-approved bank balance-implied decision estimates, separate from formal facts.

Callers supply qualified as-of balance marks and existing bank fact projection.
Missing or contradictory endpoint evidence is never replaced with zero.
"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from .weekly_returns import Row

ZERO = Decimal(0)


def _valid_mark(mark):
    return (mark is not None and mark.amount.is_finite() and mark.amount >= 0
            and bool(mark.evidence_refs) and mark.native_balances is not None
            and mark.fx_rates is not None
            and set(mark.native_balances) <= set(mark.fx_rates)
            and all(v.is_finite() and v >= 0 for v in mark.native_balances.values())
            and all(v.is_finite() and v > 0 for v in mark.fx_rates.values())
            and abs(sum((v * mark.fx_rates[c] for c, v in mark.native_balances.items()), ZERO)
                    - mark.amount) <= Decimal('0.02'))


def bank_balance_estimate(source, period, opening, closing, facts, *,
                          endpoints_qualified=False, fx_lookup=None, exchange_legs=()):
    """Return (Row | None, diagnostic). No source requests or persistence.

    `endpoints_qualified` means the caller independently accepted both actual
    boundary reference balances, including any explicit carry-forward basis.
    `exchange_legs` consists of already verified, paired same-account FX facts:
    {event_ref, business_date, legs:[{currency, amount}, ...], evidence_refs}.
    An inferred leg uses midpoint business-day weighting and endpoint-average
    FX by explicit assumption. Known legs retain their real dates and rates.
    """
    detail = dict(qualification='BALANCE_IMPLIED_FLOW', observed_flows=[], implied_flows=[],
                  internal_fx=[], prior_period_adjustment=facts.get('prior_period_adjustment'),
                  opening_reference=opening.amount if opening else None,
                  closing_reference=closing.amount if closing else None,
                  corrected_opening_reference=None, native_gain=None, fx_gain_cny=None,
                  principal_flow=None, reasons=[], assumptions=['PO_BANK_NATIVE_INTEREST_ZERO'])
    if not endpoints_qualified or not _valid_mark(opening) or not _valid_mark(closing):
        detail['reasons'].append('BANK_ENDPOINT_BALANCES_UNQUALIFIED')
        return None, detail
    if any(reason in facts.get('reasons', ()) for reason in (
            'CMB_PENDING_OR_WITHHELD_NOTICES', 'CMB_SOURCE_IDENTITY_CONFLICT',
            'HSBC_PERIOD_EVENT_CONFLICT', 'HSBC_DUPLICATE_NOTICE_IDENTITY',
            'HSBC_NOTICE_DIRECTION_UNVERIFIED')):
        detail['reasons'].append('BANK_FACT_CONFLICT_UNRESOLVED')
        return None, detail
    if period.start >= period.end:
        raise ValueError('INVALID_PERIOD')
    initial, final = dict(opening.native_balances), dict(closing.native_balances)
    if not initial or not final:
        detail['reasons'].append('BANK_CURRENCY_INVENTORY_UNQUALIFIED')
        return None, detail
    currencies = set(initial) | set(final)
    # Absence from a partial currency inventory cannot establish a zero balance.
    if set(initial) != set(final):
        detail['reasons'].append('BANK_CURRENCY_INVENTORY_UNQUALIFIED')
        return None, detail
    if source == 'CMB_CHAOCHAOBAO' and currencies != {'CNY'}:
        detail['reasons'].append('CMB_CURRENCY_SCOPE_INVALID')
        return None, detail
    if source == 'CMB_CHAOCHAOBAO' and (opening.fx_rates['CNY'] != 1 or closing.fx_rates['CNY'] != 1):
        detail['reasons'].append('CMB_CURRENCY_RATE_INVALID')
        return None, detail
    corrected = facts.get('corrected_opening_reference')
    initial_value = opening.amount if corrected is None else corrected
    if corrected is not None:
        if (source != 'CMB_CHAOCHAOBAO' or not corrected.is_finite() or corrected < 0
                or corrected-opening.amount != facts.get('prior_period_adjustment')):
            detail['reasons'].append('BANK_OPENING_CORRECTION_INVALID')
            return None, detail
        initial['CNY'] = corrected
        detail['corrected_opening_reference'] = corrected
    if facts.get('prior_period_adjustment_flows') and corrected is None:
        detail['reasons'].append('BANK_PRIOR_ADJUSTMENT_UNRECONCILED')
        return None, detail
    observed = defaultdict(Decimal)
    flows = []
    evidence = set(opening.evidence_refs) | set(closing.evidence_refs) | set(facts.get('evidence_refs', ()))
    seen = set()
    for event in facts.get('observed_flows', ()):
        ref, currency = event['event_ref'], event['currency']
        day = date.fromisoformat(event['business_date'])
        amount = event['native_amount']
        if (ref in seen or currency not in currencies or not period.start <= day < period.end
                or not amount.is_finite() or not amount):
            detail['reasons'].append('BANK_OBSERVED_FLOW_INVALID')
            return None, detail
        seen.add(ref)
        cny = event.get('cny_amount')
        if cny is None:
            if currency == 'CNY':
                cny = amount
            elif fx_lookup is not None:
                try:
                    cny = amount * fx_lookup(day, currency)
                except ValueError:
                    pass
        if cny is None or not cny.is_finite() or cny * amount <= 0:
            detail['reasons'].append('BANK_OBSERVED_FLOW_FX_UNAVAILABLE')
            return None, detail
        observed[currency] += amount
        flows.append((day, cny))
        detail['observed_flows'].append(dict(event, cny_amount=cny))
        evidence.update(event.get('evidence_refs', ()))
    converted = defaultdict(Decimal)
    for exchange in exchange_legs:
        ref = exchange['event_ref']
        day = date.fromisoformat(exchange['business_date'])
        legs = exchange['legs']
        if (source != 'HSBC_ONE' or ref in seen or not period.start <= day < period.end
                or len(legs) != 2 or len({leg['currency'] for leg in legs}) != 2
                or any(leg['currency'] not in currencies or not leg['amount'].is_finite() for leg in legs)
                or legs[0]['amount'] * legs[1]['amount'] >= 0 or not exchange.get('evidence_refs')):
            detail['reasons'].append('BANK_INTERNAL_FX_UNVERIFIED')
            return None, detail
        seen.add(ref)
        for leg in legs:
            converted[leg['currency']] += leg['amount']
        detail['internal_fx'].append(exchange)
        evidence.update(exchange['evidence_refs'])
    midpoint = period.start + timedelta(days=(period.end-period.start).days//2)
    for currency in sorted(currencies):
        residual = final[currency] - initial[currency] - observed[currency] - converted[currency]
        if not residual:
            continue
        rate = (opening.fx_rates[currency] + closing.fx_rates[currency])/2
        cny = residual * rate
        flows.append((midpoint, cny))
        detail['implied_flows'].append(dict(currency=currency, native_amount=residual, cny_amount=cny,
            weight_date=midpoint.isoformat(), fx_rate=rate, date_precision='ESTIMATED_MIDPOINT',
            qualification='BALANCE_IMPLIED_FLOW', transfer_scope='UNKNOWN'))
    detail['native_gain'] = {currency: ZERO for currency in currencies}
    detail['observed_flow_cny'] = sum((f['cny_amount'] for f in detail['observed_flows']), ZERO)
    detail['implied_flow_cny'] = sum((f['cny_amount'] for f in detail['implied_flows']), ZERO)
    detail['estimated_net_flow_cny'] = detail['observed_flow_cny'] + detail['implied_flow_cny']
    detail['fx_gain_basis'] = ('CNY_VALUATION_CHANGE_MINUS_ESTIMATED_EXTERNAL_FLOW'
                               if source == 'HSBC_ONE' else 'NATIVE_INTEREST_ZERO_APPROXIMATION')
    detail['fx_gain_cny'] = (closing.amount-initial_value-sum((amount for _, amount in flows), ZERO)
                             if source == 'HSBC_ONE' else ZERO)
    detail['assumptions'].extend(['BALANCE_IMPLIED_FLOW', 'UNKNOWN_FLOW_COUNTERPARTY',
                                  'MISSING_FLOW_DATE_MIDPOINT', 'IMPLIED_FLOW_ENDPOINT_AVERAGE_FX'])
    if corrected is not None:
        detail['assumptions'].append('LATE_PRIOR_PERIOD_EVIDENCE_CORRECTS_REFERENCE_OPENING_ONLY')
    return Row(source, initial_value, closing.amount, tuple(flows),
               '银行两端参考余额与已知资金事实，原币利息零近似；未证差额仅作估算',
               tuple(sorted(evidence)), tuple(detail['assumptions']) +
               ('OBSERVED_BANK_FLOWS_RECONCILED_NOT_FULL_COVERAGE',)), detail
