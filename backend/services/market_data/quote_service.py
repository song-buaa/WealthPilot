"""Read-only point quotes over existing provider transports and process cache."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import ContextVar
from datetime import date, datetime, time as wall_time, timedelta, timezone
from math import isfinite
from pathlib import Path
import os
import re
import time
from threading import Event, Lock

from backend.services.market_data.cache import get_cached, set_cached
from backend.services.market_data.schema import QuoteData
from backend.utils.symbol import normalize_symbol, parse_symbol, symbol_to_tiger_ticker

MARKETS = {"US": ("USD", "XNYS"), "HK": ("HKD", "XHKG"), "LSE": (None, "XLON")}
DIGITAL = "BTCUSDT:SPOT"
BATCH_SECONDS = 8.5
TIGER_HEDGE_SECONDS = 0.8
OTHER_PRIMARY_SECONDS = 3.2
AV_FALLBACK_LIMIT = 4
AV_EXPECTED_RESPONSE_SECONDS = 3.7
# XLON continuous close precedes the ETF closing auction and price publication.
LSE_CLOSE_BUFFER = timedelta(minutes=15)
_IO_LIMIT = 8
_IO_POOL = ThreadPoolExecutor(max_workers=_IO_LIMIT, thread_name_prefix="market-quote")
_IO_LOCK = Lock()
_INFLIGHT = set()
_CURRENT_JOB = ContextVar("quote_provider_job", default=None)
CACHE_SECONDS = 15
_FUTU_LOCK = Lock()


def quote_symbol(value):
    value = value.strip().upper()
    if value in {"BTCUSDT", DIGITAL}:
        return DIGITAL, "SPOT"
    code, market = parse_symbol(value)
    pattern = {"US": r"[A-Z][A-Z0-9.-]{0,14}", "HK": r"[0-9]{1,5}", "LSE": r"[A-Z0-9]{1,12}"}.get(market)
    if not pattern or not re.fullmatch(pattern, code):
        raise ValueError("MARKET_SYMBOL_UNSUPPORTED")
    return normalize_symbol(code, market), market


def _number(value, *, positive=False):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) and (value > 0 if positive else value >= 0) else None


def _millis(value):
    if _number(value, positive=True) is None:
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _session(market, now):
    import exchange_calendars as calendars
    import pandas as pd

    calendar = calendars.get_calendar(MARKETS[market][1])
    local_date = now.astimezone(calendar.tz).date()
    nearby = calendar.schedule.loc[local_date - timedelta(days=14):local_date]
    stamp = pd.Timestamp(now)
    close_times = nearby["close"] + LSE_CLOSE_BUFFER if market == "LSE" else nearby["close"]
    closed = nearby[close_times <= stamp]
    active = nearby[(nearby["open"] <= stamp) & (stamp < nearby["close"])]
    if active.empty:
        state = "CLOSED"
    else:
        row = active.iloc[-1]
        state = "BREAK" if row["break_start"] <= stamp < row["break_end"] else "OPEN"
    return calendar, closed.index[-1].date() if len(closed) else None, state


def _pack(quote, market, now, *, day=None, kind="UNKNOWN", clock=None, extra=None):
    if not quote.current_price:
        return None
    session, freshness, precision = "OPEN", "UNKNOWN_FRESHNESS", None
    traded = quote.data_as_of
    if market != "SPOT":
        calendar, last_close, session = _session(market, now)
        if traded:
            local = traded.astimezone(calendar.tz)
            if local > now + timedelta(seconds=2):
                return None
            day = local.date()
            schedule = calendar.schedule.loc[day:day]
            if schedule.empty or not (schedule.iloc[0]["open"] <= traded <= schedule.iloc[0]["close"] + timedelta(seconds=1)):
                return None
        if kind == "EOD" and (last_close is None or day > last_close or calendar.schedule.loc[day:day].empty):
            return None
        if kind == "EOD" or (session == "CLOSED" and day == last_close and traded is not None
                              and traded >= schedule.iloc[0]["close"] - timedelta(seconds=2)):
            kind = "CLOSE"
            freshness = "RECENT_CLOSE" if day == last_close else "STALE"
        elif traded and day and last_close and day < last_close:
            freshness = "STALE"
    if traded:
        reference = clock or now
        age = (reference - traded).total_seconds()
        if age < -2:
            return None
        precision = "SECOND" if quote.source == "futu" else "MILLISECOND"
        if freshness == "UNKNOWN_FRESHNESS" and kind in {"REALTIME", "DELAYED"}:
            freshness = kind if age <= (120 if kind == "REALTIME" else 1800) else "STALE"
        elif freshness == "UNKNOWN_FRESHNESS" and age > 120:
            freshness = "STALE"
    elif day:
        precision = "DATE"
    change = quote.current_price - quote.previous_close if quote.previous_close is not None else None
    fields = dict(name=quote.name, price=quote.current_price, previous_close=quote.previous_close,
                  open=quote.open_price, high=quote.high_price, low=quote.low_price, volume=quote.volume,
                  turnover=quote.turnover, change=change,
                  change_pct=change / quote.previous_close * 100 if change is not None else None,
                  change_reference=quote.previous_close)
    fields.update(extra or {})
    return dict(symbol=quote.symbol, market=market, currency=quote.currency, provider=quote.source,
                market_state="HALTED" if quote.suspended else session, price_type=kind, freshness=freshness,
                quote_time=traded.isoformat() if traded else None, time_precision=precision,
                fetched_at=quote.provenance["fetched_at"], trading_date=day.isoformat() if day else None,
                session="CONTINUOUS" if market == "SPOT" else "REGULAR",
                access=quote.provenance.get("access", "UNKNOWN"), **fields,
                missing_fields=[key for key, val in fields.items() if val is None])


def _tiger_client():
    key_path, tiger_id = os.getenv("TIGER_PRIVATE_KEY_PATH"), os.getenv("TIGER_ID")
    if not (key_path and tiger_id):
        raise ValueError("TIGER_NOT_CONFIGURED")

    from tigeropen.common.consts import Language
    from tigeropen.common.util.signature_utils import read_private_key
    from tigeropen.quote.quote_client import QuoteClient
    from tigeropen.tiger_open_config import TigerOpenClientConfig
    # Use the SDK's official default quote gateway. Avoid separate domain and
    # license discovery on the latency-sensitive public quote path.
    config = TigerOpenClientConfig(sandbox_debug=False, enable_dynamic_domain=False)
    config.private_key = read_private_key(str(Path(__file__).resolve().parents[3] / key_path))
    config.tiger_id = tiger_id
    config.language = Language.zh_CN
    config.timeout = 1.5
    config.retry_max_tries = 1
    config.retry_max_time = 2
    return QuoteClient(config, is_grab_permission=False)


def _tiger(symbols, market):
    _trace("SDK_INITIALIZATION")
    try:
        client = _tiger_client()
    except ValueError:
        return {}, "TIGER_NOT_CONFIGURED"
    tickers = {symbol_to_tiger_ticker(symbol): symbol for symbol in symbols}
    us = market == "US"
    reason = "TIGER_NO_QUALIFIED_PRICE"
    _trace("NETWORK")
    try:
        frame = (client.get_stock_delay_briefs(list(tickers)) if us else
                 client.get_stock_briefs(list(tickers), include_hour_trading=False))
    except Exception as error:
        cause = error.__cause__ or error.__context__
        if isinstance(error, TimeoutError) or isinstance(cause, TimeoutError):
            reason = "TIGER_NETWORK_TIMEOUT"
        else:
            reason = "TIGER_SNAPSHOT_ACCESS_DENIED" if getattr(error, "code", None) == 4 else "TIGER_REQUEST_FAILED"
        frame = None
    _trace("PARSE")
    now = datetime.now(timezone.utc)
    if frame is None or "symbol" not in frame:
        if us:
            return {}, reason
        return _tiger_hk_missing(client, tickers, now), reason

    result = {}
    for row in frame[~frame["symbol"].duplicated(keep=False)].to_dict("records"):
        symbol = tickers.get(row["symbol"])
        if not symbol:
            continue
        price = _number(row.get("close" if us else "latest_price"), positive=True)
        quote = QuoteData(symbol, current_price=price, currency=MARKETS[market][0], source="tiger",
                          previous_close=_number(row.get("pre_close"), positive=True),
                          open_price=_number(row.get("open"), positive=True),
                          high_price=_number(row.get("high"), positive=True),
                          low_price=_number(row.get("low"), positive=True), volume=_number(row.get("volume")),
                          turnover=_number(row.get("amount")), data_as_of=_millis(row.get("time" if us else "latest_time")),
                          suspended=row.get("halted") == 1 or row.get("status") == "HALTED",
                          provenance={"fetched_at": now.isoformat(), "access": "DELAYED_ENDPOINT" if us else "SNAPSHOT_AVAILABLE"})
        # HK briefs do not label the actual entitlement/delay for each row.
        # A fresh provider clock is useful but does not prove a live subscription.
        result[symbol] = _pack(quote, market, now, kind="DELAYED" if us else "UNKNOWN",
                               extra=dict(change_basis="PREVIOUS_CLOSE", volume_unit="SHARES",
                                          turnover_currency=quote.currency))
    if not us:
        missing = {ticker: symbol for ticker, symbol in tickers.items() if not result.get(symbol)}
        if missing:
            result.update(_tiger_hk_missing(client, missing, now))
            return result, "TIGER_SNAPSHOT_NO_QUALIFIED_PRICE"
    return result, reason


def _tiger_hk_missing(client, tickers, now):
    _trace("NETWORK")
    from tigeropen.common.consts import QuoteRight
    from backend.services.execution_plan.kline_provider import KlineResult
    from backend.services.market_data.public_kline import observed_bars

    market = "HK"
    calendar, _, _ = _session(market, now)
    today = now.astimezone(calendar.tz).date()
    schedule = calendar.schedule.loc[today:today]
    result = {}
    if not schedule.empty and schedule.iloc[0]["open"] <= now:
        try:
            bars = client.get_bars(list(tickers), period="5min", limit=3, right=QuoteRight.NR)
            stamp = datetime.now(timezone.utc)
            for ticker, block in bars.groupby("symbol"):
                if ticker not in tickers:
                    continue
                frame = block.rename(columns={"time": "date"})
                chart = KlineResult(frame, "tiger", period="5m",
                    diagnostics={"timestamp_encoding": "epoch_ms", "fetched_at": stamp.isoformat()})
                rows, _, _ = observed_bars(chart, market, at=stamp)
                if quote := _bar_reference(tickers[ticker], market, chart, rows, stamp):
                    result[tickers[ticker]] = quote
        except Exception:
            # The independently qualified close can still serve missing symbols.
            pass
    missing = {ticker: symbol for ticker, symbol in tickers.items() if symbol not in result}
    if missing:
        try:
            frame = client.get_bars(list(missing), period="day", limit=3, right=QuoteRight.NR)
            result.update(_tiger_recent_close(frame, missing, market))
        except Exception:
            pass
    return result


def _tiger_recent_close(frame, tickers, market):
    now = datetime.now(timezone.utc)
    calendar, cutoff, _ = _session(market, now)
    if frame is None or "symbol" not in frame or cutoff is None:
        return {}
    results = {}
    for ticker, data in frame.groupby("symbol"):
        if ticker not in tickers:
            continue
        by_day = {}
        for row in data.to_dict("records"):
            clock = _millis(row.get("time"))
            price = _number(row.get("close"), positive=True)
            if not (clock and price):
                continue
            day = clock.astimezone(calendar.tz).date()
            if day <= cutoff and not calendar.schedule.loc[day:day].empty:
                by_day[day] = row if day not in by_day else None
        dates = sorted(by_day)
        if not dates or not (row := by_day[dates[-1]]):
            continue
        previous = None
        if len(dates) > 1 and calendar.previous_session(dates[-1]).date() == dates[-2]:
            previous = (by_day[dates[-2]] or {}).get("close")
        symbol = tickers[ticker]
        quote = QuoteData(symbol, currency=MARKETS[market][0], source="tiger",
                          current_price=_number(row["close"], positive=True),
                          previous_close=_number(previous, positive=True),
                          open_price=_number(row.get("open"), positive=True),
                          high_price=_number(row.get("high"), positive=True),
                          low_price=_number(row.get("low"), positive=True), volume=_number(row.get("volume")),
                          turnover=_number(row.get("amount")),
                          provenance={"fetched_at": now.isoformat(), "access": "RAW_DAILY_BAR"})
        results[symbol] = _pack(quote, market, now, day=dates[-1], kind="EOD",
                                extra=dict(change_basis="PREVIOUS_CLOSE", volume_unit="SHARES",
                                           turnover_currency=quote.currency))
    return results


def _futu(symbols):
    _trace("NETWORK")
    import socket
    # Avoid entering the SDK reconnect loop on a host without OpenD.
    with socket.create_connection(("127.0.0.1", 11111), timeout=.2):
        pass
    from backend.services.market_data.futu_quote_service import fetch_quotes

    if not _FUTU_LOCK.acquire(blocking=False):
        return {}, "FUTU_BUSY"
    try:
        quotes = fetch_quotes(sorted(symbols), ttl=CACHE_SECONDS)
    finally:
        _FUTU_LOCK.release()
    now = datetime.now(timezone.utc)
    return {key: _pack(value, "HK", now,
                      extra=dict(change_basis="PREVIOUS_CLOSE", volume_unit="SHARES",
                                 turnover_currency=value.currency))
            for key, value in quotes.items()}, "FUTU_NO_QUALIFIED_PRICE"


def _bar_reference(symbol, market, chart, rows, now):
    calendar, _, _ = _session(market, now)
    day = now.astimezone(calendar.tz).date().isoformat()
    same_day = [row for row in rows if row["complete"] and row["trading_date"] == day]
    if not same_day:
        return None
    bar = same_day[-1]
    stamp = datetime.fromisoformat(bar["end_at"])
    quote = QuoteData(symbol, current_price=bar["close"], currency=MARKETS[market][0],
                      source=chart.source, data_as_of=stamp,
                      provenance={"fetched_at": chart.diagnostics["fetched_at"], "access": "BAR_REFERENCE"})
    result = _pack(quote, market, now, kind="DELAYED" if chart.delayed_minutes else "UNKNOWN",
                   extra=dict(price_basis="COMPLETED_BAR_CLOSE", bar_period=chart.period,
                              delayed_minutes=chart.delayed_minutes, bar_start_at=bar["start_at"]))
    if result:
        result["time_precision"] = "MINUTE"
    return result


def _av(symbol, deadline=None):
    from backend.services.market_data import av_fundamentals_service as av

    ticker, market = parse_symbol(symbol)
    key = av.get_next_av_key()
    if key == "demo":
        return {}, "AV_NOT_CONFIGURED"
    if blocked := get_cached("mcp:market_quote:av_rate_limit"):
        return {}, blocked
    deadline = deadline or time.monotonic() + 5.6
    job = _CURRENT_JOB.get()
    controls = {"cancel": job.stop, "on_stage": _trace, "min_budget": AV_EXPECTED_RESPONSE_SECONDS} if job else {}
    payload = av._av_get("GLOBAL_QUOTE", ticker, key, timeout=4.5,
                         options={"entitlement": "delayed"}, deadline=deadline, **controls)
    now = datetime.now(timezone.utc)
    calendar, last_close, state = _session(market, now)
    local_day = now.astimezone(calendar.tz).date()
    row = payload.get("Global Quote - DATA DELAYED BY 15 MINUTES") if isinstance(payload, dict) else None
    if not isinstance(row, dict) or row.get("01. symbol") != ticker:
        status = av._response_status("GLOBAL_QUOTE", payload)
        if status in {"premium", "provider_notice"} and re.search(r"not (?:yet )?entitled", av._notice(payload)):
            status = "delayed_entitlement_denied"
        if status == "rate_limited":
            scope = av._rate_limit_scope(payload) or "unknown"
            reason = "AV_RATE_LIMITED_" + scope.upper()
            set_cached("mcp:market_quote:av_rate_limit", reason, 60)
            return {}, reason
        reason = "AV_DELAYED_IDENTITY_OR_ENTITLEMENT_UNVERIFIED" if status == "missing" else "AV_" + status.upper()
        day = None
        if status in {"canceled", "budget_exhausted", "pacing_queue_budget_exhausted"}:
            return {}, reason
    else:
        try:
            day = date.fromisoformat(row["07. latest trading day"])
            if day > local_day or calendar.schedule.loc[day:day].empty:
                day = None
        except (KeyError, ValueError, TypeError):
            day = None
        reason = "AV_TRADING_DATE_UNAVAILABLE"
    minute_reason = None
    if state == "OPEN" and (day != local_day or not _number(row.get("05. price"), positive=True)):
        from backend.services.market_data.public_kline import av_rows, observed_bars
        if deadline - time.monotonic() >= AV_EXPECTED_RESPONSE_SECONDS and (job is None or not job.stop.is_set()):
            try:
                chart = av_rows(symbol, "5m", deadline=deadline, **controls)
                now = datetime.now(timezone.utc)
                bars, _, _ = observed_bars(chart, market, at=now)
                if reference := _bar_reference(symbol, market, chart, bars, now):
                    return {symbol: reference}, ""
            except (ValueError, TypeError, KeyError) as error:
                detail = str(error)
                minute_reason = detail if re.fullmatch(r"AV_[A-Z_]+", detail) else "AV_MINUTE_FALLBACK_UNAVAILABLE"
        else:
            minute_reason = "AV_MINUTE_FALLBACK_BUDGET_INSUFFICIENT"
    if not day:
        return {}, reason + (":" + minute_reason if minute_reason else "")

    price = _number(row.get("05. price"), positive=True)
    if price is None:
        return {}, "AV_NO_QUALIFIED_PRICE"
    finish = calendar.schedule.loc[day:day].iloc[0]["close"]
    is_closed_price = last_close is not None and day <= last_close and now >= finish + timedelta(minutes=15)
    quote = QuoteData(symbol, current_price=price,
                      currency="USD", source="alphavantage",
                      previous_close=_number(row.get("08. previous close"), positive=True),
                      open_price=_number(row.get("02. open"), positive=True),
                      high_price=_number(row.get("03. high"), positive=True),
                      low_price=_number(row.get("04. low"), positive=True),
                      volume=_number(row.get("06. volume")),
                      provenance={"fetched_at": now.isoformat(), "access": "DELAYED_ENDPOINT"})
    return {symbol: _pack(quote, market, now, day=day, kind="EOD" if is_closed_price else "DELAYED",
                          extra=dict(change_basis="PREVIOUS_CLOSE", volume_unit="SHARES", turnover_currency="USD",
                                     delayed_minutes=15, price_basis="GLOBAL_QUOTE_DATE_ONLY",
                                     **({"minute_fallback_reason": minute_reason} if minute_reason else {})))}, ""


def _binance():
    _trace("NETWORK")
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient

    client = BinanceReadonlyClient.public_market_data(timeout=1)
    client.server_time()
    rows = client.get("/api/v3/aggTrades", {"symbol": "BTCUSDT", "limit": 1})
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return {}, "BINANCE_INVALID_TRADE"
    row = rows[0]
    price, traded = _number(row.get("p"), positive=True), _millis(row.get("T"))
    fetched = datetime.now(timezone.utc)
    calibrated = _millis(client.exchange_time_ms())
    if not price or traded is None or calibrated is None or traded > calibrated:
        return {}, "BINANCE_INVALID_TRADE"
    stats = {}
    try:
        candidate = client.get("/api/v3/ticker/24hr", {"symbol": "BTCUSDT"})
        if isinstance(candidate, dict) and candidate.get("symbol") == "BTCUSDT":
            start, end = _millis(candidate.get("openTime")), _millis(candidate.get("closeTime"))
            if start and end and timedelta(hours=23) <= end - start <= timedelta(hours=25):
                stats = candidate
    except (ValueError, OSError):
        start, end = None, None
    quote = QuoteData(DIGITAL, name="Bitcoin / Tether Spot", currency="USDT", source="binance",
                      current_price=price, data_as_of=traded, open_price=_number(stats.get("openPrice"), positive=True),
                      high_price=_number(stats.get("highPrice"), positive=True), low_price=_number(stats.get("lowPrice"), positive=True),
                      volume=_number(stats.get("volume")), turnover=_number(stats.get("quoteVolume")),
                      provenance={"fetched_at": fetched.isoformat(), "access": "PUBLIC_SPOT"})
    anchor = quote.open_price
    last = _number(stats.get("lastPrice"), positive=True)
    delta = last - anchor if last and anchor else None
    return {DIGITAL: _pack(quote, "SPOT", fetched, kind="REALTIME", clock=calibrated,
                          extra=dict(change=delta, change_pct=delta / anchor * 100 if delta is not None else None,
                                     change_basis="ROLLING_24H_OPEN", change_reference=anchor,
                                     change_price=last, stats_start=start.isoformat() if stats else None,
                                     stats_end=end.isoformat() if stats else None,
                                     volume_unit="BTC", turnover_currency="USDT"))}, ""



def _lse_close(symbol, deadline):
    """Use the same raw daily provider and calendar as get_market_kline."""
    from backend.services.market_data.public_kline import av_rows, london_daily_identity, observed_bars

    identity = london_daily_identity(symbol)
    if not identity:
        return {}, "LSE_LISTING_UNVERIFIED"
    job = _CURRENT_JOB.get()
    controls = {"cancel": job.stop, "on_stage": _trace, "min_budget": AV_EXPECTED_RESPONSE_SECONDS} if job else {}
    try:
        chart = av_rows(symbol, "1d", deadline=deadline, **controls)
        at = datetime.now(timezone.utc)
        _, last_close, _ = _session("LSE", at)
        bars, _, _ = observed_bars(chart, "LSE", at=at)
        completed = [bar for bar in bars if bar["complete"] and bar["volume"] > 0]
        if not completed or last_close is None:
            return {}, "LSE_COMPLETED_CLOSE_UNAVAILABLE"
        latest = completed[-1]
        day = date.fromisoformat(latest["trading_date"])
    except (ValueError, TypeError, KeyError) as error:
        reason = str(error)
        return {}, reason if re.fullmatch(r"AV_[A-Z_]+", reason) else "LSE_DAILY_DATA_UNAVAILABLE"
    prior = completed[-2]["close"] if len(completed) >= 2 else None
    quote = QuoteData(symbol, current_price=latest["close"], previous_close=prior,
                      currency=identity.currency, source=chart.source, name=identity.long_name,
                      open_price=latest["open"], high_price=latest["high"], low_price=latest["low"],
                      volume=latest["volume"], provenance={"fetched_at": chart.diagnostics["fetched_at"],
                                                          "access": "RAW_DAILY_BAR"})
    row = _pack(quote, "LSE", at, day=day, kind="EOD", extra=dict(
        price_basis="RAW_DAILY_CLOSE", con_id=identity.con_id, isin=identity.isin,
        exchange=identity.exchange, identity_source=identity.verification_source,
        provider_symbol=identity.local_symbol + ".LON", turnover_currency=identity.currency,
        volume_unit="SHARES", change_basis="PREVIOUS_CLOSE"))
    return ({symbol: row}, "") if row else ({}, "LSE_COMPLETED_CLOSE_UNAVAILABLE")


def _lse_cache_path(symbol):
    from app.fx_service import configured_daily_path
    from backend.services.market_data.public_kline import london_daily_identity

    daily = configured_daily_path()
    identity = london_daily_identity(symbol)
    return daily.with_name(f"lse-close-{identity.local_symbol}.json") if daily and identity else None


def _lse_cached(symbol):
    import json

    candidate = get_cached("mcp:lse-close:" + symbol)
    if candidate is None and (path := _lse_cache_path(symbol)):
        try:
            candidate = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if not isinstance(candidate, dict):
        return None
    from backend.services.market_data.public_kline import london_daily_identity

    identity = london_daily_identity(symbol)
    if (not identity or candidate.get("symbol") != symbol or candidate.get("provider") != "alphavantage"
            or candidate.get("isin") != identity.isin or candidate.get("currency") != identity.currency
            or candidate.get("con_id") != identity.con_id or candidate.get("status") != "AVAILABLE"
            or candidate.get("provider_symbol") != identity.local_symbol + ".LON"
            or candidate.get("price_basis") != "RAW_DAILY_CLOSE" or candidate.get("time_precision") != "DATE"
            or candidate.get("quote_time") is not None
            or _number(candidate.get("price"), positive=True) is None):
        return None
    _, completed, state = _session("LSE", datetime.now(timezone.utc))
    cached_date = candidate.get("trading_date")
    try:
        if completed is None or date.fromisoformat(cached_date).isoformat() != cached_date or cached_date > completed.isoformat():
            return None
    except (TypeError, ValueError):
        return None
    return dict(candidate, market_state=state, cache_hit=True,
                freshness="RECENT_CLOSE" if cached_date == completed.isoformat() else "STALE")


def _store_lse_close(symbol, row):
    import json
    import tempfile

    set_cached("mcp:lse-close:" + symbol, row, 7 * 86400)
    path = _lse_cache_path(symbol)
    if path is None:
        return
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as handle:
            staged = Path(handle.name)
            json.dump(row, handle, allow_nan=False)
        staged.replace(path)
    except (OSError, ValueError):
        pass
    finally:
        if staged is not None:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass


class _QuoteJob:
    def __init__(self, label, symbols):
        self.label, self.symbols = label, symbols
        self.stop = Event()
        self.stage = "DISPATCH"

    def budget_reason(self):
        phase = "PACING_QUEUE" if self.stage == "PACING" else self.stage
        return self.label + "_" + phase + "_BUDGET_EXHAUSTED"


def _trace(stage):
    if job := _CURRENT_JOB.get():
        job.stage = stage


def _submit(label, scope, symbols, call, args):
    key = (label, scope)
    with _IO_LOCK:
        if key in _INFLIGHT:
            return None, label + "_IN_FLIGHT"
        if len(_INFLIGHT) >= _IO_LIMIT:
            return None, label + "_CAPACITY_UNAVAILABLE"
        _INFLIGHT.add(key)
    job = _QuoteJob(label, symbols)

    def invoke():
        token = _CURRENT_JOB.set(job)
        try:
            return call(*args)
        except Exception as error:
            if isinstance(error, TimeoutError):
                return {}, label + "_" + job.stage + "_TIMEOUT"
            return {}, label + "_" + job.stage + "_FAILED"
        finally:
            _CURRENT_JOB.reset(token)

    def release(_):
        with _IO_LOCK:
            _INFLIGHT.remove(key)

    result = _IO_POOL.submit(invoke)
    result.add_done_callback(release)
    return (result, job), None


def _query_providers(pending, candidates, collect, started, deadline):
    """Only hedge US fallback when the Tiger result is slow or insufficient."""
    jobs = {}

    def launch(route, label, scope, symbols, call, args):
        task, reason = _submit(label, scope, symbols, call, args)
        if task:
            future, job = task
            jobs[future] = (job, route)
        else:
            collect(symbols, {}, reason)

    def remove(future, *, reason=None):
        job, _ = jobs.pop(future)
        job.stop.set()
        future.cancel()
        if reason:
            collect(job.symbols, {}, reason)

    def need_av(symbol):
        quote = candidates.get(symbol)
        return not quote or quote["freshness"] == "STALE" or (
            quote["freshness"] == "RECENT_CLOSE" and quote["market_state"] == "OPEN")

    us = pending.get("US", set())
    hk = pending.get("HK", set())
    if us:
        launch("US", "TIGER_US", "US", us, _tiger, (sorted(us), "US"))
    if hk:
        launch("HK", "TIGER_HK", "HK", hk, _tiger, (sorted(hk), "HK"))
    if "SPOT" in pending:
        launch("SPOT", "BINANCE", "SPOT", {DIGITAL}, _binance, ())

    av_started, futu_started = not us, not hk
    lse = pending.get("LSE", set())
    lse_started = not lse
    hedge_at = started + TIGER_HEDGE_SECONDS
    other_at = started + OTHER_PRIMARY_SECONDS
    while True:
        for future in list(jobs):
            if future.done():
                job, _ = jobs.pop(future)
                found, reason = future.result()
                collect(job.symbols, found, reason)
        now = time.monotonic()
        if now >= deadline:
            break
        routes = {route for _, route in jobs.values()}
        if not av_started and ("US" not in routes or now >= hedge_at):
            av_started = True
            fallback = [symbol for symbol in sorted(us) if need_av(symbol)]
            if fallback and "US" in routes:
                job = next(job for job, route in jobs.values() if route == "US")
                collect(set(fallback), {}, "TIGER_US_" + job.stage + "_SLOW")
            for index, symbol in enumerate(fallback):
                if index >= AV_FALLBACK_LIMIT:
                    collect({symbol}, {}, "AV_FALLBACK_FANOUT_LIMIT")
                elif deadline - now < AV_EXPECTED_RESPONSE_SECONDS:
                    collect({symbol}, {}, "AV_FALLBACK_BUDGET_INSUFFICIENT")
                else:
                    launch("AV", "AV", symbol, {symbol}, _av, (symbol, deadline))
        if now >= other_at:
            for future, (job, route) in list(jobs.items()):
                if route in {"HK", "SPOT"}:
                    remove(future, reason=job.budget_reason())
        if not futu_started and not any(route == "HK" for _, route in jobs.values()):
            futu_started = True
            missing = {symbol for symbol in hk if symbol not in candidates or
                       candidates[symbol]["freshness"] == "STALE" or
                       candidates[symbol]["access"] in {"RAW_DAILY_BAR", "BAR_REFERENCE"}}
            if missing:
                launch("FUTU", "FUTU", "HK", missing, _futu, (missing,))

        for future, (job, route) in list(jobs.items()):
            if route == "AV" and all(not need_av(symbol) and candidates[symbol]["provider"] == "tiger"
                                     for symbol in job.symbols):
                remove(future)
            elif route == "US" and all(not need_av(symbol) for symbol in us):
                remove(future)
        if av_started and not lse_started and not any(route == "AV" for _, route in jobs.values()):
            lse_started = True
            for symbol in sorted(lse):
                if deadline - now < AV_EXPECTED_RESPONSE_SECONDS:
                    collect({symbol}, {}, "AV_LSE_FALLBACK_BUDGET_INSUFFICIENT")
                else:
                    launch("LSE", "AV_LSE", symbol, {symbol}, _lse_close, (symbol, deadline))
        if not jobs:
            return
        next_event = min(deadline, hedge_at if not av_started else deadline,
                         other_at if now < other_at else deadline)
        wait(jobs, timeout=max(0, next_event - time.monotonic()), return_when=FIRST_COMPLETED)

    for future, (job, _) in list(jobs.items()):
        remove(future, reason=job.budget_reason())


def _quality(row):
    observed = 2 if row["quote_time"] or row["price_type"] == "DELAYED" else 0
    return {"REALTIME": 4, "DELAYED": 3, "UNKNOWN_FRESHNESS": observed,
            "RECENT_CLOSE": 1, "STALE": 0}[row["freshness"]]


def _unavailable(symbol, market, reasons):
    row = dict(symbol=symbol, market=market, status="UNAVAILABLE", freshness="UNAVAILABLE",
               price=None, reasons=reasons)
    if market == "LSE":
        from backend.services.execution_batch.trusted_instruments import TRUSTED_INSTRUMENTS

        identity = TRUSTED_INSTRUMENTS.get(symbol.split(":")[0])
        if identity:
            row.update(currency=identity.currency, name=identity.long_name, con_id=identity.con_id,
                       isin=identity.isin, exchange=identity.exchange,
                       identity_source=identity.verification_source)
    return row


# The isolated research process may delegate regular public prices to the
# existing market worker. Never pass the worker's private configuration back.
regular_quote_reader = ContextVar("regular_quote_reader", default=None)


def market_quotes(raw_symbols, *, allow_network, session="regular"):
    if (not isinstance(raw_symbols, list) or not 1 <= len(raw_symbols) <= 20
            or any(not isinstance(raw, str) or not 1 <= len(raw) <= 24 for raw in raw_symbols)):
        raise ValueError("MARKET_QUOTE_BATCH_INVALID")
    if session == "current":
        return _current_market_quotes(raw_symbols, allow_network)
    if session != "regular":
        raise ValueError("MARKET_QUOTE_SESSION_INVALID")
    reader = regular_quote_reader.get()
    if allow_network and reader is not None:
        return reader(raw_symbols)
    started = time.monotonic()
    deadline = started + BATCH_SECONDS
    rows, pending, invalid, last_good = {}, {}, {}, {}
    for raw in raw_symbols:
        try:
            symbol, market = quote_symbol(raw)
        except (ValueError, AttributeError):
            invalid[raw] = dict(symbol=raw, status="UNAVAILABLE", reasons=["MARKET_SYMBOL_UNSUPPORTED"])
            continue
        cached = (_lse_cached(symbol) if market == "LSE" else get_cached("mcp:market_quote:" + symbol)) if allow_network else None
        if market == "LSE" and cached and cached["freshness"] == "STALE":
            last_good[symbol], cached = cached, None
        if cached:
            rows[symbol] = dict(cached, cache_hit=True)
        else:
            pending.setdefault(market, set()).add(symbol)
    reasons = {symbol: [] for symbols in pending.values() for symbol in symbols}
    candidates = {}

    def collect(symbols, found, reason):
        for symbol in symbols:
            if row := found.get(symbol):
                prior = candidates.get(symbol)
                if not prior or _quality(row) > _quality(prior):
                    candidates[symbol] = row
                if row.get("access") in {"RAW_DAILY_BAR", "BAR_REFERENCE"} and reason:
                    reasons[symbol].append(reason)
            elif reason:
                reasons[symbol].append(reason)

    if allow_network:
        _query_providers(pending, candidates, collect, started, deadline)
    for market, symbols in pending.items():
        for symbol in symbols:
            row = candidates.get(symbol)
            if row:
                row = dict(row, status="AVAILABLE", reasons=list(dict.fromkeys(reasons[symbol])), cache_hit=False)
                if market == "LSE":
                    previous = last_good.get(symbol)
                    if previous and previous["trading_date"] >= row["trading_date"]:
                        row = dict(previous, reasons=[*reasons[symbol], "LSE_LAST_GOOD_CLOSE"])
                    elif row["freshness"] == "RECENT_CLOSE":
                        _store_lse_close(symbol, row)
                else:
                    set_cached("mcp:market_quote:" + symbol, row, CACHE_SECONDS)
            elif symbol in last_good:
                row = dict(last_good[symbol], reasons=[*reasons[symbol], "LSE_LAST_GOOD_CLOSE"])
            else:
                why = "MARKET_DATA_DISABLED" if not allow_network else "NO_QUALIFIED_SOURCE"
                row = _unavailable(symbol, market, [*reasons[symbol], why])
            rows[symbol] = row
    ordered = [invalid[raw] if raw in invalid else rows[quote_symbol(raw)[0]] for raw in raw_symbols]
    available = sum(row["status"] == "AVAILABLE" for row in ordered)
    return dict(status="OK" if available == len(ordered) else "PARTIAL" if available else "UNAVAILABLE",
                quotes=ordered, elapsed_ms=round((time.monotonic() - started) * 1000))


def _us_session_window(calendar, stamp):
    """Informational US quote window, not an order's venue or session eligibility."""
    local = stamp.astimezone(calendar.tz)
    day = local.date()
    schedule = calendar.schedule.loc[day:day]
    if schedule.empty:
        return "CLOSED", None, None
    row = schedule.iloc[0]
    pre_open = datetime.combine(day, wall_time(4), calendar.tz)
    regular_end = row["close"].astimezone(calendar.tz)
    post_close = datetime.combine(day, wall_time(17 if regular_end.hour < 16 else 20), calendar.tz)
    if pre_open <= stamp < row["open"]:
        return "PRE_MARKET", pre_open, row["open"]
    if row["open"] <= stamp < regular_end:
        return "REGULAR", row["open"], regular_end
    if regular_end <= stamp < post_close:
        return "AFTER_HOURS", regular_end, post_close
    return "CLOSED", None, None


def _completed_us_trade_bar(symbol, observations, fetched_at, now, calendar):
    phase, start, end = _us_session_window(calendar, now)
    if phase not in {"PRE_MARKET", "AFTER_HOURS"}:
        return None
    bars = {}
    for stamp, close, volume in observations:
        if (not isinstance(stamp, datetime) or stamp.utcoffset() is None
                or stamp.second or stamp.microsecond or stamp.minute % 5 or stamp > fetched_at):
            continue
        if stamp in bars:
            return None
        bars[stamp] = _number(close, positive=True) if _number(volume, positive=True) else None
    ordered = sorted(bars)
    # An IBKR historical reply can include the ongoing bar. A later bar
    # timestamp proves the preceding interval has ended in the source data.
    for stamp in reversed(ordered[:-1]):
        finish = stamp + timedelta(minutes=5)
        if start <= stamp < finish <= end and bars[stamp] and now - finish <= timedelta(minutes=30):
            return dict(symbol=symbol, market="US", currency="USD", price=bars[stamp], provider="ibkr",
                        price_type="BAR_REFERENCE", freshness="RECENT_BAR",
                        price_basis="COMPLETED_BAR_CLOSE", delayed_minutes=None,
                        entitlement="UNVERIFIED", access="HISTORICAL_TRADES",
                        bar_period="5m", bar_start_at=stamp.isoformat(), quote_time=finish.isoformat(),
                        trading_date=stamp.astimezone(calendar.tz).date().isoformat(),
                        time_precision="MINUTE", fetched_at=fetched_at.isoformat(), session=phase,
                        cache_hit=False)
    return None


def _ibkr_extended_batch(symbols):
    from backend.services.pattern_data.ibkr_source import IBKRHistoricalDataSource, PatternDataSourceError

    tickers = {"BRK B" if symbol == "BRK.B:US" else parse_symbol(symbol)[0]: symbol
               for symbol in symbols}
    # Dedicated, nonzero read-only session. No account data or order binding
    # on startup. _submit permits just one such batch in the Worker.
    source = IBKRHistoricalDataSource(client_id=9487, timeout=3)
    try:
        facts = source.fetch_recent_us_trade_bars(tuple(tickers))
    except (PatternDataSourceError, ImportError):
        return {}, dict.fromkeys(symbols, "IBKR_EXTENDED_CONNECTION_UNAVAILABLE")
    finally:
        source.shutdown()
    now = datetime.now(timezone.utc)
    calendar, _, _ = _session("US", now)
    rows, failures = {}, {}
    for ticker, symbol in tickers.items():
        observations, reason, fetched_at = facts.get(ticker, ((), "IBKR_EXTENDED_QUERY_BUDGET_EXHAUSTED", None))
        if fetched_at and (result := _completed_us_trade_bar(symbol, observations, fetched_at, now, calendar)):
            rows[symbol] = result
        else:
            failures[symbol] = reason or "IBKR_NO_COMPLETE_BAR_IN_CURRENT_SESSION"
    return rows, failures


def _av_extended(symbol, deadline):
    from backend.services.market_data.public_kline import av_rows

    job = _CURRENT_JOB.get()
    try:
        data = av_rows(symbol, "5m", extended_hours=True, deadline=deadline, cancel=job.stop,
                       on_stage=_trace, min_budget=1.5)
        fetched_at = datetime.fromisoformat(data.diagnostics["fetched_at"])
        now = datetime.now(timezone.utc)
        calendar, _, _ = _session("US", now)
        observations = (
            (datetime.strptime(row.date, "%Y-%m-%d %H:%M:%S").replace(tzinfo=calendar.tz),
             row.close, row.volume)
            for row in data.bars.itertuples(index=False)
        )
        row = _completed_us_trade_bar(symbol, observations, fetched_at, now, calendar)
    except ValueError as exc:
        reason = str(exc)
        return {}, ("AV_EXTENDED_" + reason[3:] if re.fullmatch(r"AV_[A-Z_]+", reason)
                    else "AV_EXTENDED_INVALID_RESPONSE")
    if not row:
        return {}, "AV_EXTENDED_NO_COMPLETE_BAR_IN_CURRENT_SESSION"
    row.update(provider="alphavantage", freshness="DELAYED", delayed_minutes=15,
               entitlement="DELAYED", access="BAR_REFERENCE")
    return {symbol: row}, ""


def _av_extended_fallback(symbols, deadline):
    waiting = iter(symbols)
    pending, rows, failures = {}, {}, {}
    while time.monotonic() < deadline:
        while len(pending) < 4 and time.monotonic() < deadline:
            symbol = next(waiting, None)
            if symbol is None:
                break
            task, reason = _submit("AV_EXTENDED", symbol, (symbol,), _av_extended, (symbol, deadline))
            if task:
                pending[task[0]] = (symbol, task[1])
            else:
                failures[symbol] = reason
        if not pending:
            break
        done, _ = wait(pending, timeout=max(0, deadline - time.monotonic()), return_when=FIRST_COMPLETED)
        for future in done:
            symbol, _ = pending.pop(future)
            found, reason = future.result()
            rows.update(found)
            if reason:
                failures[symbol] = reason
    for future, (symbol, job) in pending.items():
        job.stop.set()
        future.cancel()
        failures[symbol] = job.budget_reason()
    failures.update(dict.fromkeys(waiting, "AV_EXTENDED_DISPATCH_BUDGET_EXHAUSTED"))
    return rows, failures


def _extended_quotes(symbols, phase):
    now = datetime.now(timezone.utc)
    # After the unchanged 8.5s regular path this leaves margin within the
    # 45s Worker request. Only a failed IBKR attempt spends AV quota.
    deadline = time.monotonic() + 33
    rows, missing = {}, []
    for symbol in symbols:
        cached = get_cached("mcp:market_quote:extended:" + symbol)
        if (cached and cached["session"] == phase and
                timedelta(0) <= now - datetime.fromisoformat(cached["quote_time"]) <= timedelta(minutes=30)):
            rows[symbol] = dict(cached, cache_hit=True)
        else:
            missing.append(symbol)
    if not missing:
        return rows, {}
    task, reason = _submit("IBKR_EXTENDED", "US", missing, _ibkr_extended_batch, (missing,))
    found = {}
    if task is None:
        failures = dict.fromkeys(missing, reason)
    else:
        future, job = task
        try:
            found, failures = future.result(timeout=15)
        except TimeoutError:
            job.stop.set()
            future.cancel()
            failures = dict.fromkeys(missing, "IBKR_EXTENDED_QUERY_BUDGET_EXHAUSTED")
        if not isinstance(failures, dict):
            failures = dict.fromkeys(missing, failures)
    fallback = [symbol for symbol in missing if symbol not in found and
                failures.get(symbol) not in {"IBKR_LISTING_UNVERIFIED", "IBKR_LISTING_MISMATCH"}]
    if fallback:
        recovered, av_failures = _av_extended_fallback(fallback, deadline)
        for symbol, row in recovered.items():
            row["reasons"] = [failures.pop(symbol)] if symbol in failures else []
        found.update(recovered)
        for symbol, reason in av_failures.items():
            failures[symbol] = [item for item in (failures.get(symbol), reason) if item]
    for symbol, row in found.items():
        set_cached("mcp:market_quote:extended:" + symbol, row, 60)
    rows.update(found)
    return rows, failures


def _current_market_quotes(raw_symbols, allow_network):
    started = time.monotonic()
    regular = market_quotes(raw_symbols, allow_network=allow_network)
    calendar, _, _ = _session("US", datetime.now(timezone.utc))
    phase, _, _ = _us_session_window(calendar, datetime.now(timezone.utc))
    symbols = dict.fromkeys(row["symbol"] for row in regular["quotes"] if row.get("market") == "US")
    extended, failures = {}, {}
    if allow_network and symbols and phase in {"PRE_MARKET", "AFTER_HOURS"}:
        extended, failures = _extended_quotes(symbols, phase)

    now = datetime.now(timezone.utc)
    _, last_close, state = _session("US", now)
    phase, phase_start, phase_end = _us_session_window(calendar, now)
    reference_date = last_close.isoformat() if last_close else None
    rows = []
    for original in regular["quotes"]:
        if original.get("market") != "US":
            rows.append(original)
            continue
        symbol = original["symbol"]
        close = None
        if (original.get("price_type") == "CLOSE" and original.get("freshness") == "RECENT_CLOSE"
                and original.get("trading_date") == reference_date):
            close = dict(price=original["price"], trading_date=reference_date,
                         provider=original["provider"], quote_time=original.get("quote_time"),
                         fetched_at=original["fetched_at"], time_precision=original.get("time_precision"))

        if phase == "REGULAR":
            candidate = original
        else:
            candidate = extended.get(symbol, {})
        stamp = candidate.get("quote_time")
        traded = datetime.fromisoformat(stamp) if stamp else None
        current = bool(phase_start is not None and candidate.get("price") and candidate.get("session") == phase
                       and (traded is not None and phase_start <= traded <= phase_end and
                            timedelta(0) <= now - traded <= timedelta(minutes=30))
                       and candidate.get("freshness") in {"REALTIME", "DELAYED", "RECENT_BAR"})
        if current:
            row = dict(candidate, status="AVAILABLE", reasons=candidate.get("reasons", []))
            if phase == "REGULAR" and candidate.get("previous_close") and reference_date:
                close = dict(price=candidate["previous_close"], trading_date=reference_date,
                             provider=candidate["provider"], quote_time=None,
                             fetched_at=candidate["fetched_at"], time_precision="DATE")
            elif phase != "REGULAR":
                reference = close["price"] if close else None
                change = candidate["price"] - reference if reference else None
                row.update(previous_close=reference, change_reference=reference, change=change,
                           change_pct=change / reference * 100 if reference else None,
                           change_basis="LAST_OFFICIAL_REGULAR_CLOSE" if reference else None)
        else:
            reason = failures.get(symbol)
            if reason is None:
                reason = ("MARKET_DATA_DISABLED" if not allow_network else
                          "US_EXTENDED_WINDOW_CLOSED_OVERNIGHT_UNAVAILABLE" if phase == "CLOSED" else
                          "NO_QUALIFIED_CURRENT_SESSION_PRICE")
            row = _unavailable(symbol, "US", list(dict.fromkeys(
                [*(reason if isinstance(reason, list) else [reason]),
                 *(original.get("reasons", []) if phase == "REGULAR" else [])])))
        row.update(market_state=original.get("market_state") if original.get("market_state") == "HALTED" else state,
                   market_session=phase, current_session_available=current,
                   last_regular_close=close, queried_at=now.isoformat(),
                   change_reference_date=close["trading_date"] if close and current else None,
                   overnight_supported=False)
        if original.get("market_state") == "HALTED":
            row["reasons"] = [*row["reasons"], "HALTED_REPORTED_BY_REGULAR_SOURCE"]
        rows.append(row)
    available = sum(row["status"] == "AVAILABLE" for row in rows)
    return dict(status="OK" if available == len(rows) else "PARTIAL" if available else "UNAVAILABLE",
                quotes=rows, elapsed_ms=round((time.monotonic() - started) * 1000))
