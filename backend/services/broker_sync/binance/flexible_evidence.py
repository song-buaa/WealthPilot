"""Owner-bound native observations. No LD valuation, principal, or formal facts."""
import base64
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from sqlalchemy import text

from .client import EARN_PREFIX, HELD_CREDIT_PATH, receipt_candidate, verify_spot_identity
from .earn import _decimal, _identity, receipt_assets
from backend.services.portfolio_history.broker_reference import _read
from backend.services.portfolio_history.daily_state import _instant, boundary
from backend.services.portfolio_history.period_estimates import owner_digest
from backend.services.portfolio_history.spot_evidence import _reference, _inventory
from backend.services.portfolio_history.spot_wallet_archive import _routes

_ASSETS = ("BTC", "USDT")
_DIRECTIONS = (("subscriptionRecord", "sourceAccount", "SUCCESS"),
               ("redemptionRecord", "destAccount", "PAID"))
_INVALID = (ValueError, KeyError, AttributeError, TypeError, ArithmeticError, OSError, IndexError)


def _require(test):
    if not test:
        raise ValueError("BINANCE_FLEXIBLE_EVIDENCE_CONFLICT")


def _ms(day):
    return int(boundary(day).timestamp()) * 1000


def _utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def _check_body(receipt, route):
    body = base64.b64decode(receipt["body_b64"], validate=True)
    _require(receipt["path"] == route and receipt["status"] == 200
             and sha256(body).hexdigest() == receipt["sha256"])
    return json.loads(body)


def _raw(bundle, key):
    envelope = bundle[key]
    body = base64.b64decode(envelope["envelope_b64"], validate=True)
    _require(sha256(body).hexdigest() == envelope["sha256"])
    result = json.loads(body)
    _require(result["owner"] == bundle["owner"])
    return result


def _sealed(bundle, native, asset="BTC"):
    earn = _raw(bundle, "earn")
    receipts = earn["receipts"]
    _require(earn["scope"] == asset+"_FLEXIBLE_ONLY" and earn["same_owner"] is True and 7 <= len(receipts) <= 102)
    _check_body(receipts[0], "/api/v3/time")
    account = _check_body(receipts[1], "/api/v3/account")
    verify_spot_identity(account, native)
    _require(asset in receipt_assets(account))
    cursor = 2
    for route in ("list", "position", "history/rewardsRecord", "history/subscriptionRecord", "history/redemptionRecord"):
        stored = earn["endpoints"][route]
        rows = []
        _require(1 <= len(stored["page_sha256"]) <= 20)
        for digest in stored["page_sha256"]:
            page = _check_body(receipts[cursor], EARN_PREFIX+route)
            _require(type(page["total"]) is int and page["total"] == stored["total"]
                     and len(page["rows"]) <= 100 and (not rows or len(rows) < page["total"])
                     and (page["rows"] or page["total"] == 0)
                     and digest == sha256(json.dumps(page, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
            rows.extend(page["rows"])
            cursor += 1
        _require(rows == stored["rows"] and len(rows) == stored["total"])
    _require(cursor == len(receipts))
    quotes = _raw(bundle, "prices")
    _require(quotes["broker"] == "binance" and quotes["symbol"] == asset+"USDT" and quotes["interval"] == "1m")
    candles = {}
    for receipt in quotes["receipts"]:
        line, = _check_body(receipt, "/api/v3/klines")
        _require(len(line) == 12 and type(line[6]) is int and line[6] == line[0]+59999
                 and _decimal(line[2]) >= _decimal(line[4]) >= _decimal(line[3]) > 0
                 and _decimal(line[5]) > 0 and type(line[8]) is int and line[8] > 0
                 and _instant(receipt.get("observed_at") or receipt.get("received_at")).timestamp()*1000 > line[6])
        day = (datetime.fromtimestamp((line[6]+1)/1000, timezone.utc) + timedelta(hours=8)).date()
        _require(day not in candles and _ms(day) == line[6]+1 and quotes["quotes"][day.isoformat()] == line)
        candles[day] = line
    _require(len(candles) == len(quotes["quotes"]))
    earn["qualification"] = "OBSERVATION_ONLY"
    return earn, candles


def _held_credit(folder, book, asset, opening_digest, start, end):
    prefix = "binance-linked-income-"+book.owner_digest+"-"+asset+"-"
    for path in sorted(Path(folder).glob(prefix+"????-??-??.json"), reverse=True):
        if date.fromisoformat(path.stem[-10:]) < end:
            continue
        wrapper = json.loads(_read(path))
        digest = sha256(wrapper["payload"].encode()).hexdigest()
        data = json.loads(wrapper["payload"])
        _require(wrapper["sha256"] == digest and data["scope"] == "SIGNED_HELD_NATIVE_CREDITS_V1"
                 and data["owner"] == book.owner_digest and data["account_ref"] == book.account_ref
                 and data["portfolio_id"] == book.portfolio_id and data["asset"] == asset)
        linkage = _raw(data, "linked")
        if linkage["source_sha256"] != opening_digest:
            continue
        market, body = linkage["receipts"]
        window = linkage["history_window_ms"]
        _require(linkage["same_owner"] is True and linkage["asset"] == asset
                 and _check_body(market, "/api/v3/time")["serverTime"] > window["endTime"])
        ledger = _check_body(body, HELD_CREDIT_PATH)
        _require(linkage["endpoints"]["assetDividend"] == ledger)
        return dict(status="TERMINAL", history_window_ms=window, data=ledger,
                    page_sha256=body["sha256"], observed_at=body["observed_at"], archive=digest)
    return None


def _credit_batches(rows, subscribed, asset, product, lower, upper, through):
    """Spot can sweep several consecutive native credits in a single AUTO.

    Group on the first following eligible Spot sweep, not provider row order,
    equal amounts alone or a business date. A mixed/ambiguous group fails closed.
    """
    autos = sorted((v for v in subscribed if v["productId"] == product and v["asset"] == asset
                    and v.get("type") == "AUTO" and v["sourceAccount"] == "SPOT"
                    and v["status"] == "SUCCESS" and v["time"] <= through), key=lambda v: v["time"])
    clocks = [v["time"] for v in autos]
    groups = {}
    for credit in sorted(rows, key=lambda v: v["divTime"]):
        stamp = credit["divTime"]
        index = bisect_right(clocks, stamp)
        groups.setdefault(index, []).append(credit)
    for index, group in groups.items():
        if not any(lower <= row["divTime"] < upper for row in group):
            continue
        first, last = group[0]["divTime"], group[-1]["divTime"]
        _require(index < len(autos) and clocks[index]-first < 86400000
                 and (not index or clocks[index-1] < first)
                 and all(v["enInfo"] in ("Savings Trial Fund", "Flexible") for v in group))
        total = sum((_decimal(v["amount"]) for v in group), Decimal(0))
        # An equally good second subscription before the next credit is ambiguous.
        stop = min(first+86400000, min((v["divTime"] for v in rows if v["divTime"] > last),
                                     default=through+1))
        candidates = [v for v in autos[index:] if v["time"] < stop and _decimal(v["amount"]) == total]
        _require(len(candidates) == 1 and candidates[0] is autos[index])
        yield group, autos[index]


def _spot_credits(result, observation, asset, lower, upper):
    """A timed native credit on Spot; a later subscription is an internal leg."""
    ref = observation.get("spot_credits")
    if not ref or ref.get("status") != "TERMINAL":
        return
    receipt = ref["data"]
    through = ref["history_window_ms"]["endTime"]
    start = ref["history_window_ms"]["startTime"]
    paid = result.get("other_product_legs", {}).get(asset)
    _require(paid and any(_instant(v["time"]).timestamp()*1000 <= start for v in paid)
             and through <= observation["history_window_ms"]["endTime"]
             and 0 < start <= through < start+7*86400000
             and type(receipt["total"]) is int and receipt["total"] == len(receipt["rows"]) < 500
             and lower <= upper and through+1 >= upper-10800000
             and _instant(ref["observed_at"]).timestamp()*1000 >= through)
    if not ref.get("archive"):
        _require(ref["page_sha256"] == sha256(json.dumps(
            receipt, sort_keys=True,separators=(",", ":")).encode()).hexdigest())
    actual = observation["endpoints"]
    position, = actual["position"]["rows"]
    subscribed = actual["history/subscriptionRecord"]["rows"]
    earned = actual["history/rewardsRecord"]["rows"]
    ids, timestamps, claims = set(), set(), []
    aliases = {}
    for row in receipt["rows"]:
        stamp = row["divTime"]
        ident = row["tranId"]
        amount = _decimal(row["amount"])
        _require(row["asset"] == asset and type(stamp) is int and start <= stamp <= through
                 and type(ident) is int and ident and ident not in ids and row["direction"] == 1
                 and type(row["direction"]) is int and amount > 0
                 and stamp not in timestamps)
        ids.add(ident)
        timestamps.add(stamp)
    for group, match in _credit_batches(receipt["rows"], subscribed, asset, position["productId"],
                                        lower, upper, through):
        for row in group:
            if not lower <= row["divTime"] < upper:
                continue
            stamp, ident, amount = row["divTime"], row["tranId"], _decimal(row["amount"])
            reference = sha256((ref["page_sha256"]+":"+str(ident)).encode()).hexdigest()
            if row["enInfo"] == "Flexible":
                # assetDividend reports the Spot delivery of the same tier reward.
                # Require an unambiguous product reward before the credit and the
                # corresponding Spot AUTO after it. Never issue a second reward.
                reward, = [v for v in earned if v["type"] == "BONUS" and v["asset"] == asset
                           and v["productId"] == position["productId"]
                           and 0 <= stamp-v["time"] < 86400000 and _decimal(v["rewards"]) == amount]
                _require(reward["time"] not in aliases)
                aliases[reward["time"]] = dict(
                    time=_utc(stamp), bonus_at=_utc(reward["time"]), auto_subscribed_at=_utc(match["time"]),
                    reference=reference, asset=asset, quantity=str(amount), additional_inventory=False)
                continue
            _require(not any(v["time"] == stamp and _decimal(v["rewards"]) == amount for v in earned))
            claims.append(dict(time=_utc(stamp), auto_subscribed_at=_utc(match["time"]),
                               reference=reference,
                               kind="OTHER_EARN_ACTIVITY_CREDIT", destination="SPOT", asset=asset,
                               quantity=str(amount), principal=False, additional_inventory=False))
    value = sum((_decimal(c["quantity"]) for c in claims), Decimal(0))
    if claims:
        result["activity"][asset].update(spot_dividends_paid=str(value), spot_dividend_legs=claims)
        result["limits"].append("SPOT_DISTRIBUTION_ONLY_OTHER_PRODUCT_OWNERSHIP_UNPROVEN")
    if aliases:
        result["activity"][asset]["spot_bonus_corroboration"] = [aliases[t] for t in sorted(aliases)]
        result["limits"].append("SPOT_FLEXIBLE_CREDIT_ALREADY_IN_BONUS")
    if claims or aliases:
        result["evidence_refs"].append(ref.get("archive") or ref["page_sha256"])


def _closed_left_window(folder, book, asset, first, signed, original_sha):
    """A separate terminal empty interval may extend history, never overwrite it."""
    prefix = "binance-flexible-coverage-"+book.owner_digest+"-"+asset+"-"
    filename = Path(folder)/(prefix+first.isoformat()+".json")
    if not filename.is_file():
        return None
    wrapper = json.loads(_read(filename))
    body = wrapper["payload"]
    digest = sha256(body.encode()).hexdigest()
    data = json.loads(body)
    _require(wrapper["sha256"] == digest and data["scope"] == "OWNER_BOUND_EARN_WINDOW_EXTENSION_V1"
             and data["owner"] == book.owner_digest and data["portfolio_id"] == book.portfolio_id
             and data["account_ref"] == book.account_ref and data["asset"] == asset)
    gap = _raw(data,"linked")
    _require(gap["same_owner"] is True and gap["asset"] == asset
             and gap["scope"] == "BOUND_MISSING_TERMINAL_DAY_ONLY"
             and gap["source_sha256"] == original_sha)
    interval = gap["history_window_ms"]
    lead = signed["history_window_ms"]
    server, paid, entered, exited = gap["receipts"]
    _require(interval["startTime"] == _ms(first)
             and interval["endTime"]+1 == _ms(first+timedelta(days=1)) == lead["startTime"]
             and _check_body(server, "/api/v3/time")["serverTime"] > interval["endTime"])
    for route, proof in zip(("history/rewardsRecord", "history/subscriptionRecord", "history/redemptionRecord"),
                            (paid,entered,exited), strict=True):
        raw = _check_body(proof, EARN_PREFIX+route)
        stored = gap["endpoints"][route]
        _require(type(raw["total"]) is int and raw["total"] == 0 and raw["rows"] == []
                 and stored["status"] == "OBSERVED_EMPTY" and stored["rows"] == [] and stored["total"] == 0
                 and stored["page_sha256"] == [sha256(json.dumps(
                     raw, sort_keys=True, separators=(",", ":")).encode()).hexdigest()]
                 and _instant(proof["observed_at"]).timestamp()*1000 > interval["endTime"])
    return digest


def _archive_assets(folder, book):
    prefix = "binance-flexible-product-"+book.owner_digest+"-"
    for path in Path(folder).glob(prefix+"*-????-??-??.json"):
        asset = path.stem[len(prefix):-11]
        if receipt_candidate("LD"+asset) == asset:
            yield asset


def _load(folder, book, native, first, asset="BTC"):
    prefix = "binance-flexible-"+book.owner_digest if asset == "BTC" else (
        "binance-flexible-product-"+book.owner_digest+"-"+asset)
    for path in sorted(Path(folder).glob(prefix+"-*.json"), reverse=True):
        if date.fromisoformat(path.stem[-10:]) < first:
            continue
        whole = _read(path)
        wrapper = json.loads(whole)
        digest = sha256(wrapper["payload"].encode()).hexdigest()
        data = json.loads(wrapper["payload"])
        _require(wrapper["sha256"] == digest and data["scope"] == "SPOT_FLEXIBLE_NATIVE_REFERENCE_V1"
                 and data["owner"] == book.owner_digest and data["account_ref"] == book.account_ref
                 and data["portfolio_id"] == book.portfolio_id)
        _require(data["asset"] == asset)
        earn, candles = _sealed(data, native, asset)
        window = earn["history_window_ms"]
        earn["sealed_source_sha256"] = sha256(whole).hexdigest()
        if window["startTime"] == _ms(first+timedelta(days=1)):
            suffix = _closed_left_window(folder,book,asset,first,earn,earn["sealed_source_sha256"])
            if suffix:
                earn["verified_prior_empty"] = dict(start_ms=_ms(first), digest=suffix)
        if (earn.get("verified_prior_empty") or
                window["startTime"] <= _ms(first) <= window["endTime"]+1):
            return earn, candles, digest, data.get("wallet_attestation")
    return None, {}, None, None


def _inspect(obs, asset, *, since, through):
    """Require a completed page set and one unconstrained native product."""
    window = obs["history_window_ms"]
    _require(obs["scope"] == asset+"_FLEXIBLE_ONLY" and not obs.get("rate_limited")
             and obs.get("qualification") == "OBSERVATION_ONLY"
             and 0 < window["startTime"] <= window["endTime"] < window["startTime"]+30*86400000
             and (window["startTime"] <= since or obs.get("verified_prior_empty", {}).get("start_ms") == since)
             and since <= through <= window["endTime"])
    pages = obs["endpoints"]
    position, = pages["position"]["rows"]
    product = position["productId"]
    _require(isinstance(product, str) and product and position["canRedeem"] is True
             and _decimal(position["collateralAmount"]) == 0)
    if "list" in pages:
        listing, = pages["list"]["rows"]
        _require(listing.get("canRedeem") is True and listing.get("status", "PURCHASING") == "PURCHASING")
    else:
        # Legacy BTC/USDT fixtures predate the product-list receipt. New
        # products must always prove a unique catalog-to-position binding.
        _require(asset in _ASSETS and product == asset+"001")
    for route in ("list", "position", "history/rewardsRecord", "history/subscriptionRecord", "history/redemptionRecord"):
        if route == "list" and route not in pages:
            continue
        page = pages[route]
        _require(page["status"] == ("OBSERVED" if page["rows"] else "OBSERVED_EMPTY")
                 and type(page["total"]) is int and page["total"] == len(page["rows"])
                 and 0 < len(page["page_sha256"]) <= 20
                 and len(set(page["page_sha256"])) == len(page["page_sha256"])
                 and all(row["asset"] == asset and (row["productId"] == product
                         or (route == "history/subscriptionRecord" and "list" in pages
                             and isinstance(row["productId"], str) and row["productId"]))
                         for row in page["rows"]))
    observed = _instant(pages["position"]["observed_at"])
    _require(abs(observed.timestamp()*1000-window["endTime"]) <= 60000)
    total = _decimal(position["totalAmount"])
    earned = _decimal(position["cumulativeRealTimeRewards"])
    bonus = _decimal(position["cumulativeBonusRewards"])
    _require(total >= earned and earned+bonus == _decimal(position["cumulativeTotalRewards"]))
    events = []
    identities = set()
    for name, wallet, status in _DIRECTIONS:
        route = "history/"+name
        for row in pages[route]["rows"]:
            key = _identity(route, row)
            _require(key and key not in identities and type(row["time"]) is int
                     and window["startTime"] <= row["time"] <= window["endTime"])
            identities.add(key)
            if row["status"] == "FAILED":
                continue
            amount = _decimal(row["amount"])
            _require(row["status"] == status and row[wallet] == "SPOT" and amount > 0)
            if name == "subscriptionRecord":
                _require(_decimal(row.get("amtFromSpot", amount)) == amount
                         and _decimal(row.get("amtFromFunding", "0")) == 0)
            if row["productId"] != product:
                # Account-level subscriptions may also contain a different
                # product of the same coin. This is an unresolved Spot debit,
                # never a movement of the sole verified Flexible position.
                events.append((row["time"], "other_product_debit", amount))
                continue
            events.append((row["time"], "subscribed" if name == "subscriptionRecord" else "redeemed", amount))
    clocks = set()
    for row in pages["history/rewardsRecord"]["rows"]:
        stamp = row["time"]
        key = row["type"], stamp
        _require(type(stamp) is int and window["startTime"] <= stamp <= window["endTime"]
                 and row["type"] in ("REALTIME", "BONUS") and key not in clocks)
        clocks.add(key)
        kind = "rewards_paid" if row["type"] == "REALTIME" else "bonus_paid"
        events.append((stamp, kind, _decimal(row["rewards"])))
    return total, earned, sorted(events), observed.isoformat()


def _bridge(observation, asset, first, last, *, with_residual=False):
    total, accrued, events, at = _inspect(observation, asset, since=first, through=max(first,last-1))
    # Historical inference is allowed only on an exactly reconstructed empty base.
    running = rewards = bonus = Decimal(0)
    for _, leg, amount in events:
        if leg == "other_product_debit":
            continue
        if leg == "bonus_paid":
            bonus += amount
            continue
        running += -amount if leg == "redeemed" else amount
        _require(running >= 0)
        if leg == "rewards_paid":
            rewards += amount
    # Rewards since the last distributed row have no individual event time.
    # Only a bounded residual of the actual cumulative counter is admissible
    # for the conditional projection; never replay it at an earlier cutoff.
    residual = accrued - rewards
    if residual:
        latest = max((stamp for stamp, kind, _ in events if kind == "rewards_paid"), default=None)
        _require(with_residual and latest is not None and
                 0 < observation["history_window_ms"]["endTime"]-latest <= 86400000
                 and Decimal(0) < residual <= rewards)
    _require(running+residual == total and bonus == _decimal(
        observation["endpoints"]["position"]["rows"][0]["cumulativeBonusRewards"]))
    return (events, at, residual) if with_residual else (events, at)


def _legs(events, lower, upper):
    values = dict.fromkeys(("subscribed", "redeemed", "rewards_paid"), Decimal(0))
    for when, kind, number in events:
        if lower <= when < upper:
            values[kind] = values.get(kind, Decimal(0)) + number
    return values


def _position(session, pid, native, book, doc, day, candles):
    from .wallet_cut import wallet_cut
    ref, meta, cut = wallet_cut(session, pid, native, book, doc, day, _reference)
    clock = _instant(ref["observed_at"])
    inventory = _inventory(meta)
    held = {receipt_candidate(key) for key, qty in inventory.items() if qty and key.startswith("LD")}
    _require(None not in held)
    assets = set(_ASSETS) | held
    _require(not any(qty and key not in assets and not receipt_candidate(key) for key, qty in inventory.items()))
    run = ref["run_id"]
    fx = meta["fx"]["USDT"]
    _require(ref.get("fx_basis") and fx["quality"] == "current")
    candle = candles.get(day)
    if candle:
        price, stamp, basis = candle[4], _utc(candle[6]), "CLOSED_1M_LAST_TRADE_WINDOW"
    elif ref.get("btc_price_reference_only"):
        quote = ref["btc_price_reference_only"]
        price, stamp, basis = quote["price"], quote["price_as_of"], "RUN_UNDERLYING_ONLY"
    else:
        trade = meta["asset_price_times"]["BTC:CRYPTO"]
        when = _instant(trade["price_as_of"])
        _require(trade["pair"] == "BTCUSDT" and clock-timedelta(minutes=5) <= when < boundary(day)
                 and abs(when-clock) <= timedelta(minutes=5))
        price, = session.execute(text(
            "SELECT current_price FROM position_snapshots WHERE run_id=:rid AND symbol='BTC:CRYPTO' "
            "AND account_id=:account AND broker='binance' AND quantity>0"),
            dict(rid=run, account=native)).scalars()
        price, stamp, basis = str(price), when.isoformat(), "RUN_LAST_TRADE"
    _require(_decimal(price) > 0)
    history = meta.get("history_query") or {}
    result = dict(run_id=run, observed_at=clock.isoformat(),
                  spot={a: str(inventory[a]) for a in _ASSETS}, earn={}, inventory={},
                  btc_price_usdt=price, price_as_of=stamp, price_basis=basis, fx_rate_cny_per_usdt=str(fx["rate"]),
                  fx_basis=ref["fx_basis"], receipts_excluded=True, execution_status=history.get("status"),
                  terminal_page=history.get("terminal_page") is True)
    if cut:
        result["wallet_cut"] = cut
    # If _reference selected the Cron corroboration, it already checked same
    # Spot inventory within one hour. Use its distinct observation timestamp.
    _require(set(ref.get("unpriced_receipts", {})) == {"LD"+asset for asset in held})
    result.update(prices_usdt={"BTC": price, "USDT": "1"},
                  price_clocks={"BTC": stamp, "USDT": clock.isoformat()},
                  price_bases={"BTC": basis, "USDT": "USDT_USD_PARITY_APPROVED"})
    for asset in sorted(assets - set(_ASSETS)):
        result["spot"][asset] = str(inventory.get(asset, 0))
        candle = candles.get((asset, day))
        if candle:
            value, at, why = candle[4], _utc(candle[6]), "CLOSED_1M_LAST_TRADE_WINDOW"
        else:
            pair = asset+"USDT"
            if inventory.get(asset):
                trade = meta["asset_price_times"][asset+":CRYPTO"]
                value, = session.execute(text(
                    "SELECT current_price FROM position_snapshots WHERE run_id=:rid AND symbol=:ticker "
                    "AND account_id=:account AND broker='binance' AND quantity>0"),
                    dict(rid=run, account=native, ticker=asset+":CRYPTO")).scalars()
                value, at, why = str(value), trade["price_as_of"], "RUN_LAST_TRADE"
            else:
                trade = meta.get("flexible_underlying_references", {}).get(asset) or {}
                _require(trade.get("qualification") == "UNDERLYING_ONLY_NOT_RECEIPT_VALUE")
                value, at, why = trade["price"], trade["price_as_of"], "RUN_UNDERLYING_ONLY"
            _require(trade["pair"] == pair and abs(_instant(at)-clock) <= timedelta(minutes=5)
                     and _instant(at) < boundary(day))
        _require(_decimal(value) > 0)
        result["prices_usdt"][asset] = value
        result["price_clocks"][asset] = at
        result["price_bases"][asset] = why
    return result, meta, inventory


def _wallet(result, partial, folder, book, begin, end):
    from backend.services.portfolio_history.spot_wallet_archive import read_reference_window

    complete = read_reference_window(folder, book, begin, end)
    if complete and complete.get("end", "") >= end.isoformat():
        result["wallet_coverage"] = "ALLOWED_ROUTES_COMPLETE_WINDOW_ONLY"
        result["wallet_terminal_date"] = end.isoformat()
        result["evidence_refs"].append(complete["evidence_sha256"])
        result["evidence_refs"].extend(complete.get("segment_refs", ()))
        return
    # The existing evening cron covers through the preceding midnight. It does
    # not certify the following day, even if its previous pages were empty.
    prior = end - timedelta(days=1)
    window = read_reference_window(folder, book, min(begin, prior-timedelta(days=1)), prior)
    result["wallet_coverage"] = "NO_VERIFIED_ROUTE_WINDOW"
    if window:
        result["wallet_coverage"] = "PRIOR_CLOSED_WINDOW_ONLY"
        result["wallet_terminal_date"] = prior.isoformat()
        result["evidence_refs"].append(window["evidence_sha256"])
        result["limits"].append("LATEST_DAY_ROUTE_TAIL_UNVERIFIED")
    if partial and partial["start"] <= begin.isoformat() < end.isoformat() <= partial["end"]:
        _require(partial["owner"] == book.owner_digest and len(partial["pages"]) == 12
                 and [(r["label"], r["path"]) for r in partial["pages"]] == [(k, p) for k, p, _ in _routes()]
                 and all(r["status"] == 200 and r["count"] == 0 and r["terminal_page"] is True
                         and r["pages"] == 1 and r["body_sha256"] == sha256(
                             b'{"total":0}' if transfer else b'[]').hexdigest()
                         for r, (_, _, transfer) in zip(partial["pages"], _routes(), strict=True)))
        result["wallet_coverage"] = "PARTIAL_HASH_ONLY_NO_RAW_BYTES"
        result["wallet_terminal_date"] = partial["end"]
        result["limits"] = [reason for reason in result["limits"] if reason != "LATEST_DAY_ROUTE_TAIL_UNVERIFIED"]


def _evidence(session, pid, native, book, period, folder, boundaries):
    if not (getattr(book, "source", None) == "BINANCE_SPOT" and book.portfolio_id == pid
            and owner_digest(pid, book.source, native, book.account_ref) == book.owner_digest):
        return None
    if boundaries is None:
        from backend.services.portfolio_history.period_inputs import _connection, _boundary_rows
        boundaries = _boundary_rows(_connection(session, pid), pid, period.start, period.end)
    start, end = period.start, period.end
    _require(start < end)
    archived, quotes, digest, partial = _load(folder, book, native, start)
    supplements = {}
    for asset in _archive_assets(folder, book):
        saved, marks, fingerprint, _ = _load(folder, book, native, start, asset)
        if saved and saved["history_window_ms"]["endTime"] >= _ms(start)-1:
            quotes.update({(asset, day): mark for day, mark in marks.items()})
            supplements[asset] = (saved, fingerprint)
    points = [_position(session, pid, native, book, document, day, quotes)
              for document, day in zip(boundaries, (start, end), strict=True)]
    opening, closing = [p[0] for p in points]
    lower, upper = _ms(start), _ms(end)
    obs = points[1][1]

    held = {receipt_candidate(code) for _, _, inventory in points
            for code, qty in inventory.items() if qty and code.startswith("LD")}
    if not held:
        return None
    _require(None not in held)
    assets = sorted(set(_ASSETS) | held)
    # Never publish a qualified subtotal as the owner's full account when
    # one candidate is unsupported. Preserve the established products' status.
    missing = [a for a in assets if not obs.get(a.lower()+"_flexible_observation")
               and a not in supplements and not (a == "BTC" and archived)]
    if missing:
        return dict(qualification="PARTIAL", principal_qualified=False, account_gain=None,
                    limits=["FLEXIBLE_BOUND_PRODUCT_OR_HISTORY_MISSING"],
                    products={a: ("IDENTITY_OR_CLOCK_UNVERIFIED" if a in missing else "EVIDENCE_OBSERVED")
                              for a in assets})
    packets = {}
    if archived:
        packets["BTC"] = (archived, digest)
    packets.update({a: supplements[a] for a in held if a in supplements})
    begin = start
    legs, unresolved = {}, {}
    for asset, (packet, _) in packets.items():
        cut = min(upper, packet["history_window_ms"]["endTime"]+1)
        events, at, unsettled = _bridge(packet, asset, lower, max(lower+1, cut), with_residual=True)
        if unsettled:
            unresolved[asset] = str(unsettled)
        legs[asset] = events, at
        if asset == "BTC":
            first_subscription = min(t for t, k, _ in events if k == "subscribed")
            activity_start = datetime.fromtimestamp(first_subscription/1000, timezone.utc).astimezone(
                timezone(timedelta(hours=8))).date()
            begin = max(start, activity_start)
    result = dict(owner_bound=True, assets=assets, qualification="CONDITIONAL_NATIVE_REFERENCE",
                  activity_start=begin.isoformat(), principal_qualified=False, external_flows=[],
                  opening=opening, closing=closing, account_gain=None,
                  evidence_refs=[v[1] for v in packets.values()], limits=[
                      "RECEIPTS_EXCLUDED_NOT_UNIT_EXCHANGE", "ASYNCHRONOUS_RUN_OBSERVATIONS",
                      "REALTIME_REWARDS_NOT_ADDED_TO_TOTAL", "OUTSIDE_SPOT_FLEXIBLE_NOT_COVERED"])
    for packet, _ in packets.values():
        if "verified_prior_empty" in packet:
            result["evidence_refs"].append(packet["verified_prior_empty"]["digest"])
            result["limits"].append("OWNER_BOUND_ADJACENT_TERMINAL_EMPTY_HISTORY_JOIN")
    if unresolved:
        result["unclocked_realtime_upper_native"] = unresolved
        result["limits"].append("UNDATED_CURRENT_ACCRUAL_EXCLUDED_FROM_HISTORICAL_RECONSTRUCTION")
        result["unclocked_bounds"] = {
            a: dict(native_min="0", native_max=amount, basis="CUMULATIVE_REALTIME_LESS_CLOCKED_CREDITS",
                    from_clock=_utc(max(ms for ms, kind, _ in legs[a][0] if kind == "rewards_paid")),
                    through=legs[a][1], principal=False, included_at_earlier_boundaries=False)
            for a, amount in unresolved.items()}
    _wallet(result, partial, folder, book, begin, end)
    for (point, meta, inventory), cutoff in zip(points, (lower, upper), strict=True):
        point.setdefault("spot", {})
        point["earn_clock"] = {}
        for asset in assets:
            point["spot"][asset] = str(inventory.get(asset, 0))
            if inventory.get("LD"+asset):
                _require(point["terminal_page"] and point["execution_status"] == "completed_empty")
                spot = meta["usdt_flexible_observation"]["spot_observation"]
                _require(_decimal(spot["free"])+_decimal(spot["locked"]) == inventory["USDT"])
            direct = meta.get(asset.lower()+"_flexible_observation")
            if direct and direct.get("endpoints", {}).get("position", {}).get("rows") is not None:
                last = direct["history_window_ms"]["endTime"]
                _require(0 < cutoff-last <= 10800000)
                _require(not direct.get("rate_limited") and direct["scope"] == asset+"_FLEXIBLE_ONLY"
                         and direct["qualification"] == "OBSERVATION_ONLY")
                if not direct["endpoints"]["position"]["rows"]:
                    _require(not inventory.get("LD"+asset) and direct["endpoints"]["position"]["status"] == "OBSERVED_EMPTY")
                    total, stamp = Decimal(0), _utc(last)
                else:
                    total, _, _, stamp = _inspect(
                        direct, asset, since=direct["history_window_ms"]["startTime"], through=last)
                    _require(_instant(stamp).timestamp()*1000 < cutoff)
            elif asset in packets and packets[asset][0]["history_window_ms"]["endTime"] >= cutoff-1:
                events, stamp = legs[asset]
                values = _legs(events, 0, cutoff)
                total = values["subscribed"]-values["redeemed"]+values["rewards_paid"]
                result["limits"].append(asset+"_RECONSTRUCTED_FROM_POST_BOUNDARY_POSITION_AND_CLOCKED_HISTORY")
            elif point is opening and not inventory.get("LD"+asset):
                # Require complete, clocked subscription history and a zero
                # principal + reward base, not merely a missing Spot row.
                later = obs[asset.lower()+"_flexible_observation"]
                last = later["history_window_ms"]["endTime"]
                position, credit, events, _ = _inspect(later, asset, since=lower, through=last)
                cash = _legs(events, lower, last+1)
                _require(all(t >= cutoff for t, _, _ in events)
                         and cash["subscribed"] - cash["redeemed"] + credit == position
                         and cash["rewards_paid"] <= credit)
                total = Decimal(0)
                stamp = "INFERRED_ZERO_FROM_PRINCIPAL_AND_REWARDS"
            else:
                raise ValueError("BINANCE_FLEXIBLE_POSITION_HISTORY_NOT_COVERED")
            _require((total > 0) == bool(inventory.get("LD"+asset)))
            if total > 0 and "prices_usdt" in point:
                _require(asset in point["prices_usdt"])
            point["earn"][asset] = str(total)
            point["earn_clock"][asset] = stamp
        point["inventory"] = {a: str(inventory.get(a, 0)+_decimal(point["earn"][a])) for a in assets}
        result["evidence_refs"].append(sha256(json.dumps(
            [point, *(meta.get(a.lower()+"_flexible_observation") for a in assets)],
            sort_keys=True, separators=(",", ":")).encode()).hexdigest())

    result["activity"] = {}
    for asset in assets:
        key = asset.lower()+"_flexible_observation"
        observation = obs.get(key)
        if not observation:
            if asset not in packets:
                raise ValueError("BINANCE_FLEXIBLE_POSITION_HISTORY_NOT_COVERED")
            observation = packets[asset][0]
        end_ms = min(upper, observation["history_window_ms"]["endTime"]+1)
        _, accrued, events, _ = _inspect(observation, asset, since=_ms(begin), through=end_ms-1)
        _require(upper-end_ms <= 3*3600000)
        current = _legs(events, _ms(begin), end_ms)
        if any(kind == "other_product_debit" for _, kind, _ in events):
            result["limits"].append("OTHER_PRODUCT_EXCLUDED_SPOT_LEG_REQUIRES_SEPARATE_BRIDGE")
            result.setdefault("other_product_legs", {})[asset] = [
                dict(time=_utc(stamp), direction="OUT", source="SPOT", quantity=str(money),
                     product_scope="OUTSIDE_BOUND_FLEXIBLE", principal="UNKNOWN")
                for stamp, kind, money in events if kind == "other_product_debit"]
        previous = Decimal(0)
        prior_obs = points[0][1].get(key)
        if prior_obs and prior_obs.get("endpoints", {}).get("position", {}).get("rows"):
            previous = _decimal(prior_obs["endpoints"]["position"]["rows"][0]["cumulativeRealTimeRewards"])
            _require(prior_obs["endpoints"]["position"]["rows"][0]["productId"] ==
                     observation["endpoints"]["position"]["rows"][0]["productId"])
        elif asset in legs:
            previous = _legs(legs[asset][0], 0, lower)["rewards_paid"]
        delta = accrued-previous if end_ms < upper else current["rewards_paid"]
        _require(delta >= 0)
        totals = current["subscribed"] - current["redeemed"] + delta
        _require(_decimal(closing["earn"][asset]) - _decimal(opening["earn"][asset]) == totals)
        result["activity"][asset] = dict(
            **{k: str(v) for k, v in current.items()},
            realtime_delta=str(delta-current["rewards_paid"]), cumulative_movement=str(delta),
            observed_through=_utc(end_ms-1))
        if result.get("other_product_legs", {}).get(asset):
            if not observation.get("spot_credits") and asset in packets:
                observation["spot_credits"] = _held_credit(folder, book, asset,
                    packets[asset][0]["sealed_source_sha256"], start, end)
            _spot_credits(result, observation, asset, lower, upper)
    result["limits"] = sorted(set(result["limits"]))
    return result


def read_evidence(session, pid, native, book, period, *, folder, boundaries=None):
    """Return conditional native evidence only; never synthesize a principal event."""
    try:
        return _evidence(session, pid, native, book, period, folder, boundaries)
    except _INVALID as exc:
        reason = str(exc) if str(exc) in {
            "BINANCE_FLEXIBLE_POSITION_HISTORY_NOT_COVERED", "BINANCE_WALLET_CUT_UNVERIFIED",
            "BINANCE_FLEXIBLE_BOUNDARY_OBSERVATION_MISSING", "BINANCE_BOUNDARY_ACCOUNT_UNVERIFIED"} else (
            "ENDPOINT_CLOCK_OWNER_PRODUCT_OR_LEDGER_UNVERIFIED")
        return dict(qualification="PARTIAL", principal_qualified=False, account_gain=None,
                    limits=[reason])
