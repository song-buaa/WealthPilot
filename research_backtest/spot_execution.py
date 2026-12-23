"""Isolated BTCUSDT execution-contract experiment.

Only synthetic accounts and the concrete in-memory simulator are supported.
No production route, broker credentials, market-data fetch or scheduler.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_FLOOR
from hashlib import sha256
from pathlib import Path
import json
import sqlite3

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


def plan(signal: FrozenSignal, snapshot: Snapshot, quote: Quote, limits: Limits, now: int):
    """Consume a frozen target from the strategy owner; no new signal/model."""
    def result(reason, **facts):
        return {"reason": reason, "intent": None, **facts}

    if not snapshot.account.startswith("SIM:") or not signal.strategy or snapshot.strategy != signal.strategy:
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
        qty = floor_units(min(-gap, sellable, max_order / price), step)
        reserve = ZERO
    if qty < min_qty or qty * price < min_notional:
        return result("INSUFFICIENT_BALANCE_OR_MINIMUM", **facts)
    client_id = "s8-" + fingerprint([snapshot.account, signal.strategy,
                                      signal.version, signal.opportunity])[:28]
    intent = dict(client_id=client_id, account=snapshot.account, strategy=signal.strategy,
                  symbol=SYMBOL, side=side, order_type="LIMIT", quantity=str(qty),
                  limit=str(price), step=str(step), tick=str(tick), max_fee_rate=str(fee_rate), reserve_usdt=str(reserve),
                  baseline_cash=str(cash), baseline_btc=str(allocated),
                  policy_ref=limits.policy_ref, signal_digest=fingerprint(asdict(signal)),
                  evidence_digest=fingerprint([asdict(snapshot), asdict(quote), asdict(limits)]),
                  not_before=now, expires_at=min(signal.valid_until, quote.observed_at + limits.max_age_ms,
                                 snapshot.observed_at + limits.max_age_ms))
    return {"reason": "INTENT_ONLY", "intent": intent, **facts}


@dataclass(frozen=True)
class SimulationApproval:
    intent_hash: str
    policy_ref: str
    expires_at: int
    simulation_only: bool


class SimulatedSpotTransport:
    """Concrete in-memory test double. No HTTP, signatures, credentials or plugins."""

    def __init__(self):
        self.orders = {}
        self.submit_calls = 0
        self.query_calls = 0
        self.timeout_after_accept = False
        self.timeout_query = False

    def submit(self, intent):
        self.submit_calls += 1
        key = intent["client_id"]
        if key in self.orders:
            raise AssertionError("DUPLICATE_SIMULATED_SEND")
        self.orders[key] = dict(client_id=key, account=intent["account"], symbol=SYMBOL,
                                side=intent["side"], status=OrderStatus.BROKER_PENDING, cumulative_qty="0", fills=[])
        if self.timeout_after_accept:
            raise TimeoutError("synthetic accepted but response lost")
        return self.query_result(key)

    def query_result(self, key):
        value = self.orders.get(key)
        return json.loads(canonical(value)) if value else None

    def query(self, key):
        self.query_calls += 1
        if self.timeout_query:
            raise TimeoutError("synthetic query unavailable")
        return self.query_result(key)


class SimulationJournal:
    """Local-only fixture journal using OrderManager's claim-before-send pattern.

    Explicitly rejects existing non-fixture databases. It is not a production
    OrderRecord, BrokerAdapter, authorization source, or general execution API.
    """

    def __init__(self, path: Path):
        existed = path.exists()
        self.db = sqlite3.connect(str(path), timeout=10, isolation_level=None)
        if existed:
            try:
                value = self.db.execute("SELECT version FROM simulation_schema").fetchone()
                if value != (SCHEMA,):
                    raise ValueError("NOT_ISOLATED_SIMULATION_DB")
            except (sqlite3.Error, ValueError):
                self.db.close()
                raise ValueError("NOT_ISOLATED_SIMULATION_DB") from None
        else:
            self.db.executescript("""
              CREATE TABLE simulation_schema(version TEXT NOT NULL);
              INSERT INTO simulation_schema VALUES('s8-spot-isolated-v1');
              CREATE TABLE orders(id TEXT PRIMARY KEY, account TEXT NOT NULL,
                strategy TEXT NOT NULL, payload TEXT NOT NULL, receipt TEXT NOT NULL);
              CREATE TABLE audit(seq INTEGER PRIMARY KEY, id TEXT NOT NULL,
                event TEXT NOT NULL, evidence TEXT NOT NULL);
            """)

    def close(self):
        self.db.close()

    def order(self, key):
        row = self.db.execute("SELECT payload,receipt FROM orders WHERE id=?", (key,)).fetchone()
        return {"intent": json.loads(row[0]), "receipt": json.loads(row[1])} if row else None

    def _audit(self, key, event, evidence):
        self.db.execute("INSERT INTO audit(id,event,evidence) VALUES(?,?,?)",
                        (key, event, canonical(evidence)))

    def _claim(self, intent, approval, now):
        if (approval.simulation_only is not True or not intent["account"].startswith("SIM:")
                or approval.policy_ref != intent["policy_ref"]
                or approval.intent_hash != fingerprint(intent)
                or not intent["not_before"] <= now <= min(approval.expires_at, intent["expires_at"])):
            raise ValueError("SIMULATION_APPROVAL_REQUIRED")
        key = intent["client_id"]
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old = self.order(key)
            if old:
                if canonical(old["intent"]) != canonical(intent):
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                self.db.execute("COMMIT")
                return False
            for row in self.db.execute("SELECT strategy,receipt FROM orders WHERE account=?", (intent["account"],)):
                receipt = json.loads(row[1])
                if (receipt["status"] == OrderStatus.UNKNOWN or receipt.get("fault")
                        or (row[0] == intent["strategy"] and
                            (receipt["status"] not in OrderStatus.TERMINAL or not receipt["reconciled"]))):
                    raise ValueError("ACCOUNT_RECONCILIATION_REQUIRED")
            receipt = dict(status=OrderStatus.UNKNOWN, cumulative_qty="0", fills={},
                           quote_total="0", fees_usdt="0", btc_delta="0", usdt_delta="0",
                           reserved_usdt=intent["reserve_usdt"], reconciled=False)
            self.db.execute("INSERT INTO orders VALUES(?,?,?,?,?)",
                            (key, intent["account"], intent["strategy"], canonical(intent), canonical(receipt)))
            self._audit(key, "dispatch_claimed", {"intent_hash": fingerprint(intent)})
            self.db.execute("COMMIT")
            return True
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def dispatch(self, intent, approval, now, transport):
        # No dependency injection of a real BrokerAdapter. Deliberately exact.
        if type(transport) is not SimulatedSpotTransport:
            raise TypeError("SYNTHETIC_TRANSPORT_ONLY")
        if not self._claim(intent, approval, now):
            return self.order(intent["client_id"])["receipt"]
        key = intent["client_id"]
        try:
            observation = transport.submit(intent)
        except Exception as exc:
            self._audit(key, "dispatch_unknown", {"error_type": type(exc).__name__})
            return self.order(key)["receipt"]
        return self.observe(key, observation)

    def reconcile(self, key, transport):
        if type(transport) is not SimulatedSpotTransport:
            raise TypeError("SYNTHETIC_TRANSPORT_ONLY")
        if self.order(key) is None:
            raise ValueError("ORDER_NOT_CLAIMED")
        try:
            observation = transport.query(key)
        except (TimeoutError, ConnectionError):
            return self._unresolved_query(key, "query_unavailable_no_resend")
        if observation is None:
            return self._unresolved_query(key, "query_absent_no_resend")
        return self.observe(key, observation)

    def _unresolved_query(self, key, reason):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            receipt = self.order(key)["receipt"]
            if receipt["status"] not in OrderStatus.TERMINAL:
                receipt["status"] = OrderStatus.UNKNOWN
                receipt["reconciled"] = False
                self.db.execute("UPDATE orders SET receipt=? WHERE id=?", (canonical(receipt), key))
            self._audit(key, reason, {})
            self.db.execute("COMMIT")
            return receipt
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def observe(self, key, observation):
        """Cumulative trade evidence, using original broker-status projection."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.order(key)
            if not current:
                raise ValueError("ORDER_NOT_CLAIMED")
            intent, old = current["intent"], current["receipt"]
            try:
                updated = self._project(intent, old, observation)
            except (ValueError, KeyError, TypeError, ArithmeticError):
                # Do not lose the last valid trade facts or release reserves.
                updated = dict(old, fault="OBSERVATION_RECONCILIATION_REQUIRED", reconciled=False)
                self._audit(key, "observation_rejected", {})
            if updated != old:
                self.db.execute("UPDATE orders SET receipt=? WHERE id=?", (canonical(updated), key))
                self._audit(key, "observation", {"status": updated["status"],
                                                "cumulative_qty": updated["cumulative_qty"]})
            self.db.execute("COMMIT")
            return updated
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    @staticmethod
    def _project(intent, old, obs):
        if (obs["client_id"], obs["account"], obs["symbol"], obs["side"]) != (
                intent["client_id"], intent["account"], SYMBOL, intent["side"]):
            raise ValueError("OBSERVATION_IDENTITY")
        qty, limit, fee_rate = map(number, (intent["quantity"], intent["limit"], intent["max_fee_rate"]))
        step, tick = number(intent["step"], positive=True), number(intent["tick"], positive=True)
        cum = number(obs["cumulative_qty"])
        prior = number(old["cumulative_qty"])
        fills = {}
        total = quote = fees = ZERO
        for f in obs["fills"]:
            trade_id = f["id"]
            if not trade_id or trade_id in fills or f["fee_asset"] != "USDT":
                raise ValueError("FILL_ID_OR_FEE_ASSET_UNKNOWN")
            q, p, fee = number(f["qty"], positive=True), number(f["price"], positive=True), number(f["fee"])
            if q % step or p % tick or fee > q * p * fee_rate or (intent["side"] == "BUY" and p > limit) or (
                    intent["side"] == "SELL" and p < limit):
                raise ValueError("FILL_OUTSIDE_BOUND")
            fills[trade_id] = dict(qty=str(q), price=str(p), fee=str(fee), fee_asset="USDT")
            total += q
            quote += q * p
            fees += fee
        if total != cum or total > qty:
            raise ValueError("FILL_CUMULATIVE_MISMATCH")
        for fid, fact in old["fills"].items():
            if fid in fills and fills[fid] != fact:
                raise ValueError("CONFLICTING_TRADE")
        if cum < prior:
            return old  # stale observation never supersedes newer evidence
        if not old["fills"].keys() <= fills.keys():
            raise ValueError("MISSING_PRIOR_FILL")
        if obs["status"] not in OrderStatus.ALL:
            raise ValueError("BROKER_STATUS_UNKNOWN")
        status = project_broker_status(old["status"], obs["status"], previous_filled=prior,
                                       cumulative_filled=cum, quantity=qty)
        buy = intent["side"] == "BUY"
        updated = dict(status=status, cumulative_qty=str(cum), fills=fills,
                       quote_total=str(quote), fees_usdt=str(fees),
                       btc_delta=str(cum if buy else -cum),
                       usdt_delta=str(-quote-fees if buy else quote-fees),
                       reserved_usdt=str((qty-cum)*limit*(1+fee_rate)
                                         if buy and status not in OrderStatus.TERMINAL else ZERO),
                       reconciled=False)
        if number(intent["baseline_btc"]) + Decimal(updated["btc_delta"]) < 0:
            raise ValueError("UNALLOCATED_BTC")
        if number(intent["baseline_cash"]) + Decimal(updated["usdt_delta"]) < 0:
            raise ValueError("CASH_OVERDRAW")
        # Equal observations are no-ops, including a previously reconciled receipt.
        if all(updated[k] == old.get(k) for k in updated if k != "reconciled") and not old.get("fault"):
            return old
        return updated

    def verify_balances(self, key, strategy_cash, strategy_btc):
        """Explicit independent subaccount snapshot; no account sync or mutation."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.order(key)
            if not row:
                raise ValueError("ORDER_NOT_CLAIMED")
            i, receipt = row["intent"], row["receipt"]
            matched = (number(strategy_cash) == number(i["baseline_cash"]) + Decimal(receipt["usdt_delta"])
                       and number(strategy_btc) == number(i["baseline_btc"]) + Decimal(receipt["btc_delta"])
                       and receipt["status"] in OrderStatus.TERMINAL and not receipt.get("fault"))
            if receipt["reconciled"] != matched:
                receipt["reconciled"] = matched
                self.db.execute("UPDATE orders SET receipt=? WHERE id=?", (canonical(receipt), key))
            self._audit(key, "balances_reconciled" if matched else "balance_mismatch", {})
            self.db.execute("COMMIT")
            return matched
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
