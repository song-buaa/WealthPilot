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
from .weekly_assets import marks
from .weekly_returns import DAY, INVALID, account_rows, bound_books, fx, returns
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


def project(session, pid, folder, result):
    period = result.effective_period
    if period is None:
        return None
    raw = PeriodInputsV1.model_validate(read_period_inputs(session, pid, period.start, period.end))
    if raw.portfolio_id != pid:
        raise ValueError("PORTFOLIO_MISMATCH")
    source_accounts = {s.source: tuple(a.account_ref for a in s.accounts) for s in raw.sources}
    valid = {(source, ref) for source, refs in source_accounts.items() for ref in refs}
    owners = {src: owner for src, owner in bound_books(session, pid, folder).items()
              if (src, owner[1].account_ref) in valid}
    rates = lru_cache(None)(lambda day: fx(session, pid, owners, day))
    with localcontext() as ctx:
        ctx.prec = 60
        opening = marks(session, pid, folder, owners, period.start, rates)
        closing = marks(session, pid, folder, owners, period.end, rates)
        rows, notes = account_rows(session, pid, period, owners, raw.events, rates)
        accounts = []
        for source in SOURCES:
            before, after = opening.get(source), closing.get(source)
            row = next((r for r in rows if r.source == source), None)
            conditional = None
            if row is not None:
                conditional = {"qualification": "CONDITIONAL_ESTIMATE", "currency": "CNY",
                               "performance": returns([row], period).model_dump(mode="json"),
                               "account_ref": owners[source][1].account_ref,
                               "source_coverage": "ACCOUNT_ONLY" if len(source_accounts[source]) != 1 else "BOUND_ACCOUNT",
                               "basis": row.observed, "evidence_refs": list(row.evidence_refs),
                               "assumptions": ["RECENT_REFERENCE_FX", "EXISTING_PRINCIPAL_RECONCILIATION"]}
            account = {"source": source, "account_refs": list(source_accounts[source]),
                       "reference_account_ref": owners[source][1].account_ref if source in owners else None,
                       "opening": _mark(before), "closing": _mark(after),
                       "conditional_estimate": conditional, "reason": notes.get(source)}
            if source in (*BANK_ITEMS, "BINANCE_SPOT"):
                account["not_applicable"] = ["SECURITIES_MARGIN_FINANCING", "SECURITIES_SETTLEMENT"]
            if source in BANK_ITEMS:
                owned = [e for e in raw.events if e.account_ref in source_accounts[source]]
                account["bank_approximation"] = _bank_approximation(source, before, after, owned)
            if len(source_accounts[source]) > 1:
                for key in ("opening", "closing"):
                    if account[key]["value"] is not None:
                        account[key]["status"] = "PARTIAL"
                account["scope_limitation"] = "REFERENCE_DOES_NOT_CERTIFY_ALL_SOURCE_ACCOUNTS"
            accounts.append(account)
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
            if estimate and matches:
                gain = estimate['performance']['net_investment_gain']['value']
                if gain is not None:
                    account['unallocated_diagnostic_difference'] = str(Decimal(gain) - sum(
                        (Decimal(p['gross_price_contribution']) for p in matches), Decimal(0)))
        coverage = {"opening_sources": [s for s in SOURCES if s in opening],
                    "closing_sources": [s for s in SOURCES if s in closing],
                    "conditional_return_sources": [r.source for r in rows if len(source_accounts[r.source]) == 1],
                    "conditional_account_refs": [owners[r.source][1].account_ref for r in rows]}
    if not opening and not closing and not rows and not prices:
        return None
    reference_totals = {}
    for side in ("opening", "closing"):
        known = [a[side] for a in accounts if a[side]["value"] is not None]
        reference_totals[side] = {"status": ("ESTIMATED" if len(known) == len(SOURCES) and all(m["status"] == "ESTIMATED" for m in known) else "PARTIAL") if known else "UNKNOWN",
                                  "value": str(sum((Decimal(m["value"]) for m in known), Decimal(0))) if known else None,
                                  "covered_sources": len(known)}
    payload = {"period": period.model_dump(mode="json"), "currency": "CNY", "accounts": accounts,
               "coverage": coverage, "reference_asset_totals": reference_totals, "gross_price_contributions": prices,
               "gross_category_contributions": {k: {"value": str(v), "quality": "PARTIAL",
                                                        "qualification": "COVERED_GROSS_PRICE_ONLY"}
                                                for k, v in sorted(categories.items())},
               "gross_instrument_ranking": [{"instrument_ref": k, "gross_price_contribution": str(v),
                                             "quality": "PARTIAL", "qualification": "COVERED_GROSS_PRICE_ONLY"}
                                             for k, v in sorted(instruments.items(), key=lambda item: (-item[1], item[0]))],
               "price_contribution_gaps": missing, "formal_evidence_digest": result.evidence_digest,
               "qualification": "REFERENCE_AND_CONDITIONAL_ONLY"}
    return {**payload, "evidence_digest": sha256(canonical(payload)).hexdigest()}
