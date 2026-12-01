from datetime import date, datetime, timezone

from backend.services.market_data import quote_service as svc
from backend.services.market_data.schema import QuoteData
from backend.services.market_data.cache import _cache


def test_closed_session_and_source_clock_are_independent():
    now = datetime(2026, 11, 30, 4, tzinfo=timezone.utc)
    quote = QuoteData("AAPL:US", current_price=50, previous_close=40,
                      provenance={"fetched_at": now.isoformat()})
    out = svc._pack(quote, "US", now, day=date(2026, 11, 27), kind="EOD")
    assert out["freshness"] == "RECENT_CLOSE"
    assert out["market_state"] == "CLOSED"
    assert out["quote_time"] is None and out["time_precision"] == "DATE"
    assert out["change_pct"] == 25
    assert svc._pack(quote, "US", now, day=now.date(), kind="EOD") is None

    quote.data_as_of = datetime(2026, 11, 27, 22, tzinfo=timezone.utc)
    assert svc._pack(quote, "US", now, kind="DELAYED") is None  # Extended-hours timestamp.


def test_batch_partial_fallback_cache_and_disabled_isolation(monkeypatch):
    _cache.clear()
    now = datetime(2026, 11, 30, 4, tzinfo=timezone.utc)
    provider_calls = []

    def tiger(symbols, market):
        provider_calls.append((symbols, market))
        return {}, "TIGER_EMPTY"

    def av(symbol, deadline):
        assert symbol == "SPMO:US"
        q = QuoteData(symbol, current_price=124, currency="USD", source="alphavantage",
                      provenance={"fetched_at": now.isoformat()})
        return {symbol: svc._pack(q, "US", now, day=date(2026, 11, 27), kind="EOD")}, ""

    monkeypatch.setattr(svc, "_tiger", tiger)
    monkeypatch.setattr(svc, "_av", av)
    request = ["SPMO:US", "SPMO.US", "IB01:LSE", "not-a-symbol"]
    out = svc.market_quotes(request, allow_network=True)
    assert out["status"] == "PARTIAL"
    first, alias, london, invalid = out["quotes"]
    assert first == alias and first["provider"] == "alphavantage"
    assert first["reasons"] == ["TIGER_EMPTY"]
    assert london["status"] == invalid["status"] == "UNAVAILABLE"
    assert (london["con_id"], london["currency"], london["price"]) == (354802220, "USD", None)
    cached = svc.market_quotes(["SPMO:US"], allow_network=True)["quotes"][0]
    assert cached == dict(first, cache_hit=True)
    assert svc.market_quotes(["SPMO:US"], allow_network=False)["status"] == "UNAVAILABLE"
    assert provider_calls == [(["SPMO:US"], "US")]
    _cache.clear()


def test_binance_uses_trade_clock_and_separate_rolling_window(monkeypatch):
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient

    stamp = int(datetime.now(timezone.utc).timestamp() * 1000)

    def transport(path, query, headers):
        import json
        assert "X-MBX-APIKEY" not in headers
        payload = {
            "/api/v3/time": {"serverTime": stamp},
            "/api/v3/aggTrades": [{"p": "105", "T": stamp - 1000}],
            "/api/v3/ticker/24hr": {"symbol": "BTCUSDT", "openTime": stamp - 86400000, "closeTime": stamp,
                                    "openPrice": "100", "lastPrice": "106", "volume": "25", "quoteVolume": "2600"},
        }[path]
        return 200, {}, json.dumps(payload).encode()

    monkeypatch.setattr(BinanceReadonlyClient, "_send", lambda self, *args: transport(*args))
    _cache.clear()
    result = svc.market_quotes(["BTCUSDT"], allow_network=True)["quotes"][0]
    assert result["currency"] == "USDT" and result["price"] == 105
    assert result["change_basis"] == "ROLLING_24H_OPEN" and result["change"] == 6
    assert result["previous_close"] is None and result["volume_unit"] == "BTC"
    assert result["freshness"] == "REALTIME"
    _cache.clear()


def test_public_binance_client_never_uses_signed_routes():
    import pytest
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient

    client = BinanceReadonlyClient.public_market_data()
    client.transport = lambda *args: pytest.fail("Network forbidden")
    for path in ("/api/v3/account", "/api/v3/myTrades", "/api/v3/order"):
        with pytest.raises(ValueError, match="BINANCE_READONLY_ENDPOINT_REQUIRED"):
            client.get(path)

def test_tiger_daily_fallback_ignores_unfinished_bar(monkeypatch):
    import pandas as pd

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 30, 4, 30, tzinfo=tz)

    monkeypatch.setattr(svc, "datetime", Clock)
    bars = pd.DataFrame([
        {"symbol": "03690", "time": int(pd.Timestamp(day, tz="Asia/Hong_Kong").timestamp() * 1000),
         "close": price}
        for day, price in (("2026-11-26", 66), ("2026-11-27", 67), ("2026-11-30", 70))
    ])
    row = svc._tiger_recent_close(bars, {"03690": "3690:HK"}, "HK")["3690:HK"]
    assert row["price"] == 67 and row["previous_close"] == 66
    assert row["trading_date"] == "2026-11-27" and row["quote_time"] is None
    assert row["freshness"] == "RECENT_CLOSE" and row["market_state"] == "BREAK"


def test_futu_snapshot_batch_checks_returned_identity_and_closes_context(monkeypatch):
    import sys
    from types import SimpleNamespace
    import pandas as pd

    from backend.services.market_data import futu_quote_service

    calls = []
    class Context:
        def __init__(self, **_):
            pass

        def get_market_snapshot(self, codes):
            calls.append(codes)
            return 0, pd.DataFrame([
                {"code": "HK.03690", "last_price": 50.0, "prev_close_price": 49.0,
                 "update_time": "2026-11-30 10:12:00", "turnover": 15500, "suspension": False},
                {"code": "HK.00005", "last_price": 100.0},
            ])

        def close(self):
            calls.append("closed")

    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(OpenQuoteContext=Context))
    monkeypatch.setattr(futu_quote_service, "get_cached", lambda *_: None)
    monkeypatch.setattr(futu_quote_service, "set_cached", lambda *_: None)
    quotes = futu_quote_service.fetch_quotes(["3690:HK", "2015:HK"])
    assert calls == [["HK.03690", "HK.02015"], "closed"]
    assert list(quotes) == ["3690:HK"]
    quote = quotes["3690:HK"]
    assert quote.currency == "HKD" and quote.update_frequency == "unknown"
    assert quote.turnover == 15500 and quote.previous_close == 49
    assert quote.data_as_of.isoformat() == "2026-11-30T10:12:00+08:00"


def test_av_rate_limit_is_sanitized_and_bounded(monkeypatch):
    from backend.services.market_data import av_fundamentals_service as av

    _cache.clear()
    monkeypatch.setattr(av, "get_next_av_key", lambda: "private-sentinel")
    calls = []
    def provider(*args, **kwargs):
        calls.append(args[1])
        return {"Information": "Key private-sentinel has 25 requests per day rate limit"}

    monkeypatch.setattr(av, "_av_get", provider)
    assert svc._av("AAPL:US") == ({}, "AV_RATE_LIMITED_DAILY")
    assert svc._av("QQQ:US") == ({}, "AV_RATE_LIMITED_DAILY")
    assert calls == ["AAPL"]
    _cache.clear()
