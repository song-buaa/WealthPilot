"""4.7 gold cases. The only database opened here is a temporary read view."""

from datetime import date, datetime, timezone
from decimal import Decimal, localcontext
from types import SimpleNamespace
import sqlite3

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.portfolio_history import period_performance as service
from backend.services.portfolio_history.period_performance_contracts import (
    SOURCES, PerformanceRequest, Period, PeriodInputsV1,
)


START = date(2026, 12, 1)
END = date(2026, 12, 11)
READ = datetime(2026, 12, 12, tzinfo=timezone.utc)
DEFAULT = {"period": {"dates": {"start_date": "2026-12-01", "end_date_inclusive": "2026-12-10"}}}


def cash(amount, ref="cash", **fields):
    return dict({"component_ref": ref, "kind": "CASH", "currency": "CNY",
                 "cny_value": str(amount), "quality": "FACT"}, **fields)


def stock(amount, quantity, symbol="ABC:US", category="EQUITY", **fields):
    return dict({"component_ref": symbol, "kind": "SECURITY", "instrument_ref": symbol,
                 "canonical_category": category, "currency": "CNY",
                 "quantity": str(quantity), "cny_value": str(amount), "quality": "FACT"}, **fields)


def event(ref, kind, amount, *, account="a", day=START, **fields):
    return dict({"event_ref": ref, "account_ref": account, "kind": kind, "business_date": day,
                 "cny_amount": str(amount) if amount is not None else None, "quality": "FACT"}, **fields)


def inputs(opening, closing, events=(), *, start=START, end=END, unknown=(), revisions=(1, 1), attribution=None):
    scope = {"a": "IBKR", "b": "TIGER", "c": "GUOJIN", "d": "BINANCE_SPOT",
             "bank1": "CMB_CHAOCHAOBAO", "bank2": "HSBC_ONE"}
    refs = set(opening or {}) | set(closing or {})

    def groups(day, rows, revision):
        if rows is None:
            return None
        return {"revision": revision, "status": "PARTIAL" if unknown else "COMPLETE",
                "evidence_sha256": str(revision % 10) * 64,
                "payload": {"business_date": day, "scope_revision": "scope-v1", "captured_at_utc": READ,
                            "sources": [{"source": source, "coverage": "UNKNOWN" if source in unknown else "COMPLETE",
                                         "accounts": [dict(account_ref=ref, coverage="COMPLETE", quality="FACT",
                                                           source_inventory_empty_confirmed=not rows[ref],
                                                           components=rows[ref])
                                                      for ref in sorted(rows) if scope[ref] == source]}
                                        for source in SOURCES]}}

    return {"portfolio_id": 1, "scope_revision": "scope-v1", "read_at": READ,
            "opening_boundary": groups(start, opening, revisions[0]),
            "closing_boundary": groups(end, closing, revisions[1]), "events": events,
            "sources": [{"source": source, "coverage": "UNKNOWN" if source in unknown else "COMPLETE",
                         "accounts": [dict(account_ref=ref, principal_coverage="COMPLETE",
                                           attribution_coverage=(attribution or {}).get(ref, "COMPLETE"))
                                      for ref in sorted(refs) if scope[ref] == source]}
                        for source in SOURCES]}


def result(opening, closing, events=(), *, request=None, start=START, end=END, **kwargs):
    evidence = inputs(opening, closing, events, start=start, end=end, **kwargs)
    return calculate(evidence, request=request, start=start, end=end)


def calculate(evidence, *, request=None, start=START, end=END):
    period = Period(start=start, end=end)
    return service.calculate_period_performance(PeriodInputsV1.model_validate(evidence),
                                                PerformanceRequest.model_validate(request or DEFAULT),
                                                period, period)


def test_no_flow_and_no_double_count_financing():
    result_ = result({"a": [stock(120, 1), cash(-20), cash(-20, "loan", kind="FINANCING",
                                                           included_in_component_ref="cash")]},
                     {"a": [stock(130, 1), cash(-20)]},
                     [event("loan", "FINANCING_PRINCIPAL", 20)])
    assert result_.portfolio.opening_value.value == 100
    assert result_.portfolio.net_investment_gain.value == 10
    assert result_.portfolio.modified_dietz.display == "10.00%"
    assert result_.instruments[0].contribution.value == 10
    assert result_.unallocated.value == 0
    assert [source.source for source in result_.sources] == list(SOURCES)


@pytest.mark.parametrize("day, rate", [(START, "5.00%"), (date(2026, 12, 10), "9.09%")])
def test_dietz_whole_day_weights(day, rate):
    perf = result({"a": [cash(100)]}, {"a": [cash(210)]},
                  [event("in", "EXTERNAL_CASH", 100, day=day)]).portfolio
    assert perf.net_investment_gain.value == 10
    assert perf.modified_dietz.display == rate


def test_multiple_flows_end_exclusive_and_scope_change():
    events = [event("in", "EXTERNAL_CASH", 100),
              event("out", "EXTERNAL_CASH", -40, day=date(2026, 12, 6)),
              event("scope-entry", "SCOPE_CHANGE", 10, day=date(2026, 12, 10)),
              event("next", "EXTERNAL_CASH", 999, day=END)]
    perf = result({"a": [cash(100)]}, {"a": [cash(189)]}, events).portfolio
    assert perf.net_external_flow.value == 70
    assert perf.net_investment_gain.value == 19
    with localcontext() as context:
        context.prec = 60
        assert perf.modified_dietz.value == Decimal(19) / Decimal(181)


def transfer(ref, kind, amount, account, *, day=START, **fields):
    return event(ref, kind, amount, account=account, day=day, transfer_ref="paired",
                 transfer_scope="INTERNAL", counterparty_account_ref="a" if account == "b" else "b", **fields)


def test_cross_currency_internal_transfer_and_fx_is_not_contribution_twice():
    events = [transfer("out", "CASH_TRANSFER", -20, "a", native_amount="-20", currency="CNY"),
              transfer("in", "CASH_TRANSFER", 20, "b", native_amount="3", currency="USD",
                       day=date(2026, 12, 3), fx_ref="source-ref"),
              event("exchange", "FX_CONVERSION", 200, account="b")]
    r = result({"a": [cash(100)], "b": [cash(30)]}, {"a": [cash(80)], "b": [cash(50)]}, events)
    assert r.portfolio.net_external_flow.value == 0 and r.portfolio.net_investment_gain.value == 0
    assert r.sources[0].accounts[0].performance.net_external_flow.value == -20
    assert r.sources[1].performance.net_external_flow.value == 20


def test_in_transit_at_period_end_needs_evidence():
    before = {"a": [cash(100)], "b": [cash(10)]}
    after = {"a": [cash(80)], "b": [cash(10)]}
    out = transfer("out", "CASH_TRANSFER", -20, "a", day=date(2026, 12, 10))
    evidence = inputs(before, after, [out])
    assert calculate(evidence).portfolio.net_investment_gain.status == "UNKNOWN"
    evidence["closing_boundary"]["payload"]["transit"] = [
        cash(20, "transit", kind="IN_TRANSIT", transfer_ref="paired")]
    assert calculate(evidence).portfolio.net_investment_gain.value == 0


def test_transfer_and_same_instrument_aggregate_and_closed():
    events = [transfer("ship", "SECURITY_TRANSFER", -100, "a", instrument_ref="ABC:US", quantity_delta="-1"),
              transfer("receive", "SECURITY_TRANSFER", 100, "b", instrument_ref="ABC:US", quantity_delta="1"),
              event("sell", "EXECUTION", 120, account="b", instrument_ref="ABC:US", quantity_delta="-1")]
    r = result({"a": [stock(100, 1)], "b": [cash(10)]},
               {"a": [], "b": [cash(130)]}, events)
    symbol = r.instruments[0]
    assert symbol.holding_status == "CLOSED"
    assert symbol.contribution.value == r.portfolio.net_investment_gain.value == 20
    assert r.sources[0].accounts[0].performance.net_investment_gain.value == 0
    assert r.sources[1].accounts[0].performance.net_investment_gain.value == 20


def test_intraperiod_round_trip_distributions_and_fees():
    events = [event("buy", "EXECUTION", -80, instrument_ref="ABC:US", quantity_delta="1"),
              event("dividend", "DIVIDEND", 5, instrument_ref="ABC:US"),
              event("sell", "EXECUTION", 95, day=date(2026, 12, 5), instrument_ref="ABC:US", quantity_delta="-1"),
              event("fee", "FEE", -2, instrument_ref="ABC:US"),
              event("duplicate-fee", "FEE", -2, instrument_ref="ABC:US", included_in_event_ref="fee")]
    before, after = {"a": [cash(100)]}, {"a": [cash(118)]}
    r = result(before, after, events)
    instrument, = r.instruments
    assert instrument.holding_status == "CLOSED"
    assert instrument.realized_price_gain.value == 15 and instrument.unrealized_price_gain.value == 0
    assert instrument.contribution.value == r.portfolio.net_investment_gain.value == 18
    assert r.unallocated.value == 0


def test_period_market_anchor_excludes_old_pnl_and_preserves_unknown_fees():
    r = result({"a": [stock(100, 1)]}, {"a": [stock(109, 1)]}, attribution={"a": "PARTIAL"})
    assert r.portfolio.net_investment_gain.value == 9
    assert r.instruments[0].contribution.status == "UNKNOWN"
    assert r.unallocated.value == 9
    r = result({"a": [stock(100, 1)]}, {"a": [stock(109, 1)]})
    assert r.instruments[0].unrealized_price_gain.value == 9


def test_classification_cannot_create_artificial_gain():
    left = {"a": [stock(100, 1)]}
    right = {"a": [stock(120, 1, category="OTHER")]}
    r = result(left, right)
    amounts = {category.category: category.contribution.value for category in r.categories}
    assert amounts["UNCLASSIFIED"] == 20
    assert amounts["EQUITY"] is None and amounts["OTHER"] is None
    reclass = [event("old", "RECLASSIFICATION", -110, instrument_ref="ABC:US", category="EQUITY"),
               event("new", "RECLASSIFICATION", 110, instrument_ref="ABC:US", category="OTHER")]
    r = result(left, right, reclass)
    amounts = {category.category: category.contribution.value for category in r.categories}
    assert amounts["EQUITY"] == amounts["OTHER"] == 10
    assert r.unallocated.value == 0


def test_missing_dates_fx_endpoints_and_near_zero():
    r = result({"a": [cash(100)]}, {"a": [cash(115)]}, [event("in", "EXTERNAL_CASH", 10, day=None)])
    assert r.portfolio.net_investment_gain.value == 5
    assert r.portfolio.modified_dietz.reasons == ("FLOW_DATE_UNVERIFIED",)
    for left, right in [(None, {"a": [cash(100)]}), ({"a": [cash(100)]}, None),
                        ({"a": [cash(100, currency="USD")]}, {"a": [cash(110)]})]:
        assert result(left, right).portfolio.net_investment_gain.status == "UNKNOWN"
    for base in (0, "-1", "0.004"):
        perf = result({"a": [cash(base)]}, {"a": [cash(10)]}).portfolio
        assert perf.modified_dietz.reasons == ("LOW_CAPITAL_BASE",)


def test_coverage_partial_subset_and_qualified_estimate():
    left = {"a": [cash(100, quality="ESTIMATE")], "b": [cash(20)]}
    right = {"a": [cash(110)], "b": [cash(30)]}
    evidence = inputs(left, right, unknown=("TIGER",))
    evidence["sources"][1]["accounts"][0]["principal_coverage"] = "UNKNOWN"
    r = calculate(evidence)
    assert r.portfolio.net_investment_gain.value is None
    assert r.subset.account_refs == ("a",)
    assert r.subset.performance.net_investment_gain.status == "PARTIAL"
    assert r.sources[0].accounts[0].performance.net_investment_gain.status == "ESTIMATED"
    assert len(r.sources) == 6
    assert r.model_dump(mode="json")["sources"][0]["accounts"][0]["performance"]["modified_dietz"]["value"] == "0.1"


def test_bank_cash_and_unallocated_account_fee():
    r = result({"bank1": [cash(100)], "a": [cash(100)]},
               {"bank1": [cash(110)], "a": [cash(98)]},
               [event("interest", "INTEREST", 10, account="bank1", cash_component_ref="cash"),
                event("account-fee", "FEE", -2)])
    assert r.portfolio.net_investment_gain.value == 8
    assert next(item for item in r.categories if item.category == "CASH").contribution.value == 10
    assert r.unallocated.value == -2


def test_revisions_pagination_and_adjacent_periods():
    begin, bridge, final = ({"a": [stock(i, 1), stock(i, 1, "XYZ:US")]} for i in (100, 110, 120))
    req = {**DEFAULT, "limit": 1}
    first = result(begin, bridge, request=req, revisions=(1, 2))
    next_ = result(begin, bridge, request={**req, "cursor": first.next_cursor}, revisions=(1, 2))
    assert first.instruments[0].instrument_ref != next_.instruments[0].instrument_ref
    assert first.portfolio == next_.portfolio
    with pytest.raises(ValueError, match="PERFORMANCE_RESULT_CHANGED"):
        result(begin, bridge, request={**req, "cursor": first.next_cursor}, revisions=(1, 3))
    with pytest.raises(ValueError, match="PERFORMANCE_RESULT_CHANGED"):
        result(begin, bridge, request={**req, "account_ref": "a", "cursor": first.next_cursor}, revisions=(1, 2))
    adjacent = result(bridge, final, start=END, end=date(2026, 12, 21), revisions=(2, 1))
    assert adjacent.opening_boundary == first.closing_boundary
    assert adjacent.portfolio.opening_value == first.portfolio.closing_value


def test_filters_and_owner_rejection():
    left = {"a": [stock(100, 1)], "b": [stock(50, 1, "XYZ:US")]}
    right = {"a": [stock(110, 1)], "b": [stock(55, 1, "XYZ:US")]}
    r = result(left, right, request={**DEFAULT, "account_ref": "a", "dimension": "instrument"})
    assert r.selected_account.account_ref == "a" and r.portfolio.net_investment_gain.value == 15
    assert [item.instrument_ref for item in r.instruments] == ["ABC:US"]
    with pytest.raises(ValueError, match="PERFORMANCE_INSTRUMENT_NOT_FOUND"):
        result(left, right, request={**DEFAULT, "account_ref": "a", "instrument_ref": "XYZ:US"})
    with pytest.raises(ValueError, match="PERFORMANCE_ACCOUNT_NOT_FOUND"):
        result(left, right, request={**DEFAULT, "account_ref": "some-other-portfolio"})


@pytest.mark.parametrize("kind,start,end", [
    ("week", date(2026, 12, 7), date(2026, 12, 14)),
    ("month", date(2026, 12, 1), date(2027, 1, 1)),
    ("quarter", date(2026, 10, 1), date(2027, 1, 1)),
    ("year", date(2026, 1, 1), date(2027, 1, 1)),
    ("ytd", date(2026, 1, 1), date(2026, 12, 8)),
])
def test_calendar_presets(kind, start, end):
    req = PerformanceRequest(period={"preset": {"kind": kind, "selection": "current"}})
    interval, progressing = service.resolve_period(req, date(2026, 12, 8))
    assert (interval.start, interval.end, progressing) == (start, end, True)


def test_reader_requires_and_consumes_one_read_only_view(tmp_path, monkeypatch):
    path = tmp_path / "states.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE portfolio_daily_asset_states (portfolio_id, business_date)")
        db.executemany("INSERT INTO portfolio_daily_asset_states VALUES (?, ?)",
                       [(1, "2026-12-08"), (1, "2026-12-09"), (2, "2026-12-10")])
    original = path.read_bytes()
    engine = create_engine(f"sqlite:///file:{path}?mode=ro&uri=true")
    seen = []

    def loader(session, portfolio_id, start, end):
        seen.append((session.get_bind(), portfolio_id, start, end))
        assert session.connection().exec_driver_sql("PRAGMA query_only").scalar() == 1
        return inputs({"a": [cash(100)]}, {"a": [cash(113)]}, start=start, end=end)

    def latest(session, portfolio_id, start, end):
        row = session.connection().exec_driver_sql(
            "SELECT max(business_date) FROM portfolio_daily_asset_states WHERE portfolio_id=? AND business_date>? AND business_date<=?",
            (portfolio_id, start.isoformat(), end.isoformat()),
        ).scalar()
        return date.fromisoformat(row) if row else None

    provider = SimpleNamespace(read_period_inputs=loader, latest_business_date=latest)
    monkeypatch.setattr(service, "_period_source", lambda: provider)
    with engine.connect() as conn, Session(bind=conn, join_transaction_mode="rollback_only") as session:
        with pytest.raises(ValueError, match="PERFORMANCE_READ_SNAPSHOT_REQUIRED"):
            service.query_performance(session, 1, DEFAULT, at=READ)
        conn.exec_driver_sql("PRAGMA query_only=ON")
        conn.exec_driver_sql("BEGIN")
        complete = service.query_performance(session, 1, DEFAULT, at=READ)
        assert complete.effective_period.end == END
        request = {"period": {"preset": {"kind": "month", "selection": "current"}}}
        current = service.query_performance(session, 1, request, at=READ)
        assert current.effective_period.end == date(2026, 12, 9)
        assert seen == [(conn, 1, START, END), (conn, 1, START, date(2026, 12, 9))]
        assert current.portfolio.net_investment_gain.value == 13
    assert original == path.read_bytes()


def test_input_contract_rejects_float_duplicate_and_unknown_account():
    raw = inputs({"a": [cash(10)]}, {"a": [cash(15)]})
    raw["opening_boundary"]["payload"]["sources"][0]["accounts"][0]["components"][0]["cny_value"] = 10.1
    with pytest.raises(ValidationError):
        calculate(raw)
    e = event("bad", "EXTERNAL_CASH", 15, account="b")
    with pytest.raises(ValidationError, match="PERFORMANCE_EVENT_OWNERSHIP_INVALID"):
        result({"a": [cash(10)]}, {"a": [cash(15)]}, [e])
    with pytest.raises(ValidationError):
        PerformanceRequest.model_validate({**DEFAULT, "portfolio_id": 2})


def test_source_fee_taxes_attributed_once_and_keep_unknown_fee_visible():
    before = {"a": [cash(100)]}
    after = {"a": [cash(117)]}
    events = [
        event("buy", "EXECUTION", -75, instrument_ref="ABC:US", quantity_delta="1"),
        event("sell", "EXECUTION", 95, instrument_ref="ABC:US", quantity_delta="-1", day=date(2026, 12, 2),
              source_type="IBKR", commission="2", commission_currency="CNY", taxes="1", currency="CNY"),
        event("fee-duplicate", "FEE", -2, instrument_ref="ABC:US", included_in_event_ref="sell"),
    ]
    assert result(before, after, events).instruments[0].contribution.value == 17
    events[1]["taxes"] = None
    r = result(before, after, events)
    assert r.instruments[0].contribution.status == "PARTIAL"
    assert r.portfolio.net_investment_gain.value == 17


def test_unsupported_quantity_change_does_not_create_instrument_pnl():
    r = result({"a": [stock(100, 1)]}, {"a": [stock(200, 2)]})
    assert r.instruments[0].contribution.reasons == ("INSTRUMENT_QUANTITY_UNRECONCILED",)
    assert r.unallocated.value == 100


def test_available_endpoint_and_subset_survive_missing_sources():
    before, after = {"a": [cash(100)]}, {"a": [cash(110)]}
    r = result(None, after)
    assert r.portfolio.closing_value.value == 110
    r = result(before, after, unknown=("GUOJIN",))
    assert r.portfolio.net_investment_gain.value is None
    assert r.subset.performance.net_investment_gain.value == 10


@pytest.mark.parametrize("bad", [1234567890, "2026-12-01T00:00:00Z", "2026-2-1"])
def test_dates_are_strict_calendar_strings(bad):
    with pytest.raises(ValidationError):
        PerformanceRequest.model_validate({"period": {"dates": {"start_date": bad, "end_date_inclusive": "2026-12-10"}}})


def six_source_qualification(*, estimated=False):
    refs = ("a", "b", "c", "d", "bank1", "bank2")
    evidence = inputs({ref: [cash(100)] for ref in refs}, {ref: [cash(110)] for ref in refs},
                      [event("principal", "EXTERNAL_CASH", 50, day=date(2026, 12, 6))],
                      attribution={"a": "PARTIAL"})
    for source in evidence["sources"]:
        source.update(coverage="PARTIAL", identity_coverage="COMPLETE")
    qualifications = []
    for side, value in (("opening_boundary", "100"), ("closing_boundary", "110")):
        boundary = evidence[side]
        boundary["status"] = "PARTIAL"
        proof = dict(business_date=boundary["payload"]["business_date"], revision=boundary["revision"],
                     evidence_sha256=boundary["evidence_sha256"], sources=[])
        for group in boundary["payload"]["sources"]:
            group["coverage"] = "PARTIAL"
            account, = group["accounts"]
            account.update(coverage="PARTIAL", quality="UNKNOWN")
            ref = account["account_ref"]
            row = dict(account_ref=ref, net_value_cny=value, quality="FACT",
                       evidence_refs=[f"net-liquidation:{side}:{ref}"])
            if estimated and side == "opening_boundary" and ref == "a":
                row.update(quality="ESTIMATE", reasons=["PROVEN_CARRY_FORWARD"])
            proof["sources"].append(dict(source=group["source"], identity_coverage="COMPLETE", accounts=[row]))
        qualifications.append(proof)
    evidence["boundary_qualifications"] = qualifications
    return evidence


@pytest.mark.parametrize(("estimated", "status"), [(False, "KNOWN"), (True, "ESTIMATED")])
def test_six_sources_calculable_with_bound_valuation_and_partial_attribution(estimated, status):
    report = calculate(six_source_qualification(estimated=estimated))
    assert report.portfolio.opening_value.value == 600
    assert report.portfolio.closing_value.value == 660
    assert report.portfolio.net_external_flow.value == 50
    assert report.portfolio.net_investment_gain.value == 10
    assert report.portfolio.net_investment_gain.status == status
    assert report.portfolio.modified_dietz.value == Decimal("0.016")
    assert report.portfolio.modified_dietz.status == status
    assert report.opening_boundary.status == "PARTIAL"
    assert len(report.evidence_refs) == 12
    assert report.sources[0].principal_coverage == "COMPLETE"
    assert report.sources[0].attribution_coverage == "PARTIAL"


@pytest.mark.parametrize("missing", ["scope", "endpoint_scope", "principal", "valuation"])
def test_missing_critical_qualification_keeps_portfolio_unknown(missing):
    evidence = six_source_qualification(estimated=True)
    group = evidence["sources"][1]
    endpoint = evidence["boundary_qualifications"][1]["sources"][1]
    if missing == "scope":
        group["identity_coverage"] = "UNKNOWN"
    elif missing == "endpoint_scope":
        endpoint["identity_coverage"] = "UNKNOWN"
    elif missing == "principal":
        group["accounts"][0]["principal_coverage"] = "UNKNOWN"
    else:
        endpoint["accounts"][0].update(quality="UNKNOWN", net_value_cny=None)
    report = calculate(evidence)
    assert report.portfolio.net_investment_gain.status == "UNKNOWN"
    assert report.portfolio.modified_dietz.value is None
    assert report.subset.performance.net_investment_gain.status == "PARTIAL"
    assert "QUALIFIED_SUBSET_ESTIMATED" in report.subset.performance.net_investment_gain.reasons
    if missing in {"principal", "valuation"}:
        assert "b" not in report.subset.account_refs


@pytest.mark.parametrize("mutation", ["hash", "revision", "account", "no_evidence"])
def test_valuation_proof_cannot_be_rebound_or_emit_unsupported_money(mutation):
    evidence = six_source_qualification()
    proof = evidence["boundary_qualifications"][0]
    account = proof["sources"][0]["accounts"][0]
    if mutation == "hash":
        proof["evidence_sha256"] = "f" * 64
    elif mutation == "revision":
        proof["revision"] += 1
    elif mutation == "account":
        account["account_ref"] = "b"
    else:
        account["evidence_refs"] = []
    with pytest.raises(ValidationError):
        PeriodInputsV1.model_validate(evidence)


def test_unverified_fee_link_degrades_attribution_without_erasing_proven_gain():
    report = result({"a": [stock(100, 1)]}, {"a": [stock(110, 1)]}, [
        event("unlinked-fee", "FEE", -2, instrument_ref="ABC:US", included_in_event_ref="not-observed")
    ])
    assert report.portfolio.net_investment_gain.value == 10
    assert report.instruments[0].contribution.value is None
    assert report.unallocated.status == "PARTIAL"
    assert report.issues == ("PERFORMANCE_EVENT_INCLUSION_UNVERIFIED",)


def test_scope_change_embedded_in_transfer_counts_principal_once():
    report = result({"a": [cash(100)]}, {"a": [cash(155)]}, [
        event("transfer", "CASH_TRANSFER", 50, direction="IN", transfer_scope="EXTERNAL"),
        event("scope", "SCOPE_CHANGE", 50, direction="IN", included_in_event_ref="transfer"),
    ])
    assert report.portfolio.net_external_flow.value == 50
    assert report.portfolio.net_investment_gain.value == 5
    assert report.sources[0].accounts[0].performance.net_external_flow.value == 50
    assert report.issues == ()


def test_verified_internal_same_currency_transfer_cancels_despite_different_daily_fx():
    flows = [
        transfer("out", "CASH_TRANSFER", -70, "a", currency="USD", native_amount="-10",
                 matched_transfer_leg_ref="in"),
        transfer("in", "CASH_TRANSFER", 72, "b", currency="USD", native_amount="10",
                 matched_transfer_leg_ref="out", day=date(2026, 12, 4)),
    ]
    report = result({"a": [cash(100)], "b": [cash(80)]}, {"a": [cash(30)], "b": [cash(152)]}, flows)
    assert report.portfolio.net_external_flow.value == 0
    assert report.portfolio.net_investment_gain.value == 2
    assert report.sources[0].accounts[0].performance.net_external_flow.value == -70
    assert report.sources[1].accounts[0].performance.net_external_flow.value == 72

    flows[1].pop("matched_transfer_leg_ref")
    unpaired = result({"a": [cash(100)], "b": [cash(80)]}, {"a": [cash(30)], "b": [cash(152)]}, flows)
    assert unpaired.portfolio.net_investment_gain.status == "UNKNOWN"



def test_native_report_observation_clocks_preserve_partial_boundary_and_other_sources():
    clocks = {"fund": None, "stock": "2026-11-30T12:00:00+00:00"}
    evidence = inputs(
        {"a": [cash(100)], "c": [cash(None, quality="UNKNOWN", cny_value=None, observed_at=clocks)]},
        {"a": [cash(110)], "c": [cash(None, quality="UNKNOWN", cny_value=None, observed_at=clocks)]},
    )
    parsed = PeriodInputsV1.model_validate(evidence)
    boundary = parsed.opening_boundary
    guojin = next(source for source in boundary.payload.sources if source.source == "GUOJIN")
    assert guojin.accounts[0].components[0].observed_at == clocks

    report = calculate(evidence)
    assert report.opening_boundary.evidence_sha256 == boundary.evidence_sha256
    assert report.portfolio.net_investment_gain.status == "UNKNOWN"
    assert report.sources[2].accounts[0].performance.opening_value.status == "UNKNOWN"
    assert report.subset.performance.net_investment_gain.value == Decimal("10")


@pytest.mark.parametrize("direction,amount,expected", [
    ("BUY", None, 2), ("SELL", None, -2), ("BUY", "15", None),
    ("UNKNOWN", "-15", None), (None, "-15", 2), (None, None, None),
])
def test_trade_units_without_report_currency(direction, amount, expected):
    trade = service.PeriodInputsV1.model_validate(inputs(
        {"a": [cash(12)]}, None, [event("buy", "EXECUTION", None, quantity="2",
                                      direction=direction, native_amount=amount, instrument_ref="ABC:US")]
    )).events[0]
    assert service._quantity_delta(trade) == expected
    assert service._event_value(trade).value is None


def test_base_asset_commission_deducted_once():
    key = "ABC:CRYPTO"
    trade = event("buy", "EXECUTION", -100, quantity="10", direction="BUY",
                  instrument_ref=key, commission="1", commission_currency="ABC", commission_cny="10")
    before, after = {"a": [cash(100)]}, {"a": [stock(90, 9, key)]}
    for explicit in [None, "9"]:
        trade["quantity_delta"] = explicit
        r = result(before, after, [trade])
        assert r.instruments[0].contribution.value == r.portfolio.net_investment_gain.value == -10
        assert r.unallocated.value == 0
    trade["cny_amount"] = None
    row = result(before, None, [trade]).instruments[0]
    assert row.holding_status == "UNKNOWN" and row.contribution.value is None


def scoped_input(**changes):
    data = inputs({"a": [stock(10, 1), stock(20, 1, "DEF:US", "FIXED_INCOME")]},
                  {"a": [stock(16, 1), stock(24, 1, "DEF:US", "FIXED_INCOME")]},
                  attribution={"a": "PARTIAL"})
    proof = dict(account_ref="a", instrument_ref="DEF:US", coverage="COMPLETE",
                 source_ref="report-1", source_sha256="a" * 64, start_at="2026-12-01T00:00:00+08:00",
                 end_at="2026-12-11T00:00:00+08:00", complete_kinds=sorted(service._POSITION_KINDS))
    data["sources"][0]["intervals"] = [{**proof, **changes}]
    return data


def test_local_coverage_preserves_residual_and_sibling_gap():
    report = calculate(scoped_input())
    first, second = report.instruments
    assert first.contribution.value is None and second.contribution.value == 4
    assert next(c for c in report.categories if c.category == "FIXED_INCOME").contribution.value == 4
    assert report.portfolio.net_investment_gain.value == 10 and report.unallocated.value == 6
    assert report.sources[0].attribution_coverage == "PARTIAL"
    assert "report-1" in report.evidence_refs


@pytest.mark.parametrize("changes", [
    {"account_ref": "b"}, {"instrument_ref": None}, {"source_sha256": "invalid"},
    {"coverage": "PARTIAL"}, {"end_at": "2026-12-10T15:59:59Z"},
    {"start_at": "2026-12-01T00:00:01+08:00"}, {"complete_kinds": ["EXECUTION"]},
])
def test_scoped_proof_cannot_be_reused(changes):
    assert all(i.contribution.value is None for i in calculate(scoped_input(**changes)).instruments)


def test_local_evidence_must_not_override_conflicts():
    data = scoped_input(no_activity_kinds=["DIVIDEND"])
    data["events"] = [event("dist", "DIVIDEND", 1, instrument_ref="DEF:US")]
    assert calculate(data).instruments[1].contribution.value is None
    data["events"] = [event("trade", "EXECUTION", -1, quantity="1", instrument_ref="DEF:US")]
    assert calculate(data).instruments[1].contribution.value is None


def test_local_coverage_is_specific_to_owner_and_position():
    data = scoped_input()
    peer = inputs({"b": [stock(12, 1, "DEF:US")]}, {"b": [stock(13, 1, "DEF:US")]},
                  attribution={"b": "PARTIAL"})
    for side in ["opening_boundary", "closing_boundary"]:
        data[side]["payload"]["sources"][1] = peer[side]["payload"]["sources"][1]
    data["sources"][1] = peer["sources"][1]
    r = calculate(data)
    assert r.instruments[1].contribution.status == "PARTIAL"
    assert r.instruments[1].contribution.value == 4
    assert r.unallocated.value == 7
    data["events"] = [event("unidentified", "EXECUTION", -15, quantity="1")]
    assert calculate(data).instruments[1].contribution.value is None


def test_no_false_close_when_local_proof_lacks_final_inventory():
    data = scoped_input()
    data["closing_boundary"] = None
    data["events"] = [event("sale", "EXECUTION", None, direction="SELL", quantity="1", instrument_ref="DEF:US")]
    row = calculate(data).instruments[1]
    assert row.holding_status == "UNKNOWN" and row.contribution.value is None


def test_broker_reference_opt_in_preserves_formal_result_and_digest():
    opened, closed = {"a": [cash(100)]}, {"a": [cash(130)]}
    default = result(opened, closed).model_dump(mode="json")
    opted_in = result(opened, closed, request={**DEFAULT, "include_broker_reference": True}).model_dump(mode="json")
    assert default == opted_in
    assert "broker_reference" not in default


@pytest.mark.parametrize("gap", [None, "portfolio", "account", "late", "missing_fx", "wrong_quantity",
                                 "wrong_currency", "duplicate", "failed", "wrong_symbol", "wrong_source"])
def test_pinned_observation_readonly_display_never_becomes_gain(monkeypatch, gap):
    data = inputs({"a": [stock(0, 1)]}, {"a": [stock(0, 1)]},
                  [event("deposit", "EXTERNAL_CASH", 6), event("fee", "FEE", None)])
    data["sources"][0]["accounts"][0]["principal_coverage"] = "PARTIAL"
    engine = create_engine("sqlite://")
    with Session(engine) as s:
        sql = s.connection().exec_driver_sql
        sql("CREATE TEMP TABLE position_snapshot_runs(id,portfolio_id,broker,account_id,status,finished_at,position_count)")
        sql("CREATE TEMP TABLE position_snapshots(run_id,broker,account_id,symbol,currency,quantity,current_price,"
            "snapshot_time,vehicle_type)")
        for i, side in enumerate(("opening_boundary", "closing_boundary"), 1):
            day = "2026-11-30" if i == 1 else "2026-12-10"
            clock = day + " 14:00:00"
            ref = f"position-sync-run:{i}"
            account = data[side]["payload"]["sources"][0]["accounts"][0]
            account.update(quality="UNKNOWN", coverage="PARTIAL", account_synced_at=clock, source_ref=ref)
            row = account["components"][0]
            row.update(quantity=None, cny_value=None, quality="UNKNOWN", source_ref=ref, currency="USD",
                       fx_quote_to_cny={"rate": "7", "rate_date": day})
            if i == 2 and gap == "missing_fx":
                row["fx_quote_to_cny"] = None
            if i == 2 and gap == "wrong_quantity":
                row["quantity"] = "2"
            sql("INSERT INTO position_snapshot_runs VALUES (?,?,?,?,?,?,?)",
                (i, 2 if i == 2 and gap == "portfolio" else 1,
                 "tiger" if i == 2 and gap == "wrong_source" else "snowball", "owner",
                 "failed" if i == 2 and gap == "failed" else "success", clock, 1))
            for _ in range(2 if i == 2 and gap == "duplicate" else 1):
                sql("INSERT INTO position_snapshots VALUES (?,?,?,?,?,?,?,?,?)",
                    (i, "snowball", "other" if i == 2 and gap == "account" else "owner",
                     "DEF:US" if i == 2 and gap == "wrong_symbol" else "ABC:US",
                     "EUR" if i == 2 and gap == "wrong_currency" else "USD", 1, 10 + i,
                     day + " 18:00:00" if i == 2 and gap == "late" else clock, "COMMON_STOCK"))
        monkeypatch.setattr(service._period_source(), "read_period_inputs", lambda *args: data)
        sql("PRAGMA query_only=ON")
        before = s.connection().connection.driver_connection.total_changes
        out = service.query_performance(s, 1, DEFAULT, at=READ)
        assert s.connection().connection.driver_connection.total_changes == before
        assert out.instruments[0].opening_value.value == 77
        assert out.instruments[0].opening_value.status == "ESTIMATED"
        assert out.instruments[0].closing_value.value == (None if gap else 84)
        assert out.instruments[0].contribution.value is None and out.subset is None
        assert out.categories[1].contribution.value is None
        for perf in (out.portfolio, out.sources[0].accounts[0].performance):
            assert perf.net_investment_gain.value is None and perf.modified_dietz.value is None
            assert perf.net_external_flow.status == "PARTIAL" and perf.net_external_flow.value == 6
            assert perf.net_value_change.value == (None if gap else 7)
            assert perf.net_value_change.status == ("UNKNOWN" if gap else "PARTIAL")
        assert calculate(data).portfolio.net_value_change.value is None


def test_observation_cursor_is_bound_to_prices_and_preserves_qualified_gain():
    data = inputs({"a": [stock(10, 1), stock(20, 1, "XYZ:US")]},
                  {"a": [stock(15, 1), stock(20, 1, "XYZ:US")]})
    period = Period(start=START, end=END)
    args = PeriodInputsV1.model_validate(data), PerformanceRequest.model_validate({**DEFAULT, "limit": 1})
    samples = {("opening_boundary", "a", "ABC:US"): (Decimal("999"), "source", "time", "1", "999")}
    first = service.calculate_period_performance(*args, period, period, _samples=samples)
    assert first.instruments[0].opening_value.value == 10
    assert first.portfolio == calculate(data).portfolio
    request = args[1].model_copy(update={"cursor": first.next_cursor})
    page = service.calculate_period_performance(args[0], request, period, period, _samples=samples)
    assert page.evidence_digest == first.evidence_digest and page.next_cursor is None
    with pytest.raises(ValueError, match="PERFORMANCE_RESULT_CHANGED"):
        service.calculate_period_performance(args[0], request, period, period, _samples={})
