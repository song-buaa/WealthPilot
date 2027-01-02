"""Attribute a bounded native close to one shared sample. No writes or wallet commands."""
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
