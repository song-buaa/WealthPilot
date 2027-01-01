"""Read scoped S2 shorts through the original native GET paths. No writes."""
from decimal import Decimal

from .s2_astar import METHOD
from .s2_execution import FINAL, ledger
from .spot_sizing import fingerprint, number

ACCOUNT = "/fapi/v3/account"
REGULAR = "/fapi/v1/openOrders"
CONDITIONAL = "/fapi/v1/openAlgoOrders"


def _read_leg(client, factory, owner, leg):
    action, key = leg["action"], leg["key"]
    data = dict(owner=owner, client_id=leg["client_id"], native_ref=leg["native_ref"],
                sample_id=leg["intent"]["sample_id"], asset=leg["intent"]["asset"], action=action,
                position_side="SHORT", fills_complete=True, unknown=False)
    if action == "ENTRY":
        order, fills = client.entry_trades(factory, owner, key)
        if (order["type"] != "LIMIT" or order["timeInForce"] != "GTC"
                or number(order["price"]) != number(leg["intent"]["entry"])):
            raise ValueError("S2_FOREIGN_LIMIT")
        from .s2_owner_notice import capture
        capture(data["asset"], action, order, fills)
        return data | dict(side="SELL", state=order["status"], filled=order["executedQty"],
                           limit_price=leg["intent"]["entry"], quantity=order["origQty"],
                           first_fill=min((f["time"] for f in fills), default=None))
    if action not in {"STOP", "TAKE"}:
        raise ValueError("S2_RESTORE_NEEDS_EXIT_HISTORY")
    parent, child, fills = client.protection_trades(factory, owner, key)
    if child is not None and fills:
        from .s2_owner_notice import capture
        capture(data["asset"], action, child, fills)
    if child is not None or fills or parent["algoStatus"] != "NEW":
        raise ValueError("S2_RESTORE_PROTECTION_TRIGGERED")
    if (parent.get("closePosition") is not False or parent.get("priceProtect") is not False
            or parent.get("actualQty") not in (None, "", "0", "0.00000000")):
        raise ValueError("S2_ALGO_EFFECT_UNCERTAIN")
    return data | dict(side="BUY", state="NEW", filled="0", quantity=parent["quantity"],
                       trigger_price=parent["triggerPrice"], basis=parent["workingType"])


def bind_position_reader(factory, *, clock, config_read=None, transport=None, servicing=False):
    """Only called for a journaled, accepted entry. No claim writes or replay."""
    from .brokers.binance_s2_execution import S2NativeExecution, ALGO, ORDER
    from .brokers.binance_spot_execution import quant_configuration
    from backend.services.broker_sync.binance.client import connect_usdm_transport

    def restricted(config, method, route, *args, **kwargs):
        if method != "GET" or route not in {ACCOUNT, REGULAR, CONDITIONAL, ORDER, ALGO, "/fapi/v1/userTrades"}:
            raise ValueError("S2_OBSERVATION_GET_ONLY")
        return (transport or connect_usdm_transport)(config, method, route, *args, **kwargs)

    def registry(owner, key):
        with factory() as db, db.no_autoflush:
            rows = ledger(db, owner)
        root = rows[key]
        if (root["state"] != "ACCEPTED" or root["action"] != "ENTRY"
                or root["intent"]["method"] != METHOD or root["owner"] != owner):
            raise ValueError("S2_NO_OWNED_ENTRY")
        sample = root["intent"]["sample_id"]
        group = [r for r in rows.values() if r["intent"]["sample_id"] == sample]
        if any(r["state"] == "CLAIMED" for r in group):
            raise ValueError("S2_QUERY_ONLY")
        return root, group

    def snapshot(owner, key):
        start = clock()
        origin, group = registry(owner, key)
        config = (config_read or quant_configuration)()
        if config.account_id != owner[1] or not config.https_connect_port:
            raise ValueError("S2_POSITION_SCOPE_UNKNOWN")
        client = S2NativeExecution(config, clock, transport=restricted)
        orders = [_read_leg(client, factory, owner, r) for r in group if r["state"] not in FINAL]
        # Independent read-only lists, same complete cut and hard 2s deadline.
        # Serial leg attribution and the final account read bracket both pages.
        if servicing is True and any(number(order["filled"]) for order in orders):
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as pool:
                conditional_page = pool.submit(client._request, "GET", CONDITIONAL, {}, result_type=list)
                normal = client._request("GET", REGULAR, {}, result_type=list)
                algo = conditional_page.result()
        else:
            normal = client._request("GET", REGULAR, {}, result_type=list)
            algo = client._request("GET", CONDITIONAL, {}, result_type=list)
        state = client._request("GET", ACCOUNT, {})
        account = state["positions"]
        if (len(normal) >= 1000 or len(algo) >= 1000 or state.get("canTrade") is False
                or state.get("multiAssetsMargin") is True):
            raise ValueError("S2_POSITION_ACCOUNT_UNQUALIFIED")
        symbol = origin["intent"]["asset"] + "USDT"
        if type(account) is not list:
            raise ValueError("S2_NO_NATIVE_POSITION")
        if any(not Decimal(p["positionAmt"]).is_finite() for p in account):
            raise ValueError("S2_NONFINITE_POSITION")
        scoped = [p for p in account if Decimal(p["positionAmt"]) != 0]
        working_flat = (servicing is True and not scoped and group == [origin]
                        and len(orders) == 1 and orders[0]["state"] == "NEW"
                        and not number(orders[0]["filled"]) and not orders[0]["first_fill"])
        if working_flat:
            quantity = "0"
        else:
            if (len(scoped) != 1 or scoped[0]["symbol"] != symbol or scoped[0]["positionSide"] != "SHORT"
                    or not Decimal(scoped[0]["positionAmt"]) < 0
                    or not number(scoped[0]["isolatedWallet"], positive=True)):
                raise ValueError("S2_UNATTRIBUTED_POSITION")
            quantity = str(-Decimal(scoped[0]["positionAmt"]))
        # The account must have no other outstanding native references.
        for conditional, batch in ((False, normal), (True, algo)):
            ids = ("clientAlgoId","algoId") if conditional else ("clientOrderId","orderId")
            observed = [(r[ids[0]], str(r[ids[1]])) for r in batch]
            expected = [(r["client_id"], r["native_ref"]) for r in orders
                        if (r["action"] != "ENTRY") == conditional and r["state"] in {"NEW","PARTIALLY_FILLED"}]
            if (sorted(observed) != sorted(expected) or any(
                    r["symbol"] != symbol or r["positionSide"] != "SHORT" for r in batch)):
                raise ValueError("S2_ORDERS_NOT_EXCLUSIVE")
        if registry(owner, key) != (origin, group) or not 0 <= clock() - start <= 2000:
            raise ValueError("S2_POSITION_CUT_CHANGED")
        legs = {r["action"] for r in orders if r["action"] == "ENTRY" or r["state"] == "NEW"}
        state = "VERIFIED" if legs == {"ENTRY","STOP","TAKE"} else "FAILED"
        # Only never-attempted legs can be initialized. Never retry a failed,
        # cancelled, triggered or ambiguous protection as a missing first leg.
        entry, = [r for r in orders if r["action"] == "ENTRY"]
        if (servicing is True and legs in ({"ENTRY"}, {"ENTRY","STOP"})
                and len(group) == len(legs) and all(r["state"] == "ACCEPTED" for r in group)
                and (working_flat or (entry["state"] in {"FILLED","PARTIALLY_FILLED","CANCELED","EXPIRED"}
                                      and number(quantity, positive=True) == number(entry["filled"])
                                      and entry["first_fill"] is not None))):
            state = "PENDING"
        return dict(owner=owner, entry_key=key, method=METHOD, journal_digest=fingerprint(group),
                    complete=True, exclusive=True, history_complete=True, inflight=False, observed_at=start,
                    orders=orders, reduced="0", quantity=quantity, trigger=None, protect_state=state)

    return snapshot
