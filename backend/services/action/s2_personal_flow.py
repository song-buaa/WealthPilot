"""Reconcile private Spot and Funding changes without making them strategy capital.

No mutable reconciliation cursor. Both readers replay the same authenticated
cut independently. Neither a balance residual nor an API success bit is money.
"""
from decimal import Decimal, Inexact, Rounded, localcontext
from typing import NamedTuple

from .m6_capital import _rows, MAX_CHUNK_MS
from .spot_sizing import number, fingerprint


ROUTES = ("MAIN_FUNDING", "FUNDING_MAIN")
DAY = 86_400_000


class Projection(NamedTuple):
    personal_spot: Decimal
    paid_bonus: Decimal


def periods(doc, end):
    """Adjacent native history queries, upper-exclusive, newest first."""
    low = doc["cut"] + 1
    _require(type(end) is int and type(doc["cut"]) is int and 0 < low < end)
    while end > low:
        begin = max(low, end - MAX_CHUNK_MS)
        yield begin, end
        end = begin


def _require(ok):
    if not ok:
        raise ValueError("S2_PERSONAL_FLOW_UNVERIFIED")


def capture(client, pages, cut, pool, earn):
    """Already UID-checked GET client. No new calls on unsealed ordinary batches."""
    from ..broker_sync.binance.client import CONVERT_HISTORY, EARN_PREFIX, WALLET_DETAILS
    from .s2_personal_convert import _receipt

    doc = _receipt()
    _require(pages["MAIN_FUNDING"] and _rows(pages["MAIN_FUNDING"], True))
    jobs = {}
    # Check Convert even for a net-zero round trip. Keep a fixed number of
    # workers. Each endpoint walks its exact half-open ranges without retries.
    def walk(path, params):
        return [client.get(path, params | dict(startTime=a, endTime=b-1))
                for a,b in periods(doc,cut)]

    if number(earn["cumulativeBonusRewards"]) != number(doc["product"]["cumulativeBonusRewards"]):
        jobs["paid"] = pool.submit(walk, EARN_PREFIX+"history/rewardsRecord",
                                   dict(asset="USDT", type="BONUS", current=1, size=100))
    jobs["trades"] = pool.submit(walk, CONVERT_HISTORY, {"limit": 1000})
    jobs["wallets"] = pool.submit(client.get, WALLET_DETAILS, {"needBalanceDetail": "true"})
    return {key: job.result() for key, job in jobs.items()}



def _amount(snapshot, asset):
    rows = [row for row in snapshot if row["asset"] == asset]
    if not rows:
        return Decimal(0)
    row, = rows
    _require(not any(number(row[k]) for k in ("locked", "freeze", "withdrawing")))
    return number(row["free"])


def _bonus(appendix, doc, product, end):
    before = number(doc["product"]["cumulativeBonusRewards"])
    after = number(product["cumulativeBonusRewards"])
    if before == after and "paid" not in appendix:
        return before
    seen = set()
    for (lo, hi), page in zip(periods(doc, end), appendix["paid"], strict=True):
        _require(isinstance(page["rows"], list) and type(page["total"]) is int
                 and len(page["rows"]) == page["total"] < 100)
        for row in page["rows"]:
            stamp = row["time"]
            _require(type(stamp) is int and lo <= stamp < hi and stamp not in seen
                     and row["asset"] == "USDT" and row["type"] == "BONUS"
                     and row["productId"] == product["productId"])
            seen.add(stamp)
            before += number(row["rewards"], positive=True)
    _require(before == after)
    return after


def _prefix(doc, pages, end):
    """Preserve the entire sealed prefix, including empty routes and page metadata."""
    prefix = pages.copy()
    seen = {str(doc["movement"][0]["rows"][0]["tranId"])}
    moves = []
    for route in ROUTES:
        rows = _rows(pages[route], True)
        original = []
        for row in rows:
            stamp = row["timestamp"]
            _require(type(stamp) is int and doc["start"] <= stamp < end)
            if stamp <= doc["cut"]:
                original.append(row)
                continue
            ref = str(row["tranId"])
            _require(row["type"] == route and row["status"] == "CONFIRMED"
                     and type(row["tranId"]) in (int, str) and ref.isascii() and ref.isdigit()
                     and not ref.startswith("0") and ref not in seen
                     and row["asset"] in {"USDT", "USDC"})
            seen.add(ref)
            amount = number(row["amount"], positive=True)
            delta = amount if route == "MAIN_FUNDING" else -amount
            moves.append((stamp, route, row["asset"], delta, Decimal(0)))
        if len(original) != len(rows):
            prefix[route] = [dict(rows=original,total=len(original))] if original else [{"total": 0}]
    # The venue may omit rows or return [] on a zero-total page.
    if (prefix["FUNDING_MAIN"] != pages["FUNDING_MAIN"]
            and not prefix["FUNDING_MAIN"][0]["total"]
            and fingerprint(prefix["FUNDING_MAIN"]) != doc["page_digests"]["FUNDING_MAIN"]):
        _require(prefix["FUNDING_MAIN"] in ([{"total":0}], [{"total":0,"rows":[]}]))
        prefix["FUNDING_MAIN"] = [{"total":0,"rows":[]}] if "rows" not in prefix["FUNDING_MAIN"][0] else [{"total":0}]
    return prefix, moves


def _isolated_round_trip(doc, appendix, moves, cash):
    """Two certified native legs, temporarily carrying already excluded Spot BONUS.

    A balanced endpoint alone is insufficient. No trading principal, predicted
    income, provisional credit or later wallet transfer can fund the outbound leg.
    """
    if len(moves) != 2 or doc["wallets"]["Funding"] != []:
        return False
    (out, direction, asset, debit, _), (back, reverse, other, returned, _) = moves[:2]
    if not (direction == "MAIN_FUNDING" and reverse == "FUNDING_MAIN"
            and asset == other == "USDT" and debit == -returned and debit > cash
            and doc["cut"] < out < back):
        return False
    # The immutable anchor has no Funding balance. Never net across a Convert,
    # another movement, or a reward posted during this interval. _bonus has
    # verified this precise prefix and every new paid page in the same cut.
    paid = number(doc["product"]["cumulativeBonusRewards"])
    for page in appendix.get("paid", []):
        for row in page["rows"]:
            stamp = row["time"]
            _require(stamp < out or stamp > back)
            if stamp < out:
                paid += number(row["rewards"], positive=True)
    _require(debit == cash + paid)
    return True


def _personal(doc, appendix, moves, end, observed, bonus):
    """Spot + Funding is one personal envelope. Internal transfers cancel.

    Convert's walletType identifies the debit side only. Never add a fictitious
    transfer to Spot. Require both terminal wallets and exclude just the part
    outside Funding once; never draw on the sealed principal or on a reward.
    """
    base = number(doc["conversion"]["list"][0]["toAmount"], positive=True)
    wallets = appendix["wallets"]
    _require(isinstance(wallets, list))
    balances = {}
    for wallet in wallets:
        name = wallet["walletName"]
        _require(name not in balances and isinstance(wallet["assetBalances"], list))
        balances[name] = wallet["assetBalances"]
        if name in ("Spot", "Funding"):
            _require(wallet["activate"] is True or
                     (name=="Funding" and wallet["activate"] is False and not wallet["assetBalances"]
                      and not number(wallet["balance"])))
    _require(_amount(balances["Spot"], "USDT") == number(observed))
    sealed, = doc["conversion"]["list"]
    orders = {str(sealed["orderId"])}
    quotes = {str(sealed["quoteId"])}
    deals = []
    for (lo, hi), page in zip(periods(doc, end), appendix["trades"], strict=True):
        _require(page["moreData"] is False and page["startTime"] == lo and page["endTime"] == hi-1
                 and type(page["limit"]) is int and page["limit"] == 1000
                 and isinstance(page["list"], list) and len(page["list"]) < page["limit"])
        for row in page["list"]:
            _require(type(row["createTime"]) is int and lo <= row["createTime"] < hi)
            deals.append(row)
    for deal in deals:
        oid, quote = str(deal["orderId"]), str(deal["quoteId"])
        when = deal["createTime"]
        _require(type(when) is int and doc["cut"] < when < end and deal["orderStatus"] == "SUCCESS"
                 and type(deal["orderId"]) in (int, str) and oid.isascii() and oid.isdigit()
                 and not oid.startswith("0") and oid not in orders
                 and type(deal["quoteId"]) in (int,str) and quote == quote.strip() and quote not in ("","0")
                 and quote not in quotes
                 and deal["walletType"] in {"SPOT", "FUNDING"}
                 and {deal["fromAsset"], deal["toAsset"]} == {"USDC","USDT"})
        orders.add(oid)
        quotes.add(quote)
        debit = number(deal["fromAmount"], positive=True)
        credit = number(deal["toAmount"], positive=True)
        moves.append((when, deal["walletType"], deal["fromAsset"], debit, credit))

    # Only two personal stablecoins. No inferred transfer back to Spot. The
    # API describes the debit wallet; solve the credit wallet using the exact
    # independent wallet endpoints. Never use a subsequent credit to cover a
    # shortfall or claim that a matching residual is itself a native receipt.
    _require(len({m[0] for m in moves}) == len(moves))
    states = {(Decimal(0), Decimal(0))}
    cash = base
    ordered = sorted(moves)
    if _isolated_round_trip(doc, appendix, ordered, cash):
        # No change to either excluded sleeve at the end of the second
        # receipt. Still perform both wallet checks and the gross identity.
        ordered = []
    for _, route, asset, qty, credit in ordered:
        usd = asset == "USDT"
        next_states = set()
        if route in ROUTES:
            for usdt, usdc in states:
                next_states.add((usdt+qty, usdc) if usd else (usdt, usdc+qty))
        else:
            for usdt, usdc in states:
                if route == "FUNDING":
                    if usd:
                        usdt -= qty
                    else:
                        usdc -= qty
                elif usd and cash-usdt < qty:
                    continue
                if min(usdt, usdc) < 0:
                    continue
                next_states.add((usdt, usdc))
                if route == "FUNDING":
                    next_states.add((usdt, usdc+credit) if usd else (usdt+credit, usdc))
            cash += -qty if usd else credit
        states = {(u, c) for u, c in next_states if 0 <= u <= cash and c >= 0}
        _require(0 < len(states) <= 512)
    funding = _amount(balances["Funding"], "USDT")
    _require((funding, _amount(balances["Funding"], "USDC")) in states)
    personal = cash - funding
    _require(number(observed) == bonus + personal)
    return personal


def projection(owner, history, proofs, view, observed, product, *, settled_strategy_spot):
    """Callers must derive strategy Spot separately. Do not infer it here."""
    from .s2_personal_convert import _receipt
    return replay(_receipt(), owner, history, proofs, view, observed, product,
                  settled_strategy_spot=settled_strategy_spot)


def replay(doc, owner, history, proofs, view, observed, product, *, settled_strategy_spot=0):
    from .s2_personal_convert import _verify

    with localcontext() as ctx:
        ctx.prec = 64
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        end = history["end"]
        appendix = history["personal"]
        _require({"trades", "wallets"} <= set(appendix) <= {"trades", "wallets", "paid"})
        prefix, moves = _prefix(doc, history["pages"], end)
        # Re-run the original proof against the original cutoff, including the
        # original product/owner and all routes. Do not re-seal later rows.
        _verify(doc, owner, history["start"], doc["cut"], prefix, proofs, view,
                doc["wallets"]["Spot"][0]["free"], doc["product"])
        _require(end > doc["cut"] and product["asset"] == "USDT" and product["productId"] == view.product
                 and product["autoSubscribe"] is False and not number(product["collateralAmount"])
                 and number(product["cumulativeBonusRewards"]) + number(product["cumulativeRealTimeRewards"])
                 == number(product["cumulativeTotalRewards"]))
        bonus = _bonus(appendix, doc, product, end)
        personal = _personal(doc, appendix, moves, end, observed, bonus + number(settled_strategy_spot))
        return Projection(personal,bonus)
