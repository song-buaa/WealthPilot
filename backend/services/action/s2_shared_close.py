"""Attribute a bounded native close to one shared sample. Local evidence only, no wallet commands."""
from decimal import Decimal

from .s2_native_close import FIELD, fingerprint, number, require
from .s2_protection_case import signed, verify_cash
from .s2_protection_review import _bound, check_parent
from .s2_shared_entry import verify


def project_close(owner, book, entry, raw, *, case, start, end):
    """Use only the native reader's cut. The wallet owner separately reconciles transfers."""
    intent = entry["intent"]
    sample = intent["sample_id"]
    symbol = intent["asset"] + "USDT"
    release = intent[FIELD]
    at = entry["claimed_at"]
    require(raw["owner"] == owner and raw["entry_key"] == entry["key"] and raw["symbol"] == symbol
            and raw["start"] == start < at < end == raw["end"] <= raw["observed_at"]
            and intent["authority"] == case["authorization_ref"] and intent["sequence"] == 0
            and intent["ready"] <= at < min(intent["expiry"],intent["ready"]+60000)
            and verify(owner,case,at,release,active=False)==number(intent["liquid_cap"],positive=True))
    legs = [r for r in book.values() if r["intent"]["sample_id"] == sample]
    require(len(legs)==3 and {r["action"] for r in legs}=={"ENTRY","STOP","TAKE"}
            and book[entry["key"]] == entry and entry["state"]=="ACCEPTED")
    for row in legs:
        _bound(row,owner,row["action"])
        require(row["state"]=="ACCEPTED" and row["native_ref"] and row["proof"]
                and all(row["intent"][k]==intent[k] for k in
                        ("asset","authority","entry","qty","stop","take",FIELD)))
    first, = [o for o in raw["orders"] if o["side"]=="SELL"]
    last, = [o for o in raw["orders"] if o["side"]=="BUY"]
    amount = number(first["executedQty"],positive=True)
    require(len(raw["orders"])==2 and len(raw["parents"])==2
            and first["clientOrderId"]==entry["client_id"] and str(first["orderId"])==entry["native_ref"]
            and first["status"]=="FILLED" and amount==number(intent["qty"],positive=True)
            and last["status"]=="FILLED" and last["type"]=="MARKET"
            and number(last["executedQty"])==amount and first["time"] >= at)
    trigger = None
    for row in legs:
        if row["action"]=="ENTRY":
            continue
        parent, = [p for p in raw["parents"] if p["clientAlgoId"]==row["client_id"]]
        check_parent(row,parent)
        require(str(parent["algoId"])==row["native_ref"] and number(parent["quantity"])==amount
                and parent["closePosition"] is False and parent["priceProtect"] is False
                and first["time"] <= parent["createTime"] <= last["time"] <= parent["updateTime"] < end)
        if parent["algoStatus"]=="FINISHED":
            require(trigger is None and str(parent["actualOrderId"])==str(last["orderId"]))
            trigger=row["action"]
        else:
            require(parent["algoStatus"] in {"CANCELED","EXPIRED"}
                    and parent.get("actualOrderId") in (None,"","0",0))
    require(trigger is not None and first["updateTime"]<=last["time"]<=last["updateTime"]<end)
    trades=raw["trades"]
    events=[e for e in raw["events"] if e["incomeType"]!="TRANSFER"]
    verify_cash(events,trades,symbol)
    for order in (first,last):
        fills=[t for t in trades if t["orderId"]==order["orderId"]]
        require(sum((number(t["qty"],positive=True) for t in fills),Decimal(0))==amount
                and all(t["side"]==order["side"] and t["commissionAsset"]=="USDT"
                        and order["time"]<=t["time"]<=order["updateTime"] for t in fills))
    require(all(t["orderId"] in (first["orderId"],last["orderId"]) for t in trades)
            and all(first["time"]<=e["time"]<end and (e["incomeType"]!="FUNDING_FEE" or e["time"]<=last["updateTime"]) for e in events))
    delta=sum((signed(e["income"]) for e in events),Decimal(0))
    return dict(parent=entry["key"], native_digest=fingerprint(raw), filled=str(amount),
                trigger=trigger, closed_at=last["updateTime"], delta=str(delta))


def read_round_trip(owner, book, entry, *, case, start, end, clock):
    """No externally supplied close indicators. Return proof for the allocation reader."""
    from .s2_native_close import read_close
    raw = read_close(owner,entry,start=start,end=end,clock=clock)
    return project_close(owner,book,entry,raw,case=case,start=start,end=end), raw

def _orders(book, sample):
    from .s2_execution import FLOW
    return {k:r for k,r in book.items() if r["action"] not in FLOW and r["intent"]["sample_id"]==sample}


def _receipt(owner, entry, result):
    return result | dict(owner=owner, client_id=entry["client_id"], native_ref=entry["native_ref"],
                         asset=entry["intent"]["asset"], sample_id=entry["intent"]["sample_id"],
                         pin=entry["intent"][FIELD]["pin"], remaining="0", flat=True, no_siblings=True,
                         terminal=True, reconciled=True, orders_complete=True, trades_complete=True,
                         income_complete=True, fees_matched=True, funding_matched=True, history_complete=True)


def reconcile_close(release, owner, entry):
    """Save all three results together. A stale observation cannot retire any leg."""
    from sqlalchemy import text
    from .s2_execution import ledger, AuditLog, EVENT, canonical, FINAL
    from .s2_owner_inputs import FUNDING_WINDOW_MS

    factory, clock = release.factory, release.clock
    now = clock()
    require(owner==release.owner and release.connected(owner,now) is True)
    with factory() as db:
        book = ledger(db,owner)
    sample = entry["intent"]["sample_id"]
    legs = _orders(book,sample)
    require(book[entry["key"]] == entry and len(legs)==3 and
            all(r["state"] in FINAL or k in legs for k,r in book.items()))
    release.original_entry(owner,entry,now)
    case = release.readers.authority_read(owner.copy(),entry["claimed_at"])
    start = entry["claimed_at"]-1
    # A cut must precede the first native server clock on this read.
    end = clock()-min(500,FUNDING_WINDOW_MS//4)
    result,raw = read_round_trip(owner,legs,entry,case=case,start=start,end=end,clock=clock)
    require(not any(e["incomeType"]=="TRANSFER" for e in raw["events"]))
    proof = _receipt(owner,entry,result)
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        require(ledger(db,owner)==book and 0 <= clock()-end <= FUNDING_WINDOW_MS)
        for row in legs.values():
            final = row | dict(state="RECONCILED", proof=fingerprint(proof))
            if row["action"]=="ENTRY":
                final.update(round_trip=proof, close_evidence=raw, accepted_legs=legs)
            else:
                final["closed_by"]=entry["key"]
            db.add(AuditLog(event_type=EVENT,payload=canonical(final)))
        db.commit()


def replay_closes(factory, owner, postings, terminal, through):
    """Match each private cut against the full account income read, once, before netting."""
    from .s2_execution import ledger
    with factory() as db:
        book=ledger(db,owner)
    tagged = [r for r in book.values() if "round_trip" in r or "closed_by" in r]
    if not tagged:
        return postings, Decimal(0)
    pending = list(postings)
    net = Decimal(0)
    seen=set()
    for entry in sorted((r for r in tagged if "round_trip" in r), key=lambda r:r["claimed_at"]):
        raw, legs = entry["close_evidence"],entry["accepted_legs"]
        start, end = raw["start"],raw["end"]
        require(start < entry["claimed_at"] < end and not any(e["incomeType"]=="TRANSFER" for e in raw["events"]))
        require(terminal < start == entry["claimed_at"]-1 and end <= through)
        close=replay_entry(owner,book,entry)
        require(not seen.intersection(legs))
        seen.update(legs)
        scoped=sorted((e for e in pending if start<=e["time"]<end),key=lambda e:(e["incomeType"],e["tranId"]))
        require(scoped==raw["events"] and not any(e["incomeType"]=="TRANSFER" for e in scoped))
        pending=[e for e in pending if not start<=e["time"]<end]
        net+=signed(close["delta"])
        terminal=end-1
    require(seen=={r["key"] for r in tagged})
    return pending,net


def replay_entry(owner,book,entry):
    from .s2_runtime import read_authority
    raw, legs = entry["close_evidence"],entry["accepted_legs"]
    start, end = raw["start"],raw["end"]
    require(start==entry["claimed_at"]-1 and end<=raw["observed_at"] and
            not any(e["incomeType"]=="TRANSFER" for e in raw["events"]))
    original = legs[entry["key"]]
    case=read_authority(*owner,entry["claimed_at"])
    result=project_close(owner,legs,original,raw,case=case,start=start,end=end)
    close=_receipt(owner,original,result)
    require(close==entry["round_trip"] and entry["proof"]==fingerprint(close)
            and set(_orders(book,entry["intent"]["sample_id"]))==set(legs))
    for key, leg in legs.items():
        actual=book[key]
        expected=leg | dict(state="RECONCILED",proof=entry["proof"])
        if key==entry["key"]:
            expected.update(round_trip=close,close_evidence=raw,accepted_legs=legs)
        else:
            expected["closed_by"]=entry["key"]
        require(expected==actual)
    return close
