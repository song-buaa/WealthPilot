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
    from backend.services.pattern_data import ibkr_source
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

    class Source:
        def __init__(self, *, client_id, timeout):
            assert client_id != 0

        def fetch_recent_us_trade_bars(self, tickers):
            requests.append(set(tickers))
            def stamp(value):
                return Clock.fromisoformat(value + "+00:00")
            return {
                "BRK B": ((
                    (stamp("2026-12-05T00:55:00"), 200, 100),
                    (stamp("2026-12-07T13:45:00"), 105, 100),
                    (stamp("2026-12-07T13:50:00"), 999, 100),
                ), "", Clock.now(timezone.utc)),
                "ANT": ((), "IBKR_LISTING_UNVERIFIED", None),
            }

        def shutdown(self):
            requests.append("shutdown")

    _cache.clear()
    monkeypatch.setattr(svc, "datetime", Clock)
    monkeypatch.setattr(svc, "_tiger", tiger)
    monkeypatch.setattr(ibkr_source, "IBKRHistoricalDataSource", Source)
    out = svc.market_quotes(["BRK.B:US", "ANT:US"], allow_network=True, session="current")
    assert out["status"] == "PARTIAL"
    first, second = out["quotes"]
    assert first["price"] == 105 and first["change_pct"] == 5
    assert first["market_state"] == "CLOSED" and first["market_session"] == first["session"] == "PRE_MARKET"
    assert first["price_basis"] == "COMPLETED_BAR_CLOSE"
    assert first["quote_time"] == "2026-12-07T13:50:00+00:00"
    assert first["last_regular_close"]["trading_date"] == "2026-12-04"
    assert first["last_regular_close"]["price"] == 100
    assert second["price"] is None and second["last_regular_close"]["price"] == 100
    assert second["reasons"] == ["IBKR_LISTING_UNVERIFIED"]
    again = svc.market_quotes(["BRK.B:US"], allow_network=True, session="current")["quotes"][0]
    assert again["cache_hit"] and again["quote_time"] == first["quote_time"] and again["fetched_at"] == first["fetched_at"]
    assert requests == [{"BRK B", "ANT"}, "shutdown"]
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

    def extended(symbols, phase):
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
        monkeypatch.setattr(svc, "_extended_quotes", lambda *_: ({}, {}))
        first = svc._current_market_quotes(["NVDA:US", "BTCUSDT"], True)["quotes"][0]
        assert first["market_session"] == phase and first["price"] is None
        assert first["last_regular_close"]["price"] == 100
        assert first["current_session_available"] is False and first["overnight_supported"] is False


def test_extended_delayed_fallback_keeps_source_and_does_not_reuse_old_bars(monkeypatch):
    import pandas as pd
    from backend.services.execution_plan.kline_provider import KlineResult
    from backend.services.market_data import public_kline

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 12, 10, 14, 24, tzinfo=tz)

    requested = []

    def av_rows(symbol, period, **kwargs):
        assert period == "5m" and kwargs["extended_hours"]
        requested.append(symbol)
        day = "2026-12-10" if symbol == "NVDA:US" else "2026-12-09"
        bars = pd.DataFrame([
            {"date": day + " 09:00:00", "close": 140, "volume": 3},
            {"date": day + " 09:05:00", "close": 999, "volume": 4},
        ])
        return KlineResult(bars, "alphavantage", diagnostics={"fetched_at": Clock.now(timezone.utc).isoformat()})

    monkeypatch.setattr(svc, "datetime", Clock)
    monkeypatch.setattr(public_kline, "av_rows", av_rows)
    monkeypatch.setattr(svc, "_ibkr_extended_batch", lambda symbols: (
        {}, {s: "IBKR_LISTING_MISMATCH" if s == "ANT:US" else "IBKR_TRADE_BARS_TIMEOUT" for s in symbols},
    ))
    _cache.clear()
    rows, failures = svc._extended_quotes(["NVDA:US", "AAPL:US", "ANT:US"], "PRE_MARKET")
    assert set(requested) == {"NVDA:US", "AAPL:US"}
    assert rows["NVDA:US"]["price"] == 140
    assert rows["NVDA:US"]["provider"] == "alphavantage"
    assert rows["NVDA:US"]["delayed_minutes"] == 15
    assert rows["NVDA:US"]["reasons"] == ["IBKR_TRADE_BARS_TIMEOUT"]
    assert failures == {
        "AAPL:US": ["IBKR_TRADE_BARS_TIMEOUT", "AV_EXTENDED_NO_COMPLETE_BAR_IN_CURRENT_SESSION"],
        "ANT:US": "IBKR_LISTING_MISMATCH",
    }
    repeat, failures = svc._extended_quotes(["NVDA:US"], "PRE_MARKET")
    assert repeat["NVDA:US"]["cache_hit"] is True
    assert repeat["NVDA:US"]["fetched_at"] == rows["NVDA:US"]["fetched_at"]
    assert len(requested) == 2 and not failures
    _cache.clear()


def test_ibkr_extended_distinguishes_completed_empty_timeout_and_partial(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from ib_async.wrapper import RequestError
    from backend.services.pattern_data.ibkr_source import IBKRHistoricalDataSource

    pending, canceled = {}, []
    next_id = iter(range(1, 10))

    def start(req, contract, container):
        future = asyncio.get_running_loop().create_future()
        pending[req] = future
        return future

    def request(req, contract, end, duration, size, show, rth, fmt, update, options):
        assert (end, duration, size, show, rth, fmt, update, options) == (
            "", "3600 S", "5 mins", "TRADES", False, 2, False, [],
        )
        if contract.symbol == "QQQ":
            pending[req].set_result(None)
        elif contract.symbol == "SPMO":
            pending[req].set_exception(RequestError(req, 162, "historical data response"))

    async def listing(contract):
        contract.conId, contract.primaryExchange = 123, "NASDAQ"
        return [SimpleNamespace(contract=contract)]

    source = IBKRHistoricalDataSource(timeout=0.01)
    source._ib = SimpleNamespace(
        reqContractDetailsAsync=listing,
        client=SimpleNamespace(getReqId=lambda: next(next_id), reqHistoricalData=request,
                               cancelHistoricalData=canceled.append),
        wrapper=SimpleNamespace(startReq=start, _endReq=lambda req: pending.pop(req)),
    )
    monkeypatch.setattr(source, "_ensure_connected", lambda: None)
    monkeypatch.setattr(source, "_run_on_loop", lambda call, **kwargs: asyncio.run(call()))
    outcomes = source.fetch_recent_us_trade_bars(("NVDA", "QQQ", "SPMO"))
    assert outcomes["NVDA"] == ((), "IBKR_TRADE_BARS_TIMEOUT", None)
    assert outcomes["QQQ"][:2] == ((), "IBKR_TRADE_BARS_UNAVAILABLE")
    assert outcomes["SPMO"] == ((), "IBKR_TRADE_BARS_API_ERROR_162", None)
    assert canceled == [1] and not pending
