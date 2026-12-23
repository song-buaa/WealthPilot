"""Shared exact BTCUSDT quantity arithmetic. No order or account access."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_FLOOR
from hashlib import sha256
import json

from backend.services.action.state_machine import OrderStatus, project_broker_status
from backend.services.execution_batch.calculator import (
    calculate_fixed_quantity, normalize_buy_limit,
)

ZERO = Decimal("0")
SYMBOL = "BTCUSDT"
ACTIVE = {OrderStatus.BROKER_PENDING, OrderStatus.PARTIALLY_FILLED, OrderStatus.UNKNOWN,
          OrderStatus.SUBMITTED_TO_BROKER}
SCHEMA = "s8-spot-isolated-v1"


def number(value, *, positive=False):
    if isinstance(value, (float, bool)):
        raise ValueError("EXACT_DECIMAL_REQUIRED")
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError("DECIMAL_INVALID") from exc
    if not result.is_finite() or result < ZERO or (positive and not result):
        raise ValueError("DECIMAL_INVALID")
    return result


def floor_units(quantity, step):
    return (quantity / step).to_integral_value(rounding=ROUND_FLOOR) * step


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def fingerprint(value):
    return sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class FrozenSignal:
    strategy: str
    version: str
    opportunity: str
    decision_at: int
    known_at: int
    valid_until: int
    decision_day: bool
    target_weight: str


@dataclass(frozen=True)
class PendingOrder:
    ref: str
    account: str
    strategy: str
    side: str
    remaining: str
    limit: str
    fee_rate: str
    status: str
    symbol: str = SYMBOL


@dataclass(frozen=True)
class Snapshot:
    account: str
    strategy: str
    observed_at: int
    allocated_btc: str
    cash_total: str  # strategy USDT, including its own order reserves
    account_free_btc: str  # already excludes all exchange freezes
    account_free_usdt: str
    pending: tuple[PendingOrder, ...]
    complete: bool
    mark: str
    total_account_btc: str


@dataclass(frozen=True)
class Quote:
    observed_at: int
    bid: str
    ask: str
    tick: str
    step: str
    min_qty: str
    min_notional: str
    qualified: bool
    symbol: str = SYMBOL


@dataclass(frozen=True)
class Limits:
    policy_ref: str
    policy_qualified: bool
    risk_qualified: bool
    stop_new_risk: bool
    max_exposure_usdt: str
    max_order_usdt: str  # total buy cash including fee, gross sell cap
    max_fee_rate: str
    max_buy_limit: str
    min_sell_limit: str
    max_age_ms: int


def calculate_intent(signal: FrozenSignal, snapshot: Snapshot, quote: Quote, limits: Limits, now: int, *, reserve_sell_fee=False):
    """Consume a frozen target from the strategy owner; no new signal/model."""
    def result(reason, **facts):
        return {"reason": reason, "intent": None, **facts}

    if not snapshot.account or not signal.strategy or snapshot.strategy != signal.strategy:
        return result("SYNTHETIC_SCOPE_REQUIRED")
    if signal.decision_day is not True:
        return result("NO_DECISION")
    if not (signal.decision_at <= signal.known_at <= now <= signal.valid_until):
        return result("SIGNAL_CLOCK_INVALID")
    if (not signal.version or not signal.opportunity or not limits.policy_ref
            or limits.policy_qualified is not True or limits.risk_qualified is not True
            or snapshot.complete is not True or quote.qualified is not True
            or quote.symbol != SYMBOL or limits.max_age_ms <= 0
            or not 0 <= now - snapshot.observed_at <= limits.max_age_ms
            or not 0 <= now - quote.observed_at <= limits.max_age_ms):
        return result("EVIDENCE_OR_RISK_UNKNOWN")
    target = number(signal.target_weight)
    if target > 1:
        raise ValueError("TARGET_OUT_OF_RANGE")
    allocated = number(snapshot.allocated_btc)
    total_btc = number(snapshot.total_account_btc)
    free_btc = number(snapshot.account_free_btc)
    cash = number(snapshot.cash_total)
    free_cash = number(snapshot.account_free_usdt)
    mark, bid, ask, tick, step, min_qty, min_notional = (
        number(v, positive=True) for v in (snapshot.mark, quote.bid, quote.ask,
                                          quote.tick, quote.step, quote.min_qty, quote.min_notional))
    if allocated > total_btc or free_btc > total_btc or ask < bid:
        return result("INCONSISTENT_SCOPE_OR_QUOTE")
    max_exposure = number(limits.max_exposure_usdt)
    max_order = number(limits.max_order_usdt)
    fee_rate = number(limits.max_fee_rate)
    if fee_rate >= 1:
        raise ValueError("FEE_BOUND_INVALID")

    # The broker's free cash / BTC have already subtracted account-level
    # freezes. Only subtract strategy-owned remainders from its TOTAL balances.
    buy_pending = sell_pending = reserved = ZERO
    seen = set()
    for row in snapshot.pending:
        if (not row.ref or row.ref in seen or row.account != snapshot.account
                or not row.strategy or row.symbol != SYMBOL or row.side not in {"BUY", "SELL"}):
            return result("PENDING_IDENTITY_UNKNOWN")
        seen.add(row.ref)
        if row.status not in ACTIVE or row.status == OrderStatus.UNKNOWN:
            return result("ORDER_RECONCILIATION_REQUIRED")
        remaining = number(row.remaining, positive=True)
        price = number(row.limit, positive=True)
        rate = number(row.fee_rate)
        if rate >= 1:
            return result("FEE_BOUND_INVALID")
        if row.strategy != snapshot.strategy:
            continue  # broker free balances already reflect other owners' freezes
        if row.side == "BUY":
            buy_pending += remaining
            reserved += remaining * price * (1 + rate)
        else:
            sell_pending += remaining
    if reserved > cash or sell_pending > allocated or (buy_pending and sell_pending):
        return result("ORDER_RECONCILIATION_REQUIRED")
    equity = cash + allocated * mark
    desired = floor_units(min(target * equity, max_exposure) / mark, step)
    projected = allocated + buy_pending - sell_pending
    gap = desired - projected
    available_cash = min(cash - reserved, free_cash)
    sellable = min(allocated - sell_pending, free_btc)
    facts = dict(desired_btc=str(desired), projected_btc=str(projected),
                 residual_btc=str(gap), available_usdt=str(available_cash),
                 strategy_sellable=str(sellable), reserved_usdt=str(reserved))
    if buy_pending and limits.stop_new_risk:
        return result("STOP_NEW_RISK_REVIEW_PENDING_BUY", **facts)
    if buy_pending or sell_pending:
        # V1 validates a single working strategy order: compute residual, but
        # require its completion/review before any new dispatch.
        return result("WAIT_EXISTING_ORDER", **facts)
    if not gap:
        return result("AT_TARGET", **facts)
    side = "BUY" if gap > 0 else "SELL"
    if side == "BUY":
        if limits.stop_new_risk:
            return result("STOP_NEW_RISK", **facts)
        price = normalize_buy_limit(ask, [{"low_edge": "0", "increment": str(tick)}])
        if price > number(limits.max_buy_limit, positive=True):
            return result("LIMIT_OUTSIDE_AUTHORIZED_RANGE", **facts)
        conservative = max(price, mark)
        exposure_room = max(ZERO, max_exposure - allocated * conservative)
        cap = min(available_cash, max_order)
        unit_cost = price * step * (1 + fee_rate)
        # Reuse existing whole-lot calculator, then express lots in BTC.
        affordable = (Decimal(calculate_fixed_quantity(cap, unit_cost)[0]) * step
                      if cap >= unit_cost else ZERO)
        qty = floor_units(min(gap, affordable, exposure_room / conservative), step)
        reserve = qty * price * (1 + fee_rate)
    else:
        price = floor_units(bid, tick)
        if price <= ZERO or price < number(limits.min_sell_limit, positive=True):
            return result("LIMIT_OUTSIDE_AUTHORIZED_RANGE", **facts)
        btc_available = sellable / (1 + fee_rate) if reserve_sell_fee else sellable
        qty = floor_units(min(-gap, btc_available, max_order / price), step)
        reserve = ZERO
    if qty < min_qty or qty * price < min_notional:
        return result("INSUFFICIENT_BALANCE_OR_MINIMUM", **facts)
    client_id = "s8-" + fingerprint([snapshot.account, signal.strategy,
                                      signal.version, signal.opportunity])[:28]
    intent = dict(client_id=client_id, account=snapshot.account, strategy=signal.strategy,
                  symbol=SYMBOL, side=side, order_type="LIMIT", quantity=str(qty),
                  limit=str(price), step=str(step), tick=str(tick), max_fee_rate=str(fee_rate), reserve_usdt=str(reserve),
                  baseline_cash=str(cash), baseline_btc=str(allocated),
                  desired_btc=str(desired), policy_ref=limits.policy_ref, signal_digest=fingerprint(asdict(signal)),
                  evidence_digest=fingerprint([asdict(snapshot), asdict(quote), asdict(limits)]),
                  not_before=now, expires_at=min(signal.valid_until, quote.observed_at + limits.max_age_ms,
                                 snapshot.observed_at + limits.max_age_ms))
    return {"reason": "INTENT_ONLY", "intent": intent, **facts}


