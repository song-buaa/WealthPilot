"""Read-only exposure evidence for a lost protection receipt. Never retires a claim."""
from decimal import Decimal

from .s2_astar import METHOD, MANUAL_PREFUND, POOL
from .s2_entry_recovery import HISTORY, TRADES, ALGOS, MINUTE, MODE, _page, require
from .s2_execution import FINAL
from .s2_native_protection import ACCOUNT, REGULAR, CONDITIONAL
from .spot_sizing import fingerprint, number


def _bound(row, owner, operation):
    intent = row["intent"]
    key = fingerprint([owner, METHOD, intent["sample_id"], operation, intent["sequence"]])
    require(row["owner"] == intent["owner"] == owner and intent["method"] == METHOD
            and intent.get("funding_mode") == MANUAL_PREFUND and intent["asset"] in POOL
            and row["action"] == operation and row["key"] == key and row["client_id"] == "s2-"+key[:29])


def check_parent(row, parent):
    """A matching id by itself cannot establish protective scope."""
    from .s2_runtime import command
    expected = command(row)[2]
    require(row["action"] in {"STOP","TAKE"}
            and all(parent.get(k) == expected[k] for k in (
                "clientAlgoId","symbol","positionSide","side","algoType","workingType"))
            and parent.get("orderType") == expected["type"]
            and number(parent["triggerPrice"],positive=True) == number(expected["triggerPrice"],positive=True)
            and number(parent["quantity"],positive=True) == number(expected["quantity"],positive=True)
            and parent.get("closePosition") is False and parent.get("priceProtect") is False
            and parent.get("algoStatus") in {"NEW","TRIGGERING","TRIGGERED","FINISHED","CANCELED","EXPIRED","REJECTED"})


def _external_pair(rows, symbol, size, stop, *, closed_order=None, through=None):
    """Display evidence only. Never adopt, amend, cancel or release a claim."""
    intent = stop["intent"]
    require(len(rows) == 2 and size == number(intent["quantity"], positive=True)
            and len({p["algoId"] for p in rows}) == len({p["clientAlgoId"] for p in rows}) == 2)
    winner = None
    for kind, target in (("STOP_MARKET", "stop"), ("TAKE_PROFIT_MARKET", "take")):
        matches = [p for p in rows if p["orderType"] == kind]
        require(len(matches)==1)
        leg = matches[0]
        require(leg["symbol"] == symbol and leg["positionSide"] == "SHORT" and leg["side"] == "BUY"
                and leg["algoType"] == "CONDITIONAL"
                and type(leg["algoId"]) is int and leg["algoId"] > 0
                and type(leg["clientAlgoId"]) is str and leg["clientAlgoId"]
                and not leg["clientAlgoId"].startswith("s2-")
                and leg["workingType"] == "CONTRACT_PRICE" and type(leg["priceProtect"]) is bool
                and leg["reduceOnly"] is True and leg["closePosition"] is False
                and type(leg["createTime"]) is int and leg["createTime"] >= stop["claimed_at"]
                and number(leg["triggerPrice"], positive=True) == number(intent[target], positive=True)
                and number(leg["quantity"], positive=True) == size)
        if closed_order is None:
            require(leg["algoStatus"] == "NEW" and leg["actualOrderId"] in (None, "")
                    and number(leg["actualQty"]) == 0 and leg["triggerTime"] == 0)
            continue
        # The external conditional parent is historical. Only its own child
        # may explain the entire closing order, with the sibling already dead.
        require(type(leg["updateTime"]) is int and type(leg["triggerTime"]) is int
                and leg["createTime"] <= leg["updateTime"] <= through)
        if leg["algoStatus"] == "EXPIRED":
            require(leg["actualOrderId"] in (None, "") and leg["triggerTime"] == 0
                    and (leg.get("actualQty") is None or number(leg["actualQty"]) == 0)
                    and leg["updateTime"] >= closed_order["time"])
        else:
            require(winner is None and leg["algoStatus"] == "FINISHED" and leg["actualType"] == "MARKET"
                    and leg["actualOrderId"] == str(closed_order["orderId"])
                    and number(leg["actualQty"], positive=True) == size
                    and leg["createTime"] <= leg["triggerTime"] <= closed_order["time"] <= leg["updateTime"])
            winner = leg
    if closed_order is not None:
        require(winner is not None and all(r["createTime"] <= winner["triggerTime"] for r in rows))


def exposure(client, book, owner, stop):
    """Supplementary observation only. Two-sided fills cannot prove non-dispatch."""
    _bound(stop, owner, "STOP")
    require(stop["state"] == "CLAIMED" and book[stop["key"]] == stop and "native_ref" not in stop)
    root, = [r for r in book.values() if r["action"]=="ENTRY" and r["state"] not in FINAL
             and r["intent"]["sample_id"]==stop["intent"]["sample_id"]]
    _bound(root, owner, "ENTRY")
    require(root["state"]=="ACCEPTED" and stop["intent"]["asset"]==root["intent"]["asset"]
            and all(root["intent"][k]==stop["intent"][k] for k in (
                "sample_id","signal_hash","authority","entry","stop","take","qty")))
    symbol = root["intent"]["asset"]+"USDT"
    require(owner[1]==client.config.account_id and stop["intent"]["stop"]==root["intent"]["stop"]
            and number(stop["intent"]["quantity"],positive=True)<=number(root["intent"]["qty"],positive=True))
    start = client.clock()
    require(0 <= start-root["claimed_at"] < 6*24*60*MINUTE)
    def cut():
        require(client._request("GET", MODE, {}).get("dualSidePosition") is True)
        account = client._request("GET", ACCOUNT, {})
        require(type(account.get("positions")) is list and account.get("multiAssetsMargin") in (None,False)
                and len(account["positions"])<1000)
        risks=_page(client,"/fapi/v3/positionRisk",dict(symbol=symbol))
        def amount(rows):
            scoped = [p for p in rows if p["symbol"]==symbol]
            require(len({p["positionSide"] for p in scoped})==len(scoped)
                    and all(p["positionSide"] in ("SHORT","LONG") for p in scoped))
            levels=[(p["positionSide"],Decimal(p["positionAmt"])) for p in scoped]
            require(all(x.is_finite() and (x==0 or (k=="SHORT" and x<0)) for k,x in levels))
            return -sum((v for k,v in levels),Decimal(0))
        quantity = amount(account["positions"])
        require(amount(risks)==quantity and all(p["symbol"]==symbol for p in risks))
        require(_page(client, REGULAR, dict(symbol=symbol)) == [])
        parents = _page(client, CONDITIONAL, dict(symbol=symbol))
        if parents:
            _external_pair(parents, symbol, quantity, stop)
            return "EXTERNAL_PAIR"
        return quantity

    pos = cut()
    require(0 <= client.clock()-start <= 10_000)
    if pos == "EXTERNAL_PAIR":
        return pos
    if pos:
        return "EXPOSED"
    params = dict(symbol=symbol,startTime=root["claimed_at"]-10_000,endTime=client.clock(),limit=1000)
    parents = _page(client, ALGOS, params)
    history = _page(client,HISTORY,params)
    trades = _page(client,TRADES,params)
    # Only an exact SHORT round trip through a separately attributed market close.
    require(len(history)==2 and len(trades)>1 and len({t["orderId"] for t in trades})==2)
    entry, = [o for o in history if o["side"]=="SELL"]
    close, = [o for o in history if o["side"]=="BUY"]
    require(str(entry["orderId"])==root["native_ref"] and entry["clientOrderId"]==root["client_id"]
            and entry["type"]=="LIMIT" and number(entry["price"])==number(root["intent"]["entry"])
            and close["type"]=="MARKET" and close["reduceOnly"] is True
            and not close["clientOrderId"].startswith("s2-")
            and close["orderId"] != entry["orderId"])
    seen=set()
    for order in (entry,close):
        fills=[f for f in trades if f["orderId"]==order["orderId"]]
        qty=number(root["intent"]["qty"],positive=True)
        require(fills and order["status"]=="FILLED" and order["symbol"]==symbol
                and order["positionSide"]=="SHORT" and number(order["executedQty"])==qty
                and number(order["origQty"])==qty and type(order["orderId"]) is int and order["orderId"]>0)
        total = Decimal(0)
        for f in fills:
            require(f["side"]==order["side"] and f["symbol"]==symbol and f["positionSide"]=="SHORT"
                    and f["commissionAsset"]=="USDT" and type(f["id"]) is int and f["id"] not in seen
                    and type(f["time"]) is int and root["claimed_at"]<=f["time"]<=params["endTime"])
            seen.add(f["id"])
            total+=number(f["qty"],positive=True)
        require(total==qty)
    require(len(seen)==len(trades) and max(x["time"] for x in trades if x["side"]=="SELL")
            < min(x["time"] for x in trades if x["side"]=="BUY"))
    if parents:
        require(len(parents)==2 and type(close.get("time")) is int
                and all(type(r.get("createTime")) is int for r in parents)
                and max(t["time"] for t in trades if t["side"]=="SELL")
                <= min(r["createTime"] for r in parents) <= close["time"]
                <= min(t["time"] for t in trades if t["side"]=="BUY"))
        _external_pair(parents, symbol, qty, stop, closed_order=close, through=params["endTime"])
    require(cut()==0 and 0<=client.clock()-start<=10_000)
    # Project the two already matched fills only after the second zero-risk cut.
    # No extra requests. No promotion to a native stop execution.
    from .s2_owner_notice import capture
    for ticket,kind in ((entry,"ENTRY"),(close,"EXTERNAL")):
        capture(root["intent"]["asset"],kind,ticket,[t for t in trades if t["orderId"]==ticket["orderId"]])
    return "EXTERNAL_FLAT"
