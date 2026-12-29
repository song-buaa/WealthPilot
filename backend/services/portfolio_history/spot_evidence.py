"""Bound, native Spot/Earn observations. Never an account NAV or principal posting."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException
import json

from sqlalchemy import text

from backend.services.broker_sync.binance.earn import _decimal, _identity, public_observation
from .daily_state import _instant, boundary
from .period_estimates import owner_digest


def _inventory(meta):
    if meta.get("source") != "binance_spot_account" or meta.get("source_completeness") != "SPOT_RESPONSE_ONLY":
        raise ValueError("SPOT_RESPONSE_REQUIRED")
    balances = {}
    for row in meta["balance_inventory"]:
        asset = row["asset"]
        qty = _decimal(row["free"]) + _decimal(row["locked"])
        if not isinstance(asset, str) or asset in balances or qty != _decimal(row["quantity"]):
            raise ValueError("SPOT_BALANCE_CONFLICT")
        balances[asset] = qty
    if not {"USDT", "BTC"} <= balances.keys():
        raise ValueError("SPOT_CORE_MISSING")
    return balances


def _earn(run_id, meta, cutoff):
    obs = meta.get("usdt_flexible_observation") or {}
    if obs.get("scope") != "USDT_FLEXIBLE_ONLY" or obs.get("qualification") != "OBSERVATION_ONLY":
        return None
    position = obs["endpoints"]["position"]
    if (not isinstance(position.get("rows"), list) or position.get("total") != len(position["rows"])
            or position.get("identity_coverage") != "UNIQUE_OBSERVED"
            or any(r.get("asset") != "USDT" for r in position["rows"])):
        return None
    result = public_observation(obs)
    page = result["endpoints"]["position"]
    at = _instant(page.get("observed_at"))
    spot = result.get("spot_usdt")
    if (not at or not cutoff-timedelta(days=1) <= at < cutoff
            or page["status"] not in {"OBSERVED", "OBSERVED_EMPTY"}
            or not spot or result.get("earn_native_total") is None):
        return None
    return dict(run_id=run_id, observed_at=at.isoformat(),
                spot_usdt=str(_decimal(spot["free"]) + _decimal(spot["locked"])),
                earn_usdt=result["earn_native_total"],
                collateral_usdt=result["earn_collateral_total"],
                qualification="ASYNCHRONOUS_USDT_OBSERVATION_ONLY")


def _adjacent_earn(session, pid, native, balances, cutoff, finish):
    # An analysis Run has no separate Earn page. Expose the nearest earlier
    # corroboration on its OWN clock, never as a replacement B-1 or asset mark.
    row = session.execute(text(
        "SELECT id,context_json,finished_at FROM position_snapshot_runs WHERE portfolio_id=:pid "
        "AND account_id=:account AND broker='binance' AND sync_source='api' AND status='success' "
        "AND finished_at<:finish AND finished_at>=:earliest AND triggered_by='cron' "
        "ORDER BY finished_at DESC,id DESC LIMIT 1"),
        dict(pid=pid, account=native, finish=finish, earliest=finish-timedelta(hours=1))).first()
    if row:
        other = json.loads(row[1])
        if _inventory(other) == balances:
            finish_utc = datetime.fromisoformat(row[2]).replace(tzinfo=timezone.utc)
            stamp = _instant(other.get("account_response_at"))
            if stamp and cutoff-timedelta(days=1) <= stamp <= finish_utc:
                earn = _earn(row[0], other, min(cutoff, finish_utc + timedelta(microseconds=1)))
                if earn is not None and _decimal(earn["spot_usdt"]) == balances["USDT"]:
                    return earn, other
    return None, None


def _reference(session, pid, native, book, document, day):
    if not document:
        return None
    group, = [s for s in document["payload"]["sources"] if s["source"] == "BINANCE_SPOT"]
    account, = group["accounts"]
    prefix, _, token = (account.get("source_ref") or "").rpartition(":")
    if (account["account_ref"] != book.account_ref or account["source"] != "binance_spot_account"
            or prefix != "position-sync-run"
            or not token.isdecimal() or len(token) > 18):
        return None
    row = session.execute(text(
        "SELECT finished_at,context_json FROM position_snapshot_runs WHERE id=:id AND portfolio_id=:pid "
        "AND account_id=:account AND broker='binance' AND sync_source='api' AND status='success'"),
        dict(id=int(token), pid=pid, account=native)).first()
    if not row:
        return None
    finish = datetime.fromisoformat(row[0])
    finish = finish.astimezone(timezone.utc) if finish.tzinfo else finish.replace(tzinfo=timezone.utc)
    meta = json.loads(row[1])
    when = _instant(meta.get("account_response_at"))
    cutoff = boundary(day)
    if not when or not cutoff-timedelta(days=1) <= when <= finish < cutoff:
        return None
    balances = _inventory(meta)
    # Missing Earn evidence never means a zero balance, even in a Spot-only Run.
    earn = _earn(int(token), meta, cutoff)
    result = dict(run_id=int(token), observed_at=when.isoformat(),
                  spot_usdt=str(balances["USDT"]), spot_btc=str(balances["BTC"]),
                  unpriced_receipts={a: str(balances[a]) for a in sorted(balances) if a.startswith("LD") and balances[a]},
                  earn_observation=earn, spot_usdt_plus_earn_reference=None,
                  btc_execution_query=(meta.get("history_query") or {}).get("status"))
    if "binance_valuation" in meta:
        # The paired Spot/Flexible bridge excludes USD-M even when both
        # balances are known. Never substitute that narrower result for NAV.
        result["registered_wallets_observed"] = True
    activity_meta = meta
    if "usdt_flexible_observation" not in meta and result["unpriced_receipts"]:
        result["prior_earn_observation"], activity_meta = _adjacent_earn(
            session, pid, native, balances, cutoff, finish.replace(tzinfo=None))
    if earn and _decimal(earn["spot_usdt"]) == balances["USDT"]:
        result["spot_usdt_plus_earn_reference"] = str(balances["USDT"] + _decimal(earn["earn_usdt"]))
    quote_fx = (meta.get("fx") or {}).get("USDT") or {}
    fetched = _instant(quote_fx.get("fetched_at"))
    if (fetched and fetched < cutoff and quote_fx.get("quality") in {"current", "stale"}
            and quote_fx.get("convention") == "USDT_USD_PARITY_APPROVED"
            and day-timedelta(days=7) <= datetime.fromisoformat(quote_fx["rate_date"]).date() < day
            and _decimal(str(quote_fx.get("rate"))) > 0):
        result["spot_usdt_only_cny"] = str(balances["USDT"] * _decimal(str(quote_fx["rate"])))
        result["fx_basis"] = {"rate_date": quote_fx["rate_date"], "fetched_at": fetched.isoformat(),
                              "convention": "USDT_USD_PARITY_APPROVED"}

    quote = meta.get("btc_underlying_reference") or {}
    stamp = _instant(quote.get("price_as_of"))
    if (balances.get("LDBTC") and quote.get("pair") == "BTCUSDT" and stamp
            and quote.get("qualification") == "UNDERLYING_ONLY_NOT_RECEIPT_VALUE"
            and when-timedelta(minutes=5) <= stamp <= finish and _decimal(quote.get("price")) > 0):
        result["btc_price_reference_only"] = dict(pair="BTCUSDT", price=quote["price"], price_as_of=stamp.isoformat())
    return result, activity_meta


def _transfers(meta, start, end):
    observation = meta.get("usdt_flexible_observation") or {}
    pages = observation.get("endpoints", {})
    window = observation.get("history_window_ms") or {}
    if (observation.get("scope") != "USDT_FLEXIBLE_ONLY" or observation.get("qualification") != "OBSERVATION_ONLY"
            or not window or not window["startTime"] <= start <= end <= window["endTime"]):
        return None
    totals = {}
    for route, wallet, status in (("subscriptionRecord", "sourceAccount", "SUCCESS"),
                                  ("redemptionRecord", "destAccount", "PAID")):
        page = pages.get("history/" + route, {})
        rows = page.get("rows")
        if (page.get("status") not in {"OBSERVED", "OBSERVED_EMPTY"} or not isinstance(rows, list)
                or page.get("total") != len(rows) or page.get("identity_coverage") != "UNIQUE_OBSERVED"):
            return None
        total = Decimal(0)
        seen = set()
        for item in rows:
            identity = _identity("history/" + route, item)
            if not identity or identity in seen or type(item.get("time")) is not int:
                return None
            seen.add(identity)
            if not start <= item["time"] <= end or item.get("status") == "FAILED":
                continue
            if item["asset"] != "USDT" or item["status"] != status or item.get(wallet) != "SPOT":
                return None
            amount = _decimal(item["amount"])
            if route == "subscriptionRecord" and (
                    _decimal(item.get("amtFromSpot", amount)) != amount
                    or _decimal(item.get("amtFromFunding", "0")) != 0):
                return None
            total += amount
        totals[route] = total
    return dict(qualification="OBSERVED_INTERNAL_LEGS_ONLY", currency="USDT", start_ms=start, end_ms=end,
                subscribed=str(totals["subscriptionRecord"]), redeemed=str(totals["redemptionRecord"]),
                external_principal=None)


def wallet_reference(session, pid, native, book, period, *, boundaries=None):
    """Separate the bounded approved pocket from unverified claims/other owners."""
    if (getattr(book, "source", None) != "BINANCE_SPOT" or getattr(book, "portfolio_id", None) != pid
            or getattr(book, "owner_digest", None) != owner_digest(pid, book.source, native, book.account_ref)):
        return None
    if boundaries is None:
        from .period_inputs import _boundary_rows, _connection
        boundaries = _boundary_rows(_connection(session, pid), pid, period.start, period.end)
    result = {}
    closing_meta = None
    for label, doc, day in zip(("opening", "closing"), boundaries, (period.start, period.end), strict=True):
        try:
            pair = _reference(session, pid, native, book, doc, day)
            if pair:
                result[label], meta = pair
                if label == "closing":
                    closing_meta = meta
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, DecimalException):
            continue
    if not any(v["unpriced_receipts"] for v in result.values()):
        return None
    result.update(qualification="PARTIAL_NATIVE_OBSERVATIONS_ONLY", currency="USDT",
                  account_gain=None, external_principal=None, earn_income=None,
                  limits=["LD_RECEIPTS_EXCLUDED_NO_DUPLICATE_EARN", "BTC_EARN_POSITION_UNVERIFIED",
                          "USDT_EARN_NOT_TRADE_AVAILABLE", "FUTURES_OWNER_SETTLEMENT_UNVERIFIED",
                          "FUNDING_AND_WALLET_COVERAGE_UNPROVEN"])
    if closing_meta:
        try:
            window = (closing_meta.get("usdt_flexible_observation") or {}).get("history_window_ms") or {}
            start = int(boundary(period.start).timestamp()) * 1000
            end = min(window["endTime"], int(boundary(period.end).timestamp()) * 1000-1)
            activity = _transfers(closing_meta, start, end)
            if activity:
                scope = result["closing"]
                earlier = scope.get("prior_earn_observation")
                activity["observed_run_id"] = earlier["run_id"] if earlier else scope["run_id"]
                activity["coverage"] = "HISTORY_OBSERVATION_THROUGH_PROVIDER_CUTOFF_ONLY"
            result["internal_activity"] = activity
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, DecimalException):
            result["internal_activity"] = None
    return result
