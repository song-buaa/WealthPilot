"""Synthetic, isolated S6 comparisons and progress checks."""
from decimal import Decimal

import pytest
from pydantic import ValidationError

from backend.services.execution_plan.evaluation import PlanRequest, evaluate

SCOPE = dict(account="paper", symbol="TEST:US", side="SELL", currency="USD")


def run(**values):
    data = dict(**SCOPE, as_of="T+1", starting_quantity=90, target_quantity=60,
                lot=1, fee=1, price=10, fills=[], orders=[], net_sellable=5)
    return evaluate(PlanRequest(**(data | values)))


def buy(**values):
    return run(**(dict(side="BUY", budget=100, target_quantity=None, net_cash=100,
                       net_sellable=None, starting_quantity=0) | values))


def event(q, **values):
    return dict(**SCOPE, ref="synthetic", linked=True, quantity=q) | values


def order(q, **values):
    return event(q, **({"state": "ACTIVE"} | values))


def test_progress_and_immutable_deadline():
    inputs = dict(purpose="EXIT", deadline=5, settlement_deadline=7,
                  stages=[dict(session=d, cumulative_quantity=q) for d, q in [(0, 20), (2, 40), (5, 60)]],
                  fills=[event(24)] * 2, orders=[order(10)] * 2)
    r = run(**inputs, elapsed_session=2)
    assert not r["execution_authorized"]
    p = r["progress"]
    assert [p[k] for k in ("due_gap", "due_uncovered", "remaining",
                            "total_uncovered", "new_quantity_cap")] == ["16", "6", "36", "26", "5"]
    assert p["projected_if_all_filled"] == "56"
    late = run(**inputs, elapsed_session=5)["progress"]
    assert late["remaining"] == "36" and late["deadline_state"] == "INCOMPLETE_MANUAL_REVIEW"
    done = run(**(inputs | dict(fills=[event(60)], orders=[])))["progress"]
    assert done["deadline_state"] == "FILLED" and done["settlement"] == "UNVERIFIED"
    assert run(due_quantity=40, fills=[event(44)])["progress"]["remaining"] == "16"
    assert run(fills=[event(24)], orders=[order(38)])["progress"]["excess"] == "2"


@pytest.mark.parametrize("orders", [
    None, [order(1, linked=False)], [order(1, account="other")], [order(1, side="BUY")],
    [order(1, currency="HKD")], [order(1, symbol="TEST:HK")],
    [order(3), order(4)], [order(3, state="PENDING_CANCEL")], [order(3, state="DISAPPEARED")],
])
def test_unproven_orders_block_increment_not_fills(orders):
    p = run(fills=[event(31)], orders=orders)["progress"]
    assert p["remaining"] == "29"
    assert p["due_uncovered"] is p["new_quantity_cap"] is None


def test_no_implied_fills_or_free_cash():
    for fills in (None, [event(2), event(5)]):
        assert run(fills=fills)["progress"]["remaining"] is None
    for key in ("net_sellable", "lot", "as_of", "starting_quantity"):
        assert run(**{key: None})["progress"]["new_quantity_cap"] is None
    r = buy(net_cash=None, nominal=dict(cash=10, pending_sells=90, pending_buys=100))
    assert r["nominal_budget_ok"] and r["progress"]["new_quantity_cap"] is None
    assert buy(orders=[order(3, side="BUY")])["progress"]["new_quantity_cap"] is None


def test_budget_includes_fees_and_open_reserves_only_once():
    existing = order(10, side="BUY", cost_including_fees=101)
    r = buy(orders=[existing], starting_quantity=7, target_quantity=10)
    assert r["progress"]["projected_if_all_filled"] == "17"
    assert r["progress"]["due_uncovered"] == "0"
    assert r["progress"]["budget_excess"] == "1"
    assert r["comparison"][0]["immediate"]["quantity"] == "9"
    assert buy(budget=101)["comparison"][0]["immediate"]["quantity"] == "10"
    small = order(2, side="BUY", cost_including_fees=21)
    assert buy(net_cash=79, orders=[small])["progress"]["new_quantity_cap"] == "7"
    assert buy(batches=3, price=17)["progress"]["new_quantity_cap"] == "1"
    assert buy(stages=[dict(session=2)])["progress"]["new_quantity_cap"] == "0"


def test_exact_shocks_carry_budget_and_mark_at_same_endpoint():
    r = buy(price="21.05", batches=3, shocks=["0.05", "-0.05"])
    flat, up, down = r["comparison"]
    assert [s["quantity"] for s in flat["staged"]["stages"]] == ["1", "2", "1"]
    assert flat["immediate"]["remaining_budget"] == "14.80"
    assert flat["staged"]["remaining_budget"] == "12.80"
    for item, sign in ((up, -1), (down, 1)):
        assert Decimal(item["staged_minus_immediate"]) == sign * Decimal("1.0525") * 3 - 2


def test_units_ladder_zero_batches_and_nonpositive_sale():
    stages = [dict(session=i, limit_price=i + 1) for i in range(3)]
    assert run(starting_quantity=1, target_quantity=1, fee=0, stages=stages)["comparison"][0]["staged"]["quantity"] == "1"
    for opts in (dict(lot=10), dict(fee=101)):
        assert buy(**opts)["comparison"][0]["staged"]["quantity"] == "0"
    assert buy(stages=[dict(session=0, limit_price=8)])["comparison"][0]["staged"]["fees"] == "0"
    assert run(fee=999)["comparison"][0]["staged"]["quantity"] == "0"
    assert buy(price=None)["comparison"] == []


def test_weight_vs_final_and_contribution():
    assert run(target_quantity=None, final_quantity=0)["progress"]["target"] == "90"
    for add, expected in ((0, "3"), (100, "4")):
        r = buy(target_weight=".1", portfolio_value=300, contribution=add)
        assert r["progress"]["target"] == expected
        assert Decimal(r["comparison"][0]["staged"]["terminal_weight"]) > Decimal(".1")


@pytest.mark.parametrize("bad", [
    dict(purpose="EXIT"), dict(stages=[dict(session=1), dict(session=0)]),
    dict(due_quantity=61), dict(final_quantity=1), dict(fee=-1), dict(symbol="TEST"),
    dict(execution_authorized=True), dict(batches=3, deadline=1), dict(price="Infinity"),
])
def test_bad_inputs(bad):
    with pytest.raises((ValidationError, ValueError)):
        run(**bad)


def test_cumulative_reserve_and_late_stage_recalculation():
    plan = dict(stages=[dict(session=0, cumulative_budget=35), dict(session=3, cumulative_budget=100)],
                fills=[event(1, side="BUY", cost_including_fees=11)],
                orders=[order(1, side="BUY", cost_including_fees=11)], net_cash=78)
    assert buy(**plan)["progress"]["new_quantity_cap"] == "1"
    assert buy(**plan, elapsed_session=3)["progress"]["new_quantity_cap"] == "7"
    assert buy(**plan, elapsed_session=3, as_of=None)["progress"]["new_quantity_cap"] is None
    assert run(starting_quantity=None)["comparison"] == []
    with pytest.raises(ValueError):
        run(stages=[dict(session=0, cumulative_quantity=60)], due_quantity=40)


@pytest.mark.parametrize("limit,planned,cap", [(12, 8, 8), (10, 9, 9), (8, 0, 12)])
def test_buy_cap_uses_limit_even_when_fill_condition_is_unmet(limit, planned, cap):
    r = buy(stages=[dict(session=0, limit_price=limit)])
    flat = r["comparison"][0]
    assert flat["immediate"]["quantity"] == "9"
    assert int(flat["staged"]["quantity"]) == planned
    assert int(r["progress"]["new_quantity_cap"]) == cap
    assert cap * limit + 1 <= 100 < (cap + 1) * limit + 1
    assert ("BUY_LIMIT_NOT_MET_RESOURCE_CAP_ONLY" in r["limitations"]) == (limit < 10)
    assert not r["execution_authorized"]


def test_buy_limit_cumulative_budget_net_cash_and_mixed_prices():
    inputs = dict(stages=[dict(session=0, cumulative_budget=65, limit_price=12),
                          dict(session=1, cumulative_budget=90),
                          dict(session=3, cumulative_budget=100, limit_price=25)],
                  fills=[event(1, side="BUY", cost_including_fees=11)],
                  orders=[order(1, side="BUY", cost_including_fees=13)])
    # At T: (65 - 11 - 13 - 1) / 12. Net cash already excludes the freeze.
    assert buy(**inputs, net_cash=76)["progress"]["new_quantity_cap"] == "3"
    mixed = buy(**inputs, elapsed_session=1, net_cash=76)
    assert mixed["progress"]["new_quantity_cap"] == "5"
    assert "BUY_CAP_AT_HIGHEST_DUE_PRICE" in mixed["limitations"]
    assert buy(**inputs, elapsed_session=1, net_cash=34)["progress"]["new_quantity_cap"] == "2"
    assert buy(**inputs, elapsed_session=3, net_cash=76)["progress"]["new_quantity_cap"] == "3"
    assert buy(**inputs, elapsed_session=3, net_cash=76, lot=2)["progress"]["new_quantity_cap"] == "2"


@pytest.mark.parametrize("key", ["price", "as_of", "net_cash", "lot", "fee", "fills", "orders"])
def test_limit_does_not_replace_missing_evidence(key):
    r = buy(stages=[dict(session=0, limit_price=12)], **{key: None})
    assert r["status"] == "PARTIAL"
    assert r["progress"]["new_quantity_cap"] is None
