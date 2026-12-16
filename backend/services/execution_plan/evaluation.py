"""S6 conditional arithmetic. Inputs are supplied evidence, never execution authority."""
from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator
from pydantic_core import to_jsonable_python

from backend.services.execution_batch.calculator import calculate_fixed_quantity

Amount = Annotated[Decimal, Field(ge=0, max_digits=24, decimal_places=10)]
Positive = Annotated[Amount, Field(gt=0)]
Label = Annotated[str, Field(min_length=1, max_length=96)]
Day = Annotated[StrictInt, Field(ge=0, le=3650)]
ZERO = Decimal(0)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class Evidence(Input):
    """One scoped execution or order remainder. ref is the event/order ID, not a ticker."""
    ref: Label
    account: Label
    symbol: Label
    side: Literal["BUY", "SELL"]
    currency: Label
    linked: bool = Field(default=False, strict=True, description="Confirmed same task and time window")
    quantity: Positive
    cost_including_fees: Positive | None = None


class Order(Evidence):
    """quantity is outstanding only. For unknown remainder omit the orders input."""
    state: Literal["ACTIVE", "PENDING_CANCEL", "DISAPPEARED", "UNKNOWN"]


class Stage(Input):
    session: Day
    cumulative_quantity: Amount | None = None
    cumulative_budget: Amount | None = None
    limit_price: Positive | None = None


class Nominal(Input):
    cash: Amount
    pending_sells: Amount
    pending_buys: Amount


class PlanRequest(Input):
    """One task/account/listing/currency. Use decimal strings, relative trading sessions and fractions."""
    account: Label
    symbol: Annotated[str, Field(pattern=r"^[^:\s]+:[^:\s]+$", max_length=64)]
    currency: Label
    side: Literal["BUY", "SELL"]
    purpose: Literal["PROFIT", "CONCENTRATION", "EXIT"] | None = None
    starting_quantity: Amount | None = Field(None, description="Before this task's fills")
    target_quantity: Positive | None = Field(None, description="Total incremental units for this task")
    final_quantity: Amount | None = None
    target_weight: Annotated[Amount, Field(le=1)] | None = None
    portfolio_value: Positive | None = Field(None, description="Before new contribution, same currency")
    contribution: Amount = ZERO
    budget: Amount | None = Field(None, description="Hard all-in cap for the entire buy task")
    price: Positive | None = None
    lot: Positive | None = None
    fee: Amount | None = Field(None, description="Flat cost per nonempty batch in plan currency")
    stages: list[Stage] = Field(default_factory=list, max_length=24)
    batches: Annotated[StrictInt, Field(ge=1, le=24)] | None = None
    elapsed_session: Day = 0
    deadline: Day | None = None
    settlement_deadline: Day | None = None
    due_quantity: Amount | None = None
    as_of: Label | None = None
    fills: list[Evidence] | None = Field(None, max_length=500, description="[] only for confirmed no fills")
    orders: list[Order] | None = Field(None, max_length=500, description="[] only for confirmed no active orders")
    net_cash: Amount | None = Field(None, description="Settled spendable after all freezes")
    net_sellable: Amount | None = Field(None, description="Available units after all freezes")
    nominal: Nominal | None = None
    shocks: list[Annotated[Decimal, Field(gt=-1, le=10, max_digits=12, decimal_places=8)]] = Field(
        default_factory=list, max_length=6, description="Fractional moves after first batch, then flat")

    @model_validator(mode="after")
    def validate_schedule(self):
        targets = (self.target_quantity, self.final_quantity, self.target_weight)
        if sum(x is not None for x in targets) != 1 and not (
            all(x is None for x in targets) and self.budget is not None
        ):
            raise ValueError("Choose one sizing objective, plus optional buy cap")
        if (self.side == "SELL" and self.budget is not None) or (self.side == "BUY" and self.purpose):
            raise ValueError("Buy cap or sale purpose on wrong side")
        if self.purpose == "EXIT" and self.deadline is None:
            raise ValueError("Mandatory exit requires a session deadline")
        if self.stages and self.batches:
            raise ValueError("Use either custom or automatic staging")
        if self.deadline is not None:
            if ((self.stages and self.stages[-1].session > self.deadline)
                    or (self.batches or 1) > self.deadline + 1):
                raise ValueError("Schedule extends past deadline")
        for field in ("session", "cumulative_quantity", "cumulative_budget"):
            values = [getattr(s, field) for s in self.stages]
            if any(v is not None for v in values):
                if None in values or values != sorted(values):
                    raise ValueError("Use complete nondecreasing checkpoints")
                if field == "cumulative_budget" and (self.budget is None or values[-1] > self.budget):
                    raise ValueError("Budget checkpoint exceeds cap")
        return self


def _units(cash, price, lot):
    unit_price = price * lot
    return ZERO if cash < unit_price else calculate_fixed_quantity(cash, unit_price)[0] * lot


def _floor(q, lot):
    return (q // lot) * lot


def _objective(p, notes):
    if p.target_quantity is not None:
        return p.target_quantity
    end = p.final_quantity
    if p.target_weight is not None:
        if None in (p.portfolio_value, p.price, p.lot, p.starting_quantity):
            notes.append("WEIGHT_INPUT_INCOMPLETE")
            return None
        end = (p.portfolio_value + p.contribution) * p.target_weight / p.price
    if end is not None:
        if p.starting_quantity is None:
            notes.append("BASELINE_UNKNOWN")
            return None
        delta = (end - p.starting_quantity) * (1 if p.side == "BUY" else -1)
        if delta < 0:
            raise ValueError("Direction contradicts target")
        return _floor(delta, p.lot) if p.target_weight is not None else delta
    return None  # Budget-only sizing is price dependent, never a mandatory unit target.


def _schedule(p):
    if p.stages:
        return p.stages
    n = p.batches or 1
    last = p.deadline if p.deadline is not None else n - 1
    return [Stage(session=i * last // max(1, n - 1)) for i in range(n)]


def _weight(p, quantity, mark, cash_change):
    if p.portfolio_value is None or quantity is None:
        return None
    value = (p.portfolio_value + p.contribution + cash_change
             + quantity * mark - p.starting_quantity * p.price)
    return quantity * mark / value if value > 0 else None


def _path(p, schedule, target, shock, notes):
    """From the original baseline, independent of live progress. Limits assume fills if touched."""
    buy = p.side == "BUY"
    held = p.starting_quantity
    qty = gross = fees = ZERO
    rows = []
    for i, stage in enumerate(schedule, 1):
        mark = p.price if i == 1 else p.price * (1 + shock)
        price = stage.limit_price or mark
        cap = stage.cumulative_budget
        if cap is None and p.budget is not None:
            cap = p.budget * i / len(schedule)
        goal = stage.cumulative_quantity
        if goal is None and target is not None:
            goal = _floor(target * i / len(schedule), p.lot)
        units = None if goal is None else _floor(max(ZERO, goal - qty), p.lot)
        if cap is not None:
            affordable = _units(cap - gross - fees - p.fee, price, p.lot)
            units = min(units, affordable) if units is not None else affordable
        if not buy and held is not None:
            units = min(units, _floor(held, p.lot))
        if stage.limit_price and (mark > price if buy else mark < price):
            units = ZERO
        amount = units * price
        cost = p.fee if units else ZERO
        if not buy and units and amount <= cost:
            notes.append("NONPOSITIVE_NET_SALE")
            units = amount = cost = ZERO
        qty += units
        gross += amount
        fees += cost
        if held is not None:
            held += units if buy else -units
        flow = (-gross if buy else gross) - fees
        rows.append(dict(session=stage.session, cumulative_goal=goal, available_budget=cap,
                         price=price, limit_price=stage.limit_price, quantity=units, amount=amount,
                         fee=cost, cumulative_quantity=qty, cumulative_principal=gross,
                         cumulative_fees=fees, cash_change=flow, projected_quantity=held,
                         projected_weight=_weight(p, held, mark, flow),
                         remaining_budget=cap + flow if cap is not None else None))
    terminal = p.price * (1 + shock)
    return dict(stages=rows, quantity=qty, principal=gross, fees=fees, cash_change=flow,
                average_net_price=abs(flow) / qty if qty else None,
                remaining_budget=p.budget + flow if p.budget is not None else None,
                principal_utilization=gross / p.budget if p.budget else None,
                cost_utilization=-flow / p.budget if p.budget else None,
                shortfall=max(ZERO, target - qty) if target is not None else None,
                terminal_weight=_weight(p, held, terminal, flow),
                terminal_value_change=flow + (qty if buy else -qty) * terminal)


def _evidence(p, items, kind, notes):
    if items is None:
        notes.append(kind + "_UNKNOWN")
        return None
    seen = {}
    for row in items:
        if any(getattr(row, k) != getattr(p, k) for k in ("account", "symbol", "side", "currency")):
            notes.append(kind + "_SCOPE_CONFLICT")
            return None
        if row.ref in seen and seen[row.ref] != row:
            notes.append(kind + "_CONFLICT")
            return None
        if isinstance(row, Order) and row.state != "ACTIVE":
            notes.append("ORDER_" + row.state)
            return None
        seen[row.ref] = row
    if not all(row.linked for row in seen.values()):
        notes.append(kind + "_VERIFY_TASK_LINK")
        return None
    return list(seen.values())


def _sum(rows, field):
    if rows is None or any(getattr(row, field) is None for row in rows):
        return None
    return sum((getattr(row, field) for row in rows), ZERO)


def _progress(p, target, due, due_budget, due_stages, notes):
    executions = _evidence(p, p.fills, "FILLS", notes)
    active = _evidence(p, p.orders, "ORDERS", notes)
    filled = _sum(executions, "quantity")
    opened = _sum(active, "quantity")
    spent = _sum(executions, "cost_including_fees")
    reserve = _sum(active, "cost_including_fees")
    cap = available = excess_cost = None
    if p.side == "BUY":
        available = p.net_cash
        if p.budget is not None:
            if spent is None or reserve is None:
                notes.append("COST_OR_RESERVE_UNKNOWN")
                available = None
            else:
                balance = due_budget - spent - reserve
                excess_cost = max(ZERO, spent + reserve - p.budget)
                if balance < 0:
                    notes.append("CURRENT_BUDGET_EXCEEDED")
                if excess_cost:
                    notes.append("BUDGET_EXCEEDED")
                if available is not None:
                    available = min(balance, available)
        if None not in (available, p.price, p.fee, p.lot):
            # Progress is cumulative. Without per-stage attribution, reserve at
            # the highest eligible batch price, never at a future checkpoint.
            prices = {stage.limit_price or p.price for stage in due_stages}
            if len(prices) > 1:
                notes.append("BUY_CAP_AT_HIGHEST_DUE_PRICE")
            if prices and min(prices) < p.price:
                notes.append("BUY_LIMIT_NOT_MET_RESOURCE_CAP_ONLY")
            cap = _units(available - p.fee, max(prices), p.lot) if prices else ZERO
    elif p.net_sellable is not None and p.lot and filled is not None and opened is not None:
        cap = _floor(p.net_sellable, p.lot)
        if p.starting_quantity is not None:
            residual = p.starting_quantity - filled - opened
            if residual < cap:
                notes.append("CHECK_INVENTORY_AND_FREEZE")
            cap = min(cap, _floor(max(ZERO, residual), p.lot))
    if cap is None:
        notes.append("RESOURCE_LIMIT_UNKNOWN")
    covered = filled + opened if None not in (filled, opened) else None

    def gap(goal, actual):
        return max(ZERO, goal - actual) if None not in (goal, actual) else None

    uncovered = gap(due, covered)
    remaining = gap(target, filled)
    excess = gap(covered, target)
    if excess:
        notes.append("OVER_TARGET_REVIEW")
    deadline_state = None
    if p.deadline is not None:
        if remaining is None:
            deadline_state = "UNKNOWN"
        elif not remaining:
            deadline_state = "FILLED"
        elif p.elapsed_session >= p.deadline:
            deadline_state = "INCOMPLETE_MANUAL_REVIEW"
            notes.append(deadline_state)
        else:
            deadline_state = "OUTSTANDING"
    if (cap is None or covered is None or not p.as_of or p.starting_quantity is None
            or (target is not None and due is None)):
        new = None
    else:
        new = min(cap, _floor(uncovered, p.lot)) if uncovered is not None else cap
    if p.side == "SELL" and new and p.fee is not None and p.price and new * p.price <= p.fee:
        new = ZERO
        notes.append("NONPOSITIVE_NET_SALE")
    projected = None
    if covered is not None and p.starting_quantity is not None:
        projected = p.starting_quantity + (covered if p.side == "BUY" else -covered)
        if projected < 0:
            projected = None
            notes.append("INSUFFICIENT_BASELINE")
    return dict(target=target, due=due, due_budget=due_budget, filled=filled, active_remaining=opened,
                filled_cost=spent, open_reserve=reserve, due_excess=gap(covered, due),
                next_checkpoint=next((s.session for s in _schedule(p) if s.session > p.elapsed_session), None),
                due_gap=gap(due, filled), due_uncovered=uncovered, remaining=remaining,
                total_uncovered=gap(target, covered), excess=excess, new_quantity_cap=new,
                projected_if_all_filled=projected, budget_excess=excess_cost,
                deadline_state=deadline_state, latest_manual_review=p.deadline,
                sessions_left=max(0, p.deadline - p.elapsed_session) if p.deadline is not None else None,
                settlement_deadline=p.settlement_deadline, settlement="UNVERIFIED")


def evaluate(request: PlanRequest) -> dict:
    with localcontext() as ctx:
        ctx.prec = 80
        return _evaluate(request)


def _evaluate(p):
    notes = []
    for key in ("price", "fee", "lot", "as_of", "starting_quantity"):
        if getattr(p, key) is None:
            notes.append(key.upper() + "_UNKNOWN")
    target = _objective(p, notes)
    schedule = _schedule(p)
    explicit = schedule[-1].cumulative_quantity
    if explicit is not None and explicit != target:
        raise ValueError("Last checkpoint must match total task")
    if p.due_quantity is not None and (target is None or p.due_quantity > target):
        raise ValueError("Invalid due quantity")
    if p.side == "SELL" and target is not None and p.starting_quantity is not None and target > p.starting_quantity:
        notes.append("TARGET_EXCEEDS_HOLDING")
    count = sum(s.session <= p.elapsed_session for s in schedule)
    due_budget = None
    if p.budget is not None:
        due_budget = p.budget * count / len(schedule)
        if count and schedule[count - 1].cumulative_budget is not None:
            due_budget = schedule[count - 1].cumulative_budget
    due = p.due_quantity
    if due is None and target is not None:
        if not count:
            due = ZERO
        elif explicit is not None:
            due = schedule[count - 1].cumulative_quantity
        elif count == len(schedule):
            due = target
        elif p.lot:
            due = _floor(target * count / len(schedule), p.lot)
    if explicit is not None and due != (schedule[count - 1].cumulative_quantity if count else ZERO):
        raise ValueError("Current milestone conflicts with schedule")
    if p.deadline is not None and p.elapsed_session >= p.deadline:
        due = target
    if p.side == "SELL" and p.purpose is None:
        notes.append("SALE_PURPOSE_UNSPECIFIED")
    if p.deadline is not None and p.settlement_deadline is not None and p.settlement_deadline < p.deadline:
        notes.append("SETTLEMENT_PRECEDES_FILL_DEADLINE")
    if p.portfolio_value is not None and p.starting_quantity is not None and p.price:
        if p.starting_quantity * p.price > p.portfolio_value:
            raise ValueError("Position exceeds declared portfolio")
    comparison = []
    sized = target is not None or (p.target_weight is None and p.final_quantity is None)
    if p.side == "BUY" and (p.net_cash is None or p.budget is None or p.net_cash < p.budget):
        notes.append("FULL_UPFRONT_FUNDING_ASSUMED")
    if sized and None not in (p.price, p.fee, p.lot) and (p.side == "BUY" or p.starting_quantity is not None):
        for move in dict.fromkeys([ZERO, *p.shocks]):
            now = _path(p, [Stage(session=0)], target, move, notes)
            staged = _path(p, schedule, target, move, notes)
            comparison.append(dict(move=move, terminal_price=p.price * (1 + move),
                                   immediate=now, staged=staged,
                                   staged_minus_immediate=staged["terminal_value_change"] - now["terminal_value_change"]))
            if not move and staged["shortfall"]:
                notes.append("STAGED_TARGET_NOT_REACHED")
    nominal = p.nominal
    progress = _progress(p, target, due, due_budget, schedule[:count], notes)
    if not sized:
        progress["new_quantity_cap"] = None
    if p.budget is not None and target is None and p.deadline is not None:
        notes.append("CHECK_BUDGET_DEADLINE_MANUALLY")
    result = dict(status="PARTIAL" if notes else "CONDITIONAL", execution_authorized=False,
                  basis=p.model_dump(exclude={"fills", "orders"}), limitations=list(dict.fromkeys(notes)),
                  progress=progress,
                  nominal_budget_ok=nominal.cash + nominal.pending_sells >= nominal.pending_buys if nominal else None,
                  comparison=comparison, comparison_basis="FROM_TASK_START_FULL_FUNDING_ASSUMED",
                  scope="ASSUMPTIONS_ONLY_NOT_ORDERS",
                  review="Recheck fills, remaining orders, settled resources and conditions before each stage.")
    return to_jsonable_python(result)
