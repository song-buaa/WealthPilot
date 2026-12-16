"""S7. Conditional USD arithmetic for one earmarked US equity ETF sleeve.

All continuous constraints use rational arithmetic. Decimal strings are display
projections only. Whole-unit reviews use S6 separately, never two fee models.
"""
from decimal import Decimal, localcontext
from fractions import Fraction as Q
from itertools import combinations
from math import ceil
from typing import Annotated, Literal

from pydantic import Field, StrictBool, model_validator

from backend.services.investment_policy import runtime
from backend.services.investment_policy.contracts import parse_snapshot
from backend.services.investment_policy.parser import PolicyError
from .evaluation import Amount, Evidence, Input, Label, Order, Positive, _units

Symbol = Literal["QQQ", "VOO", "SPMO"]
NAMES = ("QQQ", "VOO", "SPMO")
ZERO = Q(0)
Ratio = Annotated[Amount, Field(lt=1)]


class Quote(Input):
    price: Positive
    lot: Positive
    fee: Amount
    limit_price: Positive | None = None  # Buy ceiling only
    sell_floor: Positive | None = None
    stress_price: Positive | None = None


class Funding(Input):
    """Observed task evidence. Values already include fills; net cash already excludes freezes."""
    account: Label
    as_of: Label
    settled_net_usd: Amount | None = None
    fills: list[Evidence] | None = Field(None, max_length=500)
    orders: list[Order] | None = Field(None, max_length=500)


class RebalanceRequest(Input):
    scope: Literal["us_equity_etf"]
    currency: Literal["USD"]
    values: dict[Symbol, Amount | None]
    budget: Amount
    fee_rate: Ratio
    band: Ratio | None = None
    consider_sales: StrictBool = False
    deadline: Label | None = None
    deposit_per_period: Positive | None = None
    period: Label | None = None
    funding: Funding | None = None
    allocation: dict[Symbol, Amount] | None = None
    adjustable: StrictBool = False
    quotes: dict[Symbol, Quote] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check(self):
        if self.consider_sales and self.band is None and not self.deadline:
            raise ValueError("SALE_COMPARISON_REQUIRES_BAND_OR_DEADLINE")
        if (self.period is None) != (self.deposit_per_period is None):
            raise ValueError("EXPLICIT_DEPOSIT_SCHEDULE_REQUIRED")
        if self.allocation is not None and sum(map(Q, self.allocation.values())) > Q(self.budget):
            raise ValueError("SHARED_BUDGET_EXCEEDED")
        if self.adjustable and not self.allocation:
            raise ValueError("MISSING_ALLOCATION")
        return self


def _decimal(x):
    return Decimal(x.numerator) / Decimal(x.denominator)


def _output(x):
    if isinstance(x, Q):
        return format(_decimal(x), "f")
    if isinstance(x, Decimal):
        return format(x, "f")
    if isinstance(x, dict):
        return {key: _output(value) for key, value in x.items()}
    return x


def _map(fn):
    return {i: fn(i) for i in NAMES}


def _weights(v, w, band, cash=ZERO):
    total = sum(v.values(), ZERO)
    if not total:
        return dict(etf_total=total, weights=None, gap_pp=None, max_gap_pp=None,
                    in_band=None, including_cash_max_gap_pp=100 if cash else None)
    weights = _map(lambda i: v[i] / total)
    gaps = _map(lambda i: 100 * (weights[i] - w[i]))
    largest = max(map(abs, gaps.values()))
    extended = max([cash / (total + cash)] + [abs(v[i] / (total + cash) - w[i]) for i in NAMES])
    return dict(etf_total=total, weights=weights, gap_pp=gaps, max_gap_pp=largest,
                in_band=None if band is None else largest <= band * 100,
                including_cash_max_gap_pp=100 * extended)


def _needs(v, w, band, fee, available, request):
    # Sum of positive parts is the maximum subset sum. Each subset yields
    # one linear inequality, including when several lower bounds bind.
    total = sum(v.values())
    if not total:
        return None  # No positive minimum for a new sleeve with fractional units.
    minimum = max(v[i] / (w[i] + band) for i in NAMES)
    for size in range(1, len(NAMES)):
        for group in combinations(NAMES, size):
            slack = 1 - sum(max(ZERO, w[i] - band) for i in group)
            minimum = max(minimum, (total - sum(v[i] for i in group)) / slack)
    needed = (max(total, minimum) - total) * (1 + fee)
    gap = None if available is None else max(ZERO, needed - available)
    periods = None
    if gap is not None and request.deposit_per_period:
        periods = ceil(gap / Q(request.deposit_per_period))
    return dict(required=needed, available=available, shortfall=gap, periods=periods, period=request.period)


def _project(v, w, changes, fee, budget, band):
    after = _map(lambda i: v[i] + changes[i])
    buys = sum((x for x in changes.values() if x > 0), ZERO)
    sales = -sum((x for x in changes.values() if x < 0), ZERO)
    costs = (buys + sales) * fee
    cash = budget + sales - buys - costs
    if cash < 0 or min(after.values()) < 0:
        raise ValueError("NON_CONSERVING_PATH")
    return dict(net_trades=changes, buy=buys, sell=sales, fees=costs, cash=cash,
                sale_proceeds_conditional=bool(sales), **_weights(after, w, band, cash))


def _minimum(v, target, band, budget, fee):
    """Smallest feasible sale and a witness. No tolerance or rounded band test."""
    base = sum(v.values()) + budget / (1 + fee)
    k = 2 * fee / (1 + fee)
    lo = _map(lambda i: max(ZERO, target[i] - band))
    hi = _map(lambda i: min(1, target[i] + band))
    sale = ZERO
    # N = base - k*s. Enforce excess <= s and lower deficits <= s + N - V.
    # A nonpositive numerator is nonbinding (upper sum >= 1 is trivial).
    for size in range(1, len(NAMES) + 1):
        for group in combinations(NAMES, size):
            outside = set(NAMES) - set(group)
            for value, fraction in ((sum(v[i] for i in group), sum(hi[i] for i in group)),
                                    (sum(v[i] for i in outside), 1 - sum(lo[i] for i in group))):
                if value > fraction * base:
                    sale = max(sale, (value - fraction * base) / (1 - k * fraction))
    total = base - k * sale
    end = _map(lambda i: min(hi[i] * total, max(v[i], lo[i] * total)))
    residual = total - sum(end.values())
    for i in NAMES:
        change = min(residual, hi[i] * total - end[i]) if residual > 0 else max(residual, lo[i] * total - end[i])
        end[i] += change
        residual -= change
    trades = _map(lambda i: end[i] - v[i])
    if residual or -sum(x for x in trades.values() if x < 0) != sale:
        raise ValueError("NO_FEASIBLE_WITNESS")
    return trades


def _continuous(v, w, budget, fee, band, request, custom):
    net = budget / (1 + fee)
    total = sum(v.values()) + net
    positive = _map(lambda i: max(ZERO, w[i] * total - v[i]))
    need = sum(positive.values())
    trades = {"A": _map(lambda i: w[i] * net),
              "E": _map(lambda i: net * positive[i] / need if need else ZERO)}
    if custom is not None:
        trades["user"] = _map(lambda i: custom[i] / (1 + fee))
    if request.consider_sales and total:
        if band is not None:
            within = all(abs(v[i] + trades["E"][i] - total*w[i]) <= band*total for i in NAMES)
            trades["minimum"] = trades["E"] if within else _minimum(v, w, band, budget, fee)
        midpoint = _map(lambda i: (w[i] + (v[i] + trades["E"][i]) / total) / 2)
        trades["G"] = _minimum(v, midpoint, ZERO, budget, fee)
        trades["F"] = _minimum(v, w, ZERO, budget, fee)
    return {name: _project(v, w, path, fee, budget, band) for name, path in trades.items()}


def _resources(request, notes):
    """Never add sale proceeds. Only committed BUY amounts reduce the task budget."""
    evidence = request.funding
    committed = _map(lambda _: ZERO)
    if not evidence or evidence.orders is None or evidence.fills is None:
        notes.append("TASK_COVERAGE_UNKNOWN")
        return None, None
    breakdown = {}
    for key, rows in (("filled", evidence.fills), ("reserved", evidence.orders)):
        subtotal = _map(lambda _: ZERO)
        seen = {}
        for row in rows:
            name, _, market = row.symbol.partition(":")
            if (row.account != evidence.account or name not in NAMES or market != "US"
                    or row.currency != "USD" or not row.linked or row.side != "BUY"
                    or row.cost_including_fees is None or isinstance(row, Order) and row.state != "ACTIVE"
                    or row.ref in seen and row != seen[row.ref]):
                notes.append("COMMITMENTS_UNVERIFIED")
                return None, None
            if row.ref not in seen:
                subtotal[name] += Q(row.cost_including_fees)
                committed[name] += Q(row.cost_including_fees)
                seen[row.ref] = row
        breakdown[key] = subtotal
    if evidence.orders:
        notes.append("OPEN_BUYS_RESERVED_NOT_IN_HOLDINGS")
    remaining = Q(request.budget) - sum(committed.values())
    if remaining < 0:
        notes.append("TASK_OVER_BUDGET")
    breakdown["combined"] = committed
    if evidence.settled_net_usd is None:
        notes.append("SETTLED_CASH_UNKNOWN")
        return breakdown, None
    return breakdown, max(ZERO, min(remaining, Q(evidence.settled_net_usd)))


def _rounded(v, w, amounts, budget, quotes, band, notes):
    """Fixed fees only. Price thresholds constrain budget separately from mark conditions."""
    missing = [i for i in NAMES if amounts[i] and i not in quotes]
    if missing:
        notes.append("QUOTE_LOT_OR_FEE_MISSING")
        return {"status": "UNKNOWN", "missing": missing}
    cash = budget
    units = _map(lambda _: ZERO)
    fees = _map(lambda _: ZERO)
    flow = _map(lambda _: ZERO)
    skipped = []
    reserves = _map(lambda _: ZERO)
    for i in NAMES:
        if amounts[i] >= 0:
            continue
        quote = quotes[i]
        if quote.sell_floor and quote.price < quote.sell_floor:
            notes.append("SALE_FLOOR_NOT_MET")
            return dict(status="BLOCKED", unmet_sell_floor=i, assumes_settled_sales=False)
        price = Q(quote.price)
        lot = Q(quote.lot)
        qty = (-amounts[i] // (price * lot)) * lot
        if qty * price > quote.fee:
            units[i] = -qty
            fees[i] = Q(quote.fee)
            flow[i] = -qty * price
            cash -= flow[i] + fees[i]
    conditional = cash > budget
    requested = sum(max(ZERO, q) for q in amounts.values())
    # A rounded sale may raise less than the continuous model assumed.
    scale = min(Q(1), cash / requested) if requested else ZERO
    ceilings = {}
    for i in NAMES:
        if amounts[i] <= 0:
            continue
        quote = quotes[i]
        price = quote.limit_price or quote.price
        cap = amounts[i] * scale
        qty = Q(_units(_decimal(cap) - quote.fee, price, quote.lot))
        if qty and qty * Q(price) + Q(quote.fee) > cap:
            qty -= Q(quote.lot)
        ceilings[i] = qty
        if price < quote.price:
            skipped.append(i)
            continue
        if qty:
            units[i] = qty
            fees[i] = Q(quote.fee)
            reserves[i] = qty * (Q(price) - Q(quote.price))
            flow[i] = qty * Q(quote.price)
            cash -= flow[i] + fees[i]
    if cash < sum(reserves.values()):
        raise ValueError("SHARED_BUDGET_EXCEEDED")
    if skipped:
        notes.append("BUY_LIMIT_NOT_MET")
    after = _map(lambda i: v[i] + units[i] * Q(quotes[i].price) if units[i] else v[i])
    return dict(status="CONDITIONAL", units=units, principal=flow, fees=fees, remaining=cash,
                buy_limit_headroom=reserves, unreserved=cash - sum(reserves.values()),
                limit_capacity=ceilings, unmet_limits=skipped, assumes_settled_sales=conditional,
                **_weights(after, w, band, cash))


def _adjustment(v, w, custom, budget, quotes, band, original):
    """Optional one-lot alternative, only among explicitly adjustable recipients."""
    best = None
    for i, amount in custom.items():
        if not amount or i not in quotes:
            continue
        q = quotes[i]
        if q.limit_price and q.limit_price < q.price:
            continue
        used = _map(lambda j: original["principal"][j] + original["fees"][j] + original["buy_limit_headroom"][j])
        extra = Q(q.lot) * Q(q.limit_price or q.price) + (ZERO if used[i] else Q(q.fee))
        if extra > original["unreserved"]:
            continue
        trial = dict(custom)
        required = used[i] + extra
        shift = max(ZERO, required - trial[i])
        trial[i] += shift
        for j in NAMES:
            if j != i:
                release = min(shift, trial[j] - used[j])
                trial[j] -= release
                shift -= release
        result = _rounded(v, w, trial, budget, quotes, band, [])
        if best is None or result["including_cash_max_gap_pp"] < best["result"]["including_cash_max_gap_pp"]:
            best = dict(allocation=trial, result=result)
    return best


def evaluate_rebalance(request: RebalanceRequest, *, portfolio_id):
    """Read the bound ACTIVE policy; all submitted facts remain conditional."""
    session = runtime.current(portfolio_id)
    ctx = session.context
    if (session.historical_at is not None or ctx.get("mode") != "POLICY_ACTIVE"
            or ctx.get("status") != "ACTIVE" or not ctx.get("policy_reference")):
        raise PolicyError("ACTIVE_ETF_POLICY_REQUIRED")
    targets = parse_snapshot(ctx["snapshot"]).allocation.etf_internal
    if set(targets) != set(NAMES) or min(targets.values()) <= 0:
        raise PolicyError("S7_ETF_SCOPE_UNSUPPORTED")
    with localcontext() as context:
        context.prec = 80
        result = _calculate(request, targets)
        session.ensure_current()
        return _output(dict(result, policy_reference=ctx["policy_reference"], targets=targets,
                            scope=request.scope, currency=request.currency, execution_authorized=False))


def _calculate(request, targets):
    w = _map(lambda i: Q(targets[i]))
    if sum(w.values()) != 1 or min(w.values()) <= 0:
        raise ValueError("INVALID_TARGETS")
    if any(request.values.get(i) is None for i in NAMES):
        return dict(status="UNKNOWN", limitations=["INCOMPLETE_SLEEVE_VALUES"])
    v = _map(lambda i: Q(request.values[i]))
    band = Q(request.band) if request.band is not None else None
    fee = Q(request.fee_rate)
    notes = []
    breakdown, available = _resources(request, notes)
    committed = breakdown["combined"] if breakdown else None
    budget = Q(request.budget)
    if committed is not None:
        budget = max(ZERO, budget - sum(committed.values()))
    if available is not None:
        if available < budget:
            notes.append("SETTLED_CASH_LIMIT")
        budget = available
    elif request.funding:
        # Unresolved commitments must not be allocated a second time.
        budget = None
    else:
        notes.append("HYPOTHETICAL_BUDGET_ONLY")
    custom = None
    if request.allocation is not None and budget is not None:
        if committed is not None or not request.funding:
            custom = _map(lambda i: Q(request.allocation.get(i, 0)) - (committed[i] if committed else ZERO))
        if custom is None or min(custom.values()) < 0 or sum(custom.values()) > budget:
            notes.append("USER_CAP_CONFLICT")
            custom = None
    plans = _continuous(v, w, budget, fee, band, request, custom) if budget is not None else None
    if not sum(v.values()):
        notes.append("EMPTY_INITIAL_SLEEVE")
    stress = {}
    whole = {}
    alternative = None
    if request.quotes and budget is not None:
        fixed = _continuous(v, w, budget, ZERO, band, request, custom)
        for name, path in fixed.items():
            whole[name] = _rounded(v, w, path["net_trades"], budget, request.quotes, band, notes)
        if any(q.stress_price for q in request.quotes.values()):
            # Reprice existing holdings too. Keep original dollar instructions fixed.
            shocked = {i: q.model_copy(update={"price": q.stress_price or q.price})
                       for i, q in request.quotes.items()}
            marks = _map(lambda i: v[i] * Q(shocked[i].price) / Q(request.quotes[i].price)
                         if i in shocked else v[i])
            for name, path in fixed.items():
                if not path["sell"]:
                    stress[name] = _rounded(marks, w, path["net_trades"], budget, shocked, band, [])
        if request.adjustable and custom and whole["user"]["status"] == "CONDITIONAL":
            alternative = _adjustment(v, w, custom, budget, request.quotes, band, whole["user"])
    else:
        notes.append("UNITS_UNVERIFIED")
    return dict(status="PARTIAL" if notes else "CONDITIONAL", limitations=list(dict.fromkeys(notes)),
                as_of=request.funding.as_of if request.funding else None, deadline=request.deadline,
                current=_weights(v, w, band), gross_budget=request.budget, modeled_budget=budget,
                commitments=breakdown, available=available, band=band, fee_rate=fee,
                exact=_needs(v, w, ZERO, fee, available, request),
                to_band=_needs(v, w, band, fee, available, request) if band is not None else None,
                continuous=plans, fixed_fee_units=whole, buy_stress=stress, adjustable_alternative=alternative)
