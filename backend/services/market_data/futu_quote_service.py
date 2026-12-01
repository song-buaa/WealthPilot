"""
富途 OpenD snapshot adapter。
输入: WP 内部 symbol（如 LI:US / 0700:HK，兼容旧格式 LI.US）
输出: QuoteData（失败时返回 None）
"""
import math
import logging
from datetime import datetime, timezone
from typing import Optional

from backend.services.market_data.schema import QuoteData
from backend.services.market_data.cache import get_cached, set_cached, QUOTE_TTL

logger = logging.getLogger(__name__)


def _to_futu_code(wp_symbol: str) -> str:
    """LI:US → US.LI, 0700:HK → HK.0700。兼容旧格式 LI.US。"""
    from backend.utils.symbol import symbol_to_futu
    return symbol_to_futu(wp_symbol)


def _safe(value, default=None):
    if value is None:
        return default
    if isinstance(value, float) and math.isnan(value):
        return default
    return value


def fetch_quote(wp_symbol: str) -> Optional[QuoteData]:
    """Use the original snapshot owner for both singleton and batched reads."""
    return fetch_quotes([wp_symbol]).get(wp_symbol)


def fetch_quotes(symbols, *, ttl=QUOTE_TTL):
    result, requested = {}, {}
    for symbol in symbols:
        cached = get_cached(f"futu_quote:{symbol}")
        if cached is None:
            try:
                requested[_to_futu_code(symbol)] = symbol
            except ValueError:
                continue
        else:
            result[symbol] = cached
    if not requested:
        return result
    try:
        from futu import OpenQuoteContext
        ctx = OpenQuoteContext(host="127.0.0.1", port=11111)
        try:
            ret, data = ctx.get_market_snapshot(list(requested))
        finally:
            ctx.close()
        if ret != 0 or data is None or "code" not in data:
            return result
        fetched_at = datetime.now(timezone.utc).isoformat()
        for row in data[~data["code"].duplicated(keep=False)].to_dict("records"):
            if symbol := requested.get(row["code"]):
                quote = _parse_row(row, symbol, row["code"], fetched_at)
                set_cached(f"futu_quote:{symbol}", quote, ttl)
                result[symbol] = quote
    except Exception as error:
        logger.warning("Futu snapshot unavailable: %s", type(error).__name__)
    return result


def _parse_row(row, wp_symbol, futu_code, fetched_at):
    missing = []

    def get_field(col):
        val = _safe(row.get(col))
        if val is None:
            missing.append(col)
        return val

    # 涨跌幅:从 last_price / prev_close_price 计算
    def price(value):
        return value if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and value > 0 else None

    last = price(row.get("last_price"))
    prev_close = price(row.get("prev_close_price"))
    if last is None:
        missing.append("last_price")
    change_pct = None
    if last is not None and prev_close and prev_close > 0:
        change_pct = round((last - prev_close) / prev_close * 100, 2)

    quote = QuoteData(
        symbol=wp_symbol,
        name=get_field("name"),
        current_price=last,
        change_pct=change_pct,
        volume=get_field("volume"),
        high_52w=get_field("highest52weeks_price"),
        low_52w=get_field("lowest52weeks_price"),
        market_cap=get_field("total_market_val"),
        pe_ttm=get_field("pe_ttm_ratio"),
        pb=get_field("pb_ratio"),
        eps=get_field("earning_per_share"),
        dividend_yield=get_field("dividend_ratio_ttm"),
        turnover_rate=get_field("turnover_rate"),
        currency={"HK": "HKD", "US": "USD", "SH": "CNY", "SZ": "CNY"}.get(futu_code.split(".")[0]),
        update_frequency="unknown",
        previous_close=prev_close,
        open_price=get_field("open_price"),
        high_price=get_field("high_price"),
        low_price=get_field("low_price"),
        turnover=get_field("turnover"),
        suspended=bool(row["suspension"]) if type(row.get("suspension")).__name__ in {"bool", "bool_"} else None,
        data_as_of=_source_time(row.get("update_time"), wp_symbol),
        provenance=dict(source="futu",record_id=f"futu:snapshot:{wp_symbol}",
            fetched_at=fetched_at,period="snapshot",scope=wp_symbol),
        missing_fields=missing,
    )
    return quote

def _source_time(value, symbol):
    """Futu update_time is exchange-local; fetch time cannot substitute for it."""
    from zoneinfo import ZoneInfo
    try:
        if not isinstance(value, str) or not value.strip():
            return None
        parsed = datetime.fromisoformat(value)
        zone = {"HK": "Asia/Hong_Kong", "US": "America/New_York", "SH": "Asia/Shanghai", "SZ": "Asia/Shanghai"}.get(_to_futu_code(symbol).split(".")[0])
        if zone is None and parsed.tzinfo is None:
            return None
        return parsed.replace(tzinfo=ZoneInfo(zone)) if parsed.tzinfo is None else parsed
    except ValueError:
        return None
