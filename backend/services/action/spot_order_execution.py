"""Private, unregistered M6 execution candidate using the original order table.

Only a committed claim may reach the transport. No automatic resubmission.
Exact spot quantities use dedicated nullable text columns on the original
records; claim/fee receipts use the existing JSON columns.
"""
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import json
import re
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from .models import AuditLog, OrderRecord, SymbolStrategy
from .ownership import ExecutionOwner, execution_owner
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
            or not re.fullmatch(r"[0-9a-f]{64}", allocation_proof.receipt_sha256)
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


def confirm_review(manager, review_id, intent, now, *, confirmed):
    """Persist an explicit single-order confirmation in the original AuditLog.

    Only the existing human confirmation boundary may call this private entry.
    A research result or review alone never supplies confirmation.
    """
    owner = execution_owner(manager.session, manager.broker_adapter)
    review = manager.session.get(AuditLog, review_id)
    if confirmed is not True or review is None or review.event_type != "spot_order_reviewed":
        raise ValueError("SPOT_APPROVAL_UNQUALIFIED")
    facts = json.loads(review.payload)
    if (facts["portfolio_id"] != owner.portfolio_id or facts["account"] != owner.account_id
            or facts["intent_digest"] != fingerprint(intent)
            or not intent["not_before"] <= now < facts["expires_at"]
            or facts["portfolio_epoch"] != manager._portfolio_epoch(owner.portfolio_id)
            or facts["epoch"] != manager._order_epoch(owner)):
        raise ValueError("SPOT_REVIEW_CHANGED")
    confirmation = AuditLog(event_type="spot_order_confirmed", payload=canonical({
        "review_id": review_id, "intent_digest": facts["intent_digest"],
        "portfolio_id": owner.portfolio_id, "account": owner.account_id,
        "confirmed_at": now, "expires_at": facts["expires_at"],
    }))
    manager.session.add(confirmation)
    manager.session.flush()
    return {"review_id": review_id, "confirmation_id": confirmation.id, "confirmed": True}


def authorize_strategy_review(manager, review_id, intent, now, *, authorization_reader=None):
    """Create an audit receipt for the existing independent PO authority, not a human click."""
    from .m6_authorization import matches, runtime_reader
    reader = authorization_reader or runtime_reader
    owner = execution_owner(manager.session, manager.broker_adapter)
    review = manager.session.get(AuditLog, review_id)
    authority = reader(owner.portfolio_id, owner.account_id, now_ms=now)
    if review is None or review.event_type != "spot_order_reviewed" or not matches(authority, intent, now=now):
        raise ValueError("M6_STRATEGY_AUTHORIZATION_REQUIRED")
    facts = json.loads(review.payload)
    if (facts["portfolio_id"] != owner.portfolio_id or facts["account"] != owner.account_id
            or facts["intent_digest"] != fingerprint(intent)
            or facts["portfolio_epoch"] != manager._portfolio_epoch(owner.portfolio_id)
            or facts["epoch"] != manager._order_epoch(owner)):
        raise ValueError("SPOT_REVIEW_CHANGED")
    receipt = AuditLog(event_type="spot_strategy_authorized", payload=canonical({
        "review_id": review_id, "intent_digest": facts["intent_digest"],
        "portfolio_id": owner.portfolio_id, "account": owner.account_id,
        "authorized_at": now, "expires_at": facts["expires_at"],
        "strategy_authorization_ref": authority["authorization_ref"],
    }))
    manager.session.add(receipt)
    manager.session.flush()
    return {"review_id": review_id, "confirmation_id": receipt.id, "approval_mode": "INDEPENDENT_STRATEGY"}


def _approval_present(approval):
    return approval.get("confirmed") is True or approval.get("approval_mode") == "INDEPENDENT_STRATEGY"


def _confirmation_valid(tx, approval, reviewed, intent, *, now, authorization_reader=None):
    confirmation = tx.get(AuditLog, approval.get("confirmation_id")) if approval.get("confirmation_id") else None
    if confirmation is None:
        return False
    facts = json.loads(confirmation.payload)
    if approval.get("approval_mode") == "INDEPENDENT_STRATEGY":
        from .m6_authorization import matches, runtime_reader
        if confirmation.event_type != "spot_strategy_authorized":
            return False
        authority = (authorization_reader or runtime_reader)(reviewed["portfolio_id"], reviewed["account"], now_ms=now)
        if not matches(authority, intent, now=now) or facts.get("strategy_authorization_ref") != authority["authorization_ref"]:
            return False
        stamp = facts["authorized_at"]
    else:
        if approval.get("confirmed") is not True or confirmation.event_type != "spot_order_confirmed":
            return False
        stamp = facts["confirmed_at"]
    return (facts["review_id"] == approval["review_id"] and facts["intent_digest"] == fingerprint(intent)
            and facts["portfolio_id"] == reviewed["portfolio_id"] and facts["account"] == reviewed["account"]
            and facts["expires_at"] == reviewed["expires_at"]
            and intent["not_before"] <= stamp <= now < facts["expires_at"])


def claim_order(manager, strategy_id, intent, approval, now):
    """Commit original OrderRecord UNKNOWN before returning one scoped claim."""
    owner = execution_owner(manager.session, manager.broker_adapter)
    date = datetime.fromtimestamp(now / 1000, timezone.utc)
    if (date.day != 1 or date.hour != 1 or date.minute >= 5
            or owner.broker != "binance" or intent["account"] != owner.account_id
            or intent["strategy"] != "M6" or intent["symbol"] != "BTCUSDT"
            or not approval.get("review_id") or not _approval_present(approval)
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
        if (intent.get("strategy_budget_digest") or approval.get("approval_mode")) and not _confirmation_valid(tx, approval, reviewed, intent, now=now):
            raise ValueError("SPOT_DURABLE_CONFIRMATION_REQUIRED")
        strategy = tx.get(SymbolStrategy, strategy_id)
        if strategy is None or strategy.symbol != "BTCUSDT" or strategy.status != "active" or strategy.side != intent["side"]:
            raise ValueError("SPOT_STRATEGY_UNQUALIFIED")
        scope_rows = tx.query(OrderRecord).filter_by(broker_name="binance", broker_account_id=owner.account_id).all()
        if any(item.status not in OrderStatus.TERMINAL or
               json.loads(item.fill_sync_json or "{}").get("reconciliation_pending") for item in scope_rows):
            raise ValueError("ACCOUNT_RECONCILIATION_REQUIRED")
        claim = SpotClaim(owner.account_id, intent["client_id"], intent["side"], format(qty, "f"), format(price, "f"),
                          intent["expires_at"], intent["policy_ref"], fingerprint(approval),
                          intent["reserve_usdt"], intent["max_fee_rate"], intent.get("sell_price_ceiling"))
        row = OrderRecord(strategy_id=strategy_id, broker_name="binance", portfolio_id=owner.portfolio_id,
                          broker_account_id=owner.account_id, submission_key=key,
                          submission_payload_json=canonical({"spot": asdict(claim), "intent": intent, "approval": approval}),
                          symbol="BTCUSDT", side=claim.side, quantity=0, filled_quantity=0,
                          order_type="LIMIT", status=OrderStatus.UNKNOWN,
                          fill_sync_json=canonical({"trades": {}, "filled": "0", "fees": {}}))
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
                or observed.get("symbol") != "BTCUSDT" or observed.get("side") != claim.side):
            raise ValueError("SPOT_OBSERVATION_IDENTITY")
        old = json.loads(row.fill_sync_json)
        order_ref = _observation_identity(row, claim, observed, old)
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
        if (filled > quantity or (observed["status"] == "FILLED" and filled != quantity)
                or filled != number(observed["executedQty"]) or quote_total != number(observed["cummulativeQuoteQty"])):
            raise ValueError("SPOT_FILL_COVERAGE_UNKNOWN")
        status = project_broker_status(row.status, STATUSES.get(observed["status"], OrderStatus.UNKNOWN),
                                       previous_filled=number(old["filled"]), cumulative_filled=filled, quantity=quantity)
        if tx.get(SymbolStrategy, row.strategy_id) is None:
            raise ValueError("SPOT_STRATEGY_UNQUALIFIED")
        row.broker_order_id = order_ref
        row.status = status
        sign = Decimal(1) if claim.side == "BUY" else Decimal(-1)
        deltas = {"BTC": sign * filled, "USDT": -sign * quote_total, "BNB": Decimal(0)}
        for asset, fee in fees.items():
            deltas[asset] -= fee
        # Recheck a new terminal observation (or newly arrived terminal fills)
        # on the next recovery tick before releasing the account risk freeze.
        terminal = status in OrderStatus.TERMINAL
        broker_terminal = STATUSES.get(observed["status"]) in OrderStatus.TERMINAL
        terminal_conflict = terminal and not broker_terminal
        terminal_followup = terminal and broker_terminal and (old.get("terminal_checked_filled") != str(filled))
        unresolved_cancel = bool(old.get("cancel_attempted") and not terminal)
        row.fill_sync_json = canonical({**old,
                                        "terminal_checked_filled": str(filled) if terminal else None,
                                        "terminal_followup": terminal_followup,
                                        "reconciliation_pending": observed["status"] not in STATUSES or terminal_followup or unresolved_cancel or terminal_conflict,
                                        "trades": receipts, "filled": str(filled), "quote_total": str(quote_total),
                                        "fees": {asset: str(value) for asset, value in fees.items()},
                                        "asset_deltas": {asset: str(value) for asset, value in deltas.items()}})
        row.last_synced_at = datetime.now(timezone.utc)
        manager.__class__(tx, manager.broker_adapter)._audit("SPOT_RECONCILE", {"order_id": row.id, "status": status})
        tx.commit()
        return row

def _observation_identity(row, claim, observed, state):
    order_ref = str(observed["orderId"])
    if not order_ref.isdigit() or int(order_ref) <= 0:
        raise ValueError("SPOT_ORDER_ID_INVALID")
    if row.broker_order_id and row.broker_order_id != order_ref:
        raise ValueError("SPOT_ORDER_ID_CHANGED")
    if (observed.get("symbol") != "BTCUSDT" or observed.get("side") != claim.side
            or number(observed.get("origQty")) != number(claim.quantity)
            or number(observed.get("price")) != number(claim.price)):
        raise ValueError("SPOT_OBSERVATION_IDENTITY")
    client_id = observed.get("clientOrderId")
    if client_id != claim.client_id:
        # A cancel may replace the original identifier, but only for a previously
        # proven exchange order and our durably reserved cancellation identifier.
        if not (row.broker_order_id == order_ref and state.get("cancel_client_id")
                and client_id == state["cancel_client_id"]):
            raise ValueError("SPOT_OBSERVATION_IDENTITY")
    if "origClientOrderId" in observed and observed["origClientOrderId"] != claim.client_id:
        raise ValueError("SPOT_CANCEL_ORIGINAL_ID_CHANGED")
    return order_ref


def _save_observation(manager, order_id, claim, observed=None, *, cancellation=False):
    """Commit identity before subsequent network calls; freeze until fills reconcile."""
    factory = _transaction(manager)
    with factory() as tx:
        tx.execute(text("BEGIN IMMEDIATE"))
        tx.info.update(manager.session.info)
        owner = execution_owner(tx, manager.broker_adapter)
        row = tx.get(OrderRecord, order_id)
        if (row is None or row.portfolio_id != owner.portfolio_id or row.broker_account_id != owner.account_id
                or json.loads(row.submission_payload_json)["spot"] != asdict(claim)):
            raise ValueError("SPOT_CLAIM_UNQUALIFIED")
        state = json.loads(row.fill_sync_json)
        if observed is not None:
            row.broker_order_id = _observation_identity(row, claim, observed, state)
        state["reconciliation_pending"] = True
        if cancellation:
            if observed.get("status") != "CANCELED" or observed.get("origClientOrderId") != claim.client_id:
                raise ValueError("SPOT_CANCEL_RECEIPT_UNQUALIFIED")
            state["cancel_receipt"] = {key: observed.get(key) for key in (
                "symbol", "orderId", "origClientOrderId", "clientOrderId", "status", "executedQty", "cummulativeQuoteQty")}
        row.fill_sync_json = canonical(state)
        tx.commit()
        return row.broker_order_id


def _reserve_cancel(manager, order_id, claim):
    factory = _transaction(manager)
    with factory() as tx:
        tx.execute(text("BEGIN IMMEDIATE"))
        tx.info.update(manager.session.info)
        owner = execution_owner(tx, manager.broker_adapter)
        row = tx.get(OrderRecord, order_id)
        if (row is None or row.portfolio_id != owner.portfolio_id or row.broker_account_id != owner.account_id
                or json.loads(row.submission_payload_json)["spot"] != asdict(claim)
                or not row.broker_order_id):
            raise ValueError("SPOT_CANCEL_IDENTITY_REQUIRED")
        state = json.loads(row.fill_sync_json)
        if row.status in OrderStatus.TERMINAL or state.get("cancel_attempted") or state.get("cancel_receipt"):
            return None
        if state.get("cancel_client_id"):
            # A reservation is not a send. The adapter atomically consumes
            # cancel_send immediately before transport, so recovery can resume
            # an unconsumed reservation after first querying the exchange.
            return state["cancel_client_id"]
        cancel_id = "s8c-" + fingerprint([claim.account, claim.client_id, row.broker_order_id])[:28]
        state.update(cancel_client_id=cancel_id, reconciliation_pending=True)
        row.fill_sync_json = canonical(state)
        tx.commit()
        return cancel_id


def recover_order(manager, order_id, *, cancel=False):
    """Recover by stable exchange order ID; at most one reserved cancel request."""
    owner = execution_owner(manager.session, manager.broker_adapter)
    row = manager.session.get(OrderRecord, order_id)
    if (row is None or row.portfolio_id != owner.portfolio_id or row.broker_account_id != owner.account_id
            or row.broker_name != "binance" or not row.is_exact_spot_order):
        raise ValueError("SPOT_CLAIM_UNQUALIFIED")
    claim = SpotClaim(**json.loads(row.submission_payload_json)["spot"])
    known_id = row.broker_order_id
    _save_observation(manager, order_id, claim)
    observation = manager.broker_adapter.get_order_status(claim, order_id=known_id)
    order_ref = _save_observation(manager, order_id, claim, observation)
    if cancel and observation.get("status") in {"NEW", "PARTIALLY_FILLED"}:
        cancel_id = _reserve_cancel(manager, order_id, claim)
        if cancel_id is not None:
            response = manager.broker_adapter.cancel_order(claim, order_id=order_ref, cancel_client_id=cancel_id)
            _save_observation(manager, order_id, claim, response, cancellation=True)
        observation = manager.broker_adapter.get_order_status(claim, order_id=order_ref)
        _save_observation(manager, order_id, claim, observation)
    trades = manager.broker_adapter.trades(claim, order_ref)
    return reconcile(manager, order_id, claim, observation, trades)


def dispatch_order(manager, strategy_id, intent, approval, now):
    order_id, claim = claim_order(manager, strategy_id, intent, approval, now)
    if claim is None:
        return order_id
    observation = manager.broker_adapter.place_order(claim)
    _save_observation(manager, order_id, claim, observation)
    recover_order(manager, order_id)
    return order_id


def recover_due(manager, now_ms):
    """Existing scheduler may call this private recovery-only entry after approval.

    No new submissions. A stored order with uncertain evidence remains frozen.
    """
    owner = execution_owner(manager.session, manager.broker_adapter)
    rows = manager.session.query(OrderRecord).filter_by(
        broker_name="binance", portfolio_id=owner.portfolio_id, broker_account_id=owner.account_id
    ).all()
    pending = []
    for row in rows:
        if not row.is_exact_spot_order:
            continue
        state = json.loads(row.fill_sync_json or "{}")
        if row.status not in OrderStatus.TERMINAL or state.get("reconciliation_pending"):
            claim = SpotClaim(**json.loads(row.submission_payload_json)["spot"])
            pending.append((row.id, now_ms >= claim.deadline_ms))
    manager.session.rollback()
    results = []
    for order_id, expired in pending:
        try:
            recovered = recover_order(manager, order_id, cancel=expired)
            state = json.loads(recovered.fill_sync_json or "{}")
            if (expired and recovered.status not in OrderStatus.TERMINAL) or (state.get("reconciliation_pending") and not state.get("terminal_followup")):
                results.append({"order_id": order_id, "status": "RECONCILIATION_REQUIRED"})
            else:
                results.append({"order_id": order_id, "status": recovered.status})
        except (ValueError, ConnectionError, KeyError, TypeError):
            manager.session.rollback()
            results.append({"order_id": order_id, "status": "RECONCILIATION_REQUIRED"})
    return results


def durable_claim_validator(factory, portfolio_id, *, policy_reader, clock, require_authority=True):
    """Bind the private runtime adapter to an original persisted approval.

    policy_reader must be the existing Policy owner resolution. No new risk
    submission survives revocation/change/expiration. Recovery can inspect an
    already-owned claim even if the original policy version has changed.
    """
    def validate(claim, action, order_id=None, cancel_client_id=None):
        if action not in {"submit", "send", "query", "cancel", "cancel_send"}:
            return False
        with factory() as tx:
            tx.execute(text("BEGIN IMMEDIATE"))
            key = fingerprint([portfolio_id, claim.account, claim.client_id])
            row = tx.query(OrderRecord).filter_by(submission_key=key, portfolio_id=portfolio_id,
                                                  broker_name="binance", broker_account_id=claim.account).one_or_none()
            if not row or row.symbol != "BTCUSDT" or not row.is_exact_spot_order:
                return False
            payload = json.loads(row.submission_payload_json)
            approval = payload.get("approval", {})
            if payload.get("spot") != asdict(claim) or fingerprint(approval) != claim.approval_digest:
                return False
            review = tx.get(AuditLog, approval.get("review_id"))
            if review is None or review.event_type != "spot_order_reviewed":
                return False
            reviewed = json.loads(review.payload)
            if (reviewed["portfolio_id"] != portfolio_id or reviewed["account"] != claim.account
                    or reviewed["strategy_id"] != row.strategy_id
                    or reviewed["intent_digest"] != fingerprint(payload["intent"])
                    or not _approval_present(approval)):
                return False
            state = json.loads(row.fill_sync_json or "{}")
            if action in {"submit", "send"}:
                if (require_authority and (not payload["intent"].get("policy_asset_snapshot_id")
                                              or not payload["intent"].get("policy_evidence_digest")
                                              or not payload["intent"].get("strategy_budget_digest")
                                              or not payload["intent"].get("strategy_authorization_ref"))):
                    return False
                if require_authority and claim.side == "BUY" and payload["intent"].get("strategy") == "M6":
                    from .quant_ops import accepts
                    if not accepts(portfolio_id, "m6_buy"):
                        return False
                if require_authority:
                    if not _confirmation_valid(tx, approval, reviewed, payload["intent"], now=clock()):
                        return False
                    from .order_manager import OrderManager
                    manager = OrderManager(tx)
                    owner = ExecutionOwner(portfolio_id, "binance", claim.account)
                    strategy = tx.get(SymbolStrategy, row.strategy_id)
                    if (strategy is None or strategy.status != "active" or strategy.side != claim.side
                            or reviewed["portfolio_epoch"] != manager._portfolio_epoch(portfolio_id)
                            or reviewed["epoch"] != manager._order_epoch(owner, excluding_order=row.id)):
                        return False
                if (clock() >= claim.deadline_ms or reviewed["expires_at"] != claim.deadline_ms
                        or policy_reader(portfolio_id) != claim.policy_ref
                        or row.status != OrderStatus.UNKNOWN or row.broker_order_id
                        or state.get("submit_attempted")):
                    return False
                if action == "send":
                    state["submit_attempted"] = True
            elif action == "query":
                if (row.broker_order_id is not None and str(order_id) != row.broker_order_id) or (row.broker_order_id is None and order_id is not None):
                    return False
            elif action in {"cancel", "cancel_send"}:
                if (not row.broker_order_id or str(order_id) != row.broker_order_id
                        or not state.get("cancel_client_id") or cancel_client_id != state["cancel_client_id"]
                        or state.get("cancel_attempted")):
                    return False
                if action == "cancel_send":
                    state["cancel_attempted"] = True
            if action in {"send", "cancel_send"}:
                row.fill_sync_json = canonical(state)
                tx.commit()
            return True
    return validate


def prepare_from_policy(signal, snapshot, quote, limits, now, *, allocation_proof,
                        policy_session, fx_usdt_cny, other_pending_buy_cny, allocated_budget_cny,
                        sell_price_ceiling=None, unsettled_credit_cny=None):
    """Server-owned candidate boundary; missing approved facts fail closed.

    The caller must bind its allocation receipt and FX to the same qualified
    account snapshot. No Earn balance or unsettled income enters settled cash.
    """
    from .risk_engine import qualified_spot_budget
    if policy_session.assets is None:
        return {"reason": "POLICY_RISK_UNQUALIFIED", "intent": None}
    captured = datetime.fromisoformat(policy_session.assets.as_of.replace("Z", "+00:00"))
    if captured.tzinfo is None or not 0 <= now-int(captured.timestamp()*1000) <= 300_000:
        return {"reason": "POLICY_EVIDENCE_STALE", "intent": None}
    rate = number(fx_usdt_cny, positive=True)
    risk, room = qualified_spot_budget(
        policy_session, policy_ref=limits.policy_ref,
        allocated_btc_value_cny=number(snapshot.allocated_btc)*number(snapshot.mark)*rate,
        allocated_cash_cny=number(snapshot.cash_total)*rate,
        other_pending_buy_cny=number(other_pending_buy_cny),
        allocated_budget_cny=number(allocated_budget_cny))
    if not risk.passed or room is None:
        return {"reason": "POLICY_RISK_UNQUALIFIED", "intent": None}
    bounded = replace(limits, max_exposure_usdt=str(min(number(limits.max_exposure_usdt), room/rate)))
    result = prepare(signal, snapshot, quote, bounded, now, allocation_proof=allocation_proof,
                     risk_result=risk, policy_ref=limits.policy_ref)
    intent = result["intent"]
    result["risk_result"] = risk
    result["bounded_limits"] = bounded
    if intent:
        intent["policy_asset_snapshot_id"] = policy_session.assets.snapshot_id
        intent["policy_evidence_digest"] = fingerprint(policy_session.assets.model_dump(mode="json"))
    if intent and intent["side"] == "SELL":
        from backend.services.investment_policy.contracts import parse_snapshot
        policy = parse_snapshot(policy_session.context["snapshot"])
        assets = policy_session.assets
        # A SELL limit is a lower bound, never a proceeds cap. Require an
        # owner-qualified conservative product price ceiling and the still
        # unsettled potential cash credit (including redemption in transit).
        if sell_price_ceiling is None or unsettled_credit_cny is None:
            return {"reason": "TEMPORARY_CASH_EXIT_REVIEW_REQUIRED", "intent": None}
        ceiling = number(sell_price_ceiling, positive=True)
        if ceiling < max(number(intent["limit"]), number(snapshot.mark)):
            return {"reason": "TEMPORARY_CASH_EXIT_REVIEW_REQUIRED", "intent": None}
        projected = assets.bucket_weights["cash"].value + (
            number(intent["quantity"])*ceiling*rate + number(unsettled_credit_cny)
        )/assets.denominator_cny
        if getattr(policy,"independent_spot_strategy",None) is None and projected > policy.allocation.temporary_cash_max:
            return {"reason": "TEMPORARY_CASH_EXIT_REVIEW_REQUIRED", "intent": None}
        # Persist the bound in the approval digest; adapter compares it to
        # current exchangeInfo before submit. Risk exit conflicts go to human review.
        intent["sell_price_ceiling"] = str(ceiling)
        intent["unsettled_credit_cny"] = str(number(unsettled_credit_cny))
    return result


def capture_spot_account(service):
    """Reuse the existing 4.1 balance validator and open-orders reader.

    The caller supplies the authorized readonly BinanceSyncService. No sync,
    persistence or trading-key access. An ownership decision is still separate.
    """
    from .open_orders import _binance_rows
    _, observed_at = service._balances()
    orders, truncated = _binance_rows(service.client, service.account_id)
    if truncated:
        raise ValueError("SPOT_OPEN_ORDER_COVERAGE_UNKNOWN")
    return {"account": service.account_id, "observed_at": int(observed_at.timestamp()*1000),
            "orders_observed_at": int(datetime.now(timezone.utc).timestamp()*1000),
            "balance_inventory": service.metadata["balance_inventory"], "orders": orders}


def account_snapshot_matches(snapshot, allocation_proof, account_receipt, *, now, max_age_ms):
    """Bind the strategy projection to the same exact balance/open-order receipt."""
    if (not isinstance(account_receipt, dict) or fingerprint(account_receipt) != allocation_proof.receipt_sha256
            or account_receipt["account"] != snapshot.account
            or account_receipt["observed_at"] != snapshot.observed_at
            or not snapshot.observed_at <= account_receipt["orders_observed_at"] <= now
            or not 0 <= now-snapshot.observed_at <= max_age_ms):
        return False
    balances = {row["asset"]: row for row in account_receipt["balance_inventory"]}
    btc, cash = balances.get("BTC"), balances.get("USDT")
    if btc is None or cash is None:
        return False
    if (number(btc["free"]) != number(snapshot.account_free_btc)
            or number(btc["quantity"]) != number(snapshot.total_account_btc)
            or number(cash["free"]) != number(snapshot.account_free_usdt)
            or number(snapshot.cash_total) > number(cash["quantity"]) + number(account_receipt.get("m6_earn_principal", 0))):
        return False
    from .open_orders import ACTIVE
    expected = {}
    for row in account_receipt["orders"]:
        ref = str(row["native_id"])
        if (row["status"] not in ACTIVE["binance"] or row["side"] not in {"BUY", "SELL"}
                or row["symbol"] != "BTCUSDT:SPOT" or row["order_type"] != "LIMIT"
                or not re.fullmatch(r"[1-9][0-9]*", ref) or ref in expected):
            return False
        expected[ref] = (row["side"], number(row["remaining_quantity"], positive=True), number(row["limit_price"], positive=True))
    actual = {row.ref: (row.side, number(row.remaining), number(row.limit)) for row in snapshot.pending}
    return len(actual) == len(snapshot.pending) and actual == expected


def prepare_from_current_policy(portfolio_id, signal, snapshot, quote, limits, now, *,
                                allocation_proof, account_receipt, exposure, fx_usdt_cny,
                                sell_price_ceiling=None, unsettled_credit_cny=None):
    """Consume the original Allocation assembly and BTC budget Owner receipt.

    Private entry: inputs are trusted internal Owner evidence, never MCP/body
    arguments. Missing strategy allocation or cash classification remains a
    refusal. No account refresh, approval, order, or funding operation.
    """
    from backend.services.allocation_service import _assembled_policy_assets
    from backend.services.investment_policy.btc_governance import ExposureEvidence, exposure_diagnostic
    from backend.services.investment_policy.contracts import MetricEvidence
    from backend.services.investment_policy.parser import PolicyError

    denied = {"reason": "OWNER_ALLOCATION_UNQUALIFIED", "intent": None}
    if not isinstance(exposure, ExposureEvidence) or not isinstance(allocation_proof, AllocationEvidence):
        return denied
    try:
        if not account_snapshot_matches(snapshot, allocation_proof, account_receipt, now=now, max_age_ms=limits.max_age_ms):
            return denied
    except (KeyError, TypeError, ValueError):
        return denied
    budget = exposure.strategy_budget_evidence
    if budget is None or budget.ownership_ref != allocation_proof.receipt_sha256:
        return denied
    if int(exposure.as_of.timestamp()*1000) != snapshot.observed_at:
        return denied
    values = exposure_diagnostic(exposure)
    rate = number(fx_usdt_cny, positive=True)
    if (values["actual_status"] != "KNOWN" or values["potential_status"] != "KNOWN"
            or values["strategy_btc_known_cny"] != number(snapshot.allocated_btc)*number(snapshot.mark)*rate
            or budget.remaining_deployable_cny != number(snapshot.cash_total)*rate
            or not exposure.denominator_qualified):
        return denied
    # Cross-check the same BTCUSDT open-order inventory. No incomplete or
    # unowned reservation is silently treated as zero.
    pending = {row.ref: (row.side, number(row.remaining)*number(row.limit)*rate)
               for row in snapshot.pending}
    exposure_orders = {row.identity: (row.side, row.value_cny) for row in exposure.open_orders}
    if len(exposure_orders) != len(exposure.open_orders) or exposure_orders != pending:
        return denied
    other_pending = sum((number(order.remaining)*number(order.limit)*rate
                         for order in snapshot.pending
                         if order.side == "BUY" and order.strategy != snapshot.strategy), Decimal(0))
    try:
        with _assembled_policy_assets(portfolio_id, strategic=False) as policy:
            assets = policy.assets
            rows = policy.allocation_hierarchy["secondary"]
            if (assets.denominator_cny != exposure.denominator_cny
                    or any(rows.get(key, {}).get("current_ratio") is None for key in ("btc", "cash"))):
                return {"reason": "POLICY_RISK_UNQUALIFIED", "intent": None}
            btc, cash = (number(rows[key]["current_ratio"]) for key in ("btc", "cash"))
            if btc*assets.denominator_cny != values["actual_cny"]:
                # The allocation ratio is a Decimal quotient; compare the
                # underlying CNY amount, avoiding division rounding.
                if number(rows["btc"]["amount_cny"]) != values["actual_cny"]:
                    return {"reason": "POLICY_RISK_UNQUALIFIED", "intent": None}
            metrics = {key: MetricEvidence(value=value, fresh=True, complete=True,
                        identity_verified=True, denominator_qualified=True, as_of=assets.as_of)
                       for key, value in (("btc", btc), ("cash", cash))}
            policy.assets = assets.model_copy(update={"btc_weight": metrics["btc"],
                                                       "bucket_weights": {**assets.bucket_weights, **metrics}})
            result = prepare_from_policy(signal, snapshot, quote, limits, now,
                allocation_proof=allocation_proof, policy_session=policy, fx_usdt_cny=rate,
                other_pending_buy_cny=other_pending, allocated_budget_cny=budget.authorized_cny,
                sell_price_ceiling=sell_price_ceiling, unsettled_credit_cny=unsettled_credit_cny)
            if result["intent"] is not None:
                result["intent"]["strategy_budget_digest"] = fingerprint(budget.model_dump(mode="json"))
                result["intent"]["strategy_authorization_ref"] = budget.authorization_ref
            return result
    except PolicyError as exc:
        return {"reason": "POLICY_RISK_UNQUALIFIED", "detail": str(exc), "intent": None}


def prepare_monthly_policy(portfolio_id, market_signal, snapshot, quote, limits, now, *,
                           capital_events, allocation_proof, account_receipt, exposure,
                           fx_usdt_cny, sell_price_ceiling=None, unsettled_credit_cny=None,
                           independent_context=None, strategy_authority=None):
    """R3.4 target + owner-qualified budget through the original execution preview.

    The caller must obtain the complete capital events from the settlement
    owner. This preview does not confer an automatic or human approval.
    """
    from .m6_monthly import current_target, net_principal, prefunded_cash

    principal = net_principal(capital_events, as_of=now)
    prefunded = prefunded_cash(capital_events, as_of=now)
    target = current_target(market_signal, snapshot, net_external_principal=principal,
                            now=now, s2_prefunded=prefunded)
    if target["signal"] is None:
        return {"reason": target["reason"], "intent": None}
    if independent_context is not None:
        from .independent_spot_risk import prepare_independent
        result=prepare_independent(portfolio_id,target["signal"],snapshot,quote,limits,now,
            allocation_proof=allocation_proof,account_receipt=account_receipt,authority=strategy_authority,
            risk_context=independent_context,fx_usdt_cny=fx_usdt_cny,sell_price_ceiling=sell_price_ceiling)
    else:
        result = prepare_from_current_policy(portfolio_id, target["signal"], snapshot, quote, limits, now,
            allocation_proof=allocation_proof, account_receipt=account_receipt, exposure=exposure,
            fx_usdt_cny=fx_usdt_cny, sell_price_ceiling=sell_price_ceiling,
            unsettled_credit_cny=unsettled_credit_cny)
    if result["intent"] is not None:
        result["intent"]["capital_event_digest"] = fingerprint([asdict(event) for event in capital_events])
        result["intent"]["net_external_principal"] = str(principal)
        result["intent"]["market_signal_digest"] = target["market_signal_digest"]
        from .m6_monthly import METHOD
        result["intent"]["strategy_method"] = METHOD
    return result


def create_runtime_adapter(factory, portfolio_id, *, runtime_authorized=False):
    """Unregistered private construction, default-disabled; no order is emitted."""
    import time
    from backend.services.investment_policy.runtime import resolve
    from .brokers.binance_spot_execution import BinanceSpotExecution

    def active_digest(pid):
        policy = resolve(pid)
        if policy.get("mode") != "POLICY_ACTIVE":
            return None
        return (policy.get("policy_reference") or {}).get("bundle_sha256")

    validator = durable_claim_validator(factory, portfolio_id, policy_reader=active_digest,
                                        clock=lambda: int(time.time()*1000))
    return BinanceSpotExecution.from_runtime(validate_claim=validator, runtime_authorized=runtime_authorized)


def spot_strategy_progress(session, strategy_id):
    """Derive exact progress from the existing immutable claims and fill ledger."""
    rows = session.query(OrderRecord).filter_by(strategy_id=strategy_id).order_by(
        OrderRecord.created_at, OrderRecord.id).all()
    exact = [row for row in rows if row.is_exact_spot_order]
    if not exact:
        return {"target_quantity": None, "cumulative_filled_quantity": "0"}
    intent = json.loads(exact[-1].submission_payload_json)["intent"]
    return {"target_quantity": str(number(intent.get("desired_btc", intent["quantity"]))),
            "cumulative_filled_quantity": str(sum((number(row.spot_filled_quantity) for row in exact), Decimal(0)))}


def read_spot_order(manager, order_id):
    """Private exact readback projection; never falls back to stock integers."""
    owner = execution_owner(manager.session, manager.broker_adapter)
    row = manager.session.get(OrderRecord, order_id)
    if (row is None or row.portfolio_id != owner.portfolio_id or row.broker_account_id != owner.account_id
            or row.broker_name != "binance" or not row.is_exact_spot_order):
        raise ValueError("SPOT_CLAIM_UNQUALIFIED")
    claim = json.loads(row.submission_payload_json)["spot"]
    state = json.loads(row.fill_sync_json)
    return {"order_id": row.id, "symbol": row.symbol, "status": row.status,
            "exchange_order_id": row.broker_order_id, "quantity": row.spot_quantity,
            "filled_quantity": row.spot_filled_quantity, "limit": claim["price"],
            "original_client_id": claim["client_id"], "cancel_client_id": state.get("cancel_client_id"),
            "fees": state.get("fees", {}), "asset_deltas": state.get("asset_deltas", {}),
            "reconciliation_pending": state.get("reconciliation_pending", False)}
