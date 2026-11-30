"""Read-only point quotes over existing provider transports and process cache."""
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
import os
import re
import time
from threading import Lock

from backend.services.market_data.cache import get_cached, set_cached
from backend.services.market_data.schema import QuoteData
from backend.utils.symbol import normalize_symbol, parse_symbol, symbol_to_tiger_ticker

MARKETS = {"US": ("USD", "XNYS"), "HK": ("HKD", "XHKG"), "LSE": (None, "XLON")}
DIGITAL = "BTCUSDT:SPOT"
BATCH_SECONDS = 6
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
    closed = nearby[nearby["close"] <= stamp]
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
    try:
        client = _tiger_client()
    except ValueError:
        return {}, "TIGER_NOT_CONFIGURED"
    tickers = {symbol_to_tiger_ticker(symbol): symbol for symbol in symbols}
    us = market == "US"
    reason = "TIGER_NO_QUALIFIED_PRICE"
    try:
        frame = (client.get_stock_delay_briefs(list(tickers)) if us else
                 client.get_stock_briefs(list(tickers), include_hour_trading=False))
    except Exception as error:
        reason = "TIGER_SNAPSHOT_ACCESS_DENIED" if getattr(error, "code", None) == 4 else "TIGER_REQUEST_FAILED"
        frame = None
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
    payload = av._av_get("GLOBAL_QUOTE", ticker, key, timeout=4.5,
                         options={"entitlement": "delayed"}, deadline=deadline)
    now = datetime.now(timezone.utc)
    calendar, last_close, state = _session(market, now)
    local_day = now.astimezone(calendar.tz).date()
    row = payload.get("Global Quote - DATA DELAYED BY 15 MINUTES") if isinstance(payload, dict) else None
    if not isinstance(row, dict) or row.get("01. symbol") != ticker:
        status = av._response_status("GLOBAL_QUOTE", payload)
        if status == "rate_limited":
            scope = av._rate_limit_scope(payload) or "unknown"
            reason = "AV_RATE_LIMITED_" + scope.upper()
            set_cached("mcp:market_quote:av_rate_limit", reason, 60)
            return {}, reason
        reason = "AV_DELAYED_IDENTITY_OR_ENTITLEMENT_UNVERIFIED" if status == "missing" else "AV_" + status.upper()
        day = None
    else:
        try:
            day = date.fromisoformat(row["07. latest trading day"])
            if day > local_day or calendar.schedule.loc[day:day].empty:
                day = None
        except (KeyError, ValueError, TypeError):
            day = None
        reason = "AV_TRADING_DATE_UNAVAILABLE"
    if state == "OPEN" and (day != local_day or not _number(row.get("05. price"), positive=True)):
        from backend.services.market_data.public_kline import av_rows, observed_bars
        try:
            chart = av_rows(symbol, "5m", deadline=deadline)
            now = datetime.now(timezone.utc)
            bars, _, _ = observed_bars(chart, market, at=now)
            if reference := _bar_reference(symbol, market, chart, bars, now):
                return {symbol: reference}, ""
        except (ValueError, TypeError, KeyError):
            pass
    if not day:
        return {}, reason

    finish = calendar.schedule.loc[day:day].iloc[0]["close"]
    is_closed_price = last_close is not None and day <= last_close and now >= finish + timedelta(minutes=15)
    quote = QuoteData(symbol, current_price=_number(row.get("05. price"), positive=True),
                      currency="USD", source="alphavantage",
                      previous_close=_number(row.get("08. previous close"), positive=True),
                      open_price=_number(row.get("02. open"), positive=True),
                      high_price=_number(row.get("03. high"), positive=True),
                      low_price=_number(row.get("04. low"), positive=True),
                      volume=_number(row.get("06. volume")),
                      provenance={"fetched_at": now.isoformat(), "access": "DELAYED_ENDPOINT"})
    return {symbol: _pack(quote, market, now, day=day, kind="EOD" if is_closed_price else "DELAYED",
                          extra=dict(change_basis="PREVIOUS_CLOSE", volume_unit="SHARES", turnover_currency="USD",
                                     delayed_minutes=15, price_basis="GLOBAL_QUOTE_DATE_ONLY"))}, ""


def _binance():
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


def _phase(tasks, deadline):
    """Bound transport fan-out and stop waiting at the common request deadline."""
    if not tasks or time.monotonic() >= deadline:
        return []
    with_results = []
    pool = ThreadPoolExecutor(max_workers=min(len(tasks), 4))
    try:
        jobs = {pool.submit(call, *args): (symbols, label) for symbols, label, call, args in tasks}
        done, pending = wait(jobs, timeout=max(0, deadline - time.monotonic()))
        for job in done:
            symbols, label = jobs[job]
            try:
                results, reason = job.result()
            except Exception:
                results, reason = {}, label + "_REQUEST_FAILED"
            with_results.append((symbols, results, reason))
        with_results.extend((jobs[job][0], {}, "QUOTE_BUDGET_EXHAUSTED") for job in pending)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return with_results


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


def market_quotes(raw_symbols, *, allow_network):
    if (not isinstance(raw_symbols, list) or not 1 <= len(raw_symbols) <= 20
            or any(not isinstance(raw, str) or not 1 <= len(raw) <= 24 for raw in raw_symbols)):
        raise ValueError("MARKET_QUOTE_BATCH_INVALID")
    started = time.monotonic()
    deadline = started + BATCH_SECONDS
    rows, pending, invalid = {}, {}, {}
    for raw in raw_symbols:
        try:
            symbol, market = quote_symbol(raw)
        except (ValueError, AttributeError):
            invalid[raw] = dict(symbol=raw, status="UNAVAILABLE", reasons=["MARKET_SYMBOL_UNSUPPORTED"])
            continue
        cached = get_cached("mcp:market_quote:" + symbol) if allow_network else None
        if cached:
            rows[symbol] = dict(cached, cache_hit=True)
        else:
            pending.setdefault(market, set()).add(symbol)
    reasons = {symbol: [] for symbols in pending.values() for symbol in symbols}
    candidates = {}

    def collect(results):
        for symbols, found, reason in results:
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
        tasks = [(symbols, "TIGER", _tiger, (sorted(symbols), market))
                 for market, symbols in pending.items() if market in {"US", "HK"}]
        if DIGITAL in reasons:
            tasks.append(({DIGITAL}, "BINANCE", _binance, ()))
        collect(_phase(tasks, min(deadline, started + 3.2)))
        us_symbols = pending.get("US", ())
        has_us_close = any(candidates.get(symbol, {}).get("freshness") == "RECENT_CLOSE"
                           for symbol in us_symbols)
        us_open = has_us_close and _session("US", datetime.now(timezone.utc))[2] == "OPEN"
        fallback = [symbol for symbol in sorted(us_symbols) if symbol not in candidates
                    or candidates[symbol]["freshness"] == "STALE"
                    or us_open and candidates[symbol]["freshness"] == "RECENT_CLOSE"]
        hk_fallback = {symbol for symbol in pending.get("HK", ())
                       if symbol not in candidates or candidates[symbol]["freshness"] == "STALE"
                       or candidates[symbol]["access"] in {"RAW_DAILY_BAR", "BAR_REFERENCE"}}
        tasks = [({s}, "AV", _av, (s, deadline)) for s in fallback]
        if hk_fallback:
            tasks.insert(0, (hk_fallback, "FUTU", _futu, (hk_fallback,)))
        collect(_phase(tasks, deadline))
    for market, symbols in pending.items():
        for symbol in symbols:
            row = candidates.get(symbol)
            if row:
                row = dict(row, status="AVAILABLE", reasons=reasons[symbol], cache_hit=False)
                set_cached("mcp:market_quote:" + symbol, row, CACHE_SECONDS)
            else:
                why = "MARKET_DATA_DISABLED" if not allow_network else "NO_QUALIFIED_SOURCE"
                row = _unavailable(symbol, market, [*reasons[symbol], why])
            rows[symbol] = row
    ordered = [invalid[raw] if raw in invalid else rows[quote_symbol(raw)[0]] for raw in raw_symbols]
    available = sum(row["status"] == "AVAILABLE" for row in ordered)
    return dict(status="OK" if available == len(ordered) else "PARTIAL" if available else "UNAVAILABLE",
                quotes=ordered, elapsed_ms=round((time.monotonic() - started) * 1000))
