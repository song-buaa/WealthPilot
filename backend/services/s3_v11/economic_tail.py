"""Operating and independently calibrated conditional economic tail."""

from dataclasses import dataclass, asdict, replace
from .ledger import WC, Debt, Plan, State, run, EPS
from .shocks import ZERO
from . import operating_inputs as r3

CASES = ("cautious", "base", "optimistic")
SYMS = ("AAPL", "GOOG", "META", "MSFT")
PRICE = {"AAPL": 358.54, "GOOG": 272.44, "META": 628.96, "MSFT": 492.85}
# Frozen T2/R3 annual distribution proxy, not actual declared dividends. Verify via original holder PV identity below.
TAX = {
    "AAPL": (0.20, 0.17, 0.15),
    "GOOG": (0.23, 0.20, 0.18),
    "META": (0.22, 0.17, 0.15),
    "MSFT": (0.25, 0.20, 0.18),
}
OLD_MULT = {
    "AAPL": (14.4, 19.68, 25.5),
    "GOOG": (14, 19, 25),
    "META": (12, 17, 22),
    "MSFT": (13.5, 20, 26.24),
}
# Business beta proxies anchored to Jan26 US sector cash-adjusted unlevered beta: hardware 1.32, ad 1.01, computer services .96, system software 1.25.
# ERP is assumption (not an observed Nov26 ERP); target gross financing debt share is assumption.
BETA = {"AAPL": 1.18, "GOOG": 1.13, "META": 1.15, "MSFT": 1.25}
DV = {"AAPL": 0.05, "GOOG": 0.08, "META": 0.12, "MSFT": 0.10}
# near/mature incremental ROIC assumptions; not historical average ROIC.
NEAR = {
    "AAPL": (0.18, 0.30, 0.40),
    "GOOG": (0.10, 0.18, 0.26),
    "META": (0.09, 0.16, 0.24),
    "MSFT": (0.12, 0.20, 0.28),
}
MATURE = {
    "AAPL": (0.16, 0.24, 0.32),
    "GOOG": (0.10, 0.16, 0.22),
    "META": (0.09, 0.15, 0.21),
    "MSFT": (0.12, 0.18, 0.24),
}
# Mature D&A/revenue proxy only for gross capex illustration; D&A cancels from net reinvestment model.
DA_RATIO = {"AAPL": 0.025, "GOOG": 0.10, "META": 0.12, "MSFT": 0.12}
RF = 0.0494
ERP = (0.055, 0.045, 0.0375)
GS = (0.02, 0.03, 0.035)
KD = (0.065, 0.055, 0.05)


def wacc(s, n):
    i = CASES.index(n)
    d = DV[s]
    tax = TAX[s][i]
    beta = BETA[s] * (1 + (1 - tax) * d / (1 - d))
    ke = RF + beta * ERP[i]
    return (1 - d) * ke + d * KD[i] * (1 - tax), beta, ke


# AAPL actual 2026 balance-sheet narrow operating stock; vendor receivables included. Other assets/liabilities not classified.
APPLE_WC = WC(43.817, 14.541, 39.896, 82.252, 9.636)
APPLE_WC25 = WC(39.777, 5.718, 33.180, 69.860, 9.055)
MAT = [9.991, 9.3, 5.175, 4.956, 3.75]
LEASEPAY = [0.725, 0.069, 0.125, 0.056, 0.047]


def apple(n, wc_scale=1.0, shock=0.0, common=ZERO):
    i = CASES.index(n)
    a = r3.F["AAPL"][n]
    f = r3.FACT["AAPL"]
    p = r3.P["AAPL"][n]
    tax = TAX["AAPL"][i]
    rate = KD[i] + shock
    reserve = p["reserve"]
    # face 78.678, paper 1.997, finance lease 1.456. Coupon/timing proxies, not instrument-level terms. 9.5 hedge notional represented in tail as stress sensitivity only.
    debt = [Debt("AAPL:mat:" + str(y), v, 0.035, y) for y, v in enumerate(MAT, 1)] + [
        Debt("AAPL:tail", 45.506 - 9.5, 0.035, 6),
        Debt("AAPL:hedged-proxy", 9.5, 0.0, 6, kind="floating", spread=0.0),
        Debt("AAPL:paper", 1.997, 0.038, 1),
        Debt("AAPL:lease", 1.456, 0.036, 20, purpose="lease"),
    ]
    start = State(0, f["cash"], f["legal_shares"], APPLE_WC, tuple(debt))
    st = start
    plans = []
    inputs = []
    res = None
    cumulative = 1.0
    for j, row in enumerate(r3.forecast("AAPL", a)):
        y = j + 1
        g = a["growth"][j]
        cumulative *= (1 + g + common.growth[j]) / (1 + g)
        rev = row["revenue"] * cumulative
        ebit = rev * (row["margin"] + common.margin[j])
        sc = rev / f["rev"]
        wm = wc_scale * common.wc[j]
        wc = WC(
            APPLE_WC.ar * sc * wm,
            APPLE_WC.inventory * sc * wm,
            APPLE_WC.other_assets * sc * wm,
            APPLE_WC.ap * sc,
            APPLE_WC.other_liabilities * sc,
        )
        da = rev * p["da"]
        cap = rev * p["cap"][j] * (1 + common.overrun[j])
        sbc = rev * p["sbc"]
        vest = sbc * p["vest"]
        withheld = vest * p["withhold"]
        ref = f["price"] * (a["terminal"] / f["price"]) ** (y / 5)
        fcff = ebit * (1 - tax) + da - cap - (wc.value() - st.wc.value())
        div = f["div"] * st.shares
        # Residual R3 cash claim kept only as named conditional nonoperating expense, not WC. No debt prepayment at par unless due.
        other = p["other"][j]
        target = max(0.0, fcff + sbc - withheld - div - other) * p["bb"]
        lease = next((d for d in st.debts if d.purpose == "lease"), None)
        sched = (
            (
                (
                    lease.id,
                    min(
                        lease.principal,
                        max(0.0, LEASEPAY[j] - lease.principal * lease.rate),
                    ),
                ),
            )
            if lease
            else ()
        )
        plan = Plan(
            y,
            ebit,
            ebit * tax,
            da,
            sbc,
            0.0,
            wc,
            cap,
            other,
            vest / ref,
            withheld / ref,
            withheld,
            div,
            0.0,
            target,
            ref,
            reserve,
            0.035,
            tax,
            tax,
            max(0, ebit),
            0.04 + shock + common.rate[j],
            rate + common.rate[j],
            50.0 * common.capacity[j],
            35.0 * common.capacity[j],
            6,
            scheduled_principal=sched,
        )
        plans.append(plan)
        res = run(start, tuple(plans))
        inputs.append(
            dict(
                year=y,
                revenue=rev,
                ebit=ebit,
                da=da,
                capex=cap,
                lease_add=0.0,
                wc=wc.value(),
                fcff=fcff,
            )
        )
        if res.state is None:
            break
        st = res.state
    out = dict(
        symbol="AAPL",
        case=n,
        stress="NORMAL",
        status=res.status,
        years=len(res.rows),
        inputs=inputs,
        rows=res.rows,
        failure=res.failure,
        terminal_units_proxy=None,
        terminal_equity_diagnostic=None,
        annual_diagnostic=None,
        opening_wc=APPLE_WC.value(),
    )
    if res.state:
        equity = (
            inputs[-1]["ebit"] * OLD_MULT["AAPL"][i]
            + st.cash
            - reserve
            - sum(d.principal for d in st.debts)
        )
        out.update(
            terminal_units_proxy=st.shares,
            terminal_equity_diagnostic=equity,
            annual_diagnostic=((equity / st.shares + 5 * f["div"]) / f["price"]) ** 0.2
            - 1,
            terminal_diagnostic=equity / st.shares,
            cash=st.cash - reserve,
            debt=sum(d.principal for d in st.debts),
            lease=sum(d.principal for d in st.debts if d.purpose == "lease"),
        )
    return out


@dataclass(frozen=True)
class Tail:
    wacc: float
    g: float
    roic_near: float
    roic_mature: float
    years: int = 5
    floor_years: int = 4
    replacement_premium: float = 0.0
    margin_shift: float = 0.0


def tail(s, n, z, p=None):
    i = CASES.index(n)
    tax = TAX[s][i]
    k, beta, ke = wacc(s, n)
    p = p or Tail(k, GS[i], NEAR[s][i], MATURE[s][i])
    assert (
        p.wacc > p.g >= 0
        and p.roic_mature > p.g
        and p.roic_near > 0
        and p.years >= 1
        and p.floor_years >= 1
        and p.replacement_premium >= 0
    )
    if z["years"] != 5 or z["terminal_equity_diagnostic"] is None:
        return dict(
            symbol=s,
            case=n,
            stress=z["stress"],
            status=z["status"],
            reason="No terminal operating path after funding failure",
            annual=None,
            pv=None,
            multiple=None,
            rows=[],
        )
    y5 = z["inputs"][-1]
    y4 = z["inputs"][-2]
    r5 = y5["revenue"]
    e5 = y5["ebit"]
    margin = e5 / r5
    growth5 = r5 / y4["revenue"] - 1
    wc_ratio = y5["wc"] / r5
    da_ratio = y5["da"] / r5
    # All additions incl financed equipment as enterprise investment. Opening capex payables and asset cohorts not fully matched; Y5 floor is proxy.
    ni5 = y5["capex"] + y5.get("lease_add", 0.0) - y5["da"] + z["rows"][-1]["delta_wc"]
    fcff5 = y5["fcff"] - y5.get("lease_add", 0.0)
    # interpolate Y6–Y10 from Y5 growth, margin and incremental return to Y11 mature values.
    revenues = [r5]
    margins = [margin]
    roics = []
    das = []
    wcs = [y5["wc"]]
    for j in range(1, p.years + 2):
        f = min(1, j / (p.years + 1))
        g = growth5 + (p.g - growth5) * f
        revenues.append(revenues[-1] * (1 + g))
        margins.append(margin + p.margin_shift * f)
        roics.append(p.roic_near + (p.roic_mature - p.roic_near) * f)
        das.append(revenues[-1] * (da_ratio + (DA_RATIO[s] - da_ratio) * f))
        wcs.append(wc_ratio * revenues[-1])
    # terminal g is Y11 growth, year following Y11 grows by g as well. No release on declining profit is credited by default.
    nopat = [r * m * (1 - tax) for r, m in zip(revenues, margins)]
    rows = []
    ev = 0.0
    for j in range(1, p.years + 2):
        delta_wc = wcs[j] - wcs[j - 1]
        next_nopat = nopat[j + 1] if j <= p.years else nopat[j] * (1 + p.g)
        req = max(0.0, next_nopat - nopat[j]) / roics[j - 1]
        floor = max(0.0, ni5) * max(0.0, 1 - j / p.floor_years)
        maint = das[j - 1] * (1 + p.replacement_premium)
        # Replacement stress represents incremental loss of economic productive capacity beyond base D&A; not already inside base incremental ROIC.
        reinvest = max(req, floor, delta_wc, 0.0) + das[j - 1] * p.replacement_premium
        capex = das[j - 1] + reinvest - delta_wc
        fcff = nopat[j] - reinvest
        assert (
            capex >= maint - 1e-8
            and abs(fcff - (nopat[j] + das[j - 1] - capex - delta_wc)) < 1e-8
        )
        if j <= p.years:
            ev += fcff / (1 + p.wacc) ** j
        else:
            if fcff <= 0:
                return dict(
                    symbol=s,
                    case=n,
                    stress=z["stress"],
                    status="TERMINAL_ECONOMICS_INFEASIBLE",
                    annual=None,
                    pv=None,
                    multiple=None,
                    rows=rows,
                )
            tv = fcff / (p.wacc - p.g)
            ev += tv / (1 + p.wacc) ** p.years
        rows.append(
            dict(
                year=5 + j,
                revenue=revenues[j],
                ebit=revenues[j] * margins[j],
                nopat=nopat[j],
                growth=revenues[j] / revenues[j - 1] - 1,
                roic=roics[j - 1],
                da=das[j - 1],
                maintenance=maint,
                wc=wcs[j],
                delta_wc=delta_wc,
                capex=capex,
                reinvestment=reinvest,
                reinvestment_required=req,
                reinvestment_floor=floor,
                incremental_replacement=das[j - 1] * p.replacement_premium,
                fcff=fcff,
                discounted_fcff_at_y5=(
                    fcff / (1 + p.wacc) ** j if j <= p.years else None
                ),
            )
        )
    # exact delta-EV substitution; complex ownership remains frozen T2 proxy, not requalified. Y6+ FCFF uses SBC as economic cost, no addback/dilution in tail.
    old_mult = OLD_MULT[s][i]
    old_ev = e5 * old_mult
    kbridge = z["terminal_equity_diagnostic"] - old_ev
    equity = ev + kbridge
    shares = z["terminal_units_proxy"]
    price = PRICE[s]
    # Derive original-holder dividend from T2 actual terminal/annual output; avoids invented META distribution assumptions. AAPL fixed frozen div.
    d = (
        r3.FACT["AAPL"]["div"]
        if s == "AAPL"
        else ((1 + z["annual_diagnostic"]) ** 5 * price - z["terminal_diagnostic"]) / 5
    )
    terminal = equity / shares
    annual = ((terminal + 5 * d) / price) ** 0.2 - 1 if terminal + 5 * d > 0 else None
    pv = terminal / 1.1**5 + sum(d / 1.1**y for y in range(1, 6))
    steady = (1 - tax) * (1 + p.g) * (1 - p.g / p.roic_mature) / (p.wacc - p.g)
    return dict(
        symbol=s,
        case=n,
        stress=z["stress"],
        status="DIAGNOSTIC_ONLY",
        params=asdict(p),
        wacc=p.wacc,
        beta_proxy=beta,
        ke_proxy=ke,
        old_multiple=old_mult,
        multiple=ev / e5,
        steady_multiple=steady,
        ev5=ev,
        old_ev5=old_ev,
        ev_delta=ev - old_ev,
        bridge=kbridge,
        shares=shares,
        terminal=terminal,
        annual=annual,
        pv=pv,
        old_annual=z["annual_diagnostic"],
        dividend=d,
        fcff5_economic=fcff5,
        fcff5_yield=fcff5 / old_ev,
        net_investment5=ni5,
        y6_capex_ratio=rows[0]["capex"] / rows[0]["revenue"],
        y6_maintenance_ratio=rows[0]["maintenance"] / rows[0]["revenue"],
        y6_fcf_yield_old=rows[0]["fcff"] / old_ev,
        steady_fcf_yield=rows[-1]["fcff"] / tv,
        tail_pv_share=tv / (1 + p.wacc) ** p.years / ev,
        rows=rows,
    )


def reverse_wacc(s, n, z, p):
    # hold operating paths fixed; discount rate only. All current base tail FCFF positive.
    lo = p.g + 1e-5
    hi = 0.30
    target = OLD_MULT[s][CASES.index(n)]
    if not (
        tail(s, n, z, replace(p, wacc=lo))["multiple"]
        >= target
        >= tail(s, n, z, replace(p, wacc=hi))["multiple"]
    ):
        return None
    for _ in range(70):
        mid = (lo + hi) / 2
        if tail(s, n, z, replace(p, wacc=mid))["multiple"] > target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def diagnostics():
    """Signed T3 terminal grid, one-factor stresses and reverse WACC."""
    from itertools import product
    from .cloud import run_path

    grid, sensitivity, reverse = [], [], []
    for symbol in SYMS:
        stress = "HIGHER_MARKET_CAP" if symbol == "META" else "NORMAL"
        path = (
            apple("base")
            if symbol == "AAPL"
            else run_path(symbol, "base", stress=stress)
        )
        result = tail(symbol, "base", path)
        params = Tail(**result["params"])
        implied = reverse_wacc(symbol, "base", path, params)
        reverse.append(
            dict(
                symbol=symbol,
                stress=stress,
                candidate_wacc=params.wacc,
                implied_old_multiple_wacc=implied,
                old_multiple=result["old_multiple"],
                reproduced_multiple=(
                    tail(symbol, "base", path, replace(params, wacc=implied))[
                        "multiple"
                    ]
                    if implied is not None
                    else None
                ),
            )
        )
        for growth, roic, rate in product(
            (0.02, 0.03, 0.04), (0.12, 0.20, 0.30), (0.08, 0.095, 0.11)
        ):
            row = tail(
                symbol,
                "base",
                path,
                replace(params, g=growth, roic_mature=roic, wacc=rate),
            )
            grid.append(
                dict(
                    symbol=symbol,
                    source_stress=stress,
                    g=growth,
                    roic=roic,
                    wacc=rate,
                    steady_multiple=row["steady_multiple"],
                    fade_multiple=row["multiple"],
                    annual=row["annual"],
                    ev_relative_old=row["ev5"] / row["old_ev5"],
                    y6_capex_ratio=row["y6_capex_ratio"],
                    y6_fcf_yield_old=row["y6_fcf_yield_old"],
                )
            )
        for name, changes in {
            "BASE": {},
            "FADE_3Y": {"years": 3},
            "FADE_8Y": {"years": 8},
            "REPLACEMENT_PLUS20": {"replacement_premium": 0.2},
            "MARGIN_MINUS3PP": {"margin_shift": -0.03},
            "WACC_PLUS150BP": {"wacc": params.wacc + 0.015},
            "NO_CAPITAL_RIGIDITY": {"floor_years": 1},
            "HIGH_INCREMENTAL_ROIC": {"roic_near": 0.50, "roic_mature": 0.40},
        }.items():
            row = tail(symbol, "base", path, replace(params, **changes))
            sensitivity.append(
                dict(
                    symbol=symbol,
                    source_stress=stress,
                    test=name,
                    multiple=row["multiple"],
                    annual=row["annual"],
                    pv=row["pv"],
                    y6_capex_ratio=row["y6_capex_ratio"],
                )
            )
    return dict(grid=grid, sensitivity=sensitivity, reverse=reverse)
