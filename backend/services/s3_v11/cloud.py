"""S3 v1.1 cloud financing and operating adapter, USD bn."""

import copy
from dataclasses import asdict
from .ledger import WC, Debt, Plan, State, Issue, run, EPS
from .shocks import ZERO
from . import cloud_opening as r2, operating_inputs as r3

CASES = ("cautious", "base", "optimistic")
SYMS = ("GOOG", "META", "MSFT")
# Separate explicit research capex buckets, not contract-certified minimum.
CAP = {
    "GOOG": {
        "cautious": [250, 240, 195, 165, 140],
        "base": [250, 245, 225, 205, 185],
        "optimistic": [260, 260, 245, 225, 210],
    },
    "META": {
        "cautious": [170, 165, 140, 115, 95],
        "base": [170, 175, 165, 145, 125],
        "optimistic": [185, 190, 180, 160, 140],
    },
    "MSFT": {
        "cautious": [175, 175, 150, 130, 110],
        "base": [175, 185, 180, 165, 150],
        "optimistic": [185, 200, 200, 185, 170],
    },
}
MAINT = {
    "GOOG": [35, 45, 55, 65, 75],
    "META": [25, 32, 40, 48, 55],
    "MSFT": [32, 42, 52, 60, 65],
}
COMMIT = {
    "GOOG": [145, 125, 95, 65, 35],
    "META": [100, 85, 65, 40, 20],
    "MSFT": [105, 95, 65, 45, 25],
}
LEASE = {
    "GOOG": {
        "cautious": [3, 4, 3, 2, 1],
        "base": [3, 4, 4, 3, 3],
        "optimistic": [4, 5, 5, 4, 4],
    },
    "META": {
        "cautious": [7, 8, 7, 5, 3],
        "base": [8, 10, 10, 8, 6],
        "optimistic": [10, 12, 12, 10, 8],
    },
    "MSFT": {
        "cautious": [30, 32, 25, 20, 15],
        "base": [30, 35, 30, 25, 20],
        "optimistic": [35, 40, 40, 35, 30],
    },
}
# Full-year operating balance-sheet anchors. Narrow WC stocks, not complete operating NWC.
# GOOG 35.921 total PP&E payable minus 21.398 accrued PP&E => 14.523 within AP (conditional mapping).
# META AP capex split unknown, 40% operating proxy. MSFT 26.5 capex AP removed.
WC0 = {
    "GOOG": WC(
        72.784, 13.308, 0, 21.975 - (35.921 - 21.398), 17.729 + 11.051 + 9.429 + 5.328
    ),
    "META": WC(22.716, 0, 0, 19.097 * 0.4, 0),
    "MSFT": WC(62.084 + 5.6, 1.835, 35.7, 42.625 - 26.5, 66.866 + 2.697 + 10.156),
}
# MSFT supplier receivables treated in operating proxy, tested separately; Meta missing inventory/prepaids/accrual classification excluded.
# Gross award value/SBC and cash withholding/award value: scenarios, not actual statutory withholding.
VEST = {"GOOG": 1.5, "META": 1.5, "MSFT": 1.15}
WITH = {"GOOG": 0.45, "META": 0.40, "MSFT": 0.30}
TAX = {
    "GOOG": [0.23, 0.20, 0.18],
    "META": [0.22, 0.17, 0.15],
    "MSFT": [0.25, 0.20, 0.18],
}
# Market access scenario assumptions, not actual credit lines. gross debt limit conservatively uses reserve + EBITDA*L.
FIN = {
    "cautious": (35, 100, 1.5, 0.065),
    "base": (60, 150, 2.0, 0.055),
    "optimistic": (75, 200, 2.5, 0.05),
}
# Grouped fixed coupons and maturity proxies, opening amounts tied to reported face. 2027-31 buckets approximate where not separately disclosed.
# Actual Meta disclosed 2027–30; 2031 part of thereafter is scenario proxy. MSFT fiscal buckets mapped to Y1..5.
MAT = {
    "GOOG": [1.016, 6, 9, 8, 6],
    "META": [2.75, 1.5, 1, 5, 4],
    "MSFT": [4.4, 0, 1.988, 0, 0.5],
}
FACE = {"GOOG": 127.485, "META": 84.0, "MSFT": 41.269}
FIX = {"GOOG": 0.044, "META": 0.049, "MSFT": 0.032}
FLOAT = {
    "GOOG": 10.3,
    "META": 0.0,
    "MSFT": 1.193,
}  # GOOG USD 1.8 + AUD 2.3 translated approx 1.5 + swaps 7; MSFT swap notional; actual net hedge exposure proxy
LEASE0 = {"GOOG": 3.705, "META": 8.0, "MSFT": 70.973}
LR = {"GOOG": 0.04, "META": 0.045, "MSFT": 0.045}
PAY0 = {
    "GOOG": [1.270, 0.499, 0.487, 0.466, 0.395],
    "META": [3.0, 3.0, 2.5, 2.0, 1.5],
    "MSFT": [6.006, 8.163, 7.433, 7.323, 7.3],
}
# GOOG opening lease gross payments use 2026 remainder + 2027, approximation around Nov28, MSFT fiscal year mapping proxy.
# Existing cash yield before tax, conditional, no attempt at Q4-to-Nov actual cash roll.


def debt_open(s, n, post, shock):
    ds = []
    used = 0
    for y, a in enumerate(MAT[s], 1):
        if a:
            ds.append(Debt(f"{s}:maturity:{y}", a, FIX[s], y))
            used += a
    fl = FLOAT[s]
    (
        ds.append(Debt(s + ":floating_proxy", fl, 0, 6, kind="floating", spread=0.005))
        if fl
        else None
    )
    ds.append(Debt(s + ":fixed_tail", FACE[s] - used - fl, FIX[s], 6))
    # Post-quarter bond issue coupons: actual November new note face converted at frozen FX, separate.
    if s == "GOOG":
        fx1, fx2 = map(float, r2.F[s]["params"][n][4:6])
        # EUR 6bn actual; tranche maturity proxy until detailed schedule available
        ds.append(
            Debt("GOOG:NovEUR:FRN", 0.75 * fx1, 0.0, 2, kind="floating", spread=-0.01)
        )
        # EURIBOR proxy 2.5% + .5%, common index 4% minus 1pp
        for j, (a, c, y) in enumerate(
            [
                (0.75, 0.037, 2),
                (1.25, 0.0405, 4),
                (0.75, 0.0425, 6),
                (0.75, 0.045, 6),
                (0.75, 0.04875, 6),
                (1, 0.0525, 6),
            ]
        ):
            ds.append(Debt(f"GOOG:NovEUR:{j}", a * fx1, c, y))
        for j, (a, c, y) in enumerate(
            [(2, 0.041, 3), (1.25, 0.048, 6), (1.5, 0.05325, 6), (1.25, 0.06, 6)]
        ):
            ds.append(Debt(f"GOOG:NovCAD:{j}", a * fx2, c, y))
    elif s == "META":
        fx = float(r2.F[s]["params"][n]["eur_usd"])
        for j, (a, c, y) in enumerate(
            [
                (3.25, 0.0585, 5),
                (3.25, 0.0625, 6),
                (4, 0.0655, 6),
                (1.75, 0.0735, 6),
                (2.75, 0.075, 6),
            ]
        ):
            ds.append(Debt(f"META:NovUSD:{j}", a, c, y))
        for j, (a, c, y) in enumerate(
            [
                (1.75, 0.043, 5),
                (1.25, 0.0465, 6),
                (1, 0.049, 6),
                (1.75, 0.054, 6),
                (1.75, 0.0605, 6),
                (1.5, 0.064, 6),
            ]
        ):
            ds.append(Debt(f"META:NovEUR:{j}", a * fx, c, y))
    assert abs(sum(d.principal for d in ds) - FACE[s] - post) < 1e-7
    ds.append(Debt(s + ":lease0", LEASE0[s], LR[s], 20, purpose="lease"))
    return tuple(ds)


def run_path(s, n, stress="NORMAL", market=True, common=ZERO, *, asset_only_wc=False):
    ix = CASES.index(n)
    tax = TAX[s][ix]
    cap = list(CAP[s][n])
    lease = list(LEASE[s][n])
    shock = 0.0
    wc_stress = 1.0
    fin = FIN[n]
    if stress == "RIGID_OVERRUN":
        cap = [x * 1.10 for x in CAP[s]["base"]]
        lease = list(LEASE[s]["base"])
        wc_stress = 1.15
    if stress == "RATE_CREDIT":
        shock = 0.02
        fin = (fin[0] * 0.65, fin[1] * 0.7, fin[2] - 0.25, fin[3] + shock)
    if stress == "WC_PRESSURE":
        wc_stress = 1.25
    if stress in ("NO_NEW_MARKET", "DISCLOSED_RCF_ONLY"):
        market = False
    if stress == "LEASE_HIGH":
        lease = [x * 1.5 for x in lease]
    if stress == "HIGHER_MARKET_CAP":
        fin = (100, 250, fin[2], fin[3])  # diagnostic only, no underwriter evidence
    if stress == "ELASTIC_RESPONSE":
        cap = [
            (
                x
                if i == 0
                else MAINT[s][i]
                + COMMIT[s][i]
                + 0.75 * (x - MAINT[s][i] - COMMIT[s][i])
            )
            for i, x in enumerate(cap)
        ]
        # preplanned capacity adjustment from Y2; lower revenue and EBIT from Y3; not an optimizer or forced rescue

    cap = [
        max(
            MAINT[s][i] + COMMIT[s][i],
            x - common.elastic_cut[i] * max(0, x - MAINT[s][i] - COMMIT[s][i]),
        )
        * (1 + common.overrun[i])
        for i, x in enumerate(cap)
    ]
    # Use frozen scenario financial events and EBIT model, not source facts for future events.
    if s in ("GOOG", "META"):
        p = copy.deepcopy(r2.P[s][n])
        o = r2.old(s, n)
        f = r2.FACT[s]
        c0, d0, k, events, draws, pref, legacy, extra, invest = r2.make_open(
            s, n, "B2", p
        )
        reserve = p["reserve"]
        cash = c0 + reserve
        share0 = f["shares"]
        rev0 = f["rev"] + f["rlrev"]
        oldterm = o["terminal"]
        multiple = o["multiple"]
        div = f["div"]
        post = (
            float(r2.F[s]["components"][n]["new_debt_gross_usd_m"]) / 1000
            if s == "GOOG"
            else 15 + 9 * float(r2.F[s]["params"][n]["eur_usd"])
        )
        sbc_rate = p["sbc"]
        dep0 = f["da"]
        cip = f["cip"]
        payable = 35.921 if s == "GOOG" else 21.109
        orig_units = o["units"]
        old_core = share0 * (1 + o["drift"]) ** 5
        overlay = orig_units - old_core
        # For META the ordinary ledger is in original-A-equivalent packages (conditional proportional A/C drift). Exact holder legal path remains pending.
        # Existing conversion shares and forward receipts use frozen economic state; split receipts into tagged issue vs nonfinancing release/hedge.
        if s == "GOOG":
            z = {
                q: float(v) / 1000
                for q, v in r2.F[s]["components"][n]["scenario_overlay"].items()
            }
            issuecash = z["atm_net_retained"]
            issueunits = z["atm_shares"]
        else:
            z = r2.F[s]["scenarios"][n]
            cc = r2.F[s]["capital"][n]
            ratio = (
                float(r2.F[s]["params"][n]["a_to_c_ratio"])
                if float(z["terminal_c_shares_per_original_a"])
                else 1.0
            )
            numc = float(z["terminal_c_shares_per_original_a"])
            issuecash = float(z["forward_cash_retained_usd_m"]) / 1000 + float(
                cc["conditional_new_issue_usd_m"]
            ) / 1000 * float(cc["new_issue_retention"])
            # For cash-only named issue, explicit package equivalent proxy based on old frozen forward 46m A shares and new issue VWAP.
            # No final legal mapping claimed. Total frozen overlay is re-added exactly once at terminal.
            if not numc:
                issueunits = 0.046 + float(
                    cc["conditional_new_issue_usd_m"]
                ) / 1000 / float(r2.F[s]["params"][n]["a_vwap"])
            else:
                issueunits = (
                    0.046 * ratio
                    + float(cc["conditional_new_issue_usd_m"])
                    / 1000
                    / float(cc["forward_c_vwap"])
                ) / (ratio + numc)
        if issuecash > 0:
            assert issueunits > 0
    else:
        p = copy.deepcopy(r3.P[s][n])
        f = r3.FACT[s]
        a = r3.F[s][n]
        o = r3.old(s, n)
        reserve = p["reserve"]
        cash = f["cash"] - 4.0
        share0 = f["legal_shares"]
        rev0 = f["rev"]
        oldterm = o["terminal"]
        multiple = a["multiple"] * (1 - tax)
        div = f["div"]
        post = 0.0
        k = 0.0
        sbc_rate = p["sbc"]
        dep0 = f["dep"]
        cip = 0.0
        payable = 26.5
        overlay = 0.0
        issuecash = issueunits = 0.0
        events = draws = pref = legacy = extra = invest = [0.0] * 5
        # Other cash costs retained as labelled separate conditional claims; no OpenAI exit value.
    # Opening post-quarter proceeds retained in the model are restricted for necessary uses, not for optional buyback.
    locked = 0.0
    if s == "GOOG":
        locked = max(0.0, post * 0.995 + min(0.0, p["opening_gap"]))
    if s == "META":
        finfacts = r2.F[s]["financial"]
        fx = float(r2.F[s]["params"][n]["eur_usd"])
        locked = max(
            0.0,
            (
                float(finfacts["usd_notes_proceeds_before_expenses_m"])
                + float(finfacts["eur_notes_estimated_net_m"]) * fx
                + float(finfacts["preferred_initial_net_before_issuer_expenses_m"])
                - float(finfacts["preferred_initial_estimated_expenses_m"])
                + float(finfacts["preferred_option_net_actual_m"])
            )
            / 1000
            + min(0.0, p["opening_gap"]),
        )
    opening = State(
        0, cash, share0, WC0[s], debt_open(s, n, post, shock), min(cash, locked)
    )
    st = opening
    plans = []
    details = []
    adds = []
    comms = []
    prev_rev = rev0
    lease_orig = LEASE0[s]
    lease_new = {}
    peak = 0.0
    first = None
    cumulative = 1.0
    for i in range(5):
        y = i + 1
        if s == "MSFT":
            row = r3.forecast(s, a)[i]
            rev = row["revenue"]
            ebit = rev * row["margin"]
        else:
            rev = rev0 * (1 + o["growth"]) ** y
            ebit = f["rev"] * (1 + o["growth"]) ** y * p["margin"][i] - (
                p["rl"][i] if s == "META" else 0
            )
        original_growth = r3.F[s][n]["growth"][i] if s == "MSFT" else o["growth"]
        cumulative *= (1 + original_growth + common.growth[i]) / (1 + original_growth)
        rev *= cumulative
        ebit = ebit * cumulative + rev * common.margin[i]
        if asset_only_wc and s == "META":
            # Apply the operating axis to FoA. Keep the original RL forecast.
            rl_revenue = f["rlrev"] * (1 + o["growth"]) ** y * cumulative
            ebit += p["rl"][i] * (cumulative - 1) - rl_revenue * common.margin[i]
        if stress == "ELASTIC_RESPONSE" and y >= 3:
            rev *= 0.98 ** (y - 2)
            ebit = ebit * 0.98 ** (y - 2) - rev * 0.01
        # CapEx cash incl opening payable; new finance lease additions noncash; operating lease cost stays in EBIT.
        adds.append(max(0.0, cap[i] - (payable if i == 0 else 0)) + lease[i])
        commission = (cip * [0.5, 0.35, 0.15][i] if i < 3 else 0.0) + sum(
            adds[j] * [0.5, 0.35, 0.15][i - j] for j in range(i + 1) if i - j < 3
        )
        comms.append(commission)
        da = dep0 * 0.88**y + (sum(comms[:-1]) + commission * 0.5) / 8
        # Split stocks: AR/deferred/compensation track revenue; inventory/AP use cost proxy based on revenue and operating margin vs base anchor.
        # Cost proxy uses total operating cost, not fabricated cost-of-sales forecasts; ratios are conditional.
        rv = rev / rev0
        cost = rv
        anchor = WC0[s]
        mult = (
            wc_stress
            * common.wc[i]
            * (1.10 if n == "cautious" else 0.95 if n == "optimistic" else 1.0)
        )
        # smooth adjustment over first two years, stock levels not total revenue extraction.
        adj = 1 + (mult - 1) * min(y / 2, 1)
        liability_adj = adj
        if asset_only_wc:
            # The new WC axis scales asset stocks only. The source liability
            # assumptions remain unchanged; only their business scale moves.
            liability_adj = 1 + (
                wc_stress
                * (1.10 if n == "cautious" else 0.95 if n == "optimistic" else 1.0)
                - 1
            ) * min(y / 2, 1)
            adj = liability_adj * common.wc[i]
        wc = WC(
            anchor.ar * rv * adj,
            anchor.inventory * cost * adj,
            anchor.other_assets * rv * adj,
            anchor.ap * cost / liability_adj,
            anchor.other_liabilities * rv,
        )
        sbc = rev * sbc_rate
        vest = sbc * VEST[s]
        withhold = vest * WITH[s]
        ref = (r3.FACT[s]["price"] if s == "MSFT" else r2.FACT[s]["price"]) * (
            oldterm / (r3.FACT[s]["price"] if s == "MSFT" else r2.FACT[s]["price"])
        ) ** (y / 5)
        # Lease schedule: approximate principal from disclosed gross payments minus beginning balance*discount rate; new leases amortized straight-line over 10y (MSFT 13y).
        sched = []
        for d in st.debts:
            if d.purpose == "lease":
                pr = (
                    max(0.0, PAY0[s][i] - d.principal * d.rate)
                    if d.id.endswith(":lease0")
                    else lease_new[d.id] / (13 if s == "MSFT" else 10)
                )
                sched.append((d.id, min(d.principal, pr)))
        lid = f"{s}:lease:{y}"
        lease_new[lid] = lease[i]
        newlease = (
            (Debt(lid, lease[i], LR[s] + shock + common.rate[i], 25, purpose="lease"),)
            if lease[i]
            else ()
        )
        net = events[i] - draws[i] - (issuecash if y == 3 else 0.0)
        named = (
            (
                Debt(
                    f"{s}:named:{y}",
                    draws[i],
                    0.085 + shock + common.rate[i],
                    6,
                    purpose="named",
                ),
            )
            if draws[i]
            else ()
        )
        iss = (
            (Issue(f"{s}:explicit-equity-proxy", issuecash, issueunits),)
            if y == 3 and issuecash > 0
            else ()
        )
        # Nonfinancing cash tagged; debt-funded cash used only for required purpose. Negative event cash is explicit claim.
        mandatory = (
            st.shares * div
        )  # flat original-holder distribution proxy; paid before optional buybacks
        required = (
            p["other"][i]
            if s == "MSFT"
            else pref[i] + legacy[i] + extra[i] + invest[i] + max(0.0, -net)
        )
        gross_award = vest / ref
        withheld = withhold / ref
        # zero net repurchases while constrained; target optional spend from earnings cash, not fixed share shrink.
        bb_rate = {"GOOG": 0.35, "META": 0.25, "MSFT": p.get("bb", 0.35)}[s]
        bb_rate *= [0.6, 1, 1.3][ix]
        raw_fcf = ebit * (1 - tax) + da - cap[i] - (wc.value() - st.wc.value())
        target = max(0.0, raw_fcf + sbc - withhold - mandatory - required) * bb_rate
        annual, limit, lev, rate = fin
        annual = annual * common.capacity[i] if market else 0.0
        limit = limit * common.capacity[i] if market else 0.0
        rate += common.rate[i]
        # Existing debt including leases must be funded; reserve-based net-debt ceiling conservatively avoids future cash circularity.
        ceiling = reserve + lev * max(0.0, ebit + da)
        plan = Plan(
            y,
            ebit,
            max(0.0, ebit * tax),
            da,
            sbc,
            0.0,
            wc,
            cap[i],
            required,
            gross_award,
            withheld,
            withhold,
            mandatory,
            0.0,
            target,
            ref,
            reserve,
            0.035,
            tax,
            tax,
            max(0.0, ebit),
            0.04 + shock + common.rate[i],
            rate,
            limit,
            annual,
            6,
            max_total_debt=ceiling,
            named_cash=max(0.0, net),
            named_cash_id=f"{s}:receipt:{y}" if net > 0 else None,
            named_issues=iss,
            named_debt=named,
            leases=newlease,
            lease_asset=lease[i],
            scheduled_principal=tuple(sched),
        )
        plans.append(plan)
        result = run(opening, tuple(plans))
        # Alphabet disclosed $6bn line expires April 2030 (Y4); $4bn April 2027 expires before Y1 end.
        # End-year approximation only; no renewal or draw after Y3. No additional market access.
        if (
            stress == "DISCLOSED_RCF_ONLY"
            and s == "GOOG"
            and result.state is None
            and y <= 3
        ):
            already = sum(d.principal for d in st.debts if d.id.startswith("GOOG:rcf:"))
            capacity = max(0.0, 6.0 - already)
            needed = result.failure["required_draw"]
            # If line is insufficient, preserve failure with eligible capacity and gap, without inventing successful draw.
            if 0 < needed <= capacity + EPS:
                d = Debt(
                    f"GOOG:rcf:{y}",
                    needed,
                    0.0,
                    4,
                    kind="floating",
                    spread=0.008,
                    purpose="named",
                    prepay=True,
                )
                plan = replace(plan, named_debt=plan.named_debt + (d,))
                plans[-1] = plan
                result = run(opening, tuple(plans))
            elif needed > capacity:
                result = replace(
                    result,
                    failure=dict(
                        result.failure,
                        available_draw=capacity,
                        unfunded_gap=needed - capacity,
                        rcf_only=True,
                    ),
                )
        details.append(
            dict(
                year=y,
                revenue=rev,
                ebit=ebit,
                da=da,
                capex=cap[i],
                maintenance=MAINT[s][i],
                committed_proxy=COMMIT[s][i],
                elastic=cap[i] - MAINT[s][i] - COMMIT[s][i],
                lease_add=lease[i],
                wc=wc.value(),
                fcff=raw_fcf,
                cap_ceiling=ceiling,
                annual_market_cap=annual,
                outstanding_market_cap=limit,
                buyback_target=target,
            )
        )
        assert details[-1]["elastic"] >= -1e-8
        if result.state is None:
            first = result.failure
            break
        st = result.state
        peak = max(peak, result.rows[-1]["facility_outstanding"])
        prev_rev = rev
    # No legal-equity claim: terminal diagnostic assumes original frozen overlay and original holder distribution proxy.
    ret = terminal = pv = equity = units = None
    if result.state:
        equity = (
            details[-1]["ebit"] * multiple
            + (st.cash - reserve)
            - sum(d.principal for d in st.debts)
            + k
        )
        units = (
            st.shares - issueunits + overlay
        )  # explicit issues already inside frozen overlay, remove exactly once
        if equity > 0 and units > 0:
            terminal = equity / units
            price = r3.FACT[s]["price"] if s == "MSFT" else r2.FACT[s]["price"]
            ret = ((terminal + 5 * div) / price) ** 0.2 - 1
            pv = terminal / 1.1**5 + sum(div / 1.1**t for t in range(1, 6))
    return dict(
        symbol=s,
        case=n,
        stress=stress,
        status=result.status,
        years=len(result.rows),
        failure=first,
        peak_facility=peak,
        capex=sum(cap),
        planned_capex_path=cap,
        planned_lease=sum(lease),
        cash=None if not result.state else st.cash - reserve,
        debt=None if not result.state else sum(d.principal for d in st.debts),
        lease=(
            None
            if not result.state
            else sum(d.principal for d in st.debts if d.purpose == "lease")
        ),
        fcff_completed=sum(x["fcff"] for x in result.rows),
        wc_change_completed=(
            None
            if not result.rows
            else (
                result.rows[-1]["delta_wc"]
                if len(result.rows) == 1
                else sum(x["delta_wc"] for x in result.rows)
            )
        ),
        buybacks=sum(x["buyback"] for x in result.rows),
        terminal_equity_diagnostic=equity,
        terminal_units_proxy=units,
        terminal_diagnostic=terminal,
        annual_diagnostic=ret,
        pv_diagnostic=pv,
        formal_rank=None,
        valuation_qualification="DIAGNOSTIC_ONLY",
        economic_scope=(
            "BOUNDED_MAIN_OPERATIONS" if s == "MSFT" else "FROZEN_ENTITLEMENT_PROXY"
        ),
        opening_cash=cash,
        opening_locked_funding=opening.locked_funding,
        opening_wc=WC0[s].value(),
        opening_debts=[asdict(d) for d in opening.debts],
        rows=result.rows,
        inputs=details,
    )
