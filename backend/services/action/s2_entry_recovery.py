"""Single-use entry reconciliation. Only authenticated reads; no release by age or operator flag."""
import json
from sqlalchemy import text

from .s2_astar import METHOD, MANUAL_PREFUND, POOL
from .s2_execution import EVENT, FINAL, ledger
from .models import AuditLog
from .s2_native_protection import ACCOUNT, REGULAR, CONDITIONAL
from .spot_sizing import canonical, fingerprint, number

MINUTE = 60_000
HISTORY = "/fapi/v1/allOrders"
TRADES = "/fapi/v1/userTrades"
ALGOS = "/fapi/v1/allAlgoOrders"
MODE = "/fapi/v1/positionSide/dual"
TIME = "/fapi/v1/time"
CHECK = "s2_astar_query"
ERRORS = {-2013: "NOT_FOUND", -1021: "CLOCK", -1003: "THROTTLED", -2015: "PERMISSION",
          -2014: "PERMISSION", -1022: "AUTH", -1007: "TIMEOUT", -1006: "TRANSPORT"}
# Only immediate, definite, documented validation errors. No -2013, -503 or duplicate-id.
REFUSED = {-1021, -1022, -1100, -1102, -1111, -1116, -1121, -2015, -4061, -4164}


QUERY_CODES = frozenset(ERRORS.values()) | {"ALGO_ABSENT", "BAD_RESPONSE", "DISPATCH_UNKNOWN",
                                           "EVIDENCE_INCOMPLETE", "LOOKUP_FAILED"}


class NativeReadError(ConnectionError):
    def __init__(self, reason, *, cooldown=0):
        self.cooldown = cooldown
        self.reason = reason
        super().__init__("S2_NATIVE_RESULT_UNKNOWN")


def require(ok):
    if not ok:
        raise ValueError("S2_INCOMPLETE_ENTRY_EVIDENCE")


def validate(row, owner):
    leg = row["intent"]
    key = fingerprint([owner, METHOD, leg["sample_id"], "ENTRY", 0])
    start = row["claimed_at"]
    require(row["owner"] == owner == leg["owner"] and type(owner[0]) is int and bool(owner[1])
            and leg["method"] == METHOD and leg.get("funding_mode") == MANUAL_PREFUND
            and row["action"] == "ENTRY" and leg["asset"] in POOL and type(leg["sequence"]) is int and leg["sequence"] == 0
            and row["key"] == key and row["client_id"] == "s2-"+key[:29]
            and row["state"] == "CLAIMED" and "native_ref" not in row
            and type(start) is int and leg["ready"] <= start < min(leg["ready"]+MINUTE, leg["expiry"])
            and number(leg["quantity"], positive=True) == number(leg["qty"], positive=True)
            and not number(leg["remaining_short"]))
    require(leg["ready"] % 3_600_000 == 180_000 and leg["expiry"] == leg["ready"] - 180_000 + 86_400_000)
    return leg["asset"]+"USDT"


def append(session, row):
    session.add(AuditLog(event_type=EVENT, payload=canonical(row)))
    session.commit()


def finish(factory, owner, row, reason, evidence):
    """CAS under the same writer mutex. The original sample stays spent forever."""
    validate(row, owner)
    require(reason in {"EXPIRED_UNSENT","NATIVE_REJECTION","ZERO_FILL"})
    if reason == "EXPIRED_UNSENT":
        require(row.get("dispatch") == "RESERVED" and evidence.get("cause") in {
            "NEVER_DISPATCHED", "LOCAL_VETO", "WINDOW_CLOSED"})
    elif reason == "NATIVE_REJECTION":
        require(row.get("dispatch") == "IN_FLIGHT"
                and evidence.get("reason") in {"VALIDATION_" + str(-n) for n in REFUSED})
    else:
        require(reason == "ZERO_FILL" and evidence["original"] == fingerprint(row)
                and evidence["terminal"] in {"EXPIRED","REJECTED","CANCELED"}
                and evidence["order_id"] and evidence["executed"] == "0"
                and evidence["native_history"] and evidence["account_digest"])
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        current = ledger(db, owner)
        again = current[row["key"]]
        if again["state"] == reason and again["client_id"] == row["client_id"]:
            require(again.get("disposition") == evidence)
            return
        if reason == "ZERO_FILL":
            require(not any(x.get("native_ref") == evidence["order_id"]
                            and x["intent"]["asset"] == row["intent"]["asset"] for x in current.values()))
        require(again == row and not any(x["state"] not in FINAL and x["key"] != row["key"]
                                        and x["intent"]["sample_id"] == row["intent"]["sample_id"]
                                        for x in current.values()))
        append(db, row | dict(state=reason, proof=fingerprint([row, reason, evidence]),
                              disposition=evidence))


def _phase(factory, owner, row, stamp):
    """Only the original caller may cross this fence, never a recovery worker."""
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        current = ledger(db, owner)
        require(current.get(row["key"]) == row and row.get("dispatch") == "RESERVED")
        append(db, row | dict(dispatch="IN_FLIGHT", dispatch_at=stamp))


def dispatch(factory, owner, row, clock, authorize, dispatch_time):
    # The second permission check can change after the claim commits.
    try:
        permitted = authorize() is True
    except (OSError, TypeError, ValueError, ArithmeticError, LookupError, RuntimeError):
        # Transport has not been invoked. A later retry can only GET.
        permitted = False
    if not permitted:
        finish(factory, owner, row, "EXPIRED_UNSENT", {"cause":"LOCAL_VETO", "at":clock()})
        return False
    at = clock()
    leg = row["intent"]
    if not leg["ready"] <= at < min(leg["expiry"], leg["ready"]+MINUTE):
        finish(factory, owner, row, "EXPIRED_UNSENT", {"cause":"WINDOW_CLOSED", "at":at})
        return False
    dispatch_time.append(at)
    _phase(factory, owner, row, at)
    return True


def _page(client, path, params):
    items = client._request("GET", path, params, result_type=list)
    require(type(items) is list and len(items) < 1000 and all(type(x) is dict for x in items))
    return items


def negative_cut(client, owner, row):
    """A scoped missing-order receipt is necessary but never sufficient.

    Check a *complete* history in the archive retention window, not only a
    last-N-orders page. No new exposure on ambiguous or contradictory facts.
    """
    from .brokers.binance_s2_execution import ORDER
    symbol = validate(row, owner)
    require(client.config.account_id == owner[1])
    begin = client.clock()
    start = row["claimed_at"]
    # The 2s signed request + bounded placement window must be over. Stay well
    # inside the 3-day no-fill retention. First dispatch may have been in flight.
    require(start + 2*MINUTE <= begin < start + 48*60*MINUTE)
    receipts = []

    def stamp():
        server = client._request("GET", TIME, {}).get("serverTime")
        require(type(server) is int and abs(server-client.clock()) <= 1000)
        return server

    end = stamp()
    require(start + 2*MINUTE <= end < start + 48*60*MINUTE)
    ref = dict(symbol=symbol, origClientOrderId=row["client_id"])
    def missing():
        try:
            client._request("GET", ORDER, ref)
        except NativeReadError as err:
            if err.reason != "NOT_FOUND":
                raise
            return
        raise ValueError("S2_LATE_ORDER_RECEIPT")

    missing()
    # Exact-client lookup plus independent owner-scoped histories. A LIMIT
    # request cannot be active outside this interval without an open order.
    for path in (HISTORY, TRADES, ALGOS):
        args = dict(symbol=symbol, startTime=start-60*MINUTE, endTime=end-1, limit=1000)
        page = _page(client, path, args)
        require(page == [])
        receipts.append([path, args, fingerprint(page)])
    for route in (REGULAR, CONDITIONAL):
        require(not _page(client, route, {}))
    require(client._request("GET", MODE, {}).get("dualSidePosition") is True)
    # /v3/account provides exposure and margins, not API permission or asset-mode approval.
    # Never promote a cut to entry eligibility. Those gates stay with preflight.
    account = client._request("GET", ACCOUNT, {})
    require(type(account.get("positions")) is list and ("canTrade" not in account or account["canTrade"] is True)
            and ("multiAssetsMargin" not in account or account["multiAssetsMargin"] is False)
            and all(number(z["positionAmt"]) == 0 for z in account["positions"])
            and all(number(account[k]) == 0 for k in (
                "totalOpenOrderInitialMargin","totalPositionInitialMargin","totalInitialMargin")))
    missing()
    observed = stamp()
    require(0 <= observed-end <= 20_000 and 0 <= client.clock()-begin <= 20_000)
    return dict(schema=1, account_scope=fingerprint(owner), original=fingerprint(row),
                from_ms=start-60*MINUTE, through_ms=end-1, observed=observed,
                contract=symbol, history=fingerprint(receipts), account_digest=fingerprint(account),
                lookup="NOT_FOUND_TWICE", scope="UM_FLAT", dispatch_outcome="UNKNOWN")


def zero_fill(client, owner, row, order):
    return _flat_cut(client, owner, row, order, accepted_cancel=None)


def _flat_cut(client, owner, row, order, *, accepted_cancel):
    symbol = validate(row, owner)
    leg = row["intent"]
    start = row["claimed_at"]
    now = client.clock()
    ident = order["orderId"]
    require(client.config.account_id == owner[1] and type(ident) is int and ident > 0
            and order["clientOrderId"] == row["client_id"] and order["symbol"] == symbol
            and order["side"] == "SELL" and order["positionSide"] == "SHORT"
            and order["type"] == "LIMIT" and order["timeInForce"] == "GTC"
            and order["status"] in {"EXPIRED", "CANCELED", "REJECTED"}
            and type(order["time"]) is int and type(order["updateTime"]) is int
            and start-1000 <= order["time"] <= order["updateTime"] <= now+1000
            and number(order["origQty"], positive=True) == number(leg["quantity"], positive=True)
            and number(order["price"], positive=True) == number(leg["entry"], positive=True)
            and number(order["executedQty"]) == 0 and number(order["cumQuote"]) == 0)
    args = dict(symbol=symbol, startTime=start-MINUTE, endTime=now, limit=1000)
    require(0 <= now-start < 48*60*MINUTE)
    orders = _page(client, HISTORY, args)
    if accepted_cancel is None:
        require(orders == [order])
    else:
        # Order query and allOrders can use different decimal scales and
        # optional response fields. Never relax the original lost-ACK path.
        from .s2_cancel_receipt import crosscheck
        crosscheck(order, orders, accepted_cancel, now)
    require(not _page(client, TRADES, args) and not _page(client, ALGOS, args)
            and not _page(client, REGULAR, {}) and not _page(client, CONDITIONAL, {}))
    require(client._request("GET", MODE, {}).get("dualSidePosition") is True)
    snapshot = client._request("GET", ACCOUNT, {})
    require(type(snapshot["positions"]) is list and ("canTrade" not in snapshot or snapshot["canTrade"] is True)
            and ("multiAssetsMargin" not in snapshot or snapshot["multiAssetsMargin"] is False)
            and all(number(z["positionAmt"]) == 0 for z in snapshot["positions"])
            and all(number(snapshot[k]) == 0 for k in (
                "totalOpenOrderInitialMargin", "totalPositionInitialMargin", "totalInitialMargin"))
            and 0 <= client.clock()-now <= 20_000)
    return dict(original=fingerprint(row), terminal=order["status"], order_id=str(ident),
                observed=now, executed="0", native_history=fingerprint([args,order]),
                account_digest=fingerprint(snapshot))


def history(db, key):
    rows = db.query(AuditLog).filter_by(event_type=CHECK).order_by(AuditLog.id.desc())
    for log in rows:
        data = json.loads(log.payload)
        if data["key"] == key:
            return data


def record(factory, row, now, reason, evidence=None, *, cooldown=0):
    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        prior = history(db, row["key"]) or {}
        if ledger(db, row["owner"]).get(row["key"]) != row:
            return
        if prior.get("next_at", 0) > now:
            return
        attempt = prior.get("attempt", 0) + 1
        delay = min(300_000, 15_000 * 2**min(5,attempt-1))
        delay = max(delay, cooldown)
        current = dict(key=row["key"], started=row["claimed_at"], at=now, reason=reason,
                       next_at=now+delay, attempt=attempt, cut=evidence)
        db.add(AuditLog(event_type=CHECK, payload=canonical(current)))
        db.commit()


def reconcile(client, factory, owner, row):
    """Read-only at the venue. Only scoped, original, unacknowledged opening legs."""
    validate(row, owner)
    now = client.clock()
    if row.get("dispatch") == "RESERVED":
        if now >= row["intent"]["ready"] + MINUTE:
            finish(factory,owner,row,"EXPIRED_UNSENT",dict(cause="NEVER_DISPATCHED",at=now))
        return "LOCAL_RESERVATION"
    with factory() as db:
        prior = history(db,row["key"])
    if prior and now < prior["next_at"]:
        raise NativeReadError(prior["reason"])
    try:
        receipt = client.query(factory, owner, row["key"])
    except NativeReadError as exc:
        if exc.reason != "NOT_FOUND":
            record(factory, row, client.clock(), exc.reason, cooldown=exc.cooldown)
            raise
        try:
            proof = negative_cut(client, owner, row)
        except (ValueError, TypeError, LookupError, OSError, ArithmeticError, AttributeError) as failure:
            code = getattr(failure, "reason", "EVIDENCE_INCOMPLETE")
            record(factory, row, client.clock(), code, cooldown=getattr(failure, "cooldown", 0))
            raise NativeReadError(code) from None
        # Even independent empty histories cannot prove a rejected POST.
        # Keep looking for a late positive receipt; never infer an order ID.
        record(factory, row, client.clock(), "DISPATCH_UNKNOWN", proof)
        raise NativeReadError("DISPATCH_UNKNOWN") from None
    except (ValueError, LookupError, TypeError, ArithmeticError, OSError, AttributeError) as exc:
        record(factory, row, now, "EVIDENCE_INCOMPLETE")
        raise NativeReadError("EVIDENCE_INCOMPLETE") from exc
    try:
        leg = row["intent"]
        require(receipt.get("status") in {"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"}
                and type(receipt["orderId"]) is int and receipt["orderId"] > 0
                and receipt["type"] == "LIMIT" and receipt["timeInForce"] == "GTC"
                and type(receipt["time"]) is int and type(receipt["updateTime"]) is int
                and row["claimed_at"]-1000 <= receipt["time"] <= receipt["updateTime"] <= client.clock()+1000
                and number(receipt["price"],positive=True) == number(leg["entry"],positive=True)
                and number(receipt["origQty"],positive=True) == number(leg["qty"],positive=True)
                and 0 <= number(receipt["executedQty"]) <= number(leg["qty"]))
    except (ValueError, LookupError, TypeError, ArithmeticError):
        record(factory, row, client.clock(), "EVIDENCE_INCOMPLETE")
        raise NativeReadError("EVIDENCE_INCOMPLETE") from None
    if receipt["status"] in {"CANCELED","EXPIRED","REJECTED"} and not number(receipt["executedQty"]):
        # Zero-fill disposition is allowed only on a correlated exchange final.
        try:
            proof = zero_fill(client, owner, row, receipt)
        except (ValueError, TypeError, LookupError, ArithmeticError, OSError, AttributeError) as exc:
            code = getattr(exc, "reason", "EVIDENCE_INCOMPLETE")
            record(factory, row, client.clock(), code, cooldown=getattr(exc, "cooldown", 0))
            raise NativeReadError(code) from None
        finish(factory, owner, row, "ZERO_FILL", proof)
        return "ZERO_FILL"
    return receipt
