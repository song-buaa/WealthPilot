"""Signed S3 v1.1 dual-channel research methods and nine common shocks."""

from dataclasses import asdict
import math
import itertools
from .shocks import Shock, ZERO
from . import cloud, economic_tail as tail, issuers as special

apple = tail

SYMS = ("AAPL", "GOOG", "MSFT", "NVDA", "META", "BRK.B", "TSLA", "ANT")
N = tail.CASES
PRICE = {**tail.PRICE, "NVDA": 150.49, "BRK.B": 581.76, "TSLA": 400.0, "ANT": 91.88}
DIV = {
    "AAPL": 1.08,
    "GOOG": 0.88,
    "MSFT": 3.92,
    "NVDA": 1.0,
    "META": 2.10,
    "BRK.B": 0.0,
    "TSLA": 0.0,
    "ANT": 0.0,
}
FULL = ("AAPL", "GOOG", "NVDA", "META", "BRK.B")
SCS = (
    "BASE",
    "MULTIPLE_COMPRESSION",
    "AI_SLOWDOWN",
    "AI_CYCLE",
    "RATE_CREDIT",
    "STAGFLATION_TRADE",
    "AI_RECOVERY",
    "RATE_RECOVERY",
    "STAGFLATION_RECOVERY",
)
RISK = {  # deliberately explicit, unverified long-run economic challenger assumptions
    "NVDA": {
        "k": (0.125, 0.11, 0.10),
        "near": (0.15, 0.30, 0.45),
        "mature": (0.12, 0.22, 0.30),
        "g": (0.02, 0.03, 0.035),
    },
    "BRK.B": {
        "k": (0.12, 0.105, 0.095),
        "near": (0.12, 0.18, 0.25),
        "mature": (0.10, 0.15, 0.20),
        "g": (0.02, 0.03, 0.035),
    },
    "ANT": {
        "k": (0.16, 0.14, 0.12),
        "g": (0.02, 0.03, 0.035),
        "fcf_growth": (0.05, 0.10, 0.15),
    },
}
# Growth/terminal operating margin shocks; all deltas are absolute percentage points.
AI = {
    "AAPL": (-0.01, -0.01),
    "GOOG": (-0.03, -0.04),
    "META": (-0.03, -0.05),
    "MSFT": (-0.05, -0.04),
    "NVDA": (-0.10, -0.10),
    "BRK.B": (-0.01, 0),
    "ANT": (-0.15, 0),
    "TSLA": (-0.02, -0.01),
}
STAG = {
    "AAPL": (-0.035, -0.03),
    "GOOG": (-0.025, -0.025),
    "META": (-0.035, -0.035),
    "MSFT": (-0.02, -0.02),
    "NVDA": (-0.05, -0.05),
    "BRK.B": (-0.02, 0),
    "ANT": (-0.07, 0),
    "TSLA": (-0.045, -0.02),
}
REC = (
    1.0,
    1.0,
    2 / 3,
    1 / 3,
    0.0,
)  # 2 years full shock then 3-year unwind; lost revenue level is NOT restored automatically
PERSIST = (1.0,) * 5


def shock(s, sc):
    if sc == "BASE":
        return ZERO
    if sc == "MULTIPLE_COMPRESSION":
        return Shock(multiple=0.8)
    rec = sc.endswith("RECOVERY")
    w = REC if rec else PERSIST
    kind = "AI" if sc.startswith("AI") else "RATE" if sc.startswith("RATE") else "STAG"
    g, m = AI[s] if kind == "AI" else STAG[s] if kind == "STAG" else (0.0, 0.0)
    ms = (
        0.8
        if kind == "RATE"
        else (
            0.85
            if kind == "STAG"
            else {
                "NVDA": 18 / 23,
                "GOOG": 16 / 19,
                "META": 14 / 17,
                "AAPL": 22 / 24,
                "BRK.B": 0.95,
                "MSFT": 0.8,
                "ANT": 0.8,
                "TSLA": 0.85,
            }[s]
        )
    )
    # Recovery ending valuation returns to baseline; cumulative lost earnings, prior financing and credit claims persist.
    mult = 1 + (ms - 1) * w[-1]
    rt = 0.02 if kind == "RATE" else 0.005 if kind == "STAG" else 0.0
    cuts = (
        (0.0, 0.0, 0.25, 0.35, 0.40) if kind == "AI" and s in cloud.SYMS else (0.0,) * 5
    )
    ov = 0.10 if kind == "STAG" else 0.0
    wc = 0.2 if kind in ("AI", "STAG") else 0.0
    capcut = 0.35 if kind == "RATE" else 0.15 if kind == "STAG" else 0.0
    return Shock(
        tuple(g * x for x in w),
        tuple(m * x for x in w),
        tuple(x * w[i] for i, x in enumerate(cuts)),
        tuple(ov * x for x in w),
        tuple(1 + wc * x for x in w),
        tuple(rt * x for x in w),
        tuple(1 - capcut * x for x in w),
        mult,
        (0.015 if kind == "RATE" else 0.01 if kind == "STAG" else 0.005) * w[-1],
        1 - (0.15 if kind == "AI" else 0.1 if kind == "STAG" else 0) * w[-1],
        0.0,
    )


def settle(term, s):
    if term is None or not math.isfinite(term) or term <= 0:
        return dict(terminal=None, wealth=None, annual=None, pv=None)
    d = DIV[s]
    w = term + 5 * d
    return dict(
        terminal=term,
        wealth=w,
        annual=(w / PRICE[s]) ** 0.2 - 1,
        pv=term / 1.1**5 + sum(d / 1.1**j for j in range(1, 6)),
    )


def fade_earnings(e5, g5, k, g, near, mature, years=5):
    # Normalized earnings cash reinvestment proxy; no separate financing income here.
    assert k > g >= 0 and near > 0 and mature > g and e5 > 0
    e = e5
    rows = []
    ev = 0.0
    for j in range(1, years + 2):
        f = j / (years + 1)
        growth = g5 + (g - g5) * f
        e *= 1 + growth
        nxt = (g5 + (g - g5) * (j + 1) / (years + 1)) if j <= years else g
        roic = near + (mature - near) * f
        req = max(0, e * nxt) / roic
        cf = e - req
        rows.append(
            dict(
                year=5 + j,
                earnings=e,
                growth=growth,
                incremental_return=roic,
                reinvestment=req,
                fcf=cf,
            )
        )
        if j <= years:
            ev += cf / (1 + k) ** j
        else:
            if cf <= 0:
                return None, rows
            ev += cf / (k - g) / (1 + k) ** years
    return ev, rows


def fade_fcf(f5, g5, k, g):
    # ANT existing FCF already includes capex: direct post-reinvestment FCF growth hypothesis, NOT a validated growth/ROIC closure.
    assert k > g >= 0 and f5 > 0
    f = f5
    v = 0.0
    rows = []
    for j in range(1, 7):
        gr = g5 + (g - g5) * j / 6
        f *= 1 + gr
        rows.append(dict(year=5 + j, fcf=f, growth=gr))
        v += f / (1 + k) ** j if j <= 5 else f / (k - g) / (1 + k) ** 5
    return v, rows


def terminal_warning(M, E):
    if M["annual"] is None:
        return "PRIMARY_PATH_UNAVAILABLE"
    if E["annual"] is None:
        return "ECONOMIC_CHALLENGE_UNAVAILABLE"
    if M["annual"] >= 0.1 and E["annual"] < 0.1:
        return "TERMINAL_ASSUMPTION_DEPENDENCE"
    return "NO_THRESHOLD_CONFLICT_NOT_A_QUALITY_PASS"


def scope(s):
    return (
        "FULL_CONDITIONAL_PRO_FORMA"
        if s == "ANT"
        else "BOUNDED" if s in ("MSFT", "TSLA") else "FULL_RANGE_CANDIDATE"
    )


def route(
    s, n="base", sc="BASE", alternative=None, *, joint_shock=None, issuer_options=None
):
    h = shock(s, sc) if joint_shock is None else joint_shock
    options = issuer_options or {}
    i = N.index(n)
    a = None
    ec = None
    tailrows = []
    econparams = {}
    mterm = None
    eterm = None
    if s in tail.SYMS:
        z = (
            apple.apple(n, common=h)
            if s == "AAPL"
            else cloud.run_path(
                s,
                n,
                stress=alternative or "NORMAL",
                common=h,
                asset_only_wc=joint_shock is not None,
            )
        )
        ledger = z["status"]
        failure = z.get("failure")
        rows = z["rows"]
        inputs = z["inputs"]
        a = z
        if z["terminal_equity_diagnostic"] is not None and z["years"] == 5:
            k, beta, ke = tail.wacc(s, n)
            p = tail.Tail(
                k + h.tail_rate,
                tail.GS[i],
                tail.NEAR[s][i] * h.tail_roic,
                tail.MATURE[s][i] * h.tail_roic,
                margin_shift=h.tail_margin,
            )
            old_ev = z["inputs"][-1]["ebit"] * tail.OLD_MULT[s][i]
            mterm = (z["terminal_equity_diagnostic"] + (h.multiple - 1) * old_ev) / z[
                "terminal_units_proxy"
            ]
            ec = tail.tail(s, n, z, p)
            eterm = ec.get("terminal")
            tailrows = ec.get("rows", [])
            econparams = asdict(p)
    else:
        if s == "NVDA":
            ng = list(special.r3.F[s][n]["growth"])
            growth = [g + d for g, d in zip(ng, h.growth)]
            m = special.r3.F[s][n]["margin"] + h.margin[-1]
            mult = special.r3.F[s][n]["multiple"] * h.multiple
            kw = {}
            if sc.startswith("AI"):
                if sc == "AI_CYCLE":
                    growth = [0.10, -0.15, -0.10, 0.08, 0.12]
                if sc == "AI_RECOVERY":
                    growth = [0.10, -0.15, 0.0, 0.12, 0.16]
                kw = dict(
                    guarantee_fraction=0.5,
                    supply_loss=0.12,
                    wc_factors=(1.2, 1.25, 0.9),
                    redeploy=0.5,
                    recovery=0.5,
                )
            elif sc.startswith("STAG"):
                kw = dict(
                    guarantee_fraction=0.35,
                    supply_loss=0.09,
                    wc_factors=(1.15, 1.2, 0.95),
                    redeploy=0.4,
                    recovery=0.6,
                )
            z = special.nvda(
                n,
                growth=growth,
                margin=m,
                multiple=mult,
                rate_path=h.rate,
                facility_cap=80 * min(h.capacity) if sc.startswith("RATE") else None,
                **(kw | options),
            )
            if z.get("terminal") is not None:
                r = RISK[s]
                k = r["k"][i] + h.tail_rate
                g = r["g"][i]
                near = r["near"][i] * h.tail_roic
                mat = r["mature"][i] * h.tail_roic
                e5 = z["rows"][-1]["earnings_proxy"]
                e4 = z["rows"][-2]["earnings_proxy"]
                g5 = max(-0.2, min(0.35, e5 / e4 - 1))
                ev, tailrows = fade_earnings(e5, g5, k, g, near, mat)
                eterm = (
                    (z["equity"] - z["operating_value"] + ev) / z["shares"]
                    if ev is not None
                    else None
                )
                econparams = dict(
                    k=k,
                    g=g,
                    near=near,
                    mature=mat,
                    g5=g5,
                    method="NORMALIZED_EARNINGS_REINVESTMENT_PROXY",
                    operating_value_e=ev,
                )
        elif s == "BRK.B":
            # Underwriting/rail/energy/other shocks differentiated. Rate effect on cash is a five-year average proxy, not annual curve.
            yearly = {
                key: tuple(x * coef for x in h.growth)
                for key, coef in zip(special.r1.E, (0.5, 1.0, 0.5, 1.0))
            }
            brk_options = dict(
                market_scale=(
                    0.85 if sc in ("RATE_CREDIT", "STAGFLATION_TRADE") else 1.0
                ),
                rate_shift=sum(h.rate) / 5 * 0.79,
            )
            z = special.brk(
                n,
                yearly_growth=yearly,
                multiple_scale=h.multiple,
                **(brk_options | options),
            )
            if z.get("terminal") is not None:
                r = RISK[s]
                k = r["k"][i] + h.tail_rate
                g = r["g"][i]
                near = r["near"][i] * h.tail_roic
                mat = r["mature"][i] * h.tail_roic
                parts = []
                for j, (key, e) in enumerate(zip(special.r1.E, z["segment_earnings"])):
                    g5 = float(special.r1.S[n]["g"][j]) + yearly[key][-1]
                    ev, rr = fade_earnings(e, g5, k, g, near, mat)
                    parts.append(ev)
                    tailrows.extend(dict(segment=key, **x) for x in rr)
                if all(x is not None for x in parts):
                    eterm = (z["equity"] - z["operating_value"] + sum(parts)) / z[
                        "shares"
                    ]
                econparams = dict(
                    k=k,
                    g=g,
                    near=near,
                    mature=mat,
                    method="SEGMENT_AFTER_TAX_EARNINGS_PROXY",
                    operating_value_e=(
                        sum(parts) if all(x is not None for x in parts) else None
                    ),
                )
        elif s == "ANT":
            kw = {}
            if sc.startswith("AI"):
                kw = dict(
                    front=0.2,
                    variable_front=0.2,
                    overlap_path=tuple(
                        float(x) - 0.12 * w
                        for x, w in zip(
                            special.r4.F[s]["cases"][n]["contract_overlap"],
                            REC if sc.endswith("RECOVERY") else PERSIST,
                        )
                    ),
                    variable_overlap=0.5,
                    tail_overlap=0.7,
                )
            elif sc.startswith("STAG"):
                kw = dict(
                    front=0.2,
                    variable_front=0.2,
                    variable_overlap=0.55,
                    tail_overlap=0.75,
                )
            # No unqualified external equity in ANY main path; separate alternatives available only as explicitly labeled tests.
            z = special.ant(
                n,
                growth_path=h.growth,
                multiple_scale=h.multiple,
                claim_discount_shift=(
                    h.tail_rate
                    if sc.startswith("RATE") or sc.startswith("STAG")
                    else 0.0
                ),
                **(kw | options),
            )
            if z.get("terminal") is not None:
                r = RISK[s]
                k = r["k"][i] + h.tail_rate
                g = r["g"][i]
                v, tailrows = fade_fcf(
                    z["normalized_terminal_fcf"], r["fcf_growth"][i] * h.tail_roic, k, g
                )
                eq = z["terminal_equity"] - z["operating_value"] + v
                eterm = min(
                    (eq - z["residual_principal"]) / z["shares"],
                    eq / (z["shares"] + z["residual_shares"]),
                )
                econparams = dict(
                    k=k,
                    g=g,
                    fcf_growth=r["fcf_growth"][i] * h.tail_roic,
                    method="FCF_GROWTH_PROXY_NOT_ROIC_CERTIFIED",
                    operating_value_e=v,
                )
        else:
            z = special.tsla(
                n,
                growth_path=h.growth,
                margin_shift=h.margin[-1],
                multiple_scale=h.multiple,
                funding_cost_path=h.rate,
                **(
                    dict(
                        fsd_scale=0.85 if sc.startswith("AI") else 1.0,
                        fleet_scale=0.8 if sc.startswith("AI") else 1.0,
                    )
                    | options
                ),
            )
        a = z
        ledger = z["status"]
        failure = z.get("failure")
        rows = z["rows"]
        inputs = []
        mterm = z.get("terminal")
    # no numeric result for failed or unsupported funding/terminal path
    M = settle(mterm, s)
    E = settle(eterm, s)
    M["status"] = "DIAGNOSTIC_ONLY" if M["annual"] is not None else ledger
    E["status"] = (
        "DIAGNOSTIC_ONLY"
        if E["annual"] is not None
        else (
            "BOUNDED_ECONOMIC_TAIL_NOT_CALIBRATED"
            if s == "TSLA" and M["annual"] is not None
            else ledger if M["annual"] is None else "TERMINAL_ECONOMICS_UNAVAILABLE"
        )
    )
    return dict(
        symbol=s,
        case=n,
        scenario=sc,
        alternative=alternative,
        scope=scope(s),
        quality=(
            "WARNING_PENDING_10Q"
            if s == "NVDA"
            else "PRO_FORMA_UNVERIFIED" if s == "ANT" else "NOT_REQUALIFIED"
        ),
        formal_rank=None,
        terminal_warning=terminal_warning(M, E),
        investment_action="NOT_AUTHORIZED",
        shock=asdict(h),
        ledger_status=ledger,
        failure=failure,
        M=M,
        E=E,
        rows=rows,
        inputs=inputs,
        tail_rows=tailrows,
        economic_params=econparams,
        adapter_details={k: v for k, v in a.items() if k not in ("rows", "inputs")},
        economic_tail_details=(
            {k: v for k, v in ec.items() if k != "rows"} if ec else None
        ),
    )


def pairs(common, channel):
    out = []
    for a, b in itertools.combinations(FULL, 2):
        diffs = {
            sc: (
                None
                if common[sc][a][channel]["annual"] is None
                or common[sc][b][channel]["annual"] is None
                else common[sc][a][channel]["annual"] - common[sc][b][channel]["annual"]
            )
            for sc in SCS
        }
        v = [x for x in diffs.values() if x is not None]
        rev = bool(v and min(v) < 0 < max(v))
        near = any(abs(x) <= 0.02 + 1e-12 for x in v)
        status = (
            "INCOMPLETE"
            if len(v) != len(diffs)
            else (
                "REVERSAL"
                if rev
                else "SENSITIVE_BAND" if near else "SAME_DIRECTION_TESTED"
            )
        )
        out.append(
            dict(
                channel=channel,
                a=a,
                b=b,
                coverage=len(v),
                total=len(diffs),
                status=status,
                observed_reversal=rev,
                observed_sensitive_band=near,
                **diffs,
            )
        )
    return out


def summary(triples, common, *, years=5):
    out = []
    for s in SYMS:
        for ch in ("M", "E"):
            t = triples[s]
            b = t["base"][ch]
            c = t["cautious"][ch]
            o = t["optimistic"][ch]
            h = b["wealth"] / 1.1 ** years if b["wealth"] is not None else None
            d = c["wealth"] / 0.9 if c["wealth"] is not None else None
            vals = [
                common[k][s][ch]["annual"]
                for k in SCS
                if k != "BASE" and common[k][s][ch]["annual"] is not None
            ]
            out.append(
                dict(
                    symbol=s,
                    channel=ch,
                    scope=scope(s),
                    quality=t["base"]["quality"],
                    price=PRICE[s],
                    cautious=c["annual"],
                    base=b["annual"],
                    optimistic=o["annual"],
                    pv=b["pv"],
                    hurdle_price=h,
                    downside_price=d,
                    dual_price=min(h, d) if h is not None and d is not None else None,
                    cautious_cumulative=(
                        c["wealth"] / PRICE[s] - 1 if c["wealth"] is not None else None
                    ),
                    base_gate=None if b["annual"] is None else b["annual"] >= 0.1,
                    downside_gate=(
                        None
                        if c["wealth"] is None
                        else c["wealth"] / PRICE[s] - 1 >= -0.1
                    ),
                    worst_tested=min(vals) if vals else None,
                    stress_coverage=len(vals),
                    stress_total=len(SCS) - 1,
                    terminal_warning=t["base"]["terminal_warning"],
                    formal_rank=None,
                )
            )
    return out


def evaluate():
    if not __debug__:
        raise RuntimeError("S3 v1.1 requires invariant checks")
    triples = {symbol: {case: route(symbol, case) for case in N} for symbol in SYMS}
    common = {
        scenario: {symbol: route(symbol, "base", scenario) for symbol in SYMS}
        for scenario in SCS
    }
    alternatives = [
        route("META", "base", alternative=name)
        for name in ("HIGHER_MARKET_CAP", "ELASTIC_RESPONSE")
    ]
    return dict(
        triples=triples,
        common=common,
        alternatives=alternatives,
        summary=summary(triples, common),
        pairs=pairs(common, "M") + pairs(common, "E"),
        terminal_diagnostics=tail.diagnostics(),
    )
