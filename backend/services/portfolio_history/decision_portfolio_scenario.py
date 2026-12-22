"""A bounded, explicit daily six-account capital-flow sensitivity calculation."""
from decimal import Decimal

from .daily_state import SOURCES
from .period_performance import _same_currency_transfer_pair
from .weekly_returns import DAY, Row, returns


def external_flow_scenario(period, rows, raw, rates, *, assumed_transfer=None):
    """Calculate one scenario, never certify unmatched transfers or transit.

    All six account estimates and unchanged account scope are prerequisites.
    Independently paired internal legs on the same day are removed from the
    scenario exactly once. Remaining unclassified principal is treated as
    external solely as a sensitivity assumption; it is not an economic event.
    """
    if period.end-period.start != DAY or len(rows) != len(SOURCES):
        return None
    by_source = {r.source: r for r in rows}
    coverage = {s.source: s.accounts for s in raw.sources}
    if (set(by_source) != set(SOURCES) or set(coverage) != set(SOURCES)
            or any(len(accounts) != 1 for accounts in coverage.values())
            or any(not r.evidence_refs for r in rows)):
        return None
    scope = {s: a[0].account_ref for s, a in coverage.items()}
    for boundary in (raw.opening_boundary, raw.closing_boundary):
        if not boundary or any(len(s.accounts) != 1 for s in boundary.payload.sources):
            return None
        if {s.source: s.accounts[0].account_ref for s in boundary.payload.sources} != scope:
            return None
        if getattr(boundary.payload, 'transit', ()):
            # Carrying transit requires a separately valued opening/closing asset.
            return None
    by_account = {a:s for s,a in scope.items()}
    relevant = [e for e in raw.events if e.account_ref in by_account
                and e.kind in ('CASH_TRANSFER', 'SECURITY_TRANSFER', 'EXTERNAL_CASH', 'SCOPE_CHANGE')
                and not e.included_in_event_ref]
    if any(e.kind in ('SECURITY_TRANSFER', 'SCOPE_CHANGE') or e.quality == 'UNKNOWN' for e in relevant):
        return None
    by_ref = {e.event_ref:e for e in relevant}
    if len(by_ref) != len(relevant):
        return None
    removed, verified_external, matched, unresolved, matched_event_refs = set(), set(), [], [], set()
    for event in relevant:
        if not event.business_date or not period.start <= event.business_date < period.end:
            return None
        source = by_account[event.account_ref]
        row = by_source[source]
        amount = event.cny_amount
        if amount is None and event.native_amount is not None and event.currency:
            amount = event.native_amount * rates(event.business_date, event.currency)
        if amount is None or not amount:
            return None
        candidates = [(source, i) for i, (day, value) in enumerate(row.flows)
                      if day == event.business_date and value == amount and i not in row.midpoint_flow_indices]
        if len(candidates) != 1:
            return None
        key = candidates[0]
        if event.transfer_scope == 'INTERNAL':
            other = by_ref.get(event.matched_transfer_leg_ref)
            if (not other or event.transfer_ref is None or event.transfer_ref != other.transfer_ref
                    or other.transfer_scope != 'INTERNAL' or event.business_date != other.business_date
                    or not _same_currency_transfer_pair([event, other])):
                return None
            if event.event_ref in matched_event_refs:
                continue
            if key in removed:
                return None
            other_amount = other.cny_amount
            if other_amount is None:
                other_amount = other.native_amount * rates(other.business_date, other.currency)
            other_source = by_account[other.account_ref]
            other_row = by_source[other_source]
            counter = [(other_source, j) for j, (day, value) in enumerate(other_row.flows)
                       if day == other.business_date and value == other_amount and j not in other_row.midpoint_flow_indices]
            if len(counter) != 1 or counter[0] in removed or amount + other_amount != 0:
                return None
            removed.update((key,counter[0]))
            matched_event_refs.update((event.event_ref,other.event_ref))
            matched.append(sorted([event.event_ref,other.event_ref]))
        elif event.transfer_scope == 'EXTERNAL' or event.kind == 'EXTERNAL_CASH':
            if key in verified_external or key in removed:
                return None
            verified_external.add(key)
        else:
            if key in unresolved:
                return None
            unresolved.append(key)
    assumption, transit = None, Decimal(0)
    if assumed_transfer is not None:
        # The bank leg is an actual separately identified event; the other leg
        # is a scenario, never a fabricated PeriodInputs event.
        bank = by_ref.get(assumed_transfer['bank_event_ref'])
        amount = assumed_transfer['amount_cny']
        if (not bank or bank.account_ref != scope['HSBC_ONE'] or bank.transfer_scope != 'UNKNOWN'
                or bank.kind != 'CASH_TRANSFER' or bank.quality != 'FACT' or bank.native_amount is None
                or bank.native_amount >= 0 or amount <= 0 or bank.business_date != period.start):
            return None
        actual = bank.cny_amount if bank.cny_amount is not None else bank.native_amount * rates(bank.business_date, bank.currency)
        bank_keys = [("HSBC_ONE", j) for j,(d,v) in enumerate(by_source['HSBC_ONE'].flows)
                     if d == bank.business_date and v == -amount]
        if actual != -amount or len(bank_keys) != 1 or bank_keys[0] not in unresolved:
            return None
        unresolved.remove(bank_keys[0])
        removed.add(bank_keys[0])
        ibkr_keys = [('IBKR', j) for j,(d,v) in enumerate(by_source['IBKR'].flows)
                     if d == bank.business_date and v == amount]
        state = assumed_transfer['state']
        if state == 'ARRIVED_BEFORE_CUTOFF':
            if len(ibkr_keys) != 1 or ibkr_keys[0] in removed or ibkr_keys[0] in verified_external:
                return None
            removed.add(ibkr_keys[0])
        elif state == 'IN_TRANSIT_AT_CUTOFF':
            if ibkr_keys:
                return None
            transit = assumed_transfer.get('closing_transit_value',amount)
            if not transit.is_finite() or transit <= 0:
                return None
        else:
            return None
        assumption = {'bank_event_ref':bank.event_ref,'amount_cny':str(amount),'state':state,
                      'qualification':'HYPOTHETICAL_INTERNAL_TRANSFER_NOT_VERIFIED',
                      'closing_transit_cny':str(transit)}
    if removed & verified_external or set(unresolved) & (removed | verified_external):
        return None
    external, midpoint, unclassified = [], [], []
    for row in rows:
        for i, flow in enumerate(row.flows):
            key=(row.source,i)
            if event.event_ref in matched_event_refs:
                continue
            if key in removed:
                return None
            if i in row.midpoint_flow_indices:
                midpoint.append(len(external))
            if key not in verified_external:
                unclassified.append({'source':row.source,'business_date':flow[0].isoformat(),
                                     'amount_cny':str(flow[1]),'midpoint_weight':i in row.midpoint_flow_indices})
            external.append(flow)
    scenario = Row('PORTFOLIO_SCENARIO',sum(r.opening for r in rows),sum(r.closing for r in rows)+transit,
        tuple(external),'same-day external-flow sensitivity',midpoint_flow_indices=tuple(midpoint))
    perf = returns([scenario],period)
    gains = sum((returns([r],period).net_investment_gain.value for r in rows),Decimal(0))
    return {'qualification':'DECISION_SCENARIO_NOT_VERIFIED_PORTFOLIO',
            'assumptions':['ALL_UNCLASSIFIED_ACCOUNT_FLOWS_ASSUMED_EXTERNAL_FOR_SENSITIVITY',
                           'NO_UNRECORDED_TRANSIT_OR_SCOPE_CHANGE'],
            'matched_internal_event_refs':sorted(matched), 'unclassified_flows':unclassified,
            'assumed_transfer':assumption, 'closing_transit_cny':str(transit),
            'performance':perf.model_dump(mode='json'),
            'account_gain_sum':str(gains),
            'difference_vs_account_gain_sum':str(perf.net_investment_gain.value-gains)}
