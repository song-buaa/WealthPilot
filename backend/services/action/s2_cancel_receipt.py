"""Read-backed retirement of an acknowledged S2 opening and its own acknowledged cancel."""
import json
import re

from sqlalchemy import text

from .models import AuditLog
from .s2_astar import METHOD
from .s2_entry_recovery import MINUTE, TIME, _flat_cut, require, validate
from .s2_execution import EVENT, FINAL, ledger
from .spot_sizing import canonical, fingerprint, number


def pair(rows, owner):
    """Exact pair only. Never intercept occupied, uncertain or protective siblings."""
    active = [r for r in rows if r["state"] not in FINAL]
    if len(active) != 2 or {r["action"] for r in active} != {"ENTRY", "CANCEL_ENTRY"}:
        return None
    entry, cancel = sorted(active, key=lambda row:row["action"] != "ENTRY")
    if any(r["state"] != "ACCEPTED" for r in active) or cancel["intent"].get("cancel_of") != entry:
        return None
    require(canonical(cancel["intent"]) == canonical(entry["intent"] | {"cancel_of": entry, "sequence": 1})
            and type(cancel["owner"][0]) is int and type(entry["owner"][0]) is int
            and entry["owner"] == cancel["owner"] == owner and type(owner[0]) is int
            and entry["dispatch"] == "IN_FLIGHT" and type(entry["dispatch_at"]) is int
            and type(cancel["claimed_at"]) is int
            and entry["claimed_at"] <= entry["dispatch_at"] < entry["intent"]["ready"] + MINUTE
            and entry["dispatch_at"] <= cancel["claimed_at"]
            and cancel["native_ref"] == entry["native_ref"]
            and re.fullmatch(r"[1-9][0-9]{0,29}", entry["native_ref"])
            and all(re.fullmatch("[a-f0-9]{64}", r["proof"]) for r in active)
            and type(cancel["intent"]["sequence"]) is int)
    validate(_claim(entry), owner)
    cancel_key = fingerprint([owner,METHOD,entry["intent"]["sample_id"],"CANCEL_ENTRY",1])
    require(cancel["key"] == cancel_key and cancel["client_id"] == "s2-"+cancel_key[:29])
    return entry, cancel


def _claim(entry):
    return {k:v for k,v in entry.items() if k not in {"native_ref", "proof"}} | {"state":"CLAIMED"}


def crosscheck(order, orders, cancel, now):
    """Both endpoints must independently identify an unfilled, canceled limit short."""
    require(len(orders) == 1)
    other, = orders
    require(type(order["time"]) is int and type(order["orderId"]) is int
            and order["clientOrderId"] == cancel["intent"]["cancel_of"]["client_id"]
            and type(order["updateTime"]) is int
            and type(other["orderId"]) is int and type(other["time"]) is int and type(other["updateTime"]) is int
            and all(other[k] == order[k] for k in (
                "orderId", "clientOrderId", "symbol", "time", "updateTime", "side", "positionSide",
                "type", "timeInForce", "status"))
            and order["status"] == "CANCELED"
            and str(order["orderId"]) == cancel["native_ref"]
            and cancel["claimed_at"]-1000 <= order["updateTime"] <= now
            and order["time"] >= cancel["intent"]["cancel_of"]["dispatch_at"]-1000
            and all(number(order[k], positive=True) == number(other[k], positive=True)
                    for k in ("origQty", "price"))
            and all(number(item[k]) == 0 for item in (order, other)
                    for k in ("executedQty", "cumQuote", "avgPrice")))


def _history(db, owner, legs):
    entry, cancel = legs
    keys = {entry["key"], cancel["key"]}
    sample = entry["intent"]["sample_id"]
    scoped = []
    for log in db.query(AuditLog).filter_by(event_type=EVENT).order_by(AuditLog.id):
        r = json.loads(log.payload)
        if (r["key"] in keys or r["client_id"] in (entry["client_id"], cancel["client_id"])
                or r["owner"] == owner and (r["intent"]["sample_id"] == sample or
                    (r["intent"]["asset"] == entry["intent"]["asset"] and r.get("native_ref") == entry["native_ref"]))):
            scoped.append(r)
    first, wire, ack, request, receipt = scoped[:5]
    require(ack == entry and receipt == cancel and first["dispatch"] == "RESERVED"
            and type(first["claimed_at"]) is int and type(wire["dispatch_at"]) is int
            and first | dict(dispatch="IN_FLIGHT",dispatch_at=entry["dispatch_at"]) == wire == _claim(entry)
            and request == _claim(cancel))
    require("dispatch_at" not in first and "proof" not in first and "proof" not in request)
    require(canonical(scoped[:5]) == canonical([first,wire,entry,_claim(cancel),cancel]))
    return fingerprint(scoped[:5]), scoped[5:]


def _scope(db, owner, legs):
    require(pair(ledger(db, owner).values(), owner) == legs)
    digest, suffix = _history(db, owner, legs)
    require(not suffix)
    return digest


def verify_closed(db, owner, rows):
    """A restart must find one intact two-leg commit, not two unrelated terminal rows."""
    rows = sorted(rows, key=lambda item: item["action"] != "ENTRY")
    evidence = rows[0]["disposition"]
    cancel = rows[1]
    original = [cancel["intent"]["cancel_of"],
                {k:v for k,v in cancel.items() if k != "disposition"} |
                dict(state="ACCEPTED", proof=evidence["accepted_cancel_proof"])]
    legs = pair(original, owner)
    digest, later = _history(db, owner, legs)
    require(later == rows and digest == evidence["claims"] and evidence["terminal"] == "CANCELED"
            and evidence["executed"] == "0" and evidence["order_id"] == legs[0]["native_ref"]
            and evidence["original"] == fingerprint(_claim(legs[0]))
            and evidence["cancel"] == fingerprint(legs[1])
            and all(r == base | dict(state="ZERO_FILL",proof=fingerprint([base,evidence]),disposition=evidence)
                    for r,base in zip(rows,legs,strict=True)))


def reconcile(client, factory, owner, legs):
    """No venue writes. Never hold a DB transaction during native I/O."""
    with factory() as db:
        before = _scope(db, owner, legs)
    entry, cancel = legs
    start = client.clock()
    require(client.config.account_id == owner[1] and 0 <= start-cancel["claimed_at"]
            and start-entry["claimed_at"] < 48*60*MINUTE)

    def stamp():
        t = client._request("GET", TIME, {})["serverTime"]
        require(type(t) is int and abs(t-client.clock()) <= 1000)
        return t

    left = stamp()
    order = client.query(factory, owner, entry["key"])
    require(order["status"] == "CANCELED" and type(order["updateTime"]) is int
            and order["updateTime"] <= left-2000)
    evidence = _flat_cut(client, owner, _claim(entry), order, accepted_cancel=cancel)
    right = stamp()
    require(left <= evidence["observed"]+1000 and evidence["observed"] <= right+1000
            and left <= right and 0 <= client.clock()-start <= 20_000)
    seal = evidence | dict(cancel=fingerprint(cancel), claims=before, start=left, end=right,
                           accepted_cancel_proof=cancel["proof"])
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        require(_scope(db, owner, legs) == before and 0 <= client.clock()-start <= 20_000)
        for row in legs:
            record = row | dict(state="ZERO_FILL", proof=fingerprint([row, seal]), disposition=seal)
            db.add(AuditLog(event_type=EVENT, payload=canonical(record)))
        db.flush()
        book = ledger(db, owner)
        verify_closed(db, owner, [book[row["key"]] for row in legs])
        db.commit()
