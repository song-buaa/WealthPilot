from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta

import pytest

from backend.services.s3_v11 import model, research


@pytest.fixture(scope="module")
def evaluation():
    return model.evaluate()


def all_paths(evaluation):
    return (
        [path for cases in evaluation["triples"].values() for path in cases.values()]
        + [path for cases in evaluation["common"].values() for path in cases.values()]
        + evaluation["alternatives"]
    )


def test_signed_paths_and_independent_terminal_channel(evaluation):
    triples, common = evaluation["triples"], evaluation["common"]
    assert len(all_paths(evaluation)) == 98
    assert [
        sum(
            path[channel]["annual"] is not None
            for cases in group.values()
            for path in cases.values()
        )
        for group in (triples, common)
        for channel in ("M", "E")
    ] == [20, 17, 56, 47]
    assert len(evaluation["pairs"]) == 20
    assert sum(row["status"] == "INCOMPLETE" for row in evaluation["pairs"]) == 14
    for symbol in model.SYMS:
        assert triples[symbol]["base"] == common["BASE"][symbol]
        base_e = common["BASE"][symbol]["E"]
        compressed_e = common["MULTIPLE_COMPRESSION"][symbol]["E"]
        assert base_e["status"] == compressed_e["status"]
        for key in ("terminal", "wealth", "annual", "pv"):
            assert compressed_e[key] == pytest.approx(base_e[key], abs=1e-9)
    assert triples["TSLA"]["base"]["E"]["annual"] is None
    assert triples["META"]["base"]["M"]["terminal"] is None
    assert triples["NVDA"]["base"]["quality"] == "WARNING_PENDING_10Q"
    assert (
        triples["NVDA"]["base"]["terminal_warning"] == "TERMINAL_ASSUMPTION_DEPENDENCE"
    )
    assert all(row["a"] != "ANT" and row["b"] != "ANT" for row in evaluation["pairs"])
    assert all(
        path["formal_rank"] is None and path["investment_action"] == "NOT_AUTHORIZED"
        for path in all_paths(evaluation)
    )


def test_terminal_grid_and_meta_alternatives(evaluation):
    terminal = evaluation["terminal_diagnostics"]
    assert [len(terminal[name]) for name in ("grid", "sensitivity", "reverse")] == [
        108,
        32,
        4,
    ]
    assert all(
        row["reproduced_multiple"] == pytest.approx(row["old_multiple"])
        for row in terminal["reverse"]
    )
    assert (
        next(row for row in terminal["reverse"] if row["symbol"] == "META")["stress"]
        == "HIGHER_MARKET_CAP"
    )
    assert {p["alternative"] for p in evaluation["alternatives"]} == {
        "HIGHER_MARKET_CAP",
        "ELASTIC_RESPONSE",
    }


def test_cash_debt_shares_and_failed_financing(evaluation):
    fixed = evaluation["common"]["BASE"]["GOOG"]["rows"][0]["closing_debts"]
    shocked = {
        d["id"]: d
        for d in evaluation["common"]["RATE_CREDIT"]["GOOG"]["rows"][0]["closing_debts"]
    }
    for item in fixed:
        if (
            item["kind"] == "fixed"
            and item["purpose"] == "opening"
            and item["id"] in shocked
        ):
            assert item["rate"] == shocked[item["id"]]["rate"]
    for path in all_paths(evaluation):
        if path["failure"]:
            assert len(path["rows"]) == path["failure"]["year"] - 1
            for channel in ("M", "E"):
                assert all(
                    path[channel][key] is None
                    for key in ("annual", "wealth", "terminal", "pv")
                )
        for row in path["rows"]:
            if "facility_draw" not in row:
                continue
            assert row["closing_cash"] + 1e-8 >= row["reserve"]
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
            assert row["closing_cash"] == pytest.approx(cash, abs=1e-8)
            debt = (
                row["opening_debt"]
                - row["principal_due"]
                + row["named_debt"]
                + row["lease_add"]
                + row["facility_draw"]
                - row["prepay"]
            )
            assert row["closing_debt"] == pytest.approx(debt, abs=1e-8)
            if row["facility_draw"] + row["named_debt"] + row["named_equity"] > 1e-8:
                assert row["buyback"] <= 1e-8
            unbought = (
                row["opening_shares"]
                + row["award_gross"]
                - row["award_withheld"]
                + row["named_equity_shares"]
            )
            assert 0 < row["closing_shares"] <= unbought + 1e-8


def test_round_two_transmission_and_concurrency(evaluation):
    common = evaluation["common"]
    original = common["MULTIPLE_COMPRESSION"]
    credit = common["RATE_CREDIT"]
    recovery = common["RATE_RECOVERY"]
    a, b = [d["ANT"]["adapter_details"] for d in (original, credit)]
    assert b["claim_discount_rate"] - a["claim_discount_rate"] == pytest.approx(0.015)
    assert a["undiscounted_tail_claim"] == b["undiscounted_tail_claim"]
    assert a["tail_reserve"] > b["tail_reserve"]
    assert credit["NVDA"]["M"] == original["NVDA"]["M"]
    assert credit["NVDA"]["E"]["annual"] < original["NVDA"]["E"]["annual"]
    costs = [
        d["TSLA"]["adapter_details"]["cumulative_funding_cost"]
        for d in (original, recovery, credit)
    ]
    assert costs[0] < costs[1] < costs[2]
    keys = [(s, case) for case in reversed(model.SCS) for s in reversed(model.SYMS)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        reversed_paths = pool.map(lambda key: model.route(key[0], "base", key[1]), keys)
        assert all(
            path == common[case][s] for (s, case), path in zip(keys, reversed_paths)
        )


def test_fixed_endpoint_and_cash_boundary(evaluation):
    nvda = evaluation["triples"]["NVDA"]["base"]
    marks = {"NVDA": {"price": model.PRICE["NVDA"]}}
    at_origin = research.settle_at(nvda, marks, research.ORIGIN)
    assert at_origin["M"]["annual"] == pytest.approx(nvda["M"]["annual"], abs=1e-12)
    year_one = research.ORIGIN.replace(year=2027)
    at_anniversary = research.settle_at(nvda, marks, year_one)
    assert len(at_origin["E"]["included_cash_distributions"]) == 5
    assert len(at_anniversary["E"]["included_cash_distributions"]) == 4
    assert at_anniversary["E"]["terminal"] == at_origin["E"]["terminal"]
    changed = research.settle_at(nvda, {"NVDA": {"price": 135.441}}, research.ORIGIN)
    assert changed["E"]["annual"] > at_origin["E"]["annual"]
    assert changed["E"]["pv"] == at_origin["E"]["pv"]
    assert research.calendar_coordinate(year_one + timedelta(days=183)) == 1.5
    with pytest.raises(ValueError, match="OUTSIDE_SIGNED_HORIZON"):
        research.calendar_coordinate(research.END + timedelta(seconds=1))


def test_qualification_does_not_roll_frozen_quotes_forward():
    cutoff = research.ORIGIN + timedelta(minutes=32)
    receipt = dict(
        artifact_id=research.PRICE_RECEIPT_ID,
        decision_at=cutoff.isoformat(),
        observations={
            symbol: dict(
                price=price,
                currency="USD",
                price_date=research.SIGNED_PRICE_DATE,
                price_basis="RAW_AS_TRADED_NOT_ADJUSTED",
                decision_at=cutoff.isoformat(),
                fetched_at=research.ORIGIN.isoformat(),
                scope="FUNDAMENTAL_VALUATION_ONLY",
            )
            for symbol, price in model.PRICE.items()
        },
    )
    assert research.checked_marks(receipt) == cutoff
    for symbol, field, value, expected in [
        ("ANT", "scope", "TECHNICAL", "ANT_PRICE_SCOPE_REQUIRED"),
        ("GOOG", "price", 299, "CHANGED_PRICE_REQUIRES_ECONOMIC_SCOPE_REVIEW"),
        (
            "META",
            "fetched_at",
            (cutoff + timedelta(seconds=1)).isoformat(),
            "PRICE_RECEIPT_QUALIFICATION_INVALID",
        ),
        ("AAPL", "price_date", "2026-11-30", "PRICE_RECEIPT_QUALIFICATION_INVALID"),
    ]:
        wrong = deepcopy(receipt)
        wrong["observations"][symbol][field] = value
        with pytest.raises(ValueError, match=expected):
            research.checked_marks(wrong)
