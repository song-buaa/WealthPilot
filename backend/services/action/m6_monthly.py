"""Frozen R3.4 monthly signal and dynamic-capital planning.

No scheduling, account mutation, or approval is created here. The resulting
target is consumed by the existing spot_sizing and policy/OrderManager chain.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from .spot_sizing import FrozenSignal, fingerprint, number

METHOD = "S8-R3.4-M6:d43451ab89d163c49f127fe34fff5ef56d9cd050"
ZERO = Decimal(0)
PREFUND_ROUTES = {"MAIN_UMFUTURE": 1, "UMFUTURE_MAIN": -1}
PREFUND_CAP = Decimal("105")
PREFUND_PREFIX = "s2-prefund:"


@dataclass(frozen=True)
class MonthlySignal:
    opportunity: str
    close: Decimal
    ma10: Decimal
    monthly_return: Decimal
    long: bool
    signal_at: int
    opens_at: int
    expires_at: int
    source_digest: str


def monthly_signal(month_start: date, observations, *, known_at: int) -> MonthlySignal:
    """Ten contiguous completed UTC month-end closes, in chronological order.

    Input timestamps and qualification must come from the original Binance
    closed-bar owner. Delayed reconstruction cannot become an on-time signal.
    """
    if month_start.day != 1:
        raise ValueError("M6_MONTH_START_REQUIRED")
    anchor = datetime(month_start.year, month_start.month, 1, tzinfo=timezone.utc)
    boundary = int(anchor.timestamp() * 1000)
    signal_at = boundary + 60_000
    if not boundary <= known_at <= signal_at:
        raise ValueError("M6_SIGNAL_NOT_AVAILABLE_AT_FREEZE")
    if len(observations) != 10:
        raise ValueError("M6_MONTH_HISTORY_INCOMPLETE")
    expected = month_start - timedelta(days=1)
    values = []
    for stamp, close in reversed(observations):
        if stamp != expected.isoformat():
            raise ValueError("M6_MONTH_HISTORY_NOT_CONTIGUOUS")
        values.append(number(close, positive=True))
        expected = expected.replace(day=1) - timedelta(days=1)
    close, prior = values[:2]
    average = sum(values, ZERO) / 10
    return MonthlySignal(month_start.isoformat(), close, average, close/prior-1,
                         close > average, signal_at, boundary+3_600_000,
                         boundary+3_900_000, fingerprint(observations))


def target_weight(signal: MonthlySignal, *, equity, net_external_principal):
    """R3.4 G=min(V,B+max(V-B,0)/2); halve G only on a negative BTC month."""
    value = number(equity)
    principal = number(net_external_principal)
    if not value or not signal.long:
        return ZERO
    gross = min(value, principal + max(value-principal, ZERO)/2)
    if signal.monthly_return < 0:
        gross /= 2
    return gross/value


def current_target(signal: MonthlySignal, snapshot, *, net_external_principal, now, s2_prefunded=ZERO):
    """Compute the exact target at the actual execution clock, not on frozen history."""
    if not signal.opens_at <= now < signal.expires_at:
        return {"reason": "OUTSIDE_M6_WINDOW", "signal": None}
    if snapshot.strategy != "M6" or not snapshot.complete:
        return {"reason": "M6_SNAPSHOT_UNQUALIFIED", "signal": None}
    equity = number(snapshot.cash_total) + number(snapshot.allocated_btc)*number(snapshot.mark, positive=True)
    if not equity:
        return {"reason": "NO_SETTLED_STRATEGY_CAPITAL", "signal": None}
    # Recreate the target before the known internal reallocation. Its cash
    # stays outside Snapshot and all execution/risk limits.
    basis = equity + number(s2_prefunded)
    weight = target_weight(signal, equity=basis, net_external_principal=net_external_principal)
    if basis != equity:
        weight = min(Decimal(1), weight*basis/equity)
    return {"reason": "TARGET_ONLY", "signal": FrozenSignal(
        "M6", METHOD, signal.opportunity, signal.signal_at, signal.signal_at,
        signal.expires_at, True, str(weight)), "market_signal_digest": fingerprint(signal.__dict__)}


@dataclass(frozen=True)
class CapitalMovement:
    event_ref: str
    kind: str
    amount: str
    effective_at: int
    settled: bool


def net_principal(events, *, as_of):
    """Consume owner-qualified capital events; never infer additions from balance changes.

    Opening allocation, external deposits and withdrawals affect B. Sale
    proceeds, cancellation releases, rewards, fees and internal transfers do not.
    A repeated exact reference is idempotent; a conflict refuses the ledger.
    """
    seen = {}
    principal = ZERO
    for event in events:
        if not event.event_ref or event.kind not in {
            "OPENING_ALLOCATION", "EXTERNAL_DEPOSIT", "EXTERNAL_WITHDRAWAL",
            "SALE_PROCEEDS", "ORDER_RELEASE", "PROFIT", "FEE", "INTERNAL_TRANSFER",
        }:
            raise ValueError("M6_CAPITAL_EVENT_UNQUALIFIED")
        if event.event_ref in seen:
            if seen[event.event_ref] != event:
                raise ValueError("M6_CAPITAL_EVENT_CONFLICT")
            continue
        seen[event.event_ref] = event
        value = number(event.amount)
        if event.settled is not True or event.effective_at > as_of:
            continue
        if event.kind in {"OPENING_ALLOCATION", "EXTERNAL_DEPOSIT"}:
            principal += value
        elif event.kind == "EXTERNAL_WITHDRAWAL":
            principal -= value
    if principal < ZERO:
        raise ValueError("M6_CAPITAL_PRINCIPAL_NEGATIVE")
    return principal


def prefunded_cash(events, *, as_of):
    """Outstanding verified S2 allocation for the M6 target basis only."""
    seen = {}
    for event in events:
        if not event.event_ref.startswith(PREFUND_PREFIX):
            continue
        _, route, ref = event.event_ref.split(":")
        if (event.kind != "INTERNAL_TRANSFER" or route not in PREFUND_ROUTES or not ref.isascii()
                or not ref.isdecimal() or event.settled is not True
                or type(event.effective_at) is not int or not 0 < event.effective_at <= as_of):
            raise ValueError("M6_S2_PREFUND_UNQUALIFIED")
        if ref in seen and seen[ref] != event:
            raise ValueError("M6_S2_PREFUND_CONFLICT")
        seen[ref] = event
    outstanding = ZERO
    for event in sorted(seen.values(), key=lambda row: (row.effective_at, int(row.event_ref.rsplit(":", 1)[1]))):
        route = event.event_ref.split(":")[1]
        outstanding += PREFUND_ROUTES[route]*number(event.amount, positive=True)
        if not ZERO <= outstanding <= PREFUND_CAP:
            raise ValueError("M6_S2_PREFUND_OUT_OF_SCOPE")
    return outstanding


@dataclass(frozen=True)
class ExistingOrder:
    """Owner-verified existing order, before any cancellation or replacement."""
    ref: str
    account: str
    side: str
    quote_asset: str
    unsettled_usdt: str
    owner: str  # LEGACY_MANUAL, M6, OTHER, UNKNOWN
    protection: bool
    terminal: bool
    qualified: bool


def legacy_release_plan(signal: MonthlySignal, *, now, account, current_btc, projected_target_btc,
                        orders, preflight_qualified):
    """Return only a qualified cancellation *plan*, never an exchange request.

    Recalculate from actual released cash after terminal/fill reconciliation.
    Existing M6, protection and unrelated orders are never selected here.
    """
    if not signal.opens_at <= now < signal.expires_at or not signal.long:
        return {"reason": "NO_EXECUTABLE_BUY_SIGNAL", "cancel_refs": []}
    if not preflight_qualified:
        return {"reason": "M6_PREFLIGHT_UNQUALIFIED", "cancel_refs": []}
    if number(projected_target_btc) <= number(current_btc):
        return {"reason": "NO_BUY_GAP", "cancel_refs": []}
    selected = []
    refs = set()
    for row in orders:
        if not row.ref or row.ref in refs or not row.qualified or row.account != account:
            return {"reason": "OPEN_ORDER_OWNERSHIP_UNKNOWN", "cancel_refs": []}
        refs.add(row.ref)
        if row.terminal or row.side != "BUY" or row.quote_asset != "USDT":
            continue
        if number(row.unsettled_usdt) == 0:
            continue
        if row.owner == "UNKNOWN":
            return {"reason": "OPEN_ORDER_OWNERSHIP_UNKNOWN", "cancel_refs": []}
        if row.owner == "M6":
            return {"reason": "EXISTING_M6_ORDER_RECONCILIATION", "cancel_refs": []}
        if row.owner == "LEGACY_MANUAL" and not row.protection:
            selected.append(row.ref)
    return {"reason": "RECONCILE_THEN_REPLAN" if selected else "NO_LEGACY_RELEASE_NEEDED",
            "cancel_refs": selected}


@dataclass(frozen=True)
class ReleaseReceipt:
    ref: str
    account: str
    terminal_status: str
    fill_coverage_complete: bool
    fees_reconciled: bool
    unlocked_confirmed: bool
    observed_at: int


def released_orders_qualified(expected_refs, receipts, *, account, snapshot, now, max_age_ms):
    """Require terminal/full fill/fee and unlock receipts plus a fresh balance.

    Partial or earlier fills stay outside M6; only the newly qualified free
    snapshot can enter a subsequent prepare. Never infer proceeds from a cancel.
    """
    if not expected_refs or len(set(expected_refs)) != len(expected_refs):
        return False
    if len(receipts) != len(expected_refs) or {item.ref for item in receipts} != set(expected_refs):
        return False
    if (snapshot.account != account or not snapshot.complete
            or not 0 <= now-snapshot.observed_at <= max_age_ms):
        return False
    return all(
        row.account == account and row.terminal_status in {"CANCELED", "FILLED", "EXPIRED"}
        and row.fill_coverage_complete is True and row.fees_reconciled is True
        and row.unlocked_confirmed is True
        and 0 <= snapshot.observed_at-row.observed_at <= max_age_ms
        and not any(order.ref == row.ref for order in snapshot.pending)
        for row in receipts
    )
