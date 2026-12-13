"""WP47 only: qualify supplied raw closes, never fetch prices or change daily facts."""
from datetime import date, datetime
from decimal import Decimal, localcontext
from functools import lru_cache

from pydantic import ValidationError

from . import daily_state as daily
from .period_performance_contracts import SecurityClose
from .sources import number

# Explicit native listing, not execution venue or ticker similarity.
_VENUES = {
    "US": ("XNYS", {"NYSE", "NASDAQ", "ARCA", "XNYS", "XNAS", "XASE", "NYSEARCA"}),
    "LSE": ("XLON", {"XLON", "LSE", "LSEETF"}),
    "HK": ("XHKG", {"HKEX", "SEHK", "XHKG"}),
    "SH": ("XSHG", {"SSE", "XSHG"}),
    "SZ": ("XSHG", {"SZSE", "XSHE"}),
}


@lru_cache(maxsize=128)
def _previous_close(calendar_name, day):
    import exchange_calendars as calendars

    cal = calendars.get_calendar(calendar_name)
    cutoff = daily.boundary(day)
    local_day = cutoff.astimezone(cal.tz).date()
    if not cal.first_session.date() <= local_day <= cal.last_session.date() or cal.is_session(local_day):
        return None  # includes trading-day pre-open, lunch breaks and after-hours
    session = cal.date_to_session(local_day, direction="previous")
    close = cal.session_close(session).to_pydatetime()
    return (session.date(), close) if close < cutoff else None


def eligible_close(quote, day):
    """A date-only close remains date-only. The calendar is a check, not a quote clock."""
    market = quote.instrument_ref.rpartition(":")[2]
    if (not quote.instrument_ref.partition(":")[0] or market not in _VENUES
            or quote.exchange not in _VENUES[market][1]):
        return False
    try:
        previous = _previous_close(_VENUES[market][0], day)
        if previous is None or previous[0] != quote.market_date:
            return False
        return quote.price_at is None or datetime.fromisoformat(quote.price_at) == previous[1]
    except (ImportError, ValueError, KeyError, OverflowError, TypeError):
        return False


def _amounts(item, price, cutoff):
    if (item.get("observed_fact_quality") != "FACT"
            or item.get("quality") not in {"FACT", "ESTIMATE"} or item.get("quantity") is None
            or not item.get("source_ref")
            or not daily._before(item.get("effective_at"), cutoff)
            or item.get("native_market_value") is not None or item.get("cny_value") is not None
            or item.get("included_in_component_ref") or item.get("multiplier") not in (None, 1, "1")):
        return None
    rate = Decimal(1)
    if item["currency"] != "CNY":
        fx = item.get("fx_quote_to_cny") or {}
        if (not fx.get("source") or not fx.get("rate") or str(fx.get("quality")).upper() in {"NONE", "UNKNOWN", "UNAVAILABLE"}
                or not daily._before(fx.get("rate_date"), cutoff)
                or not daily._instant(fx.get("fetched_at")) or not daily._before(fx.get("fetched_at"), cutoff)):
            return None
        rate = Decimal(number(fx["rate"], positive=True))
    with localcontext() as ctx:
        ctx.prec = 60
        native = Decimal(number(item["quantity"])) * price
        return {"native_market_value": number(native), "cny_value": number(native * rate),
                "quality": "ESTIMATE", "reason": "PREVIOUS_SESSION_CLOSE"}


def project_closes(record, portfolio_id, quotes):
    """Return a read projection alongside, never inside, the signed payload."""
    if not record or not quotes:
        return record
    day = date.fromisoformat(record["payload"]["business_date"])
    candidates = {}
    for raw in quotes:
        try:
            quote = SecurityClose.model_validate(raw)
        except ValidationError:
            continue
        if quote.portfolio_id == portfolio_id and eligible_close(quote, day):
            key = (quote.source, quote.account_ref, quote.instrument_ref, quote.currency)
            candidates.setdefault(key, set()).add(quote)
    projections = []
    for group in record["payload"]["sources"]:
        for account in group["accounts"]:
            for item in account["components"]:
                if item["kind"] != "SECURITY":
                    continue
                matches = candidates.get((group["source"], account["account_ref"],
                                          item.get("instrument_ref"), item.get("currency")))
                if not matches or len(matches) != 1:
                    continue
                quote, = matches
                try:
                    amounts = _amounts(item, quote.native_price, daily.boundary(day))
                except ValueError:
                    continue
                if amounts:
                    projections.append(dict(component_ref=item["component_ref"],
                                            quote=quote.model_dump(mode="json"), **amounts))
    return {**record, "close_projections": projections} if projections else record


def verify_projections(boundary, portfolio_id):
    """Reject a projected amount replayed against a different position or day."""
    day = boundary.payload.business_date
    components = {(g.source, a.account_ref, c.component_ref): c for g in boundary.payload.sources
                  for a in g.accounts for c in a.components if c.kind == "SECURITY"}
    for row in boundary.close_projections:
        q = row.quote
        item = components.pop((q.source, q.account_ref, row.component_ref), None)
        if (not item or q.portfolio_id != portfolio_id or item.instrument_ref != q.instrument_ref
                or item.currency != q.currency or not eligible_close(q, day)):
            raise ValueError("PERFORMANCE_CLOSE_BINDING_INVALID")
        amounts = _amounts(item.model_dump(), q.native_price, daily.boundary(day))
        if (not amounts or Decimal(amounts["native_market_value"]) != row.native_market_value
                or Decimal(amounts["cny_value"]) != row.cny_value):
            raise ValueError("PERFORMANCE_CLOSE_VALUE_INVALID")
