"""Research-only projection. These weights never enter the concentration rules."""
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from exchange_calendars import get_calendar
from pydantic import Field, model_validator

from backend.services.instruments.etf_holdings import ETF_IDENTITIES
from backend.services.instruments.issuers import ISSUERS

from .contracts import Contract

ET = ZoneInfo("America/New_York")
MAX_LAG = 5
VOO_MAX_LAG_CALENDAR_DAYS = 50


def latest_completed_session(at):
    calendar = get_calendar("XNYS")
    day = calendar.date_to_session(at.astimezone(ET).date(), direction="previous")
    if calendar.session_close(day) > at:
        day = calendar.previous_session(day)
    return day.date()


class ETFObservation(Contract):
    symbol: str
    holdings_as_of: date
    known_at: datetime
    source: str = Field(pattern=r"^https://[^\s]+$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    parser_version: str = Field(min_length=1)
    issuer_version: str = Field(min_length=1)
    listing_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    issuer_weights_pct: dict[str, Decimal] = Field(max_length=1000)
    unmapped_equity_weight_pct: Decimal
    disclosure_rows: int = Field(gt=0, le=1000)
    missing_weight_rows: int = Field(default=0, ge=0, le=1000)
    disclosed_weight_pct: Decimal

    @model_validator(mode="after")
    def valid(self):
        if (self.symbol not in ETF_IDENTITIES or self.known_at.utcoffset() is None or self.holdings_as_of > self.known_at.astimezone(ET).date()
                or any(key not in ISSUERS and not (key.startswith("SEC_CIK_")
                       and len(key) == 18 and key[8:].isascii() and key[8:].isdigit())
                       for key in self.issuer_weights_pct)
                or any(not 0 <= value <= 100 for value in self.issuer_weights_pct.values())
                or not 0 <= self.unmapped_equity_weight_pct <= 200
                or not 0 <= self.disclosed_weight_pct <= 200):
            raise ValueError("ETF_OBSERVATION_INVALID")
        return self


def disclosure_session(calendar, symbol, day):
    """Vanguard can date its monthly disclosure on a non-trading month end."""
    if calendar.is_session(day):
        return day
    if symbol == "VOO:US" and day.day == monthrange(day.year, day.month)[1]:
        return calendar.date_to_session(day, direction="previous").date()
    raise ValueError("ETF_HOLDINGS_CLOCK_UNVERIFIED")


def freshness(record, at, latest):
    return observation_freshness(record.symbol, record.holdings_as_of, record.known_at, at, latest)


def observation_freshness(symbol, day, known_at, at, latest):
    calendar = get_calendar("XNYS")
    current_date = at.astimezone(ET).date()
    # Old or unsupported calendar dates must not invalidate formal C.
    if day < calendar.first_session.date():
        return "STALE", None, None
    try:
        session = disclosure_session(calendar, symbol, day)
    except ValueError:
        return "UNVERIFIED", None, None
    if (session > latest or day > current_date or known_at > at
            or known_at < calendar.session_close(session)):
        return "UNVERIFIED", None, None
    lag = len(calendar.sessions_in_range(session, latest)) - 1
    if symbol == "VOO:US":
        first_expired_date = day + timedelta(days=VOO_MAX_LAG_CALENDAR_DAYS + 1)
        expiry = datetime.combine(first_expired_date, time.min, tzinfo=ET)
        return ("OBSERVED" if at < expiry else "STALE"), lag, expiry
    expiry_index = calendar.sessions.get_loc(calendar.date_to_session(session)) + MAX_LAG + 1
    if expiry_index >= len(calendar.sessions):
        return "UNVERIFIED", lag, None
    expiry = calendar.session_close(calendar.sessions[expiry_index]).to_pydatetime()
    return ("STALE" if lag > MAX_LAG else "OBSERVED"), lag, expiry


def project_observations(records, *, at, snapshot_at, denominator, formal_issuers, funds, listing_names,
                         scenario=False, assumed_denominator=None):
    try:
        latest = latest_completed_session(at)
    except ValueError:
        latest = None
    sources, estimates = {}, {}
    symbols = sorted(set(ETF_IDENTITIES) | funds.keys())
    for symbol in symbols:
        received = records.get(symbol)
        state, lag, expiry = "UNAVAILABLE", None, None
        if received:
            state, lag, expiry = freshness(received, at, latest) if latest else ("UNVERIFIED", None, None)
        exposure = funds.get(symbol)
        if exposure is None:
            state = "NOT_HELD_IN_QUALIFIED_SCOPE" if denominator is not None else "SCOPE_UNKNOWN"
        elif not exposure[1]:
            state = "SCOPE_UNKNOWN"
        sources[symbol] = {
            "status": state, "holdings_as_of": received.holdings_as_of if received else None,
            "known_at": received.known_at if received else None, "lag_sessions": lag, "expires_at": expiry,
            "source": received.source if received else None, "source_sha256": received.source_sha256 if received else None,
            "issuer_mapping_version": received.issuer_version if received else None,
            "listing_sha256": received.listing_sha256 if received else None,
            "parser_version": received.parser_version if received else None,
            "disclosure_rows": received.disclosure_rows if received else None,
            "missing_weight_rows": received.missing_weight_rows if received else None,
            "mapped_weight_pct": sum(received.issuer_weights_pct.values(), Decimal(0)) if received else None,
            "unmapped_equity_weight_pct": received.unmapped_equity_weight_pct if received else None,
            "disclosed_weight_pct": received.disclosed_weight_pct if received else None,
        }
        if symbol == "VOO:US":
            sources[symbol].update(
                max_lag_calendar_days=VOO_MAX_LAG_CALENDAR_DAYS,
                lag_calendar_days=(at.astimezone(ET).date() - received.holdings_as_of).days if received else None,
            )
        estimates[symbol] = ({issuer: exposure[0] * weight / 100
                              for issuer, weight in received.issuer_weights_pct.items()} if state == "OBSERVED" else {})
    percentage_denominator = denominator if denominator is not None else assumed_denominator
    percentage_basis = (
        "QUALIFIED_SCENARIO_DENOMINATOR" if denominator is not None and scenario else
        "QUALIFIED_PORTFOLIO_DENOMINATOR" if denominator is not None else
        "ILLUSTRATIVE_ASSUMED_DENOMINATOR" if assumed_denominator is not None else "UNAVAILABLE"
    )

    def percent(amount):
        return amount * 100 / percentage_denominator if amount is not None and percentage_denominator else None

    issuer_ids = set(formal_issuers).union(*(values.keys() for values in estimates.values()))
    held_direct = [issuer for issuer in sorted(formal_issuers) if formal_issuers[issuer].get("direct_members")]
    issuers = {}
    for issuer in sorted(issuer_ids):
        formal = formal_issuers.get(issuer, {})
        direct = formal.get("direct_cny") if formal.get("direct_members") else None
        # Missing constituent identity/coverage never stands for zero.
        indirect = {symbol: estimates[symbol].get(issuer) for symbol in symbols}
        known_indirect = [amount for amount in indirect.values() if amount is not None]
        indirect_subtotal = sum(known_indirect, Decimal(0)) if known_indirect else None
        available = [amount for amount in (direct, indirect_subtotal) if amount is not None]
        combined = sum(available, Decimal(0)) if available else None
        issuers[issuer] = {
            "issuer_name": listing_names.get(issuer) or ISSUERS.get(issuer, (issuer,))[0],
            "direct_cny": direct,
            "direct_pct": percent(direct),
            "indirect_observed_cny": indirect,
            "identified_indirect_observed_cny": indirect_subtotal,
            "identified_indirect_observed_pct": percent(indirect_subtotal),
            "available_observed_cny": combined,
            "available_observed_pct": percent(combined),
            "unconfirmed_held_etfs": sorted(symbol for symbol in funds if indirect[symbol] is None),
            "coverage": "PARTIAL",
        }
    return {
        "basis": "OFFICIAL_DISCLOSURE_ESTIMATE", "status": "CONDITIONAL" if denominator is None else "OBSERVATION_ONLY",
        "snapshot_at": snapshot_at, "latest_completed_session": latest, "percentage_basis": percentage_basis,
        "held_direct_issuer_ids": held_direct, "held_stock_etfs": sorted(funds),
        "max_lag_sessions": MAX_LAG, "sources": sources, "issuers": issuers,
    }
