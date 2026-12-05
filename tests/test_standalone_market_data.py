from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from backend.services.market_data import av_fundamentals_service as av, cache, standalone as market


@pytest.fixture(autouse=True)
def isolation(monkeypatch):
    cache._cache.clear()
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-fixture")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "false")
    monkeypatch.delenv("AV_DEV_MOCK", raising=False)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 5, tzinfo=tz)

    monkeypatch.setattr(market, "datetime", FixedClock)
    monkeypatch.setattr(av.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("Live network in regression"))
    yield
    cache._cache.clear()


def query(data_type, symbols=("ABC:US",), parameters=None, *, allow_network=True):
    return market.get_market_data(dict(data_type=data_type, symbols=list(symbols), parameters=parameters or {}),
                                  allow_network=allow_network)


@pytest.mark.parametrize("data_type,function", [
    ("company_overview", "OVERVIEW"), ("earnings_estimates", "EARNINGS_ESTIMATES"),
    ("etf_profile", "ETF_PROFILE"), ("income_statement", "INCOME_STATEMENT"),
    ("balance_sheet", "BALANCE_SHEET"), ("cash_flow", "CASH_FLOW"), ("earnings_history", "EARNINGS"),
])
def test_single_endpoint(data_type, function, monkeypatch):
    calls = []

    def fetch(endpoint, ticker, key, *, deadline):
        calls.append((endpoint, ticker, deadline))
        return {}

    monkeypatch.setattr(av, "_av_get", fetch)
    monkeypatch.setattr(av, "fetch_fundamentals", lambda *args: pytest.fail("Aggregate research call"))
    output = query(data_type)
    assert output["provider_function"] == function
    assert [(op, ticker) for op, ticker, _ in calls] == [(function, "ABC")]
    assert output["results"][0]["reasons"] == ["DATA_MISSING"]


def test_overview_preserves_ratings_and_identity_without_inventing_time(monkeypatch):
    payload = dict(Symbol="ABC", AssetType="Common Stock", Exchange="NASDAQ", Name="Example Corp",
                   Currency="USD", LatestQuarter="2025-01-01", AnalystTargetPrice="12.50",
                   AnalystRatingStrongBuy="7", AnalystRatingBuy="4", AnalystRatingHold="2",
                   AnalystRatingSell="0", PERatio="9.8", Address="Do not project", Note=None)
    monkeypatch.setattr(av, "_av_get", lambda *args, **kwargs: payload)
    item = query("company_overview")["results"][0]
    assert item["provider_identity"]["Name"] == "Example Corp"
    assert item["data_as_of"] is None and item["data"]["LatestQuarter"] == "2025-01-01"
    data = item["data"]
    assert data["AnalystRatingSell"] == "0" and data["AnalystRatingStrongSell"] is None
    assert data["AnalystTargetPrice"] == "12.50" and data["PERatio"] == "9.8"
    assert not {"Address", "Note", "target_sample_size"} & data.keys()


def test_forecasts_keep_native_horizon_and_separate_counts(monkeypatch):
    estimates = [dict(date="2028-01-31", horizon="fiscal year", eps_estimate_average="2.34",
                      eps_estimate_analyst_count="4", revenue_estimate_analyst_count="5",
                      eps_estimate_revision_up_trailing_7_days="0"),
                 dict(date="2027-01-31", horizon="fiscal year", revenue_estimate_average="1234567",
                      eps_estimate_average="None"),
                 dict(date="2027-04-30", horizon="fiscal quarter", eps_estimate_average="3.45")]
    monkeypatch.setattr(av, "_av_get", lambda *args, **kwargs: {"symbol": "ABC", "estimates": estimates})
    item = query("earnings_estimates", parameters={"horizon": "annual", "limit": 2})["results"][0]
    rows = item["data"]["annual"]
    assert len(rows) == 2 and "quarterly" not in item["data"]
    assert rows[0]["horizon"] == "fiscal year" and item["currency"] is None
    assert rows[1]["eps_estimate_analyst_count"] == "4" and rows[1]["revenue_estimate_analyst_count"] == "5"
    assert rows[1]["eps_estimate_revision_up_trailing_7_days"] == "0" and rows[0]["eps_estimate_average"] is None
    assert item["coverage"][0]["last_fiscal_end"] == "2028-01-31"
    assert av.response_diagnostic("EARNINGS_ESTIMATES", {"estimates": estimates}, "test-fixture")["row_count"] == 3


def test_etf_cut_holdings_but_not_allocations_and_reuse_raw_cache(monkeypatch):
    payload = dict(net_assets="12000", net_expense_ratio="0.001",
                   last_updated="2025-01-02 00:01 UTC",
                   holdings=[dict(symbol=ticker, weight="0.1") for ticker in ("A", "B", "C")],
                   sectors=[dict(sector="Technology", weight="0.7"), dict(sector="Utilities", weight="0.2")])
    with patch.object(av, "_av_get", return_value=payload) as fetch:
        narrow = query("etf_profile", parameters={"holdings_limit": 1})["results"][0]
        wide = query("etf_profile", parameters={"holdings_limit": 3})["results"][0]
        assert fetch.call_count == 1
        assert wide["cache_hit"] and wide["fetched_at"] == narrow["fetched_at"]
        assert narrow["coverage"][0]["original_count"] == 3 and narrow["coverage"][0]["truncated"]
        assert narrow["coverage"][0]["returned_count"] == 1 and wide["coverage"][0]["returned_count"] == 3
        assert len(narrow["data"]["sectors"]) == 2 and narrow["data"]["asset_allocation"] is None
        assert narrow["currency"] is None and narrow["data"]["holdings_as_of"] is None
        assert narrow["data_as_of"] == "2025-01-02T00:01:00+00:00"
        assert "REQUEST_BOUND_IDENTITY" in narrow["limitations"] and narrow["provider_identity"] == {}
        assert query("etf_profile", allow_network=False)["results"][0]["reasons"] == ["MARKET_DATA_DISABLED"]
        monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "other-fixture")
        assert not query("etf_profile")["results"][0]["cache_hit"]
        assert fetch.call_count == 2


def test_reports_pick_fiscal_periods_without_inventing_currency_or_zero():
    rows = [dict(fiscalDateEnding=f"202{i}-09-30", reportedCurrency="GBP", totalRevenue="0", netIncome="None")
            for i in range(6)]
    with patch.object(av, "_av_get", return_value={"symbol": "ABC", "annualReports": rows}) as fetch:
        output = query("income_statement", parameters={"period": "annual"})["results"][0]
        assert output["status"] == "PARTIAL" and output["currency"] == "GBP"
        assert "KEY_FINANCIAL_FIELDS_MISSING" in output["limitations"]
        assert "netIncome" in output["coverage"][0]["missing_key_fields_by_period"]["2025-09-30"]
        assert output["coverage"][0]["returned_fiscal_ends"] == [f"202{i}-09-30" for i in (5, 4, 3, 2)]
        assert "totalRevenue" not in output["coverage"][0]["missing_key_fields_by_period"]["2025-09-30"]
        assert [row["fiscalDateEnding"] for row in output["data"]["annual"]] == [f"202{i}-09-30" for i in (5, 4, 3, 2)]
        assert output["data"]["annual"][0]["totalRevenue"] == "0" and output["data"]["annual"][0]["netIncome"] is None
        assert output["coverage"][0]["original_count"] == 6
        assert query("income_statement")["results"][0]["status"] == "PARTIAL"
        assert fetch.call_count == 1


def test_selection_filters_before_truncation_and_reuses_forecast_cache():
    dates = ("2029-01-31", "2025-01-31", "2028-01-31", "2027-01-31", "2026-12-05")
    rows = [dict(date=value, horizon="fiscal year", eps_estimate_average="5") for value in dates]
    rows.append(dict(date="2027-01-01", horizon="fiscal quarter", eps_estimate_average="1"))
    with patch.object(av, "_av_get", return_value={"symbol": "ABC", "estimates": rows}) as fetch:
        upcoming = query("earnings_estimates", parameters={"horizon": "annual", "limit": 2})["results"][0]
        assert upcoming["coverage"][0]["returned_fiscal_ends"] == ["2026-12-05", "2027-01-31"]
        assert upcoming["coverage"][0]["eligible_count"] == 4
        assert upcoming["coverage"][0]["selection_reference_date"] == "2026-12-05"
        ended = query("earnings_estimates", parameters={
            "horizon": "annual", "selection": "ended", "limit": 2})["results"][0]
        assert ended["coverage"][0]["returned_fiscal_ends"] == ["2025-01-31"]
        assert "REQUESTED_PERIOD_COUNT_UNAVAILABLE" in ended["limitations"]
        all_periods = query("earnings_estimates", parameters={
            "horizon": "annual", "selection": "all", "limit": 2})["results"][0]
        assert all_periods["coverage"][0]["returned_fiscal_ends"] == ["2029-01-31", "2028-01-31"]
        assert ended["cache_hit"] and all_periods["cache_hit"] and fetch.call_count == 1


def test_etf_ranks_full_weights_and_marks_unrankable_rows():
    rows = [dict(symbol=symbol, weight=weight) for symbol, weight in (
        ("ZERO", "0"), ("TIEA", "0.200"), ("BAD", "n/a"), ("TOP", "0.3"), ("TIEB", "0.2"),
        ("NAN", "NaN"), ("SHORT", "-0.03"))]
    rows.append({"symbol": "n/a", "description": "Unlisted asset", "weight": "0.25"})
    with patch.object(av, "_av_get", return_value={"holdings": rows, "leveraged": "NO"}):
        item = query("etf_profile", parameters={"holdings_limit": 5})["results"][0]
        assert [x["symbol"] for x in item["data"]["holdings"]] == ["TOP", None, "TIEA", "TIEB", "ZERO"]
        assert item["data"]["holdings"][1]["description"] == "Unlisted asset"
        assert item["data"]["leveraged"] == "NO"
        assert item["coverage"][0]["unrankable_count"] == 2
        assert item["coverage"][0]["rankable_count"] == 6 and item["coverage"][0]["truncated"]
        assert item["coverage"][0]["missing_symbol_count"] == 1
        assert {"HOLDINGS_RANKING_INCOMPLETE", "HOLDING_SYMBOLS_MISSING"} <= set(item["limitations"])


def test_report_count_and_amount_coverage_are_independent():
    row = dict(fiscalDateEnding="2025-09-30", reportedCurrency="GBP", totalRevenue="0",
               grossProfit="0", operatingIncome="0", netIncome="0")
    with patch.object(av, "_av_get", return_value={"symbol": "ABC", "annualReports": [row]}):
        thin = query("income_statement", parameters={"period": "annual", "limit": 3})["results"][0]
        assert thin["status"] == "PARTIAL"
        assert thin["coverage"][0]["missing_key_fields_by_period"] == {}
        assert "REQUESTED_PERIOD_COUNT_UNAVAILABLE" in thin["limitations"]
        enough = query("income_statement", parameters={"period": "annual", "limit": 1})["results"][0]
        assert enough["status"] == "OK" and enough["data"]["annual"][0]["netIncome"] == "0"


def test_partial_batch_status_and_precluding_wrong_security():
    receipts = {
        "A": {"Symbol": "A", "Name": "Example A", "PERatio": "9.8"},
        "B": {"Symbol": "OTHER", "Name": "Wrong"},
        "C": {"Symbol": "C", "Name": "Other Market", "Exchange": "HKEX"},
        "D": {"Information": "This is a premium endpoint"},
    }
    with patch.object(av, "_av_get", side_effect=lambda _, ticker, *a, **kw: receipts[ticker]) as fetch:
        result = query("company_overview", ["A:US", "B:US", "C:US", "D:US", "0700:HK"])
        assert result["status"] == "PARTIAL" and fetch.call_count == 4
        assert [x["reasons"] for x in result["results"]] == [
            [], ["IDENTITY_MISMATCH"], ["IDENTITY_MISMATCH"], ["ACCESS_DENIED"], ["UNSUPPORTED_MARKET_OR_SECURITY"],
        ]


@pytest.mark.parametrize("payload,reason", [
    ({}, "DATA_MISSING"), ([], "INVALID_RESPONSE"), ({"estimates": "unexpected"}, "INVALID_RESPONSE"),
    ({"Note": "API rate limit exceeded per minute"}, "RATE_LIMITED"),
    ({"_av_error": "network_timeout"}, "PROVIDER_TIMEOUT"),
    ({"_av_error": "pacing_queue_budget_exhausted"}, "BUDGET_EXHAUSTED"),
])
def test_failures_not_data_or_cached(payload, reason):
    with patch.object(av, "_av_get", return_value=payload) as fetch:
        for _ in range(2):
            item = query("earnings_estimates")["results"][0]
            assert item["reasons"] == [reason] and item["data"] is None and item["fetched_at"] is None
        assert fetch.call_count == 2


def test_deadline_preserves_completed_items(monkeypatch):
    now = [10]
    monkeypatch.setattr(market, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def fetch(_, ticker, *args, deadline):
        assert deadline == 40
        now[0] += 16
        return {"Symbol": ticker, "Name": "Example", "PERatio": "12"}

    with patch.object(av, "_av_get", side_effect=fetch) as transport:
        output = query("company_overview", ["A:US", "B:US", "C:US"])
    assert output["status"] == "PARTIAL"
    assert [item["reasons"] for item in output["results"]] == [[], ["BUDGET_EXHAUSTED"], ["BUDGET_EXHAUSTED"]]
    assert transport.call_count == 2


@pytest.mark.parametrize("data_type,parameters", [
    ("not_a_provider_function", {}), ("company_overview", {"period": "annual"}),
    ("company_overview", {"provider_url": "https://example.test"}),
    ("earnings_estimates", {"period": "annual", "horizon": "annual"}),
    ("income_statement", {"limit": 21}), ("income_statement", {"limit": "2"}),
    ("etf_profile", {"holdings_limit": 101}),
])
def test_rejects_outside_contract(data_type, parameters):
    with pytest.raises(ValidationError):
        query(data_type, parameters=parameters)
