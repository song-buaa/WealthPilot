"""Bound USDT Flexible read-only observations, outside Spot cash and formal facts."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from threading import Lock

_QUOTE_LOCK = Lock()

from . import valid_asset_code
from .client import EARN_PREFIX, receipt_candidate, verify_spot_identity


def _decimal(value):
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ValueError("BINANCE_EARN_RESPONSE_INVALID")
    try:
        result = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("BINANCE_EARN_RESPONSE_INVALID") from None
    if not result.is_finite() or result < 0:
        raise ValueError("BINANCE_EARN_RESPONSE_INVALID")
    return result


def _identity(endpoint, row):
    product = row.get("productId") or row.get("projectId")
    if not isinstance(product, str) or not product:
        return None
    if endpoint in {"list", "position"}:
        identity = product
    elif endpoint == "history/subscriptionRecord":
        identity = row.get("purchaseId")
    elif endpoint == "history/redemptionRecord":
        identity = row.get("redeemId")
    else:
        identity = row.get("rewardId")
    if identity is None or isinstance(identity, bool) or not isinstance(identity, (str, int)) or not str(identity):
        return None
    return (endpoint, str(product or ""), str(identity))


def can_trace_payout(row):
    try:
        return (row.get("canRedeem") is True and _decimal(row["totalAmount"]) > 0
                and _decimal(row["collateralAmount"]) == 0)
    except (KeyError, ValueError):
        return False


def successful_spot_subscription(row, asset):
    """A native subscription fully funded from this Spot wallet."""
    if not (isinstance(row, dict) and row.get("asset") == asset and row.get("status") == "SUCCESS"
            and row.get("sourceAccount") == "SPOT" and type(row.get("time")) is int
            and _identity("history/subscriptionRecord", row) and isinstance(row.get("productId"), str)
            and row["productId"]):
        return False
    try:
        amount = _decimal(row["amount"])
        return (amount > 0 and _decimal(row.get("amtFromSpot", amount)) == amount
                and _decimal(row.get("amtFromFunding", "0")) == 0)
    except (ValueError, KeyError):
        return False


def receipt_assets(account):
    found = set()
    rows = account.get("balances")
    for row in rows if isinstance(rows, list) else ():
        asset = receipt_candidate(row.get("asset")) if isinstance(row, dict) else None
        if not asset:
            continue
        try:
            held = _decimal(row["free"]) + _decimal(row["locked"])
        except (KeyError, ValueError):
            # Leave the original account validator in charge of malformed rows.
            return frozenset()
        if held:
            if asset in found:
                return frozenset()
            found.add(asset)
    return frozenset(found)


def _page(client, endpoint, params, *, asset="USDT"):
    if asset not in ("USDT", "BTC") and asset not in getattr(client, "held_flexible_candidates", ()):
        raise ValueError("BINANCE_EARN_SCOPE_INVALID")
    rows, digests = [], []
    identities = set()
    identity_unverified = False
    previous_unidentified = set()
    expected = None
    for current in range(1, 21):
        result = client.get(EARN_PREFIX + endpoint, {**params, "asset": asset, "current": current, "size": 100})
        if not isinstance(result, dict) or type(result.get("total")) is not int or not isinstance(result.get("rows"), list):
            raise ValueError("BINANCE_EARN_RESPONSE_INVALID")
        if expected is None:
            expected = result["total"]
        if expected != result["total"] or expected < 0 or len(result["rows"]) > 100:
            raise ValueError("BINANCE_EARN_PAGE_CONFLICT")
        unidentified_page = set()
        for row in result["rows"]:
            if not isinstance(row, dict) or row.get("asset") != asset:
                raise ValueError("BINANCE_EARN_SCOPE_INVALID")
            identity = _identity(endpoint, row)
            if identity is None:
                identity_unverified = True
                fingerprint = json.dumps(row, sort_keys=True, separators=(",", ":"))
                if fingerprint in previous_unidentified or (asset not in ("BTC", "USDT") and fingerprint in unidentified_page):
                    raise ValueError("BINANCE_EARN_PAGE_CONFLICT")
                unidentified_page.add(fingerprint)
            elif identity in identities:
                raise ValueError("BINANCE_EARN_PAGE_CONFLICT")
            else:
                identities.add(identity)
        previous_unidentified.update(unidentified_page)
        digest = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if digest in digests:
            raise ValueError("BINANCE_EARN_PAGE_CONFLICT")
        digests.append(digest)
        rows.extend(result["rows"])
        if len(rows) == expected:
            if identity_unverified and endpoint != "history/rewardsRecord":
                raise ValueError("BINANCE_EARN_IDENTITY_UNVERIFIED")
            return {"status": "OBSERVED_EMPTY" if not rows else "OBSERVED", "rows": rows, "total": expected,
                    "page_sha256": digests, "identity_coverage": "UNVERIFIED" if identity_unverified else "UNIQUE_OBSERVED",
                    "observed_at": datetime.now(timezone.utc).isoformat()}
        if len(rows) > expected or not result["rows"]:
            raise ValueError("BINANCE_EARN_PAGE_CONFLICT")
    raise ValueError("BINANCE_EARN_PAGE_LIMIT")


def _observed_page(client, endpoint, params):
    try:
        return _page(client, endpoint, params)
    except ValueError as exc:
        if str(exc) != "BINANCE_EARN_PAGE_CONFLICT":
            raise
    # One bounded retry uses the identical fixed cutoff, never a moving window.
    return _page(client, endpoint, params)


def collect(client, *, start_ms=None, end_ms=None):
    """Use the same signed transport and confirm the existing account on every read.

    The data is a bounded observation, never a principal or cash mutation.
    A successful terminal empty page is different from a failed query.
    """
    endpoints = ("list", "position", "history/rewardsRecord", "history/subscriptionRecord", "history/redemptionRecord")
    try:
        client.server_time()
        spot_response = client.get("/api/v3/account", {"omitZeroBalances": "false"})
        verify_spot_identity(spot_response, client.config.account_id)
    except ValueError as exc:
        reason = str(exc)
        return {"scope": "USDT_FLEXIBLE_ONLY", "qualification": "UNKNOWN", "source_time": None,
                "history_window_ms": None, "rate_limited": reason == "BINANCE_RATE_LIMITED",
                "retry_after_seconds": client.retry_after if reason == "BINANCE_RATE_LIMITED" else None,
                "endpoints": {endpoint: {"status": "UNKNOWN", "reason": reason, "rows": None}
                              for endpoint in endpoints}}
    dynamic_end = end_ms is None
    dynamic_start = start_ms is None
    end_ms = client.exchange_time_ms() if dynamic_end else end_ms
    start_ms = end_ms - 30 * 86400000 + 1 if dynamic_start else start_ms
    if type(start_ms) is not int or type(end_ms) is not int or not 0 < start_ms <= end_ms < start_ms + 30 * 86400000:
        raise ValueError("BINANCE_EARN_WINDOW_INVALID")
    window = {"startTime": start_ms, "endTime": end_ms}
    queries = {"list": {}, "position": {}, "history/rewardsRecord": {**window, "type": "ALL"},
               "history/subscriptionRecord": window, "history/redemptionRecord": window}
    spot = spot_reference(spot_response)
    result = {"scope": "USDT_FLEXIBLE_ONLY", "history_window_ms": window, "source_time": None,
              "spot_observation": spot,
              "qualification": "OBSERVATION_ONLY", "endpoints": {}}
    for endpoint, params in queries.items():
        if endpoint == "history/rewardsRecord" and dynamic_end:
            # Freeze one cutoff after the position observation; all three
            # histories use it, including any bounded retry.
            cutoff = client.exchange_time_ms()
            first = cutoff - 30 * 86400000 + 1 if dynamic_start else start_ms
            if not 0 < first <= cutoff < first + 30 * 86400000:
                raise ValueError("BINANCE_EARN_WINDOW_INVALID")
            window.update(startTime=first, endTime=cutoff)
            for name in queries:
                if name.startswith("history/"):
                    queries[name].update(window)
        try:
            page = _observed_page(client, endpoint, params)
            if endpoint in {"list", "position"}:
                qualified = _qualify_inventory_page(endpoint, page)
                # Preserve provider rows in the source receipt; the public
                # projection applies the same field validation.
                page = {**qualified, "rows": page["rows"]}
            result["endpoints"][endpoint] = page
        except ValueError as exc:
            result["endpoints"][endpoint] = {"status": "UNKNOWN", "reason": str(exc), "rows": None}
            if str(exc) == "BINANCE_RATE_LIMITED":
                break
    for endpoint in queries.keys() - result["endpoints"].keys():
        result["endpoints"][endpoint] = {"status": "UNKNOWN", "reason": "BINANCE_RATE_LIMITED", "rows": None}
    result["rate_limited"] = any(page.get("reason") == "BINANCE_RATE_LIMITED" for page in result["endpoints"].values())
    result["retry_after_seconds"] = client.retry_after if result["rate_limited"] else None
    return result


def collect_product(client, usdt, asset):
    """Separate native receipt under the existing owner-bound cron.

    Do not repeat identity/time GETs, fetch a quota, or mingle Earn projections.
    """
    if (usdt.get("qualification") != "OBSERVATION_ONLY" or usdt.get("rate_limited")
            or usdt.get("scope") != "USDT_FLEXIBLE_ONLY"):
        raise ValueError("BINANCE_EARN_IDENTITY_UNVERIFIED")
    endpoints = {}
    for route in ("list", "position"):
        endpoints[route] = _page(client, route, {}, asset=asset)
    if asset not in ("BTC", "USDT"):
        listed = endpoints["list"]["rows"]
        owned = endpoints["position"]["rows"]
        if (len(listed) != 1 or len(owned) != 1 or not owned[0].get("productId")
                or listed[0].get("productId") != owned[0]["productId"]):
            raise ValueError("BINANCE_EARN_PRODUCT_UNBOUND")
    end = client.exchange_time_ms()
    window = {"startTime": end - 30*86400000 + 1, "endTime": end}
    for route in ("history/rewardsRecord", "history/subscriptionRecord", "history/redemptionRecord"):
        params = {**window, "type": "ALL"} if route == "history/rewardsRecord" else window
        endpoints[route] = _page(client, route, params, asset=asset)
    receipt = dict(scope=asset+"_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
                   history_window_ms=window, endpoints=endpoints)
    if isinstance(getattr(client, "_linked_payouts", None), dict) and asset in client._linked_payouts:
        from .client import HELD_CREDIT_PATH
        start, end = client._linked_payouts[asset]
        since = max(start, end - 7*86400000+1)
        params = dict(asset=asset, startTime=since, endTime=end, limit=500)
        try:
            data = client.get(HELD_CREDIT_PATH, params)
            receipt["spot_credits"] = credit_observation(data, params)
        except ValueError as exc:
            limited = str(exc) == "BINANCE_RATE_LIMITED"
            receipt["spot_credits"] = dict(status="UNKNOWN", reason=str(exc), rate_limited=limited)
            if limited:
                receipt["rate_limited"] = True
    return receipt


def credit_observation(data, params):
    if (not isinstance(data, dict) or not isinstance(data.get("rows"), list)
            or type(data.get("total")) is not int or not 0 <= data["total"] == len(data["rows"]) < 500
            or any(not isinstance(r,dict) or r.get("asset") != params["asset"] for r in data["rows"])):
        raise ValueError("BINANCE_EARN_CREDIT_PAGE_UNVERIFIED")
    return dict(status="TERMINAL", history_window_ms={k: params[k] for k in ("startTime","endTime")},
                page_sha256=hashlib.sha256(json.dumps(data,sort_keys=True,separators=(",",":")).encode()).hexdigest(),
                observed_at=datetime.now(timezone.utc).isoformat(), data=data)


def collect_btc(client, usdt):
    return collect_product(client, usdt, "BTC")


def read_reference(connection, portfolio_id, account_id, *, start_ms=None, end_ms=None):
    """Read original successful Run receipts; choose disjoint history coverage.

    A later failed endpoint never replaces its previous observation. Historical
    query windows use the newest available covering page for each disjoint
    interval. Anonymous rewards are not deduplicated across separate windows.
    """
    from sqlalchemy import text

    observations = []
    newest_run_id = None
    for run_id, raw in connection.execute(text(
        "SELECT id, context_json FROM position_snapshot_runs WHERE portfolio_id=:pid "
        "AND broker='binance' AND account_id=:account AND sync_source='api' AND status='success' ORDER BY id DESC LIMIT 90"),
            {"pid": portfolio_id, "account": account_id}):
        if newest_run_id is None:
            newest_run_id = run_id
        observed = json.loads(raw or "{}").get("usdt_flexible_observation")
        if isinstance(observed, dict):
            observations.append((run_id, observed))
    if not observations:
        return None
    run_id, latest = observations[0]
    result = dict(latest, endpoints=dict(latest.get("endpoints", {})))
    good = {"OBSERVED", "OBSERVED_EMPTY"}
    for endpoint in ("list", "position"):
        current = result["endpoints"].get(endpoint, {})
        if current.get("status") in good | {"PARTIAL"}:
            continue
        for prior_id, prior in observations[1:]:
            prior_page = prior.get("endpoints", {}).get(endpoint, {})
            if prior_page.get("status") in good:
                result["endpoints"][endpoint] = {**prior_page, "status": "LAST_GOOD_NOT_CURRENT",
                    "reason": current.get("reason") or "LATEST_OBSERVATION_UNAVAILABLE", "reference_run_id": prior_id}
                # Asynchronous prior inventory may not be combined with current Spot.
                if endpoint == "position":
                    result["spot_observation"] = None
                break
    if start_ms is not None:
        for endpoint in ("history/rewardsRecord", "history/subscriptionRecord", "history/redemptionRecord"):
            remaining = start_ms
            rows, refs, clocks, identities = [], [], [], set()
            while remaining <= end_ms:
                candidates = [(rid, obs, obs.get("endpoints", {}).get(endpoint, {}))
                              for rid, obs in observations if obs.get("history_window_ms") and
                              obs["history_window_ms"]["startTime"] <= remaining <= obs["history_window_ms"]["endTime"]]
                candidate = next(((rid, obs, page) for rid, obs, page in candidates
                                  if page.get("status") in good), None)
                if candidate is None:
                    break
                rid, obs, page = candidate
                stop = min(end_ms, obs["history_window_ms"]["endTime"])
                # Clip before a newer covering observation becomes available.
                for newer_id, newer in observations:
                    if newer_id <= rid:
                        break
                    newer_window = newer.get("history_window_ms")
                    if (newer_window and newer.get("endpoints", {}).get(endpoint, {}).get("status") in good
                            and remaining < newer_window["startTime"] <= stop):
                        stop = newer_window["startTime"] - 1
                if any(type(row.get("time")) is not int for row in page["rows"]):
                    break
                for row in page["rows"]:
                    if remaining <= row["time"] <= stop:
                        identity = _identity(endpoint, row)
                        if identity is not None and identity in identities:
                            return {"run_id": run_id, "observation": {**result, "qualification": "UNKNOWN",
                                "endpoints": {**result["endpoints"], endpoint: {"status": "UNKNOWN", "rows": None,
                                "reason": "BINANCE_EARN_HISTORY_IDENTITY_CONFLICT"}}}, "freshness": "STORED_OBSERVATION_ONLY"}
                        if identity is not None:
                            identities.add(identity)
                        rows.append(row)
                refs.append(rid)
                clocks.append(page.get("observed_at"))
                remaining = stop + 1
            if remaining > end_ms:
                result["endpoints"][endpoint] = {"status": "OBSERVED" if rows else "OBSERVED_EMPTY", "rows": rows,
                    "identity_coverage": "UNVERIFIED" if any(_identity(endpoint, row) is None for row in rows) else "UNIQUE_OBSERVED",
                    "reference_run_ids": refs, "observed_at": min(clocks) if all(clocks) else None,
                    "coverage_observation_clocks": clocks}
            else:
                result["endpoints"][endpoint] = {"status": "UNKNOWN_WINDOW_COVERAGE", "rows": None,
                    "reason": "BINANCE_EARN_HISTORY_GAP"}
        result["history_window_ms"] = {"startTime": start_ms, "endTime": end_ms}
    return {"run_id": run_id, "observation": result, "freshness": ("STORED_OBSERVATION_ONLY" if run_id == newest_run_id else "LAST_GOOD_NOT_CURRENT")}


def annual_reference(amount, product):
    """Simple annual native reward estimate. Tier APRs apply only to each band."""
    import re

    principal = _decimal(amount)
    base = _decimal(product.get("latestAnnualPercentageRate"))
    tiers = []
    raw_tiers = product.get("tierAnnualPercentageRate")
    if not isinstance(raw_tiers, dict):
        raise ValueError("BINANCE_EARN_TIERS_UNVERIFIED")
    for label, raw_rate in raw_tiers.items():
        match = re.fullmatch(r"(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)USDT", label) if isinstance(label, str) else None
        if not match:
            raise ValueError("BINANCE_EARN_TIERS_UNVERIFIED")
        lower, upper = map(_decimal, match.groups())
        if upper <= lower:
            raise ValueError("BINANCE_EARN_TIERS_UNVERIFIED")
        tiers.append((lower, upper, _decimal(str(raw_rate))))
    tiers.sort()
    if any(current[0] < previous[1] for previous, current in zip(tiers, tiers[1:])):
        raise ValueError("BINANCE_EARN_TIERS_UNVERIFIED")
    bonus = sum((max(Decimal(0), min(principal, upper) - lower) * rate
                 for lower, upper, rate in tiers), Decimal(0))
    return {"amount": str(principal), "base_apr": str(base),
            "annual_reference_reward": str(principal * base + bonus),
            "qualification": "RATE_SCENARIO_NOT_REALIZED_REWARD"}


def _qualify_inventory_page(endpoint, page):
    """Apply identical field qualification to live and archived observations."""
    if page.get("rows") is None:
        return page
    rows, reasons = [], set()
    for original in page["rows"]:
        row = dict(original)
        if endpoint == "list":
            try:
                _decimal(row.get("latestAnnualPercentageRate"))
            except ValueError:
                row.pop("latestAnnualPercentageRate", None)
                reasons.add("BINANCE_EARN_BASE_APR_UNVERIFIED")
            try:
                annual_reference("0", row)
            except ValueError:
                row.pop("tierAnnualPercentageRate", None)
                row["tier_qualification"] = "BINANCE_EARN_TIERS_UNVERIFIED"
                reasons.add(row["tier_qualification"])
            else:
                row["tier_qualification"] = "OBSERVED"
        else:
            for field in ("totalAmount", "collateralAmount"):
                try:
                    _decimal(row.get(field))
                except ValueError:
                    row.pop(field, None)
                    reasons.add("BINANCE_EARN_" + ("TOTAL" if field == "totalAmount" else "COLLATERAL") + "_UNVERIFIED")
        rows.append(row)
    if not reasons:
        return {**page, "rows": rows}
    status = "PARTIAL" if page.get("status") in {"OBSERVED", "PARTIAL"} else page.get("status", "UNKNOWN")
    return {**page, "rows": rows, "status": status, "reason": page.get("reason") or ",".join(sorted(reasons))}


def _inventory_total(rows, field):
    if rows is None or any(field not in row for row in rows):
        return None
    return str(sum((_decimal(row[field]) for row in rows), Decimal(0)))


def spot_reference(response):
    rows = response.get("balances")
    if not isinstance(rows, list):
        return None
    matches = [row for row in rows if isinstance(row, dict) and row.get("asset") == "USDT"]
    if len(matches) != 1:
        return None
    try:
        return {"free": str(_decimal(matches[0]["free"])), "locked": str(_decimal(matches[0]["locked"]))}
    except (ValueError, KeyError):
        return None


def public_observation(observation, *, start_ms=None, end_ms=None):
    """Project only documented business fields, never provider IDs or raw receipts."""
    if not isinstance(observation, dict):
        return {"status": "UNKNOWN", "reason": "BINANCE_EARN_OBSERVATION_UNAVAILABLE"}
    fields = {
        "list": ("asset", "productId", "latestAnnualPercentageRate", "tierAnnualPercentageRate", "tier_qualification", "minPurchaseAmount",
                 "canPurchase", "canRedeem", "isSoldOut", "status", "subscriptionStartTime"),
        "position": ("asset", "productId", "totalAmount", "canRedeem", "collateralAmount", "autoSubscribe",
                     "yesterdayRealTimeRewards", "cumulativeBonusRewards", "cumulativeRealTimeRewards", "cumulativeTotalRewards"),
        "history/rewardsRecord": ("asset", "projectId", "productId", "type", "rewards", "time"),
        "history/subscriptionRecord": ("asset", "productId", "type", "amount", "time", "status", "sourceAccount", "amtFromSpot", "amtFromFunding"),
        "history/redemptionRecord": ("asset", "projectId", "productId", "amount", "time", "status", "destAccount"),
    }
    window = observation.get("history_window_ms")
    result = {"scope": "USDT_FLEXIBLE_ONLY", "qualification": observation.get("qualification", "UNKNOWN"),
              "source_time": None, "history_window_ms": window, "endpoints": {},
              "asset_valuation_qualification": "SEPARATE_REFERENCE_ONLY", "formal_return_qualification": "UNVERIFIED"}
    for endpoint, allowed in fields.items():
        page = observation.get("endpoints", {}).get(endpoint, {})
        if endpoint in {"list", "position"}:
            page = _qualify_inventory_page(endpoint, page)
        rows = page.get("rows")
        status = page.get("status", "UNKNOWN")
        if rows is not None and endpoint.startswith("history/") and start_ms is not None:
            if (not window or not window["startTime"] <= start_ms <= end_ms <= window["endTime"]
                    or any(type(row.get("time")) is not int for row in rows)):
                rows, status = None, "UNKNOWN_WINDOW_COVERAGE"
            else:
                rows = [row for row in rows if start_ms <= row["time"] <= end_ms]
        projected = None if rows is None else [{key: row[key] for key in allowed if key in row} for row in rows]
        result["endpoints"][endpoint] = {"status": status, "observed_at": page.get("observed_at"),
            "reason": page.get("reason"), "identity_coverage": page.get("identity_coverage"), "rows": projected,
            "reference_run_ids": page.get("reference_run_ids"), "coverage_observation_clocks": page.get("coverage_observation_clocks")}
    positions = result["endpoints"]["position"]["rows"]
    result["spot_usdt"] = observation.get("spot_observation")
    result["earn_native_total"] = _inventory_total(positions, "totalAmount")
    result["combined_native_reference"] = None
    if result["spot_usdt"] is not None and result["earn_native_total"] is not None:
        spot = result["spot_usdt"]
        result["combined_native_reference"] = str(_decimal(spot["free"]) + _decimal(spot["locked"]) + _decimal(result["earn_native_total"]))
        result["combined_qualification"] = "ASYNCHRONOUS_WALLET_REFERENCE_TRANSFER_COVERAGE_UNVERIFIED"
    result["earn_trade_available"] = None
    result["earn_redeemable"] = None
    result["earn_collateral_total"] = _inventory_total(positions, "collateralAmount")
    return result


def refresh_quote(account_id):
    """Explicit quote-only opt-in; cache and source throttle are scoped to the bound account."""
    from .client import BinanceReadonlyClient, configuration
    from backend.services.market_data.cache import get_cached, set_cached

    config = configuration()
    if config.account_id != account_id:
        raise ValueError("BINANCE_UID_MISMATCH")
    key = 'binance:usdt-flexible:quote:' + hashlib.sha256(account_id.encode()).hexdigest()
    if cached := get_cached(key):
        return {**cached, "cache_hit": True}
    if not _QUOTE_LOCK.acquire(blocking=False):
        return {"status": "UNKNOWN", "reason": "BINANCE_EARN_QUOTE_BUSY", "rows": None}
    try:
        if cached := get_cached(key):
            return {**cached, "cache_hit": True}
        client = BinanceReadonlyClient(config, attempts=1)
        try:
            client.server_time()
            verify_spot_identity(client.get("/api/v3/account", {"omitZeroBalances": "false"}), account_id)
            page = _page(client, "list", {})
            observed = public_observation({"endpoints": {"list": page}})["endpoints"]["list"]
            observed["cache_hit"] = False
            set_cached(key, observed, 60)
            return observed
        except ValueError as exc:
            failed = {"status": "UNKNOWN", "reason": str(exc), "rows": None, "cache_hit": False}
            set_cached(key, failed, max(60, client.retry_after or 0) if str(exc) == "BINANCE_RATE_LIMITED" else 60)
            return failed
    finally:
        _QUOTE_LOCK.release()



def reconcile_native(opening_spot, opening_earn, closing_spot, closing_earn, *, subscriptions, redemptions, rewards):
    """Conditional same-account native balance bridge from one covered observation.

    Source identities and wallet scope must be supplied from the verified page.
    Anonymous reward rows remain observations, never persistent economic IDs.
    """
    before_spot, before_earn, after_spot, after_earn = map(_decimal, (opening_spot, opening_earn, closing_spot, closing_earn))
    spot_delta, earn_delta, reward_total = Decimal(0), Decimal(0), Decimal(0)
    identities = set()
    for endpoint, rows in (("history/subscriptionRecord", subscriptions), ("history/redemptionRecord", redemptions)):
        for row in rows:
            identity = _identity(endpoint, row)
            if identity is None or identity in identities or row.get("asset") != "USDT":
                return {"qualification": "UNKNOWN", "reason": "TRANSFER_IDENTITY_UNVERIFIED"}
            identities.add(identity)
            if row.get("status") == "FAILED":
                continue
            amount = _decimal(row["amount"])
            if endpoint.endswith("subscriptionRecord"):
                if (row.get("status") != "SUCCESS" or row.get("sourceAccount") != "SPOT"
                        or _decimal(row.get("amtFromSpot", amount)) != amount
                        or _decimal(row.get("amtFromFunding", "0")) != 0):
                    return {"qualification": "UNKNOWN", "reason": "TRANSFER_TWO_WALLET_SCOPE_UNVERIFIED"}
                spot_delta -= amount
                earn_delta += amount
            else:
                if row.get("status") != "PAID" or row.get("destAccount") != "SPOT":
                    return {"qualification": "UNKNOWN", "reason": "TRANSFER_TWO_WALLET_SCOPE_UNVERIFIED"}
                spot_delta += amount
                earn_delta -= amount
    reward_identities = set()
    reward_identity_unverified = False
    for row in rewards:
        identity = _identity("history/rewardsRecord", row)
        if identity is None:
            reward_identity_unverified = True
        elif identity in reward_identities:
            return {"qualification": "UNKNOWN", "reason": "REWARD_IDENTITY_CONFLICT"}
        else:
            reward_identities.add(identity)
        if row.get("asset") != "USDT" or row.get("type") not in {"REALTIME", "BONUS"}:
            return {"qualification": "UNKNOWN", "reason": "REWARD_WALLET_UNVERIFIED"}
        amount = _decimal(row["rewards"])
        reward_total += amount
        if row["type"] == "REALTIME":
            earn_delta += amount
        else:
            spot_delta += amount
    if (before_spot + spot_delta != after_spot or before_earn + earn_delta != after_earn):
        return {"qualification": "UNKNOWN", "reason": "WALLET_BALANCE_BRIDGE_UNRECONCILED"}
    return {"qualification": "CONDITIONAL_NATIVE_RECONCILIATION", "external_principal": "0",
            "native_reward": str(reward_total), "spot_delta": str(spot_delta), "earn_delta": str(earn_delta),
            "combined_opening": str(before_spot + before_earn), "combined_closing": str(after_spot + after_earn),
            "reward_identity_coverage": "UNVERIFIED" if reward_identity_unverified else "UNIQUE_OBSERVED"}


def read_boundary_reference(session, portfolio_id, owner, document, cutoff):
    """Only consume the exact frozen original Run for an authorized Spot owner."""
    from sqlalchemy import text

    if document is None or owner is None:
        return None
    native, book = owner
    accounts = [a for source in document['payload']['sources'] if source['source'] == 'BINANCE_SPOT'
                for a in source['accounts'] if a['account_ref'] == book.account_ref]
    if len(accounts) != 1:
        return None
    prefix, _, run_id = (accounts[0].get('source_ref') or '').rpartition(':')
    if prefix != 'position-sync-run' or not run_id.isdecimal():
        return None
    raw = session.execute(text("SELECT context_json FROM position_snapshot_runs WHERE id=:id AND portfolio_id=:pid "
        "AND broker='binance' AND account_id=:account AND status='success' AND sync_source='api'"),
        dict(id=int(run_id), pid=portfolio_id, account=native)).scalar()
    if raw is None:
        return None
    observation = json.loads(raw).get('usdt_flexible_observation')
    if not isinstance(observation, dict):
        return None
    position = observation.get('endpoints', {}).get('position', {})
    stamp = position.get('observed_at')
    try:
        observed = datetime.fromisoformat(stamp)
    except (ValueError, TypeError):
        observed = None
    if not observed or observed.tzinfo is None or observed >= cutoff:
        return {'run_id': int(run_id), 'qualification': 'UNKNOWN_BOUNDARY_OBSERVATION', 'earn_native_total': None}
    value = public_observation(observation)
    # Only the actual position observation is a boundary reference; history
    # is not a posting and cannot establish formal cash or return coverage.
    return {'run_id': int(run_id), 'qualification': 'EARN_BOUNDARY_REFERENCE_ONLY',
            'observed_at': stamp, 'earn_native_total': value['earn_native_total'], 'spot_usdt': value.get('spot_usdt'),
            'status': value['endpoints']['position']['status'], 'position_evidence_sha256': position.get('page_sha256', []),
            'formal_return_qualification': 'UNVERIFIED'}


def reconcile_boundary_references(session, portfolio_id, owner, references):
    """Reconcile two observed wallet rows only, never synthesize a formal day posting."""
    from sqlalchemy import text

    if set(references) != {'opening', 'closing'} or owner is None:
        return None
    before, after = references['opening'], references['closing']
    if (before.get('run_id') == after.get('run_id') or any(x.get('earn_native_total') is None or
            not x.get('spot_usdt') or not x.get('observed_at') for x in (before, after))):
        return None
    start = int(datetime.fromisoformat(before['observed_at']).timestamp() * 1000)
    end = int(datetime.fromisoformat(after['observed_at']).timestamp() * 1000)
    if start >= end:
        return None
    native, _ = owner
    raw = session.execute(text("SELECT context_json FROM position_snapshot_runs WHERE id=:id AND portfolio_id=:pid "
        "AND broker='binance' AND account_id=:account AND status='success' AND sync_source='api'"),
        dict(id=after['run_id'], pid=portfolio_id, account=native)).scalar()
    if raw is None:
        return None
    observed = json.loads(raw).get('usdt_flexible_observation', {})
    window = observed.get('history_window_ms') or {}
    if not window or not window['startTime'] <= start < end <= window['endTime']:
        return {'qualification': 'UNKNOWN', 'reason': 'EARN_OBSERVATION_WINDOW_INCOMPLETE'}
    histories = []
    for endpoint in ('history/subscriptionRecord', 'history/redemptionRecord', 'history/rewardsRecord'):
        page = observed.get('endpoints', {}).get(endpoint, {})
        if page.get('status') not in {'OBSERVED', 'OBSERVED_EMPTY'} or any(type(row.get('time')) is not int for row in page.get('rows', [])):
            return {'qualification': 'UNKNOWN', 'reason': 'EARN_HISTORY_COVERAGE_UNVERIFIED'}
        histories.append([row for row in page['rows'] if start < row['time'] <= end])
    def spot(value):
        return _decimal(value['spot_usdt']['free']) + _decimal(value['spot_usdt']['locked'])
    try:
        bridge = reconcile_native(spot(before), before['earn_native_total'], spot(after), after['earn_native_total'],
                                  subscriptions=histories[0], redemptions=histories[1], rewards=histories[2])
    except (ValueError, KeyError, TypeError):
        return {'qualification': 'UNKNOWN', 'reason': 'EARN_HISTORY_FIELDS_UNVERIFIED'}
    return {**bridge, 'observation_window_ms': {'startTime': start, 'endTime': end},
            'formal_return_qualification': 'UNVERIFIED'}


def period_scope_issue(session, portfolio_id, owner, opening, closing, start, end):
    """Fail closed for a Spot-only period once Earn observations exist for this owner.

    Preserve legacy periods ending before any Earn receipt. Even zero endpoints
    require a terminal, empty history covering the whole BJT interval.
    """
    from sqlalchemy import text
    if owner is None:
        return None
    native, _ = owner
    # The original zero-USDT check cannot certify other Flexible products
    # or USD-M movements. Preserve any earlier, exclusively Spot window.
    activated = session.execute(text("SELECT max(json_type(context_json,'$.binance_valuation') IS NOT NULL) "
        "FROM position_snapshot_runs WHERE portfolio_id=:pid "
        "AND broker='binance' AND account_id=:account AND status='success' AND sync_source='api' "
        "AND datetime(finished_at)<datetime(:end) "
        "AND (json_type(context_json,'$.usdt_flexible_observation')='object' "
        "OR json_type(context_json,'$.binance_valuation') IS NOT NULL)"),
        dict(pid=portfolio_id, account=native, end=end.isoformat())).scalar()
    before = read_boundary_reference(session, portfolio_id, owner, opening, start)
    after = read_boundary_reference(session, portfolio_id, owner, closing, end)
    if activated is None and before is None and after is None:
        return None
    if any(not value or value.get('status') not in {'OBSERVED', 'OBSERVED_EMPTY'} or
           value.get('earn_native_total') is None or _decimal(value['earn_native_total']) != 0
           for value in (before, after)):
        return 'BINANCE_EARN_BOUNDARY_COVERAGE_UNVERIFIED'
    if activated or before['run_id'] == after['run_id']:
        return 'BINANCE_EARN_BOUNDARY_COVERAGE_UNVERIFIED'
    raw = session.execute(text("SELECT context_json FROM position_snapshot_runs WHERE id=:id AND portfolio_id=:pid "
        "AND broker='binance' AND account_id=:account AND status='success' AND sync_source='api'"),
        dict(id=after['run_id'], pid=portfolio_id, account=native)).scalar()
    obs = json.loads(raw or '{}').get('usdt_flexible_observation', {})
    window = obs.get('history_window_ms') or {}
    start_ms, end_ms = int(start.timestamp()*1000), int(end.timestamp()*1000)-1
    if not window or not window['startTime'] <= start_ms <= end_ms <= window['endTime']:
        return 'BINANCE_EARN_PERIOD_ACTIVITY_UNVERIFIED'
    for endpoint in ('history/subscriptionRecord', 'history/redemptionRecord', 'history/rewardsRecord'):
        page = obs.get('endpoints', {}).get(endpoint, {})
        rows = page.get('rows')
        try:
            observed = datetime.fromisoformat(page['observed_at'])
            clock_covers_window = observed.tzinfo is not None and int(observed.timestamp()*1000) >= end_ms
        except (ValueError, TypeError, KeyError):
            clock_covers_window = False
        if not clock_covers_window or page.get('status') not in {'OBSERVED', 'OBSERVED_EMPTY'} or not isinstance(rows, list) or any(
                not isinstance(row, dict) or type(row.get('time')) is not int or start_ms <= row['time'] <= end_ms for row in rows):
            return 'BINANCE_EARN_PERIOD_ACTIVITY_UNVERIFIED'
    return None


def _credited_rewards(obs, asset, start, end, run_id):
    """One credit per identified provider leg; never use a change in cumulative rewards."""
    try:
        page = obs['endpoints']['history/rewardsRecord']
        rows = page.get('rows')
        digests = page.get('page_sha256')
        if (page.get('status') != 'OBSERVED' or not isinstance(rows, list)
                or not isinstance(digests, list) or not 0 < len(digests) <= 20
                or len(set(digests)) != len(digests)
                or any(not isinstance(h, str) or not re.fullmatch('[0-9a-f]{64}', h) for h in digests)):
            return ()
        observed = datetime.fromisoformat(page['observed_at'])
        if observed.tzinfo is None or observed >= end:
            return ()
        if asset != 'USDT':
            # Additional coins require a product actually observed for this
            # account. Do not bind by a receipt ticker or the name suffix.
            if (obs.get('scope') != asset + '_FLEXIBLE_ONLY' or obs.get('qualification') != 'OBSERVATION_ONLY'
                    or page.get('total') != len(rows) or page.get('identity_coverage') != 'UNIQUE_OBSERVED'):
                return ()
            position, = obs['endpoints']['position']['rows']
            product, = obs['endpoints']['list']['rows']
            if (not position.get("productId") or position["asset"] != asset
                    or any(x["asset"] != asset or x["productId"] != position["productId"] for x in [product, *rows])):
                return ()
            for endpoint in ("position", "list"):
                inventory = obs["endpoints"][endpoint]
                stamp = datetime.fromisoformat(inventory["observed_at"])
                if (stamp.tzinfo is None or stamp >= end or inventory.get("status") != "OBSERVED"
                        or inventory.get("total") != 1 or not inventory.get("page_sha256")):
                    return ()
            window = obs["history_window_ms"]
            if not all(window["startTime"] <= r["time"] <= window["endTime"] for r in rows):
                return ()
        identities, results = set(), []
        for row in rows:
            identity = _identity('history/rewardsRecord', row)
            if not identity or identity in identities:
                return ()
            identities.add(identity)
            if (row.get('asset') != asset or row.get('type') not in {'REALTIME', 'BONUS'}
                    or row.get('status', 'SUCCESS') not in {'SUCCESS', 'PAID'} or type(row.get('time')) is not int):
                return ()
            stamp = datetime.fromtimestamp(row['time']/1000, timezone.utc)
            if stamp > observed:
                return ()
            amount = _decimal(row.get('rewards'))
            if start <= stamp < end and amount > 0:
                results.append((identity, stamp, amount, row['type'], run_id, tuple(digests), asset))
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError, OSError):
        return ()
    return results


def period_rewards(session, portfolio_id, owner, closing, start, end):
    """Read identified, credited native rewards only from the frozen closing Run."""
    from sqlalchemy import text
    reference = read_boundary_reference(session, portfolio_id, owner, closing, end)
    if reference is None or owner is None:
        return ()
    raw = session.execute(text("SELECT context_json FROM position_snapshot_runs WHERE id=:id AND portfolio_id=:pid "
        "AND broker='binance' AND account_id=:account AND status='success' AND sync_source='api'"),
        dict(id=reference['run_id'], pid=portfolio_id, account=owner[0])).scalar()
    meta = json.loads(raw or '{}')
    coins = {'USDT'}
    scope = meta.get("binance_valuation")
    if (isinstance(scope, dict) and scope.get("schema") == "wp.binance.valuation.v1"
            and isinstance(scope.get("assets"), dict)):
        for coin, leg in scope["assets"].items():
            if (valid_asset_code(coin) and not receipt_candidate(coin) and isinstance(leg, dict)
                    and leg.get("source_status") == "RECONCILED"):
                coins.add(coin)
    return tuple(fact for coin in sorted(coins)
                 for fact in _credited_rewards(meta.get(coin.lower()+'_flexible_observation', {}),
                                               coin, start, end, reference['run_id']))
