"""Owner-bound native observations. No LD valuation, principal, or formal facts."""
import base64
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from sqlalchemy import text

from .client import EARN_PREFIX, verify_spot_identity
from .earn import _decimal, _identity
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


def _sealed(bundle, native):
    earn = _raw(bundle, "earn")
    receipts = earn["receipts"]
    _require(earn["scope"] == "BTC_FLEXIBLE_ONLY" and earn["same_owner"] is True and len(receipts) == 7)
    _check_body(receipts[0], "/api/v3/time")
    verify_spot_identity(_check_body(receipts[1], "/api/v3/account"), native)
    for i, route in enumerate(("list", "position", "history/rewardsRecord", "history/subscriptionRecord",
                               "history/redemptionRecord"), 2):
        data = _check_body(receipts[i], EARN_PREFIX + route)
        stored = earn["endpoints"][route]
        # Approved historical retrieval was exactly one terminal page each.
        _require(data["rows"] == stored["rows"] and len(data["rows"]) == data["total"] == stored["total"]
                 and 0 <= data["total"] <= 100 and len(stored["page_sha256"]) == 1)
    quotes = _raw(bundle, "prices")
    _require(quotes["broker"] == "binance" and quotes["symbol"] == "BTCUSDT" and quotes["interval"] == "1m")
    candles = {}
    for receipt in quotes["receipts"]:
        line, = _check_body(receipt, "/api/v3/klines")
        _require(len(line) == 12 and type(line[6]) is int and line[6] == line[0]+59999
                 and _decimal(line[2]) >= _decimal(line[4]) >= _decimal(line[3]) > 0
                 and _decimal(line[5]) > 0 and type(line[8]) is int and line[8] > 0
                 and _instant(receipt["observed_at"]).timestamp()*1000 > line[6])
        day = (datetime.fromtimestamp((line[6]+1)/1000, timezone.utc) + timedelta(hours=8)).date()
        _require(day not in candles and _ms(day) == line[6]+1 and quotes["quotes"][day.isoformat()] == line)
        candles[day] = line
    _require(len(candles) == len(quotes["quotes"]))
    earn["qualification"] = "OBSERVATION_ONLY"
    return earn, candles


def _load(folder, book, native, first):
    for path in sorted(Path(folder).glob(f"binance-flexible-{book.owner_digest}-*.json"), reverse=True):
        if date.fromisoformat(path.stem[-10:]) < first:
            continue
        wrapper = json.loads(_read(path))
        digest = sha256(wrapper["payload"].encode()).hexdigest()
        data = json.loads(wrapper["payload"])
        _require(wrapper["sha256"] == digest and data["scope"] == "SPOT_FLEXIBLE_NATIVE_REFERENCE_V1"
                 and data["owner"] == book.owner_digest and data["account_ref"] == book.account_ref
                 and data["portfolio_id"] == book.portfolio_id)
        earn, candles = _sealed(data, native)
        window = earn["history_window_ms"]
        if window["startTime"] <= _ms(first) and window["endTime"] >= _ms(first)-1:
            return earn, candles, digest, data.get("wallet_attestation")
    return None, {}, None, None


def _inspect(obs, asset, *, since, through):
    """Require a completed page set and one unconstrained native product."""
    window = obs["history_window_ms"]
    _require(obs["scope"] == asset+"_FLEXIBLE_ONLY" and not obs.get("rate_limited")
             and obs.get("qualification") == "OBSERVATION_ONLY"
             and 0 < window["startTime"] <= since <= through <= window["endTime"] < window["startTime"]+30*86400000)
    pages = obs["endpoints"]
    for route in ("position", "history/rewardsRecord", "history/subscriptionRecord", "history/redemptionRecord"):
        page = pages[route]
        _require(page["status"] == ("OBSERVED" if page["rows"] else "OBSERVED_EMPTY")
                 and page["total"] == len(page["rows"]) and page["page_sha256"]
                 and all(row["asset"] == asset and row["productId"] == asset+"001" for row in page["rows"]))
    position, = pages["position"]["rows"]
    _require(position["canRedeem"] is True and _decimal(position["collateralAmount"]) == 0
             and _decimal(position["cumulativeBonusRewards"]) == 0)
    observed = _instant(pages["position"]["observed_at"])
    _require(abs(observed.timestamp()*1000-window["endTime"]) <= 60000)
    total = _decimal(position["totalAmount"])
    earned = _decimal(position["cumulativeRealTimeRewards"])
    _require(total >= earned == _decimal(position["cumulativeTotalRewards"]))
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
            events.append((row["time"], "subscribed" if name == "subscriptionRecord" else "redeemed", amount))
    clocks = set()
    for row in pages["history/rewardsRecord"]["rows"]:
        stamp = row["time"]
        _require(type(stamp) is int and window["startTime"] <= stamp <= window["endTime"]
                 and row["type"] == "REALTIME" and stamp not in clocks)
        clocks.add(stamp)
        events.append((stamp, "rewards_paid", _decimal(row["rewards"])))
    return total, earned, sorted(events), observed.isoformat()


def _bridge(observation, asset, first, last):
    total, accrued, events, at = _inspect(observation, asset, since=first, through=last-1)
    # Historical inference is allowed only on an exactly reconstructed empty base.
    running = rewards = Decimal(0)
    for _, leg, amount in events:
        running += -amount if leg == "redeemed" else amount
        _require(running >= 0)
        if leg == "rewards_paid":
            rewards += amount
    _require(running == total and rewards == accrued)
    return events, at


def _legs(events, lower, upper):
    values = dict.fromkeys(("subscribed", "redeemed", "rewards_paid"), Decimal(0))
    for when, kind, number in events:
        if lower <= when < upper:
            values[kind] += number
    return values


def _position(session, pid, native, book, doc, day, candles):
    ref, meta = _reference(session, pid, native, book, doc, day)
    clock = _instant(ref["observed_at"])
    inventory = _inventory(meta)
    _require(not any(qty and key not in {"BTC", "USDT", "LDBTC", "LDUSDT"} for key, qty in inventory.items()))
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
    # If _reference selected the Cron corroboration, it already checked same
    # Spot inventory within one hour. Use its distinct observation timestamp.
    _require(set(ref.get("unpriced_receipts", {})) == {k for k in ("LDBTC","LDUSDT") if inventory.get(k)})
    return result, meta, inventory


def _wallet(result, partial, folder, book, begin, end):
    from backend.services.portfolio_history.spot_wallet_archive import read_wallet_window

    # The existing evening cron covers through the preceding midnight. It does
    # not certify the following day, even if its previous pages were empty.
    prior = end - timedelta(days=1)
    window = read_wallet_window(folder, book, min(begin, prior-timedelta(days=1)), prior)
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
    points = [_position(session, pid, native, book, document, day, quotes)
              for document, day in zip(boundaries, (start, end), strict=True)]
    opening, closing = [p[0] for p in points]
    lower, upper = _ms(start), _ms(end)
    obs = points[1][1]

    btc = obs.get("btc_flexible_observation") or archived
    if not points[1][2].get("LDBTC") or not points[1][2].get("LDUSDT"):
        return None
    if not btc or obs.get("btc_flexible_observation", {}).get("qualification") == "UNKNOWN":
        return dict(qualification="PARTIAL", principal_qualified=False, account_gain=None,
                    limits=["BTC_FLEXIBLE_BOUND_POSITION_OR_CLOCKED_HISTORY_MISSING"])
    usdt = obs["usdt_flexible_observation"]
    if archived:
        # Only the authorized historical packet may reconstruct earlier clocks.
        cut = min(upper, archived["history_window_ms"]["endTime"]+1)
        archived_events, as_of = _bridge(archived, "BTC", lower, cut)
        first_subscription = min(t for t, k, _ in archived_events if k == "subscribed")
        activity_start = datetime.fromtimestamp(first_subscription / 1000, timezone.utc).astimezone(
            timezone(timedelta(hours=8))).date()
        begin = max(start, activity_start)
    else:
        # For subsequent natural observations the two direct positions suffice.
        # Do not assume the first line in a sliding history was the first ever.
        begin = activity_start = start
        first_subscription = None
        archived_events = []
    if btc is archived:
        _require(upper <= archived["history_window_ms"]["endTime"]+1)
    result = dict(owner_bound=True, qualification="CONDITIONAL_NATIVE_REFERENCE",
                  activity_start=begin.isoformat(), principal_qualified=False, external_flows=[],
                  opening=opening, closing=closing, account_gain=None,
                  evidence_refs=[digest] if digest else [], limits=[
                      "RECEIPTS_EXCLUDED_NOT_UNIT_EXCHANGE", "ASYNCHRONOUS_RUN_OBSERVATIONS",
                      "REALTIME_REWARDS_NOT_ADDED_TO_TOTAL", "OUTSIDE_SPOT_FLEXIBLE_NOT_COVERED"])
    _wallet(result, partial, folder, book, begin, end)
    for point, meta, inventory in points:
        point["earn_clock"] = {}
        cutoff = boundary(start if point is opening else end)
        if first_subscription and cutoff.timestamp()*1000 <= first_subscription:
            _require(not inventory.get("LDBTC") and not inventory.get("LDUSDT"))
            _require(not any(meta.get(a.lower()+"_flexible_observation", {}).get("endpoints", {})
                             .get("position", {}).get("rows") for a in _ASSETS))
            point["earn"] = dict.fromkeys(_ASSETS, "0")
            point["earn_clock"] = dict.fromkeys(_ASSETS, "INFERRED_ZERO_FROM_PRINCIPAL_AND_REWARDS")
        else:
            _require(inventory.get("LDBTC") and inventory.get("LDUSDT") and point["terminal_page"]
                     and point["execution_status"] == "completed_empty")
            spot = meta["usdt_flexible_observation"]["spot_observation"]
            _require(_decimal(spot["free"])+_decimal(spot["locked"]) == inventory["USDT"])
            for asset in _ASSETS:
                direct = meta.get(asset.lower()+"_flexible_observation")
                if direct:
                    last = direct["history_window_ms"]["endTime"]
                    _require(0 < int(cutoff.timestamp()*1000) - last <= 10800000)
                    total, _, _, stamp = _inspect(
                        direct, asset, since=direct["history_window_ms"]["startTime"], through=last)
                    _require(_instant(stamp) < cutoff)
                else:
                    _require(asset == "BTC" and archived
                             and archived["history_window_ms"]["endTime"] >= cutoff.timestamp()*1000-1)
                    legs = _legs(archived_events, 0, int(cutoff.timestamp()*1000))
                    total = legs["subscribed"]-legs["redeemed"]+legs["rewards_paid"]
                    stamp = as_of
                    result["limits"].append("BTC_RECONSTRUCTED_FROM_POST_BOUNDARY_POSITION_AND_CLOCKED_HISTORY")
                point["earn"][asset] = str(total)
                point["earn_clock"][asset] = stamp
        point["inventory"] = {a: str(inventory[a]+_decimal(point["earn"][a])) for a in _ASSETS}
        result["evidence_refs"].append(sha256(json.dumps(
            [point, meta.get("btc_flexible_observation"), meta.get("usdt_flexible_observation")],
            sort_keys=True, separators=(",", ":")).encode()).hexdigest())

    result["activity"] = {}
    for asset, observation in (("BTC", btc), ("USDT", usdt)):
        end_ms = min(upper, observation["history_window_ms"]["endTime"]+1)
        _, accrued, events, _ = _inspect(observation, asset, since=_ms(begin), through=end_ms-1)
        _require(upper-end_ms <= 3*3600000)
        current = _legs(events, _ms(begin), end_ms)
        previous = Decimal(0)
        prior_obs = points[0][1].get(asset.lower()+"_flexible_observation")
        if start >= activity_start and prior_obs:
            previous = _decimal(prior_obs["endpoints"]["position"]["rows"][0]["cumulativeRealTimeRewards"])
        elif start >= activity_start:
            previous = _legs(events, 0, lower)["rewards_paid"]
        delta = accrued-previous if end_ms < upper else current["rewards_paid"]
        _require(delta >= 0)
        # Booked real-time cash and the remaining change in cumulative rewards
        # are separate legs of ONE native balance increase, not two rewards.
        totals = current["subscribed"] - current["redeemed"] + delta
        _require(_decimal(closing["earn"][asset]) - _decimal(opening["earn"][asset]) == totals)
        result["activity"][asset] = dict(
            **{k: str(v) for k, v in current.items()},
            realtime_delta=str(delta-current["rewards_paid"]), cumulative_movement=str(delta),
            observed_through=_utc(end_ms-1))
    result["limits"] = sorted(set(result["limits"]))
    return result


def read_evidence(session, pid, native, book, period, *, folder, boundaries=None):
    """Return conditional native evidence only; never synthesize a principal event."""
    try:
        return _evidence(session, pid, native, book, period, folder, boundaries)
    except _INVALID:
        return dict(qualification="PARTIAL", principal_qualified=False, account_gain=None,
                    limits=["ENDPOINT_CLOCK_OWNER_PRODUCT_OR_LEDGER_UNVERIFIED"])
