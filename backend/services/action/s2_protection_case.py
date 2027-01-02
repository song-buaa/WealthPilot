"""Two separately sealed dispositions #27 R07. No dispatch, retry, operator switch or synthetic native result."""
import json
from decimal import Decimal

from sqlalchemy import text

from .models import AuditLog
from .s2_entry_recovery import (TIME, HISTORY, TRADES, ALGOS, MINUTE, NativeReadError,
                                require, _page)
from .s2_execution import EVENT, FINAL, ledger
from .s2_native_protection import REGULAR, CONDITIONAL, ACCOUNT
from .s2_protection_review import exposure
from .spot_sizing import canonical, fingerprint, number

# Commitments to the two scoped private originals and already reviewed native
# round trip. Never substitute another sample, owner or a newer last-N page.
PAIR = "829b4938d577f6f1bb9aa6b0929c5312934f59cf78ee06a23f4537a34de772d5"
FILLS = "c4d3c5d1684203bf6486f686a8352c8a4b1caa6b1d58fc0b6c6893a458f50df4"
RELEASED = "R07_RISK_ONLY"
CONFLICT = "R07_LATE_EVIDENCE"
AUTHORIZATION = "WP-S8-S2-LIVE/R07/8242632075"
INCOME = "/fapi/v1/income"


def record_wire(factory, owner, row, stage, at):
    """Supplementary classification for a new leg only. Never a retirement input."""
    require(row["action"] in {"STOP","TAKE"} and row["state"]=="CLAIMED" and row["owner"]==owner)
    require(stage in {"LOCAL_BEFORE_WIRE","LOCAL_PROOF","TRANSPORT_UNKNOWN","RECEIPT_UNVERIFIED",
                      "NATIVE_ERROR_CLOCK","NATIVE_ERROR_TRIGGER","NATIVE_ERROR_MODE",
                      "NATIVE_ERROR_PRECISION","NATIVE_ERROR_PERMISSION","NATIVE_ERROR_CONFLICT"})
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        require(ledger(db,owner).get(row["key"])==row)
        receipt=dict(claim=fingerprint(row),stage=stage,at=at,original_state="CLAIMED",retry=False)
        db.add(AuditLog(event_type="s2_astar_protection_observation",payload=canonical(receipt)))
        db.commit()


def seal(value):
    return fingerprint(fingerprint(value))


def pair(book):
    entries = [r for r in book.values() if r["action"]=="ENTRY" and r["state"]=="ACCEPTED"]
    stops = [r for r in book.values() if r["action"]=="STOP" and r["state"]=="CLAIMED"]
    if len(entries) == len(stops) == 1 and seal([entries[0], stops[0]]) == PAIR:
        return entries[0], stops[0]
    return None


def archive(db, owner, legs):
    entry, stop = legs
    require(entry["owner"]==stop["owner"]==owner and seal(list(legs))==PAIR)
    book = ledger(db, owner)
    require([r for r in book.values() if r["state"] not in FINAL] == list(legs)
            and not any(r["state"] == RELEASED for r in book.values()))
    target = [r["key"] for r in legs]
    clients = [r["client_id"] for r in legs]
    sample = entry["intent"]["sample_id"]
    scoped = []
    for record in db.query(AuditLog).filter_by(event_type=EVENT).order_by(AuditLog.id):
        v = json.loads(record.payload)
        if (v["key"] in target or v["client_id"] in clients
                or v["intent"]["sample_id"]==sample and v["owner"]==owner):
            scoped.append(v)
    require(len(scoped) == 4 and scoped[-2:]==[entry,stop]
            and all(r["state"]=="CLAIMED" and r["key"]==entry["key"]
                    and r["intent"]==entry["intent"] and r["client_id"]==entry["client_id"]
                    and r["owner"]==owner for r in scoped[:2])
            and [r.get("dispatch") for r in scoped[:2]]==["RESERVED","IN_FLIGHT"]
            and scoped[0] | {"dispatch":"IN_FLIGHT","dispatch_at":entry["dispatch_at"]} == scoped[1]
            and all(entry[k]==v for k,v in scoped[1].items() if k!="state"))
    return book, seal(scoped)


def absent(client, stop):
    from .brokers.binance_s2_execution import ALGO
    try:
        client._request("GET", ALGO, {"clientAlgoId":stop["client_id"]})
    except NativeReadError as error:
        if error.reason=="ALGO_ABSENT":
            return
        raise
    raise ValueError("S2_R07_PARENT_PRESENT")


def signed(value):
    require(type(value) is str and value.isascii() and value.strip()==value)
    amount = Decimal(value)
    require(amount.is_finite())
    return amount


def verify_cash(events, trades, symbol):
    """No transfer or synthetic earnings. Only postings correlated to the fills."""
    require(len({(r["incomeType"],r["tranId"]) for r in events})==len(events))
    for item in events:
        require(item["symbol"]==symbol and item["asset"]=="USDT"
                and item["incomeType"] in {"FUNDING_FEE","COMMISSION","REALIZED_PNL"})
        signed(item["income"])
    for kind, attr, sign in (("COMMISSION","commission",-1), ("REALIZED_PNL","realizedPnl",1)):
        linked = [x for x in events if x["incomeType"]==kind]
        for item in linked:
            fill, = [f for f in trades if str(f["id"])==str(item["tradeId"])]
            require(signed(item["income"])==sign*signed(fill[attr]))
        for trade in trades:
            related = [x for x in linked if str(x["tradeId"])==str(trade["id"])]
            require(len(related)<=1 and sum((signed(x["income"]) for x in related),Decimal(0))
                    ==sign*signed(trade[attr]))


def attestation(client, book, owner, legs):
    return _cut(client, book, owner, legs, PAIR, FILLS)


def _cut(client, book, owner, legs, claims, fills, *, conditional=False):
    from .brokers.binance_s2_execution import ORDER
    entry, stop = legs
    symbol = entry["intent"]["asset"]+"USDT"
    start=client.clock()
    def server():
        ms=client._request("GET", TIME, {})["serverTime"]
        require(type(ms) is int and abs(client.clock()-ms)<=1000 and ms>0)
        return ms

    def clear():
        state = client._request("GET", ACCOUNT, {})
        require(client._request("GET", "/fapi/v1/multiAssetsMargin", {}).get("multiAssetsMargin", None) is False
                and state.get("canTrade", True) is True and state.get("multiAssetsMargin", False) is False
                and type(state["positions"]) is list and len(state["positions"])<1000
                and all(number(p["positionAmt"])==0 for p in state["positions"])
                and all(number(state[k])==0 for k in ("totalOpenOrderInitialMargin",
                        "totalPositionInitialMargin","totalInitialMargin")))
        require(not _page(client, REGULAR, {}) and not _page(client, CONDITIONAL, {}))
        require(not _page(client,"/fapi/v3/positionRisk",dict(symbol=symbol)))

    begin=server()
    require(client.config.account_id==owner[1] and 60*MINUTE < begin-stop["claimed_at"]
            and begin-entry["claimed_at"]<47*60*MINUTE)
    clear()
    absent(client, stop)
    require(exposure(client, book, owner, stop)=="EXTERNAL_FLAT")
    args=dict(symbol=symbol,startTime=entry["claimed_at"]-60*MINUTE,endTime=server(),limit=1000)
    orders=sorted(_page(client,HISTORY,args),key=lambda x:x["orderId"])
    trades=sorted(_page(client,TRADES,args),key=lambda x:x["id"])
    cash=sorted(_page(client,INCOME,args),key=lambda x:(x["incomeType"],x["tranId"]))
    parents=_page(client, ALGOS, args)
    require(seal([orders,trades,cash])==fills)
    if conditional:
        from .s2_external_exit import verify_terminal
        verify_terminal(parents, orders, trades, symbol, stop, args["endTime"])
    else:
        require(not parents)
    verify_cash(cash, trades, symbol)
    for order in orders:
        direct=client._request("GET",ORDER,dict(symbol=symbol,orderId=order["orderId"]))
        require(all(direct[k]==order[k] for k in ("orderId","clientOrderId","side","status",
                "symbol","positionSide","type","origQty","executedQty","reduceOnly")))
    # Discover any child even if it carried a different client id.
    recent = _page(client, ALGOS, dict(symbol=symbol,limit=100))
    require(len(recent)<100 and seal(sorted(recent,key=lambda x:x["algoId"]))
            ==seal(sorted(parents,key=lambda x:x["algoId"])))
    absent(client, stop)
    clear()
    end=server()
    require(begin<end and 0<=client.clock()-start<=30_000 and 0<=client.clock()-end<=2000)
    return dict(from_ms=begin, through_ms=end, fills=fills, claims=claims, disposition="EXTERNAL_FLAT",
                original_dispatch="UNKNOWN", exchange_outcome="UNKNOWN", open_effects=0)


def _commit(client, factory, owner, legs, baseline, first, last, authorized, *, external=False):
    reservation, receipt, mandate = RELEASED, FILLS, AUTHORIZATION
    validate, snapshot, claims = validate_pair, archive, PAIR
    if external:
        from . import s2_external_exit as ext
        reservation, receipt, mandate = ext.RETIRED, ext.SETTLEMENT, ext.MANDATE
        validate, snapshot, claims = ext.confirm, ext.original, ext.CLAIMS
    """Add one pair in the original transaction. The second claim stays spent."""
    entry, stop = legs
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        book=ledger(db,owner)
        if all(book[r["key"]]["state"]==reservation for r in legs):
            validate(book,owner)
            return
        require(snapshot(db,owner,legs)==baseline and first["through_ms"]+MINUTE<=last["from_ms"]
                and last["through_ms"]-first["through_ms"]<=10*MINUTE
                and first["from_ms"]<first["through_ms"] and last["from_ms"]<last["through_ms"]
                and first | {"from_ms":last["from_ms"],"through_ms":last["through_ms"]} == last
                and last["claims"]==claims and last["fills"]==receipt and last["open_effects"]==0
                and last["disposition"]=="EXTERNAL_FLAT" and last["original_dispatch"]=="UNKNOWN"
                and last["exchange_outcome"]=="UNKNOWN" and authorized() is True)
        stamp=client.clock()
        require(0<=stamp-last["through_ms"]<=5000)
        proof=dict(auth=mandate,history=baseline[1],scope="LOCAL_RESERVATION_ONLY",
                   evidence=[first,last], recorded_at=stamp)
        for r in legs:
            db.add(AuditLog(event_type=EVENT,payload=canonical(r | dict(state=reservation,review=proof,
                proof_digest=fingerprint([r,reservation,proof])))))
        db.commit()


def validate_pair(book, owner):
    return _validate(book, owner, RELEASED, PAIR, FILLS, AUTHORIZATION)


def _validate(book, owner, state_tag, claims, fills, mandate):
    rows=[r for r in book.values() if r["state"]==state_tag]
    root,stop=sorted(rows,key=lambda r:r["action"])
    require(root["action"]=="ENTRY" and stop["action"]=="STOP" and root["review"]==stop["review"])
    original=[]
    for row,state in ((root,"ACCEPTED"),(stop,"CLAIMED")):
        prior={k:v for k,v in row.items() if k not in ("proof_digest","review")} | dict(state=state)
        require(row["owner"]==owner and row["proof_digest"]==fingerprint([prior,state_tag,row["review"]]))
        original.append(prior)
    require(seal(original)==claims and stop["review"]["auth"]==mandate)
    require(all(set(r["review"])=={"auth","history","scope","evidence","recorded_at"} for r in rows))
    review=stop["review"]
    a,b=review["evidence"]
    require(review["scope"]=="LOCAL_RESERVATION_ONLY"
            and a["from_ms"] < a["through_ms"] <= b["from_ms"] - MINUTE
            and b["from_ms"] < b["through_ms"] <= a["through_ms"] + 10*MINUTE
            and 0<=review["recorded_at"]-b["through_ms"]<=5000
            and a | {"from_ms":b["from_ms"],"through_ms":b["through_ms"]} == b
            and b["claims"]==claims and b["fills"]==fills and b["open_effects"]==0
            and b["disposition"]=="EXTERNAL_FLAT"
            and b["original_dispatch"]==b["exchange_outcome"]=="UNKNOWN")
    require(a["from_ms"] > stop["claimed_at"]+MINUTE*60
            and b["through_ms"]-root["claimed_at"] < 47*60*MINUTE
            and len(review["history"]) == 64)
    return stop


def watcher():
    """One existing scheduler. Two fresh cuts after restart; no free-standing writer."""
    historic = _watch_case()
    followup = _watch_case(external=True)

    def check(client, factory, owner, book, authorized):
        if not historic(client,factory,owner,book,authorized):
            return False
        return followup(client,factory,owner,book,authorized)
    return check


def _watch_case(*, external=False):
    if external:
        from . import s2_external_exit as ext
        marker, scoped, verify, snapshot = ext.RETIRED, ext.match, ext.confirm, ext.original
    else:
        marker, scoped, verify, snapshot = RELEASED, pair, validate_pair, archive
    first = None
    due=0
    verified=False
    last_verified=0
    def check(client, factory, owner, book, authorized):
        """Admission pause affects new risk only; service of existing exposure keeps priority."""
        nonlocal first,due,verified,last_verified
        if any(r["state"]==CONFLICT for r in book.values()):
            return False
        done=[r for r in book.values() if r["state"]==marker]
        if done:
            try:
                verify(book, owner)
            except (TypeError, ValueError, LookupError):
                return False
        legs=scoped(book)
        if legs is None and not done:
            stable = first is None
            first = None
            return stable
        now = client.clock()
        if type(now) is not int or now<last_verified:
            return False
        if now < due:
            return bool(done and verified and 0 <= now-last_verified < 5*MINUTE)
        due=now+MINUTE
        verified=False
        try:
            if done:  # Monitor independently, including after a process restart.
                item=verify(book,owner)
                require(now >= item["review"]["recorded_at"])
                require(client.config.account_id==owner[1])
                try:
                    absent(client,item)
                    # A late parent may already have produced a child. Look
                    # for that exact reference as well as active siblings.
                    asset = item["intent"]["asset"]+"USDT"
                    recent = _page(client, ALGOS, dict(symbol=asset,limit=100))
                    if len(recent)>=100 or not all(isinstance(x.get("clientAlgoId"),str) for x in recent):
                        raise NativeReadError("EVIDENCE_INCOMPLETE")
                    if any(r["clientAlgoId"]==item["client_id"] for r in recent):
                        raise ValueError("S2_R07_PARENT_PRESENT")
                except ValueError as exc:
                    if exc.args != ("S2_R07_PARENT_PRESENT",):
                        raise
                    with factory() as db:
                        db.execute(text("BEGIN IMMEDIATE"))
                        require(ledger(db,owner).get(item["key"])==item)
                        from .s2_entry_recovery import append
                        append(db,item | dict(state=CONFLICT, conflict_at=client.clock()))
                    raise
                verified=True
                last_verified=client.clock()
                due=last_verified+5*MINUTE
                return True
            entry, stop=legs
            with factory() as db:
                before=snapshot(db,owner,legs)
            require(authorized(entry) is True)
            if first and now-first[1]["through_ms"] < MINUTE:
                return False
            if external:
                current=_cut(client,before[0],owner,legs,ext.CLAIMS,ext.SETTLEMENT,conditional=True)
            else:
                current=attestation(client,before[0],owner,legs)
            if first and current["from_ms"]-first[1]["through_ms"]<MINUTE:
                return False
            if first and first[0]==before and current["through_ms"]-first[1]["through_ms"]<=10*MINUTE:
                _commit(client,factory,owner,legs,before,first[1],current,lambda:authorized(entry),external=external)
                first=None
            else:
                first=before,current
                due=current["through_ms"]+MINUTE
            return False
        except (OSError, ValueError, LookupError, ArithmeticError, TypeError, AttributeError, RuntimeError) as err:
            first = None
            due=client.clock()+max(MINUTE,getattr(err,"cooldown",0))
            return False
    return check
