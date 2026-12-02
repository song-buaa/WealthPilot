from datetime import datetime, timezone

import pandas as pd
import pytest

from backend.services.execution_plan.kline_provider import AVKlineProvider, BrokerKlineProvider, KlineResult
from backend.services.market_data import public_kline as bars
from backend.services.market_data import quote_service as quotes
from backend.services.market_data import av_fundamentals_service as av
from backend.services.market_data.cache import _cache


def test_legacy_providers_refuse_to_relabel_daily_data():
    assert AVKlineProvider().get_kline("AAPL:US", "US", "week") is None
    assert BrokerKlineProvider().get_kline("3690:HK", "HK", "5m") is None


def test_av_delayed_quote_preserves_date_and_separate_entitlement(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 30, 14, tzinfo=tz)

    monkeypatch.setattr(quotes, "datetime", Clock)
    monkeypatch.setattr(av, "get_next_av_key", lambda: "unit-test-key")
    def fake(fn, ticker, key, **kwargs):
        assert (fn, ticker, kwargs["options"]) == ("GLOBAL_QUOTE", "AAPL", {"entitlement": "delayed"})
        return {"Global Quote - DATA DELAYED BY 15 MINUTES": {
            "01. symbol": "AAPL", "05. price": "358.54", "07. latest trading day": "2026-11-27"}}

    monkeypatch.setattr(av, "_av_get", fake)
    row = quotes._av("AAPL:US")[0]["AAPL:US"]
    assert row["price"] == 358.54 and row["freshness"] == "RECENT_CLOSE"
    assert row["delayed_minutes"] == 15
    assert row["quote_time"] is None and row["time_precision"] == "DATE"


def test_delayed_av_metadata_and_early_close_filter(monkeypatch):
    _cache.clear()
    monkeypatch.setattr(av, "get_next_av_key", lambda: "unit-test-key")
    row = dict(zip(("1. open", "2. high", "3. low", "4. close", "5. volume"), (25, 27, 24, 26, 60)))
    def fake(fn, ticker, key, **kwargs):
        assert fn == "TIME_SERIES_INTRADAY"
        assert kwargs["options"] == dict(interval="5min", adjusted="false", extended_hours="false",
                                           entitlement="delayed")
        return {"Meta Data": {"1. Information": "DATA DELAYED BY 15 MINUTES", "2. Symbol": ticker,
                              "4. Interval": "5min", "6. Time Zone": "US/Eastern"},
                "Time Series (5min)": {k: row for k in (
                    "2026-11-27 12:55:00", "2026-11-27 13:00:00", "2026-11-27 15:55:00")}}

    monkeypatch.setattr(av, "_av_get", fake)
    result = bars.av_rows("AAPL:US", "5m")
    output, zone, calendar = bars.observed_bars(result, "US", at=datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc))
    assert (zone, calendar) == ("America/New_York", "XNYS")
    assert len(output) == 1 and output[0]["start_at"] == "2026-11-27T12:55:00-05:00"
    assert output[0]["complete"] is True
    assert result.delayed_minutes == 15
    assert bars.av_rows("AAPL:US", "5m") is result
    _cache.clear()


def test_incomplete_intraday_bar_checks_entitlement_cutoff():
    row = dict(date="2026-11-30 10:00:00", open=24, high=26, low=23, close=25, volume=10)
    chart = KlineResult(pd.DataFrame([row]), "alphavantage", period="5m", delayed_minutes=15)
    at = datetime(2026, 11, 30, 15, 18, tzinfo=timezone.utc)
    result, _, _ = bars.observed_bars(chart, "US", at=at)
    assert len(result) == 1 and result[0]["complete"] is False
    assert quotes._bar_reference("AAPL:US", "US", chart, result, at) is None


def test_kline_guardrails_and_window_partial(monkeypatch):
    at = datetime.now(timezone.utc)
    row = dict(date="2026-11-27", open=24, high=26, low=23, close=25, volume=10)
    monkeypatch.setattr(bars, "av_rows", lambda *a, **k: KlineResult(
        pd.DataFrame([row]), "alphavantage", period="1d", diagnostics={"fetched_at": at.isoformat()}))
    result = bars.get_market_kline("AAPL:US", "1d", 5, "2026-11-25", "2026-11-27", "raw",
                                    allow_network=True)
    assert result["status"] == "PARTIAL" and result["period"] == "1d"
    assert result["bars"][0]["complete"] and result["bars"][0]["trading_date"] == "2026-11-27"
    closed_range = bars.get_market_kline("AAPL:US", "1d", 5, "2026-11-26", "2026-11-27", "raw",
                                          allow_network=True)
    assert closed_range["status"] == "OK" and closed_range["coverage"]["complete_range_verified"]
    with pytest.raises(ValueError, match="RANGE_INVALID"):
        bars.get_market_kline("AAPL:US", "1d", 10, "2026-11-27", None, "raw", allow_network=True)
    result = bars.get_market_kline("AAPL:US", "1d", 5, None, None, "raw", allow_network=False)
    assert result["reasons"] == ["MARKET_DATA_DISABLED"]


def test_av_hourly_uses_native_wall_clock_buckets():
    base = dict(open=24, high=26, low=23, close=25, volume=10)
    chart = KlineResult(pd.DataFrame([dict(date=f"2026-11-27 {label}", **base)
                                     for label in ("10:00:00", "11:00:00", "12:00:00", "13:00:00")]),
                        "alphavantage", period="60m", delayed_minutes=15)
    result, _, _ = bars.observed_bars(chart, "US", at=datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc))
    assert len(result) == 3 and all(row["complete"] for row in result)
    assert result[-1]["end_at"] == "2026-11-27T13:00:00-05:00"


def test_hk_snapshot_outside_regular_session_uses_completed_intraday_reference(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 30, 10, 0, tzinfo=tz)

    def epoch(value):
        return int(pd.Timestamp(value, tz="Asia/Hong_Kong").timestamp()*1000)

    class Client:
        def get_stock_briefs(self, symbols, *, include_hour_trading):
            assert symbols == ["03690"] and not include_hour_trading
            return pd.DataFrame([dict(symbol="03690", latest_price=75,
                                      latest_time=epoch("2026-11-30 16:10:00"))])

        def get_bars(self, symbols, *, period, limit, right):
            assert symbols == ["03690"] and period == "5min" and limit == 3
            return pd.DataFrame([dict(symbol="03690", time=epoch("2026-11-30 15:55:00"),
                                      open=70, high=72, low=69, close=71, volume=200)])

    monkeypatch.setattr(quotes, "_tiger_client", Client)
    monkeypatch.setattr(quotes, "datetime", Clock)
    result, reason = quotes._tiger(["3690:HK"], "HK")
    assert reason == "TIGER_SNAPSHOT_NO_QUALIFIED_PRICE"
    row = result["3690:HK"]
    assert row["price"] == 71 and row["price_basis"] == "COMPLETED_BAR_CLOSE"
    assert row["quote_time"] == "2026-11-30T16:00:00+08:00"


def test_complete_daily_window_still_capped_by_count(monkeypatch):
    from exchange_calendars import get_calendar

    sessions = get_calendar("XNYS").sessions_in_range("2024-01-02", "2025-06-01")[:252]
    dates = [session.date().isoformat() for session in sessions]
    frame = pd.DataFrame([
        dict(date=day, open=24, high=26, low=23, close=25, volume=10) for day in dates
    ])
    monkeypatch.setattr(bars, "av_rows", lambda *a, **k: KlineResult(
        frame, "alphavantage", period="1d",
        diagnostics={"fetched_at": "2025-06-01T20:00:00+00:00"}))

    def query(count, start=None, end=None):
        return bars.get_market_kline("QQQ:US", "1d", count, start, end, "raw", allow_network=True)

    clipped = query(100, dates[0], dates[-1])
    assert clipped["coverage"]["count"] == 100
    assert clipped["coverage"]["complete_range_verified"] is False
    full = query(300, dates[0], dates[-1])
    assert full["coverage"]["complete_range_verified"] is True
    assert [bar["trading_date"] for bar in full["bars"] if bar["complete"]] == dates
    no_range = query(21)
    assert [bar["trading_date"] for bar in no_range["bars"]] == dates[-21:]
    assert no_range["coverage"]["complete_range_verified"] is False


def test_london_raw_close_listing_calendar_and_last_good(monkeypatch, tmp_path):
    class LondonClock(datetime):
        at = datetime(2026, 12, 2, 13, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz):
            return cls.at.astimezone(tz)

    _cache.clear()
    monkeypatch.setattr(quotes, "datetime", LondonClock)
    monkeypatch.setattr(bars, "datetime", LondonClock)
    monkeypatch.setenv("WEALTHPILOT_FX_DAILY_CACHE", str(tmp_path / "fx-daily.json"))
    monkeypatch.setattr(av, "get_next_av_key", lambda: "unit-test-key")
    calls = []

    def daily(endpoint, ticker, key, **kwargs):
        assert endpoint == "TIME_SERIES_DAILY"
        assert ticker in {"IB01.LON", "CBU3.LON"}
        calls.append(ticker)
        price = {"IB01.LON": 122.8, "CBU3.LON": 126.45}[ticker]
        row = {"1. open": price, "2. high": price + 1, "3. low": price - 1, "4. close": price, "5. volume": 10}
        return {"Meta Data": {"1. Information": "Daily Prices (open, high, low, close) and Volumes",
                              "2. Symbol": ticker, "5. Time Zone": "US/Eastern"},
                "Time Series (Daily)": {"2026-12-02": dict(row, **{"4. close": price + .5}), "2026-12-01": row}}

    monkeypatch.setattr(av, "_av_get", daily)
    try:
        requested = ["IB01:LSE", "CBU3:LSE"]
        initial = quotes.market_quotes(requested, allow_network=True)
        assert initial["status"] == "OK"
        assert [row["price"] for row in initial["quotes"]] == [122.8, 126.45]
        for row in initial["quotes"]:
            assert row["price_basis"] == "RAW_DAILY_CLOSE" and row["currency"] == "USD"
            assert row["trading_date"] == "2026-12-01" and row["quote_time"] is None
            assert row["time_precision"] == "DATE" and row["freshness"] == "RECENT_CLOSE"
        _cache.clear()
        assert all(row["cache_hit"] for row in quotes.market_quotes(requested, allow_network=True)["quotes"])
        assert sorted(calls) == ["CBU3.LON", "IB01.LON"]
        # A pre-close provider response cannot become a completed bar as the clock advances.
        cached_chart = bars.av_rows("IB01:LSE", "1d")
        after_close = datetime(2026, 12, 2, 16, 46, tzinfo=timezone.utc)
        candles, _, _ = bars.observed_bars(cached_chart, "LSE", at=after_close)
        assert candles[-1]["trading_date"] == "2026-12-02" and not candles[-1]["complete"]
        LondonClock.at = after_close
        assert bars.av_rows("IB01:LSE", "1d") is not cached_chart
        assert calls.count("IB01.LON") == 3
        with pytest.raises(ValueError, match="AV_LSE_RAW_DAILY_UNSUPPORTED"):
            bars.av_rows("CBU3:LSE", "1d", adjusted=True)
        with pytest.raises(ValueError, match="AV_LSE_RAW_DAILY_UNSUPPORTED"):
            bars.av_rows("OTHER:LSE", "1d")
        LondonClock.at = datetime(2026, 12, 3, 19, tzinfo=timezone.utc)
        _cache.clear()
        monkeypatch.setattr(av, "_av_get", lambda *a, **kw: {"Information": "no data"})
        fallback = quotes.market_quotes(requested, allow_network=True)
        for row in fallback["quotes"]:
            assert row["freshness"] == "STALE" and "LSE_LAST_GOOD_CLOSE" in row["reasons"]
    finally:
        _cache.clear()
