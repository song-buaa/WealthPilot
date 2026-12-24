"""Owner-scoped opening allocation and exact settlement-to-cash reconciliation."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import re

from sqlalchemy import text

from backend.services.broker_sync.binance.client import verify_spot_identity
from backend.services.portfolio_history.spot_wallet_archive import collect_interval, _routes, _rows
from .m6_monthly import CapitalMovement, PREFUND_PREFIX, PREFUND_ROUTES, net_principal, prefunded_cash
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


def read_prefund_proofs(portfolio_id, account):
    """Consume privately installed 4.1/4.5 settlement evidence, never UM balances."""
    from app.shared_sqlite import private_file
    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if not contract:
        return ()
    path = Path(contract).parent / "s2-m6-prefund-settlements.json"
    if not path.exists() and not path.is_symlink():
        return ()
    payload = json.loads(private_file(path, 0o600).read_bytes())
    if (payload.get("schema") != "wp.s2.m6-prefund-settlements.v1"
            or payload.get("owner") != [portfolio_id, account]
            or not isinstance(payload.get("proofs"), list)):
        raise ValueError("M6_S2_PREFUND_OWNER_MISMATCH")
    return payload["proofs"]


def _prefund_event(route, raw, proofs, owner, lower, upper):
    from .s2_execution import verify_transfer
    ref = str(raw.get("tranId") or "")
    at = raw.get("timestamp")
    matches = [p for p in proofs if p.get("native_ref") == ref]
    if (len(matches) != 1 or owner is None or not re.fullmatch(r"[0-9]{1,30}", ref)
            or raw.get("type") != route or raw.get("asset") != "USDT" or raw.get("status") != "CONFIRMED"
            or type(at) is not int or not lower <= at < upper):
        raise ValueError("M6_S2_PREFUND_SOURCE_UNQUALIFIED")
    proof = matches[0]
    if (proof.get("funding_mode") != "MANUAL_PREFUND" or proof.get("attribution") != "S2_ONLY"
            or not all(isinstance(proof.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", proof[key])
                       for key in ("native_receipt_sha256", "allocation_receipt_sha256"))
            or type(proof.get("opening_at")) is not int or type(proof.get("closing_at")) is not int
            or not proof["opening_at"] <= at <= proof["closing_at"] <= upper):
        raise ValueError("M6_S2_PREFUND_OWNER_UNQUALIFIED")
    amount = number(raw["amount"], positive=True)
    action = "SPOT_TO_UM" if route == "MAIN_UMFUTURE" else "UM_TO_SPOT"
    verify_transfer(action, amount, proof, owner=owner, native_ref=ref, client_id=None)
    return CapitalMovement(f"{PREFUND_PREFIX}{route}:{ref}", "INTERNAL_TRANSFER", str(amount), at, True)


def _allowed_movement(event):
    return event.kind == "EXTERNAL_DEPOSIT" or (
        event.kind == "INTERNAL_TRANSFER" and event.event_ref.startswith(PREFUND_PREFIX)
    )


def settled_deposits(client, account, lower, upper, *, portfolio_id=None, prefund_proofs=()):
    """Read qualified deposits and separately attributed S2 legs.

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
            if label in PREFUND_ROUTES and rows and prefund_proofs:
                for raw in rows:
                    event = _prefund_event(label, raw, prefund_proofs,
                                           [portfolio_id, account] if portfolio_id is not None else None,
                                           start, end)
                    if event.event_ref in found and found[event.event_ref] != event:
                        raise ValueError("M6_CAPITAL_EVENT_CONFLICT")
                    found[event.event_ref] = event
                continue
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
                if event.event_ref in found and found[event.event_ref] != event:
                    raise ValueError("M6_CAPITAL_EVENT_CONFLICT")
                found[event.event_ref] = event
        start = end
    events = tuple(sorted(found.values(), key=lambda row: (row.effective_at, row.event_ref)))
    return events, fingerprint([evidence, prefund_proofs] if prefund_proofs else evidence)


def reconciled_capital(opening_receipt, deposits, inventory, *, account, cash_total, now, earn_principal=0, earn_spot_rewards=0):
    """Exact USDT bridge: opening + qualified flows + actual M6 trade deltas."""
    if opening_receipt["account"] != account:
        raise ValueError("M6_CAPITAL_OWNER_MISMATCH")
    base = CapitalMovement(**opening_receipt["event"])
    if base.kind != "OPENING_ALLOCATION" or not base.settled or not base.effective_at <= now:
        raise ValueError("M6_CAPITAL_OPENING_UNQUALIFIED")
    if any(not _allowed_movement(event) or event.settled is not True
           or not base.effective_at <= event.effective_at <= now for event in deposits):
        raise ValueError("M6_CAPITAL_DEPOSIT_UNQUALIFIED")
    events = [base, *deposits]
    expected = (net_principal(events, as_of=now) + inventory["net_trade_usdt"]
                - number(earn_principal) + number(earn_spot_rewards) - prefunded_cash(events, as_of=now))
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
            if (not _allowed_movement(event) or event.settled is not True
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
