"""Preserve confirmed Spot deposits without inferring the portfolio funding boundary."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re

from app.fx_service import fx_date_is_current
from backend.services.portfolio_history.daily_state import BJT, boundary
from backend.services.portfolio_history.period_events import MAX_BOUNDARY_ESTIMATE_LOOKBACK
from backend.services.portfolio_history.sources import number


def normalize_spot_deposits(document, start, end, *, usdt_cny_by_day):
    rows = json.loads(document)
    if not isinstance(rows, list) or end <= start:
        raise ValueError("BINANCE_DEPOSIT_REPORT_INVALID")
    lower, upper = boundary(start), boundary(end)
    facts, issues, seen = [], set(), set()
    for raw in rows:
        if not isinstance(raw, dict):
            raise ValueError("BINANCE_DEPOSIT_ROW_INVALID")
        if raw.get("walletType") != 0 or raw.get("transferType") != 0:
            issues.add("BINANCE_DEPOSIT_SCOPE_REQUIRES_RECONCILIATION")
            continue
        if raw.get("status") != 1 or type(raw.get("completeTime")) is not int:
            issues.add("BINANCE_DEPOSIT_SETTLEMENT_UNPROVEN")
            continue
        complete = raw["completeTime"]
        if not int(lower.timestamp()) * 1000 <= complete < int(upper.timestamp()) * 1000:
            continue
        if type(raw.get("insertTime")) is not int or not 0 < raw["insertTime"] <= complete:
            issues.add("BINANCE_DEPOSIT_SETTLEMENT_UNPROVEN")
            continue
        when = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=complete)
        identity = str(raw.get("id") or "")
        if not re.fullmatch(r"[0-9]{1,30}", identity) or identity in seen:
            raise ValueError("BINANCE_DEPOSIT_IDENTITY_INVALID")
        seen.add(identity)
        asset = raw.get("coin")
        if asset != "USDT":
            issues.add("BINANCE_DEPOSIT_ASSET_VALUATION_UNPROVEN")
            continue
        day = when.astimezone(BJT).date().isoformat()
        fx = usdt_cny_by_day.get(day)
        if not fx:
            issues.add("BINANCE_DEPOSIT_FX_UNPROVEN")
        event_id = "binance:deposit:" + identity
        # A Spot deposit can originate from the same investor's wallet.
        issues.add("BINANCE_DEPOSIT_SCOPE_REQUIRES_RECONCILIATION")
        facts.append({"economic_id": event_id, "source_event_id": event_id,
                      "kind": "CASH_TRANSFER", "direction": "IN", "business_date": day,
                      "transfer_ref": event_id, "transfer_scope": "UNKNOWN",
                      "event_at": when.isoformat(), "currency": asset,
                      "native_amount": number(raw.get("amount"), positive=True), "fx_ref": fx})
    return facts, sorted(issues)


def _inventory(rows):
    amounts = {}
    for row in rows:
        asset = row["asset"]
        free, locked = Decimal(number(row["free"])), Decimal(number(row["locked"]))
        total = free + locked
        if asset in amounts or min(free, locked) < 0:
            raise ValueError("BINANCE_BOUNDARY_INVENTORY_INVALID")
        if "quantity" in row and Decimal(number(row["quantity"])) != total:
            raise ValueError("BINANCE_BOUNDARY_INVENTORY_INVALID")
        amounts[asset] = total
    return amounts


def reconcile_spot_boundary(day, metadata, positions, snapshots, *, unreconciled_change):
    """Value pre-boundary Spot quantities with the original quote and FX.

    Historical snapshots only corroborate continuity. An independent reviewer
    still has to tie the output to an exact Portfolio boundary and verify the
    settlement scope and movement receipts before producing a valuation proof.
    """
    cutoff = boundary(day)
    observed = datetime.fromisoformat(metadata["account_response_at"])
    if (unreconciled_change is not False or metadata.get("complete") is not True
            or metadata.get("source") != "binance_spot_account"
            or metadata.get("source_completeness") != "SPOT_RESPONSE_ONLY"
            or metadata.get("coverage") != ["SPOT_ONLY"]
            or not {"MARGIN", "FUTURES"} <= set(metadata.get("outside_scope", []))
            or metadata.get("unvalued_assets") != []
            or observed.tzinfo is None or not cutoff - MAX_BOUNDARY_ESTIMATE_LOOKBACK <= observed < cutoff
            or (metadata.get("published_positions") or {}).get("count") != len(positions)):
        raise ValueError("BINANCE_BOUNDARY_SCOPE_UNPROVEN")
    inventory = _inventory(metadata["balance_inventory"])
    positive = {asset: value for asset, value in inventory.items() if value}
    evidence = {}
    if not isinstance(snapshots, dict) or snapshots.get("code") != 200 or not isinstance(snapshots.get("snapshotVos"), list):
        raise ValueError("BINANCE_BOUNDARY_STATEMENT_INVALID")
    for row in snapshots["snapshotVos"]:
        if row.get("type") != "spot" or row.get("code") not in {None, 0} or type(row.get("updateTime")) is not int:
            raise ValueError("BINANCE_BOUNDARY_STATEMENT_INVALID")
        when = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=row["updateTime"])
        if not cutoff - timedelta(hours=24) <= when <= cutoff + timedelta(hours=24):
            continue
        if when in evidence:
            raise ValueError("BINANCE_BOUNDARY_STATEMENT_INVALID")
        evidence[when] = {a: v for a, v in _inventory(row["data"]["balances"]).items() if v}
    earlier = max((t for t in evidence if cutoff - timedelta(hours=24) <= t <= observed), default=None)
    later = min((t for t in evidence if cutoff <= t <= cutoff + timedelta(hours=24)), default=None)
    if earlier is None or later is None or any(
            values != positive for when, values in evidence.items() if earlier <= when <= later):
        raise ValueError("BINANCE_BOUNDARY_CONTINUITY_UNPROVEN")

    expected = {"BTC": ("BTC:CRYPTO", "CRYPTO_SPOT", "USDT"),
                "USDT": ("USDT:CRYPTO", "STABLECOIN", "USDT"),
                "USD": ("CASH-USD:US", "CASH", "USD")}
    included, total, valued_at = set(), Decimal(0), observed
    for row in positions:
        raw = row["raw"]
        asset = raw["asset"]
        if (asset in included or expected.get(asset) != (row["symbol"], row["security_type"], row["currency"])
                or asset not in inventory or _inventory([raw])[asset] != inventory[asset]):
            raise ValueError("BINANCE_BOUNDARY_POSITION_MISMATCH")
        included.add(asset)
        price = Decimal(number(row["price"], positive=True))
        if asset == "BTC":
            quote = metadata["asset_price_times"].get(row["symbol"]) or {}
            price_at = datetime.fromisoformat(quote["price_as_of"])
            if (quote.get("pair") != "BTCUSDT" or not cutoff - MAX_BOUNDARY_ESTIMATE_LOOKBACK <= price_at < cutoff):
                raise ValueError("BINANCE_BOUNDARY_PRICE_UNPROVEN")
            valued_at = max(valued_at, price_at)
        elif price != 1:
            raise ValueError("BINANCE_BOUNDARY_CASH_VALUE_UNPROVEN")
        fx = metadata["fx"][row["currency"]]
        valuation_day = observed.astimezone(BJT).date()
        fx_observed = datetime.fromisoformat(fx["fetched_at"])
        if (fx_observed.utcoffset() is None or fx.get("quality") != "current" or not fx.get("source", "").startswith("provider")
                or not fx_date_is_current(fx["rate_date"], valuation_day)
                or not fx_observed < cutoff):
            raise ValueError("BINANCE_BOUNDARY_FX_UNPROVEN")
        if row["currency"] == "USDT" and fx.get("valuation_currency") != "USD":
            raise ValueError("BINANCE_BOUNDARY_FX_UNPROVEN")
        valued_at = max(valued_at, fx_observed)
        total += inventory[asset] * price * Decimal(number(fx["rate"], positive=True))
    if not positive.keys() <= included:
        raise ValueError("BINANCE_BOUNDARY_POSITION_MISMATCH")
    return {"net_value_cny": number(total), "valuation_at": valued_at.isoformat(),
            "inventory_observed_at": observed.isoformat(),
            "corroboration_times": [earlier.isoformat(), later.isoformat()]}
