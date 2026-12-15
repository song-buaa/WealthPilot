from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from backend.services.broker_sync.binance.client import BinanceReadonlyClient, Configuration
from backend.services.broker_sync.binance.period_history import normalize_spot_deposits, reconcile_spot_boundary


def test_history_transport_keeps_pinned_get_and_does_not_accept_transfer_write_parameters():
    queries = []
    def transport(path, query, headers):
        queries.append((path, query))
        return (200, {}, b'{"code":200,"snapshotVos":[]}')
    c = BinanceReadonlyClient(Configuration("1", "synthetic", "synthetic"), transport=transport)
    c.offset_ms = 0
    assert c.get("/sapi/v1/accountSnapshot", dict(type="SPOT", startTime=1, endTime=2, limit=7))["code"] == 200
    with pytest.raises(ValueError, match="PARAMETER_REJECTED"):
        c.get("/sapi/v1/asset/transfer", dict(type="MAIN_FUNDING", asset="USDT", amount=2))
    with pytest.raises(ValueError, match="ENDPOINT_REQUIRED"):
        c.get("/sapi/v1/capital/withdraw/apply", {"asset": "USDT"})
    assert len(queries) == 1 and "signature=" in queries[0][1]


def test_confirmed_spot_deposit_uses_settlement_time_and_never_conveys_complete_coverage():
    window = date(2026, 12, 1), date(2026, 12, 9)
    when = int(datetime(2026, 12, 1, 4, tzinfo=timezone.utc).timestamp()) * 1000
    row = {"walletType": 0, "transferType": 0, "status": 1, "coin": "USDT",
           "completeTime": when, "insertTime": when - 1000, "id": "111", "amount": "8"}
    events, issues = normalize_spot_deposits(json.dumps([row, {**row, "id": "222", "status": 0}]),
                                             *window, usdt_cny_by_day={})
    event, = events
    assert event["kind"] == "CASH_TRANSFER" and event["native_amount"] == "8"
    assert event["transfer_scope"] == "UNKNOWN"
    assert event["transfer_ref"] == event["source_event_id"]
    assert event["event_at"] == "2026-12-01T04:00:00+00:00"
    assert issues == ["BINANCE_DEPOSIT_FX_UNPROVEN", "BINANCE_DEPOSIT_SCOPE_REQUIRES_RECONCILIATION",
                      "BINANCE_DEPOSIT_SETTLEMENT_UNPROVEN"]


def test_spot_estimate_uses_pre_boundary_price_and_rejects_changed_inventory():
    before = datetime(2026, 12, 8, 14, tzinfo=timezone.utc)
    price_clock = before - timedelta(seconds=1)
    fx = {"quality": "current", "source": "provider", "rate_date": "2026-12-07",
          "fetched_at": before.isoformat(), "rate": "7", "valuation_currency": "USD"}
    balance = {"asset": "BTC", "free": "1", "locked": "0", "quantity": "1"}
    metadata = {"account_response_at": before.isoformat(), "complete": True, "coverage": ["SPOT_ONLY"],
                "source": "binance_spot_account", "source_completeness": "SPOT_RESPONSE_ONLY", "outside_scope": ["MARGIN", "FUTURES"],
                "unvalued_assets": [], "published_positions": {"count": 1}, "balance_inventory": [balance],
                "asset_price_times": {"BTC:CRYPTO": {"pair": "BTCUSDT", "price_as_of": price_clock.isoformat()}},
                "fx": {"USDT": fx}}
    positions = [{"symbol": "BTC:CRYPTO", "security_type": "CRYPTO_SPOT",
                  "currency": "USDT", "price": "100", "raw": balance}]
    snapshots = [{"type": "spot", "code": 0, "updateTime": int((before + timedelta(hours=hours)).timestamp()) * 1000,
                  "data": {"balances": [dict(balance)]}} for hours in (-5, 10)]
    day = date(2026, 12, 9)
    statement = {"code": 200, "snapshotVos": snapshots}
    out = reconcile_spot_boundary(day, metadata, positions, statement, unreconciled_change=False)
    assert Decimal(out["net_value_cny"]) == 700
    with pytest.raises(ValueError, match="SCOPE_UNPROVEN"):
        reconcile_spot_boundary(day, metadata, positions, statement, unreconciled_change=True)
    snapshots[-1]["data"]["balances"][0].update(free="2", quantity="2")
    with pytest.raises(ValueError, match="CONTINUITY_UNPROVEN"):
        reconcile_spot_boundary(day, metadata, positions, statement, unreconciled_change=False)
