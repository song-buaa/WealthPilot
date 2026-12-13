"""Closed-day security prices are separate from holdings, cash and account proof."""
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from backend.services.portfolio_history import daily_state as daily
from backend.services.portfolio_history.period_close import eligible_close, project_closes
from backend.services.portfolio_history.period_events import boundary_valuation_proof
from backend.services.portfolio_history.period_inputs import _qualify_boundary, read_period_inputs
from backend.services.portfolio_history.period_performance_contracts import SecurityClose
from pocs.poc02_wealth_mcp.reader import readonly_snapshot
from tests.test_daily_asset_state import _view, database  # noqa: F401
from tests.test_period_performance import calculate, cash, inputs, stock

DAY = date(2026, 12, 13)
REQUEST = {"period": {"dates": {"start_date": "2026-12-01", "end_date_inclusive": "2026-12-12"}}}


def close(**updates):
    return dict(dict(portfolio_id=1, account_ref="a", source="IBKR", instrument_ref="ABC:US",
                     exchange="NASDAQ", currency="USD", price_basis="RAW_DAILY_CLOSE",
                     market_date="2026-12-11", native_price="12", price_at=None,
                     source_ref="fixture:close", source_sha256="a"*64), **updates)


@pytest.mark.parametrize("day,market,exchange,quote_date,valid", [
    ("2026-12-01", "US", "NASDAQ", "2026-11-27", False),  # Monday session still open
    ("2026-12-12", "US", "NASDAQ", "2026-12-10", False),  # BJT Saturday, US Friday
    ("2026-12-13", "US", "NASDAQ", "2026-12-11", True),
    ("2026-12-13", "US", "NASDAQ", "2026-12-10", False),
    ("2026-12-13", "US", "NASDAQ", "2026-12-14", False),
    ("2026-12-13", "LSE", "LSEETF", "2026-12-11", True),
    ("2026-12-13", "LSE", "EBS", "2026-12-11", False),
    ("2026-12-13", "HK", "SEHK", "2026-12-11", True),
    ("2026-12-13", "SH", "SSE", "2026-12-11", True),
    ("2026-12-13", "CRYPTO", "SPOT", "2026-12-11", False),
    ("2026-11-27", "US", "NYSE", "2026-11-25", True),  # Thanksgiving
    ("2026-11-27", "HK", "SEHK", "2026-11-26", False),
    ("2026-12-29", "LSE", "XLON", "2026-12-24", True),  # substitute Boxing Day
    ("2026-10-02", "SH", "SSE", "2026-09-30", True),
])
def test_market_calendar(day, market, exchange, quote_date, valid):
    quote = close(instrument_ref="ABC:" + market, exchange=exchange, market_date=quote_date)
    assert eligible_close(SecurityClose(**quote), date.fromisoformat(day)) is valid


def sample():
    fx = dict(rate="7", rate_date="2026-12-11", fetched_at="2026-12-12T00:00:00Z",
              source="stored", quality="current")
    position = stock(0, 2, cny_value=None, currency="USD", source_ref="run:1", fx_quote_to_cny=fx,
                     effective_at="2026-12-12T15:00:00Z", observed_fact_quality="FACT")
    data = inputs({"a": [stock(140, 2), cash(10)]}, {"a": [position, cash(10)]}, end=DAY)
    for side in ("opening_boundary", "closing_boundary"):
        boundary = data[side]
        boundary["payload"].update(reference={}, business_date=boundary["payload"]["business_date"].isoformat())
        account = boundary["payload"]["sources"][0]["accounts"][0]
        account.update(source_ref="verified:run", financing_coverage="COMPLETE", settlement_coverage="COMPLETE")
    return data


def evaluate(data, quotes):
    data = deepcopy(data)
    data["closing_boundary"] = project_closes(data["closing_boundary"], 1, quotes)
    identities = {g["source"]: dict(coverage="COMPLETE", refs={a["account_ref"] for a in g["accounts"]})
                  for g in data["sources"]}
    data["boundary_qualifications"] = [_qualify_boundary(data[k], identities)
                                       for k in ("opening_boundary", "closing_boundary")]
    return calculate(data, request=REQUEST, end=DAY), data["closing_boundary"]


@pytest.mark.parametrize("stamp", [None, "2026-12-11T16:00:00-05:00"])
def test_price_only_and_dietz(stamp):
    data = sample()
    r, boundary = evaluate(data, [close(price_at=stamp)])
    assert boundary["payload"] == data["closing_boundary"]["payload"]
    projection, = boundary["close_projections"]
    assert projection["quote"]["price_at"] == stamp
    assert projection["quote"]["market_date"] == "2026-12-11"
    assert "a"*64 in r.evidence_refs
    assert r.instruments[0].closing_value.value == 168
    assert r.instruments[0].contribution.status == "ESTIMATED"
    assert r.categories[1].contribution.status == "ESTIMATED"
    for x in (r.portfolio, r.sources[0].accounts[0].performance):
        assert x.net_investment_gain.value == 28 and x.net_investment_gain.status == "ESTIMATED"
        assert x.modified_dietz.status == "ESTIMATED" and x.modified_dietz.display == "18.67%"
    assert evaluate(data, [close(source_sha256="b"*64)])[0].evidence_digest != r.evidence_digest


@pytest.mark.parametrize("changes", [
    {"account_ref": "b"}, {"source": "TIGER"}, {"portfolio_id": 2}, {"currency": "HKD"},
    {"instrument_ref": "BBB:US"}, {"price_at": "2026-12-11T20:59:00Z"},
    {"price_at": "2026-12-13T00:00:01+08:00"}, {"price_at": "2026-12-11T21:00:00"},
    {"source_sha256": "bad"}, {"price_basis": "ADJUSTED_CLOSE"}, {"market_date": None},
])
def test_unusable_evidence_preserves_original_result(changes):
    data = sample()
    assert evaluate(data, [close(**changes)]) == evaluate(data, [])


def test_conflicting_prices_and_no_fx_or_units():
    data = sample()
    assert evaluate(data, [close(), close(native_price="13")]) == evaluate(data, [])
    for patch in [dict(fx_quote_to_cny=None), dict(quantity=None), dict(quality="UNKNOWN"),
                  dict(observed_fact_quality="UNKNOWN"), dict(effective_at=None)]:
        changed = deepcopy(data)
        changed["closing_boundary"]["payload"]["sources"][0]["accounts"][0]["components"][0].update(patch)
        r, record = evaluate(changed, [close()])
        assert "close_projections" not in record and r.portfolio.net_investment_gain.value is None


@pytest.mark.parametrize("missing", ["financing_coverage", "settlement_coverage", "coverage", "cash", "principal"])
def test_no_account_upgrade(missing):
    data = sample()
    a = data["closing_boundary"]["payload"]["sources"][0]["accounts"][0]
    if missing == "cash":
        a["components"][1]["cny_value"] = None
    elif missing == "principal":
        data["sources"][0]["accounts"][0]["principal_coverage"] = "PARTIAL"
    else:
        a[missing] = "UNKNOWN"
    r, _ = evaluate(data, [close()])
    assert r.instruments[0].closing_value.status == "ESTIMATED"
    assert r.portfolio.net_investment_gain.value is None and r.portfolio.modified_dietz.value is None


def test_whole_account_four_hour_guard_still_applies():
    at = (daily.boundary(DAY) - timedelta(hours=5)).isoformat()
    proof = dict(business_date=DAY.isoformat(), revision=1, evidence_sha256="b"*64,
                 source_sha256="a"*64, basis="RECONCILED_COMPONENTS", source_ref="receipt",
                 valuation_at=at, observed_at=at, finance_coverage="COMPLETE",
                 settlement_coverage="COMPLETE", inventory_coverage="COMPLETE",
                 continuity="RECONCILED", net_value_cny="100", owner_binding="owner")
    with pytest.raises(ValueError, match="PERIOD_BOUNDARY_PROOF_CLOCK_INVALID"):
        boundary_valuation_proof(proof, "a"*64, "owner")


def test_existing_readonly_projection_preserves_signed_payload(database):
    path, contract, _ = database
    view = _view(DAY)
    security = view["data_quality"]["security_inputs"][1]
    security.update(valuation_fx=dict(rate="7", rate_date="2026-12-11", source="daily", quality="current",
                                      fetched_at="2026-12-12T00:00:00Z"))
    daily.publish(path, contract, 7, daily.project(DAY, view), reason="DAILY_CAPTURE")
    with readonly_snapshot(path, contract) as connection:
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            def read(**kwargs):
                return read_period_inputs(session, 7, date(2026, 12, 1), DAY, **kwargs)
            original = read()
            quote = close(portfolio_id=7, instrument_ref="SPY:US")
            changed = read(security_closes=[quote])
            again = read(security_closes=())
    for data in (changed, again):
        assert data["closing_boundary"]["payload"] == original["closing_boundary"]["payload"]
        assert data["closing_boundary"]["evidence_sha256"] == original["closing_boundary"]["evidence_sha256"]
    assert calculate(original, request=REQUEST, end=DAY) == calculate(again, request=REQUEST, end=DAY)
    result = calculate(changed, request=REQUEST, end=DAY)
    assert result.instruments[0].closing_value.value == Decimal("84")
    assert result.instruments[0].closing_value.status == "ESTIMATED"
    assert result.portfolio.closing_value.value is None


def test_default_digest_and_cursor_ignore_empty_projection():
    data = sample()
    data["closing_boundary"]["payload"]["sources"][0]["accounts"][0]["components"].append(stock(1, 1, "XYZ:US"))
    request = {**REQUEST, "limit": 1}
    before = calculate(data, request=request, end=DAY)
    assert before.next_cursor
    data["closing_boundary"]["close_projections"] = []
    assert before == calculate(data, request=request, end=DAY)


@pytest.mark.parametrize("field,value", [("cny_value", "1"), ("component_ref", "cash")])
def test_rebound_close_rejected(field, value):
    data = sample()
    record = project_closes(data["closing_boundary"], 1, [close()])
    record["close_projections"][0][field] = value
    data["closing_boundary"] = record
    with pytest.raises(ValueError, match="PERFORMANCE_CLOSE"):
        calculate(data, request=REQUEST, end=DAY)


def test_units_do_not_reconcile_and_missing_coverage_stays_unknown():
    data = sample()
    holder = data["closing_boundary"]["payload"]["sources"][0]["accounts"][0]
    holder.update(coverage="PARTIAL")
    holder["components"][0]["quantity"] = "3"
    report, _ = evaluate(data, [close()])
    assert report.instruments[0].contribution.value is None
    assert "INSTRUMENT_QUANTITY_UNRECONCILED" in report.instruments[0].contribution.reasons
    assert report.portfolio.net_investment_gain.value is None


def test_date_only_holiday_after_short_session_never_creates_price_timestamp():
    quote = SecurityClose(**close(exchange="XLON", instrument_ref="ABC:LSE", market_date="2026-12-24"))
    assert eligible_close(quote, date(2026, 12, 29)) and quote.price_at is None
    assert not eligible_close(quote.model_copy(update={"price_at": "2026-12-24T16:30:00Z"}),
                              date(2026, 12, 29))


@pytest.mark.parametrize("quality", ["UNKNOWN", "ESTIMATE", None])
def test_replay_requires_original_quantity_attestation(quality):
    from backend.services.portfolio_history.period_performance_contracts import PeriodInputsV1
    data = sample()
    record = project_closes(data["closing_boundary"], 1, [close()])
    data["closing_boundary"] = record
    model = PeriodInputsV1.model_validate(data)
    assert PeriodInputsV1.model_validate(model.model_dump(mode="json")) == model
    record["payload"]["sources"][0]["accounts"][0]["components"][0]["observed_fact_quality"] = quality
    with pytest.raises(ValueError, match="PERFORMANCE_CLOSE_VALUE_INVALID"):
        PeriodInputsV1.model_validate(data)
    del record["close_projections"]
    assert "close_projections" not in project_closes(record, 1, [close()])


def test_pre_projection_cursor_compatibility_with_quantity_evidence():
    data = sample()
    rows = data["closing_boundary"]["payload"]["sources"][0]["accounts"][0]["components"]
    rows.append(stock(90, 1, "XYZ:US"))
    request = {**REQUEST, "limit": 1}
    current = calculate(data, request=request, end=DAY)
    del rows[0]["observed_fact_quality"]
    legacy = calculate(data, request=request, end=DAY)
    assert current.next_cursor and current.next_cursor == legacy.next_cursor
    assert current.evidence_digest == legacy.evidence_digest
