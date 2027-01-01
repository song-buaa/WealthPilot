"""Replay the one archived subscription against the last *pre-redemption* wallets.

Only the normal recovery transaction can append a receipt. The original claim,
subsequent manual debit and UM prefunding stay in their respective journals.
"""
from decimal import Decimal, Inexact, Rounded, localcontext
import os
import json

from sqlalchemy import text

from . import m6_earn, s2_allocation, s2_coverage, s2_personal_convert, s2_principal_only
from .models import AuditLog
from .spot_sizing import canonical, fingerprint, number


SOURCE = "M6_NATIVE_SUBSCRIPTION_BEFORE_MANUAL_PREFUND_V1"


def _check(ok):
    if not ok:
        raise ValueError("M6_HISTORICAL_SUBSCRIPTION_CONFLICT")


def _historical(owner, accepted, view, doc, proofs, reds, claimed, pages):
    """Replay only the subscribed principal. Aggregate rewards have no transferable ID."""
    proof, = proofs
    manual, = reds
    transfer = m6_earn.Transfer(**accepted["transfer"])
    transfer.parameters()
    start, end = doc["start"], doc["cut"]
    old = accepted["opening"]
    product = view.product
    amount = number(transfer.amount, positive=True)
    buy, = doc["history"]["history/subscriptionRecord"]
    paid, = doc["history"]["history/redemptionRecord"]
    _check(view.evidence == s2_principal_only._PIN and not view.spot_rewards
           and accepted["state"] == "ACCEPTED" and accepted["owner"] == owner
           and [transfer.portfolio_id, transfer.account] == owner
           and transfer.operation == "subscribe" and m6_earn._key(transfer) == accepted["key"]
           and old["account"] == owner[1] and old["product"] == transfer.product == product
           and type(buy["time"]) is int and start == old["observed_at"] <= buy["time"]
           < transfer.deadline_ms < manual["opening_at"] < manual["closing_at"]
           < proof["opening_at"] < proof["closing_at"] < end
           and buy["asset"] == "USDT" and buy["productId"] == product
           and buy["sourceAccount"] == "SPOT" and buy["status"] == "SUCCESS" and buy["type"] == "NORMAL"
           and str(buy["purchaseId"]) == accepted["broker_id"] and number(buy["amount"]) == amount
           and not old["open_refs"] and not number(old["locked_usdt"]) and number(old["spot_free"]) == amount
           and manual["native"]["redemptions"] == [paid] and manual["after"] == proof["before"])
    debit = s2_allocation._redeemed(owner, start, end, product, reds, claimed, principal_only=True)
    _check(debit == number(proof["amount"], positive=True) < view.principal
           and number(proof["after"]["um"]) - number(proof["before"]["um"]) == debit)
    # The authenticated pre-redemption wallet is an actual historical observation.
    # Bonuses post to Spot, accrual stays inside Earn. No synthetic closing wallet,
    # no claim of unique reward IDs and no interest credited to strategy principal.
    before = manual["native"]["opening"]
    rows = doc["history"]["history/rewardsRecord"]
    bonus = sum((number(r["rewards"], positive=True) for r in rows
                 if r["type"] == "BONUS" and start < r["time"] < manual["opening_at"]), Decimal(0))
    accrued = number(before["cumulativeRealtimeRewards"])
    initial = number(old["earn_total"]) - (view.principal - amount)
    _check(0 <= initial <= accrued and number(before["earn_total"]) == view.principal + accrued
           and number(old["spot_free"]) - amount + bonus == number(before["spot_free"])
           and number(proof["after"]["spot"]) == bonus
           and not any(r["type"] == "BONUS" and r["time"] <= start for r in rows))
    product_row = doc["product"]
    _check(number(proof["after"]["earn"]) == view.principal - debit
           and number(product_row["totalAmount"]) == view.principal - debit
           + number(product_row["cumulativeRealTimeRewards"]))
    # Recheck the historical dual wallets, payment chronology and bonus counters
    # using the original, content-addressed receipt at its own cut.
    s2_personal_convert._verify(doc, owner, start, end, pages, proofs, view,
                                doc["wallets"]["Spot"][0]["free"], product_row)
    return accepted | dict(state="SETTLED", source=SOURCE, spot_delta=str(-amount),
                           proof=fingerprint([SOURCE, accepted, doc, proofs, reds]),
                           observed_through=end)


def _case(session, owner, pending, pages):
    from .m6_capital import verify_history
    from .s2_execution import cash_blocked
    _check(not cash_blocked(session, *owner))
    view = s2_principal_only.prefund_view(session, *owner)
    proofs, reds = s2_coverage._private_legs(owner)
    doc = s2_personal_convert._receipt()
    verify_history(doc["start"], doc["cut"]+1, pages)
    seen = set()
    for log in session.query(AuditLog).filter_by(event_type=m6_earn.EVENT):
        row = json.loads(log.payload)
        if row["owner"] == owner and row["transfer"]["operation"] == "redeem":
            if row.get("broker_id"):
                seen.add(str(row["broker_id"]))
    with localcontext() as ctx:
        ctx.prec = 64
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        return _historical(owner, pending, view, doc, proofs, reds, seen, pages)


def recover(factory, pending, service, now):
    """GET only, no payment. Compare the sealed source again inside the cash lock."""
    owner = pending["owner"]
    if (pending["state"] != "ACCEPTED"
            or pending["transfer"]["operation"] != "subscribe"):
        return False
    if not os.environ.get("WEALTHPILOT_SQLITE_CONTRACT"):
        return False
    anchor = s2_principal_only._receipt()
    if not anchor or anchor.get("accepted") != pending:
        return False
    from .m6_earn_runtime import authority
    config = authority(*owner, now)
    _check(service.account_id == owner[1] and config and config["mode"] == "AUTO"
           and config["digest"] == pending["transfer"]["authority_ref"])
    from .m6_capital import collect_history
    from ..broker_sync.binance.client import verify_spot_identity
    doc = s2_personal_convert._receipt()
    _check(now > doc["cut"] > doc["start"] == pending["opening"]["observed_at"])
    verify_spot_identity(service.client.get("/api/v3/account", {"omitZeroBalances": "true"}), owner[1])
    pages, _ = collect_history(service.client, doc["start"], doc["cut"] + 1)
    return _append_verified(factory, pending, pages, now)


def _append_verified(factory, pending, pages, now):
    owner = pending["owner"]
    with factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        if m6_earn.journal(session, *owner)[3] != pending:
            return False
        row = _case(session, owner, pending, pages)
        _check(now > row["observed_through"])
        session.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(row)))
        session.commit()
        return True


def bridge_receipt(session, owner):
    """Recognize only the unique extension of the sealed CLAIMED -> ACCEPTED pair."""
    records = [row for log in session.query(AuditLog).filter_by(event_type=m6_earn.EVENT).order_by(AuditLog.id)
               if (row := json.loads(log.payload))["owner"] == owner]
    marked = [row for row in records if row.get("source") == SOURCE]
    if not marked:
        return None
    row, = marked
    accepted = s2_principal_only._receipt()["accepted"]
    claim = accepted | {"state": "CLAIMED"}
    del claim["broker_id"]
    matches = [r for r in records if r["key"] == accepted["key"]
               or str(r.get("broker_id")) == accepted["broker_id"]]
    doc = s2_personal_convert._receipt()
    proofs, reds = s2_coverage._private_legs(owner)
    expected = accepted | dict(state="SETTLED", source=SOURCE,
                               spot_delta=str(-number(accepted["transfer"]["amount"], positive=True)),
                               proof=fingerprint([SOURCE, accepted, doc, proofs, reds]),
                               observed_through=doc["cut"])
    _check(accepted["owner"] == owner and row == expected and matches == [claim, accepted, expected])
    return row
