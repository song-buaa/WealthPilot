"""Owner-scoped opening allocation and exact settlement-to-cash reconciliation."""
from dataclasses import asdict
from decimal import Decimal
import json
import re

from sqlalchemy import text

from backend.services.broker_sync.binance.client import verify_spot_identity
from backend.services.portfolio_history.spot_wallet_archive import collect_interval, _routes, _rows
from .m6_monthly import CapitalMovement, net_principal
from .models import AuditLog
from .spot_sizing import canonical, fingerprint, number

OPENING_EVENT = "m6_capital_opening"
MAX_CHUNK_MS = 29 * 86400 * 1000


def _opening(session, portfolio_id, account):
    found = []
    for log in session.query(AuditLog).filter_by(event_type=OPENING_EVENT):
        data = json.loads(log.payload)
        if data.get("portfolio_id") == portfolio_id and data.get("account") == account:
            found.append(data)
    if len(found) > 1:
        raise ValueError("M6_CAPITAL_OPENING_CONFLICT")
    return found[0] if found else None


def opening(session, portfolio_id, account, receipt, *, authority, inventory, eligible_reserved_usdt="0", earn_principal=0, earn_spot_rewards=0):
    """Persist original opening USDT from the exact account receipt, once.

    Approved legacy reservations are counted only when independently bound;
    cancellation does not subsequently add the same capital a second time.
    Initial nonstrategy BTC is not allocated. No exchange call in this function.
    """
    if (not authority or authority["portfolio_id"] != portfolio_id or authority["account"] != account
            or receipt["account"] != account or inventory["trade_count"] != 0 or inventory["allocated_btc"] != 0):
        raise ValueError("M6_CAPITAL_OPENING_UNQUALIFIED")
    balance = [r for r in receipt["balance_inventory"] if r["asset"] == "USDT"]
    if len(balance) != 1:
        raise ValueError("M6_CAPITAL_OPENING_UNQUALIFIED")
    spot = number(balance[0]["free"]) + number(eligible_reserved_usdt)
    if spot > number(balance[0]["quantity"]) or number(earn_spot_rewards) > spot:
        raise ValueError("M6_CAPITAL_OPENING_UNQUALIFIED")
    value = spot + number(earn_principal) - number(earn_spot_rewards)
    if earn_principal and number(receipt.get("m6_earn_principal", 0)) != number(earn_principal):
        raise ValueError("M6_CAPITAL_OPENING_UNQUALIFIED")
    session.rollback()
    session.execute(text("BEGIN IMMEDIATE"))
    saved = _opening(session, portfolio_id, account)
    if saved:
        session.rollback()
        return saved
    event = CapitalMovement("m6-opening:" + fingerprint([portfolio_id, account, receipt]),
                            "OPENING_ALLOCATION", str(value), receipt["observed_at"], True)
    data = {"portfolio_id":portfolio_id, "account":account, "event":asdict(event),
            "receipt_sha256":fingerprint(receipt), "authorization_ref":authority["authorization_ref"]}
    session.add(AuditLog(event_type=OPENING_EVENT, payload=canonical(data)))
    session.commit()
    return data


def settled_deposits(client, account, lower, upper):
    """All official allowed Spot wallet routes, complete pages and exact native IDs.

    Other movement types remain unqualified for this automatic strategy ledger;
    a detected cash discrepancy also refuses the result, rather than inferring
    deposits from balances. Query dates are exact UTC and not report-day keys.
    """
    if upper <= lower:
        raise ValueError("M6_CAPITAL_WINDOW_INVALID")
    verify_spot_identity(client.get("/api/v3/account", {"omitZeroBalances":"true"}), account)
    found = {}
    evidence = []
    start = lower
    while start < upper:
        end = min(start + MAX_CHUNK_MS, upper)
        pages = collect_interval(client, start, end)
        evidence.append(fingerprint([start, end, pages]))
        for label, _, transfer in _routes():
            rows = _rows(pages[label], transfer)
            if label != "deposit" and rows:
                raise ValueError("M6_CAPITAL_UNCLASSIFIED_MOVEMENT")
            for raw in rows if label == "deposit" else ():
                ref = str(raw.get("id") or "")
                settled = raw.get("completeTime")
                inserted = raw.get("insertTime")
                if (not re.fullmatch(r"[0-9]{1,30}", ref) or raw.get("coin") != "USDT"
                        or raw.get("walletType") != 0 or raw.get("transferType") != 0
                        or raw.get("status") != 1 or type(settled) is not int or type(inserted) is not int
                        or not 0 < inserted <= settled or not lower <= settled < upper):
                    raise ValueError("M6_CAPITAL_DEPOSIT_UNQUALIFIED")
                event = CapitalMovement("binance:deposit:"+ref,"EXTERNAL_DEPOSIT",
                                        str(number(raw["amount"], positive=True)),settled,True)
                if ref in found and found[ref] != event:
                    raise ValueError("M6_CAPITAL_EVENT_CONFLICT")
                found[ref] = event
        start = end
    return tuple(sorted(found.values(), key=lambda row: (row.effective_at, row.event_ref))), fingerprint(evidence)


def reconciled_capital(opening_receipt, deposits, inventory, *, account, cash_total, now, earn_principal=0, earn_spot_rewards=0):
    """Exact USDT bridge: opening + qualified flows + actual M6 trade deltas."""
    if opening_receipt["account"] != account:
        raise ValueError("M6_CAPITAL_OWNER_MISMATCH")
    base = CapitalMovement(**opening_receipt["event"])
    if base.kind != "OPENING_ALLOCATION" or not base.settled or not base.effective_at <= now:
        raise ValueError("M6_CAPITAL_OPENING_UNQUALIFIED")
    if any(event.kind != "EXTERNAL_DEPOSIT" or not event.settled
           or not base.effective_at <= event.effective_at <= now for event in deposits):
        raise ValueError("M6_CAPITAL_DEPOSIT_UNQUALIFIED")
    events = [base, *deposits]
    expected = (net_principal(events, as_of=now) + inventory["net_trade_usdt"]
                - number(earn_principal) + number(earn_spot_rewards))
    if expected != number(cash_total):
        raise ValueError("M6_CAPITAL_CASH_BRIDGE_UNQUALIFIED")
    return events


CHECKPOINT_EVENT = "m6_capital_checkpoint"


def capital_history(session, portfolio_id, account, opening_receipt):
    """Read the append-only settled range chain instead of refetching all history monthly."""
    start=opening_receipt["event"]["effective_at"]
    previous=fingerprint(opening_receipt)
    deposits=[]
    for log in session.query(AuditLog).filter_by(event_type=CHECKPOINT_EVENT).order_by(AuditLog.id):
        row=json.loads(log.payload)
        if row["portfolio_id"]!=portfolio_id or row["account"]!=account:
            continue
        payload=row["payload"]
        if (row["sha256"]!=fingerprint(payload) or payload["previous"]!=previous
                or payload["start"]!=start or payload["end"]<=start):
            raise ValueError("M6_CAPITAL_CHECKPOINT_CONFLICT")
        for item in payload["deposits"]:
            event=CapitalMovement(**item)
            if (event.kind!="EXTERNAL_DEPOSIT" or not event.settled
                    or not start<=event.effective_at<payload["end"]):
                raise ValueError("M6_CAPITAL_CHECKPOINT_CONFLICT")
            deposits.append(event)
        previous=row["sha256"]
        start=payload["end"]
    return start,previous,tuple(deposits)


def checkpoint(session, portfolio_id, account, opening_receipt, *, start, end, previous,
               deposits, source_digest, account_receipt, inventory, earn_principal=0, earn_spot_rewards=0):
    if end==start:
        return
    if (end<start or not source_digest or account_receipt["account"]!=account
            or not 0<=account_receipt["observed_at"]-end<=60_000):
        raise ValueError("M6_CAPITAL_CHECKPOINT_UNQUALIFIED")
    session.rollback()
    session.execute(text("BEGIN IMMEDIATE"))
    actual_start,actual_previous,old=capital_history(session,portfolio_id,account,opening_receipt)
    if actual_start!=start or actual_previous!=previous:
        raise ValueError("M6_CAPITAL_CHECKPOINT_CHANGED")
    cash=[r for r in account_receipt["balance_inventory"] if r["asset"]=="USDT"]
    if len(cash)!=1 or number(cash[0]["locked"]):
        raise ValueError("M6_CAPITAL_CHECKPOINT_UNQUALIFIED")
    reconciled_capital(opening_receipt,old+tuple(deposits),inventory,account=account,
                       cash_total=cash[0]["free"],now=end,earn_principal=earn_principal,earn_spot_rewards=earn_spot_rewards)
    payload={"start":start,"end":end,"previous":previous,"deposits":[asdict(event) for event in deposits],
             "source_sha256":source_digest,"account_receipt_sha256":fingerprint(account_receipt),
             "inventory_sha256":inventory["receipt_sha256"]}
    session.add(AuditLog(event_type=CHECKPOINT_EVENT,payload=canonical({"portfolio_id":portfolio_id,
        "account":account,"payload":payload,"sha256":fingerprint(payload)})))
    session.commit()
