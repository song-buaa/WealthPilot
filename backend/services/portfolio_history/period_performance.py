"""Read one fixed portfolio history view and calculate actual period performance."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from hashlib import sha256
from importlib import import_module
import json
import re
from zoneinfo import ZoneInfo

from .period_performance_contracts import (
    SOURCES, AccountResult, BoundaryReference, CategoryResult,
    DatePeriod, FXQuote, InstrumentResult, Metric, NetPerformance, PerformanceRequest,
    PerformanceResult, Period, PeriodInputsV1, QualifiedSubset, SourceResult,
)

BJT = ZoneInfo("Asia/Shanghai")
DAY = timedelta(days=1)
ZERO = Decimal(0)
CENT = Decimal("0.01")
TRANSFERS = {"CASH_TRANSFER", "SECURITY_TRANSFER"}
PRINCIPAL = {"EXTERNAL_CASH", "SCOPE_CHANGE"} | TRANSFERS
INCOME = {"DIVIDEND", "INTEREST", "FINANCING_INTEREST", "FEE", "TAX", "INCOME_TAX", "CASH_FX"}
CASH = "CASH"
UNCLASSIFIED = "UNCLASSIFIED"


def _month_after(day, months):
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, 1)


def resolve_period(request, today):
    """Resolve a calendar interval and whether a current preset can end early."""
    if isinstance(request.period, DatePeriod):
        dates = request.period.dates
        return Period(start=dates.start_date, end=dates.end_date_inclusive + DAY), False
    preset = request.period.preset
    if preset.kind == "week":
        start = today - timedelta(days=today.weekday())
        end = start + 7 * DAY
        previous = start - 7 * DAY
    else:
        stride = {"month": 1, "quarter": 3, "year": 12, "ytd": 12}[preset.kind]
        start = date(today.year, (today.month - 1) // stride * stride + 1, 1)
        end, previous = _month_after(start, stride), _month_after(start, -stride)
    if preset.selection == "previous":
        return Period(start=previous, end=start), False
    return Period(start=start, end=today if preset.kind == "ytd" else end), True


def _metric(value=None, status=None, *reasons, rate=False):
    status = status or ("UNKNOWN" if value is None else "KNOWN")
    display = None
    if value is not None:
        shown = (value * 100 if rate else value).quantize(CENT, rounding=ROUND_HALF_UP)
        display = f"{abs(shown) if shown == 0 else shown:.2f}" + ("%" if rate else "")
    return Metric(value=value, status=status, display=display, reasons=tuple(sorted(set(reasons))))


def _sum(metrics, *, reason="INPUT_VALUE_UNVERIFIED"):
    values = tuple(metrics)
    issues = tuple(reason for value in values for reason in value.reasons)
    if any(value.value is None for value in values):
        return _metric(None, "UNKNOWN", *issues, reason)
    status = "ESTIMATED" if any(x.status == "ESTIMATED" for x in values) else "KNOWN"
    return _metric(sum((x.value for x in values), ZERO), status, *issues)


def _negative(metric):
    return metric.model_copy(update={"value": -metric.value}) if metric.value is not None else metric


def _component_value(component):
    fx = component.fx_quote_to_cny
    if component.quality == "UNKNOWN" or component.currency is None:
        return _metric(None, "UNKNOWN", component.reason or "BOUNDARY_VALUE_UNVERIFIED")
    if component.currency != "CNY" and (not fx or fx.rate is None or fx.rate <= ZERO
                                       or str(fx.quality).upper() in {"UNKNOWN", "UNAVAILABLE"}):
        return _metric(None, "UNKNOWN", "BOUNDARY_FX_UNVERIFIED")
    value = component.cny_value
    if value is None and component.native_market_value is not None:
        value = component.native_market_value * (Decimal(1) if component.currency == "CNY" else fx.rate)
    estimated_fx = fx is not None and fx.quality in {"ESTIMATE", "ESTIMATED", "stale", "fallback"}
    status = "ESTIMATED" if component.quality == "ESTIMATE" or estimated_fx else "KNOWN"
    return _metric(value, status if value is not None else "UNKNOWN",
                   *((component.reason,) if component.reason else ()))


def _boundary_accounts(boundary):
    if boundary is None:
        return {}
    accounts = {account.account_ref: account for group in boundary.payload.sources for account in group.accounts}
    for projection in boundary.close_projections:
        ref = projection.quote.account_ref
        account = accounts[ref]
        components = tuple(
            row.model_copy(update=projection.model_dump(exclude={"quote", "component_ref"}))
            if row.component_ref == projection.component_ref else row for row in account.components
        )
        accounts[ref] = account.model_copy(update={"components": components})
    return accounts


def _owned_components(account):
    by_ref = {row.component_ref: row for row in account.components}
    for component in account.components:
        included = by_ref.get(component.included_in_component_ref)
        if component.included_in_component_ref is None:
            yield component, _component_value(component)
        elif included is None or included.included_in_component_ref is not None or included == component:
            yield component, _metric(None, "UNKNOWN", "INCLUDED_COMPONENT_UNVERIFIED")


def _balance(account):
    if account is None:
        return _metric(None, "UNKNOWN", "ACCOUNT_BOUNDARY_MISSING")
    if account.quality == "UNKNOWN" or account.coverage != "COMPLETE":
        return _metric(None, "UNKNOWN", account.reason or "ACCOUNT_BOUNDARY_INCOMPLETE")
    if not account.components and not account.source_inventory_empty_confirmed:
        return _metric(None, "UNKNOWN", "ACCOUNT_ZERO_UNVERIFIED")
    value = _sum(metric for _, metric in _owned_components(account))
    if account.quality == "ESTIMATE" and value.value is not None:
        return _metric(value.value, "ESTIMATED", *value.reasons, *((account.reason,) if account.reason else ()))
    return value


def _qualified_balance(account, proof):
    if proof is None:
        return _balance(account)
    if proof.quality == "UNKNOWN":
        return _metric(None, "UNKNOWN", *(proof.reasons or ("BOUNDARY_VALUE_UNVERIFIED",)))
    return _metric(proof.net_value_cny, "KNOWN" if proof.quality == "FACT" else "ESTIMATED", *proof.reasons)


def _event_value(event):
    if event.quality == "UNKNOWN" or event.cny_amount is None:
        return _metric(None, "UNKNOWN", *event.issues, "EVENT_VALUE_UNVERIFIED")
    return _metric(event.cny_amount, "ESTIMATED" if event.quality == "ESTIMATE" else "KNOWN", *event.issues)


def _events_in_period(events, period):
    return tuple(event for event in events
                 if event.business_date is None or period.start <= event.business_date < period.end)


def _same_currency_transfer_pair(legs):
    if len(legs) != 2:
        return False
    left, right = legs
    return (left.account_ref != right.account_ref
            and left.matched_transfer_leg_ref == right.event_ref
            and right.matched_transfer_leg_ref == left.event_ref
            and left.kind == right.kind and left.currency is not None and left.currency == right.currency
            and left.quality != "UNKNOWN" and right.quality != "UNKNOWN"
            and left.native_amount is not None and right.native_amount is not None
            and left.native_amount * right.native_amount < ZERO
            and left.native_amount + right.native_amount == ZERO)


def _principal_flows(events, selected, owner_refs, transit_refs, account_boundary):
    """Match internal movements using authoritative identity, never amount alone."""
    flows, issues = [], []
    internal = defaultdict(list)
    by_ref = {event.event_ref: event for event in events}
    for event in events:
        if event.kind not in PRINCIPAL or event.account_ref not in selected or event.included_in_event_ref:
            continue
        if event.kind not in TRANSFERS:
            flows.append(event)
            continue
        if account_boundary or event.transfer_scope == "EXTERNAL":
            flows.append(event)
        elif event.transfer_scope != "INTERNAL" or not event.transfer_ref:
            issues.append("TRANSFER_SCOPE_UNVERIFIED")
        else:
            counterleg = by_ref.get(event.matched_transfer_leg_ref)
            counterparty = event.counterparty_account_ref
            if counterleg and counterleg.transfer_ref == event.transfer_ref:
                counterparty = counterleg.account_ref
            if counterparty in owner_refs - selected:
                flows.append(event)
            else:
                internal[event.transfer_ref].append(event)
    for ref, legs in internal.items():
        values = [_event_value(leg).value for leg in legs]
        pair = (_same_currency_transfer_pair(legs)
                or (len(legs) >= 2 and len({leg.account_ref for leg in legs}) >= 2
                    and all(value is not None for value in values) and sum(values, ZERO) == ZERO))
        if not pair and ref not in transit_refs:
            issues.append("TRANSFER_RECONCILIATION_UNVERIFIED")
    return flows, tuple(issues)


def _dietz_capital(opening, flows, period, midpoint_event_refs):
    days = Decimal((period.end - period.start).days)
    scaled_weights = tuple(days / 2 if event.event_ref in midpoint_event_refs
                           else Decimal((period.end - event.business_date).days) for event in flows)
    weighted_scaled = sum((event.cny_amount * weight for event, weight in zip(flows, scaled_weights)), ZERO)
    return days, scaled_weights, weighted_scaled, opening * days + weighted_scaled


def _returns(start, end, flows, period, issues, *, midpoint_event_refs=frozenset()):
    flow_total = _sum((_event_value(event) for event in flows), reason="EXTERNAL_FLOW_UNVERIFIED")
    if issues:
        flow_total = _metric(None, "UNKNOWN", *flow_total.reasons, *issues)
    change = _sum((end, _negative(start)), reason="NET_VALUE_CHANGE_UNVERIFIED")
    gain = _sum((change, _negative(flow_total)), reason="NET_GAIN_UNVERIFIED")
    rate = _metric(None, "UNKNOWN", "DIETZ_INPUT_UNVERIFIED")
    if gain.value is not None:
        if any(event.business_date is None for event in flows):
            rate = _metric(None, "UNKNOWN", "FLOW_DATE_UNVERIFIED")
        else:
            days, _, _, denominator_scaled = _dietz_capital(start.value, flows, period, midpoint_event_refs)
            denominator = denominator_scaled / days
            if denominator <= ZERO or denominator.quantize(CENT, rounding=ROUND_HALF_UP) == ZERO:
                rate = _metric(None, "UNKNOWN", "LOW_CAPITAL_BASE")
            else:
                rate = _metric(gain.value * days / denominator_scaled, gain.status, *gain.reasons, rate=True)
    return NetPerformance(opening_value=start, closing_value=end, net_external_flow=flow_total,
                          net_investment_gain=gain, modified_dietz=rate, net_value_change=change)


def _scope_performance(inputs, coverage, opened, closed, value_proofs, refs, events, period, transit=(),
                       scope_ok=True, endpoint_scope=(True, True), account_boundary=False):
    transit_open, transit_close = transit or ((), ())
    transit_refs = {row.transfer_ref for row in (*transit_open, *transit_close)
                    if row.transfer_ref is not None and not row.included_in_component_ref and _component_value(row).value is not None}
    flows, issues = _principal_flows(events, refs, set(coverage), transit_refs, account_boundary)
    if any(coverage[ref].principal_coverage != "COMPLETE" for ref in refs):
        issues += ("PRINCIPAL_COVERAGE_INCOMPLETE",)
    if not scope_ok:
        issues += ("ACCOUNT_SCOPE_INCOMPLETE",)
    metrics = []
    for (accounts, carrying, boundary, end_scope_ok), proofs in zip((
        (opened, transit_open, inputs.opening_boundary, endpoint_scope[0]),
        (closed, transit_close, inputs.closing_boundary, endpoint_scope[1]),
    ), value_proofs, strict=True):
        if boundary is None or not end_scope_ok:
            metrics.append(_metric(None, "UNKNOWN", "BOUNDARY_OR_SCOPE_MISSING"))
            continue
        values = [_qualified_balance(accounts.get(ref), proofs.get(ref)) for ref in sorted(refs)]
        values.extend(_component_value(row) for row in carrying if row.included_in_component_ref is None)
        total = _sum(values)
        if total.value is not None and boundary.payload.reference.get("boundary_basis") == "PO_APPROVED_PARTIAL_OPENING":
            total = _metric(total.value, "ESTIMATED", *total.reasons, "PO_APPROVED_PARTIAL_OPENING")
        metrics.append(total)
    return _returns(*metrics, flows, period, issues)


def _security_rows(accounts, refs):
    positions = defaultdict(list)
    for ref in sorted(refs):
        account = accounts.get(ref)
        if account is None:
            continue
        for row, metric in _owned_components(account):
            if row.kind == "SECURITY":
                positions[ref, row.instrument_ref].append((row, metric))
    return positions


def _end_value(rows, account):
    if rows:
        return _sum(metric for _, metric in rows)
    if _balance(account).value is not None:
        return _metric(ZERO)
    return _metric(None, "UNKNOWN", "INSTRUMENT_BOUNDARY_UNVERIFIED")


def _quantity(rows, account):
    if rows:
        if any(row.quantity is None or row.quality == "UNKNOWN" for row, _ in rows):
            return None
        return sum((row.quantity for row, _ in rows), ZERO)
    return ZERO if _balance(account).value is not None else None


def _base_fee(event):
    """Base-asset fees leave inventory, not a second cash debit."""
    if (event.kind == "EXECUTION" and event.commission_currency
            and event.instrument_ref == f"{event.commission_currency}:CRYPTO"):
        return event.commission
    return ZERO


def _quantity_delta(event):
    # An explicit delta is already net. A trade quantity is gross.
    if event.quantity_delta is not None or event.quantity is None:
        return event.quantity_delta
    execution = event.kind == "EXECUTION"
    directions = {"BUY": 1, "SELL": -1} if execution else {"IN": 1, "OUT": -1}
    sign = directions.get(event.direction)
    if event.direction is not None and sign is None:
        return None
    for amount in (event.native_amount, event.cny_amount):
        if amount:
            implied = 1 if (amount < ZERO) == execution else -1
            if sign is not None and sign != implied:
                return None
            sign = implied
    fee = _base_fee(event)
    if sign is None or fee is None or fee < ZERO or (sign > 0 and fee > abs(event.quantity)):
        return None
    return sign * abs(event.quantity) - fee


def _anchored_price_gains(events, opening, closing, units, final_units, complete):
    """Split a simple long position using period opening value as its basis."""
    unknown = _metric(None, "UNKNOWN", "PRICE_GAIN_SPLIT_UNVERIFIED")
    if not complete or units is None or final_units is None or min(units, final_units) < ZERO:
        return unknown, unknown
    if opening.value is None or closing.value is None:
        return unknown, unknown
    basis, realized = opening.value, ZERO
    quality = _sum((opening, closing, *(_event_value(event) for event in events)))
    if quality.value is None or any(event.kind != "EXECUTION" or event.business_date is None for event in events):
        return unknown, unknown
    for event in sorted(events, key=lambda event: event.business_date):
        delta = _quantity_delta(event)
        amount = event.cny_amount
        if delta is None or not delta or delta * amount >= ZERO or units + delta < ZERO:
            return unknown, unknown
        if delta > ZERO:
            basis -= amount
        else:
            sold_basis = basis if units + delta == ZERO else basis * (-delta) / units
            realized += amount - sold_basis
            basis -= sold_basis
        units += delta
    # Date-only same-day buys and sales do not prove intra-day cost order.
    for day in {event.business_date for event in events}:
        sides = {_quantity_delta(event) > ZERO for event in events if event.business_date == day}
        if len(sides) > 1:
            return unknown, unknown
    if units != final_units:
        return unknown, unknown
    return _metric(realized, quality.status), _metric(closing.value - basis, quality.status)


def _instrument_events(event):
    value = _event_value(event)
    if event.kind in {"SCOPE_CHANGE", "SECURITY_TRANSFER", "RECLASSIFICATION"}:
        return _negative(value)
    return value


def _execution_charges(event):
    """The 4.1 execution amount is gross. Apply only attributable charges."""
    converted = []
    native_fx = (Decimal(1) if event.currency == "CNY"
                 else event.fx_ref.rate if isinstance(event.fx_ref, FXQuote) else None)
    if _base_fee(event):
        converted.append(ZERO)
    elif event.commission_cny is not None:
        converted.append(-event.commission_cny)
    elif event.commission is not None:
        fee_fx = (Decimal(1) if event.commission_currency == "CNY"
                  else native_fx if event.commission_currency == event.currency else None)
        if event.commission == ZERO:
            converted.append(ZERO)
        elif fee_fx is not None and fee_fx > ZERO:
            converted.append(-event.commission * fee_fx)
    if event.taxes == ZERO:
        converted.append(ZERO)
    elif event.taxes is not None and native_fx is not None and native_fx > ZERO:
        converted.append(-event.taxes * native_fx)
    # An adapter can attest a separate fee/tax stream covers any unspecified
    # fields. Legacy B2 projections only attest explicitly supplied charges.
    missing = event.charges_complete is False or (
        event.source_type is not None and event.charges_complete is not True and len(converted) < 2)
    return _metric(sum(converted, ZERO)), missing


def _instrument_row(key, start_rows, end_rows, start_account, end_account, events, covered):
    opening, closing = _end_value(start_rows, start_account), _end_value(end_rows, end_account)
    contributions = [opening, closing, *(_instrument_events(event) for event in events
                     if event.kind in PRINCIPAL | INCOME | {"EXECUTION", "RECLASSIFICATION"}
                     and event.included_in_event_ref is None)]
    charges = [_execution_charges(event) for event in events if event.kind == "EXECUTION"]
    contributions[0] = _negative(opening)
    contributions.extend(metric for metric, _ in charges)
    gain = _sum(contributions) if covered else _metric(None, "UNKNOWN", "ATTRIBUTION_COVERAGE_INCOMPLETE")
    if gain.value is not None and any(unknown for _, unknown in charges):
        gain = _metric(gain.value, "PARTIAL", *gain.reasons, "EXECUTION_CHARGES_INCOMPLETE")
    q0, q1 = _quantity(start_rows, start_account), _quantity(end_rows, end_account)
    quantity_events = [e for e in events if e.included_in_event_ref is None
                       and e.kind in {"EXECUTION", "SECURITY_TRANSFER", "SCOPE_CHANGE", "CORPORATE_ACTION"}]
    deltas = [_quantity_delta(event) for event in quantity_events]
    quantities_balanced = (q0 is not None and q1 is not None
                           and all(delta is not None for delta in deltas)
                           and q0 + sum(deltas, ZERO) == q1)
    quantities_proven = (covered and quantities_balanced
                         and all(event.quality == "FACT" for event in quantity_events)
                         and all(row.quality == "FACT" for row, _ in (*start_rows, *end_rows)))
    if covered and not quantities_balanced:
        gain = _metric(None, "UNKNOWN", "INSTRUMENT_QUANTITY_UNRECONCILED")
    if q1 is not None and q1 != ZERO:
        holding_status = "HELD"
    else:
        holding_status = "CLOSED" if quantities_proven and (q0 != ZERO or any(deltas)) else "UNKNOWN"
    realized, unrealized = _anchored_price_gains(quantity_events, opening, closing, q0, q1, quantities_proven)
    return InstrumentResult(instrument_ref=key, opening_value=opening, closing_value=closing,
                            contribution=gain, holding_status=holding_status,
                            realized_price_gain=realized, unrealized_price_gain=unrealized)


def _class_name(row):
    category = row.canonical_category
    return category if category and category.upper() != "UNKNOWN" else UNCLASSIFIED


_POSITION_KINDS = {"EXECUTION", "SECURITY_TRANSFER", "SCOPE_CHANGE", "CORPORATE_ACTION",
                   "DIVIDEND", "INTEREST", "FEE", "TAX"}


def _consistent_with_receipt(event, proof, by_ref):
    if event.account_ref != proof.account_ref:
        return True
    if event.instrument_ref is None:
        # An unresolved position event might belong to the selected instrument.
        return event.kind not in _POSITION_KINDS
    if event.instrument_ref != proof.instrument_ref:
        return True
    if (event.quality != "FACT" or event.business_date is None or event.issues
            or event.kind in proof.no_activity_kinds or event.kind not in proof.complete_kinds):
        return False
    if event.kind != "SECURITY_TRANSFER" or event.transfer_scope == "EXTERNAL":
        return True
    other = by_ref.get(event.matched_transfer_leg_ref)
    return bool(event.transfer_scope == "INTERNAL" and other and event.transfer_ref
                and other.transfer_ref == event.transfer_ref and other.account_ref != event.account_ref
                and other.kind == event.kind and other.instrument_ref == event.instrument_ref
                and other.matched_transfer_leg_ref == event.event_ref and other.quality == "FACT"
                and other.quantity == event.quantity and {other.direction, event.direction} == {"IN", "OUT"})


def _local_coverage(sources, period, events):
    """A scoped receipt cannot promote account coverage or any sibling position."""
    start = datetime.combine(period.start, datetime.min.time(), BJT)
    end = datetime.combine(period.end, datetime.min.time(), BJT)
    by_ref = {event.event_ref: event for event in events}
    verified = defaultdict(set)
    for source in sources:
        owners = {a.account_ref for a in source.accounts}
        for proof in source.intervals:
            if (not proof.instrument_ref or proof.account_ref not in owners
                    or proof.coverage != "COMPLETE" or proof.reason
                    or proof.start_at > start or proof.end_at < end
                    or not _POSITION_KINDS.issubset(proof.complete_kinds)
                    or not re.fullmatch(r"[0-9a-f]{64}", proof.source_sha256 or "")):
                continue
            if all(_consistent_with_receipt(e, proof, by_ref) for e in events):
                verified[proof.account_ref, proof.instrument_ref].add(proof.source_ref)
    return verified


def _display_value(samples, side, ref, component, metric):
    observation = samples.get((side, ref, component.component_ref))
    if metric.value is not None or not observation or "INCLUDED_COMPONENT_UNVERIFIED" in metric.reasons:
        return metric
    fx = component.fx_quote_to_cny
    return _metric(observation[0], "ESTIMATED", "PINNED_SNAPSHOT_ESTIMATE", observation[1],
                   "OBSERVED_UTC=" + observation[2],
                   "PRICE_AT=" + component.price_at if component.price_at else "PRICE_CLOCK_UNVERIFIED",
                   *(("FX_DATE=" + fx.rate_date,) if fx and fx.rate_date else ()))


def _display_performance(performance, refs, totals, events):
    # Never feed a subtotal back into _returns, the qualified subset or residual.
    changes = {}
    paired = sorted(refs & totals.keys())
    if paired and performance.net_value_change.value is None:
        endpoints = [sum((totals[ref][i] for ref in paired), ZERO) for i in range(2)]
        original = (performance.opening_value, performance.closing_value)
        reasons = ("OBSERVED_ASSETS_ESTIMATED_NOT_NAV", *paired)
        for field, old, amount in zip(("opening_value", "closing_value"), original, endpoints):
            if old.value is None:
                changes[field] = _metric(amount, "PARTIAL", *reasons, *old.reasons)
        if all(old.value is None or old.value == amount for old, amount in zip(original, endpoints)):
            changes["net_value_change"] = _metric(endpoints[1] - endpoints[0], "PARTIAL",
                                                   "VALUE_CHANGE_NOT_GAIN", *reasons)
    if performance.net_external_flow.value is None:
        known = [_event_value(e) for e in events if e.account_ref in refs and e.kind == "EXTERNAL_CASH"
                 and not e.included_in_event_ref and e.business_date and e.cny_amount is not None
                 and e.quality != "UNKNOWN"]
        if known:
            amount = _sum(known)
            changes["net_external_flow"] = _metric(amount.value, "PARTIAL", "OBSERVED_EXTERNAL_CASH_ONLY",
                *performance.net_external_flow.reasons, *amount.reasons,
                *(("ESTIMATED_FX",) if amount.status == "ESTIMATED" else ()))
    return performance.model_copy(update=changes)


def _observed_totals(opened, closed, samples):
    totals = {}
    for ref in opened.keys() & closed.keys():
        pair = []
        for side, account in (("opening_boundary", opened[ref]), ("closing_boundary", closed[ref])):
            rows = list(_owned_components(account))
            if not rows or not all((side, ref, c.component_ref) in samples for c, _ in rows):
                break
            amount = _sum(_display_value(samples, side, ref, c, m) for c, m in rows)
            if amount.value is None:
                break
            pair.append(amount.value)
        if len(pair) == 2:
            totals[ref] = pair
    return totals


def _contributions(opened, closed, refs, events, coverage, bank_refs, local, samples):
    initial, terminal = _security_rows(opened, refs), _security_rows(closed, refs)
    event_map = defaultdict(list)
    for event in events:
        if event.account_ref in refs and event.instrument_ref:
            event_map[event.account_ref, event.instrument_ref].append(event)
    positions, category_open, category_close, category_gains = (defaultdict(list) for _ in range(4))
    for account_ref, key in sorted(set(initial) | set(terminal) | set(event_map), key=lambda item: (item[0], item[1] or "")):
        identity = (account_ref, key)
        left, right = initial.get(identity, ()), terminal.get(identity, ())
        display = {}
        for side, dest, rows, field in (("opening_boundary", category_open, left, "opening_value"),
                                        ("closing_boundary", category_close, right, "closing_value")):
            metrics = [_display_value(samples, side, account_ref, c, m) for c, m in rows]
            for (component, _), metric in zip(rows, metrics):
                dest[_class_name(component)].append(metric)
            if rows:
                display[field] = _sum(metrics)
        items = event_map.get(identity, ())
        covered = coverage[account_ref].attribution_coverage == "COMPLETE" or identity in local
        if key is None:
            category_gains[UNCLASSIFIED].append(_metric(None, "UNKNOWN", "INSTRUMENT_IDENTITY_UNVERIFIED"))
            continue
        row = _instrument_row(key, left, right, opened.get(account_ref), closed.get(account_ref), items, covered)
        positions[key].append(row.model_copy(update=display))
        categories = {_class_name(component) for component, _ in (*left, *right)}
        categories.update(event.category for event in items if event.category)
        if len(categories) == 1:
            category_gains[next(iter(categories))].append(row.contribution)
        elif (row.contribution.status in {"KNOWN", "ESTIMATED"}
              and any(event.kind == "RECLASSIFICATION" for event in items)):
            split = defaultdict(list)
            reallocations = [event for event in items if event.kind == "RECLASSIFICATION"]
            if (all(event.category and event.cny_amount is not None for event in reallocations)
                    and sum((event.cny_amount for event in reallocations), ZERO) == ZERO
                    and all(event.category or event.kind == "CORPORATE_ACTION" for event in items)):
                for endpoint, sign in ((left, -1), (right, 1)):
                    for component, metric in endpoint:
                        split[_class_name(component)].append(_negative(metric) if sign < 0 else metric)
                for event in items:
                    if (event.kind in PRINCIPAL | INCOME | {"EXECUTION", "RECLASSIFICATION"}
                            and event.included_in_event_ref is None):
                        split[event.category].append(_instrument_events(event))
                        if event.kind == "EXECUTION":
                            split[event.category].append(_execution_charges(event)[0])
                for category, parts in split.items():
                    category_gains[category].extend(parts)
            else:
                category_gains[UNCLASSIFIED].append(row.contribution)
        else:
            category_gains[UNCLASSIFIED].append(row.contribution)

    for endpoints, dest in ((opened, category_open), (closed, category_close)):
        for ref in refs:
            account = endpoints.get(ref)
            if account:
                side = "opening_boundary" if endpoints is opened else "closing_boundary"
                dest[CASH].extend(_display_value(samples, side, ref, c, m)
                                  for c, m in _owned_components(account) if c.kind == "CASH")
    for event in events:
        if (event.account_ref in refs and event.instrument_ref is None
                and event.account_ref not in bank_refs
                and event.kind in {"INTEREST", "CASH_FX"} and event.cash_component_ref
                and event.included_in_event_ref is None):
            category_gains[CASH].append(_event_value(event))
    return positions, category_open, category_close, category_gains


def _partial_sum(metrics):
    values = tuple(metrics)
    known = tuple(metric for metric in values if metric.value is not None)
    if len(values) == len(known) and all(metric.status != "PARTIAL" for metric in values):
        return _sum(known)
    reasons = {reason for metric in values for reason in metric.reasons}
    return _metric(sum((metric.value for metric in known), ZERO), "PARTIAL", *reasons) if known else _metric(
        None, "UNKNOWN", *reasons)


def _compose_instruments(positions):
    for key, rows in sorted(positions.items()):
        status = ("HELD" if any(row.holding_status == "HELD" for row in rows)
                  else "CLOSED" if all(row.holding_status == "CLOSED" for row in rows) else "UNKNOWN")
        metrics = {field: _partial_sum(getattr(row, field) for row in rows) for field in (
            "opening_value", "closing_value", "contribution", "realized_price_gain", "unrealized_price_gain")}
        yield InstrumentResult(instrument_ref=key, holding_status=status, **metrics)


def _category_results(initial, terminal, gains, coverage_ok):
    for category in sorted(set(initial) | set(terminal) | set(gains) | {CASH, UNCLASSIFIED}):
        endpoints = []
        for values in (initial, terminal):
            if category not in values:
                endpoints.append(_metric(ZERO) if coverage_ok else _metric(None, "UNKNOWN", "CATEGORY_COVERAGE_INCOMPLETE"))
            else:
                current = _partial_sum(values[category])
                endpoints.append(_metric(current.value, "PARTIAL", *current.reasons, "CATEGORY_COVERAGE_INCOMPLETE")
                                 if not coverage_ok and current.value is not None else current)
        amount = _partial_sum(gains[category]) if gains.get(category) else _metric(
            None, "UNKNOWN", "CATEGORY_CONTRIBUTION_UNVERIFIED")
        if not coverage_ok and amount.value is not None:
            amount = _metric(amount.value, "PARTIAL", *amount.reasons, "CATEGORY_COVERAGE_INCOMPLETE")
        yield CategoryResult(category=category, opening_value=endpoints[0], closing_value=endpoints[1], contribution=amount)


def _reference(boundary):
    if boundary is not None:
        return BoundaryReference(business_date=boundary.payload.business_date, revision=boundary.revision,
                                 evidence_sha256=boundary.evidence_sha256, captured_at_utc=boundary.payload.captured_at_utc,
                                 status=boundary.status, u1_ref=boundary.payload.reference.get("u1_ref"))


def _digest(inputs, requested, period, request):
    # An observation timestamp alone does not invalidate a page. Input values,
    # source coverage, revisions and the effective scope do.
    payload = inputs.model_dump(mode="json", exclude={"read_at"})
    # Legacy cursors predate the quantity attestation. Bind it only when used.
    for side in ("opening_boundary", "closing_boundary"):
        boundary = payload[side]
        if boundary and not boundary.get("close_projections"):
            for source in boundary["payload"]["sources"]:
                for account in source["accounts"]:
                    for component in account["components"]:
                        component.pop("observed_fact_quality", None)
    selection = request.model_dump(mode="json", exclude={"cursor", "limit", "include_broker_reference"})
    encoded = json.dumps((payload, requested.model_dump(mode="json"), period.model_dump(mode="json"), selection),
                         sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


def _valid_inclusion(event, parent):
    if parent is None or parent.account_ref != event.account_ref or parent.included_in_event_ref is not None:
        return False
    if event.instrument_ref is not None and parent.instrument_ref != event.instrument_ref:
        return False
    if event.kind == "SCOPE_CHANGE":
        return (parent.kind in TRANSFERS and parent.transfer_scope in {"INTERNAL", "EXTERNAL"}
                and event.direction in {"IN", "OUT"} and event.direction == parent.direction)
    return event.kind in INCOME


def _boundary_proofs(inputs):
    by_date = {proof.business_date: proof.sources for proof in inputs.boundary_qualifications}
    return tuple(
        {group.source: group for group in by_date.get(state.payload.business_date, ())} if state else {}
        for state in (inputs.opening_boundary, inputs.closing_boundary)
    )


def _endpoint_scope(inputs, proofs=({}, {}), source=None):
    return tuple(boundary is not None and all(
        (groups[group.source].identity_coverage if group.source in groups else group.coverage) == "COMPLETE"
        for group in boundary.payload.sources if source is None or source == group.source
    ) for boundary, groups in zip((inputs.opening_boundary, inputs.closing_boundary), proofs, strict=True))


def calculate_period_performance(inputs, request, requested, effective, *, in_progress=False, _samples=None):
    """Pure computation. Input is bound and versioned by the 4.1 reader."""
    with localcontext() as context:
        context.prec = 60
        return _calculate(inputs, request, requested, effective, in_progress, _samples or {})


def _calculate(inputs, request, requested, effective, in_progress, samples):
    if effective.end <= effective.start:
        raise ValueError("PERFORMANCE_RANGE_INVALID")
    for state, day in ((inputs.opening_boundary, effective.start), (inputs.closing_boundary, effective.end)):
        if state and state.payload.business_date != day:
            raise ValueError("PERFORMANCE_BOUNDARY_DATE_MISMATCH")
    digest = _digest(inputs, requested, effective, request)
    if samples:
        encoded = json.dumps(sorted(samples.items()), default=str, separators=(",", ":"))
        digest = sha256((digest + encoded).encode()).hexdigest()
    offset = 0
    if request.cursor:
        raw_offset, expected_digest = request.cursor.split(".")
        if expected_digest != digest:
            raise ValueError("PERFORMANCE_RESULT_CHANGED")
        offset = int(raw_offset)
    opened, closed = _boundary_accounts(inputs.opening_boundary), _boundary_accounts(inputs.closing_boundary)
    boundary_proofs = _boundary_proofs(inputs)
    value_proofs = tuple(
        {row.account_ref: row for group in groups.values() for row in group.accounts}
        for groups in boundary_proofs
    )
    sources = {source.source: source for source in inputs.sources}
    cover = {account.account_ref: account for source in sources.values() for account in source.accounts}
    accounts = set(cover)
    if request.account_ref and request.account_ref not in accounts:
        raise ValueError("PERFORMANCE_ACCOUNT_NOT_FOUND")
    events = _events_in_period(inputs.events, effective)
    event_by_ref = {event.event_ref: event for event in events}
    invalid_inclusions = {
        event.event_ref for event in events if event.included_in_event_ref
        and not _valid_inclusion(event, event_by_ref.get(event.included_in_event_ref))
    }
    if invalid_inclusions:
        events = tuple(event.model_copy(update={
            "quality": "UNKNOWN", "included_in_event_ref": None,
            "issues": (*event.issues, "PERFORMANCE_EVENT_INCLUSION_UNVERIFIED"),
        }) if event.event_ref in invalid_inclusions else event for event in events)

    def for_refs(refs, *, transit=(), scope_ok=True, endpoint_scope=(True, True), account_boundary=False):
        return _scope_performance(inputs, cover, opened, closed, value_proofs, refs, events, effective,
                                  transit, scope_ok, endpoint_scope, account_boundary)

    account_results = {
        ref: AccountResult(account_ref=ref, principal_coverage=cover[ref].principal_coverage,
                           attribution_coverage=cover[ref].attribution_coverage, reasons=cover[ref].reasons,
                           performance=for_refs({ref}, account_boundary=True))
        for ref in sorted(accounts)
    }
    source_results = []
    for source in SOURCES:
        proof = sources[source]
        refs = {account.account_ref for account in proof.accounts}
        identity = proof.identity_coverage or proof.coverage
        complete = identity == "COMPLETE"
        source_results.append(SourceResult(
            source=source, coverage=proof.coverage,
            principal_coverage=_coverage(identity, (account.principal_coverage for account in proof.accounts)),
            attribution_coverage=_coverage(identity, (account.attribution_coverage for account in proof.accounts)),
            performance=for_refs(refs, scope_ok=complete, endpoint_scope=_endpoint_scope(inputs, boundary_proofs, source)),
            accounts=tuple(account_results[ref] for ref in sorted(refs)), reasons=proof.reasons))

    scope_ok = all((source.identity_coverage or source.coverage) == "COMPLETE" for source in sources.values())
    transit = tuple(state.payload.transit if state else () for state in (inputs.opening_boundary, inputs.closing_boundary))
    portfolio = for_refs(accounts, transit=transit, scope_ok=scope_ok, endpoint_scope=_endpoint_scope(inputs, boundary_proofs))
    subset = None
    if portfolio.net_investment_gain.value is None:
        qualified = {ref for ref, row in account_results.items() if row.performance.net_investment_gain.value is not None}
        if qualified:
            partial = for_refs(qualified, account_boundary=len(qualified) == 1)
            if partial.net_investment_gain.value is not None:
                subset = QualifiedSubset(account_refs=tuple(sorted(qualified)), performance=NetPerformance(**{
                    name: _metric(metric.value, "PARTIAL", *metric.reasons, "QUALIFIED_SUBSET",
                                  *(("QUALIFIED_SUBSET_ESTIMATED",) if metric.status == "ESTIMATED" else ()),
                                  rate=name == "modified_dietz")
                    if metric.value is not None else metric for name, metric in partial
                }))

    detail_refs = {request.account_ref} if request.account_ref else accounts
    bank_refs = {account.account_ref for key in ("CMB_CHAOCHAOBAO", "HSBC_ONE")
                 for account in sources[key].accounts} & detail_refs
    local = _local_coverage(inputs.sources, effective, events)
    positions, left, right, gains = _contributions(opened, closed, detail_refs, events, cover, bank_refs, local, samples)
    instruments = tuple(_compose_instruments(positions))
    if request.instrument_ref:
        instruments = tuple(item for item in instruments if item.instrument_ref == request.instrument_ref)
        if not instruments:
            raise ValueError("PERFORMANCE_INSTRUMENT_NOT_FOUND")
    # A registered cash-only bank's verified gain belongs in cash. Tagged cash
    # income for that same account was already included in its total.
    gains[CASH].extend(account_results[ref].performance.net_investment_gain for ref in sorted(bank_refs))
    complete_values = ((all(_endpoint_scope(inputs)) or bool(request.account_ref))
                       and all(_balance(endpoint.get(ref)).value is not None
                               for endpoint in (opened, closed) for ref in detail_refs))
    categories = tuple(_category_results(left, right, gains, complete_values))
    if samples or any(e.kind == "EXTERNAL_CASH" for e in events):
        totals = _observed_totals(opened, closed, samples)
        def shown(performance, refs):
            return _display_performance(performance, refs, totals, events)
        portfolio = shown(portfolio, accounts)
        for ref, account in account_results.items():
            account_results[ref] = account.model_copy(update={"performance": shown(account.performance, {ref})})
        source_results = [source.model_copy(update={
            "performance": shown(source.performance, {a.account_ref for a in source.accounts}),
            "accounts": tuple(account_results[a.account_ref] for a in source.accounts),
        }) for source in source_results]
    selected = account_results.get(request.account_ref)
    target = selected.performance if selected else portfolio
    assigned = sum((row.contribution.value for row in categories if row.contribution.value is not None), ZERO)
    total = target.net_investment_gain
    attribution_gap = invalid_inclusions or any(
        row.contribution.status in {"PARTIAL", "UNKNOWN"} for row in categories
    )
    residual_quality = "PARTIAL" if attribution_gap else total.status
    unallocated = (_metric(total.value - assigned, residual_quality, *total.reasons)
                   if total.value is not None else _metric(None, "UNKNOWN", "NET_GAIN_UNVERIFIED"))
    value_evidence = {ref for proofs in value_proofs for proof in proofs.values() for ref in proof.evidence_refs}
    for (account, key), receipts in local.items():
        if account in detail_refs and key in positions:
            value_evidence.update(receipts)
    page = instruments[offset:offset + request.limit] if request.dimension in ("all", "instrument") else ()
    next_offset = offset + len(page)
    return PerformanceResult(
        requested_period=requested, effective_period=effective, period_in_progress=in_progress,
        opening_boundary=_reference(inputs.opening_boundary), closing_boundary=_reference(inputs.closing_boundary),
        scope_revision=inputs.scope_revision, evidence_digest=digest,
        evidence_refs=tuple(sorted(set(inputs.evidence_refs) | value_evidence | {event.evidence_ref for event in events
                                                               if event.evidence_ref})),
        portfolio=portfolio, sources=tuple(source_results), subset=subset, selected_account=selected,
        categories=categories if request.dimension in ("all", "category") else (), instruments=page,
        instruments_total=len(instruments), closed_count=sum(row.holding_status == "CLOSED" for row in instruments),
        next_cursor=f"{next_offset}.{digest}" if page and next_offset < len(instruments) else None,
        unallocated=unallocated,
        issues=("PERFORMANCE_EVENT_INCLUSION_UNVERIFIED",) if invalid_inclusions else (),
    )


def _coverage(source, values):
    observed = {source, *values}
    return observed.pop() if len(observed) == 1 else "PARTIAL"


def _period_source():
    name = "backend.services.portfolio_history.period_inputs"
    try:
        return import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        raise ValueError("PERFORMANCE_INPUTS_UNAVAILABLE") from None


def query_performance(session, portfolio_id, request, *, at=None):
    """Backend entry point for the existing C→D read-only Session."""
    request = PerformanceRequest.model_validate(request)
    at = at or datetime.now(timezone.utc)
    if at.utcoffset() is None:
        raise ValueError("PERFORMANCE_CLOCK_INVALID")
    connection = session.connection()
    if (connection.dialect.name != "sqlite" or not connection.exec_driver_sql("PRAGMA query_only").scalar()
            or not connection.connection.driver_connection.in_transaction):
        raise ValueError("PERFORMANCE_READ_SNAPSHOT_REQUIRED")
    requested, in_progress = resolve_period(request, at.astimezone(BJT).date())
    provider = _period_source()
    end = requested.end
    today = at.astimezone(BJT).date()
    if in_progress:
        end = provider.latest_business_date(session, portfolio_id, requested.start, min(end, today))
        if end is None or end <= requested.start:
            return _unavailable(requested, at, portfolio_id, request)
        if end > min(requested.end, today):
            raise ValueError("PERFORMANCE_BOUNDARY_DATE_MISMATCH")
    elif end > today + DAY:
        raise ValueError("PERFORMANCE_RANGE_IN_FUTURE")
    effective = Period(start=requested.start, end=end)
    from .period_observations import observations
    raw = provider.read_period_inputs(session, portfolio_id, effective.start, effective.end)
    inputs = PeriodInputsV1.model_validate(raw)
    if inputs.portfolio_id != portfolio_id:
        raise ValueError("PERFORMANCE_PORTFOLIO_MISMATCH")
    return calculate_period_performance(inputs, request, requested, effective, in_progress=in_progress,
                                        _samples=observations(session, raw, inputs, BJT))


def _unavailable(requested, at, portfolio_id, request):
    from .period_performance_contracts import SourceCoverage

    inputs = PeriodInputsV1(portfolio_id=portfolio_id, scope_revision="unknown", read_at=at,
                           opening_boundary=None, closing_boundary=None,
                           sources=tuple(SourceCoverage(source=source, coverage="UNKNOWN") for source in SOURCES))
    # A one-day placeholder is only an internal arithmetic guard. No date is
    # returned as an actual cutoff when no usable day is stored.
    effective = Period(start=requested.start, end=requested.start + DAY)
    result = calculate_period_performance(inputs, request, requested, effective, in_progress=True)
    return result.model_copy(update={"effective_period": None, "issues": ("NO_STORED_CLOSING_BOUNDARY",)})
