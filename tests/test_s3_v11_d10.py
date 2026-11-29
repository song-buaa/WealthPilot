from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from itertools import product
import json
from pathlib import Path

import pytest

from backend.services.s3_v11 import model
from backend.services.s3_v11_joint import grid, price_scope as price


@pytest.fixture(scope="module")
def evaluated():
    return grid.evaluate()


def test_complete_grid_matches_independent_reference(evaluated):
    rows = [r for group in evaluated["groups"] for r in group["rows"]]
    assert len(rows) == evaluated["path_count"] == 810
    assert all(
        evaluated[k] == 0
        for k in ("provider_calls", "valuation_llm_calls", "full_l1_calls")
    )
    expected = json.loads(
        (
            Path(__file__).parent / "fixtures/s3_v11/d10_reference_settlements.json"
        ).read_text()
    )
    assert (
        len({x[0] for x in expected}) == len({r["combination_id"] for r in rows}) == 810
    )
    for row, (identifier, *values, status) in zip(rows, expected, strict=True):
        path = row["path"]
        assert row["combination_id"] == identifier and path["ledger_status"] == status
        assert (
            path["formal_rank"] is None
            and path["investment_action"] == "NOT_AUTHORIZED"
        )
        for value, expected_metric in zip(
            [path[c][k] for c in ("M", "E") for k in ("annual", "pv")],
            values,
            strict=True,
        ):
            if expected_metric is None:
                assert value is None, identifier
            else:
                assert value == pytest.approx(
                    expected_metric, abs=1e-9, rel=0
                ), identifier
    for group in evaluated["groups"]:
        assert len(group["rows"]) == 81
        assert group["rows"][40]["path"] == model.route(
            group["symbol"], alternative=group["alternative"]
        )
        for channel in ("M", "E"):
            valid = [
                r["path"][channel]["annual"]
                for r in group["rows"]
                if r["path"][channel]["annual"] is not None
            ]
            actual = group["channels"][channel]
            assert actual["valid"] == len(valid)
            assert actual["hurdle_pass"] == sum(v >= 0.10 for v in valid)
    assert sum(group["alternative"] is not None for group in evaluated["groups"]) == 2


def test_all_paths_conserve_financing_and_terminate(evaluated):
    def reference_buyback_price(symbol, year):
        if symbol == "AAPL":
            terminal = model.tail.r3.F[symbol]["base"]["terminal"]
        elif symbol in ("NVDA", "MSFT"):
            terminal = model.tail.r3.old(symbol, "base")["terminal"]
        else:
            terminal = model.cloud.r2.old(symbol, "base")["terminal"]
        origin_price = model.PRICE[symbol]
        return origin_price * (terminal / origin_price) ** (year / 5)

    for group in evaluated["groups"]:
        symbol = group["symbol"]
        for cell in group["rows"]:
            path = cell["path"]
            if path["failure"]:
                assert len(path["rows"]) == path["failure"]["year"] - 1
                assert all(
                    path[channel][key] is None
                    for channel in ("M", "E")
                    for key in ("terminal", "wealth", "annual", "pv")
                )
            for row in path["rows"]:
                if "facility_draw" in row:
                    cash = (
                        row["opening_cash"]
                        + row["fcff"]
                        + row["sbc_addback"]
                        - row["employee_tax_cash"]
                        + row["net_interest"]
                        - row["mandatory_other"]
                        - row["mandatory_distribution"]
                        - row["principal_due"]
                        + row["named_cash"]
                        + row["named_debt"]
                        + row["named_equity"]
                        + row["facility_draw"]
                        - row["prepay"]
                        - row["optional_distribution"]
                        - row["buyback"]
                    )
                    debt = (
                        row["opening_debt"]
                        - row["principal_due"]
                        + row["named_debt"]
                        + row["lease_add"]
                        + row["facility_draw"]
                        - row["prepay"]
                    )
                    shares = (
                        row["opening_shares"]
                        + row["award_gross"]
                        - row["award_withheld"]
                        + row["named_equity_shares"]
                        - row["buyback"] / reference_buyback_price(symbol, row["year"])
                    )
                    assert row["closing_cash"] == pytest.approx(cash, abs=1e-9, rel=0)
                    assert row["closing_debt"] == pytest.approx(debt, abs=1e-9, rel=0)
                    assert row["closing_shares"] == pytest.approx(
                        shares, abs=1e-9, rel=0
                    )
                    assert row["closing_cash"] + 1e-8 >= row["reserve"]
                    if (
                        row["facility_draw"] + row["named_debt"] + row["named_equity"]
                        > 1e-8
                    ):
                        assert row["buyback"] <= 1e-8
                elif symbol == "ANT":
                    assert row["external_equity"] == 0
                    assert row["closing_cash"] == pytest.approx(
                        row["opening_cash"] + row["fcf"], abs=1e-9
                    )
                    terms = model.special.r4.F["ANT"]
                    params = terms["cases"]["base"]
                    release = (
                        float(terms["reported"]["subsidiary_public_benefit_shares_bn"])
                        * float(params["foundation_release_fraction"])
                        if row["year"] == 3
                        else 0
                    )
                    assert row["shares"] == pytest.approx(
                        (row["opening_shares"] + release)
                        * (1 + float(params["annual_new_share_drift"])),
                        abs=1e-9,
                        rel=0,
                    )
                elif symbol == "TSLA":
                    assert row["ending_cash"] == pytest.approx(
                        row["opening_cash"]
                        + row["nopat"]
                        - row["funding_cost"]
                        - row["expansion"],
                        abs=1e-6,
                        rel=0,
                    )
                elif symbol == "BRK.B":
                    assert row["buyback"] == row["project_draw"] == 0
                    assert row["shares"] == 2.128350025
            if symbol == "ANT":
                details = path["adapter_details"]
                terms = model.special.r4.F["ANT"]
                before = float(terms["cases"]["base"]["contract_cash_before_start_bn"])
                total = float(terms["reported"]["total_contract_inventory_bn"])
                assert sum(details["gross_schedule"]) + details[
                    "fixed_tail"
                ] + before == pytest.approx(total, abs=1e-8)
                assert sum(details["variable"]) + details[
                    "variable_tail"
                ] == pytest.approx(162.5, abs=1e-9)


def test_reverse_concurrent_all_paths_and_separate_terminal_axis(evaluated):
    for group in evaluated["groups"]:
        rows = group["rows"]
        coords = [tuple(r["levels"][axis] for axis in grid.AXES) for r in rows]
        symbol, alternative = group["symbol"], group["alternative"]
        with ThreadPoolExecutor(max_workers=6) as pool:
            recomputed = pool.map(
                lambda c: grid.run_one(symbol, alternative, c), reversed(coords)
            )
            assert list(recomputed) == list(reversed(rows))
        for a, b, c in product(grid.LEVELS, repeat=3):
            tested = [
                grid.run_one(symbol, alternative, (a, b, c, d))["path"]
                for d in grid.LEVELS
            ]
            assert tested[0]["rows"] == tested[1]["rows"] == tested[2]["rows"]
            if symbol == "TSLA":
                assert all(path["E"]["annual"] is None for path in tested)


SHA = "a" * 64


def quote(symbol="GOOG", amount="273"):
    return dict(
        symbol=symbol,
        share_class=price.ANCHORS[symbol][0],
        currency="USD",
        basis="RAW_AS_TRADED_NOT_ADJUSTED",
        status="OWNER_QUALIFIED_CLOSE",
        source_sha256=SHA,
        price=amount,
        decision_at="2026-11-30T23:00:00Z",
        session_close_at="2026-11-30T21:00:00Z",
        fetched_at="2026-11-30T22:00:00Z",
    )


@pytest.mark.parametrize(
    "symbol,bounds,near",
    [
        ("GOOG", ("258.818", "286.062"), ("258.819", "286.061")),
        ("META", ("597.512", "660.408"), ("597.513", "660.407")),
    ],
)
def test_price_thresholds_are_inclusive_and_never_release(symbol, bounds, near):
    for value in bounds:
        actual = price.assess(symbol, quote(symbol, value))
        assert actual["status"] == price.REVIEW
        assert not actual["reprice_allowed"]
    for value in near:
        actual = price.assess(symbol, quote(symbol, value) | {"previous_price": value})
        assert actual["status"] == price.INSUFFICIENT
        assert not actual["reprice_allowed"]


def test_price_invalid_and_event_clock_with_protected_vwap():
    sample = quote()
    assert (
        price.assess("GOOG", sample | {"share_class": "CLASS_A"})["status"]
        == price.INVALID
    )
    assert (
        price.assess("GOOG", sample | {"fetched_at": "2026-12-01T00:00:00Z"})["status"]
        == price.INVALID
    )
    event = dict(
        symbol="GOOG",
        kind="ISSUANCE_ATM_FORWARD_OR_PREFERRED_PAYMENT",
        status="OWNER_CONFIRMED",
        source_sha256=SHA,
        effective_at="2026-11-28T00:00:00Z",
        known_at="2026-11-30T22:00:00Z",
    )
    assert price.assess("GOOG", sample, events=[event])["status"] == price.REVIEW
    assert (
        price.assess(
            "GOOG", sample, events=[event | {"known_at": "2026-12-02T00:00:00Z"}]
        )["status"]
        == price.INSUFFICIENT
    )
    window = dict(
        symbol="GOOG",
        status="OWNER_QUALIFIED_CONTRACT_OBSERVATION",
        metric="CONTRACT_VWAP",
        share_class="CLASS_C",
        instrument_kind="CAPPED_CALL",
        terms_reference="CAP_C",
        terms_sha256=SHA,
        observation_sha256=SHA,
        anchor_observation_sha256=SHA,
        start_at="2026-11-30T16:00:00Z",
        end_at="2026-11-30T21:00:00Z",
        known_at="2026-11-30T21:30:00Z",
        anchor_observation_end_at="2026-11-27T18:00:00Z",
        lower="439.7537",
        upper="527.7974",
        anchor_value="439",
        observed_value="439.7537",
    )
    result = price.assess("GOOG", sample, contract_windows=[window])
    assert result["status"] == price.REVIEW
    assert "CONTRACT_BOUNDARY_CROSSED:CAP_C" in result["reasons"]
    assert (
        price.assess(
            "GOOG", sample, contract_windows=[window | {"metric": "MARKET_CLOSE"}]
        )["status"]
        == price.INSUFFICIENT
    )


def test_materiality_requires_price_clock_basis_and_exact_boundary():
    sample = quote("META", "630")
    before = dict(
        symbol="META",
        share_class="CLASS_A",
        decision_at=sample["decision_at"],
        endpoint=price.research.END.isoformat(),
        price="630",
        terminal_economic_equity="100",
        initial_holder_economic_shares="5",
        terminal_wealth_per_share="10",
        annualized_return=".09",
        valuation_qualification="SAME",
        research_hurdle_state="BELOW",
    )
    bridge = dict(
        status="OWNER_QUALIFIED_BRIDGE_COMPARISON",
        source_sha256=SHA,
        before=before,
        after=deepcopy(before),
    )
    for field, boundary in (
        ("terminal_economic_equity", "101"),
        ("terminal_economic_equity", "0"),
        ("initial_holder_economic_shares", "5.05"),
        ("terminal_wealth_per_share", "9.90"),
        ("annualized_return", ".095"),
        ("valuation_qualification", "CHANGED"),
        ("research_hurdle_state", "OTHER"),
    ):
        assert (
            price.assess(
                "META", sample, bridge=bridge | {"after": before | {field: boundary}}
            )["status"]
            == price.REVIEW
        )
    assert (
        price.assess(
            "META",
            sample,
            bridge=bridge
            | {"after": before | {"price": "629", "terminal_economic_equity": "300"}},
        )["status"]
        == price.INSUFFICIENT
    )
    # A newly non-calculable bridge can still prove a qualification change.
    unqualified = before | {
        "valuation_qualification": "NO_RETURN",
        "annualized_return": None,
    }
    assert (
        price.assess("META", sample, bridge=bridge | {"after": unqualified})["status"]
        == price.REVIEW
    )
    close = before | {"annualized_return": ".099"}
    assert (
        price.assess(
            "META",
            sample,
            bridge=bridge
            | {"before": close, "after": close | {"annualized_return": ".10"}},
        )["status"]
        == price.REVIEW
    )


def test_unqualified_frozen_receipt_is_denied(tmp_path):
    result = price.frozen("GOOG", tmp_path / "missing.json")
    assert result["status"] == price.INVALID
    assert not result["reprice_allowed"]


def test_meta_margin_shock_uses_foa_revenue_with_separate_rl_loss(evaluated):
    from decimal import Decimal as D

    # Rebuild from the signed FoA/RL anchors and base assumptions, independently
    # of cloud.run_path's consolidated-minus-RL implementation.
    foa_open = D("180.436") * 4 / 3
    rl_open = D("1.276") * 4 / 3
    base_margins = tuple(map(D, (".34", ".32", ".32", ".33", ".34")))
    rl_losses = tuple(map(D, ("15", "16", "17", "17.5", "18")))
    for group in evaluated["groups"]:
        if group["symbol"] != "META":
            continue
        for cell in group["rows"]:
            level = cell["levels"]["A"]
            growth = D("1.105") + D(".03") * level
            for index, row in enumerate(cell["path"]["inputs"]):
                foa = foa_open * growth ** (index + 1)
                rl = rl_open * growth ** (index + 1)
                ebit = foa * (base_margins[index] + D(".04") * level) - rl_losses[index]
                if group["alternative"] == "ELASTIC_RESPONSE" and index >= 2:
                    elastic = D(".98") ** (index - 1)
                    ebit = (ebit - (foa + rl) * D(".01")) * elastic
                assert row["ebit"] == pytest.approx(float(ebit), abs=1e-9, rel=0)


def test_tsla_e_report_labels_uncalibrated_scope(evaluated):
    from backend.services.s3_v11_joint.research import render

    report = render(dict(evaluated, decision_at="frozen", forecast_endpoint="fixed"))
    row = next(line for line in report.splitlines() if "| TSLA / NORMAL | E |" in line)
    assert "0/81 | 未校准（限定经济范围） | — |" in row
    assert "N/F" not in row
