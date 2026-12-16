"""#278 synthetic arithmetic, deliberately separate from real portfolio evidence."""
from fractions import Fraction as Q

import pytest
from pydantic import ValidationError

from backend.services.execution_plan.rebalance import (
    NAMES, RebalanceRequest, _calculate, evaluate_rebalance, runtime, PolicyError,
)
from tests.test_c_concentration import AT, STAMP, active, frozen, view  # noqa: F401
from tests.test_d_portfolio_transition import (  # noqa: F401
    TransitionRequest, action, digest, dynamic_etf_oracle, oracle, project_frozen_transition, stage,
)

TARGETS = dict(zip(NAMES, [".5", ".3", ".2"]))
CASH = dict(account="fixture", as_of=STAMP, settled_net_usd=1000, fills=[], orders=[])
QUOTES = {k: dict(price=p, fee=1, lot=1) for k, p in zip(NAMES, (300, 250, 120))}


def request(values=(56000, 26000, 18000), **opts):
    return RebalanceRequest(**(dict(scope="us_equity_etf", currency="USD", values=dict(zip(NAMES, values)),
                                    budget=1000, fee_rate=".0005", funding=CASH) | opts))


def calc(*args, **kwargs):
    return _calculate(request(*args, **kwargs), TARGETS)


def test_small_gap():
    r = calc((52000, 29000, 19000), band=".03", consider_sales=True, deposit_per_period=500, period="month")
    a, e, m = (r["continuous"][k] for k in ("A", "E", "minimum"))
    assert [round(x["max_gap_pp"], 4) for x in (a, e)] == [Q("1.9802"), Q("1.4854")]
    assert [round(x, 2) for x in e["net_trades"].values()] == [0, Q("519.73"), Q("479.77")]
    assert r["exact"] == dict(required=4002, available=1000, shortfall=3002, periods=7, period="month")
    assert m["sell"] == r["to_band"]["required"] == 0


def test_large_gap_and_strict_boundary():
    r = calc(band=".03", consider_sales=True, quotes=QUOTES)
    assert round(r["to_band"]["required"], 2) == Q("5663.21")
    assert round(r["to_band"]["shortfall"], 2) == Q("4663.21")
    assert r["exact"]["required"] == 12006 and r["exact"]["periods"] is None
    for name, sale, gap in [("E","0","5.4458"), ("minimum","2471.57","3"),
                            ("G","2751.57","2.7229"), ("F","5503","0")]:
        p = r["continuous"][name]
        assert round(p["sell"], 2) == Q(sale) and round(p["max_gap_pp"], 4) == Q(gap)
        assert p["cash"] == 0 and p["fees"] == (p["buy"] + p["sell"]) / 2000
        assert p["etf_total"] + p["fees"] == 101000
        u = r["fixed_fee_units"][name]
        assert sum(u["principal"].values()) + sum(u["fees"].values()) + u["remaining"] == 1000
    assert 56000-Q("2471.57") > Q(".53")*(100000+(1000-Q("2.47157"))/Q("1.0005"))
    assert r["continuous"]["minimum"]["in_band"]
    assert not r["fixed_fee_units"]["minimum"]["in_band"]


def test_binding_lower_deficit_excludes_new_money():
    s = calc((45000, 33000, 22000), band=".03", consider_sales=True)["continuous"]["minimum"]
    assert round(s["sell"], 2) == Q("1471.04")
    assert s["buy"] == Q(".47") * s["etf_total"] - 45000


@pytest.mark.parametrize("split,shares,remaining", [(520, 3, 138), (501, 4, 18), (519, 4, 18)])
def test_independent_hard_caps(split, shares, remaining):
    r = calc((0,0,0), quotes={i: QUOTES[i] for i in ("VOO","SPMO")},
             allocation=dict(VOO=split, SPMO=1000-split))
    u = r["fixed_fee_units"]["user"]
    assert u["units"] == dict(QQQ=0, VOO=2, SPMO=shares)
    assert sum(u["fees"].values()) == 2 and u["remaining"] == remaining
    assert r["adjustable_alternative"] is None and r["fixed_fee_units"]["A"]["missing"] == ["QQQ"]


def test_soft_caps_and_limit_stress():
    soft = calc((0,0,0), quotes=QUOTES, allocation=dict(VOO=520,SPMO=480), adjustable=True)
    assert soft["adjustable_alternative"]["allocation"] == dict(QQQ=0,VOO=519,SPMO=481)
    quotes = {"VOO": dict(price=250, lot=2, limit_price=240, stress_price=235, fee=1)}
    r = calc(quotes=quotes, allocation=dict(VOO=500))
    u = r["fixed_fee_units"]["user"]
    assert u["limit_capacity"]["VOO"] == 2 and u["unmet_limits"] == ["VOO"] and u["remaining"] == 1000
    assert r["buy_stress"]["user"]["remaining"] == 529


def test_coverage_freezes_dedup_and_no_unsettled_reuse():
    fill = dict(ref="one", symbol="VOO:US", account="fixture", linked=True, quantity=1,
                side="BUY", currency="USD", cost_including_fees=201)
    order = dict(fill, state="ACTIVE", ref="open", cost_including_fees=301)
    funding = dict(CASH, settled_net_usd=450, fills=[fill,fill], orders=[order,order])
    r = calc(funding=funding)
    assert r["available"] == r["modeled_budget"] == 450 and r["commitments"]["combined"]["VOO"] == 502
    assert r["commitments"]["reserved"]["VOO"] == 301
    for change in (dict(orders=None), dict(fills=None), dict(settled_net_usd=None),
                   dict(orders=[dict(order, state="PENDING_CANCEL")]), dict(orders=[dict(order, side="SELL")]),
                   dict(fills=[fill,dict(fill,quantity=2)])):
        degraded = calc(funding=funding | change)
        assert degraded["available"] is degraded["continuous"] is degraded["exact"]["shortfall"] is None


def test_no_implicit_sales_funding_or_policy():
    assert calc((0,None,1))["status"] == "UNKNOWN"
    assert calc(funding=None)["exact"]["shortfall"] is None
    assert calc(budget=0)["continuous"]["E"]["buy"] == 0
    assert set(calc(band=".03")["continuous"]) == {"A","E"}
    assert "minimum" not in calc(deadline="month",consider_sales=True)["continuous"]
    for bad in [dict(consider_sales=True), dict(allocation=dict(VOO=701,QQQ=300)),
                dict(targets=TARGETS), dict(scope="portfolio"), dict(currency="CNY")]:
        with pytest.raises(ValidationError):
            request(**bad)


def test_policy_and_explicit_d_paths(dynamic_etf_oracle):
    source, session, _ = dynamic_etf_oracle
    session.historical_at = None
    with runtime.bind(session):
        result = evaluate_rebalance(request((0,0,0), quotes=QUOTES, allocation=dict(VOO=520,SPMO=480)), portfolio_id=7)
        assert result["targets"] == session.context["snapshot"]["allocation"]["etf_internal"]
        assert not result["execution_authorized"]
        with pytest.raises(PolicyError):
            evaluate_rebalance(request(), portfolio_id=8)
    row = source["data_quality"]["security_inputs"][0]
    row.update(currency="USD", fx_rate_to_cny="1")
    paths = {}
    for path, name in [("A","A"),("B","user")]:
        plan = result["fixed_fee_units"][name]
        paths[path] = [stage("S1", *(action("BUY_WITH_CASH", ticker, amount, fee=plan["fees"][ticker],
                              cash_ref="position:1", symbol=ticker+":US")
                              for ticker, amount in plan["principal"].items() if Q(amount)))]
    req = TransitionRequest.model_validate(dict(paths=paths,snapshot_id=source["snapshot_id"],
        snapshot_sha256=digest(source),policy_bundle_sha256="a"*64))
    d = project_frozen_transition(7, source, req, session=session, at=AT,
        freeze_evidence=True, etf_inputs=({}, {}, "ETF_OWNER_EVIDENCE_UNAVAILABLE", {}, {}))
    assert d["policy_reference"] == result["policy_reference"] and not d["execution_authorized"]
    assert all(p[1]["cash_flow_conservation_verified"] for p in d["paths"].values())


def test_unmet_sell_floor_cannot_fund_buys_and_buy_headroom_is_not_a_loss():
    quotes = QUOTES | {"QQQ": dict(QUOTES["QQQ"], sell_floor=301),
                       "VOO": dict(QUOTES["VOO"], limit_price=300)}
    r = calc(quotes=quotes, consider_sales=True, band=".03", allocation=dict(VOO=800))
    assert r["fixed_fee_units"]["minimum"] == dict(status="BLOCKED", unmet_sell_floor="QQQ",
                                                   assumes_settled_sales=False)
    u = r["fixed_fee_units"]["user"]
    assert u["units"]["VOO"] == 2 and u["buy_limit_headroom"]["VOO"] == 100
    assert u["unreserved"] == 399 and u["remaining"] == 499
    assert u["etf_total"] + u["remaining"] + sum(u["fees"].values()) == 101000
