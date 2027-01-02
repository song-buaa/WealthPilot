"""Native USD-M history for a new shared ENTRY only. No commands or balance entitlement."""
from decimal import Decimal

from .s2_astar import METHOD, POOL
from .s2_entry_recovery import ALGOS, HISTORY, TIME, TRADES, MINUTE, _page, require
from .s2_native_protection import ACCOUNT, REGULAR, CONDITIONAL
from .s2_owner_inputs import FUNDING_WINDOW_MS
from .s2_protection_case import INCOME, seal, verify_cash
from .s2_realized_bridge import _income_windows
from .s2_shared_entry import FIELD
from .spot_sizing import fingerprint, number


def _flat(client):
    account = client._request("GET", ACCOUNT, {})
    require(account["canTrade"] is True and account["multiAssetsMargin"] is False
            and client._request("GET", "/fapi/v1/multiAssetsMargin", {})["multiAssetsMargin"] is False
            and type(account["positions"]) is list and len(account["positions"]) < 1000
            and all(not number(p["positionAmt"]) and not number(p["isolatedWallet"])
                    for p in account["positions"])
            and not any(number(account[k]) for k in ("totalOpenOrderInitialMargin","totalPositionInitialMargin",
                                                     "totalInitialMargin","totalMaintMargin"))
            and not _page(client, REGULAR,{}) and not _page(client,CONDITIONAL,{}))
    usd, = [a for a in account["assets"] if a["asset"]=="USDT"]
    require(not any(number(a["walletBalance"]) for a in account["assets"] if a["asset"]!="USDT")
            and number(usd["walletBalance"])==number(usd["availableBalance"])==number(account["totalWalletBalance"])
            ==number(account["availableBalance"]))
    return {k:usd[k] for k in ("walletBalance","availableBalance")} | {
        k:account[k] for k in ("totalWalletBalance","totalInitialMargin")}


def _audit(owner, parent, start, end, client):
    from .brokers.binance_s2_execution import ORDER, ALGO
    from .s2_entry_recovery import MODE

    leg = parent["intent"]
    symbol = leg["asset"]+"USDT"
    key = fingerprint([owner,METHOD,leg["sample_id"],"ENTRY",0])
    require(type(owner) is list and len(owner) == 2 and type(owner[0]) is int and owner[0]>0
            and type(owner[1]) is str and owner[1] and owner == parent["owner"] == leg["owner"]
            and type(parent["owner"][0]) is type(leg["owner"][0]) is int
            and type(start) is type(end) is type(parent["claimed_at"]) is int
            and 0 < start < parent["claimed_at"] < end and end-start < 7*24*60*MINUTE
            and type(leg["sequence"]) is int and parent["action"]=="ENTRY" and parent["state"] in ("ACCEPTED","RECONCILED")
            and leg["asset"] in POOL and leg["method"]==METHOD and leg["sequence"]==0
            and parent["key"]==key and parent["client_id"]=="s2-"+key[:29]
            and all(isinstance(x,str) and len(x)==64 and not set(x)-set("0123456789abcdef")
                    for x in (parent["proof"],leg[FIELD]["pin"])) and parent["native_ref"]
            and client.config.account_id==owner[1] and client.config.https_connect_port)

    def server():
        ms=client._request("GET",TIME,{})["serverTime"]
        require(type(ms) is int and 0 <= client.clock()-ms <= 1500
                and end <= ms < end+FUNDING_WINDOW_MS)
        return ms

    server()
    require(client._request("GET",MODE,{})["dualSidePosition"] is True)
    balance=_flat(client)
    query=dict(symbol=symbol,startTime=start,endTime=end-1,limit=1000)
    orders=sorted(_page(client,HISTORY,query),key=lambda r:r["orderId"])
    trades=sorted(_page(client,TRADES,query),key=lambda r:r["id"])
    parents=sorted(_page(client,ALGOS,query),key=lambda r:r["algoId"])
    events, pages=[], []
    for lo,hi in _income_windows(start,end-1):
        rows=_page(client,INCOME,dict(startTime=lo,endTime=hi,limit=1000))
        require(all(type(r["time"]) is int and lo <= r["time"] <= hi for r in rows))
        rows.sort(key=lambda x:(x["incomeType"],x["tranId"]))
        pages.append((lo,hi,seal(rows)))
        events.extend(rows)
    require(orders and trades and len(parents)==2
            and len({o["orderId"] for o in orders})==len({o["clientOrderId"] for o in orders})==len(orders)
            and len({p["algoId"] for p in parents})==len({p["clientAlgoId"] for p in parents})==2
            and {p["orderType"] for p in parents}=={"STOP_MARKET","TAKE_PROFIT_MARKET"}
            and len({t["id"]for t in trades})==len(trades)
            and len({(r["incomeType"],r["tranId"])for r in events})==len(events))
    opening, = [o for o in orders if o["side"]=="SELL"]
    require(opening["clientOrderId"]==parent["client_id"] and str(opening["orderId"])==parent["native_ref"]
            and opening["type"]=="LIMIT" and opening["timeInForce"]=="GTC"
            and number(opening["price"],positive=True)==number(leg["entry"],positive=True)
            and number(opening["origQty"],positive=True)==number(leg["qty"],positive=True))
    filled = number(opening["executedQty"], positive=True)
    require(filled <= number(opening["origQty"]) and all(r["symbol"]==symbol and r["positionSide"]=="SHORT"
            and r["side"] in {"BUY","SELL"} and parent["claimed_at"] <= r["time"] < end
            for r in orders+trades))
    for condition in parents:
        require(condition["symbol"]==symbol and condition["positionSide"]=="SHORT" and condition["side"]=="BUY"
                and condition["algoStatus"] in {"CANCELED","FINISHED","EXPIRED"}
                and parent["claimed_at"] <= condition["createTime"] <= condition["updateTime"] < end)
        direct=client._request("GET",ALGO,dict(algoId=condition["algoId"]))
        require(all(direct.get(k)==condition.get(k) for k in ("algoId","clientAlgoId","symbol","side","positionSide",
                "algoStatus","orderType","triggerPrice","quantity","actualOrderId","updateTime")))
    for order in orders:
        orig=number(order["origQty"],positive=True)
        qty=number(order["executedQty"])
        require(qty<=orig and (order["status"]=="FILLED")== (qty==orig)
                and order["status"] in {"FILLED","CANCELED","EXPIRED","EXPIRED_IN_MATCH"}
                and type(order["orderId"]) is int and order["orderId"]>0
                and order["time"] <= order["updateTime"] < end)
        direct=client._request("GET",ORDER,dict(symbol=symbol,orderId=order["orderId"]))
        require(all(direct[k]==order[k] for k in ("orderId","clientOrderId","symbol","side","status","type",
                                                  "positionSide","origQty","executedQty","updateTime")))
        legs=[t for t in trades if t["orderId"]==order["orderId"]]
        require(all(t["side"] == order["side"] and t["commissionAsset"]=="USDT"
                    and order["time"] <= t["time"] <= order["updateTime"] for t in legs)
                and sum((number(t["qty"],positive=True) for t in legs),Decimal(0))==number(order["executedQty"]))
    require(all(t["orderId"] in {o["orderId"] for o in orders} for t in trades)
            and sum((number(t["qty"]) for t in trades if t["side"]=="BUY"),Decimal(0))==filled
            and max(t["time"]for t in trades if t["side"]=="SELL")<=min(t["time"]for t in trades if t["side"]=="BUY"))
    operational = [e for e in events if e["incomeType"] != "TRANSFER"]
    require(all(e["time"] >= parent["claimed_at"] for e in operational))
    verify_cash(operational,trades,symbol)
    # Preserve ALL postings. Only the original ledger may identify transfer legs.
    require(_flat(client)==balance)
    observed=server()
    return dict(owner=owner.copy(),start=start,end=end,entry_key=key,symbol=symbol,observed_at=observed,
                orders=orders,trades=trades,events=events,parents=parents,account=balance,income_pages=pages)


def read_close(owner, parent, *, start, end, clock):
    """Read a bounded native cut without canceling, closing, claiming, or moving cash."""
    from .brokers.binance_s2_execution import S2NativeExecution
    from .brokers.binance_spot_execution import quant_configuration
    try:
        config=quant_configuration()
        receipt=_audit(owner,parent,start,end,S2NativeExecution(config,clock))
        require(config==quant_configuration() and 0 <= clock()-end <= FUNDING_WINDOW_MS)
        return receipt
    except (LookupError, TypeError, AttributeError, OSError, ArithmeticError, RuntimeError, ValueError):
        raise ValueError("S2_SHARED_CLOSE_UNVERIFIED") from None
