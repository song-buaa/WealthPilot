"""Bound USDT Flexible read-only observations, outside Spot cash and formal facts."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json

from .client import EARN_PREFIX, verify_spot_identity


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


def _page(client, endpoint, params):
    rows, digests = [], []
    expected = None
    for current in range(1, 21):
        result = client.get(EARN_PREFIX + endpoint, {**params, "asset": "USDT", "current": current, "size": 100})
        if not isinstance(result, dict) or type(result.get("total")) is not int or not isinstance(result.get("rows"), list):
            raise ValueError("BINANCE_EARN_RESPONSE_INVALID")
        if expected is None:
            expected = result["total"]
        if expected != result["total"] or expected < 0 or len(result["rows"]) > 100:
            raise ValueError("BINANCE_EARN_PAGE_CONFLICT")
        for row in result["rows"]:
            if not isinstance(row, dict) or row.get("asset") != "USDT":
                raise ValueError("BINANCE_EARN_SCOPE_INVALID")
        digest = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if digest in digests:
            raise ValueError("BINANCE_EARN_PAGE_CONFLICT")
        digests.append(digest)
        rows.extend(result["rows"])
        if len(rows) == expected:
            return {"status": "OBSERVED_EMPTY" if not rows else "OBSERVED", "rows": rows, "total": expected,
                    "page_sha256": digests, "observed_at": datetime.now(timezone.utc).isoformat()}
        if len(rows) > expected or not result["rows"]:
            raise ValueError("BINANCE_EARN_PAGE_CONFLICT")
    raise ValueError("BINANCE_EARN_PAGE_LIMIT")


def collect(client, *, start_ms=None, end_ms=None):
    """Use the same signed transport and confirm the existing account on every read.

    The data is a bounded observation, never a principal or cash mutation.
    A successful terminal empty page is different from a failed query.
    """
    client.server_time()
    verify_spot_identity(client.get("/api/v3/account", {"omitZeroBalances": "false"}), client.config.account_id)
    end_ms = client.exchange_time_ms() if end_ms is None else end_ms
    start_ms = end_ms - 30 * 86400000 + 1 if start_ms is None else start_ms
    if type(start_ms) is not int or type(end_ms) is not int or not 0 < start_ms <= end_ms < start_ms + 30 * 86400000:
        raise ValueError("BINANCE_EARN_WINDOW_INVALID")
    window = {"startTime": start_ms, "endTime": end_ms}
    queries = {"list": {}, "position": {}, "history/rewardsRecord": {**window, "type": "ALL"},
               "history/subscriptionRecord": window, "history/redemptionRecord": window}
    result = {"scope": "USDT_FLEXIBLE_ONLY", "history_window_ms": window, "source_time": None,
              "qualification": "OBSERVATION_ONLY", "endpoints": {}}
    for endpoint, params in queries.items():
        try:
            page = _page(client, endpoint, params)
            if endpoint == "list":
                for row in page["rows"]:
                    if not row.get("productId"):
                        raise ValueError("BINANCE_EARN_RESPONSE_INVALID")
                    _decimal(row.get("latestAnnualPercentageRate"))
                    tiers = row.get("tierAnnualPercentageRate", {})
                    if not isinstance(tiers, dict):
                        raise ValueError("BINANCE_EARN_RESPONSE_INVALID")
                    for value in tiers.values():
                        _decimal(value)
            if endpoint == "position":
                for row in page["rows"]:
                    _decimal(row.get("totalAmount"))
            result["endpoints"][endpoint] = page
        except ValueError as exc:
            result["endpoints"][endpoint] = {"status": "UNKNOWN", "reason": str(exc), "rows": None}
            if str(exc) == "BINANCE_RATE_LIMITED":
                break
    for endpoint in queries.keys() - result["endpoints"].keys():
        result["endpoints"][endpoint] = {"status": "UNKNOWN", "reason": "BINANCE_RATE_LIMITED", "rows": None}
    return result


def read_reference(connection, portfolio_id, account_id):
    """Read latest original sync receipt under the already authorized account scope."""
    from sqlalchemy import text

    latest = True
    for run_id, raw in connection.execute(text(
        "SELECT id, context_json FROM position_snapshot_runs WHERE portfolio_id=:pid "
        "AND broker='binance' AND account_id=:account AND sync_source='api' AND status='success' ORDER BY id DESC"),
            {"pid": portfolio_id, "account": account_id}):
        observed = json.loads(raw or "{}").get("usdt_flexible_observation")
        if observed is not None:
            return {"run_id": run_id, "observation": observed,
                    "freshness": "OBSERVATION_TIME_ONLY" if latest else "LAST_GOOD_NOT_CURRENT"}
        latest = False
    return None
