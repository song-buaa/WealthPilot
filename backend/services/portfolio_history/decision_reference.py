"""Qualified decision references from the existing weekly evidence paths.

This is a projection, not an alternative formal performance calculation. In
particular a reference asset mark does not prove either principal or return.
"""
from functools import lru_cache
from decimal import Decimal, localcontext
from hashlib import sha256
from .daily_state import BANK_ITEMS, SOURCES
from .period_performance_contracts import PeriodInputsV1
from .period_inputs import read_period_inputs
from .period_performance import _metric, _principal_flows, _returns
from collections import defaultdict
from datetime import date, datetime, timezone
from pydantic_core import to_jsonable_python
from .weekly_assets import marks
from .decision_portfolio_scenario import external_flow_scenario
from .decision_flow_plan import conditional_portfolio, verified_route_pairs
from .decision_attribution import aligned_attribution
from .flexible_reference import SCOPE as NATIVE_BRIDGE
from .ibkr_decision_scenario import read_scenarios
from .decision_snapshot import broker_observation, unchanged_ibkr_row, ibkr_funded_cash_row, tiger_cash_row
from .decision_snapshot import ibkr_boundary_observation
from .ibkr_activity_bridge import ibkr_activity_row
from .tiger_cash_bridge import read_tiger_cash_bridge
from .bank_decision_facts import bank_decision_facts
from .bank_balance_estimate import BANK_CONFLICTS, bank_balance_estimate, hsbc_notice_replay
from .weekly_returns import DAY, INVALID, Row, account_rows, bound_books, fx, returns, dietz_details
from .weekly_report import priced_sources
from backend.services.weekly_investment.report_workflow import canonical


def _mark(mark):
    if mark is None:
        return {"status": "UNKNOWN", "value": None}
    return {"status": "ESTIMATED" if mark.complete else "PARTIAL", "value": str(mark.amount),
            "currency": "CNY", "basis": mark.detail, "evidence_refs": list(mark.evidence_refs),
            "native_balances": {k: str(v) for k,v in mark.native_balances.items()} if mark.native_balances else None,
            "fx_rates": {k: str(v) for k,v in mark.fx_rates.items()} if mark.fx_rates else None,
            "categories": {key: str(value) for key, value in sorted(mark.categories.items())}}


def _bank_approximation(source, opening, closing, events):
    if opening is None or closing is None:
        return None
    fx_reference = None
    if opening.native_balances is not None and opening.fx_rates is not None and closing.fx_rates is not None:
        currencies = set(opening.native_balances)
        if currencies <= opening.fx_rates.keys() and currencies <= closing.fx_rates.keys():
            fx_reference = str(sum((opening.native_balances[c] * (closing.fx_rates[c] - opening.fx_rates[c])
                                    for c in currencies), Decimal(0)))
    return {"qualification": "PO_APPROVED_ZERO_RETURN_APPROXIMATION", "quality": "ESTIMATED",
            "currency": "CNY" if source == "CMB_CHAOCHAOBAO" else "NATIVE_CURRENCIES",
            "native_investment_gain": "0", "principal_flow": None, "modified_dietz": None,
            "fx_effect_cny": None, "opening_exposure_fx_reference_cny": fx_reference,
            "opening_exposure_fx_qualification": "ESTIMATED_OPENING_EXPOSURE_ONLY" if fx_reference is not None else "UNKNOWN",
            "observed_activity": [event.model_dump(mode="json", include={
                "event_ref", "kind", "account_ref", "business_date", "event_at", "date_precision", "currency",
                "native_amount", "cny_amount", "quality", "transfer_scope", "matched_transfer_leg_ref"})
                for event in events],
            "assumptions": ["IGNORE_ROUTINE_CASH_MANAGEMENT_INTEREST",
                "PRINCIPAL_AND_FX_NOT_CERTIFIED_BY_ZERO_APPROXIMATION"]}


def _cash_management_reference(account, period, events):
    """PO cash-only assumption across a CMB reset, never a cash-flow bridge."""
    approximation = account.get("bank_approximation") or {}
    facts = account.get("bank_funding_reference") or {}
    refs = account["account_refs"]
    if (account["source"] != "CMB_CHAOCHAOBAO" or account.get("conditional_estimate") is not None
            or len(refs) != 1 or not refs[0] or account.get("reference_account_ref") not in (None, refs[0])
            or approximation.get("qualification") != "PO_APPROVED_ZERO_RETURN_APPROXIMATION"
            or approximation.get("currency") != "CNY" or approximation.get("native_investment_gain") != "0"
            or set(facts.get("reasons", ())) != {"CMB_SAME_ANCHOR_UNAVAILABLE", "BANK_NOTICE_COVERAGE_UNVERIFIED"}
            or facts.get("source") != account["source"] or not facts.get("evidence_refs")
            or facts.get("principal_flow") is not None or facts.get("reconciled_observed_flow") is not None
            or approximation.get("principal_flow") is not None or approximation.get("modified_dietz") is not None
            or any(e.kind not in {"CASH_TRANSFER", "EXTERNAL_CASH"} or e.currency != "CNY"
                   or e.quality == "UNKNOWN" or e.issues for e in events)):
        return None
    evidence = []
    for endpoint in (account["opening"], account["closing"]):
        if (endpoint.get("status") not in ("ESTIMATED", "PARTIAL") or not endpoint.get("evidence_refs")
                or endpoint.get("currency") != "CNY"
                or endpoint.get("native_balances") != {"CNY": endpoint.get("value")}
                or endpoint.get("fx_rates") != {"CNY": "1"}
                or not Decimal(endpoint["value"]).is_finite() or Decimal(endpoint["value"]) < 0):
            return None
        evidence.extend(endpoint["evidence_refs"])
    # No external leg or Modified Dietz denominator follows from the re-anchor.
    return dict(qualification=approximation["qualification"], account_ref=refs[0],
                period=period.model_dump(mode="json"), currency="CNY",
                gain_cny=approximation["native_investment_gain"],
                assumed_rate="0" if Decimal(account["opening"]["value"]) > 0 else None,
                evidence_refs=sorted(set(evidence + facts["evidence_refs"])))


def _bank_observed_row(source, before, after, facts):
    """Only observed, reconciled bank legs under the approved interest approximation."""
    if before is None or after is None or facts["reconciled_observed_flow"] is None:
        return None
    transfers = facts["observed_flows"]
    if ((not transfers and not facts.get("prior_period_adjustment_flows"))
            or any(t["cny_amount"] is None for t in transfers)):
        return None
    flows = tuple((date.fromisoformat(t["business_date"]), t["cny_amount"]) for t in transfers)
    if sum((amount for _, amount in flows), Decimal(0)) != facts["reconciled_observed_flow"]:
        return None
    corrected = facts.get("corrected_opening_reference")
    opening_value = before.amount if corrected is None else corrected
    residual = after.amount-opening_value-facts["reconciled_observed_flow"]
    expected = Decimal(0)
    if source == "HSBC_ONE":
        if facts["opening_exposure_fx_reference_cny"] is None or facts["flow_fx_reference_cny"] is None:
            return None
        expected = facts["opening_exposure_fx_reference_cny"] + facts["flow_fx_reference_cny"]
    if abs(residual-expected) > Decimal("0.02"):
        return None
    assumptions = tuple(facts["assumptions"])+("OBSERVED_BANK_FLOWS_RECONCILED_NOT_FULL_COVERAGE",)
    description = "已观察银行通知与历史登记回放勾稽；PO批准本币利息零近似；本金覆盖仍为条件"
    if corrected is not None and corrected != before.amount:
        assumptions += ("LATE_PRIOR_PERIOD_CASH_ADJUSTS_DECISION_OPENING_ONLY",)
        description += "；已证前期迟到流水单列修正本期估算期初，原冻结保留"
    return Row(source, opening_value, after.amount, flows, description,
               tuple(facts["evidence_refs"]), assumptions)


def _bank_row_with_observations(source, before, after, facts, generic, events):
    observed = _bank_observed_row(source, before, after, facts)
    if facts.get("prior_period_adjustment_flows"):
        # The independently observed late evidence may change the reference
        # opening even when current-period activity is empty.
        return observed
    if "CMB_SAME_ANCHOR_UNAVAILABLE" in facts.get("reasons", ()):
        # Even a generic no-event row cannot carry the old account balance
        # across a manual reset as an economic gain or loss.
        return None
    if not facts["observed_flows"]:
        return generic
    # The same raw event identity is required to corroborate a formal principal
    # projection. A similar amount/date from an independent bank notice cannot
    # implicitly certify the generic row or portfolio scope.
    by_ref = {event.event_ref: event for event in events}
    verified = True
    for flow in facts["observed_flows"]:
        event = by_ref.get(flow["event_ref"])
        if (event is None or event.quality == "UNKNOWN" or event.currency != flow["currency"]
                or event.native_amount != flow["native_amount"]
                or event.business_date is None or event.business_date.isoformat() != flow["business_date"]):
            verified = False
            break
    if generic is not None and verified and observed is not None:
        def daily(flows):
            result = defaultdict(Decimal)
            for day, amount in flows:
                result[day] += amount
            return dict(result)
        if (daily(generic.flows) == daily(observed.flows)
                and (generic.opening, generic.closing) == (observed.opening, observed.closing)):
            return generic
    return observed


def _reviewed_rows(period, owners, rows):
    """Prefer an exact previously accepted CNY window to a later proxy calculation."""
    selected = {row.source: row for row in rows}
    for source, (_, book) in owners.items():
        window = next((w for w in getattr(book, "reviewed", ()) if w.period == period), None)
        if window is not None:
            selected[source] = Row(source, window.opening, window.closing,
                                   tuple((flow.day, flow.amount) for flow in window.flows),
                                   f"已审核人民币期间估算 {window.opening_date}–{window.closing_date}",
                                   window.evidence)
    return list(selected.values())


def _qualified_mark_row(source, period, account, before, after, raw):
    if account.principal_coverage != "COMPLETE" or before is None or after is None:
        return None
    if source in BANK_ITEMS:
        if before.native_balances is None or after.native_balances is None:
            return None
    elif not before.complete or not after.complete or before.evidence_refs == after.evidence_refs:
        return None
    refs = {account.account_ref}
    flows, issues = _principal_flows(raw.events, refs, refs, set(), True)
    if issues or any(e.cny_amount is None or e.quality == "UNKNOWN" or e.business_date is None
                     or not period.start <= e.business_date < period.end for e in flows):
        return None
    return Row(source, before.amount, after.amount, tuple((e.business_date, e.cny_amount) for e in flows),
               "同期间已证本金及参考净值；估值按实际观察时间", tuple(sorted(set(
                   [*before.evidence_refs, *after.evidence_refs, *(e.event_ref for e in flows)]))))


def _manual_guojin_row(account, before, after, raw, period):
    """PO-approved manual ledger: the absence of a posted cash movement is zero
    only inside the user-maintained inventory and cash scope."""
    if (before is None or after is None or not before.complete or not after.complete
            or not before.manual_anchor or not after.manual_anchor
            or before.valuation_day is None or after.valuation_day is None
            or before.valuation_day > after.valuation_day):
        return None
    if (not before.latest_manual_prices or not after.latest_manual_prices
            or getattr(raw, "opening_boundary", None) is None
            or getattr(raw, "closing_boundary", None) is None):
        return None
    events = [event for event in raw.events if event.account_ref == account.account_ref]
    from .period_events import PRINCIPAL_KINDS
    flows, refs = [], {before.manual_anchor, after.manual_anchor, *before.evidence_refs, *after.evidence_refs}
    for event in events:
        if getattr(event, "kind", None) is None:
            return None
        if event.kind not in PRINCIPAL_KINDS or event.included_in_event_ref:
            continue
        if (event.kind not in ("CASH_TRANSFER", "EXTERNAL_CASH") or event.quality == "UNKNOWN"
                or event.business_date is None or event.cny_amount is None
                or not period.start <= event.business_date < period.end):
            return None
        flows.append((event.business_date, event.cny_amount))
        refs.add(event.event_ref)
    return Row("GUOJIN", before.amount, after.amount, tuple(flows),
               f"人工维护持仓与现金，按实际历史行情日 {before.valuation_day}–{after.valuation_day}；已登记本金优先，未登记本金按零估算",
               tuple(sorted(refs)),
               ("PO_MANUAL_LEDGER_ASSUMPTION", "ASSUMES_NO_UNRECORDED_MANUAL_ACCOUNT_ACTIVITY"),
               principal_reconciled=True)


def _full_portfolio(period, rows, raw):
    # Account-level conditional amounts alone cannot prove portfolio principal.
    if any(NATIVE_BRIDGE in r.assumptions for r in rows):
        return None
    coverage = {s.source: s.accounts for s in raw.sources}
    if set(coverage) != set(SOURCES) or set(row.source for row in rows) != set(SOURCES):
        return None
    if any("OBSERVED_BANK_FLOWS_RECONCILED_NOT_FULL_COVERAGE" in row.assumptions for row in rows):
        return None
    if any(len(accounts) != 1 for accounts in coverage.values()):
        return None
    strict = all(s.identity_coverage == "COMPLETE" and
                 s.accounts[0].principal_coverage == "COMPLETE" for s in raw.sources)
    if not strict:
        # A real independent conditional cash/quantity bridge can qualify
        # decision returns, but it cannot repair a changed account scope.
        formal = {s.source: s for s in raw.sources}
        if any(not row.principal_reconciled and formal[row.source].accounts[0].principal_coverage != "COMPLETE"
               for row in rows):
            return None
        expected = {source: accounts[0].account_ref for source, accounts in coverage.items()}
        for state in (getattr(raw, "opening_boundary", None), getattr(raw, "closing_boundary", None)):
            if state is None or {s.source: a.account_ref for s in state.payload.sources for a in s.accounts} != expected:
                return None
            if any(len(s.accounts) != 1 for s in state.payload.sources):
                return None
    refs = {accounts[0].account_ref for accounts in coverage.values()}
    # Cross-period transfers require evidence of carried in-transit value. No
    # in-transit approximation is introduced in this diagnostic projection.
    for row in rows:
        ref = coverage[row.source][0].account_ref
        events, issues = _principal_flows(raw.events, {ref}, refs, set(), True)
        actual, estimated = defaultdict(Decimal), defaultdict(Decimal)
        if issues or any(e.cny_amount is None or e.quality == "UNKNOWN" or e.business_date is None for e in events):
            return None
        for e in events:
            actual[e.business_date] += e.cny_amount
        for day, amount in row.flows:
            estimated[day] += amount
        # Use a tight, scale-aware rounding tolerance, never a missing or opposite leg.
        if actual.keys() != estimated.keys() or any(
                actual[day] * estimated[day] < 0 or abs(actual[day] - estimated[day]) > min(Decimal(30), max(Decimal(1), abs(actual[day])*Decimal('0.001')))
                for day in actual):
            return None
    external, issues = _principal_flows(raw.events, refs, refs, set(), False)
    if issues or any(e.cny_amount is None or e.quality == "UNKNOWN" or e.business_date is None
                     or not period.start <= e.business_date < period.end for e in external):
        return None
    return _returns(_metric(sum(r.opening for r in rows), "ESTIMATED"),
                    _metric(sum(r.closing for r in rows), "ESTIMATED"), external, period, ())


def _portfolio_reference(accounts, period, rows, raw, *, scenario_rates=None):
    """Aggregate only independently supported, same-period CNY gain amounts.

    A partial amount has no combined Dietz denominator. Bank local-interest
    approximations do not certify principal or a foreign-currency return.
    """
    included, excluded = [], []
    for account in accounts:
        source = account["source"]
        estimate = account.get("conditional_estimate")
        gain = (estimate or {}).get("performance", {}).get("net_investment_gain", {})
        if (estimate and estimate["source_coverage"] == "BOUND_ACCOUNT"
                and not (account.get("flexible_reference") or {}).get("registered_observation_sides")
                and gain.get("value") is not None and gain.get("status") == "ESTIMATED"):
            included.append({"source": source, "value": gain["value"], "qualification": "CONDITIONAL_ESTIMATE"})
        elif (source == "CMB_CHAOCHAOBAO" and account.get("bank_approximation") and not account.get("scope_limitation")
              and ("bank_funding_reference" not in account or account.get("cash_management_reference"))):
            included.append({"source": source, "value": "0", "qualification": "PO_APPROVED_ZERO_RETURN_APPROXIMATION"})
        else:
            excluded.append({"source": source, "reason": account.get("reason") or "CNY_RETURN_OR_PRINCIPAL_UNPROVEN"})
    partial_wallet = any((account.get("flexible_reference") or {}).get("registered_observation_sides")
                         for account in accounts)
    full = None if partial_wallet else _full_portfolio(period, rows, raw)
    has_measured_estimate = any(row["qualification"] == "CONDITIONAL_ESTIMATE" for row in included)
    all_account_estimates = (len(included) == len(SOURCES)
                             and all(row['qualification'] == 'CONDITIONAL_ESTIMATE' for row in included))
    account_sum = sum((Decimal(row['value']) for row in included), Decimal(0)) if all_account_estimates else None
    portfolio_gain = full.net_investment_gain.value if full else None
    scenario = None
    if full is None and not partial_wallet and scenario_rates is not None and not any(NATIVE_BRIDGE in row.assumptions for row in rows):
        try:
            if not any(NATIVE_BRIDGE in row.assumptions for row in rows):
                scenario = external_flow_scenario(period, rows, raw, scenario_rates)
        except INVALID:
            pass
    return {"period": period.model_dump(mode="json"), "currency": "CNY",
            "full_six_source_net_gain": full.net_investment_gain.model_dump(mode="json") if full else {"status": "UNKNOWN", "value": None},
            "full_six_source_modified_dietz": full.modified_dietz.model_dump(mode="json") if full else {"status": "UNKNOWN", "value": None},
            "full_six_source_performance": full.model_dump(mode="json") if full else None,
            "external_flow_scenario": scenario,
            "six_account_gain_sum": {"status": "ESTIMATED" if account_sum is not None else "UNKNOWN",
                "value": str(account_sum) if account_sum is not None else None,
                "qualification": "ACCOUNT_GAIN_SUM_NOT_EXTERNAL_PRINCIPAL_PROOF",
                "difference_vs_portfolio": str(account_sum-portfolio_gain) if account_sum is not None and portfolio_gain is not None else None},
            "covered_gain_subtotal": {"status": "PARTIAL" if has_measured_estimate else "UNKNOWN",
                "value": str(sum((Decimal(row["value"]) for row in included), Decimal(0))) if has_measured_estimate else None,
                "included": included, "excluded": excluded,
                "modified_dietz": {"status": "UNKNOWN", "value": None},
                "qualification": "SUM_OF_SAME_PERIOD_ACCOUNT_GAIN_ESTIMATES_ONLY"},
            "reason": "RECONCILED_SAME_PERIOD_EXTERNAL_PRINCIPAL" if full else "SIX_SOURCE_PRINCIPAL_AND_COMPARABLE_CNY_RETURN_NOT_PROVEN"}


def _ibkr_endpoint(session, pid, owner, record, day, retained):
    """Check the dedicated observation even if an earlier analysis won the B-1 selection.

    Keep the frozen document immutable. Only the decision layer may use the
    independently attested run, and it must still name the same account scope.
    """
    if not record or retained is None or getattr(retained, "near_boundary", False):
        return retained
    try:
        group, = [g for g in record["payload"]["sources"] if g["source"] == "IBKR"]
        account, = group["accounts"]
        if account["account_ref"] != owner[1].account_ref or account["source_coverage"] != "COMPLETE":
            return retained
        candidate = ibkr_boundary_observation(session, pid, owner, day)
    except INVALID:
        return retained
    if not candidate or not candidate.near_boundary or not candidate.net_value_certified:
        return retained
    return candidate


def _unresolved_principal(events):
    # Disclose independently observed legs even when a missing account prevents
    # the six-source matcher from running. Never infer a route from a balance.
    return [dict(source=e.source_type, event_ref=e.event_ref, business_date=e.business_date.isoformat()
                 if e.business_date else None, currency=e.currency, scope="UNKNOWN",
                 qualification="ACCOUNT_PRINCIPAL_ONLY_COUNTERPARTY_UNPROVEN")
            for e in events if e.kind in ("CASH_TRANSFER", "EXTERNAL_CASH", "SECURITY_TRANSFER")
            and not e.included_in_event_ref and e.quality == "FACT" and e.transfer_scope == "UNKNOWN"]


def project(session, pid, folder, result):
    period = result.effective_period
    if period is None:
        return None
    document = read_period_inputs(session, pid, period.start, period.end)
    raw = PeriodInputsV1.model_validate(document)
    if raw.portfolio_id != pid:
        raise ValueError("PORTFOLIO_MISMATCH")
    source_accounts = {s.source: tuple(a.account_ref for a in s.accounts) for s in raw.sources}
    valid = {(source, ref) for source, refs in source_accounts.items() for ref in refs}
    owners = {src: owner for src, owner in bound_books(session, pid, folder).items()
              if (src, owner[1].account_ref) in valid}
    # Keep PeriodInputs, account identities, archived B-1 and formal returns byte-stable.
    from .boundary_selection import select
    observations = {}
    selection = {}
    for label, day in (("opening", period.start), ("closing", period.end)):
        key = label + "_boundary"
        retained = document.get(key)
        chosen, reasons = select(folder, pid, day, retained, owners)
        selection[label] = {"checks": reasons}
        if chosen:
            capture = next(iter(chosen.values()))
            selection[label].update(capture_digest=capture["evidence_sha256"],
                                    retained_digest=retained["evidence_sha256"])
        observations[label] = {source: chosen.get(source, retained) for source in owners}

    rates = lru_cache(None)(lambda day: fx(session, pid, owners, day))
    with localcontext() as ctx:
        ctx.prec = 60
        opening = marks(session, pid, folder, owners, period.start, rates)
        closing = marks(session, pid, folder, owners, period.end, rates)
        snapshots = {}
        persisted_observations = {}
        observed_activity = {}
        tiger_fills = ()
        for source in ("IBKR", "TIGER"):
            if source in owners:
                first = broker_observation(session, pid, source, owners[source],
                                           observations["opening"][source], period.start)
                last = broker_observation(session, pid, source, owners[source],
                                          observations["closing"][source], period.end)
                persisted_observations[source] = (first, last)
                if (source == "IBKR" and len(source_accounts[source]) == 1
                        and not any(w.period == period for w in getattr(owners[source][1], "reviewed", ()))):
                    first = _ibkr_endpoint(session, pid, owners[source], document.get("opening_boundary"),
                                           period.start, first)
                    last = _ibkr_endpoint(session, pid, owners[source], document.get("closing_boundary"),
                                          period.end, last)
                snapshots[source] = (first, last)
                if not any(w.period == period for w in getattr(owners[source][1], "reviewed", ())):
                    if first and first.net_value_certified:
                        opening[source] = first.mark
                    if last and last.net_value_certified:
                        closing[source] = last.mark
        partial_rows = {}
        rows, notes = account_rows(session, pid, period, owners, raw.events, rates, partial_rows=partial_rows, folder=folder)
        if ("IBKR" in snapshots and len(source_accounts["IBKR"]) == 1
                and not any(w.period == period for w in getattr(owners["IBKR"][1], "reviewed", ()))):
            _, book = owners["IBKR"]
            first, last = snapshots["IBKR"]
            owned = [event for event in raw.events if event.account_ref == book.account_ref]
            observed = unchanged_ibkr_row(period, book, first, last, owned)
            if observed is None:
                try:
                    observed = ibkr_funded_cash_row(period, first, last, owned,
                        lambda day, currency: fx(session, pid, owners, day, currency=currency))
                except INVALID:
                    pass
            if (observed is None and first and last and (getattr(first, "near_boundary", False) or getattr(last, "near_boundary", False))
                    and period.start < period.end):
                activity = {}
                try:
                    observed = ibkr_activity_row(session, pid, folder, owners["IBKR"], period,
                                                 first, last, owned, activity=activity, opening_proxy=opening.get("IBKR"),
                                                 all_events=raw.events, tiger_book=owners.get("TIGER", (None, None))[1],
                                                 rates=lambda day, currency: fx(session, pid, owners, day, currency=currency)[2])
                except INVALID:
                    observed = None
                if observed is not None and activity:
                    observed_activity["IBKR"] = activity
            if observed is not None:
                if "NY_OPEN_NAV_PROXY_BJT_NEAR_CLOSE" not in observed.assumptions:
                    opening["IBKR"] = first.mark
                closing["IBKR"] = last.mark
                rows = [row for row in rows if row.source != "IBKR"] + [observed]
                notes.pop("IBKR", None)
        if "TIGER" in snapshots and len(source_accounts["TIGER"]) == 1:
            from .period_inputs import _account_aliases
            first, last = snapshots["TIGER"]
            _, book = owners["TIGER"]
            if (first and last and first.run_id != last.run_id
                    and not any(w.period == period for w in getattr(book, "reviewed", ()))):
                try:
                    first_at = datetime.fromisoformat(first.observed_at).replace(tzinfo=timezone.utc)
                    last_at = datetime.fromisoformat(last.observed_at).replace(tzinfo=timezone.utc)
                    evidence = read_tiger_cash_bridge(folder, pid, book.account_ref,
                                                      _account_aliases(session, pid), first_at, last_at)
                    if evidence is not None:
                        observed_activity['TIGER'] = dict(
                            qualification='BOOKING_CLOCK_OBSERVATIONS_NOT_EXECUTION_TIMES',
                            entries=[{k: item.get(k) for k in ('kind','symbol','currency','amount','booked_at',
                                'source_business_date','event_ref','source_sha256','time_precision','fx_pair_ref')}
                                for item in evidence['entries']],
                            principal=evidence['principal'], unresolved=evidence['unresolved'],
                            evidence_refs=evidence['evidence_sha256'])
                    observed = tiger_cash_row(period, first, last, evidence,
                                             lambda day, currency: fx(session, pid, owners, day, currency=currency),
                                             [event for event in raw.events if event.account_ref == book.account_ref])
                    if observed is not None:
                        rows = [row for row in rows if row.source != "TIGER"] + [observed]
                        opening["TIGER"], closing["TIGER"] = first.mark, last.mark
                        from .tiger_transactions import read_executions
                        tiger_fills = [(e, item) for e, item in read_executions(
                            folder, pid, _account_aliases(session, pid), period.start, period.end)
                            if e["account_ref"] == book.account_ref and first_at < datetime.fromisoformat(e["event_at"]) <= last_at]
                        notes.pop("TIGER", None)
                except INVALID:
                    pass
        rows = _reviewed_rows(period, owners, rows)
        # If the source has no qualified period return, show both actual fresh
        # frozen observations instead of making a stale broker NAV look flat.
        # The partial asset reference is still not a qualified net return.
        stale_references = {}
        for source, (first, last) in snapshots.items():
            if any(row.source == source for row in rows):
                continue
            if first and last and first.run_id != last.run_id:
                opening[source], closing[source] = first.mark, last.mark
            elif period.end-period.start == DAY:
                # Old broker-native NAV may still be informative, but cannot
                # stand in for an independent Beijing-day endpoint.
                stale_references[source] = {'opening': _mark(opening.get(source)),
                                            'closing': _mark(closing.get(source)),
                                            'qualification': 'OLDER_BROKER_REFERENCE_NOT_DAILY_NET_ASSET'}
                opening.pop(source, None)
                closing.pop(source, None)
                if first:
                    opening[source] = first.mark
                if last and (not first or first.run_id != last.run_id):
                    closing[source] = last.mark
        covered = {s.source: s.accounts for s in raw.sources}
        for source in SOURCES:
            if len(covered[source]) == 1 and not any(r.source == source for r in rows):
                # A bound Spot account must pass its inventory/wallet evidence path.
                # Generic endpoint eligibility cannot override contradictory wallet evidence.
                if source == "BINANCE_SPOT" and source in owners:
                    continue
                candidate = _qualified_mark_row(source, period, covered[source][0], opening.get(source), closing.get(source), raw)
                if candidate is None and source == "GUOJIN":
                    candidate = _manual_guojin_row(covered[source][0], opening.get(source), closing.get(source), raw, period)
                if candidate is not None:
                    rows.append(candidate)
                    notes.pop(source, None)
        if ("IBKR" in snapshots and period.end-period.start == DAY
                and all(getattr(x, "near_boundary", False) for x in snapshots["IBKR"])
                and not any(r.source == "IBKR" for r in rows)):
            notes["IBKR"] = "已获两端近界观察；纽约活动结单、现金或持仓未完整勾稽，本金待核"
        bank_facts = {}
        for source in BANK_ITEMS:
            if len(source_accounts[source]) != 1:
                continue
            before, after = opening.get(source), closing.get(source)
            try:
                facts = bank_decision_facts(session, pid, source, period, owners=owners,
                                            period_events=raw.events, opening=before, closing=after, include_late_observed=True)
                replay_verified = source != "HSBC_ONE"
                if source == "HSBC_ONE":
                    read_at = datetime.now(timezone.utc)
                    revised_before, prior_notices, initial_reasons = hsbc_notice_replay(
                        session, pid, period.start, before, read_at=read_at)
                    revised_after, final_notices, final_reasons = hsbc_notice_replay(
                        session, pid, period.end, after, read_at=read_at)
                    if revised_before is not None and revised_after is not None:
                        replay_verified = True
                        before, after = revised_before, revised_after
                        opening[source], closing[source] = before, after
                        by_ref = {e['event_ref']: e for e in facts['observed_flows']}
                        for e in final_notices:
                            if period.start.isoformat() <= e['business_date'] < period.end.isoformat():
                                by_ref.setdefault(e['event_ref'], e)
                        facts['observed_flows'] = list(by_ref.values())
                    else:
                        facts['reasons'].extend((*initial_reasons, *final_reasons))
                generic = next((row for row in rows if row.source == source), None)
                candidate = _bank_row_with_observations(
                    source, before, after, facts, generic,
                    [event for event in raw.events if event.account_ref in source_accounts[source]])
                # The PO-approved residual is an account decision approximation,
                # never a substitute for proof of the portfolio external flow.
                conflict = bool(BANK_CONFLICTS.intersection(facts['reasons'])) or not replay_verified
                if conflict:
                    candidate = None
                if candidate is None or candidate is not generic:
                    owned = [e for e in raw.events if e.account_ref in source_accounts[source]]
                    # A known principal leg remains a dated fact even if overall
                    # coverage is incomplete. Do not treat it as implied residual.
                    existing = {e['event_ref'] for e in facts['observed_flows']}
                    principal = [e for e in owned if e.kind in ('CASH_TRANSFER', 'EXTERNAL_CASH')
                                 and not e.included_in_event_ref]
                    unrepresented = [e for e in principal if e.event_ref not in existing]
                    conflicting_sources = bool(existing and unrepresented)
                    if not existing:
                        for e in unrepresented:
                            if (e.quality != 'UNKNOWN' and e.currency and e.native_amount is not None
                                    and e.business_date is not None and period.start <= e.business_date < period.end):
                                facts['observed_flows'].append(dict(event_ref=e.event_ref,
                                    business_date=e.business_date.isoformat(), currency=e.currency,
                                    native_amount=e.native_amount, cny_amount=e.cny_amount,
                                    transfer_scope=e.transfer_scope, evidence_refs=list(e.evidence_refs)))
                            else:
                                conflicting_sources = True
                    # Non-routine bank income or fees need their own consistent treatment.
                    qualified = (not conflict and not conflicting_sources and before is not None and after is not None
                                 and not (source == 'CMB_CHAOCHAOBAO' and
                                          'CMB_SAME_ANCHOR_UNAVAILABLE' in facts['reasons'])
                                 and before.native_balances is not None and after.native_balances is not None
                                 and not any(e.kind in ('FEE', 'DIVIDEND', 'INTEREST', 'FINANCING_INTEREST', 'TAX', 'FX_CONVERSION') for e in owned))
                    estimated, detail = bank_balance_estimate(source, period, before, after, facts,
                        endpoints_qualified=qualified,
                        fx_lookup=lambda day, currency: fx(session, pid, owners, day, currency=currency)[2])
                    facts['balance_implied_reference'] = detail
                    if estimated is not None:
                        candidate = estimated
                bank_facts[source] = to_jsonable_python(facts)
                rows = [row for row in rows if row.source != source]
                if candidate is not None:
                    rows.append(candidate)
                    notes.pop(source, None)
                elif generic is not None:
                    notes[source] = "独立银行通知与通用本金资格未充分一致，暂不计算账户收益"
            except INVALID:
                bank_facts[source] = {"qualification": "REFERENCE_PARTIAL",
                                      "reasons": ["BANK_OBSERVATIONS_UNAVAILABLE"]}
                rows = [row for row in rows if row.source != source]
                notes[source] = "银行独立通知证据读取不可用"
        from backend.services.broker_sync.binance.earn import read_boundary_reference, reconcile_boundary_references, period_scope_issue
        from .weekly_returns import boundary
        earn_reference = {}
        wallet = None
        if 'BINANCE_SPOT' in owners:
            spot_start = observations["opening"]["BINANCE_SPOT"]
            spot_end = observations["closing"]["BINANCE_SPOT"]
            from .spot_evidence import wallet_reference
            if len(source_accounts['BINANCE_SPOT']) == 1 and owners["BINANCE_SPOT"][1].account_ref == source_accounts["BINANCE_SPOT"][0]:
                wallet = wallet_reference(session, pid, *owners['BINANCE_SPOT'], period,
                    boundaries=(spot_start, spot_end))
            for label, day in (("opening", period.start), ("closing", period.end)):
                value = read_boundary_reference(session, pid, owners['BINANCE_SPOT'],
                    observations[label]['BINANCE_SPOT'], boundary(day))
                if value is not None:
                    earn_reference[label] = value
        spot_scope_incomplete = ('BINANCE_SPOT' in owners and period_scope_issue(
            session, pid, owners['BINANCE_SPOT'], spot_start,
            spot_end, boundary(period.start), boundary(period.end)) is not None)
        spot_only = next((row for row in rows if row.source == 'BINANCE_SPOT'), None) if spot_scope_incomplete else None
        if spot_scope_incomplete:
            rows = [row for row in rows if row.source != 'BINANCE_SPOT']
            notes['BINANCE_SPOT'] = '同户活期产品边界或本金待核，原现货条件结果单列，完整账户收益暂不计算'
        # Use one economic inventory at both boundaries. The independent
        # observations below remain available even if principal fails.
        flexible = None
        if wallet and spot_scope_incomplete:
            from .flexible_reference import combined_reference
            bridge_row, flexible = combined_reference(
                session, pid, *owners['BINANCE_SPOT'], period, raw.events, rates, folder,
                (spot_start, spot_end))
            if (bridge_row and (flexible or {}).get("registered_wallets_consumed") is not True
                    and not (flexible or {}).get("registered_observation_sides")
                    and any(wallet.get(side, {}).get("registered_wallets_observed")
                            for side in ("opening", "closing"))):
                # Keep the observation as evidence; do not substitute the
                # narrower inventory for the registered account.
                bridge_row = None
                notes["BINANCE_SPOT"] = "已勾稽现货与活期；合约钱包未纳入该数量桥，整户收益待核"
            elif bridge_row:
                estimate, opening['BINANCE_SPOT'], closing['BINANCE_SPOT'] = bridge_row
                rows.append(estimate)
                notes.pop('BINANCE_SPOT', None)
            else:
                gaps = set((flexible or {}).get("limits", ()))
                if "FLEXIBLE_BOUND_PRODUCT_OR_HISTORY_MISSING" in gaps:
                    notes['BINANCE_SPOT'] = '持有的底层产品身份或两端历史覆盖待核；停用整户估算'
                elif "BINANCE_FLEXIBLE_POSITION_HISTORY_NOT_COVERED" in gaps:
                    notes['BINANCE_SPOT'] = '本窗口活期活动记录未覆盖至两端，保留已核观察'
                elif (flexible or {}).get("bridge_issue"):
                    notes['BINANCE_SPOT'] = '活期原币数量、钱包本金或奖励入账未对齐，未按余额差补流'
                else:
                    notes['BINANCE_SPOT'] = '同户现货与活期底层数量、价格或本金尚未勾稽；不按凭证张数估值'
        ibkr_scenarios = ()
        if 'IBKR' in owners and len(source_accounts['IBKR']) == 1 and not any(r.source == 'IBKR' for r in rows):
            try:
                ibkr_scenarios = read_scenarios(folder, owners['IBKR'][1], period,
                    lambda day,currency: fx(session,pid,owners,day,currency=currency)[2], raw.events)
            except INVALID:
                pass
        accounts = []
        for source in SOURCES:
            before, after = opening.get(source), closing.get(source)
            row = next((r for r in rows if r.source == source), None)
            conditional = None
            if row is not None:
                conditional = {"qualification": "CONDITIONAL_ESTIMATE", "currency": "CNY",
                               "performance": returns([row], period).model_dump(mode="json"),
                               "dietz": dietz_details([row], period),
                               "account_ref": owners[source][1].account_ref if source in owners else source_accounts[source][0],
                               "source_coverage": "ACCOUNT_ONLY" if len(source_accounts[source]) != 1 else "BOUND_ACCOUNT",
                               "basis": row.observed, "evidence_refs": list(row.evidence_refs),
                               "period": period.model_dump(mode="json"),
                               "assumptions": list(row.assumptions) if row.assumptions else ["RECENT_REFERENCE_FX", "EXISTING_PRINCIPAL_RECONCILIATION"]}
            account = {"source": source, "account_refs": list(source_accounts[source]),
                       "reference_account_ref": owners[source][1].account_ref if source in owners else None,
                       "opening": _mark(before), "closing": _mark(after),
                       "conditional_estimate": conditional, "reason": notes.get(source)}
            if source == 'BINANCE_SPOT' and wallet:
                account['wallet_reference'] = wallet
                if flexible:
                    account['flexible_reference'] = flexible
                    if flexible.get('quantity_bridge') == 'RECONCILED_CONDITIONAL_SCOPE':
                        account["wallet_reference"] = {**wallet, "superseded_scope_only": True}
                if row is not None and NATIVE_BRIDGE in row.assumptions:
                    account['scope_limitation'] = (
                        'REGISTERED_WALLETS' if (flexible or {}).get("registered_wallets_consumed") is True
                        else 'SPOT_AND_BOUND_FLEXIBLE_ONLY')
            if source == 'BINANCE_SPOT' and earn_reference:
                account['earn_boundary_reference'] = earn_reference
                bridge = reconcile_boundary_references(session, pid, owners.get('BINANCE_SPOT'), earn_reference)
                if bridge is not None:
                    account['earn_native_observation_bridge'] = bridge
                if spot_only is not None:
                    account['spot_only_conditional_estimate'] = returns([spot_only], period).model_dump(mode='json')
            if source == 'IBKR' and ibkr_scenarios:
                account['decision_scenarios'] = [dict(qualification='DECISION_SCENARIO_NOT_ACTUAL_POSTING',
                    state=assumption['state'], performance=returns([scenario_row],period).model_dump(mode='json'),
                    hypothetical_funding_weight='0.5' if scenario_row.midpoint_flow_indices else None,
                    funding_event_time=None, timing_qualification='ARRIVAL_CLOCK_UNKNOWN',
                    evidence_refs=list(scenario_row.evidence_refs), assumptions=list(scenario_row.assumptions))
                    for scenario_row,assumption in ibkr_scenarios]
            if source in stale_references:
                account['older_broker_reference'] = stale_references[source]
            if source in snapshots:
                first, last = snapshots[source]
                account["daily_snapshot_reference"] = {
                    "opening": _mark(first.mark if first else None),
                    "closing": _mark(last.mark if last else None),
                    "quality": "ESTIMATED" if first and last and first.net_value_certified
                               and last.net_value_certified else "PARTIAL",
                    "qualification": "FROZEN_ACCOUNT_OBSERVATIONS_NOT_A_PRINCIPAL_PROOF",
                    "same_observation": bool(first and last and first.run_id == last.run_id),
                }
                frozen_first, frozen_last = persisted_observations[source]
                if (first, last) != (frozen_first, frozen_last):
                    account["daily_snapshot_reference"].update(
                        qualification="BOUND_MIDNIGHT_OBSERVATION_NOT_A_FROZEN_RESTATEMENT",
                        retained_opening=_mark(frozen_first.mark if frozen_first else None),
                        retained_closing=_mark(frozen_last.mark if frozen_last else None))
            if source in (*BANK_ITEMS, "BINANCE_SPOT"):
                account["not_applicable"] = ["SECURITIES_MARGIN_FINANCING", "SECURITIES_SETTLEMENT"]
            if source in BANK_ITEMS:
                owned = [e for e in raw.events if e.account_ref in source_accounts[source]]
                account["bank_approximation"] = _bank_approximation(source, before, after, owned)
                account["bank_funding_reference"] = bank_facts.get(source)
                cash = _cash_management_reference(account, period, owned)
                if cash is not None:
                    account["cash_management_reference"] = cash
                if bank_facts.get(source, {}).get("observed_flows"):
                    observed_activity[source] = {"qualification": "BANK_FLOW_OBSERVATIONS_NOT_FULL_COVERAGE",
                                                 "entries": bank_facts[source]["observed_flows"]}
            if source in partial_rows and conditional is None:
                effective, partial = partial_rows[source]
                account["partial_period_estimate"] = {"qualification": "CONDITIONAL_ESTIMATE_PARTIAL_PERIOD",
                    "period": effective.model_dump(mode="json"), "currency": "CNY",
                    "account_ref": owners[source][1].account_ref,
                    "performance": returns([partial], effective).model_dump(mode="json"),
                    "basis": partial.observed, "evidence_refs": list(partial.evidence_refs)}
            if len(source_accounts[source]) > 1:
                for key in ("opening", "closing"):
                    if account[key]["value"] is not None:
                        account[key]["status"] = "PARTIAL"
                account["scope_limitation"] = "REFERENCE_DOES_NOT_CERTIFY_ALL_SOURCE_ACCOUNTS"
            accounts.append(account)
        # The account row and each component bridge share actual endpoint evidence.
        # Existing independent price views stay available as diagnostic observations.
        aligned = {}
        for source in SOURCES:
            row = next((r for r in rows if r.source == source), None)
            if row is None or len(source_accounts[source]) != 1:
                aligned[source] = {"quality":"UNKNOWN","reason":"SAME_PERIOD_ACCOUNT_RETURN_UNAVAILABLE"}
                continue
            owned = [e for e in raw.events if e.account_ref == source_accounts[source][0]]
            aligned[source] = aligned_attribution(row,opening.get(source),closing.get(source),owned,
                bank_detail=bank_facts.get(source,{}).get("balance_implied_reference"),
                bound_fills=tiger_fills if source=="TIGER" else (),
                cash_activity=observed_activity.get(source) if source in ("TIGER", "IBKR") else None,
                flexible=flexible if NATIVE_BRIDGE in row.assumptions else None)
        prices, missing = [], []
        try:
            r0, r1 = rates(period.start-DAY), rates(period.end-DAY)
        except INVALID:
            missing.append("REFERENCE_FX_UNAVAILABLE")
            r0 = r1 = None
        if r0 is not None and r1 is not None:
            for source in sorted(owners):
                parts, refs, gaps = priced_sources(session, pid, folder, period, raw, owners, (source,), r0[2], r1[2])
                missing.extend(gaps)
                for instrument, category, start, end, gain, buys, basis in parts:
                    prices.append({"source": source, "instrument_ref": instrument, "category": category,
                                   "opening_value": str(start), "closing_value": str(end),
                                   "gross_price_contribution": str(gain), "new_buy_price_effect": str(buys),
                                   "quality": "ESTIMATED", "qualification": "GROSS_PRICE_ONLY",
                                   "basis": basis, "evidence_refs": sorted(set(refs)),
                                   "assumptions": ["GROSS_PRICE_EFFECT_EXCLUDES_FEES_AND_INCOME", "UNOBSERVED_INTRAPERIOD_ACTIVITY_NOT_CERTIFIED"]})
        legacy_prices = prices
        if any(a.get("instruments") is not None for a in aligned.values()):
            prices = []
            for source, a in aligned.items():
                for item in a.get("instruments", ()):
                    prices.append({"source":source, **item,
                                   "quality":"ESTIMATED","qualification":"GROSS_PRICE_ONLY",
                                   "basis":a["opening_basis"]+" / "+a["closing_basis"],
                                   "evidence_refs":a["evidence_refs"],
                                   "assumptions":["SAME_RETURN_ENDPOINT_PRICE_EFFECT_EXCLUDES_FX_AND_INCOME"]})
        categories, instruments = {}, {}
        for part in prices:
            category = part['category']
            instrument = part['instrument_ref']
            gain = Decimal(part['gross_price_contribution'])
            categories[category] = categories.get(category, Decimal(0)) + gain
            instruments[instrument] = instruments.get(instrument, Decimal(0)) + gain
        for account in accounts:
            estimate = account['conditional_estimate']
            matches = [p for p in prices if p['source'] == account['source']]
            account['aligned_attribution'] = aligned[account['source']]
            if estimate and matches:
                gain = estimate['performance']['net_investment_gain']['value']
                if gain is not None:
                    account['unallocated_diagnostic_difference'] = str(Decimal(gain) - sum(
                        (Decimal(p['gross_price_contribution']) for p in matches), Decimal(0)))
        coverage = {"opening_sources": [s for s in SOURCES if s in opening],
                    "closing_sources": [s for s in SOURCES if s in closing],
                    "conditional_return_sources": [r.source for r in rows if len(source_accounts[r.source]) == 1],
                    "conditional_account_refs": [owners[r.source][1].account_ref if r.source in owners else source_accounts[r.source][0] for r in rows]}
    if not opening and not closing and not rows and not prices:
        return None
    reference_totals = {}
    for side in ("opening", "closing"):
        known = [a[side] for a in accounts if a[side]["value"] is not None]
        reference_totals[side] = {"status": ("ESTIMATED" if len(known) == len(SOURCES) and all(m["status"] == "ESTIMATED" for m in known) else "PARTIAL") if known else "UNKNOWN",
                                  "value": str(sum((Decimal(m["value"]) for m in known), Decimal(0))) if known else None,
                                  "covered_sources": len(known)}
    # The account cash bridge has already deducted this deposit. A sensitivity
    # that assumes all unmatched cash external must never count the two legs again.
    receipts = {leg["event_ref"]: leg["bank_event_ref"]
                for leg in observed_activity.get("IBKR", {}).get("principal", ())
                if leg.get("bank_event_ref")}
    portfolio = _portfolio_reference(accounts, period, rows, raw,
                   scenario_rates=None if receipts else lambda day,currency: fx(session,pid,owners,day,currency=currency)[2])
    pairs = []
    with localcontext() as ctx:
        ctx.prec=60
        diagnostics=[]
        try:
            pairs, registered=verified_route_pairs(session,folder,owners,period,raw,observed_activity) if len(rows)==len(SOURCES) else ([],set())
            if any(NATIVE_BRIDGE in row.assumptions for row in rows):
                diagnostics.append("SPOT_EARN_PRINCIPAL_NOT_CERTIFIED")
                conditional=None
            else:
                conditional=conditional_portfolio(period,rows,raw,
                    lambda day,currency: fx(session,pid,owners,day,currency=currency)[2] if currency!="CNY" else Decimal(1),
                    observed_activity,bank_facts,pairs,registered_routes=registered,diagnostics=diagnostics)
        except INVALID:
            conditional=None
            diagnostics.append("CONDITIONAL_EVIDENCE_UNAVAILABLE_OR_CONFLICT")
        # Prefer the existing stronger complete-principal gate whenever it
        # qualifies. The conditional route plan is the fallback, not a competing
        # estimate for a window with independently certified external flow.
        existing=portfolio.get("full_six_source_performance")
        if existing is not None:
            refs={a.account_ref for source in raw.sources for a in source.accounts}
            external,issues=_principal_flows(raw.events,refs,refs,set(),False)
            if not issues:
                strict_row=Row("PORTFOLIO",sum(r.opening for r in rows),sum(r.closing for r in rows),
                    tuple((e.business_date,e.cny_amount) for e in external),"reconciled external principal")
                account_sum=sum((returns([r],period).net_investment_gain.value for r in rows),Decimal(0))
                conditional=dict(qualification="RECONCILED_SAME_PERIOD_EXTERNAL_PRINCIPAL",
                    performance=existing,dietz=dietz_details([strict_row],period),
                    account_gain_sum=str(account_sum),
                    difference_vs_account_gain_sum=str(Decimal(existing["net_investment_gain"]["value"])-account_sum),
                    external_flow_evidence=[dict(event_ref=e.event_ref,source=e.account_ref,qualification="AUTHORITATIVE_EXTERNAL") for e in external],
                    account_inputs=[dict(source=r.source,opening_cny=str(r.opening),closing_cny=str(r.closing),
                        basis=r.observed,assumptions=list(r.assumptions),evidence_refs=list(r.evidence_refs)) for r in rows])
        if conditional is not None:
            portfolio["conditional_six_source"] = conditional
            portfolio["conditional_six_source_net_gain"] = conditional["performance"]["net_investment_gain"]
            portfolio["conditional_six_source_modified_dietz"] = conditional["performance"]["modified_dietz"]
        else:
            portfolio["conditional_six_source_net_gain"] = {"status":"UNKNOWN","value":None}
            portfolio["conditional_six_source_modified_dietz"] = {"status":"UNKNOWN","value":None}
            portfolio["conditional_six_source_reasons"] = diagnostics
            routed = {bank for bank, receipt, refs in pairs
                      if receipts.get(receipt) == bank and refs and all(refs)}
            pending = [leg for leg in _unresolved_principal(raw.events) if leg["event_ref"] not in routed]
            if routed:
                portfolio["conditional_deposit_pairs"] = [
                    dict(bank_event_ref=a, broker_event_ref=b, evidence_refs=list(proof),
                         qualification="CONDITIONAL_BOUND_RECEIPT_AND_NATIVE_CASH_BRIDGE_DATE_ONLY")
                    for a, b, proof in pairs if a in routed and receipts.get(b) == a]
            if pending:
                portfolio["unresolved_principal_legs"] = pending
                diagnostics.append("UNVERIFIED_TRANSFER_SCOPE_OR_MISSING_COUNTERLEG")
        # Additive bridge across covered account components, not a fictitious
        # complete net attribution. Portfolio translation difference is separate.
        covered = defaultdict(Decimal)
        unresolved = {}
        for source,a in aligned.items():
            for category,value in a.get("categories",{}).items():
                covered[category] += Decimal(value)
            if "unexplained_difference" in a:
                unresolved[source]=a["unexplained_difference"]
        component_total=sum(covered.values(),Decimal(0))
        target = conditional["performance"]["net_investment_gain"]["value"] if conditional else None
        account_total=portfolio["six_account_gain_sum"]["value"]
        covered_gains=sum((Decimal(a["net_investment_gain"]) for a in aligned.values() if "net_investment_gain" in a),Decimal(0))
        attribution_summary=dict(quality="PARTIAL",qualification="CONDITIONAL_ALIGNED_COMPONENTS_ONLY",
            categories={k:str(v) for k,v in sorted(covered.items())},covered_contribution=str(component_total),
            account_unallocated=unresolved,unallocated_account_sources=[s for s in SOURCES if "unexplained_difference" not in aligned[s]],
            account_gain_sum=account_total,covered_account_gain_sum=str(covered_gains),
            covered_account_unexplained_difference=str(covered_gains-component_total),
            account_to_portfolio_translation_difference=conditional["difference_vs_account_gain_sum"] if conditional else None,
            portfolio_unexplained_difference=str(Decimal(target)-component_total) if target is not None else None,
            portfolio_unallocated_after_translation=str(Decimal(account_total)-component_total) if conditional else None)
    if ibkr_scenarios:
        alternatives = []
        for scenario_row, assumption in ibkr_scenarios:
            try:
                scenario = external_flow_scenario(period,[*rows,scenario_row],raw,
                    lambda day,currency: fx(session,pid,owners,day,currency=currency)[2],assumed_transfer=assumption)
                if scenario is not None:
                    alternatives.append(scenario)
            except INVALID:
                pass
        if len(alternatives)==len(ibkr_scenarios):
            portfolio['decision_scenarios']=alternatives
    payload = {"period": period.model_dump(mode="json"), "currency": "CNY", "accounts": accounts,
               "coverage": coverage, "reference_asset_totals": reference_totals,
               "decision_portfolio": portfolio, "aligned_attribution": attribution_summary,
               "independent_price_observations": legacy_prices,
               "gross_price_contributions_basis": "ALIGNED_RETURN_ENDPOINTS" if prices is not legacy_prices else "INDEPENDENT_DIAGNOSTIC_NOT_NET_ATTRIBUTION",
               "observed_activity": to_jsonable_python(observed_activity), "gross_price_contributions": prices,
               "gross_category_contributions": {k: {"value": str(v), "quality": "PARTIAL",
                                                        "qualification": "COVERED_GROSS_PRICE_ONLY"}
                                                for k, v in sorted(categories.items())},
               "gross_instrument_ranking": [{"instrument_ref": k, "gross_price_contribution": str(v),
                                             "quality": "PARTIAL", "qualification": "COVERED_GROSS_PRICE_ONLY"}
                                             for k, v in sorted(instruments.items(), key=lambda item: (-item[1], item[0]))],
               "price_contribution_gaps": missing, "formal_evidence_digest": result.evidence_digest,
               "qualification": "REFERENCE_AND_CONDITIONAL_ONLY"}
    if any(item["checks"] for item in selection.values()):
        payload["account_selection"] = selection
    return {**payload, "evidence_digest": sha256(canonical(payload)).hexdigest()}
