"""Reconcile a published NY overlap against actual BJT account observations.

Cash and accrual are separate statements of one booking, never two gains.
This reader performs no download and never writes period events.
"""
from collections import defaultdict
import json
from datetime import datetime, timezone
from decimal import Decimal as D

from .daily_state import BJT
from .period_inputs import _opaque
from .sources import number, timestamp
from .weekly_returns import DAY, boundary

CODES = {"Dividends": ("DIVIDEND", "dividends"), "Withholding Tax": ("TAX", "withholdingTax")}
ZERO = D(0)


def _agrees(actual, reported):
    """An omitted currency is acceptable only against an explicit exact zero."""
    if not actual.keys() <= reported.keys():
        return False
    for ccy, value in reported.items():
        if ccy not in actual and value:
            return False
        seen = actual.get(ccy, ZERO)
        if value != seen and (ccy not in {"USD", "HKD"} or seen != seen.quantize(D(".01"))
                              or abs(value-seen) >= D(".005")):
            return False
    return True


def _legs(statement, row, period, held, account_ref, *, after_cutoff=False):
    """Use the broker's event clock, not the NY report label, for cash income."""
    trades, = statement.findall("Trades")
    cash, = statement.findall("CashTransactions")
    if len(trades):
        raise ValueError("IBKR_EXECUTION_BRIDGE_REQUIRED")
    day = row.day.strftime("%Y%m%d")
    seen, credits, funding, totals = set(), [], [], defaultdict(D)
    for line in cash:
        key, ccy, kind = line.get("transactionID"), line.get("currency"), line.get("type")
        if (not key or key in seen or line.tag != "CashTransaction"
                or line.get("levelOfDetail") != "DETAIL" or line.get("reportDate") != day):
            raise ValueError("IBKR_CASH_CONFLICT")
        seen.add(key)
        amount = D(number(line.get("amount")))
        if kind == "Deposits/Withdrawals":
            # A date-only notice is insufficient on its own. The caller must
            # independently bind an availability clock and a native cash step.
            if ccy != "HKD" or amount <= 0 or line.get("dateTime") != day or funding:
                raise ValueError("IBKR_DEPOSIT_SCOPE")
            funding.append((ccy, amount))
            totals[ccy, "deposits"] += amount
            continue
        if kind not in CODES:
            raise ValueError("IBKR_UNBOUND_CASH_TYPE")
        code, field = CODES[kind]
        stamp = datetime.fromisoformat(timestamp(line.get("dateTime"), "America/New_York"))
        cutoff = boundary(period.end if after_cutoff else period.start)
        limit = boundary(period.end+DAY if after_cutoff else period.end)
        if (ccy != "USD" or line.get("conid") not in held or not amount
                or (code == "DIVIDEND") != (amount > 0) or not cutoff < stamp < limit):
            raise ValueError("IBKR_INCOME_CLOCK_OR_OWNER")
        totals[ccy, field] += amount
        ref = _opaque("IBKR", account_ref, "cash", key)
        credits.append(dict(kind=code, event_ref=ref+":"+code, currency=ccy, amount=str(amount),
                            event_at=stamp.isoformat(), business_date=stamp.astimezone(BJT).date().isoformat()))
    return credits, funding, totals


def _native_summary(statement, row, totals):
    report, = statement.findall("CashReport")
    opening, closing = {}, {}
    for leg in report:
        currency = leg.get("currency")
        if currency == "BASE_SUMMARY":
            if D(number(leg.get("deposits"))) != row.flow or bool(row.flow) != bool(totals["HKD", "deposits"]):
                raise ValueError("IBKR_DEPOSIT_SUMMARY_CONFLICT")
            continue
        opening[currency] = D(number(leg.get("startingCash")))
        closing[currency] = D(number(leg.get("endingCash")))
        for field in ("dividends", "withholdingTax", "deposits"):
            if D(number(leg.get(field))) != totals[currency, field]:
                raise ValueError("IBKR_DETAILED_ACTIVITY_MISMATCH")
        if (closing[currency] - opening[currency] != sum(totals[currency, field]
                                                        for field in ("dividends", "withholdingTax", "deposits"))
                or any(D(number(leg.get(k))) for k in ("netTradesSales", "netTradesPurchases",
                                                       "commissions", "brokerInterest", "otherFees"))):
            raise ValueError("IBKR_CURRENCY_NOT_RECONCILED")
    if any(ccy not in opening and value for (ccy, _), value in totals.items()):
        raise ValueError("IBKR_CASH_CURRENCY_MISSING")
    return opening, closing


def _prior_deposit_proof(session, folder, owner, period, tiger_book, amount, rates):
    # Don't place an NY date-only leg at BJT midnight. An earlier authenticated
    # route and opening cash already containing that leg are both required.
    from .ibkr_receipt import deposit_leg
    from .period_inputs import read_period_inputs
    from .period_performance_contracts import Period, PeriodInputsV1
    prior = Period(start=period.start-DAY, end=period.start)
    raw = PeriodInputsV1.model_validate(read_period_inputs(session, owner[1].portfolio_id, prior.start, prior.end))
    leg = deposit_leg(session, folder, owner, tiger_book, prior, raw.events, amount, rates)
    return leg["evidence_refs"]


def session_cash(session, folder, owner, period, statement, row, first, tiger_book, rates):
    """Project the overlap, retaining income at its actual NY clock and no prior principal."""
    from .ibkr_activity_bridge import _identity_map, _reconcile_day
    identities = _identity_map(first)
    credits, funding, totals = _legs(statement, row, period, identities, owner[1].account_ref)
    opening, _ = _native_summary(statement, row, totals)
    checks = dict.fromkeys(opening, ZERO)
    # OpeningMode verifies the ending inventory and signed NAV, not activity
    # membership. Native deposits are independently bound below.
    _reconcile_day(statement, row, None, identities, checks, {}, owner[1], [], None, {},
                   confirmed_opening_deposits=dict(funding))
    refs = set()
    if funding:
        if row.day != period.start-DAY or not rates:
            raise ValueError("IBKR_FUNDING_DATE_AMBIGUOUS")
        currency, value = funding[0]
        refs.update(_prior_deposit_proof(session, folder, owner, period, tiger_book, value, rates))
        opening[currency] += value
    if not _agrees(first.cash, opening):
        raise ValueError("IBKR_OPENING_CLOCK_MISMATCH")
    return credits, refs


def _dividend_observation(run):
    info = json.loads(run.context_json)
    record, = [r for r in info["native_account_observations"] if r["tag"] == "AccruedDividend"]
    at = datetime.fromisoformat(record["observed_at"])
    if (record["currency"] != "USD" or record["effective_at"] is not None or at.tzinfo is None
            or at != datetime.fromisoformat(info["native_net_liquidation"]["observed_at"])):
        raise ValueError("IBKR_INCOME_CLOCK_UNBOUND")
    return D(number(record["amount"]))


def check_bookings(session, first, last, marks, entries):
    """Test every retained checkpoint, including an accrual reclassification.

    Signed inventory/cash, same-download accrued dividend and gross AF legs
    must all agree. Do not add this booking to net liquidation again.
    """
    from services.broker_sync.models import PositionSnapshotRun as Run
    accrual = _dividend_observation(session.get(Run, first.run_id))
    for mark in [*marks, last]:
        observed = datetime.fromisoformat(mark.observed_at).replace(tzinfo=timezone.utc)
        cash = defaultdict(D, first.cash)
        for entry in entries:
            stamp = datetime.fromisoformat(entry["event_at"])
            if stamp == observed or stamp <= datetime.fromisoformat(first.observed_at).replace(tzinfo=timezone.utc):
                raise ValueError("IBKR_ENDPOINT_CLOCK_CONFLICT")
            if stamp < observed:
                cash[entry["currency"]] += D(entry["amount"])
        if (not _agrees(mark.cash, cash)
                or _dividend_observation(session.get(Run, mark.run_id)) + cash["USD"] - first.cash["USD"] != accrual):
            raise ValueError("IBKR_CASH_OR_ACCRUAL_BREAK")


def recheck_deposit(statement, row, first, last, owner, leg):
    """A subsequently published, date-only deposit must corroborate, never replace the bridge.

    Reported income outside the BJT interval can follow the closing observation.
    Do not include it, and never use reportDate alone to assign a flow clock.
    """
    from .ibkr_activity_bridge import _identity_map, _reconcile_day
    from .period_performance_contracts import Period
    period = Period(start=row.day, end=row.day+DAY)
    _, funding, totals = _legs(statement, row, period, _identity_map(last), owner[1].account_ref,
                                     after_cutoff=True)
    (currency, value), = funding
    opening, _ = _native_summary(statement, row, totals)
    if ((currency, value) != (leg["currency"], D(leg["amount"])) or not _agrees(first.cash, opening)
            or leg["business_date"] != row.day.isoformat()):
        raise ValueError("IBKR_LATE_DEPOSIT_DISAGREES")
    booked = dict(opening)
    booked[currency] += value
    if not _agrees(last.cash, booked):
        raise ValueError("IBKR_LATE_DEPOSIT_NOT_OBSERVED")
    _reconcile_day(statement, row, None, _identity_map(last), dict(opening), {}, owner[1], [], None, {},
                   confirmed_opening_deposits=dict(funding))


def verify_released_tail(statement, period, last):
    """Recheck a formerly pending NY session after publication.

    The NY close can contain later executions. Examine their actual clocks
    without moving any such trades, marks or flows to the earlier BJT day.
    Unclocked, contradictory, or in-window activities invalidate the fallback.
    """
    cutoff = datetime.fromisoformat(last.observed_at).replace(tzinfo=timezone.utc)
    if cutoff < boundary(period.end):
        raise ValueError("IBKR_INVALID_BJT_WINDOW")
    for section, detail in (("Trades", "Trade"), ("CashTransactions", "CashTransaction")):
        group, = statement.findall(section)
        for item in group:
            stamp = datetime.fromisoformat(timestamp(item.get("dateTime"), "America/New_York"))
            if (item.tag != detail or stamp <= cutoff or item.get("reportDate") != statement.get("toDate")
                    or stamp.astimezone(BJT).date() != period.end):
                raise ValueError("IBKR_LATE_WINDOW_CONFLICT")
