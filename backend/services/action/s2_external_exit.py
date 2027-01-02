"""One attested externally triggered exit under #27. No order, funding or operator route."""
import json

from .s2_entry_recovery import require
from .s2_protection_case import seal, validate_pair, _validate
from .s2_execution import FINAL, EVENT, ledger
from .models import AuditLog
from .spot_sizing import fingerprint, number

# Scoped commitments only; never store the SQL rows, address or native ids here.
CLAIMS = "f2970f972bf1b72e30b7d5fc8691244428bce8bb5a4d346a7dd7ec6124c5e989"
SETTLEMENT = "bbde5b5237ed45506455655f6f99590fe25d788ef912967e751c6827ff76ef6b"
PARENTS = "7daf25e56d8889d50a9a7b63e6e7e61afa9b75865cae82355461f84d758dbe94"
SOURCE = "d364d88e946b6a1cfd274f121425a2d267052c85a5c22eeb752c51bebb56dfda"
RETIRED = "R07_EXTERNAL_ONLY"
MANDATE = "WP-S8-S2-LIVE/27/2027-01-02/ALGO-EXTERNAL"


def match(rows):
    live = [v for v in rows.values() if v["state"] not in FINAL]
    if (len(live)==2 and [v["action"] for v in live]==["ENTRY","STOP"]
            and [v["state"] for v in live]==["ACCEPTED","CLAIMED"] and seal(live)==CLAIMS):
        return tuple(live)
    return None


def original(session, owner, legs):
    require(legs is not None)
    rows=ledger(session,owner)
    require(match(rows)==legs and not any(v["state"]==RETIRED for v in rows.values()))
    validate_pair(rows,owner)
    history(session,owner,legs)
    return rows,SOURCE


def history(session, owner, legs, retired=()):
    """Bind the four original claims AND observation. Neither a receipt nor a flat flag suffices."""
    entry, stop=legs
    keys = {entry["key"],stop["key"]}
    ids = {entry["client_id"],stop["client_id"]}
    rows_in_scope, observations = [], []
    for log in session.query(AuditLog).filter(AuditLog.event_type.in_(
            [EVENT,"s2_astar_protection_observation"])).order_by(AuditLog.id):
        item=json.loads(log.payload)
        if log.event_type==EVENT:
            if (item["key"] in keys or item["client_id"] in ids or
                    item["owner"]==owner and item["intent"]["sample_id"]==entry["intent"]["sample_id"]):
                rows_in_scope.append(item)
        elif item["claim"]==fingerprint(stop):
            observations.append(item)
    receipt, = observations
    require(len(rows_in_scope)==4+len(retired) and rows_in_scope[4:]==list(retired)
            and rows_in_scope[2:4]==list(legs)
            and seal([rows_in_scope[:4],receipt])==SOURCE and receipt["retry"] is False
            and receipt["original_state"]=="CLAIMED" and receipt["stage"]=="LOCAL_PROOF"
            and entry["owner"]==stop["owner"]==owner and entry["intent"]["asset"]=="ALGO"
            and entry["intent"]["authority"]==stop["intent"]["authority"])


def verify_terminal(parents, orders, fills, symbol, stop, until):
    from .s2_protection_review import _external_pair
    ordered=sorted(parents,key=lambda x:x["algoId"])
    require(seal(ordered)==PARENTS)
    child, = [o for o in orders if o["side"]=="BUY"]
    _external_pair(ordered,symbol,number(child["executedQty"],positive=True),stop,
                   closed_order=child,through=until)
    take, = [p for p in ordered if p["algoStatus"]=="FINISHED"]
    require(take["orderType"]=="TAKE_PROFIT_MARKET"
            and max(f["time"] for f in fills if f["side"]=="SELL") <= min(p["createTime"] for p in ordered)
            and child["time"] <= min(f["time"] for f in fills if f["side"]=="BUY"))


def applied(book, owner):
    if not any(row["state"]==RETIRED for row in book.values()):
        return None
    confirm(book,owner)
    leg,=[r for r in book.values() if r["state"]==RETIRED and r["action"]=="ENTRY"]
    return leg


def verify_archive(session,book,owner):
    stop=confirm(book,owner)
    root,=[r for r in book.values() if r["state"]==RETIRED and r["action"]=="ENTRY"]
    originals=[{k:v for k,v in r.items() if k not in ("proof_digest","review")} | dict(state=state)
               for r,state in ((root,"ACCEPTED"),(stop,"CLAIMED"))]
    history(session,owner,originals,(root,stop))


def confirm(book, owner):
    validate_pair(book,owner)
    stop=_validate(book,owner,RETIRED,CLAIMS,SETTLEMENT,MANDATE)
    require(stop["review"]["history"]==SOURCE and type(stop["review"]["recorded_at"]) is int
            and all(type(row["from_ms"]) is int and type(row["through_ms"]) is int
                    and set(row)=={"from_ms","through_ms","fills","claims","disposition","original_dispatch",
                                  "exchange_outcome","open_effects"} and type(row["open_effects"]) is int
                    for row in stop["review"]["evidence"])
            and seal(stop["review"]["evidence"][0] | {
                "from_ms":stop["review"]["evidence"][1]["from_ms"],
                "through_ms":stop["review"]["evidence"][1]["through_ms"]}) ==
            seal(stop["review"]["evidence"][1]))
    return stop
