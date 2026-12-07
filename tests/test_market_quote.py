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


def _delayed_fixture(symbol, provider):
    return dict(symbol=symbol, provider=provider, freshness="DELAYED", price_type="DELAYED",
                market_state="OPEN", access="DELAYED_ENDPOINT",
                quote_time="2026-12-01T15:00:00+00:00", fetched_at="2026-12-01T15:15:00+00:00")


def test_fast_tiger_does_not_spend_av_quota(monkeypatch):
    _cache.clear()
    monkeypatch.setattr(svc, "_tiger", lambda ids, market: (
        {s: _delayed_fixture(s, "tiger") for s in ids}, ""))
    av_calls = []
    monkeypatch.setattr(svc, "_av", lambda *args: av_calls.append(args) or ({}, "UNEXPECTED_AV"))
    row = svc.market_quotes(["NVDA:US"], allow_network=True)["quotes"][0]
    cached = svc.market_quotes(["NVDA:US"], allow_network=True)["quotes"][0]
    assert row["provider"] == "tiger" and cached == dict(row, cache_hit=True)
    assert not av_calls
    _cache.clear()


def test_slow_tiger_hedges_without_waiting_for_primary_deadline(monkeypatch):
    from threading import Event

    _cache.clear()
    monkeypatch.setattr(svc, "TIGER_HEDGE_SECONDS", 0.02)
    monkeypatch.setattr(svc, "BATCH_SECONDS", .4)
    monkeypatch.setattr(svc, "AV_EXPECTED_RESPONSE_SECONDS", .1)
    release_tiger, av_started, tiger_done = Event(), Event(), Event()

    def tiger(ids, market):
        try:
            assert release_tiger.wait(2)
            return {}, "TIGER_NETWORK_TIMEOUT"
        finally:
            tiger_done.set()

    def av(symbol, deadline):
        av_started.set()
        return ({symbol: _delayed_fixture(symbol, "alphavantage")}, "") if symbol == "AAPL:US" else ({}, "AV_ACCESS_DENIED")

    monkeypatch.setattr(svc, "_tiger", tiger)
    monkeypatch.setattr(svc, "_av", av)
    try:
        # No wait for the slow primary is needed if the entire US request is satisfied.
        out = svc.market_quotes(["AAPL:US"], allow_network=True)
        assert (out["status"], out["quotes"][0]["provider"]) == ("OK", "alphavantage")
        assert av_started.is_set() and not tiger_done.is_set()
        with svc._IO_LOCK:
            assert ("TIGER_US", "US") in svc._INFLIGHT
        repeated = svc.market_quotes(["NVDA:US"], allow_network=True)
        assert repeated["quotes"][0]["reasons"][:2] == ["TIGER_US_IN_FLIGHT", "AV_ACCESS_DENIED"]
    finally:
        release_tiger.set()
        assert tiger_done.wait(1)
        _cache.clear()


def test_av_pacing_distinguishes_queued_budget_cancellation_and_network(monkeypatch):
    from threading import Event
    import time
    from backend.services.market_data import av_fundamentals_service as av

    next_slot = time.monotonic() + 5
    monkeypatch.setattr(av, "_NEXT_REQUEST", next_slot)
    canceled = Event()
    canceled.set()
    assert av._av_get("GLOBAL_QUOTE", "NVDA", "fixture", cancel=canceled) == {"_av_error": "canceled"}
    assert av._av_get("GLOBAL_QUOTE", "NVDA", "fixture", deadline=time.monotonic()+.1) == {
        "_av_error": "pacing_queue_budget_exhausted"}
    assert av._NEXT_REQUEST == next_slot
    monkeypatch.setattr(av, "_NEXT_REQUEST", 0)
    def timeout(*args, **kwargs):
        raise TimeoutError()
    monkeypatch.setattr(av.urllib.request, "urlopen", timeout)
    assert av._av_get("GLOBAL_QUOTE", "NVDA", "fixture") == {"_av_error": "network_timeout"}


def test_fallback_keeps_valid_symbol_when_another_is_denied(monkeypatch):
    _cache.clear()
    monkeypatch.setattr(svc, "_tiger", lambda *args: ({}, "TIGER_NETWORK_TIMEOUT"))
    monkeypatch.setattr(svc, "_av", lambda symbol, deadline: (
        ({symbol: _delayed_fixture(symbol, "alphavantage")}, "") if symbol == "AAPL:US"
        else ({}, "AV_DELAYED_ENTITLEMENT_DENIED")))
    result = svc.market_quotes(["AAPL:US", "NVDA:US"], allow_network=True)
    assert result["status"] == "PARTIAL"
    good, bad = result["quotes"]
    assert good["status"] == "AVAILABLE" and good["reasons"] == ["TIGER_NETWORK_TIMEOUT"]
    assert bad["reasons"] == ["TIGER_NETWORK_TIMEOUT", "AV_DELAYED_ENTITLEMENT_DENIED",
                              "NO_QUALIFIED_SOURCE"]
    _cache.clear()


def test_lse_does_not_compete_with_an_in_flight_us_av_fallback(monkeypatch):
    _cache.clear()
    calls = []
    monkeypatch.setattr(svc, "_tiger", lambda *args: ({}, "TIGER_NETWORK_TIMEOUT"))
    monkeypatch.setattr(svc, "_lse_cache_path", lambda symbol: None)

    def us_av(symbol, deadline):
        calls.append(("start", symbol))
        time.sleep(.06)
        calls.append(("done", symbol))
        return {symbol: _delayed_fixture(symbol, "alphavantage")}, ""

    def london_av(symbol, deadline):
        calls.append(("start", symbol))
        return {}, "LSE_TEST_NO_CLOSE"

    import time
    monkeypatch.setattr(svc, "_av", us_av)
    monkeypatch.setattr(svc, "_lse_close", london_av)
    try:
        result = svc.market_quotes(["AAPL:US", "CBU3:LSE"], allow_network=True)
        assert result["status"] == "PARTIAL"
        assert calls == [("start", "AAPL:US"), ("done", "AAPL:US"), ("start", "CBU3:LSE")]
    finally:
        _cache.clear()


def test_lse_still_runs_after_tiger_makes_us_hedge_redundant(monkeypatch):
    from threading import Event

    _cache.clear()
    us_av_started, us_av_done = Event(), Event()
    monkeypatch.setattr(svc, "TIGER_HEDGE_SECONDS", .02)
    monkeypatch.setattr(svc, "_lse_cache_path", lambda symbol: None)

    def tiger(symbols, market):
        assert us_av_started.wait(2)
        return {symbol: _delayed_fixture(symbol, "tiger") for symbol in symbols}, ""

    def us_av(symbol, deadline):
        us_av_started.set()
        try:
            assert svc._CURRENT_JOB.get().stop.wait(2)
            return {}, "AV_CANCELED"
        finally:
            us_av_done.set()

    monkeypatch.setattr(svc, "_tiger", tiger)
    monkeypatch.setattr(svc, "_av", us_av)
    monkeypatch.setattr(svc, "_lse_close", lambda *args: ({}, "LSE_ATTEMPTED"))
    try:
        result = svc.market_quotes(["AAPL:US", "CBU3:LSE"], allow_network=True)
        assert result["quotes"][0]["provider"] == "tiger"
        assert result["quotes"][1]["reasons"] == ["LSE_ATTEMPTED", "NO_QUALIFIED_SOURCE"]
        assert us_av_done.wait(1)
    finally:
        _cache.clear()


def test_us_informational_sessions_use_calendar_and_new_york_time():
    from exchange_calendars import get_calendar

    calendar = get_calendar("XNYS")
    expectations = {
        "2026-12-07T08:59:00+00:00": "CLOSED",
        "2026-12-07T09:00:00+00:00": "PRE_MARKET",
        "2026-12-07T14:30:00+00:00": "REGULAR",
        "2026-12-07T21:00:00+00:00": "AFTER_HOURS",
        "2026-12-08T01:00:00+00:00": "CLOSED",
        "2026-07-06T08:00:00+00:00": "PRE_MARKET",
        "2026-11-27T18:00:00+00:00": "AFTER_HOURS",
        "2026-11-27T22:00:00+00:00": "CLOSED",
        "2026-11-26T14:00:00+00:00": "CLOSED",
        "2026-12-06T14:00:00+00:00": "CLOSED",
    }
    for stamp, expected in expectations.items():
        assert svc._us_session_window(calendar, datetime.fromisoformat(stamp))[0] == expected


def test_current_extended_quote_has_separate_official_close_and_partial_rows(monkeypatch):
    from backend.services.market_data import av_fundamentals_service as av

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 12, 7, 14, 8, tzinfo=tz)

    def tiger(symbols, market):
        return {
            symbol: svc._pack(
                QuoteData(symbol, current_price=100, currency="USD", source="tiger",
                          previous_close=90, provenance={"fetched_at": Clock.now(timezone.utc).isoformat()}),
                market, Clock.now(timezone.utc), day=date(2026, 12, 4), kind="EOD")
            for symbol in symbols
        }, ""

    requests = []

    def av_get(function, ticker, key, **kwargs):
        requests.append((function, ticker, kwargs["options"]["extended_hours"]))
        meta = {"1. Information": "DATA DELAYED BY 15 MINUTES", "2. Symbol": ticker,
                "4. Interval": "5min", "6. Time Zone": "US/Eastern"}
        if ticker == "ANT":
            meta["2. Symbol"] = "WRONG"
        def bar(close):
            return {"1. open": close, "2. high": close, "3. low": close,
                    "4. close": close, "5. volume": "100"}
        return {"Meta Data": meta, "Time Series (5min)": {
            "2026-12-04 19:55:00": bar("200"),
            "2026-12-07 08:45:00": bar("105"),
            "2026-12-07 08:50:00": bar("999"),
        }}

    _cache.clear()
    # Freeze both the quote decision clock and the bar fetch clock.
    from backend.services.market_data import public_kline
    monkeypatch.setattr(svc, "datetime", Clock)
    monkeypatch.setattr(public_kline, "datetime", Clock)
    monkeypatch.setattr(svc, "_tiger", tiger)
    monkeypatch.setattr(av, "get_next_av_key", lambda: "fixture")
    monkeypatch.setattr(av, "_av_get", av_get)
    out = svc.market_quotes(["BRK.B:US", "ANT:US"], allow_network=True, session="current")
    assert out["status"] == "PARTIAL"
    first, second = out["quotes"]
    assert first["price"] == 105 and first["change_pct"] == 5
    assert first["market_state"] == "CLOSED" and first["market_session"] == first["session"] == "PRE_MARKET"
    assert first["price_basis"] == "COMPLETED_BAR_CLOSE"
    assert first["quote_time"] == "2026-12-07T08:50:00-05:00"
    assert first["last_regular_close"]["trading_date"] == "2026-12-04"
    assert first["last_regular_close"]["price"] == 100
    assert second["price"] is None and second["last_regular_close"]["price"] == 100
    assert second["reasons"] == ["AV_BAR_IDENTITY_OR_TIMEZONE_MISMATCH"]
    again = svc.market_quotes(["BRK.B:US"], allow_network=True, session="current")["quotes"][0]
    assert again["cache_hit"] and again["quote_time"] == first["quote_time"] and again["fetched_at"] == first["fetched_at"]
    assert set(requests) == {("TIME_SERIES_INTRADAY", "BRK-B", "true"), ("TIME_SERIES_INTRADAY", "ANT", "true")}
    old = svc.market_quotes(["BRK.B:US"], allow_network=True)["quotes"][0]
    assert old["price"] == 100 and old["change"] == 10 and "market_session" not in old
    _cache.clear()


def test_after_hours_uses_same_day_formal_close_and_leaves_boundary_gaps(monkeypatch):
    clock = ["2026-12-07T21:28:00+00:00"]

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat(clock[0]).astimezone(tz)

    def legacy(symbols, *, allow_network):
        return {"quotes": [
            {"symbol": "NVDA:US", "market": "US", "provider": "tiger", "status": "AVAILABLE",
             "price": 100, "previous_close": 97, "session": "REGULAR", "price_type": "CLOSE",
             "freshness": "RECENT_CLOSE", "quote_time": "2026-12-07T21:00:00+00:00",
             "trading_date": "2026-12-07", "fetched_at": "2026-12-07T21:27:00+00:00"},
            {"symbol": "BTCUSDT:SPOT", "market": "SPOT", "status": "AVAILABLE", "price": 50},
        ]}

    def extended(symbols):
        assert list(symbols) == ["NVDA:US"]
        return {"NVDA:US": {"symbol": "NVDA:US", "price": 102, "session": "AFTER_HOURS",
                            "quote_time": "2026-12-07T21:10:00+00:00", "freshness": "DELAYED"}}, {}

    monkeypatch.setattr(svc, "datetime", Clock)
    monkeypatch.setattr(svc, "market_quotes", legacy)
    monkeypatch.setattr(svc, "_extended_quotes", extended)
    first, second = svc._current_market_quotes(["NVDA:US", "BTCUSDT"], True)["quotes"]
    assert first["change"] == 2 and first["change_pct"] == 2
    assert first["change_reference_date"] == "2026-12-07"
    assert second == legacy([], allow_network=True)["quotes"][1]

    for stamp, phase in (("2026-12-07T21:10:00+00:00", "AFTER_HOURS"),
                         ("2026-12-08T01:00:01+00:00", "CLOSED")):
        clock[0] = stamp
        # Without a complete bar from the current session, only the separate
        # formal-close object can carry a price.
        monkeypatch.setattr(svc, "_extended_quotes", lambda _: ({}, {}))
        first = svc._current_market_quotes(["NVDA:US", "BTCUSDT"], True)["quotes"][0]
        assert first["market_session"] == phase and first["price"] is None
        assert first["last_regular_close"]["price"] == 100
        assert first["current_session_available"] is False and first["overnight_supported"] is False
