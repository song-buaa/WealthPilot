"""Read-only, one previously authenticated flat S2 round trip. No reset or owner override."""
from decimal import Decimal
from .s2_execution import FINAL, ledger
from .s2_protection_case import (
    FILLS, HISTORY, TRADES, INCOME, RELEASED, MINUTE, seal, signed, verify_cash, validate_pair,
    _page, require,
)
from .spot_sizing import number
from .m6_capital import MAX_CHUNK_MS


def _income_windows(start, end):
    # Native income queries include both endpoints. Preserve the original
    # final boundary so a posting exactly at the cut is still rejected.
    while start <= end:
        upper = min(start + 7*24*60*MINUTE - 1, end)
        yield start, upper
        start = upper + 1


def released_entry(factory, owner):
    with factory() as db:
        book=ledger(db,owner)
    if not any(r["state"]==RELEASED for r in book.values()):
        return None
    stop=validate_pair(book,owner)
    require(all(r["state"] in FINAL for r in book.values()))
    entry,=[r for r in book.values() if r["state"]==RELEASED and r["action"]=="ENTRY"]
    require(entry["review"]==stop["review"])
    return entry


def ledger_delta(owner, entry, start, end, proof):
    """Reverify the case seal, not a balance difference, a local flag or a P&L estimate."""
    require(type(start) is int and type(end) is int and 0 < start < end)
    fields = {"owner","start","end","orders","trades","events"}
    if end - start > MAX_CHUNK_MS:
        fields.add("income_pages")
    require(type(proof) is dict and set(proof)==fields
            and type(proof["owner"][0]) is int and type(proof["start"]) is int and type(proof["end"]) is int)
    require(entry["owner"]==owner and proof["owner"]==owner and proof["start"]==start
            and proof["end"]==end and start < entry["claimed_at"]
            < entry["review"]["recorded_at"] < end)
    orders,trades,postings=proof["orders"],proof["trades"],proof["events"]
    require(seal([orders,trades,postings])==FILLS and entry["review"]["evidence"][1]["fills"]==FILLS)
    if "income_pages" in fields:
        # A short legacy proof with just an edited end cannot extend coverage.
        # Require all original pages, including empty intervals, in order.
        expected = [(lo, hi, seal([p for p in postings if lo <= p["time"] <= hi]))
                    for lo, hi in _income_windows(start, end)]
        require(seal(proof["income_pages"]) == seal(expected))
    symbol=entry["intent"]["asset"]+"USDT"
    require(all(start < r["time"] < end for r in postings+trades)
            and all(t["positionSide"]=="SHORT" and t["symbol"]==symbol for t in trades))
    verify_cash(postings,trades,symbol)
    delta=sum((signed(row["income"]) for row in postings),Decimal(0))
    require(delta.is_finite() and delta < 0)
    return delta


def read_settlement(owner, entry, start, end):
    """Bounded native GETs. All-account income, including OTHER symbols.
    Specific frozen full orders/trades bind every posting to the approved case.
    A saturated page, any later row or a missing segment stops admission.
    """
    from .brokers.binance_s2_execution import S2NativeExecution
    from .brokers.binance_spot_execution import quant_configuration
    from .s2_observation import milliseconds
    config=quant_configuration()
    require(config.account_id==owner[1] and config.https_connect_port
            and type(start) is int and type(end) is int and 0 < start < entry["claimed_at"]-60*MINUTE
            and entry["claimed_at"] < entry["review"]["recorded_at"] < end)
    client=S2NativeExecution(config,milliseconds)
    args=dict(symbol=entry["intent"]["asset"]+"USDT",startTime=entry["claimed_at"]-60*MINUTE,
              endTime=entry["review"]["recorded_at"],limit=1000)
    orders=sorted(_page(client,HISTORY,args),key=lambda r:r["orderId"])
    trades=sorted(_page(client,TRADES,args),key=lambda r:r["id"])
    events=[]
    pages = []
    for lower, upper in _income_windows(start, end):
        rows = _page(client, INCOME, dict(startTime=lower, endTime=upper, limit=1000))
        require(all(type(row["time"]) is int and lower <= row["time"] <= upper for row in rows))
        pages.append((lower, upper, seal(sorted(rows, key=lambda x:(x["incomeType"],x["tranId"])))))
        events.extend(rows)
    events.sort(key=lambda x:(x["incomeType"],x["tranId"]))
    proof = dict(owner=owner.copy(),start=start,end=end,orders=orders,trades=trades,events=events)
    if end - start > MAX_CHUNK_MS:
        proof["income_pages"] = pages
    return proof


def project(factory, owner, proofs, through, original, excluded, balance, available, history):
    """No second contribution, increase of capital, foreign wallet or automatic path."""
    entry=released_entry(factory,owner)
    if entry is None:
        require(balance==available==original+excluded and "r07_close" not in history)
        return original
    require(len(proofs)==1 and proofs[0]["operation"]=="SPOT_TO_UM"
            and original==number(proofs[0]["amount"],positive=True)
            and excluded==number(proofs[0]["before"]["um"]) and balance==available)
    start=proofs[0]["closing_at"]
    delta=ledger_delta(owner,entry,start,through,history["r07_close"])
    free=original+delta
    require(0<free<original and balance==excluded+free)
    return free
