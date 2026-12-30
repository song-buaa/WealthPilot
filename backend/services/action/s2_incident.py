"""R05: risk disposition of one historical reservation. Never a venue status or dispatch retry."""
import json
from sqlalchemy import text

from .models import AuditLog
from .s2_astar import HOUR
from .s2_entry_recovery import (CHECK, MINUTE, NativeReadError, append, negative_cut,
                                require, validate)
from .s2_execution import EVENT, ledger
from .spot_sizing import fingerprint

# Two opaque commitments. Scope is the exact archived claim, not an asset/date wildcard.
TARGET = "8a55cb0a9c029b88cc95e1b92c5a1d584c0eac68ef02d9fc11342ee063bd5c2c"
REVIEWED = "e6d8b8b384f9c1323fd61f0bc1b560b2906c07b62594ac78323a8d6c29e4a05a"
ASSET = "HYPE"
START = 1798567402750
RESULT = "R05_LOCAL_RISK_RETIRED"
CONFLICT = "R05_LATE_EVIDENCE"


def target(row):
    return (row.get("claimed_at") == START and row.get("state") == "CLAIMED"
            and fingerprint(fingerprint(row)) == TARGET)


def due(db, row, at):
    from .s2_entry_recovery import history
    latest = history(db, row["key"])
    if (not latest or latest["attempt"] < 23 or at < latest["next_at"] or not latest.get("cut")
            or at > latest["cut"]["observed"]+7*MINUTE):
        return False
    logs = db.query(AuditLog).filter_by(event_type=CHECK).order_by(AuditLog.id.desc())
    prior = (v for v in (json.loads(log.payload) for log in logs) if v["key"] == row["key"])
    return next(prior) == latest and bool(next(prior, {}).get("cut"))


def snapshot(db, owner, row):
    require(ledger(db, owner) == {row["key"]: row})
    records = db.query(AuditLog).filter(AuditLog.event_type.in_([EVENT, CHECK])).order_by(AuditLog.id)
    originals, checks = [], []
    for item in records:
        value = json.loads(item.payload)
        if item.event_type == EVENT:
            if value["owner"] == owner or value["key"] == row["key"] or value["client_id"] == row["client_id"]:
                originals.append(value)
        elif value["key"] == row["key"]:
            checks.append(value)
    require(originals == [row] and len(checks) >= 23 and fingerprint(checks[:23]) == REVIEWED)
    streak = 0
    previous = START
    for index, reading in enumerate(checks, 1):
        proof = reading["cut"]
        require(reading["attempt"] == index and reading["started"] == START and reading["at"] >= previous)
        if proof is None and index > 23 and reading["reason"] in {"THROTTLED", "CLOCK", "TRANSPORT", "TIMEOUT"}:
            streak = 0
            previous = reading["at"]
            continue
        streak += 1
        require(proof is not None and proof["schema"] == 1
                and reading["reason"] == "DISPATCH_UNKNOWN" and proof["original"] == fingerprint(row)
                and proof["account_scope"] == fingerprint(owner) and proof["dispatch_outcome"] == "UNKNOWN"
                and proof["lookup"] == "NOT_FOUND_TWICE" and proof["scope"] == "UM_FLAT"
                and proof["contract"] == ASSET+"USDT" and proof["from_ms"] == START - HOUR
                and previous < proof["through_ms"] < proof["observed"] <= reading["at"]+1000
                and -1000 <= reading["at"]-proof["through_ms"] <= 22_000
                and len(proof["account_digest"]) == len(proof["history"]) == 64)
        previous = reading["at"]
    require(streak >= 2 and checks[-1]["at"] >= checks[-2]["at"] + MINUTE)
    return len(checks), fingerprint(checks), checks[-1]["cut"]


def retire(client, factory, owner, row, authorized):
    """Called only by the single owner recovery loop at its normal read cadence."""
    symbol = validate(row, owner)
    require(target(row) and symbol == ASSET+"USDT" and "dispatch" not in row
            and client.config.account_id == owner[1] and client.clock() >= min(row["intent"]["ready"] + MINUTE, row["intent"]["expiry"]))
    with factory() as db:
        require(due(db,row,client.clock()))
        before = snapshot(db, owner, row)
    require(authorized() is True and before[-1]["observed"] < client.clock() <= before[-1]["observed"]+7*MINUTE)
    fresh = negative_cut(client, owner, row)
    count, chain, previous = before
    require(fresh["schema"] == 1 and fresh["through_ms"] > previous["observed"] and fresh["original"] == fingerprint(row)
            and fresh["account_scope"] == fingerprint(owner) and fresh["contract"] == symbol
            and len(fresh["account_digest"]) == len(fresh["history"]) == 64
            and fresh["dispatch_outcome"] == "UNKNOWN" and fresh["from_ms"] == START-HOUR
            and fresh["lookup"] == "NOT_FOUND_TWICE" and fresh["scope"] == "UM_FLAT")
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        current = ledger(db, owner).get(row["key"])
        if current and current["state"] == RESULT:
            require(current.get("disposition", {}).get("original") == fingerprint(row))
            return
        require(before == snapshot(db, owner, row) and authorized() is True)
        at = client.clock()
        require(0 <= at-fresh["observed"] <= 5000)
        evidence = dict(original=fingerprint(row), attestation="WP-S8-S2-LIVE/R05/8211930603",
                        release="LOCAL_SLOT_RESERVE_ONLY", dispatch_outcome="UNKNOWN",
                        at=at, reviewed=REVIEWED, prior_count=count, prior_chain=chain,
                        final_cut=fresh, sample_consumed=True)
        append(db, row | dict(state=RESULT, disposition=evidence, proof=fingerprint([row, RESULT, evidence])))


def monitor(client, factory, owner, row):
    """GET by exact client id after release. Keep protection servicing independent."""
    from .brokers.binance_s2_execution import ORDER
    original = {k:v for k,v in row.items() if k not in ("disposition", "proof")} | {"state":"CLAIMED"}
    symbol = validate(original, owner)
    require(client.config.account_id == owner[1] and target(original)
            and row["state"] == RESULT and row["proof"] == fingerprint([original, RESULT, row["disposition"]]))
    try:
        client._request("GET", ORDER, dict(symbol=symbol, origClientOrderId=original["client_id"]))
    except NativeReadError as exc:
        if exc.reason == "NOT_FOUND":
            return
        raise
    # Regardless of terminal status, a late native reference contradicts the risk cut.
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        require(ledger(db, owner).get(row["key"]) == row)
        append(db, row | dict(state=CONFLICT, conflict_at=client.clock()))
    raise ValueError("S2_LATE_RECEIPT_FREEZE")
