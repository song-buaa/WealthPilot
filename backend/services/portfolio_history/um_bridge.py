"""Native USD-M wallet roll-forward. Conditional investments only; no journal mutations."""
from collections import Counter, defaultdict
from decimal import Decimal as D
import re
from hashlib import sha256

from backend.services.broker_sync.binance.client import valid_um_symbol
from .registered_activity import _ms
from .daily_state import boundary
from .um_income_archive import load, require

ZERO = D(0)
KINDS = ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE")


def amount(raw):
    require(isinstance(raw, str) and re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,8})?", raw))
    return D(raw)


def _verify_fills(rows, lo, hi):
    """A fill explains its income legs. Quantity is never notional equity."""
    expected, changes, seen = {}, defaultdict(D), set()
    for row in rows:
        symbol, tid, stamp = row["symbol"], row["id"], row["time"]
        require(type(stamp) is int and valid_um_symbol(symbol) and type(tid) is int and tid > 0
                and (symbol, tid) not in seen and row["commissionAsset"] == row["marginAsset"] == "USDT")
        seen.add((symbol, tid))
        if not lo < stamp <= hi:
            continue
        side, mode = row["side"], row["positionSide"]
        quantity = amount(row["qty"])
        require(side in ("BUY", "SELL") and row["buyer"] is (side == "BUY")
                and mode in ("BOTH", "LONG", "SHORT") and quantity > 0 and amount(row["price"]) > 0)
        changes[symbol, mode] += quantity if side == "BUY" else -quantity
        for typ, value in (("REALIZED_PNL", amount(row["realizedPnl"])), ("COMMISSION", -amount(row["commission"]))):
            if value:
                expected[typ, symbol, str(tid)] = value
    return expected, changes


def _positions(observation):
    if "contracts" not in observation:
        # An old aggregate flag is evidence of flatness only when explicitly false.
        return None if observation["positions_open"] else {}
    data = {}
    unrealized = ZERO
    for p in observation["contracts"]:
        key = p["symbol"], p["positionSide"]
        qty = amount(p["positionAmt"])
        require(key not in data and valid_um_symbol(key[0]) and qty
                and (key[1] == "BOTH" or key[1] == ("LONG" if qty > 0 else "SHORT")))
        data[key] = qty
        unrealized += amount(p["unrealizedProfit"])
    require(bool(data) is observation["positions_open"] and unrealized == D(observation["unrealized_pnl"]))
    return data


def reconcile(opening, closing, income, fills, transfers):
    """Use (opening observation, closing observation], not the provider's UTC business date."""
    lo, hi = _ms(opening["observed_at"]), _ms(closing["observed_at"])
    require(0 < lo < hi)
    expected, change = _verify_fills(fills, lo, hi)
    legs = Counter()
    for leg in transfers:
        # Spot signed cash has the opposite sign. Require a single counterpart at the same clock.
        at = _ms(leg["time"])
        require(leg["currency"] == "USDT" and lo < at <= hi)
        legs[at, -amount(leg["native_amount"])] += 1
    require(all(n == 1 for n in legs.values()))
    totals = dict.fromkeys(KINDS, ZERO)
    seen = set()
    settled_transfers = ZERO
    for event in income:
        at, kind, ident = event["time"], event["incomeType"], event["tranId"]
        require(type(at) is int)
        if not lo < at <= hi:
            continue
        key = kind, ident
        require(type(ident) is int and ident > 0 and key not in seen and event["asset"] == "USDT")
        seen.add(key)
        value = amount(event["income"])
        if kind == "TRANSFER":
            require(value and legs[at, value] == 1)
            legs[at, value] -= 1
            settled_transfers += value
        else:
            require(kind in totals and valid_um_symbol(event["symbol"]))
            if kind != "FUNDING_FEE":
                require(expected.pop((kind, event["symbol"], str(event["tradeId"])), None) == value)
            totals[kind] += value
    require(not expected and not any(legs.values()))
    first, last = _positions(opening), _positions(closing)
    if first is None and last is not None:
        require(any(last.get(k, ZERO) != change.get(k, ZERO) for k in last.keys() | change.keys()))
    if first is not None:
        for key, qty in first.items():
            change[key] += qty
        inferred = {key: qty for key, qty in change.items() if qty}
        require(bool(inferred) is closing["positions_open"] and (last is None or inferred == last))
    for p in (opening, closing):
        require(amount(p["wallet_balance"]) + amount(p["unrealized_pnl"]) == amount(p["equity"])
                and type(p["positions_open"]) is bool and (p["positions_open"] or not D(p["unrealized_pnl"])))
    settled = sum(totals.values(), ZERO)
    floating = amount(closing["unrealized_pnl"]) - amount(opening["unrealized_pnl"])
    require(amount(closing["wallet_balance"])-amount(opening["wallet_balance"]) == settled + settled_transfers)
    require(amount(closing["equity"])-amount(opening["equity"]) == settled + settled_transfers + floating)
    return dict(currency="USDT", start_clock=opening["observed_at"], end_clock=closing["observed_at"],
                open_wallet=opening["wallet_balance"], close_wallet=closing["wallet_balance"],
                settled={k: str(v) for k,v in totals.items()},
                floating_change=str(floating), internal_change=str(settled_transfers),
                native_gain=str(settled+floating), fills=sum(lo < x["time"] <= hi for x in fills),
                position_coverage=("PAIR_RECONCILED" if first is not None and last is not None
                                   else "HISTORICAL_AGGREGATE_ONLY"),
                opening_open=opening["positions_open"], closing_open=closing["positions_open"],
                opening_contract_count=len(first) if first is not None else None,
                closing_contract_count=len(last) if last is not None else None,
                qualification="CONDITIONAL_EQUITY_BRIDGE")


def _earn_delta(coin, first, last):
    from backend.services.broker_sync.binance.flexible_evidence import _inspect, _legs

    early, late = (r["wallet_flexible_positions"][coin] for r in (first,last))
    old, = early["rows"]
    new, = late["rows"]
    lo, hi = _ms(early["observed_at"]), _ms(late["observed_at"])
    observation = last[coin.lower()+"_flexible_observation"]
    end = observation["history_window_ms"]["endTime"]
    for page in observation["endpoints"].values():
        if len(page["rows"]) < 100:
            from .sources import dumps
            require(page["page_sha256"] == [sha256(dumps(dict(total=page["total"], rows=page["rows"])).encode()).hexdigest()])
    require(0 < lo < hi and abs(end-hi) < 60000 and old["productId"] == new["productId"]
            and old["canRedeem"] is True and D(old["collateralAmount"]) == 0
            and observation["endpoints"]["position"] == late)
    _, _, events, _ = _inspect(observation, coin, since=lo, through=min(hi,end))
    # Position counters witness accrual, even when the product predates the
    # retained history. No missing principal is inferred from that residual.
    legs = _legs(events, lo+1, hi+1)
    require(set(legs) <= {"subscribed", "redeemed", "rewards_paid", "bonus_paid"})
    real = amount(new["cumulativeRealTimeRewards"])-amount(old["cumulativeRealTimeRewards"])
    bonus = amount(new["cumulativeBonusRewards"])-amount(old["cumulativeBonusRewards"])
    require(real >= 0 and bonus == legs.get("bonus_paid", ZERO) >= 0)
    subscribed = legs["subscribed"]-legs["redeemed"]
    require(amount(new["totalAmount"])-amount(old["totalAmount"]) == subscribed+real)
    return bonus-subscribed, real+subscribed, dict(subscribed=str(legs["subscribed"]),
        redeemed=str(legs["redeemed"]), realtime_delta=str(real), rewards_paid="0", bonus_paid=str(bonus))


def wallet_activity(folder, book, native, period, points, contexts, window, transfers):
    from .spot_wallet_archive import _activity_index

    left, right = points
    first, last = contexts
    require(set(left["inventory"]) == set(right["inventory"]) and "USDT" in left["inventory"]
            and all(p["run_id"] == p["wallet_cut"]["original_run_id"] for p in points))
    lo, hi = (_ms(p["observed_at"]) for p in points)
    require(int(boundary(period.end).timestamp())*1000 - 6*86400000 <= lo < hi)
    rows = dict(window["rows"])
    rows.pop("MAIN_FUNDING")  # Earlier legs were checked by _registered_funding.
    for route in ("MAIN_UMFUTURE", "UMFUTURE_MAIN"):
        for leg in rows.pop(route):
            require((lo < leg["timestamp"] <= hi) ==
                    (boundary(period.start).timestamp()*1000 <= leg["timestamp"] < boundary(period.end).timestamp()*1000))
    require(not any(at <= hi and leg.get("completeTime", at) >= lo
                    for at,leg in _activity_index(dict(window, rows=rows)).values()))
    income, fills, seal = load(folder, book, native, period.end)
    ledger = reconcile(first["um_observation"], last["um_observation"], income, fills, transfers)
    spot, earn, activity = {}, {}, {}
    for coin in left["inventory"]:
        cash, units, events = _earn_delta(coin, first, last)
        if coin == "USDT":
            cash += sum((D(x["native_amount"]) for x in transfers), ZERO)
        spot[coin], earn[coin], activity[coin] = cash, units, events
    return dict(um_native_change=amount(last["um_observation"]["wallet_balance"])
                - amount(first["um_observation"]["wallet_balance"]),
                um_ledger=ledger, activity=activity, spot_delta=spot, flexible_delta=earn,
                evidence_refs=[seal, window["evidence_sha256"], *(p["wallet_cut"]["source_sha256"] for p in points)],
                limits=["NATIVE_SETTLEMENT_AND_FILLS_RECONCILED", "ASYNCHRONOUS_WALLET_CLOCKS",
                        "REGISTERED_SCOPE_ONLY", "NO_FORMAL_CAPITAL_ASSERTION"])
