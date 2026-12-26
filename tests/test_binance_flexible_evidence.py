"""Offline, native-unit Flexible references. No authenticated network."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from backend.services.broker_sync.binance.client import EARN_PREFIX, _valid_earn_parameters
from backend.services.broker_sync.binance.earn import collect_btc
from backend.services.broker_sync.binance.flexible_evidence import (
    _bridge, _inspect, _legs, _position, _raw, read_evidence,
)


def test_btc_reuses_verified_cron_and_leaves_usdt_scope_and_quota_separate():
    client = Mock()
    client.exchange_time_ms.return_value = 1800000000000
    client.get.return_value = dict(rows=[], total=0)
    good = dict(scope="USDT_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY", rate_limited=False)
    observed = collect_btc(client, good)
    assert observed["scope"] == "BTC_FLEXIBLE_ONLY" and len(observed["endpoints"]) == 5
    client.server_time.assert_not_called()
    assert len(client.get.call_args_list) == 5
    for call in client.get.call_args_list:
        url, params = call.args
        assert url.startswith(EARN_PREFIX) and params["asset"] == "BTC"
        assert _valid_earn_parameters(url, params)
        assert not _valid_earn_parameters(url, dict(params, asset="USDC"))
    assert not _valid_earn_parameters(EARN_PREFIX+"personalLeftQuota", {"productId":"BTC001"})
    for variant in (dict(rate_limited=True), dict(qualification="UNKNOWN"), dict(scope="WRONG")):
        with pytest.raises(ValueError):
            collect_btc(client, {**good, **variant})
    assert len(client.get.call_args_list) == 5


def test_btc_terminal_and_scope_errors_never_become_empty():
    client = Mock()
    accepted = dict(scope="USDT_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY", rate_limited=False)
    client.get.return_value = dict(total=1, rows=[])
    with pytest.raises(ValueError, match="PAGE_CONFLICT"):
        collect_btc(client, accepted)
    client.get.return_value = dict(total=1, rows=[dict(asset="USDT", productId="USDT001")])
    with pytest.raises(ValueError, match="SCOPE_INVALID"):
        collect_btc(client, accepted)
    client.get.side_effect = ValueError("BINANCE_RATE_LIMITED")
    with pytest.raises(ValueError, match="RATE_LIMITED"):
        collect_btc(client, accepted)
    assert client.get.call_count == 3


def sample():
    now = 1700000000000
    row = dict(asset="BTC", productId="BTC001")

    def page(*rows):
        return dict(total=len(rows), rows=list(rows), status="OBSERVED" if rows else "OBSERVED_EMPTY",
                    page_sha256=["a"*64], observed_at=datetime.fromtimestamp(now/1000, timezone.utc).isoformat())

    return dict(scope="BTC_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
                history_window_ms=dict(startTime=now-100000, endTime=now), endpoints={
                    "position": page(dict(row, canRedeem=True, collateralAmount="0", totalAmount="3.1",
                                          cumulativeTotalRewards=".1", cumulativeRealTimeRewards=".1",
                                          cumulativeBonusRewards="0")),
                    "history/subscriptionRecord":page(dict(row, sourceAccount="SPOT", purchaseId=13,
                                amount="3", status="SUCCESS", time=now-90000)),
                    "history/redemptionRecord":page(),
                    "history/rewardsRecord":page(dict(row, rewards=".1", type="REALTIME", time=now-1000)),
                })


def test_reconstruct_native_zero_without_double_counting_settled_rewards():
    data = sample()
    end = data["history_window_ms"]["endTime"]
    events, _ = _bridge(data, "BTC", end-100000, end)
    assert _legs(events, 0, end-1000) == dict(subscribed=3, redeemed=0, rewards_paid=0)
    assert _legs(events, end-1000, end)["rewards_paid"] == Decimal(".1")
    # More cumulative rewards than posted events is valid for a direct
    # observation but cannot manufacture an earlier position.
    data["endpoints"]["history/rewardsRecord"].update(total=0, status="OBSERVED_EMPTY", rows=[])
    assert _inspect(data, "BTC", since=end-100000, through=end)[0] == Decimal("3.1")
    with pytest.raises(ValueError):
        _bridge(data, "BTC", end-100000, end)


@pytest.mark.parametrize("route,changes", [
    ("position", {"collateralAmount": "0.1"}),
    ("position", {"totalAmount": "4"}),
    ("position", {"canRedeem": False}),
    ("position", {"productId": "BTC999"}),
    ("history/subscriptionRecord", {"sourceAccount":"FUNDING"}),
    ("history/subscriptionRecord", {"amtFromSpot":"2.8", "amtFromFunding":"0.2"}),
    ("history/subscriptionRecord", {"status":"PENDING"}),
    ("history/rewardsRecord", {"type":"BONUS"}),
])
def test_cash_bridge_rejects_inconsistent_or_encumbered_receipts(route, changes):
    data = sample()
    data["endpoints"][route]["rows"][0].update(changes)
    end = data["history_window_ms"]["endTime"]
    with pytest.raises(ValueError):
        _bridge(data, "BTC", end-100000, end)


def test_digest_owner_and_other_assets_fail_closed(tmp_path, monkeypatch):
    from backend.services.broker_sync.binance import flexible_evidence as mod
    import base64
    import hashlib
    raw = b'{"owner":"other"}'
    packet = dict(owner="bound", earn=dict(envelope_b64=base64.b64encode(raw), sha256=hashlib.sha256(raw).hexdigest()))
    with pytest.raises(ValueError):
        _raw(packet,"earn")
    assert read_evidence(None, 1, "other", NS(source="BINANCE_SPOT", portfolio_id=1,
                         owner_digest="different", account_ref="opaque"), None, folder=tmp_path) is None
    monkeypatch.setattr(mod, "_reference", lambda *args: ({"observed_at":"2026-03-01T11:00:00+00:00"},
        dict(source="binance_spot_account", source_completeness="SPOT_RESPONSE_ONLY",
             balance_inventory=[dict(asset=x,free="2",locked="0",quantity="2") for x in ("BTC","USDT","ETH")])))
    with pytest.raises(ValueError):
        _position(None, 1, "own", None, {}, None, {})


def test_natural_bridge_preserves_internal_subscription_and_pending_accrual(tmp_path, monkeypatch):
    from datetime import date, timedelta
    from backend.services.broker_sync.binance import flexible_evidence as mod
    from backend.services.portfolio_history import spot_wallet_archive

    first = date(2027, 1, 6)
    period = NS(start=first, end=first + timedelta(days=1))
    book = NS(source="BINANCE_SPOT", portfolio_id=3, account_ref="opaque",
              owner_digest=mod.owner_digest(3,"BINANCE_SPOT","same","opaque"))

    def direct(asset, day, gain, position):
        end = mod._ms(day) - 7200000
        obs = sample()
        obs["scope"] = asset + "_FLEXIBLE_ONLY"
        obs["history_window_ms"] = dict(startTime=end-86400000*29,endTime=end)
        for name, page in obs["endpoints"].items():
            for row in page["rows"]:
                row.update(asset=asset, productId=asset+"001")
            if name == "position":
                page.update(observed_at=mod._utc(end))
                page["rows"][0].update(totalAmount=position, cumulativeTotalRewards=gain,
                                       cumulativeRealTimeRewards=gain)
            elif asset == "USDT" and name == "history/subscriptionRecord" and day > first:
                page["rows"][0].update(amount="2", time=end-3000000)
            elif name == "history/rewardsRecord" and day > first:
                page["rows"][0].update(rewards="0.2", time=end-4000000)
            else:
                page.update(total=0,status="OBSERVED_EMPTY",rows=[])
        return obs

    def point(_, *args):
        day = args[-2]
        cash = "2" if day == first else "0"
        btc = direct("BTC", day, "0.1" if day == first else "0.4", "3.1" if day == first else "3.4")
        usdt = direct("USDT", day, "0.1" if day == first else "0.4", "4.1" if day == first else "6.4")
        usdt["spot_observation"] = dict(free=cash,locked="0")
        return (dict(earn={}, observed_at=mod._utc(mod._ms(day)-7300000),terminal_page=True,
                     execution_status="completed_empty",run_id=day.day),
                dict(btc_flexible_observation=btc, usdt_flexible_observation=usdt),
                dict(BTC=Decimal("0"),USDT=Decimal(cash),LDBTC=Decimal("9"),LDUSDT=Decimal("11")))

    monkeypatch.setattr(mod, "_position", point)
    monkeypatch.setattr(spot_wallet_archive, "read_wallet_window", lambda *a: dict(evidence_sha256="a"*64))
    def read():
        return mod.read_evidence(None,3,"same",book,period,folder=tmp_path,boundaries=(1,2))
    result = read()
    assert result["qualification"] == "CONDITIONAL_NATIVE_REFERENCE"
    assert result["principal_qualified"] is False
    assert result["wallet_coverage"] == "PRIOR_CLOSED_WINDOW_ONLY"
    assert result["opening"]["inventory"] == {"BTC":"3.1", "USDT":"6.1"}
    assert result["closing"]["inventory"] == {"BTC":"3.4", "USDT":"6.4"}
    assert result["activity"]["USDT"]["subscribed"] == "2"
    for asset in ("BTC","USDT"):
        assert result["activity"][asset]["realtime_delta"] == "0.1"
        assert result["activity"][asset]["rewards_paid"] == "0.2"
        assert result["activity"][asset]["cumulative_movement"] == "0.3"

    def late(*args):
        result, meta, inv = point(*args)
        meta["btc_flexible_observation"]["history_window_ms"]["endTime"] += 7200000
        return result, meta, inv
    monkeypatch.setattr(mod, "_position", late)
    assert read()["qualification"] == "PARTIAL"
