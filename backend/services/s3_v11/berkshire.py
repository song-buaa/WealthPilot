"""S3 v1.1 Berkshire operating and financial value components. USD billions, shares billions.
Replays v1.0 on its frozen basis and computes controlled B1 cash allocation
and B2 financial-income extension. All scenario assumptions are explicit.
"""

from decimal import Decimal as D, localcontext
from math import prod

D0 = D(0)
ONE = D(1)
P = D("581.76")
SH = D("2.124519594")
H = D(".10")
E = {
    k: D(v)
    for k, v in zip(
        ("insurance", "rail", "energy", "other"), ("6.361", "6.011", "4.308", "15.081")
    )
}
DA = {
    k: D(v) for k, v in zip(E, (".425", "2.796", "4.317", "6.084"))
}  # rail uses LLC cash-flow statement
CAP = {k: D(v) for k, v in zip(E, (".151", "3.891", "10.596", "7.702"))}
# original v1.0 parameters, exact units USD bn, JPY bn
S = {
    "cautious": dict(
        g=["0", ".01", ".02", ".02"],
        pe=["9", "13", "12", "12"],
        market=".85",
        tax=".26",
        r=".015",
        fixed=".95",
        float="1.12",
        reg=".30",
        outside=".65",
        fx=".0075",
        yen=".15",
        eqmethod=".65",
        costpe="16",
        othercash=["-.30", "-.08", "-.15", "-.15"],
        capex_scale=["1.10", "1.10", "1", "1.10"],
        bhe_capex="12",
        bhe_capex_growth=".05",
        up_rail=".75",
        up_other=".50",
        dividend_factor=".75",
        dividend_tax=".22",
        bond_coupon=".02",
    ),
    "base": dict(
        g=[".04", ".045", ".055", ".055"],
        pe=["13", "17", "16", "16"],
        market="1.18",
        tax=".24",
        r=".03",
        fixed="1",
        float="1",
        reg=".20",
        outside=".83",
        fx=".0067",
        yen=".55",
        eqmethod=".85",
        costpe="18",
        othercash=["-.10", "0", "0", "-.075"],
        capex_scale=["1", "1", "1", "1"],
        bhe_capex="11.221",
        bhe_capex_growth=".03",
        up_rail=".90",
        up_other=".70",
        dividend_factor="1",
        dividend_tax=".18",
        bond_coupon=".03",
    ),
    "optimistic": dict(
        g=[".065", ".07", ".08", ".08"],
        pe=["16", "21", "20", "21"],
        market="1.50",
        tax=".22",
        r=".04",
        fixed="1.05",
        float=".93",
        reg=".12",
        outside=".94",
        fx=".0060",
        yen=".90",
        eqmethod="1.15",
        costpe="21",
        othercash=["0", ".03", ".10", "0"],
        capex_scale=["1", ".95", "1", ".95"],
        bhe_capex="11.221",
        bhe_capex_growth=".03",
        up_rail=".95",
        up_other=".85",
        dividend_factor="1.10",
        dividend_tax=".17",
        bond_coupon=".04",
    ),
}


def _val(
    name, mode="B1", buyback="0", buyprice="500", overrides=None, yearly_growth=None
):
    raw = dict(S[name])
    raw.update(overrides or {})
    s = {k: [D(x) for x in v] if isinstance(v, list) else D(v) for k, v in raw.items()}
    g = dict(zip(E, s["g"]))
    pe = dict(zip(E, s["pe"]))
    idx = lambda k, t: prod(
        ONE + g[k] + (D(str(yearly_growth[k][j])) if yearly_growth else D0)
        for j in range(t)
    )
    adj = dict(zip(E, s["othercash"]))
    scale = dict(zip(E, s["capex_scale"]))
    # v1.0 exact terminal bridge, no assumptions altered
    gross = D("335.515") * s["market"]
    sec = gross - max(D0, gross - D("108.462")) * s["tax"]
    ins_sec = sec * D("333.359") / D("335.515")
    IC0 = D("230.941") - D("15.4")
    OC0 = D("372.769") - D("20.489") - IC0
    reserve = OC0 * (ONE - s["outside"])
    r = s["r"]
    yen_debt = D("182.3") * s["fx"]
    opening_ins = (
        IC0 * (ONE + r) ** 5
        + ins_sec
        + D("16.933") * s["fixed"]
        - D("178.5") * s["float"]
    )
    opening_out = (
        (OC0 - reserve) * (ONE + r) ** 5 - D("20.4") - yen_debt * (ONE - s["yen"])
    )
    outside_assets = (
        sec
        - ins_sec
        + (D("17.082") - D("16.933")) * s["fixed"]
        + (D("22.055") + D(".460")) * s["eqmethod"]
    )
    term_cost = D(".134") * s["costpe"]
    op = sum(E[k] * idx(k, 5) * pe[k] for k in E)
    a_equity = (
        op + opening_ins * (ONE - s["reg"]) + opening_out + outside_assets - term_cost
    )
    I = O = Parent = D0
    shares = SH
    records = []
    total = {k: D0 for k in E}
    total_buy = D0
    # debt coupons are an explicit extension, only B2, not part of the controlled B1
    parent_coupon_pre = (
        D("1.048") * D(".045") + D("4.056") * D(".014") + D("15.341") * D(".014")
    )
    yen_coupon_jpy = sum(
        D(a) * D(b)
        for a, b in [
            ("92", ".02624"),
            ("57.3", ".03007"),
            ("16.1", ".03313"),
            ("2.7", ".03661"),
            ("14.2", ".04571"),
        ]
    )
    annual_coupon = (parent_coupon_pre + yen_coupon_jpy * s["fx"]) * (ONE - D(".21"))
    annual_dividend = D("5.061") * s["dividend_factor"] * (ONE - s["dividend_tax"])
    annual_bond = (
        D("16.933") * s["bond_coupon"]
    )  # sensitivity net coupon, NOT observed coupon
    if mode == "A":
        return dict(
            equity=a_equity,
            price=a_equity / SH,
            pv=a_equity / SH / (ONE + H) ** 5,
            cagr=(a_equity / SH / P) ** (ONE / 5) - ONE,
            rows=[],
        )
    for t in range(1, 6):
        row = {"year": t}
        fc = {}
        previous_incremental_cash = I + O + Parent
        for k in E:
            ni = E[k] * idx(k, t)
            da = DA[k] * idx(k, t)
            cap = (
                CAP[k] * idx(k, t) * scale[k]
                if k != "energy"
                else s["bhe_capex"] * (ONE + s["bhe_capex_growth"]) ** (t - 1)
            )
            other = ni * adj[k]
            fc[k] = ni + da - cap + other
            total[k] += fc[k]
            for field, value in [
                ("ni", ni),
                ("da", da),
                ("capex", cap),
                ("other_cash", other),
                ("fcfe", fc[k]),
            ]:
                row[k + "_" + field] = value
        # retain underwriting cash inside insurer; no incremental float assumed;
        # B1: identical investment returns to A. B2: explicit dividends, bond coupons, parent cash costs.
        ins_income = annual_dividend + annual_bond if mode == "B2" else D0
        cost = D(".134") + annual_coupon if mode == "B2" else D0
        rail_up = max(D0, fc["rail"]) * s["up_rail"]
        other_up = max(D0, fc["other"]) * s["up_other"]
        # negative segment FCF financed by parent, no net new debt; positive BHE remains local.
        support = sum(max(D0, -fc[k]) for k in ("rail", "energy", "other"))
        local = (
            max(D0, fc["rail"])
            - rail_up
            + max(D0, fc["other"])
            - other_up
            + max(D0, fc["energy"])
        )
        I = I * (ONE + r) + fc["insurance"] + ins_income
        O = O * (ONE + r) + local
        Parent = Parent * (ONE + r) + rail_up + other_up - support - cost
        # Hypothetical buyback stress (no forecast); cap by generated parent cash.
        buy = min(D(buyback), max(D0, Parent))
        Parent -= buy
        shares -= buy / D(buyprice)
        total_buy += buy
        assert shares > 0
        cash_residual = (I + O + Parent) - (
            previous_incremental_cash * (ONE + r)
            + sum(fc.values())
            + ins_income
            - cost
            - buy
        )
        assert abs(cash_residual) < D("1e-25")
        row["cash_conservation_residual"] = cash_residual
        row.update(
            ins_investment_cash=ins_income,
            parent_cash_cost=cost,
            rail_up=rail_up,
            other_up=other_up,
            parent_support=support,
            local_retained=local,
            buyback=buy,
            ins_delta=I,
            outside_local_delta=O,
            parent_delta=Parent,
            shares=shares,
        )
        records.append(row)
    # apply original regulatory risk discount to expanded insurance net assets, not to outside operating reserve twice.
    ins_end = opening_ins + I
    equity = (
        op
        + ins_end
        - max(D0, ins_end) * s["reg"]
        + opening_out
        + O
        + Parent
        + outside_assets
        - term_cost
    )
    # signed bridge: all interim cash surplus and funding deficits flow into equity exactly once
    assert abs(equity - (a_equity + I * (ONE - s["reg"]) + O + Parent)) < D("1e-20")
    return dict(
        equity=equity,
        price=equity / shares,
        pv=equity / shares / (ONE + H) ** 5,
        cagr=(equity / shares / P) ** (ONE / 5) - ONE,
        rows=records,
        total_fcfe=total,
        insurance_delta=I,
        outside_delta=O + Parent,
        parent_delta=Parent,
        shares=shares,
        buyback=total_buy,
        dividend_income=annual_dividend,
        bond_income=annual_bond,
        parent_coupon=annual_coupon,
        op=op,
        old_equity=a_equity,
    )


def val(
    name, mode="B1", buyback="0", buyprice="500", overrides=None, yearly_growth=None
):
    with localcontext() as ctx:
        ctx.prec = 32
        return _val(name, mode, buyback, buyprice, overrides, yearly_growth)
