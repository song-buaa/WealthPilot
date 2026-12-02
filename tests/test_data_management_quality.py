from collections import Counter
from datetime import datetime, timezone

import pytest

from app.asset_views import qualify_view
from app.fx_service import FXService


AT = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
STAMP = AT.isoformat()


def quality_view():
    rows = [dict(id=1, symbol="QQQ:US", account_ref="account_test", currency="USD",
                 vehicle_type="ETF", economic_asset_class="EQUITY", market_value_cny=5000,
                 fx_rate_date="2026-11-20", fx_rate_to_cny=7.1, fx_quality="stale",
                 current_price=700, quantity=1, price_as_of="2026-12-01", price_time_basis="close"),
            dict(id=2, symbol="CASH:USD", account_ref="account_test", currency="USD",
                 vehicle_type="CASH", economic_asset_class="CASH", market_value_cny=800,
                 fx_rate_date="2026-11-20", fx_rate_to_cny=7.1, fx_quality="stale")]
    return dict(captured_at=STAMP, issuer_exposure={},
                data_quality=dict(issues=["MANUAL_VALUE_STALE"], security_inputs=rows, accounts=[
                    dict(account_ref="account_test", last_good_run_id=8, last_attempt_status="success",
                         publication_status="matched", account_synced_at="2026-11-25T02:00:00Z")]),
                views={"get_manual_wealth_items": {"items": [
                    dict(id=3, kind="liability", currency="CNY", current_value=100,
                         effective_included_in_net_worth=True, value_as_of="2020-01-01",
                         quality_issues=["MANUAL_VALUE_STALE", "MANUAL_CONFIRMATION_STALE"])]}})


def test_known_manual_values_and_successful_broker_observations_remain_usable():
    view = quality_view()
    qualify_view(view, at=AT, analysis_scope="net_worth")
    q = view["data_quality"]
    assert all(level["allowed"] for level in q["analysis_eligibility"].values())
    assert "MANUAL_VALUE_STALE" not in q["issues"]
    assert "POSITION_TIME_UNKNOWN_OR_STALE" in q["issues"]
    assert "CASH_TIME_UNKNOWN_OR_STALE" in q["issues"]
    assert view["views"]["get_manual_wealth_items"]["items"][0]["value_as_of"] == "2020-01-01"


@pytest.mark.parametrize(("account_flags", "tier", "expected"), [
    ({"complete": False}, "B", "SYNC_PUBLICATION_UNVERIFIED"),
    ({"publication_status": "diverged"}, "A", "SYNC_PUBLICATION_DIVERGED"),
    ({"fill_sync_pending": True}, "B", "FILL_SYNC_PENDING_OR_UNVERIFIED"),
    ({"last_attempt_status": "failed"}, "C", "LATEST_SYNC_NOT_SUCCESSFUL"),
])
def test_known_account_exceptions_remain(plan_fixture, account_flags, tier, expected):
    plan_fixture["data_quality"]["accounts"][0].update(account_flags)
    qualify_view(plan_fixture, at=AT)
    q = plan_fixture["data_quality"]["analysis_eligibility"]
    assert expected in {b["code"] for b in q[tier]["blockers"]}
    if account_flags.get("last_attempt_status") == "failed":
        assert q["B"]["allowed"]


@pytest.fixture
def plan_fixture():
    return quality_view()


def test_missing_price_is_approximate_only_and_pension_still_blocks_portfolio():
    view = quality_view()
    view["data_quality"]["security_inputs"][0].pop("price_as_of")
    view["data_quality"]["accounts"][0].update(
        complete=False, source_completeness="UNKNOWN", publication_mode="observed_rows"
    )
    qualify_view(view, at=AT)
    assert view["data_quality"]["analysis_eligibility"]["B"]["allowed"]
    assert not view["data_quality"]["analysis_eligibility"]["C"]["allowed"]
    view["views"]["get_manual_wealth_items"]["items"][0]["already_investment_accounted"] = True
    qualify_view(view, at=AT)
    assert "PENSION_HOLDING_LINK_UNVERIFIED" in {
        code["code"] for code in view["data_quality"]["analysis_eligibility"]["B"]["blockers"]
    }
    qualify_view(view, at=AT, symbol="QQQ:US")
    assert view["data_quality"]["analysis_eligibility"]["B"]["allowed"]


def test_daily_fx_shared_no_read_fetch_and_failure_keeps_actual_date(tmp_path, monkeypatch):
    from app import fx_service as module

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT.astimezone(tz)
    monkeypatch.setattr(module, "datetime", Clock)
    attempts = Counter()
    class Provider:
        def fetch_rate(self, origin, destination, date):
            attempts[origin] += 1
            if attempts[origin] == 2 and origin == "USD":
                raise TimeoutError
            return (7.1 if origin == "USD" else 0.91), "2026-11-30"
    path = tmp_path / "daily.json"
    scheduler = FXService(Provider(), daily_path=lambda: path)
    reader = FXService(Provider(), daily_path=lambda: path)
    assert reader.get_quote("USD").rate is None
    assert attempts == {}
    first = scheduler.refresh_daily(["USD", "HKD"], at=AT)
    assert scheduler.refresh_daily(["USD", "HKD"], at=AT) == first
    assert reader.get_quote("USD").rate == 7.1
    assert reader.get_quote("USD", "HKD").rate == pytest.approx(7.1 / 0.91)
    assert attempts == {"USD": 1, "HKD": 1}
    scheduler.refresh_daily(["USD", "HKD"], at=AT.replace(day=3))
    quote = reader.get_quote("USD")
    assert (quote.rate, quote.rate_date, quote.quality) == (7.1, "2026-11-30", "stale")
    assert quote.fetched_at == AT.isoformat()
    assert "FX_REFRESH_FAILED" in quote.issues
    assert attempts == {"USD": 2, "HKD": 2}


def test_qualified_close_keeps_reference_and_broker_valuation_distinct(monkeypatch):
    from backend.services.market_data import quote_service
    from pocs.chatgpt_skills import asset_view
    view = quality_view()
    row = view["data_quality"]["security_inputs"][0]
    view["data_quality"]["investable_security_inputs"] = [row.copy()]
    view["views"]["get_investment_details"] = {"items": [row.copy()]}
    monkeypatch.setattr(asset_view, "now", lambda: AT)

    def quote(symbols, *, allow_network):
        assert symbols == ["QQQ:US"] and allow_network
        return {"quotes": [dict(status="AVAILABLE", symbol="QQQ:US", freshness="RECENT_CLOSE",
                                trading_date="2026-12-01", price=670.01, fetched_at=STAMP,
                                provider="tiger", price_type="CLOSE", currency="USD", time_precision="DATE")]}
    monkeypatch.setattr(quote_service, "market_quotes", quote)
    asset_view.attach_market_valuations(view)
    assert row["market_value_cny"] == 5000
    reference = row["market_valuation"]
    assert reference["reference_value_cny"] == pytest.approx(4757.071)
    assert reference["price_as_of"] == "2026-12-01" and reference["fetched_at"] == STAMP
    assert reference == view["views"]["get_investment_details"]["items"][0]["market_valuation"]

    # A returned quote in native HKD cannot use a stored CNY per-unit basis.
    for entry in (row, *view["data_quality"]["investable_security_inputs"], *view["views"]["get_investment_details"]["items"]):
        entry.pop("market_valuation")
        entry.update(security_currency="USD", original_currency="CNY")
    asset_view.attach_market_valuations(view)
    assert "market_valuation" not in row


def test_current_read_pins_same_fx_generation_and_leaves_stored_amounts(monkeypatch, tmp_path):
    from app import fx_service as module
    day = datetime.now(timezone.utc)
    path = tmp_path / "daily.json"
    monkeypatch.setenv("WEALTHPILOT_FX_DAILY_CACHE", str(path))
    class Provider:
        def fetch_rate(self, *_):
            return 7.2, "2026-01-02"
    writer = FXService(Provider(), daily_path=lambda: path)
    writer.refresh_daily(["USD"], at=day)
    with module.use_daily_valuation():
        market_value, evidence = module.projected_valuation(700, 100, "USD", 7)
        assert (market_value, evidence.rate_date) == (720, "2026-01-02")
        path.unlink()
        assert module.projected_valuation(700, 100, "USD", 7)[0] == 720
        assert module.projected_valuation(700, 99, "USD", 7) == (700, None)
    assert module.projected_valuation(700, 100, "USD", 7) == (700, None)


def test_stock_connect_reference_valuation_and_gross_coverage(monkeypatch, tmp_path):
    from app import fx_service
    from backend.services.market_data import quote_service
    from pocs.chatgpt_skills import asset_view

    base = dict(account_ref="test", vehicle_type="COMMON_STOCK", broker="guojin",
                broker_security_type="QNX_NATIVE_POSITION", currency="CNY", original_currency="CNY",
                current_price=40, quantity=10, price_basis="BROKER_CNY_VALUE_PER_UNIT",
                security_symbol="2015:HK", security_currency="HKD", market_value_cny=410,
                stored_market_value_cny=400)
    rows = [
        dict(base, id=1, symbol="2015.HGT:HK"),
        dict(base, id=2, symbol="2015.SGT:HK", account_ref="another_account",
             quantity=5, market_value_cny=201, stored_market_value_cny=200),
        dict(base, id=3, symbol="3690.HGT:HK", security_symbol="3690:HK"),
        dict(id=4, account_ref="test", symbol="510310:SH", vehicle_type="ETF", market_value_cny=50),
        dict(id=5, account_ref="test", symbol="BTC:SPOT", vehicle_type="CRYPTO", market_value_cny=999),
        dict(id=6, account_ref="test", symbol="X:INVALID", vehicle_type="ETF", market_value_cny=10),
        dict(base, id=7, symbol="2015.HGT:HK", security_symbol="5555:HK", stored_market_value_cny=20),
    ]
    view = dict(data_quality=dict(security_inputs=rows, investable_security_inputs=[r.copy() for r in rows]),
                views=dict(get_investment_details=dict(items=[r.copy() for r in rows])))
    monkeypatch.setattr(asset_view, "now", lambda: AT)
    monkeypatch.setenv("WEALTHPILOT_FX_DAILY_CACHE", str(tmp_path / "fx-daily.json"))
    daily = dict(rates={"HKD": fx_service.FXQuote(0.85, "2026-12-01", STAMP, "provider:test", "current").to_dict()})
    monkeypatch.setattr(fx_service.fx_service, "_read_daily", lambda path: daily)
    request = []

    def quote(symbols, *, allow_network):
        request.append(symbols)
        return {"quotes": [
            dict(symbol="2015:HK", price=46.32, currency="HKD", provider="tiger",
                 status="AVAILABLE", freshness="RECENT_CLOSE", trading_date="2026-12-02", price_type="CLOSE"),
            dict(symbol="3690:HK", price=66.50, currency="CNY", provider="tiger",
                 status="AVAILABLE", freshness="RECENT_CLOSE", trading_date="2026-12-02", price_type="CLOSE"),
        ]}

    monkeypatch.setattr(quote_service, "market_quotes", quote)
    with fx_service.use_daily_valuation():
        asset_view.attach_market_valuations(view)
    assert request == [["2015:HK", "3690:HK"]]
    assert rows[0]["market_valuation"]["reference_value_cny"] == pytest.approx(10 * 46.32 * 0.85)
    assert rows[1]["market_valuation"]["reference_value_cny"] == pytest.approx(5 * 46.32 * 0.85)
    assert rows[0]["market_value_cny"] == 410 and rows[0]["original_currency"] == "CNY"
    assert rows[0]["market_valuation"]["valuation_fx"]["rate_date"] == "2026-12-01"
    assert not any(row.get("market_valuation") for row in rows[2:])
    coverage = view["data_quality"]["market_valuation_coverage"]
    assert (coverage["eligible_symbols"], coverage["requested_symbols"], coverage["valued_symbols"],
            coverage["valued_rows"]) == (5, 2, 1, 2)
    assert coverage["covered_original_value_cny"] == 600
    assert coverage["uncovered_original_value_cny"] == 480
    assert coverage["value_coverage_ratio"] == pytest.approx(600 / 1080)
    assert coverage["uncovered_rows_by_reason"] == {
        "QUOTE_CURRENCY_MISMATCH": 1, "MARKET_UNSUPPORTED": 1, "SECURITY_IDENTITY_UNVERIFIED": 2,
    }

    for row in rows:
        row.pop("market_valuation", None)
    daily["rates"]["HKD"]["rate_date"] = "2026-12-03"
    with fx_service.use_daily_valuation():
        asset_view.attach_market_valuations(view)
    assert not any(row.get("market_valuation") for row in rows)
    assert view["data_quality"]["market_valuation_coverage"]["uncovered_rows_by_reason"]["FX_UNAVAILABLE"] == 2


def test_daily_fx_includes_hkd_from_cny_stock_connect_inventory(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app import database, fx_service
    from app.models import Portfolio, Position, WealthItem

    engine = create_engine("sqlite://")
    Portfolio.metadata.create_all(engine, tables=[Portfolio.__table__, Position.__table__, WealthItem.__table__])
    with Session(engine) as session:
        session.add(Portfolio(id=1, name="test"))
        session.add(Position(portfolio_id=1, symbol="2015.SGT:HK", name="native", asset_class="股票",
                             platform="test", broker="guojin", currency="CNY", original_currency="CNY",
                             broker_security_type="QNX_NATIVE_POSITION"))
        session.commit()
    refreshed = []
    monkeypatch.setattr(database, "get_session", lambda: Session(engine))

    def refresh(currencies):
        refreshed.append(currencies)
        return {"attempt_day": "2026-12-02", "failed_currencies": []}

    monkeypatch.setattr(fx_service.fx_service, "refresh_daily", refresh)
    fx_service.refresh_configured_rates()
    assert refreshed == [{"USD", "CNY", "HKD"}]
    engine.dispose()
