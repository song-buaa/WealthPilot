"""Bounded public projection of independent Alpha Vantage endpoints."""
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import math
import os
import re
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.utils.symbol import normalize_symbol, parse_symbol, symbol_to_av_ticker

DataType = Literal[
    "company_overview", "earnings_estimates", "etf_profile", "income_statement",
    "balance_sheet", "cash_flow", "earnings_history",
]
ENDPOINTS = {
    "company_overview": "OVERVIEW",
    "earnings_estimates": "EARNINGS_ESTIMATES",
    "etf_profile": "ETF_PROFILE",
    "income_statement": "INCOME_STATEMENT",
    "balance_sheet": "BALANCE_SHEET",
    "cash_flow": "CASH_FLOW",
    "earnings_history": "EARNINGS",
}
EXECUTION_SECONDS = 30
Symbols = Annotated[list[Annotated[str, Field(min_length=1, max_length=24)]],
                    Field(min_length=1, max_length=5, description="Explicit ticker and market, e.g. AAPL:US.")]


class OverviewParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")


Period = Literal["annual", "quarterly", "both"]


class FinancialParameters(OverviewParameters):
    period: Period = Field("both", description="Fiscal year, fiscal quarter, or both.")
    limit: int = Field(4, ge=1, le=20, strict=True, description="Maximum latest records per selected fiscal period type.")


class EstimateParameters(OverviewParameters):
    horizon: Period = Field("both", description="Provider annual or quarterly forecast horizon, or both.")
    limit: int = Field(20, ge=1, le=20, strict=True, description="Maximum records per selected horizon, latest fiscal end first.")


class ETFParameters(OverviewParameters):
    holdings_limit: int = Field(20, ge=1, le=100, strict=True,
                                description="Maximum holdings in provider order. Fund-level sector and asset allocation are uncut.")


Parameters = FinancialParameters | EstimateParameters | ETFParameters | OverviewParameters
PARAMETER_MODELS = {
    "company_overview": OverviewParameters,
    "earnings_estimates": EstimateParameters,
    "etf_profile": ETFParameters,
}


class MarketDataQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data_type: DataType
    symbols: Symbols
    parameters: Parameters = Field(default_factory=OverviewParameters)

    @model_validator(mode="after")
    def validate_parameters(self):
        model = PARAMETER_MODELS.get(self.data_type, FinancialParameters)
        self.parameters = model.model_validate(self.parameters.model_dump(exclude_unset=True))
        return self


RATINGS = (
    "AnalystTargetPrice", "AnalystRatingStrongBuy", "AnalystRatingBuy",
    "AnalystRatingHold", "AnalystRatingSell", "AnalystRatingStrongSell",
)
OVERVIEW_NUMBERS = RATINGS + tuple("""
    MarketCapitalization EBITDA PERatio ForwardPE TrailingPE PEGRatio BookValue DividendPerShare DividendYield
    EPS DilutedEPSTTM RevenueTTM RevenuePerShareTTM GrossProfitTTM ProfitMargin OperatingMarginTTM
    ReturnOnAssetsTTM ReturnOnEquityTTM QuarterlyEarningsGrowthYOY QuarterlyRevenueGrowthYOY
    PriceToSalesRatioTTM PriceToBookRatio EVToRevenue EVToEBITDA Beta SharesOutstanding SharesFloat
""".split())
IDENTITY_FIELDS = ("Symbol", "symbol", "Name", "AssetType", "Exchange", "Country", "CIK")
ETF_NUMBERS = ("net_assets", "net_expense_ratio", "portfolio_turnover", "dividend_yield", "leveraged")
REASONS = {
    "missing": "DATA_MISSING", "symbol_mismatch": "IDENTITY_MISMATCH",
    "access_denied": "ACCESS_DENIED", "premium": "ACCESS_DENIED", "invalid_key": "INVALID_CREDENTIAL",
    "rate_limited": "RATE_LIMITED", "invalid_response": "INVALID_RESPONSE", "network_timeout": "PROVIDER_TIMEOUT",
    "pacing_queue_budget_exhausted": "BUDGET_EXHAUSTED", "budget_exhausted": "BUDGET_EXHAUSTED",
    "provider_error": "PROVIDER_ERROR", "provider_notice": "PROVIDER_NOTICE", "network_error": "NETWORK_ERROR",
}


def _text(value):
    if isinstance(value, str) and 0 < len(value) <= 240 and value.isprintable():
        if value.strip().lower() not in {"", "none", "null", "n/a", "-"}:
            return value
    return None


def _number(value):
    if isinstance(value, str) and len(value) <= 64:
        try:
            if Decimal(value).is_finite():
                return value
        except InvalidOperation:
            pass
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return None


def _date(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return None


def _currency(value):
    return value if isinstance(value, str) and re.fullmatch("[A-Z]{3}", value) else None


def _timestamp(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value.removesuffix(" UTC") + "+00:00" if value.endswith(" UTC") else value)
            return parsed.isoformat() if parsed.tzinfo is not None else None
        except ValueError:
            pass
    return None


def _coverage(key, rows, selected, *, date_field=None):
    dates = sorted(row[date_field] for row in rows if date_field and row.get(date_field))
    return dict(series=key, original_count=len(rows), returned_count=len(selected),
                truncated=len(selected) < len(rows), first_fiscal_end=dates[0] if dates else None,
                last_fiscal_end=dates[-1] if dates else None)


def _fiscal_projection(function, payload, options):
    estimates = function == "EARNINGS_ESTIMATES"
    if estimates:
        total = payload.get("estimates", [])
        series = {period: [row for row in total if isinstance(row, dict) and row.get("horizon") == native_horizon]
                  for period, native_horizon in (("annual", "fiscal year"), ("quarterly", "fiscal quarter"))}
        date_field, period = "date", options.horizon
    else:
        suffix = "Earnings" if function == "EARNINGS" else "Reports"
        series = {period: payload.get(period + suffix.capitalize(), []) for period in ("annual", "quarterly")}
        date_field, period = "fiscalDateEnding", options.period

    data, coverage, issues = {}, [], []
    for group, rows in series.items():
        if period not in ("both", group):
            continue
        if not isinstance(rows, list):
            rows = []
            issues.append("INVALID_SERIES")
        clean = []
        for row in rows:
            fiscal_end = _date(row.get(date_field)) if isinstance(row, dict) else None
            if not fiscal_end:
                issues.append("INVALID_FISCAL_RECORD")
                continue
            # Financial fields are native numeric scalars with source nulls preserved.
            projected = {key: _number(value) for key, value in row.items()
                         if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", key)
                         and key not in {date_field, "reportedCurrency", "reportedDate", "reportTime", "horizon"}
                         and not isinstance(value, (dict, list))}
            if not any(value is not None for value in projected.values()):
                issues.append("INVALID_FISCAL_RECORD")
                continue
            projected[date_field] = fiscal_end
            if estimates:
                projected["horizon"] = row["horizon"]
            else:
                for field, parse in (("reportedCurrency", _currency), ("reportedDate", _date), ("reportTime", _text)):
                    if field in row:
                        projected[field] = parse(row[field])
            clean.append(projected)
        selected = sorted(clean, key=lambda row: row[date_field], reverse=True)[:options.limit]
        if not selected:
            issues.append("FISCAL_PERIOD_MISSING")
        name = "estimates" if estimates else ("earnings" if function == "EARNINGS" else "reports")
        data[group] = selected
        meta = _coverage(f"{name}.{group}", clean, selected, date_field=date_field)
        coverage.append(dict(meta, original_count=len(rows), invalid_count=len(rows) - len(clean)))
    units = {"EPS": "per share"}
    if estimates:
        units.update(revenue="amount in provider reporting currency", analyst_count="people",
                     revision_counts="estimates")
        issues.append("OBSERVATION_TIME_UNKNOWN")
        if len(total) != sum(map(len, series.values())):
            issues.append("INVALID_FORECAST_HORIZON")
    elif function == "EARNINGS":
        units.update(surprise="per share", surprisePercentage="percent")
    else:
        units.update(amounts="in row reportedCurrency", shares="shares")
    currencies = {row.get("reportedCurrency") for rows in data.values() for row in rows}
    currency = next(iter(currencies)) if len(currencies) == 1 else None
    if currencies == {None}:
        currency = _currency(payload.get("reportedCurrency") or payload.get("currency"))
    if currency is None:
        issues.append("MULTIPLE_REPORTING_CURRENCIES" if len(currencies - {None}) > 1 else "CURRENCY_UNKNOWN")
    return data, coverage, currency, None, units, issues


def _project(function, payload, options):
    if function == "OVERVIEW":
        data = {key: _number(payload.get(key)) for key in OVERVIEW_NUMBERS}
        data.update({key: _text(payload.get(key)) for key in ("Sector", "Industry", "FiscalYearEnd")})
        data["LatestQuarter"] = _date(payload.get("LatestQuarter"))
        currency = _currency(payload.get("Currency"))
        issues = ["ANALYST_OBSERVATION_TIME_UNKNOWN", "TARGET_PRICE_SAMPLE_SIZE_UNKNOWN",
                  "SECURITY_CLASS_NOT_INDEPENDENTLY_VERIFIED"]
        if any(data[key] is None for key in RATINGS):
            issues.append("ANALYST_FIELDS_MISSING")
        if currency is None:
            issues.append("CURRENCY_UNKNOWN")
        units = {"AnalystTargetPrice": "currency per share", "EPS": "currency per share",
                 "MarketCapitalization": "currency amount", "AnalystRating*": "rating counts"}
        return data, [_coverage("overview", [data], [data])], currency, None, units, issues
    if function == "ETF_PROFILE":
        data = {key: _number(payload.get(key)) for key in ETF_NUMBERS}
        data["inception_date"] = _date(payload.get("inception_date"))
        observed_at = _timestamp(payload.get("last_updated"))
        data["last_updated"] = payload["last_updated"] if observed_at else None
        data["holdings_as_of"] = _date(payload.get("holdings_as_of"))
        currency = _currency(payload.get("currency"))
        issues = []
        coverage = []
        for field, label in (("holdings", "symbol"), ("sectors", "sector"), ("asset_allocation", "asset_class")):
            native = payload.get(field)
            rows = []
            if isinstance(native, list):
                for item in native:
                    if not isinstance(item, dict) or not _text(item.get(label)):
                        issues.append("INVALID_ETF_RECORD")
                        continue
                    row = {label: _text(item[label]), "weight": _number(item.get("weight"))}
                    if field == "holdings":
                        row["description"] = _text(item.get("description"))
                    rows.append(row)
            selected = rows[:options.holdings_limit] if field == "holdings" else rows
            data[field] = selected if isinstance(native, list) else None
            original_count = len(native) if isinstance(native, list) else 0
            coverage.append(dict(_coverage(field, rows, selected), original_count=original_count,
                                 invalid_count=original_count - len(rows)))
            if not rows:
                issues.append(field.upper() + "_MISSING")
        if not currency:
            issues.append("CURRENCY_UNKNOWN")
        if not data["holdings_as_of"]:
            issues.append("HOLDINGS_EFFECTIVE_DATE_UNKNOWN")
        if not data["last_updated"]:
            issues.append("OBSERVATION_TIME_UNKNOWN")
        units = {"weight": "fraction", "net_expense_ratio": "fraction", "net_assets": "currency amount",
                 "portfolio_turnover": "fraction", "dividend_yield": "fraction"}
        return data, coverage, currency, observed_at, units, issues
    return _fiscal_projection(function, payload, options)


def _item(symbol, function, options, api_key, deadline):
    from backend.services.market_data import av_fundamentals_service as av

    result = dict(symbol=None, market=None, provider_symbol=None, provider_identity={}, data=None,
                  data_as_of=None, currency=None, units={}, fetched_at=None, cache_hit=False,
                  coverage=[], limitations=[], status="UNAVAILABLE", reasons=[])
    try:
        ticker, market = parse_symbol(symbol.upper())
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,15}", ticker):
            raise ValueError()
    except ValueError:
        return dict(result, reasons=["INVALID_SECURITY_IDENTITY"])
    canonical = normalize_symbol(ticker, market)
    result.update(symbol=canonical, market=canonical.rsplit(":", 1)[1])
    if market != "US" or not re.fullmatch(r"[A-Z][A-Z0-9]{0,14}(?:[.-][A-Z])?", ticker):
        return dict(result, reasons=["UNSUPPORTED_MARKET_OR_SECURITY"])
    if not api_key:
        return dict(result, reasons=["MARKET_DATA_DISABLED"])
    if api_key == "demo":
        return dict(result, reasons=["PROVIDER_NOT_CONFIGURED"])
    if time.monotonic() >= deadline:
        return dict(result, reasons=["BUDGET_EXHAUSTED"])

    provider_symbol = symbol_to_av_ticker(canonical)
    payload, diagnostic = av._endpoint(function, provider_symbol, api_key, deadline=deadline)
    result["provider_symbol"] = provider_symbol
    if time.monotonic() >= deadline:
        return dict(result, reasons=["BUDGET_EXHAUSTED"])
    if diagnostic["status"] != "available":
        return dict(result, reasons=[REASONS.get(diagnostic["status"], "INVALID_RESPONSE")])

    result.update(fetched_at=diagnostic["fetched_at"], cache_hit=diagnostic["cache_hit"])
    identity = {key: _text(payload[key]) for key in IDENTITY_FIELDS if key in payload}
    returned_symbols = {payload[key] for key in ("symbol", "Symbol") if isinstance(payload.get(key), str)}
    foreign_exchanges = {"HKEX", "HKG", "SSE", "SZSE", "SHH", "SHZ", "LSE", "TSX", "ASX", "BSE", "NSE"}
    if returned_symbols - {provider_symbol} or (identity.get("Exchange") or "").upper() in foreign_exchanges:
        return dict(result, reasons=["IDENTITY_MISMATCH"])
    if function != "ETF_PROFILE" and not returned_symbols:
        return dict(result, reasons=["INVALID_RESPONSE"])
    data, coverage, currency, as_of, units, limitations = _project(function, payload, options)
    if not returned_symbols:
        limitations.append("REQUEST_BOUND_IDENTITY")
    if function == "OVERVIEW":
        usable = any(data[key] is not None for key in OVERVIEW_NUMBERS) or bool(identity.get("Name"))
    elif function == "ETF_PROFILE":
        usable = any(data[key] is not None for key in ETF_NUMBERS) or any(c["returned_count"] for c in coverage)
    else:
        usable = any(c["returned_count"] for c in coverage)
    return dict(result, provider_identity=identity, data=data if usable else None, coverage=coverage,
                currency=currency, data_as_of=as_of, units=units,
                status=("PARTIAL" if limitations else "OK") if usable else "UNAVAILABLE",
                reasons=[] if usable else ["DATA_MISSING"],
                limitations=list(dict.fromkeys(limitations + ["PROVIDER_OBSERVATION_ONLY"])))


def get_market_data(query, *, allow_network):
    from backend.services.market_data.av_fundamentals_service import get_next_av_key

    request = MarketDataQuery.model_validate(query)
    deadline = time.monotonic() + EXECUTION_SECONDS
    queried_at = datetime.now(timezone.utc).isoformat()
    function = ENDPOINTS[request.data_type]
    enabled = allow_network and os.getenv("AV_DEV_MOCK") != "1" and os.getenv("PUBLIC_DEMO_MODE", "").lower() != "true"
    api_key = get_next_av_key() if enabled else None
    results = [_item(symbol, function, request.parameters, api_key, deadline) for symbol in request.symbols]
    if all(item["status"] == "OK" for item in results):
        status = "OK"
    elif all(item["status"] == "UNAVAILABLE" for item in results):
        status = "UNAVAILABLE"
    else:
        status = "PARTIAL"
    return dict(schema_version="market-data/v1", status=status, data_type=request.data_type,
                provider="alpha_vantage", provider_function=function, queried_at=queried_at, results=results)
