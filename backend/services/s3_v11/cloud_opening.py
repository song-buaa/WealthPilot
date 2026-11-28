"""Signed cloud opening holdings, financial claims and named events."""

import json
from .inputs import BOOK

F = json.loads((BOOK / "cloud.json").read_text())

P = {
    "GOOG": {
        "cautious": dict(
            capex=[250, 255, 245, 230, 210],
            margin=[0.29, 0.27, 0.27, 0.275, 0.28],
            wc=[0.06, 0.05, 0.04, 0.03, 0.02],
            tax=0.23,
            sbc=0.07,
            debt_rate=0.05,
            cash_yield=0.04,
            reserve=30,
            commit_5y=0.80,
            uncovered=0.08,
            guarantee_loss=0.10,
            tax_claim=0.8,
            investment_recovery=0.25,
            opening_gap=-20,
        ),
        "base": dict(
            capex=[250, 245, 225, 205, 185],
            margin=[0.31, 0.30, 0.31, 0.325, 0.34],
            wc=[0.05, 0.04, 0.03, 0.02, 0.015],
            tax=0.20,
            sbc=0.065,
            debt_rate=0.045,
            cash_yield=0.035,
            reserve=25,
            commit_5y=0.90,
            uncovered=0.03,
            guarantee_loss=0.03,
            tax_claim=0.5,
            investment_recovery=0.50,
            opening_gap=-5,
        ),
        "optimistic": dict(
            capex=[260, 260, 245, 225, 210],
            margin=[0.32, 0.33, 0.345, 0.36, 0.37],
            wc=[0.05, 0.03, 0.02, 0.015, 0.01],
            tax=0.18,
            sbc=0.06,
            debt_rate=0.04,
            cash_yield=0.03,
            reserve=20,
            commit_5y=0.95,
            uncovered=0,
            guarantee_loss=0,
            tax_claim=0.2,
            investment_recovery=0.75,
            opening_gap=0,
        ),
    },
    "META": {
        "cautious": dict(
            capex=[180, 180, 170, 155, 140],
            margin=[0.30, 0.27, 0.25, 0.25, 0.25],
            rl=[18, 20, 21, 22, 23],
            wc=[0.05, 0.04, 0.03, 0.02, 0.02],
            tax=0.22,
            sbc=0.12,
            debt_rate=0.0575,
            cash_yield=0.04,
            reserve=20,
            commit_5y=0.75,
            uncovered=0.08,
            cloud_call=0.75,
            lease_proxy=6,
            opening_gap=-20,
        ),
        "base": dict(
            capex=[170, 175, 165, 145, 125],
            margin=[0.34, 0.32, 0.32, 0.33, 0.34],
            rl=[15, 16, 17, 17.5, 18],
            wc=[0.03, 0.025, 0.02, 0.015, 0.015],
            tax=0.17,
            sbc=0.115,
            debt_rate=0.05,
            cash_yield=0.035,
            reserve=13,
            commit_5y=0.85,
            uncovered=0.03,
            cloud_call=0.25,
            lease_proxy=3,
            opening_gap=-5,
        ),
        "optimistic": dict(
            capex=[185, 190, 180, 160, 140],
            margin=[0.36, 0.37, 0.39, 0.41, 0.42],
            rl=[14, 12, 11, 10, 8.5],
            wc=[0.02, 0.015, 0.01, 0.01, 0.01],
            tax=0.15,
            sbc=0.10,
            debt_rate=0.045,
            cash_yield=0.03,
            reserve=10,
            commit_5y=0.90,
            uncovered=0,
            cloud_call=0,
            lease_proxy=1.2,
            opening_gap=0,
        ),
    },
}

FACT = {
    "GOOG": dict(
        price=272.44,
        rev=357.269 * 4 / 3,
        rlrev=0,
        shares=12.294,
        div=0.88,
        da=21.955 * 4 / 3,
        cip=145.270,
        capex_payable=35.921,
    ),
    "META": dict(
        price=628.96,
        rev=180.436 * 4 / 3,
        rlrev=1.276 * 4 / 3,
        shares=2.556241253,
        div=2.10,
        da=19.509 * 4 / 3,
        cip=89.499,
        capex_payable=7.172,
    ),
}


def old(s, n):
    d = F[s]
    a = d["scenarios"][n]
    f = FACT[s]
    p = d["params"][n]
    if s == "GOOG":
        op = d["operating"][n]
        v = d["components"][n]
        e = float(v["operating_ev_usd_m"]) / 1000
        net = float(v["net_bridge_usd_m"]) / 1000
        eq = e + net
        units = float(v["forecast_shares_m"]) / 1000
        g = float(op["revenue_cagr"])
        drift = float(p[-1])
        multiple = float(op["terminal_ev_ebit"])
    else:
        e = float(a["operating_ev_usd_m"]) / 1000
        eq = float(a["ordinary_equity_usd_m"]) / 1000
        ratio = (
            float(p["a_to_c_ratio"])
            if float(a["terminal_c_shares_per_original_a"])
            else 1.0
        )
        units = (
            (float(a["projected_a_and_b_m"]) * ratio + float(a["projected_c_m"]))
            / 1000
            / (ratio + float(a["terminal_c_shares_per_original_a"]))
        )
        g = float(p["foa_cagr"])
        drift = float(p["share_drift"])
        multiple = float(p["operating_ev_multiple"])
        net = eq - e
    terminal = eq / units
    value = terminal / 1.1**5 + sum(f["div"] / 1.1**i for i in range(1, 6))
    ret = ((terminal + 5 * f["div"]) / f["price"]) ** 0.2 - 1
    assert abs(terminal - float(a["terminal_price"])) < 1e-6
    assert abs(value - float(a["conditional_value"])) < 1e-6
    assert abs(ret - float(a["annualized_return"])) < 1e-7
    return dict(
        ev=e,
        net=net,
        equity=eq,
        units=units,
        growth=g,
        drift=drift,
        multiple=multiple,
        terminal=terminal,
        pv=value,
        annual=ret,
    )


def make_open(s, n, mode, p):
    d = F[s]
    f = d["financial"]
    a = d["scenarios"][n]
    q = d["params"][n]
    oldv = old(s, n)
    # k holds only assets/claims left outside rolling liquid cash & debt account.
    event_cash = [0.0] * 5
    event_debt = [0.0] * 5
    preferred = [0.0] * 5
    legacy = [0.0] * 5
    extra = [0.0] * 5
    invested = [0.0] * 5
    if s == "GOOG":
        liquid, public, private, retain, eur, cad, vwap, drift = map(float, q)
        v = d["components"][n]
        o = {k: float(x) / 1000 for k, x in v["scenario_overlay"].items()}
        nd = float(v["new_debt_gross_usd_m"]) / 1000
        d0 = (
            float(f["interest_bearing_notes"]) + float(f["finance_leases"])
        ) / 1000 + nd
        # B1 original opening surplus and proceeds eligibility; B2 separate opening reserve and full estimated net debt proceeds.
        c0 = float(f["cash_and_non_equity_marketable"]) / 1000 * liquid + nd * retain
        k = (
            (float(f["spacex_restricted"]) + float(f["other_marketable_equities"]))
            / 1000
            * public
            + float(f["nonmarketable_equity"]) / 1000 * private
            - float(f["nci"]) / 1000
        )
        # Future cash, new debt and converted shares continue to use frozen state, with assumed event years.
        event_cash[2] += o["atm_net_retained"] + o["hedge_cash"]
        event_debt[0] += o["waymo_draw"]
        event_cash[0] += o["waymo_draw"] - o["waymo_net_claim"]
        preferred = [o["coupon_cash"] * v for v in [0.4, 0.4, 0.2, 0, 0]]
        assert (
            abs(
                c0
                - d0
                + k
                + sum(event_cash)
                - sum(event_debt)
                - sum(preferred)
                - oldv["net"]
            )
            < 1e-6
        )
        if mode == "B2":
            c0 = (
                float(f["cash_and_non_equity_marketable"]) / 1000
                - p["reserve"]
                + nd * 0.995
                + p["opening_gap"]
            )
            # GOOG legal and tax pre-existing accrual/claims absent in v1.0. Cash schedules conditional; excluded from WC assumption.
            legal = 13.807
            tax_claim = 12.2 * p["tax_claim"]
            legacy = [legal * x + tax_claim / 5 for x in [0.5, 0.3, 0.2, 0, 0]]
            due = [213.4] + [(924.4 * p["commit_5y"] - 213.4) / 4] * 4
            # Non-overlap risk overlay only; cannot be treated as total incremental obligations or a bound.
            extra = [x * p["uncovered"] for x in due]
            extra[2] += (
                75.7 * p["guarantee_loss"]
            )  # do not automatically add potentially overlapping $22.8bn guarantees
            invested = [21.9 / 5] * 5
            k += 21.9 * p["investment_recovery"]
            if "spacex_recovery" in p:
                k += (
                    float(f["spacex_restricted"])
                    / 1000
                    * (p["spacex_recovery"] - public)
                )
    else:
        q = {k: float(v) for k, v in q.items()}
        netnotes = (
            float(f["usd_notes_proceeds_before_expenses_m"])
            + float(f["eur_notes_estimated_net_m"]) * q["eur_usd"]
        ) / 1000
        issued = (
            float(f["usd_notes_issued_m"])
            + float(f["eur_notes_issued_m"]) * q["eur_usd"]
        ) / 1000
        pref = (
            float(f["preferred_initial_net_before_issuer_expenses_m"])
            - float(f["preferred_initial_estimated_expenses_m"])
            + float(f["preferred_option_net_actual_m"])
        ) / 1000
        d0 = float(f["funded_note_face_m"]) / 1000 + issued
        c0 = (
            float(f["liquid_cash_and_debt_securities_m"]) / 1000
            - q["cash_reserve_m"] / 1000
            + netnotes * q["bond_proceeds_retention"]
            + pref * q["preferred_proceeds_retention"]
        )
        k = (
            float(f["marketable_equity_m"]) / 1000 * q["public_equity_recovery"]
            + float(f["private_investments_m"]) / 1000 * q["private_equity_recovery"]
        )
        restricted = float(f["restricted_cash_m"]) / 1000 * q["restricted_cash_release"]
        for i in [1, 2, 3]:
            event_cash[i] += restricted / 3
        event_cash[2] += float(a["forward_cash_retained_usd_m"]) / 1000 + float(
            d["capital"][n]["conditional_new_issue_usd_m"]
        ) / 1000 * float(d["capital"][n]["new_issue_retention"])
        preferred = [
            float(a["preferred_cash_coupon_usd_m"]) / 1000 * x
            for x in [0.4, 0.4, 0.2, 0, 0]
        ]
        legal = float(f["legal_accrual_m"]) / 1000 * q["legal_payment_fraction"]
        venture = float(f["venture_funding_m"]) / 1000
        guarantee = (
            float(f["max_venture_residual_guarantees_m"])
            / 1000
            * q["venture_residual_fraction"]
        )
        tax_claim = q["net_corporate_tax_claim_m"] / 1000
        legacy = [
            legal * x + venture / 5 + guarantee * y + tax_claim / 5
            for x, y in zip([0.4, 0.3, 0.15, 0.1, 0.05], [0, 0.1, 0.2, 0.3, 0.4])
        ]
        # Base identity excludes the old terminal static infrastructure claim; that amount is replaced, not added again.
        assert (
            abs(
                c0
                - d0
                + k
                + sum(event_cash)
                - sum(preferred)
                - sum(legacy)
                - oldv["net"]
                - q["infrastructure_net_financing_m"] / 1000
            )
            < 1e-6
        )
        if mode == "B2":
            c0 = (
                float(f["liquid_cash_and_debt_securities_m"]) / 1000
                - p["reserve"]
                + netnotes
                + pref
                + p["opening_gap"]
            )
            d0 += p[
                "lease_proxy"
            ]  # unknown 9/30 recognized finance leases, stress assumption only; not a verified balance
            due = [121.41] + [(454.52 - 45.85 - 121.41) * p["commit_5y"] / 4] * 4
            extra = [x * p["uncovered"] + 14.72 * p["cloud_call"] / 5 for x in due]
    return c0, d0, k, event_cash, event_debt, preferred, legacy, extra, invested
