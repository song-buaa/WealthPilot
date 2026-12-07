"""Bounded informational bars through the existing KlineProvider registry."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import time

import pandas as pd

from backend.services.execution_plan.kline_provider import KlineProvider, KlineResult
from backend.services.market_data.cache import get_cached, set_cached

MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}
PERIODS = (*MINUTES, "1d", "1w")
OHLCV = ("open", "high", "low", "close", "volume")



def london_daily_identity(symbol):
    """Manually verified AV London USD listings, bound to the existing identity owner."""
    from backend.services.execution_batch.trusted_instruments import TRUSTED_INSTRUMENTS

    alias, _, market = symbol.partition(":")
    if market == "LSE" and alias in {"IB01", "CBU3"}:
        identity = TRUSTED_INSTRUMENTS[alias]
        if identity.currency == "USD" and identity.exchange == "LSEETF" and identity.local_symbol == alias:
            return identity
    return None


def av_rows(symbol, period, *, adjusted=False, month=None, full=False, deadline=None, cancel=None, on_stage=None, min_budget=0, extended_hours=False):
    from backend.services.market_data import av_fundamentals_service as av
    from backend.utils.symbol import symbol_to_av_ticker

    if symbol.endswith(":LSE"):
        identity = london_daily_identity(symbol)
        if not identity or period != "1d" or adjusted:
            raise ValueError("AV_LSE_RAW_DAILY_UNSUPPORTED")
        ticker = identity.local_symbol + ".LON"
    else:
        ticker = symbol_to_av_ticker(symbol)
    if extended_hours:
        if not symbol.endswith(":US") or period not in {"1m", "5m"} or adjusted:
            raise ValueError("AV_EXTENDED_BARS_UNSUPPORTED")
        if ticker == "BRK.B":
            ticker = "BRK-B"  # AV verified listing alias.
    key = av.get_next_av_key()
    if not ticker or key == "demo":
        raise ValueError("AV_NOT_CONFIGURED")
    intraday = period in MINUTES
    if intraday:
        interval = f"{MINUTES[period]}min"
        endpoint, series_key = "TIME_SERIES_INTRADAY", f"Time Series ({interval})"
        options = dict(interval=interval, adjusted="false", extended_hours=str(extended_hours).lower(), entitlement="delayed")
        if month:
            options["month"] = month
        if month or full:
            options["outputsize"] = "full"
    elif period == "1w":
        endpoint, series_key, options = "TIME_SERIES_WEEKLY", "Weekly Time Series", {}
    else:
        endpoint = "TIME_SERIES_DAILY_ADJUSTED" if adjusted else "TIME_SERIES_DAILY"
        series_key, options = "Time Series (Daily)", {"outputsize": "full" if full else "compact"}

    cache_key = f"public-kline:av:{hash(key)}:{symbol}:{period}:{adjusted}:{month}:{full}:{extended_hours}"
    if cached := get_cached(cache_key):
        if extended_hours:
            return replace(cached, diagnostics={**cached.diagnostics, "cache_hit": True})
        if not symbol.endswith(":LSE"):
            return cached
        from backend.services.market_data.quote_service import _session

        fetched = datetime.fromisoformat(cached.diagnostics["fetched_at"])
        if _session("LSE", fetched)[1] == _session("LSE", datetime.now(timezone.utc))[1]:
            return cached
    controls = {"cancel": cancel, "on_stage": on_stage, "min_budget": min_budget} if cancel is not None else {}
    payload = av._av_get(endpoint, ticker, key, timeout=5.4, options=options, deadline=deadline, **controls)
    stamp = datetime.now(timezone.utc)
    meta = payload.get("Meta Data", {}) if isinstance(payload, dict) else {}
    series = payload.get(series_key) if isinstance(payload, dict) else None
    if not isinstance(meta, dict) or not isinstance(series, dict) or not series:
        raise ValueError("AV_" + av._response_status(endpoint, payload).upper())
    if meta.get("2. Symbol") != ticker or not any(
            field.endswith(". Time Zone") and name in {"US/Eastern", "America/New_York"}
            for field, name in meta.items()):
        raise ValueError("AV_BAR_IDENTITY_OR_TIMEZONE_MISMATCH")
    if symbol.endswith(":LSE") and meta.get("1. Information") != "Daily Prices (open, high, low, close) and Volumes":
        raise ValueError("AV_RAW_DAILY_BASIS_UNVERIFIED")
    if intraday and (meta.get("4. Interval") != interval or
                     "DELAYED BY 15 MINUTES" not in str(meta.get("1. Information", ""))):
        raise ValueError("AV_BAR_INTERVAL_OR_ENTITLEMENT_UNVERIFIED")
    volume = "6. volume" if adjusted else "5. volume"
    fields = dict(zip(OHLCV, ("1. open", "2. high", "3. low", "4. close", volume)))
    if adjusted:
        fields["adjusted_close"] = "5. adjusted close"
    rows = [dict(date=label, **{field: row[raw] for field, raw in fields.items()})
            for label, row in series.items()]
    result = KlineResult(pd.DataFrame(rows), "alphavantage", period=period,
                         delayed_minutes=15 if intraday else None,
                         diagnostics={"fetched_at": stamp.isoformat(), "endpoint": endpoint,
                                      **({"extended_hours": True} if extended_hours else {})})
    set_cached(cache_key, result, 20 if intraday else 300)
    return result


class PublicKlineProvider(KlineProvider):
    """Existing transports, with a separate informational profile from PIT/execution."""
    def __init__(self, source, *, start, end, adjusted, deadline):
        self.name = source
        self.start, self.end, self.adjusted, self.deadline = start, end, adjusted, deadline

    def get_kline(self, symbol, market, period="1d", count=100):
        if time.monotonic() >= self.deadline:
            return None
        try:
            if self.name == "av" and market in {"US", "LSE"}:
                if self.start and period in MINUTES and self.start[:7] != self.end[:7]:
                    raise ValueError("AV_INTRADAY_RANGE_MUST_FIT_ONE_MONTH")
                older = self.start and date.fromisoformat(self.start) < datetime.now(timezone.utc).date()-timedelta(days=100)
                return av_rows(symbol, period, adjusted=self.adjusted,
                               month=self.start[:7] if self.start and period in MINUTES else None,
                               full=bool(older or count > 100), deadline=self.deadline)
            if self.name == "tiger" and market in {"US", "HK"} and not self.adjusted and period in {"1d", "5m"}:
                return tiger_rows(symbol, market, period, count, start=self.start, end=self.end)
            if self.name == "binance" and market == "SPOT" and period == "1m" and not self.adjusted:
                return binance_rows(count, self.start, self.end)
        except Exception:
            self._unavailable("SOURCE_DATA_OR_ENTITLEMENT_UNAVAILABLE")
            return None
        self._unavailable("MARKET_PERIOD_UNSUPPORTED")
        return None


def tiger_rows(symbol, market, period, count, *, start=None, end=None):
    from tigeropen.common.consts import QuoteRight
    from backend.services.market_data.quote_service import MARKETS, _tiger_client
    from backend.utils.symbol import symbol_to_tiger_ticker

    client = _tiger_client()
    ticker = symbol_to_tiger_ticker(symbol)
    params = {}
    if start:
        from exchange_calendars import get_calendar
        zone = get_calendar(MARKETS[market][1]).tz
        params = dict(begin_time=int(pd.Timestamp(start, tz=zone).timestamp()*1000),
                      end_time=int((pd.Timestamp(end, tz=zone)+pd.Timedelta(days=1)).timestamp()*1000))
    frame = client.get_bars([ticker], period={"1d": "day", "5m": "5min"}[period], limit=count,
                            right=QuoteRight.NR, **params)
    if frame is None or "symbol" not in frame:
        return None
    frame = frame.loc[frame["symbol"] == ticker].rename(columns={"time": "date"})
    return KlineResult(frame, "tiger", period=period, diagnostics={
        "fetched_at": datetime.now(timezone.utc).isoformat(), "timestamp_encoding": "epoch_ms"})


def binance_rows(count, start, end):
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient

    client = BinanceReadonlyClient.public_market_data(timeout=1.5)
    client.server_time()
    params = dict(symbol="BTCUSDT", interval="1m", limit=count)
    if start:
        params.update(startTime=int(pd.Timestamp(start, tz="UTC").timestamp()*1000),
                      endTime=int((pd.Timestamp(end, tz="UTC")+pd.Timedelta(days=1)).timestamp()*1000)-1)
    raw = client.get("/api/v3/klines", params)
    rows = [dict(date=row[0], **dict(zip(OHLCV, row[1:6])), end=row[6]+1) for row in raw]
    return KlineResult(pd.DataFrame(rows), "binance", period="1m", diagnostics={
        "fetched_at": datetime.now(timezone.utc).isoformat(), "timestamp_encoding": "epoch_ms",
        "exchange_clock_ms": client.exchange_time_ms()})


def observed_bars(result, market, *, at):
    """Interpret source labels within actual sessions. Separate bar clocks from fetch time."""
    from backend.services.market_data.quote_service import LSE_CLOSE_BUFFER, MARKETS, _number

    if market == "SPOT":
        calendar, zone = None, timezone.utc
    else:
        from exchange_calendars import get_calendar
        calendar = get_calendar(MARKETS[market][1])
        zone = calendar.tz
    cutoff = (datetime.fromtimestamp(result.diagnostics["exchange_clock_ms"]/1000, tz=timezone.utc)
              if market == "SPOT" else at - timedelta(minutes=result.delayed_minutes or 0))
    if result.diagnostics.get("extended_hours"):
        cutoff = min(at, datetime.fromisoformat(result.diagnostics["fetched_at"])) - timedelta(
            minutes=result.delayed_minutes or 0)
    if market == "LSE":
        cutoff = min(cutoff, datetime.fromisoformat(result.diagnostics["fetched_at"]))
    rows = {}
    for row in result.bars.to_dict("records"):
        try:
            try:
                label = (pd.to_datetime(row["date"], unit="ms", utc=True, errors="coerce").tz_convert(zone)
                         if result.diagnostics.get("timestamp_encoding") == "epoch_ms"
                         else pd.Timestamp(row["date"], tz=zone))
            except ValueError:
                continue
            if pd.isna(label):
                continue
            day = label.date()
            if result.period in MINUTES:
                start, finish = label, label + timedelta(minutes=MINUTES[result.period])
                if market == "SPOT" and row.get("end") != int(finish.timestamp()*1000):
                    continue
                if calendar is not None:
                    day_schedule = calendar.schedule.loc[day:day]
                    if day_schedule.empty:
                        continue
                    session = day_schedule.iloc[0]
                    if result.diagnostics.get("extended_hours"):
                        from backend.services.market_data.quote_service import _us_session_window

                        _, phase_start, phase_end = _us_session_window(calendar, start)
                        if phase_start is None or finish > phase_end:
                            continue
                        if (start - phase_start).total_seconds() % (60 * MINUTES[result.period]):
                            continue
                    elif not (session["open"] <= start < session["close"]):
                        continue
                    if not result.diagnostics.get("extended_hours"):
                        if pd.notna(session["break_start"]) and start < session["break_end"] and finish > session["break_start"]:
                            continue
                        phase_start = session["open"]
                        if pd.notna(session["break_end"]) and start >= session["break_end"]:
                            phase_start = session["break_end"]
                        # AV's native 60-minute bars use wall-clock hour labels,
                        # unlike the 09:30 session-anchored shorter intervals.
                        if result.source == "alphavantage" and result.period == "60m":
                            if start.minute or start.second:
                                continue
                        elif (start - phase_start).total_seconds() % (60 * MINUTES[result.period]):
                            continue
                        finish = min(finish, session["close"])
            else:
                week_start = day - timedelta(days=day.weekday()) if result.period == "1w" else day
                window = calendar.schedule.loc[week_start:week_start+timedelta(days=6) if result.period=="1w" else day]
                if window.empty or day not in {idx.date() for idx in window.index}:
                    continue
                start, finish = window.iloc[0]["open"], window.iloc[-1]["close"]
            if start > cutoff:
                continue
            values = {name: _number(row.get(name), positive=name != "volume") for name in OHLCV}
            if any(v is None for v in values.values()):
                continue
            if not (values["low"] <= min(values["open"],values["close"]) <=
                    max(values["open"],values["close"]) <= values["high"]):
                continue
            if "adjusted_close" in row:
                values["adjusted_close"] = _number(row["adjusted_close"], positive=True)
                if values["adjusted_close"] is None:
                    continue
            key = start.isoformat()
            if key in rows:
                raise ValueError("DUPLICATE_KLINE_BAR")
            completion = finish + LSE_CLOSE_BUFFER if market == "LSE" else finish
            rows[key] = dict(start_at=key, end_at=finish.isoformat(), trading_date=day.isoformat(),
                             complete=completion <= cutoff and (result.period != "1w" or day == window.index[-1].date()),
                             **values)
        except (OverflowError, TypeError, KeyError):
            continue
    return sorted(rows.values(), key=lambda row: datetime.fromisoformat(row["start_at"])), str(zone), calendar.name if calendar else "24/7"


def get_market_kline(symbol, period, count, start, end, basis, *, allow_network):
    from backend.services.execution_plan.kline_provider import KlineProviderRegistry
    from backend.services.market_data.quote_service import DIGITAL, MARKETS, quote_symbol

    symbol, market = quote_symbol(symbol)
    if period not in PERIODS or type(count) is not int or not 1 <= count <= 500:
        raise ValueError("PUBLIC_KLINE_REQUEST_INVALID")
    adjusted = basis == "adjusted_close"
    if basis not in {"raw", "adjusted_close"} or adjusted and (period != "1d" or market != "US"):
        return dict(status="UNAVAILABLE", symbol=symbol, reasons=["PRICE_BASIS_UNSUPPORTED"])
    if start or end:
        try:
            first, last = date.fromisoformat(start or ""), date.fromisoformat(end or "")
        except (ValueError, TypeError):
            raise ValueError("PUBLIC_KLINE_RANGE_INVALID") from None
        if not 0 <= (last-first).days <= 732 or start != first.isoformat() or end != last.isoformat():
            raise ValueError("PUBLIC_KLINE_RANGE_INVALID")
    if not allow_network:
        return dict(status="UNAVAILABLE", symbol=symbol, reasons=["MARKET_DATA_DISABLED"])
    begin = time.monotonic()
    london = london_daily_identity(symbol) if market == "LSE" else None
    if market == "LSE" and (not london or period != "1d"):
        return dict(status="UNAVAILABLE", symbol=symbol, requested_period=period,
                    reasons=["LSE_RAW_DAILY_IDENTITY_OR_PERIOD_UNSUPPORTED"])
    providers = {"US": ("av", "tiger"), "HK": ("tiger",), "SPOT": ("binance",), "LSE": ("av",)}.get(market, ())
    registry = KlineProviderRegistry([PublicKlineProvider(name, start=start, end=end, adjusted=adjusted,
                                     deadline=begin+6) for name in providers])
    result, _ = registry.resolve(symbol, market, period, count)
    if not result or result.period != period:
        return dict(status="UNAVAILABLE", symbol=symbol, requested_period=period,
                    reasons=["NO_QUALIFIED_KLINE_SOURCE", *registry.last_degraded_reasons])
    at = datetime.now(timezone.utc)
    # Restrict conversion of full vendor responses to the requested window.
    if result.source == "alphavantage":
        labels = result.bars["date"].astype(str).str[:10]
        if start:
            frame = result.bars[(labels >= start) & (labels <= end)]
        else:
            frame = result.bars.sort_values("date").tail(count + 200)
        result = replace(result, bars=frame)
    rows, zone, calendar = observed_bars(result, market, at=at)
    if start:
        rows = [row for row in rows if start <= row['trading_date'] <= end]
    rows = rows[-count:]
    verified_range = False
    if start and period == "1d" and market in {"US", "HK", "LSE"}:
        from exchange_calendars import get_calendar
        schedule = get_calendar(calendar).schedule.loc[start:end]
        expected = {day.date().isoformat() for day in schedule.index}
        observed = {row["trading_date"] for row in rows if row["complete"]}
        verified_range = bool(expected) and observed == expected
    partial = (not verified_range) if start else len(rows) < count
    return dict(status="PARTIAL" if rows and partial else "OK" if rows else "UNAVAILABLE",
                symbol=symbol, market=market, currency="USDT" if symbol == DIGITAL else london.currency if london else MARKETS[market][0],
                requested_period=period, period=result.period, source=result.source, timezone=zone, calendar=calendar,
                price_basis="RAW_OHLC_WITH_ADJUSTED_CLOSE" if adjusted else "RAW_OHLC",
                delayed_minutes=result.delayed_minutes, fetched_at=result.diagnostics["fetched_at"],
                timestamp_basis="PROVIDER_BAR_START" if period in MINUTES else "EXCHANGE_SESSION_BOUNDARIES",
                coverage=dict(request_start=start, request_end=end, count=len(rows),
                              first=rows[0]["start_at"] if rows else None, last=rows[-1]["end_at"] if rows else None,
                              complete_range_verified=verified_range),
                bars=rows, reasons=["OBSERVED_COVERAGE_ONLY"] if partial else [])
