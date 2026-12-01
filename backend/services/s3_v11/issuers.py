"""Signed BRK.B, NVDA, ANT and TSLA specialized adapter formulas."""

import copy
import json
import math
from dataclasses import replace
from .ledger import State, WC, Debt, Plan, run
from .inputs import BOOK
from . import berkshire as r1, operating_inputs as r3

from types import SimpleNamespace

r4 = SimpleNamespace(F=json.loads((BOOK / "special.json").read_text()))
N = ("cautious", "base", "optimistic")


def settle(term, price, div=0):
    if term is None or term <= 0:
        return dict(
            terminal=None, annual=None, pv=None, status="NONPOSITIVE_OR_UNAVAILABLE"
        )
    return dict(
        terminal=term,
        annual=((term + 5 * div) / price) ** 0.2 - 1,
        pv=term / 1.1**5 + sum(div / 1.1**i for i in range(1, 6)),
        status="CONDITIONAL_DIAGNOSTIC",
    )


def brk(
    n,
    *,
    coupon=None,
    reg_new=None,
    buyback=0,
    buyprice=500,
    project_fraction=0,
    opening_share_mode="sep",
    growth_shifts=(0, 0, 0, 0),
    multiple_scale=1.0,
    market_scale=1.0,
    rate_shift=0.0,
    yearly_growth=None
):
    # Separate price return for equity securities and cash dividend; fixed-income coupon not certified.
    assert 0 <= project_fraction <= 1 and buyback >= 0 and buyprice > 0
    p = copy.deepcopy(r1.S[n])
    p["market"] = str(float(p["market"]) * market_scale)
    p["g"] = [str(float(x) + y) for x, y in zip(p["g"], growth_shifts)]
    p["pe"] = [str(float(x) * multiple_scale) for x in p["pe"]]
    p["r"] = str(float(p["r"]) + rate_shift)
    if coupon is not None:
        p["bond_coupon"] = str(coupon)
    ref = r1.val(n, "B2", overrides=p, yearly_growth=yearly_growth)
    old = float(ref["old_equity"])
    reg = float(p["reg"])
    newreg = reg if reg_new is None else reg_new
    rate = float(p["r"])
    I = L = P = debt = 0.0
    shares = 2.128350025 if opening_share_mode == "sep" else float(r1.SH)
    records = []
    for row in ref["rows"]:
        t = row["year"]
        fc = {k: float(row[k + "_fcfe"]) for k in r1.E}
        income = float(row["ins_investment_cash"])
        cost = float(row["parent_cash_cost"])
        rail = float(row["rail_up"])
        other = float(row["other_up"])
        support = float(row["parent_support"])
        local = float(row["local_retained"])
        prior = I + L + P
        olddebt = debt
        # Incremental BHE deficit financing only; new debt not in original segment operating terminal.
        draw = max(0, -fc["energy"]) * project_fraction
        interest = olddebt * 0.055 * (1 - 0.21)
        debt += draw
        I = I * (1 + rate) + fc["insurance"] + income
        L = L * (1 + rate) + local
        P = P * (1 + rate) + rail + other - support - cost + draw - interest
        bb = min(buyback, max(0, P)) if draw == 0 else 0.0
        P -= bb
        shares -= bb / buyprice
        assert (
            abs(
                I
                + L
                + P
                - (
                    prior * (1 + rate)
                    + sum(fc.values())
                    + income
                    - cost
                    + draw
                    - interest
                    - bb
                )
            )
            < 1e-8
        )
        assert abs(debt - olddebt - draw) < 1e-9 and shares > 0
        records.append(
            dict(
                year=t,
                ins_delta=I,
                local_delta=L,
                parent_delta=P,
                project_draw=draw,
                project_interest=interest,
                project_debt=debt,
                buyback=bb,
                shares=shares,
                investment_cash=income,
            )
        )
    eq = old + I * (1 - newreg) + L + P - debt
    return dict(
        **settle(eq / shares, 581.76),
        rows=records,
        equity=eq,
        shares=shares,
        insurance_delta=I,
        parent_delta=P,
        project_debt=debt,
        qualification="FULL_RANGE_REVIEW_ONLY",
        reg_new=newreg,
        price_return_basis="PRICE_ONLY",
        coupon_proxy=float(p["bond_coupon"]),
        opening_share_mode=opening_share_mode,
        operating_value=float(ref["op"]),
        segment_earnings=[float(ref["rows"][-1][k + "_ni"]) for k in r1.E],
        segment_pe=[float(x) for x in p["pe"]]
    )


NV_WC = WC(81.033, 39.724, 0, 21.074, 0)


def nvda(
    n,
    *,
    growth=None,
    margin=None,
    multiple=None,
    guarantee_fraction=None,
    supply_loss=None,
    wc_factors=(1, 1, 1),
    other_rate=0.0,
    redeploy=0.25,
    recovery=0.75,
    facility_cap=None,
    rate_shock=0.0,
    bb_fraction=None,
    reference_tax=None,
    rate_path=None
):
    assert 0 <= redeploy <= 1 and 0 <= recovery <= 1
    f = r3.FACT["NVDA"]
    a = copy.deepcopy(r3.F["NVDA"][n])
    p = copy.deepcopy(r3.P["NVDA"][n])
    old = r3.old("NVDA", n)
    reserve = a["reserve"]
    if growth is not None:
        a["growth"] = list(growth)
    if margin is not None:
        a["margin"] = margin
    if multiple is not None:
        a["multiple"] = multiple
    if reference_tax is not None:
        a["ref_tax"] = reference_tax
    path = r3.forecast("NVDA", a)
    guarantee = (
        a["guarantee"] if guarantee_fraction is None else 118 * guarantee_fraction
    )
    tail = guarantee * 0.5
    claims = [0.0] * 5
    for amount, weights in [
        (guarantee * 0.5, [0, 0, 0.15, 0.35, 0.5]),
        (a["investment"], [0.25, 0.55, 0.1, 0.1, 0]),
        (a["infra"], [0.15, 0.25, 0.25, 0.2, 0.15]),
        (a["acquisition"] + 0.986, [1, 0, 0, 0, 0]),
        (
            390 * (p["supply_loss"] if supply_loss is None else supply_loss),
            [0.15, 0.4, 0.3, 0.1, 0.05],
        ),
    ]:
        for i, w in enumerate(weights):
            claims[i] += amount * w
    # Opening debt aggregated proxy: no certified maturity schedule; fixed rate frozen, maturity outside horizon is a diagnostic.
    start = State(
        0,
        f["cash"],
        f["shares"],
        NV_WC,
        (Debt("NVDA:opening_fixed_proxy", f["debt"], 0.045, 6),),
    )
    st = start
    plans = []
    records = []
    asset = 0.0
    limit = p["limit"] if facility_cap is None else facility_cap
    for i, y in enumerate(path):
        t = i + 1
        rs = rate_shock if rate_path is None else rate_path[i]
        rev = y["revenue"]
        scale = rev / f["rev"]
        ebit = rev * y["margin"]
        tax = a["ref_tax"] + (a["tax"] - a["ref_tax"]) * t / 5
        op_tax = max(0, ebit) * tax
        proxy = y["earnings"]
        # Narrow WC stock scaled by sales, with credit/inventory/AP stress factors. No claim of complete WC.
        wc = WC(
            NV_WC.ar * scale * wc_factors[0],
            NV_WC.inventory * scale * wc_factors[1],
            0,
            NV_WC.ap * scale * wc_factors[2],
            0,
        )
        sbc = rev * p["sbc"]
        vest = sbc * p["vest"]
        ref = f["price"] * (old["terminal"] / f["price"]) ** (t / 5)
        withhold = vest * p["withhold"]
        cap = rev * p["cap"][i]
        da = rev * p["da"]
        other = proxy - (ebit - op_tax) - rev * other_rate
        # Underlying normalized EPS anchor is retained; bridge residual separated from WC.
        necessary = claims[i] + f["lease_principal"] * scale
        div = f["div"] * st.shares
        cashproxy = (
            proxy
            + da
            + sbc
            - (wc.value() - st.wc.value())
            - cap
            - necessary
            - withhold
            - div
            - rev * other_rate
        )
        target = max(0, cashproxy) * (p["bb"] if bb_fraction is None else bb_fraction)
        pl = Plan(
            t,
            ebit,
            op_tax,
            da,
            sbc,
            other,
            wc,
            cap,
            necessary,
            vest / ref,
            withhold / ref,
            withhold,
            div,
            0.0,
            target,
            ref,
            reserve,
            p["yield_rate"],
            tax,
            tax,
            max(0, ebit),
            0.04 + rs,
            p["rate"] + rs,
            limit,
            min(40, limit),
            6,
        )
        trial = run(start, tuple(plans + [pl]))
        if trial.state is None:
            return dict(
                terminal=None,
                annual=None,
                pv=None,
                status=trial.status,
                rows=records,
                failure=trial.failure,
                qualification="FULL_RANGE_REVIEW_ONLY",
                quality="WARNING_PENDING_10Q",
            )
        row = trial.rows[-1]
        invest = 0.0
        # Additional investments outside existing claim/operating perimeter; allocate only incremental unencumbered surplus after buybacks.
        if row["facility_draw"] <= 1e-8 and row["facility_outstanding"] <= 1e-8:
            invest = redeploy * max(
                0,
                row["closing_cash"]
                - max(st.cash, reserve)
                - row["closing_locked_funding"],
            )
        if invest:
            pp = replace(
                pl,
                required_other=pl.required_other + invest,
                buyback_target=row["buyback"],
            )
            rr = run(start, tuple(plans + [pp]))
            assert rr.state is not None and rr.rows[-1]["facility_draw"] <= 1e-8
            pl = pp
            trial = rr
            row = rr.rows[-1]
            asset += invest * recovery
        plans.append(pl)
        st = trial.state
        records.append(
            dict(
                row,
                revenue=rev,
                earnings_proxy=proxy,
                operating_bridge_adjustment=other,
                claim_cash=claims[i],
                additional_investment=invest,
                additional_asset_recovery=asset,
            )
        )
    # Opening financial assets other than cash retain original risk-conditioned valuation; reserve not double counted.
    k = a["assets"] - (f["cash"] - reserve)
    ev = path[-1]["earnings"] * a["multiple"]
    eq = ev + st.cash - reserve - sum(d.principal for d in st.debts) + k - tail + asset
    return dict(
        **settle(eq / st.shares, f["price"], f["div"]),
        rows=records,
        equity=eq,
        operating_value=ev,
        cash=st.cash - reserve,
        shares=st.shares,
        tail_claim=tail,
        additional_asset=asset,
        qualification="FULL_RANGE_REVIEW_ONLY",
        quality="WARNING_PENDING_10Q",
        wc_open=NV_WC.value(),
        wc_end=st.wc.value()
    )


def ant(
    n,
    *,
    front=0.0,
    variable_front=0.0,
    growth_shift=0.0,
    overlap_override=None,
    variable_overlap=None,
    tail_overlap=None,
    annual_equity_cap=0.0,
    equity_issue_price=None,
    multiple_scale=1.0,
    growth_path=None,
    overlap_path=None,
    claim_discount_shift=0.0
):
    assert front >= 0 and variable_front >= 0 and annual_equity_cap >= 0
    f = r4.F["ANT"]["reported"]
    a = copy.deepcopy(r4.F["ANT"]["cases"][n])
    v = lambda k: float(f[k])
    q = lambda k: float(a[k])
    ar = lambda k, i: float(a[k][i])
    price = r4.F["ANT"]["price"]
    prior = q("contract_cash_before_start_bn")
    total = v("total_contract_inventory_bn")
    pre = v("pre_2031_contract_inventory_bn")
    near = v("cash_due_in_12m_bn")
    m = (pre - near) / 39
    tail = total - pre - q("included_2031_contract_bn")
    gross = [
        near - prior + 2 * m,
        12 * m,
        12 * m,
        12 * m,
        m + q("included_2031_contract_bn"),
    ]

    # front-load 20% of first two modeled post-near payments, taken ONLY from Y3/Y4 before 2031; preserve near-term anchor and Y5 bucket.
    def shift(arr, amount, weights):
        arr = list(arr)
        donor = sum(arr[2:4])
        assert 0 <= amount <= donor
        for i, w in enumerate(weights):
            arr[i] += amount * w
        for i in (2, 3):
            arr[i] -= amount * arr[i] / donor
        return arr

    gross = shift(gross, front * sum(gross[:2]), (0.4, 0.6))
    assert (
        abs(prior + sum(gross) + tail - total) < 1e-8
        and abs(prior + sum(gross) - q("included_2031_contract_bn") - pre) < 1e-8
    )
    variable_total = {"cautious": 150, "base": 162.5, "optimistic": 175}[n]
    variable = [variable_total * w for w in [0.10, 0.15, 0.15, 0.15, 0.10]]
    variable = shift(variable, variable_front * sum(variable[:2]), (0.4, 0.6))
    vt = variable_total - sum(variable)
    options = v("options_bn") * q("option_exercise_fraction")
    cash = (
        v("pro_forma_liquidity_bn")
        + q("post_september_cash_change_bn")
        + options * v("option_strike")
    )
    frac = q("legacy_note_conversion_fraction")
    shares = (
        v("a_shares_bn")
        + v("n_shares_bn")
        + options
        + v("rsus_bn") * q("rsu_settlement_fraction")
        + v("remaining_note_conversion_bn") * frac
    )
    rev = v("quarter_revenue_bn") * 4
    rows = []
    fin = 0.0
    reserve = q("minimum_liquidity_bn")
    issue_price = equity_issue_price or q("equity_issue_per_share")
    for i in range(5):
        rev *= (
            1
            + ar("growth", i)
            + (growth_shift if growth_path is None else growth_path[i])
        )
        cr = ar("compute_cost_share", i)
        opex = ar("non_compute_cost_share", i)
        core = rev * cr
        r = (
            (
                ar("contract_overlap", i)
                if overlap_override is None
                else overlap_override
            )
            if overlap_path is None
            else overlap_path[i]
        )
        vr = (
            {"cautious": 0.50, "base": 0.75, "optimistic": 0.90}[n]
            if variable_overlap is None
            else variable_overlap
        )
        ov = min(core, gross[i] * r + variable[i] * vr)
        comp = core + gross[i] + variable[i] - ov
        pretax = rev - comp - rev * opex
        tax = max(0, pretax) * q("tax_rate")
        cap = rev * q("incremental_capex_share")
        fc = pretax - tax - cap
        need = max(0, reserve - cash - fc)
        if need > annual_equity_cap + 1e-8:
            return dict(
                terminal=None,
                annual=None,
                pv=None,
                status="FINANCING_LIMIT_BREACH",
                rows=rows,
                failure=dict(
                    year=i + 1,
                    required_draw=need,
                    available_draw=annual_equity_cap,
                    unfunded_gap=need - annual_equity_cap,
                ),
                qualification="FULL_CONDITIONAL_PRO_FORMA",
                gross_schedule=gross,
                fixed_tail=tail,
                variable=variable,
                variable_tail=vt,
            )
        opening = cash
        oldshares = shares
        cash += fc + need
        fin += need
        release = (
            v("subsidiary_public_benefit_shares_bn") * q("foundation_release_fraction")
            if i == 2
            else 0
        )
        shares = (shares + release) * (
            1 + q("annual_new_share_drift")
        ) + need / issue_price
        assert (
            abs(cash - opening - fc - need) < 1e-8
            and abs(
                shares
                - (oldshares + release) * (1 + q("annual_new_share_drift"))
                - need / issue_price
            )
            < 1e-8
        )
        rows.append(
            dict(
                year=i + 1,
                opening_cash=opening,
                opening_shares=oldshares,
                revenue=rev,
                fixed_due=gross[i],
                variable_due=variable[i],
                overlap=ov,
                fcf=fc,
                external_equity=need,
                closing_cash=cash,
                shares=shares,
            )
        )
    tr = q("terminal_tail_overlap") if tail_overlap is None else tail_overlap
    vr = {"cautious": 0.60, "base": 0.80, "optimistic": 0.90}[n]
    rate = q("claim_discount_rate") + claim_discount_shift
    assert math.isfinite(rate) and rate >= 0
    tailpv = sum(
        (tail * (1 - tr) + vt * (1 - vr)) / 14 / (1 + rate) ** t for t in range(1, 15)
    )
    norm = rev * (1 - cr - opex) - max(0, rev * (1 - cr - opex)) * q("tax_rate") - cap
    eq = norm * q("terminal_cash_multiple") * multiple_scale + cash - reserve - tailpv
    principal = (
        v("remaining_note_nominal_bn")
        * (1 - frac)
        / (1 + rate) ** q("legacy_principal_maturity_years")
    )
    eqshares = (
        v("remaining_note_conversion_bn")
        * (1 - frac)
        * q("legacy_residual_exercise_weight")
    )
    term = min((eq - principal) / shares, eq / (shares + eqshares))
    return dict(
        **settle(term, price),
        rows=rows,
        qualification="FULL_CONDITIONAL_PRO_FORMA",
        gross_schedule=gross,
        fixed_tail=tail,
        variable=variable,
        variable_tail=vt,
        tail_reserve=tailpv,
        claim_discount_rate=rate,
        claim_discount_shift=claim_discount_shift,
        undiscounted_tail_claim=tail * (1 - tr) + vt * (1 - vr),
        cash=cash,
        shares=shares,
        financing=fin,
        formal_rank=None,
        normalized_terminal_fcf=norm,
        operating_value=norm * q("terminal_cash_multiple") * multiple_scale,
        terminal_equity=eq,
        residual_principal=principal,
        residual_shares=eqshares
    )


TSLA_G = dict(
    zip(
        N,
        [
            (0, 0.02, 0.03, 0.04, 0.04),
            (0.06, 0.08, 0.08, 0.075, 0.07),
            (0.11, 0.15, 0.14, 0.12, 0.10),
        ],
    )
)
TSLA_M = dict(zip(N, [0.04, 0.075, 0.12]))


def tsla(
    n,
    *,
    growth_shift=0.0,
    margin_shift=0.0,
    multiple_scale=1.0,
    fsd_scale=1.0,
    fleet_scale=1.0,
    guard=True,
    spacex_recovery=None,
    core_normalization="matched",
    tax_proxy=0.23,
    growth_path=None,
    funding_cost_path=(0.0,) * 5
):
    f = r4.F["TSLA"]
    a = copy.deepcopy(f["optional"][n])
    core = copy.deepcopy(f["core"][n])
    q = lambda k: float(a[k])
    s = f["schedule"]
    assets = f["assets"]
    ri = 1.0
    oldri = float(core["years"][-1]["revenue_index"])
    margin = TSLA_M[n] + margin_shift
    assert margin > 0
    for i, y in enumerate(core["years"]):
        ri *= (
            1 + TSLA_G[n][i] + (growth_shift if growth_path is None else growth_path[i])
        )
        y["revenue_index"] = ri
    # Original EPS anchor and historical conversion adjusted together -> cancel. Do NOT use 9M pre-tax gain as TTM attributable after-tax fact.
    normalized_scale = 1.0
    adjusted_gain = 0.863 * (1 - tax_proxy)
    if core_normalization == "eps_only_stress":
        normalized_scale = (
            1 - adjusted_gain / 3.22
        )  # diagnostic intentional mismatch, not selected method
    coreval = (
        float(core["terminal_wealth"])
        * ri
        / oldri
        * margin
        / TSLA_M[n]
        * multiple_scale
        * normalized_scale
    )
    assert len(funding_cost_path) == 5 and all(
        math.isfinite(x) and q("funding_cost") + x >= 0 for x in funding_cost_path
    )
    cash = 0.0
    prev = 0.0
    rows = []
    for i, y in enumerate(core["years"]):
        sc = y["revenue_index"]
        future = (
            float(a["active_fsd_m"][i])
            * 1e6
            * fsd_scale
            * q("recurring_paid_fraction")
            * q("monthly_net_price")
            * 12
        )
        floor = (
            float(f["observed"]["active_fsd_accounts_m"])
            * 1e6
            * (1 if guard else q("recurring_paid_fraction"))
            * (99 if guard else q("monthly_net_price"))
            * 12
            * sc
        )
        delta = future - floor
        inc = max(0, delta)
        miles = max(
            0,
            float(a["average_fleet"][i]) * fleet_scale * q("paid_miles")
            - float(s["core_robotaxi_paid_miles_annual_floor_assumption"]) * sc,
        )
        fleet = miles / q("paid_miles")
        closing = 2 * fleet - prev
        if closing < 0:
            return dict(
                terminal=None,
                annual=None,
                pv=None,
                status="FLEET_PATH_INFEASIBLE",
                rows=rows,
                qualification="BOUNDED",
            )
        dep = (
            fleet * q("vehicle_and_launch_cost") / float(s["robotaxi_asset_life_years"])
        )
        exp = max(0, closing - prev) * q("vehicle_and_launch_cost")
        prev = closing
        ebit = (
            inc * (1 - float(s["fsd_variable_cash_cost_fraction"]))
            + miles * (q("collected_fare_per_mile") - q("cash_cost_per_paid_mile"))
            - dep
            - float(a["extra_r_and_d_m"][i]) * 1e6
        )
        nopat = ebit - max(0, ebit) * q("tax_rate")
        fund_rate = q("funding_cost") + funding_cost_path[i]
        fund = -min(0, cash) * fund_rate
        opening = cash
        cash += nopat - exp - fund
        assert abs(cash - opening - nopat + exp + fund) < 1e-5
        rows.append(
            dict(
                year=i + 1,
                signed_delta=delta,
                incremental_fsd=inc,
                closing_fleet=closing,
                expansion=exp,
                nopat=nopat,
                opening_cash=opening,
                funding_cost=fund,
                funding_rate=fund_rate,
                ending_cash=cash,
            )
        )
    incr = max(0, nopat) * q("terminal_after_tax_multiple") * multiple_scale + cash
    shares = float(assets["outstanding_common_shares"]) * float(
        core["years"][-1]["relative_shares"]
    )
    space = float(assets["spacex_carrying_usd"]) * (
        q("spacex_net_recovery") if spacex_recovery is None else spacex_recovery
    )
    term = coreval + (incr + space) / shares
    return dict(
        **settle(term, f["price"]),
        rows=rows,
        qualification="BOUNDED",
        core_terminal=coreval,
        spacex=space,
        cumulative_funding_cost=math.fsum(r["funding_cost"] for r in rows),
        remaining_hurdle=max(0, f["price"] * 1.1**5 - term) * shares,
        normalization_status="PENDING_TTM_ATTRIBUTABLE_TAX_SCOPE",
        spacex_gain_9m_pretax=0.863,
        formal_rank=None
    )
