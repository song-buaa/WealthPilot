"""Optional private observations. Never merge these into formal PeriodInputs."""
from datetime import date, timedelta
from decimal import Decimal, DecimalException, localcontext
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, PositiveInt, model_validator

from .broker_reference import _read
from .period_performance import _metric, _returns
from .period_performance_contracts import (
    BrokerReference, BusinessDate, ConditionalEstimate, Contract, Number, Period, PeriodEvent, Ref,
)

DAY = timedelta(days=1)
FOUR = ("IBKR", "TIGER", "GUOJIN", "BINANCE_SPOT")
Hash = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class Flow(Contract):
    day: BusinessDate
    key: Hash
    amount: Number


class Window(Contract):
    """Approved observations only. Never persist a computed return."""
    period: Period
    opening_date: BusinessDate
    closing_date: BusinessDate
    opening: Number
    closing: Number
    flows: tuple[Flow, ...]
    evidence: tuple[Hash, ...] = Field(min_length=1)
    assumptions: tuple[Ref, ...] = Field(min_length=1)
    comparable_group: Ref | None = None

    @model_validator(mode="after")
    def consistent(self):
        start, end = self.period.start, self.period.end
        if (end <= start or not start - 4 * DAY <= self.opening_date <= start
                or not max(start, end - 4 * DAY) <= self.closing_date < end
                or (not self.flows and "REPORTED_NO_FLOW" not in self.assumptions)
                or any(not start <= f.day < end for f in self.flows)
                or len({f.key for f in self.flows}) != len(self.flows)):
            raise ValueError("INVALID_ESTIMATE_WINDOW")
        return self


class Daily(Contract):
    day: BusinessDate
    nav: Number
    flow: Number
    sha: Hash


class Evidence(Contract):
    version: Literal[1]
    portfolio_id: PositiveInt
    source: Literal["IBKR", "TIGER", "BINANCE_SPOT", "GUOJIN"]
    account_ref: Ref
    owner_digest: Hash
    reviewed: tuple[Window, ...] = ()
    daily: tuple[Daily, ...] = Field(default=(), max_length=4000)
    native: tuple[BrokerReference, ...] = ()

    @model_validator(mode="after")
    def unique(self):
        if (len({d.day for d in self.daily}) != len(self.daily)
                or len({w.period for w in self.reviewed}) != len(self.reviewed)
                or (self.daily and self.source not in ("TIGER", "IBKR"))
                or any(self.source != "TIGER" or r.account_ref != self.account_ref
                       or r.cash_paths or r.start_date > r.end_date_inclusive for r in self.native)):
            raise ValueError("ESTIMATE_BINDING_INVALID")
        return self


def location(folder, source):
    return Path(folder) / f"investment-estimate-{source.lower()}-v1.json"


def load(folder, source):
    data = json.loads(_read(location(folder, source)))
    raw = data["payload"]
    if sha256(raw.encode()).hexdigest() != data["sha256"]:
        raise ValueError("ESTIMATE_HASH_MISMATCH")
    return Evidence.model_validate_json(raw)


def daily_window(book, period):
    rows = {r.day: r for r in book.daily if r.day < period.end}
    prior = period.start - DAY
    while prior.weekday() >= 5 and prior not in rows:
        prior -= DAY
    if prior not in rows:
        return None
    first = last = rows[prior]
    day = period.start
    flows, hashes = [], {first.sha}
    while day < period.end:
        if day in rows:
            last = rows[day]
            hashes.add(last.sha)
            if last.flow:
                key = sha256(f"{book.source}:{day}".encode()).hexdigest()
                flows.append(Flow(day=day, key=key, amount=last.flow))
        elif day.weekday() < 5:
            break  # Never bridge a missing weekday with assumed zero funding.
        day += DAY
    if last.day < period.start:
        return None
    return Window(period=Period(start=period.start, end=day), opening_date=first.day,
                  closing_date=last.day, opening=first.nav, closing=last.nav, flows=flows,
                  evidence=sorted(hashes), assumptions=("BROKER_USD_NAV_AND_REPORTED_FLOWS",
                  "NEW_YORK_REPORT_DATES_PROXY_FOR_BJT", "WEEKEND_CARRY_IF_NO_ROW",
                  *(("REPORTED_NO_FLOW",) if not flows else ())))


def estimate(entries, currency, requested):
    books, windows = zip(*entries)
    period = windows[0].period
    reasons = {"ASSUMES_NO_OTHER_MATERIAL_PRINCIPAL_OR_SCOPE_CHANGE",
               "NOT_FORMAL_PERFORMANCE", "DAY_OPEN_FLOW_WEIGHTS"}
    if period.end < requested.end:
        reasons.add("PARTIAL_PERIOD_SEE_ACTUAL_END")
    if len(entries) > 1:
        reasons.update(("EXCLUDES_BANKS", "PAIRS_NOT_PROVEN_BOTH_SIGNED_LEGS_INCLUDED",
                        "ASSUMES_NO_UNRECORDED_TRANSIT_OR_CROSS_SCOPE_TRANSFERS"))
    flows = []
    for book, window in entries:
        reasons.update(window.assumptions)
        for f in window.flows:
            # _returns operates on a single reporting unit. USD stays USD.
            flows.append(PeriodEvent(event_ref=f.key, account_ref=book.account_ref, kind="EXTERNAL_CASH",
                                     quality="ESTIMATE", business_date=f.day, cny_amount=f.amount))
    with localcontext() as ctx:
        ctx.prec = 60
        opening = _metric(sum(w.opening for w in windows), "ESTIMATED")
        closing = _metric(sum(w.closing for w in windows), "ESTIMATED")
        performance = _returns(opening, closing, flows, period, ())
        if not flows:
            performance = performance.model_copy(update={
                "net_external_flow": _metric(Decimal(0), "ESTIMATED", "REPORTED_NO_FLOW")})
    return ConditionalEstimate(
        scope="ACCOUNT" if len(entries) == 1 else "FOUR_ACCOUNT_SUBTOTAL",
        sources=[b.source for b in books], account_refs=[b.account_ref for b in books],
        currency=currency, period=period, basis="BJT_REVIEWED" if currency == "CNY" else "NEW_YORK_DAILY",
        opening_dates=[w.opening_date for w in windows], closing_dates=[w.closing_date for w in windows],
        performance=performance, assumptions=sorted(reasons),
        evidence_sha256=sorted({h for w in windows for h in w.evidence}))


def owner_digest(pid, source, account, ref):
    from .sources import dumps
    return sha256(dumps([pid, source, str(account), ref]).encode()).hexdigest()


def supplement(path, portfolio_id, request, result, references, *, aliases):
    period = result.effective_period
    updates = {"broker_reference": references}
    if not request.include_broker_reference:
        return result
    if request.instrument_ref or request.dimension in ("instrument", "category") or not period:
        return result.model_copy(update=updates)
    allowed = {(s.source, a.account_ref) for s in result.sources for a in s.accounts
               if not request.account_ref or a.account_ref == request.account_ref}
    estimates, group = [], []
    for source in FOUR:
        try:
            book = load(Path(path).parent, source)
            if (book.portfolio_id != portfolio_id or book.source != source
                    or (source, book.account_ref) not in allowed):
                continue
            owners = [native for (src, native), refs in aliases.items()
                      if src == source and refs == {book.account_ref}]
            if len(owners) != 1 or book.owner_digest != owner_digest(
                    portfolio_id, source, owners[0], book.account_ref):
                continue
            if source == "TIGER":
                native = [r for r in book.native if period.start - DAY <= r.start_date < period.end
                          and period.start <= r.end_date_inclusive < period.end]
                if native:
                    ref = max(native, key=lambda r: (r.end_date_inclusive, -r.start_date.toordinal()))
                    # Preserve the original ledger, cash paths and hashes as one report.
                    if not any((r.account_ref, r.start_date, r.end_date_inclusive) ==
                               (ref.account_ref, ref.start_date, ref.end_date_inclusive) for r in references):
                        updates["broker_reference"] = (ref, *references)
            reviewed = [w for w in book.reviewed if w.period.start == period.start and w.period.end <= period.end]
            fixed = max(reviewed, key=lambda w: w.period.end, default=None)
            daily = daily_window(book, period) if not fixed or fixed.period != period else None
            if fixed:
                estimates.append(estimate([(book, fixed)], "CNY", period))
                if fixed.comparable_group:
                    group.append((book, fixed))
            if daily and (not fixed or daily.period.end > fixed.period.end):
                estimates.append(estimate([(book, daily)], "USD", period))
        except (OSError, ValueError, TypeError, AttributeError, KeyError, DecimalException, OverflowError):
            continue
    if (len(group) == 4 and len({(w.period, w.comparable_group) for _, w in group}) == 1
            and len({b.account_ref for b, _ in group}) == 4):
        estimates.append(estimate(group, "CNY", period))
    return result.model_copy(update={**updates, "conditional_estimates": tuple(estimates)})
