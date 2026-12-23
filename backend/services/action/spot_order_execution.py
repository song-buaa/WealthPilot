"""Private, unregistered M6 execution candidate using the original order table.

Only a committed claim may reach the transport. No automatic resubmission.
Exact spot quantities use dedicated nullable text columns on the original
records; claim/fee receipts use the existing JSON columns.
"""
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from .models import AuditLog, OrderRecord, SymbolStrategy
from .ownership import execution_owner
from .state_machine import OrderStatus, project_broker_status
from .spot_sizing import calculate_intent, number, fingerprint, canonical
from .brokers.binance_spot_execution import SpotClaim

STATUSES = {"NEW": OrderStatus.BROKER_PENDING, "PARTIALLY_FILLED": OrderStatus.PARTIALLY_FILLED,
            "FILLED": OrderStatus.FILLED, "CANCELED": OrderStatus.CANCELLED,
            "EXPIRED": OrderStatus.EXPIRED, "REJECTED": OrderStatus.REJECTED}


@dataclass(frozen=True)
class AllocationEvidence:
    account: str
    receipt_sha256: str
    observed_at: int
    allocated_btc: str
    settled_allocated_usdt: str
    complete: bool


def prepare(signal, snapshot, quote, limits, now, *, allocation_proof, risk_result, policy_ref):
    """Inputs must be qualified by the existing account, risk and policy Owners."""
    date = datetime.fromtimestamp(now / 1000, timezone.utc)
    if (signal.strategy != "M6" or date.day != 1 or date.hour != 1 or date.minute >= 5
            or signal.known_at >= int(date.replace(minute=0, second=0, microsecond=0).timestamp()*1000)
            or snapshot.account.startswith("SIM:") or limits.policy_ref != policy_ref
            or not isinstance(allocation_proof, AllocationEvidence) or allocation_proof.complete is not True
            or allocation_proof.account != snapshot.account
            or allocation_proof.observed_at != snapshot.observed_at
            or len(allocation_proof.receipt_sha256) != 64
            or number(allocation_proof.allocated_btc) != number(snapshot.allocated_btc)
            or number(allocation_proof.settled_allocated_usdt) != number(snapshot.cash_total)
            or risk_result is None or not risk_result.passed):
        return {"reason": "M6_SCOPE_UNQUALIFIED", "intent": None}
    window_end = int(date.replace(minute=5, second=0, microsecond=0).timestamp()*1000)
    result = calculate_intent(replace(signal, valid_until=min(signal.valid_until, window_end)), snapshot, quote, limits, now, reserve_sell_fee=True)
    if result["intent"] is not None:
        result["intent"]["allocation_digest"] = fingerprint(asdict(allocation_proof))
    return result


def _transaction(manager):
    if manager.session.new or manager.session.dirty or manager.session.deleted:
        raise ValueError("COMMIT_PREPARATION_BEFORE_DISPATCH")
    if manager.session.connection().connection.driver_connection.in_transaction:
        raise ValueError("WRITE_TRANSACTION_BEFORE_DISPATCH")
    factory = sessionmaker(bind=manager.session.get_bind(), expire_on_commit=False)
    manager.session.rollback()
    return factory


def review_order(manager, strategy_id, intent, risk_result, now):
    owner = execution_owner(manager.session, manager.broker_adapter)
    if (owner.broker != "binance" or owner.account_id != intent.get("account")
            or not intent.get("allocation_digest") or not risk_result.passed
            or not intent["not_before"] <= now < intent["expires_at"]):
        raise ValueError("SPOT_REVIEW_UNQUALIFIED")
    review = AuditLog(event_type="spot_order_reviewed", payload=canonical({
        "strategy_id": strategy_id, "portfolio_id": owner.portfolio_id, "account": owner.account_id,
        "intent_digest": fingerprint(intent), "policy_ref": intent["policy_ref"],
        "epoch": manager._order_epoch(owner), "portfolio_epoch": manager._portfolio_epoch(owner.portfolio_id),
        "expires_at": intent["expires_at"],
    }))
    manager.session.add(review)
    manager.session.flush()
    return review.id


def claim_order(manager, strategy_id, intent, approval, now):
    """Commit original OrderRecord UNKNOWN before returning one scoped claim."""
    owner = execution_owner(manager.session, manager.broker_adapter)
    date = datetime.fromtimestamp(now / 1000, timezone.utc)
    if (date.day != 1 or date.hour != 1 or date.minute >= 5
            or owner.broker != "binance" or intent["account"] != owner.account_id
            or intent["strategy"] != "M6" or intent["symbol"] != "BTCUSDT"
            or not approval.get("review_id") or approval.get("confirmed") is not True
            or not intent["not_before"] <= now < intent["expires_at"]):
        raise ValueError("SPOT_APPROVAL_UNQUALIFIED")
    qty = number(intent["quantity"], positive=True)
    price = number(intent["limit"], positive=True)
    if qty % number(intent["step"], positive=True) or price % number(intent["tick"], positive=True):
        raise ValueError("SPOT_LOT_INVALID")
    key = fingerprint([owner.portfolio_id, owner.account_id, intent["client_id"]])
    factory = _transaction(manager)
    with factory() as tx:
        tx.execute(text("BEGIN IMMEDIATE"))
        tx.info.update(manager.session.info)
        if execution_owner(tx, manager.broker_adapter) != owner:
            raise ValueError("EXECUTION_OWNER_CHANGED")
        existing = tx.query(OrderRecord).filter_by(submission_key=key).one_or_none()
        if existing:
            if json.loads(existing.submission_payload_json)["intent"] != intent:
                raise ValueError("SPOT_DUPLICATE_INTENT_CHANGED")
            return existing.id, None
        review = tx.get(AuditLog, approval["review_id"])
        if review is None or review.event_type != "spot_order_reviewed":
            raise ValueError("SPOT_REVIEW_REQUIRED")
        reviewed = json.loads(review.payload)
        current_manager = manager.__class__(tx, manager.broker_adapter)
        if reviewed != {
            "strategy_id": strategy_id, "portfolio_id": owner.portfolio_id, "account": owner.account_id,
            "intent_digest": fingerprint(intent), "policy_ref": intent["policy_ref"],
            "epoch": current_manager._order_epoch(owner),
            "portfolio_epoch": current_manager._portfolio_epoch(owner.portfolio_id),
            "expires_at": intent["expires_at"],
        }:
            raise ValueError("SPOT_REVIEW_CHANGED")
        strategy = tx.get(SymbolStrategy, strategy_id)
        if strategy is None or strategy.symbol != "BTCUSDT" or strategy.status != "active" or strategy.side != intent["side"]:
            raise ValueError("SPOT_STRATEGY_UNQUALIFIED")
        if tx.query(OrderRecord).filter_by(broker_name="binance", broker_account_id=owner.account_id).filter(
                ~OrderRecord.status.in_(OrderStatus.TERMINAL)).first():
            raise ValueError("ACCOUNT_RECONCILIATION_REQUIRED")
        claim = SpotClaim(owner.account_id, intent["client_id"], intent["side"], format(qty, "f"), format(price, "f"),
                          intent["expires_at"], intent["policy_ref"], fingerprint(approval),
                          intent["reserve_usdt"], intent["max_fee_rate"])
        row = OrderRecord(strategy_id=strategy_id, broker_name="binance", portfolio_id=owner.portfolio_id,
                          broker_account_id=owner.account_id, submission_key=key,
                          submission_payload_json=canonical({"spot": asdict(claim), "intent": intent}),
                          symbol="BTCUSDT", side=claim.side, quantity=0, filled_quantity=0,
                          spot_quantity=str(qty), spot_filled_quantity="0",
                          order_type="LIMIT", status=OrderStatus.UNKNOWN,
                          fill_sync_json=canonical({"trades": {}, "filled": "0", "fees": {}}))
        strategy.spot_target_quantity = str(number(intent.get("desired_btc", intent["quantity"])))
        if strategy.spot_cumulative_filled_quantity is None:
            strategy.spot_cumulative_filled_quantity = "0"
        tx.add(row)
        tx.flush()
        manager.__class__(tx, manager.broker_adapter)._audit("SPOT_CLAIM", {"order_id": row.id, "key": key})
        tx.commit()
        return row.id, claim


def reconcile(manager, order_id, claim, observed, trades):
    """Recompute exact quantities and fees from unique authoritative trade IDs."""
    factory = _transaction(manager)
    with factory() as tx:
        tx.execute(text("BEGIN IMMEDIATE"))
        tx.info.update(manager.session.info)
        owner = execution_owner(tx, manager.broker_adapter)
        row = tx.get(OrderRecord, order_id)
        if (row is None or row.broker_account_id != owner.account_id or row.portfolio_id != owner.portfolio_id
                or json.loads(row.submission_payload_json)["spot"] != asdict(claim)
                or observed.get("symbol") != "BTCUSDT" or observed.get("clientOrderId") != claim.client_id
                or observed.get("side") != claim.side):
            raise ValueError("SPOT_OBSERVATION_IDENTITY")
        old = json.loads(row.fill_sync_json)
        order_ref = str(observed["orderId"])
        if row.broker_order_id and row.broker_order_id != order_ref:
            raise ValueError("SPOT_ORDER_ID_CHANGED")
        receipts = dict(old["trades"])
        for trade in trades:
            if (str(trade["orderId"]) != order_ref or trade.get("symbol") != "BTCUSDT"
                    or trade.get("isBuyer") is not (claim.side == "BUY")):
                raise ValueError("SPOT_TRADE_IDENTITY")
            tid = str(trade["id"])
            value = {k: trade[k] for k in ("qty", "quoteQty", "price", "commission", "commissionAsset")}
            execution_price = number(value["price"], positive=True)
            limit = number(claim.price, positive=True)
            if (claim.side == "BUY" and execution_price > limit) or (claim.side == "SELL" and execution_price < limit):
                raise ValueError("SPOT_EXECUTION_PRICE_CONFLICT")
            if tid in receipts and receipts[tid] != value:
                raise ValueError("SPOT_TRADE_CONFLICT")
            receipts[tid] = value
        filled = sum((number(t["qty"], positive=True) for t in receipts.values()), Decimal(0))
        quote_total = sum((number(t["quoteQty"], positive=True) for t in receipts.values()), Decimal(0))
        fees = {}
        for trade in receipts.values():
            asset = trade["commissionAsset"]
            if asset not in {"BTC", "USDT", "BNB"}:
                raise ValueError("SPOT_FEE_ASSET_UNQUALIFIED")
            fees[asset] = fees.get(asset, Decimal(0)) + number(trade["commission"])
        quantity = number(claim.quantity)
        if filled > quantity or filled != number(observed["executedQty"]) or quote_total != number(observed["cummulativeQuoteQty"]):
            raise ValueError("SPOT_FILL_COVERAGE_UNKNOWN")
        status = project_broker_status(row.status, STATUSES.get(observed["status"], OrderStatus.UNKNOWN),
                                       previous_filled=number(old["filled"]), cumulative_filled=filled, quantity=quantity)
        strategy = tx.get(SymbolStrategy, row.strategy_id)
        strategy.spot_cumulative_filled_quantity = str(number(strategy.spot_cumulative_filled_quantity) + filled - number(old["filled"]))
        row.spot_filled_quantity = str(filled)
        row.broker_order_id = order_ref
        row.status = status
        sign = Decimal(1) if claim.side == "BUY" else Decimal(-1)
        deltas = {"BTC": sign * filled, "USDT": -sign * quote_total, "BNB": Decimal(0)}
        for asset, fee in fees.items():
            deltas[asset] -= fee
        row.fill_sync_json = canonical({"trades": receipts, "filled": str(filled), "quote_total": str(quote_total),
                                        "fees": {asset: str(value) for asset, value in fees.items()},
                                        "asset_deltas": {asset: str(value) for asset, value in deltas.items()}})
        row.last_synced_at = datetime.now(timezone.utc)
        manager.__class__(tx, manager.broker_adapter)._audit("SPOT_RECONCILE", {"order_id": row.id, "status": status})
        tx.commit()
        return row

def recover_order(manager, order_id, *, cancel=False):
    """Query a persisted claim; cancellation never resubmits a new order."""
    owner = execution_owner(manager.session, manager.broker_adapter)
    row = manager.session.get(OrderRecord, order_id)
    if (row is None or row.portfolio_id != owner.portfolio_id or row.broker_account_id != owner.account_id
            or row.broker_name != "binance" or row.spot_quantity is None):
        raise ValueError("SPOT_CLAIM_UNQUALIFIED")
    claim = SpotClaim(**json.loads(row.submission_payload_json)["spot"])
    if cancel:
        manager.broker_adapter.cancel_order(claim)
    observation = manager.broker_adapter.get_order_status(claim)
    trades = manager.broker_adapter.trades(claim, observation["orderId"])
    return reconcile(manager, order_id, claim, observation, trades)


def dispatch_order(manager, strategy_id, intent, approval, now):
    order_id, claim = claim_order(manager, strategy_id, intent, approval, now)
    if claim is None:
        return order_id
    # Claim committed before I/O. Errors leave UNKNOWN without resending.
    manager.broker_adapter.place_order(claim)
    recover_order(manager, order_id)
    return order_id
