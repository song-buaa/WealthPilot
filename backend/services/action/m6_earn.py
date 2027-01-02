"""Isolated planning and one-shot dispatch for independently authorized M6 Earn."""
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
import re

from sqlalchemy import text

from backend.services.broker_sync.binance.client import EARN_PREFIX
from backend.services.broker_sync.binance.earn import _page, reconcile_native
from .models import AuditLog
from .spot_sizing import canonical, fingerprint, number

EVENT = "m6_earn_transfer"
HISTORICAL = "M6_NATIVE_SUBSCRIPTION_BEFORE_MANUAL_PREFUND_V1"


def subscription_terms(client):
    """Pin the USDT Flexible product from a complete official list and read its quota."""
    page = _page(client, "list", {})
    if page["status"] != "OBSERVED":
        raise ValueError("M6_EARN_PRODUCT_UNVERIFIED")
    rows = [row for row in page["rows"] if row.get("asset") == "USDT"
            and row.get("status") == "PURCHASING" and row.get("canPurchase") is True
            and row.get("canRedeem") is True and row.get("isSoldOut") is False]
    if len(rows) != 1:
        raise ValueError("M6_EARN_PRODUCT_UNVERIFIED")
    product = rows[0]["productId"]
    quota = client.get(EARN_PREFIX + "personalLeftQuota", {"productId": product})
    return product, number(rows[0]["minPurchaseAmount"], positive=True), number(quota["leftPersonalQuota"])


def idle_subscription(*, band_open, spot_free, owned_settled, reserve, venue_minimum, quota, cap):
    """Use settled strategy cash after the caller's full next-window reserve."""
    if band_open is not True:
        return Decimal(0)
    available = min(number(spot_free), number(owned_settled)) - number(reserve)
    value = min(available, number(quota), number(cap))
    return value if value >= number(venue_minimum, positive=True) else Decimal(0)


def buy_redemption(*, qualified_buy, in_window, spot_free, required_cash, owned_redeemable, quota, cap):
    """Return only the exact gap; a failed or insufficient redemption cannot authorize a buy."""
    if qualified_buy is not True or in_window is not True:
        return Decimal(0)
    gap = number(required_cash, positive=True) - number(spot_free)
    if gap <= 0:
        return Decimal(0)
    return gap if gap <= min(number(owned_redeemable), number(quota), number(cap)) else Decimal(0)


@dataclass(frozen=True)
class Transfer:
    portfolio_id: int
    account: str
    product: str
    operation: str
    amount: str
    opportunity: str
    authority_ref: str
    deadline_ms: int

    def route(self):
        return EARN_PREFIX + self.operation

    def parameters(self):
        if (self.operation not in {"subscribe", "redeem"}
                or not re.fullmatch(r"USDT[A-Za-z0-9_-]{1,60}", self.product)
                or not re.fullmatch(r"[0-9]{1,30}", self.account)
                or not re.fullmatch(r"[0-9a-f]{64}", self.authority_ref)
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,8})?", self.amount)):
            raise ValueError("M6_EARN_TRANSFER_INVALID")
        number(self.amount, positive=True)
        params = {"productId": self.product, "amount": self.amount}
        if self.operation == "subscribe":
            return params | {"sourceAccount": "SPOT", "autoSubscribe": "false"}
        return params | {"destAccount": "SPOT", "redeemAll": "false"}


def _key(transfer):
    return fingerprint([transfer.portfolio_id, transfer.account, transfer.operation, transfer.opportunity])


def dispatch_once(factory, transfer, *, qualify, send, clock, opening=None):
    """Persist the exact claim before POST. A timeout is query-only, even after restart.

    The sender is a private authenticated transport. Qualification binds the
    current policy, separately approved funding authority, product and owner.
    A broker ID proves acceptance only; it never proves settled Spot credit.
    """
    params = transfer.parameters()
    if clock() >= transfer.deadline_ms or qualify(transfer) is not True:
        raise ValueError("M6_EARN_TRANSFER_UNQUALIFIED")
    key = _key(transfer)
    claim = asdict(transfer)
    owner = [transfer.portfolio_id, transfer.account]
    with factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        matching = []
        open_keys = set()
        for log in session.query(AuditLog).filter_by(event_type=EVENT).order_by(AuditLog.id):
            record = json.loads(log.payload)
            if record["owner"] != owner:
                continue
            if record["state"] == "CLAIMED":
                open_keys.add(record["key"])
            if record["state"] == "SETTLED":
                open_keys.discard(record["key"])
            if record["key"] == key:
                matching.append(record)
        if matching:
            if matching[0]["transfer"] != claim:
                raise ValueError("M6_EARN_TRANSFER_CONFLICT")
            return matching[-1]["state"], matching[-1].get("broker_id")
        # Serialize only the actual shared USDT settlement window. S2 has
        # no registered writer; with no S2 claim the existing path is unchanged.
        from .s2_execution import cash_blocked
        if cash_blocked(session, transfer.portfolio_id, transfer.account):
            return "S2_TRANSFER_REQUIRES_RECONCILIATION", None
        if open_keys:
            return "PRIOR_TRANSFER_REQUIRES_RECONCILIATION", None
        record = {"key": key, "owner": owner, "transfer": claim, "state": "CLAIMED", "opening": opening}
        session.add(AuditLog(event_type=EVENT, payload=canonical(record)))
        session.commit()

    if clock() >= transfer.deadline_ms or qualify(transfer) is not True:
        return "CLAIMED", None
    try:
        response = send("POST", transfer.route(), params)
    except (OSError, ValueError):
        return "CLAIMED", None
    id_field = "purchaseId" if transfer.operation == "subscribe" else "redeemId"
    if not isinstance(response, dict) or response.get("success") is not True:
        return "CLAIMED", None
    broker_id = str(response.get(id_field, ""))
    if not re.fullmatch(r"[1-9][0-9]{0,39}", broker_id):
        return "CLAIMED", None
    with factory() as session:
        session.add(AuditLog(event_type=EVENT, payload=canonical(
            record | {"state": "ACCEPTED", "broker_id": broker_id}
        )))
        session.commit()
    return "ACCEPTED", broker_id


def settle(factory, transfer, *, native_record, opening, closing, rewards=()):
    """Accept only exact history plus a reconciled, freshly verified two-wallet observation.

    Opening and closing evidence come from the account owner, never from an
    advisory quote, order response, or a caller-supplied report.
    """
    if any(row["account"] != transfer.account or row["product"] != transfer.product
           for row in (opening, closing)) or closing["observed_at"] <= opening["observed_at"] \
            or any(opening.get(key) != closing.get(key) for key in ("orders_sha","locked_usdt")):
        raise ValueError("M6_EARN_SETTLEMENT_SCOPE")
    subscribe = transfer.operation == "subscribe"
    id_field = "purchaseId" if subscribe else "redeemId"
    if ((native_record.get("productId") or native_record.get("projectId")) != transfer.product
            or native_record.get("status") != ("SUCCESS" if subscribe else "PAID")
            or number(native_record.get("amount")) != number(transfer.amount)):
        raise ValueError("M6_EARN_SETTLEMENT_SCOPE")
    earn_close = number(closing["earn_total"])
    unallocated_residual = Decimal(0)
    if not subscribe and not rewards and native_record.get("destAccount") == "SPOT":
        amount = number(transfer.amount)
        expected_earn = number(opening["earn_total"]) - amount
        # A single native precision unit left in Earn is observed but never
        # included in either principal or rewards. The Spot leg stays exact.
        if (expected_earn >= 0 and earn_close - expected_earn == Decimal("0.00000001")
                and number(closing["spot_free"]) - number(opening["spot_free"]) == amount):
            unallocated_residual = earn_close - expected_earn
            earn_close = expected_earn
    result = reconcile_native(
        opening["spot_free"], opening["earn_total"], closing["spot_free"], earn_close,
        subscriptions=[native_record] if subscribe else [],
        redemptions=[] if subscribe else [native_record],
        rewards=rewards,
    )
    if (result["qualification"] != "CONDITIONAL_NATIVE_RECONCILIATION"
            or result["reward_identity_coverage"] != "UNIQUE_OBSERVED"):
        raise ValueError("M6_EARN_SETTLEMENT_UNVERIFIED")
    with factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        matching = [row for log in session.query(AuditLog).filter_by(event_type=EVENT).order_by(AuditLog.id)
                    if (row := json.loads(log.payload))["key"] == _key(transfer)]
        if (not matching or matching[-1]["state"] not in {"ACCEPTED", "SETTLED"}
                or matching[-1]["transfer"] != asdict(transfer)
                or matching[-1]["broker_id"] != str(native_record.get(id_field))
                or matching[-1].get("opening") not in (None, opening)):
            raise ValueError("M6_EARN_SETTLEMENT_IDENTITY")
        accepted = matching[-1]
        proof = fingerprint([native_record, opening, closing, rewards])
        if accepted["state"] == "SETTLED":
            if accepted["proof"] != proof:
                raise ValueError("M6_EARN_SETTLEMENT_CONFLICT")
            return accepted
        settled = accepted | {"state": "SETTLED", "proof": proof, "spot_delta": result["spot_delta"],
                              "unallocated_earn_residual": str(unallocated_residual)}
        session.add(AuditLog(event_type=EVENT, payload=canonical(settled)))
        session.commit()
        return settled


def _shared_principal(legs, product, settled, debit):
    """Internal wallet deltas only. Never append journal rows or credit rewards."""
    from decimal import localcontext, Inexact, Rounded
    if not legs:
        return Decimal(0)
    seen = {("REDEEM", str(debit["native_ref"]))}
    for row in settled:
        action = {"subscribe":"SUBSCRIBE", "redeem":"REDEEM"}[row["transfer"]["operation"]]
        key = (action, str(row["broker_id"]))
        if key in seen:
            raise ValueError("M6_EARN_RECEIPT_CONFLICT")
        seen.add(key)
    with localcontext() as ctx:
        ctx.prec = 64
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        delta = Decimal(0)
        for leg in legs:
            op = leg["action"]
            if op not in ("SUBSCRIBE", "REDEEM"):
                continue
            scope = (op, str(leg["native_ref"]))
            if (scope in seen or leg["intent"]["product"] != product
                    or leg["proof"]["records"][0]["productId"] != product
                    or leg["intent"]["opening_at"] <= debit["closing_at"]):
                raise ValueError("M6_EARN_RECEIPT_CONFLICT")
            seen.add(scope)
            amount = number(leg["intent"]["amount"], positive=True)
            delta += amount if op == "SUBSCRIBE" else -amount
        return delta


def journal(session, portfolio_id, account, *, before_manual=False):
    """Current internal principal, independently identified Spot rewards and the outstanding claim."""
    rows = {}
    for log in session.query(AuditLog).filter_by(event_type=EVENT).order_by(AuditLog.id):
        row = json.loads(log.payload)
        if row["owner"] == [portfolio_id, account]:
            rows[row["key"]] = row
    settled = [row for row in rows.values() if row["state"] == "SETTLED"]
    pending = [row for row in rows.values() if row["state"] != "SETTLED"]
    products = {row["transfer"]["product"] for row in rows.values()}
    if len(pending) > 1 or len(products) > 1:
        raise ValueError("M6_EARN_JOURNAL_CONFLICT")
    principal = sum((number(row["transfer"]["amount"]) *
                     (1 if row["transfer"]["operation"] == "subscribe" else -1)
                     for row in settled), Decimal(0))
    if any(row.get("source") == HISTORICAL for row in settled):
        from .m6_earn_history import bridge_receipt
        from .s2_coverage import _private_legs
        owner = [portfolio_id, account]
        if bridge_receipt(session, owner) is None:
            raise ValueError("M6_HISTORICAL_SUBSCRIPTION_CONFLICT")
        # S2 replays its own gross -> manual debit. Every ordinary M6 reader
        # gets net principal and cannot draw on an already redeemed leg.
        if not before_manual:
            debit, = _private_legs(owner)[1]
            principal -= number(debit["amount"], positive=True)
            # Replay only terminal same-owner receipts. Leave the historical
            # gross view unchanged: S2 applies these same movements in _fold.
            from .s2_native_cash import settled_legs
            from time import time_ns
            legs = settled_legs(session, owner, time_ns() // 1_000_000)
            principal += _shared_principal(legs, next(iter(products)), settled, debit)
    if principal < 0:
        raise ValueError("M6_EARN_PRINCIPAL_CONFLICT")
    spot_rewards = sum((Decimal(row["spot_delta"]) + number(row["transfer"]["amount"]) *
                        (1 if row["transfer"]["operation"] == "subscribe" else -1)
                        for row in settled), Decimal(0))
    return principal, spot_rewards, next(iter(products), None), next(iter(pending), None)


def has_archive(session, portfolio_id, account):
    from .m6_earn_history import bridge_receipt

    return bridge_receipt(session, [portfolio_id, account]) is not None


def trial_state(session, portfolio_id, account, opportunity):
    """Identify the approved test round from its terminal immutable receipts."""
    settled = set()
    for log in session.query(AuditLog).filter_by(event_type=EVENT):
        record = json.loads(log.payload)
        if (record["owner"] == [portfolio_id, account] and record["state"] == "SETTLED"
                and record["transfer"]["opportunity"] == opportunity):
            settled.add(record["transfer"]["operation"])
    if settled == {"subscribe", "redeem"}:
        return "COMPLETE"
    if settled == {"subscribe"}:
        return "SUBSCRIBED"
    if settled:
        raise ValueError("M6_EARN_TRIAL_CONFLICT")
    return "NEW"
