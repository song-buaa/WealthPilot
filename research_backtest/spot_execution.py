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


from backend.services.action.spot_sizing import (
    number, floor_units, canonical, fingerprint, FrozenSignal, PendingOrder,
    Snapshot, Quote, Limits, calculate_intent,
)


def plan(signal, snapshot, quote, limits, now):
    if not snapshot.account.startswith("SIM:"):
        return {"reason": "SYNTHETIC_SCOPE_REQUIRED", "intent": None}
    result = calculate_intent(signal, snapshot, quote, limits, now)
    if result["intent"] is not None:
        result["intent"].pop("desired_btc")
    return result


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
