"""Private observed-wallet bridge. Never principal, a revised freeze or a book entry."""
from datetime import date, timedelta
from decimal import Decimal as D
from hashlib import sha256
import json
from pathlib import Path

from backend.services.broker_sync.binance.client import EARN_PREFIX
from backend.services.broker_sync.binance.flexible_evidence import _check_body

from .broker_reference import _read
from .daily_state import _instant, boundary
from .sources import dumps
from .spot_wallet_archive import read_wallet_window

# Commitment to an independently verified private collection, including random
# salt, signed holder, both locked versions, intermediate Run and native pages.
# A file supplied by the report caller can never create a qualified witness.
_SEAL = "95c3a25901702e61b538cb11d2791851e57cc49c1c47699a8a75e2452c1568a7"
_ZERO = D(0)
_ROUTES = ("redemption", "subscription", "rewards")


def _check(ok):
    if not ok:
        raise ValueError("BINANCE_ACTIVITY_NOT_PROVED")


def _ms(stamp):
    value = _instant(stamp)
    _check(value is not None)
    return int(value.timestamp()) * 1000 + value.microsecond // 1000


def _cash(raw, first, last):
    """Account-wide native history. No symbol filter, no residual plug."""
    start, stop = raw["marks"]
    lo, hi = start["ms"], stop["ms"]
    _check(raw["params"] == {"startTime": lo + 1, "endTime": hi, "limit": 1000}
           and 0 < hi - lo < 7 * 86400000)
    for point, leg in ((first, start), (last, stop)):
        um = point["um_observation"]
        _check(um["positions_open"] is False and D(um["unrealized_pnl"]) == 0
               and D(um["wallet_balance"]) == D(um["equity"]) == D(leg["wallet"])
               and leg["observed_at"] == um["observed_at"] and leg["ms"] == _ms(um["observed_at"]))
    receipt, = raw["receipts"]
    events = _check_body(receipt, "/fapi/v1/income")
    _check(type(events) is list and len(events) < 1000 and _ms(receipt["observed_at"]) > hi)
    totals = dict.fromkeys(("REALIZED_PNL", "COMMISSION", "FUNDING_FEE"), _ZERO)
    seen = set()
    for event in events:
        kind = event["incomeType"]
        key = kind, event["tranId"]
        _check(kind in totals and type(key[1]) is int and key[1] > 0 and key not in seen
               and event["asset"] == "USDT" and type(event["time"]) is int and lo < event["time"] <= hi
               and (kind == "FUNDING_FEE" or event["tradeId"]))
        seen.add(key)
        totals[kind] += D(event["income"])
    _check(sum(totals.values()) == D(stop["wallet"]) - D(start["wallet"]))
    return totals


def _events(packet, coin, product, opening, middle, end):
    """Keep the original product clock; later reads attest history, never positions."""
    old = opening[coin.lower() + "_flexible_observation"]
    observed = middle.get(coin.lower() + "_flexible_observation")
    start = old["history_window_ms"]["endTime"] + 1
    tail = (observed or old)["history_window_ms"]["endTime"] + 1
    result = {}
    for route in _ROUTES:
        key = "history/" + route + "Record"
        events = []
        if observed:
            page = observed["endpoints"][key]
            _check(observed["history_window_ms"]["startTime"] <= start and page["total"] == len(page["rows"]) < 100
                   and page["page_sha256"] == [sha256(dumps(dict(total=page["total"], rows=page["rows"])).encode()).hexdigest()])
            events = [row for row in page["rows"] if row["time"] >= start]
        check, = [row for row in packet["checked"] if row[:2] == [coin, route]]
        receipt = packet["receipts"][packet["checked"].index(check)]
        terminal = _check_body(receipt, EARN_PREFIX + key)
        _check(check[2] == tail <= end <= check[3] < _ms(receipt["observed_at"])
               and check[4] == terminal["total"] == len(terminal["rows"]) < 100
               and check[5] == [sha256(dumps(terminal).encode()).hexdigest()]
               and all(tail <= r["time"] <= check[3] for r in terminal["rows"]))
        events += terminal["rows"]
        _check(all(r["asset"] == coin and r["productId"] == product and start <= r["time"] <= end
                   for r in events))
        result[route] = events
    return result


def _convert(doc, routes, native, start, end):
    """The existing sealed personal receipt proves the Funding counter-leg."""
    page, = doc["movement"]
    leg, = page["rows"]
    flow = doc["conversion"]
    order, = flow["list"]
    _check(routes["MAIN_FUNDING"] == [leg] and page["total"] == 1 and leg["status"] == "CONFIRMED"
           and leg["type"] == "MAIN_FUNDING" and leg["asset"] == native and leg["tranId"]
           and flow["moreData"] is False and start < leg["timestamp"] < order["createTime"] <= end
           and order["orderId"] and order["quoteId"] and order["orderStatus"] == "SUCCESS"
           and order["walletType"] == "FUNDING" and order["fromAsset"] == native and order["toAsset"] == "USDT"
           and D(leg["amount"]) == D(order["fromAmount"]) > 0 and D(order["toAmount"]) > 0)
    return leg, order


def _quantity(point):
    return {k: D(row["quantity"]) for k, row in point["binance_valuation"]["assets"].items() if D(row["quantity"])}


def _quantity_bridge(first, middle, last, packet, leg, order):
    start, end = (_ms(p["account_response_at"]) for p in (first, last))
    src = leg["asset"]
    products = first["wallet_flexible_positions"]
    _check(len(packet["receipts"]) == len(packet["checked"]) == 3 * len(products)
           and set(products) == set(_quantity(first)) == {"BTC", "USDT", src}
           and set(last["wallet_flexible_positions"]) == set(_quantity(last)) == {"BTC", "USDT"})
    changes, cash, legs = {}, {}, {}
    for asset, page in products.items():
        before, = page["rows"]
        activity = _events(packet, asset, before["productId"], first, middle, end)
        bonuses = _ZERO
        seen = set()
        for event in activity["rewards"]:
            identity = event["type"], event["time"]
            _check(event["type"] in ("BONUS", "REALTIME") and identity not in seen
                   and start < event["time"] and D(event["rewards"]) > 0)
            seen.add(identity)
            if event["type"] == "BONUS":
                bonuses += D(event["rewards"])
        if asset == src:
            paid, = activity["redemption"]
            _check(paid["status"] == "PAID" and paid["destAccount"] == "SPOT" and paid["redeemId"]
                   and start < paid["time"] < leg["timestamp"] and not activity["subscription"])
            redemption = D(paid["amount"])
            _check(redemption >= D(before["totalAmount"]) > 0
                   and redemption + bonuses == D(leg["amount"]))
            changes[asset] = -D(before["totalAmount"])
            cash[asset] = redemption + bonuses - D(leg["amount"])
        else:
            after, = last["wallet_flexible_positions"][asset]["rows"]
            _check(before["productId"] == after["productId"] and not activity["redemption"])
            autos = activity["subscription"]
            _check(all(i["type"] == "AUTO" and i["sourceAccount"] == "SPOT" and i["status"] == "SUCCESS"
                       and i["purchaseId"] and start < i["time"] and D(i["amount"]) > 0 for i in autos))
            _check(len({i["purchaseId"] for i in autos}) == len(autos))
            moved = sum((D(i["amount"]) for i in autos), _ZERO)
            accrued = D(after["cumulativeRealTimeRewards"]) - D(before["cumulativeRealTimeRewards"])
            _check(accrued >= 0 and D(after["cumulativeBonusRewards"]) - D(before["cumulativeBonusRewards"]) == bonuses)
            changes[asset] = moved + accrued
            cash[asset] = bonuses - moved
        legs[asset] = activity
    cash["USDT"] += D(order["toAmount"])
    for asset in products:
        left, right = [point["binance_valuation"]["assets"].get(asset) for point in (first, last)]
        _check(left and (right or asset == src and asset not in last["wallet_flexible_positions"]))
        for field, delta in (("spot_quantity", cash[asset]), ("earn_quantity", changes[asset])):
            _check((D(right[field]) if right else _ZERO) - D(left[field]) == delta)
    return changes, cash, legs


def _match(point, doc, tag):
    run = doc["records"][tag]
    cut = point["wallet_cut"]
    body = run["body"]
    _check(cut["scope"] == "REGISTERED_WALLETS" and type(point["run_id"]) is int
           and point["run_id"] == run["id"] == cut["run_id"] == cut["original_run_id"]
           and cut["source_sha256"] == run["context_sha256"] and cut["owner_digest"] == doc["owner"]
           and cut["account_ref"] == doc["account_ref"]
           and body["complete"] is True and not body["outside_scope"]
           and _instant(point["observed_at"]) == _instant(body["account_response_at"])
           and body["history_query"]["status"] == "completed_empty"
           and body["history_query"]["terminal_page"] is True)
    expected = set(_quantity(body))
    _check(expected == {a for field in ("spot", "earn") for a, v in point[field].items() if D(v)}
           and expected == {a for a, v in point["inventory"].items() if D(v)}
           and all(D(point["inventory"][a]) == D(item["earn_quantity"]) + D(item["spot_quantity"])
                   for a, item in body["binance_valuation"]["assets"].items() if a in expected))
    _check(all(D(point["spot"].get(a, 0)) == D(item["spot_quantity"])
               and D(point["earn"].get(a, 0)) == D(item["earn_quantity"])
               for a, item in body["binance_valuation"]["assets"].items()))
    return body


def _check_binding(cut, expected, session, portfolio_id, state):
    """Only a verified wealth amendment may retain an earlier investment seal."""
    revision, evidence = cut["revision"], cut["boundary_sha256"]
    _check(type(revision) is int and revision > 0 and type(expected[0]) is int)
    if expected == [revision, evidence]:
        return

    from . import daily_state as daily
    from .period_inputs import _connection

    day = date.fromisoformat(cut["date"])
    _check(day == daily.ANNUAL_BOUNDARY_DAY and revision > 1 and 0 < expected[0] < revision
           and session is not None and state is not None
           and state["revision"] == revision and state["evidence_sha256"] == evidence)
    # Re-read the exact version in the same pinned transaction. read_boundary
    # verifies both U1 digests, the retained B1, and equality of investment facts.
    conn = _connection(session, portfolio_id).connection.driver_connection
    saved = daily.read_boundary(conn, portfolio_id, day, revision=revision)
    _check(saved and saved["evidence_sha256"] == evidence and saved["payload"] == state["payload"])
    ref = saved["payload"]["reference"]
    _check(ref.get("wealth_binding") == daily.ANNUAL_BINDING
           and ref.get("investment_anchor_revision", "1") == str(expected[0])
           and ref.get("investment_anchor_sha256") == expected[1])


def _bridge(doc, book, opening, closing, routes, personal, session, boundaries):
    first, last = (_match(point, doc, tag) for point, tag in ((opening, "opening"), (closing, "closing")))
    start, stop = [date.fromisoformat(point["wallet_cut"]["date"]) for point in (opening, closing)]
    bridge = doc["records"]["chronology"]
    mid = bridge["body"]
    _check(stop - start == timedelta(days=1) and book.source == doc["source"] == "BINANCE_SPOT"
           and doc["portfolio_id"] == book.portfolio_id and doc["owner"] == book.owner_digest == doc["tail"]["owner"]
           and doc["account_ref"] == book.account_ref
           and opening["run_id"] < bridge["id"] < closing["run_id"]
           and _instant(first["binance_valuation"]["observed_at"]) < boundary(start)
           <= _instant(mid["account_response_at"]) < _instant(last["account_response_at"])
           < _instant(last["binance_valuation"]["observed_at"]) < boundary(stop))
    _check(doc["schema"] == "wp.registered-activity.v1" and len(doc["bindings"]) == 2
           and doc["tail"]["scope"] == "EARN_HISTORY_ONLY")
    for idx, point in enumerate((opening, closing)):
        cut = point["wallet_cut"]
        _check_binding(cut, doc["bindings"][idx], session, book.portfolio_id, boundaries[idx])
    lower, upper = _ms(opening["observed_at"]), _ms(closing["observed_at"])
    totals = _cash(doc["cash"], first, last)
    leg, deal = _convert(personal, routes, "USDC", lower, upper)
    changes, spot, activity = _quantity_bridge(first, mid, last, doc["tail"], leg, deal)
    refs = [_SEAL, doc["wallet_sha256"], doc["personal_sha256"], doc["tail"]["source_sha256"],
            *(r["context_sha256"] for r in doc["records"].values()),
            *(r["sha256"] for r in doc["cash"]["receipts"] + doc["tail"]["receipts"])]
    return dict(external_principal_qualified=False, um_native_change=sum(totals.values()),
                income_by_type=totals, spot_delta=spot, flexible_delta=changes, activity=activity,
                conversion=deal, funding_leg=leg, evidence_refs=refs, scope="NATIVE_ACTIVITY_ONLY",
                limits=["ASYNCHRONOUS_WALLET_CLOCKS", "EARN_REALTIME_ACCRUAL_REFERENCE_ONLY",
                        "ALLOWED_ROUTES_ONLY", "NO_FORMAL_CAPITAL_ASSERTION"])


def read_registered_activity(folder, book, opening, closing, session=None, boundaries=(None, None)):
    """Reject a missing/foreign/altered packet. Only the original observations qualify."""
    try:
        if not (opening.get("wallet_cut") and closing.get("wallet_cut")):
            return None
        stored = _read(Path(folder) / "binance-registered-activity-v1.json")
        _check(sha256(stored).hexdigest() == _SEAL)
        doc = json.loads(stored)
        start, stop = (date.fromisoformat(p["wallet_cut"]["date"]) for p in (opening, closing))
        window = read_wallet_window(folder, book, start - timedelta(days=1), stop, exact_close=True)
        _check(window and window["evidence_sha256"] == doc["wallet_sha256"])
        personal = _read(Path(folder) / "s2-personal-convert-r07.json")
        _check(sha256(personal).hexdigest() == doc["personal_sha256"])
        return _bridge(doc, book, opening, closing, window["rows"], json.loads(personal), session, boundaries)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, ArithmeticError):
        return None
