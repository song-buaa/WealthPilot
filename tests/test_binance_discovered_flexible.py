"""Offline owner, endpoint and native quantity checks for a newly held product."""
from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.services.broker_sync.binance.client import (
    BinanceReadonlyClient, Configuration, EARN_PREFIX, receipt_candidate,
)
from backend.services.broker_sync.binance.earn import _page, receipt_assets
from backend.services.broker_sync.binance.flexible_evidence import _bridge, _legs
from backend.services.broker_sync.binance.sync_service import BinanceSyncService

NOW = 1800000000000
CFG = Configuration("42", "fake", "fake")


def inventory():
    return dict(uid=42, accountType="SPOT", balances=[
        dict(asset=code, free=str(qty), locked="0")
        for code, qty in (("LDUSDC", 1), ("LDXY7", 1), ("LDXYZ", 0), ("ETH", 3))
    ])


def test_candidate_is_bound_to_verified_account_not_a_permanent_transport_exception():
    scope = inventory()
    reader = BinanceReadonlyClient(CFG, clock=lambda: NOW/1000,
        transport=lambda path, query, headers: (200, {}, json.dumps(
            scope if path.endswith("/account") else {"total":0,"rows":[]}).encode()))
    reader.offset_ms = 0
    assert receipt_assets(scope) == {"USDC", "XY7"}
    assert receipt_candidate("LDXY7") == "XY7"
    for code in (None, "ETH", "LD", "LDX/", "LDLDX", "LDé"):
        assert receipt_candidate(code) is None
    with pytest.raises(ValueError):
        _page(reader, "position", {}, asset="USDC")
    reader.get("/api/v3/account", {"omitZeroBalances": "false"})
    for token in ("USDC","XY7"):
        assert _page(reader, "position", {}, asset=token)["status"] == "OBSERVED_EMPTY"
    for unrelated in ("ETH","XYZ","LDXY7"):
        with pytest.raises(ValueError):
            reader.get(EARN_PREFIX+"position", {"asset":unrelated, "current":1, "size":100})
    with pytest.raises(ValueError):
        reader.get(EARN_PREFIX+"personalLeftQuota", {"productId":"XY7XYZ"})
    scope["uid"] = 43
    with pytest.raises(ValueError, match="UID_MISMATCH"):
        reader.get("/api/v3/account")
    assert not reader.held_flexible_candidates


def product(asset):
    identity = dict(asset=asset, productId="provider-code-72")

    def page(*rows):
        return dict(status="OBSERVED" if rows else "OBSERVED_EMPTY",
                    total=len(rows), rows=list(rows), observed_at=datetime.fromtimestamp(NOW/1000,timezone.utc).isoformat(),
                    page_sha256=["b"*64])

    return dict(scope=asset+"_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
                history_window_ms={"startTime":NOW-86400000, "endTime":NOW},
                endpoints={
                    "list": page(dict(identity, canRedeem=True)),
                    "position": page(dict(identity, totalAmount="11.15", canRedeem=True, collateralAmount="0",
                                          cumulativeRealTimeRewards=".15", cumulativeTotalRewards=".18",
                                          cumulativeBonusRewards=".03")),
                    "history/subscriptionRecord": page(dict(identity, time=NOW-60000, purchaseId=1, amount="12",
                                                        sourceAccount="SPOT", status="SUCCESS")),
                    "history/redemptionRecord": page(dict(identity, time=NOW-30000, redeemId=1, amount="1",
                                                        destAccount="SPOT", status="PAID")),
                    "history/rewardsRecord": page(dict(identity,time=NOW-20000,rewards=".15",type="REALTIME"),
                                                    dict(identity,time=NOW-20000,rewards=".03",type="BONUS"))})


@pytest.mark.parametrize("asset", ["BTC", "USDT", "USDC", "XY7"])
def test_authority_is_the_native_position_and_product_not_the_ld_quantity_or_naming_suffix(asset):
    obs = product(asset)
    events, _ = _bridge(obs, asset, NOW-70000, NOW)
    assert _legs(events, 0, NOW) == dict(subscribed=12, redeemed=1,
                                       rewards_paid=Decimal(".15"), bonus_paid=Decimal(".03"))
    assert _legs(events,0,NOW-60000)["subscribed"] == 0


@pytest.mark.parametrize("route,changes", [
    ("list", {"productId": "conflicting-code"}),
    ("position", {"asset":"OTHER"}),
    ("position", {"canRedeem": False}),
    ("position", {"collateralAmount":".01"}),
    ("position", {"totalAmount":"11.18"}),
    ("history/redemptionRecord", {"destAccount":"FUNDING"}),
    ("history/subscriptionRecord", {"sourceAccount":"FUTURES"}),
    ("history/rewardsRecord", {"type":"UNKNOWN"}),
    ("history/rewardsRecord", {"time": NOW+1}),
])
def test_unsupported_product_conflicts_are_not_zeroes(route, changes):
    obs = product("XY7")
    obs["endpoints"][route]["rows"][0].update(changes)
    with pytest.raises(ValueError):
        _bridge(obs, "XY7", NOW-70000, NOW)


def test_cron_product_errors_are_isolated_and_rate_limits_stop_remaining_requests(monkeypatch):
    from backend.services.broker_sync.binance import earn
    collector = Mock(side_effect=[ValueError("BINANCE_EARN_PAGE_CONFLICT"), product("XY7"),
                                  ValueError("BINANCE_RATE_LIMITED")])
    monkeypatch.setattr(earn, "collect_product", collector)
    service = BinanceSyncService(CFG, client=SimpleNamespace(retry_after=60))
    service.market_data_limited = False
    service.extra_quotes_remaining = 2
    service.metadata = {"usdt_flexible_observation": {"qualification": "OBSERVATION_ONLY"}}
    balances = {"LD"+coin: (1, 0) for coin in ("BTC","XY7","XY8","XY9")}
    balances["XY7"] = (1,0)
    service._collect_held_products(balances)
    assert collector.call_count == 3
    assert service.metadata["btc_flexible_observation"]["qualification"] == "UNKNOWN"
    assert service.metadata["xy7_flexible_observation"] == product("XY7")
    for asset in ("xy8","xy9"):
        assert service.metadata[asset+"_flexible_observation"]["rate_limited"] is True


def test_an_account_subscription_for_another_product_is_not_the_underlying_or_zero_funding():
    obs = product("XY7")
    page = obs["endpoints"]["history/subscriptionRecord"]
    first = page["rows"][0]
    other = dict(first, productId="separate-native-product", purchaseId=3,
                 amount="900", time=NOW-70000)
    page["rows"].append(other)
    page["total"] += 1
    events, _ = _bridge(obs, "XY7", NOW-80000, NOW)
    values = _legs(events, 0, NOW)
    assert values["other_product_debit"] == 900 and values["subscribed"] == 12
    other.update(sourceAccount="FUNDING")
    with pytest.raises(ValueError):
        _bridge(obs, "XY7", NOW-80000, NOW)


def test_bounded_accrual_after_last_event_is_never_an_earlier_clock():
    obs = product("XY7")
    obs["endpoints"]["position"]["rows"][0].update(totalAmount="11.16",
        cumulativeRealTimeRewards=".16", cumulativeTotalRewards=".19")
    with pytest.raises(ValueError):
        _bridge(obs, "XY7", NOW-70000, NOW)
    events, _, remainder = _bridge(obs, "XY7", NOW-70000, NOW, with_residual=True)
    assert remainder == Decimal(".01") and _legs(events, 0, NOW)["rewards_paid"] == Decimal(".15")
    obs["endpoints"]["history/rewardsRecord"]["rows"][0]["rewards"] = ".17"
    with pytest.raises(ValueError):
        _bridge(obs, "XY7", NOW-70000, NOW, with_residual=True)


def test_market_permission_cannot_be_inherited_without_a_bound_position_or_for_a_different_day():
    seen = []
    def source(path, query, headers):
        seen.append(path)
        if path == "/api/v3/account":
            return 200, {}, json.dumps(inventory()).encode()
        if path == EARN_PREFIX+"position":
            return 200, {}, json.dumps(dict(total=1,rows=[dict(asset="XY7",productId="code")])).encode()
        return 200, {}, b"[]"
    client = BinanceReadonlyClient(CFG, clock=lambda: NOW/1000, transport=source)
    client.offset_ms = 0
    client.get("/api/v3/account")
    end = (NOW+28800000)//86400000*86400000-28800000-1
    quote = dict(symbol="XY7USDT", interval="1m", limit=1, startTime=end-59999,endTime=end)
    with pytest.raises(ValueError):
        client.get("/api/v3/klines",quote)
    _page(client, "position", {}, asset="XY7")
    assert client.get("/api/v3/klines",quote)==[]
    for change in (dict(interval="1M"), dict(limit=2),dict(startTime=end-120000),
                   dict(symbol="USDCUSDT"),dict(startTime=end-59998,endTime=end+1)):
        with pytest.raises(ValueError):
            client.get("/api/v3/klines",{**quote, **change})
    assert len(seen)==3


def test_existing_wallet_archive_resumes_for_held_and_verified_flexible_product():
    from backend.services.broker_sync.binance.sync_service import _wallet_archive_eligible
    meta = dict(source="binance_spot_account",complete=False,
                history_query=dict(terminal_page=True,pages_scanned=1,status="completed_empty"),
                unvalued_assets=[dict(asset="LDXY7",reason_code="EARN_RECEIPT_REFERENCE_ONLY")])
    assert not _wallet_archive_eligible(meta)
    meta["xy7_flexible_observation"] = product("XY7")
    assert _wallet_archive_eligible(meta)
    meta["xy7_flexible_observation"]["endpoints"]["list"]["rows"][0]["productId"]="drift"
    assert not _wallet_archive_eligible(meta)
