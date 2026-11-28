"""Signed operating anchors and legacy reference price paths."""

import json
from .inputs import BOOK

F = json.loads((BOOK / "operating.json").read_text())

FACT = {
    "AAPL": dict(
        rev=478.834,
        ebit=158.063,
        eps=8.97,
        ni=132.175,
        shares=132.175 / 8.97,
        legal_shares=14.532259,
        cfo=145.097,
        da=13.423,
        sbc=13.789,
        capex=9.041,
        lease_principal=0,
        cash=136.935,
        debt=80.111,
        lease=0,
        div=1.08,
        price=358.54,
        buyback=86.390,
        div_paid=15.721,
        employee_tax=6.793,
    ),
    "MSFT": dict(
        rev=346.445,
        ebit=163.191,
        eps=18.04,
        ni=134.375,
        shares=134.375 / 18.04,
        legal_shares=7.427,
        cfo=182.935 + 58 - 45.057,
        da=38.534 + 11.744 - 8.147,
        dep=34.3 + 11.1 - 7.1,
        sbc=12.405 + 3.134 - 2.983,
        capex=115.948 + 39.367 - 19.394,
        lease_principal=3.101 + 1 - 0.639,
        cash=64.509,
        debt=4.391 + 31.090,
        lease=70.973,
        div=3.92,
        price=492.85,
        buyback=22.271 + 4.379 - 5.650,
        div_paid=26.445 + 6.757 - 6.169,
        employee_tax=None,
    ),
    "NVDA": dict(
        rev=361.808,
        ebit=239.090,
        eps=9.31,
        shares=24.186,
        legal_shares=None,
        cfo=122.675 + 36.190,
        da=3.378 + 0.811,
        sbc=6.042 + 1.633,
        capex=8.856 + 1.284,
        lease_principal=0.147 + 0.004,
        cash=53.512 - 3.471,
        debt=32.371,
        lease=0,
        div=1.0,
        price=150.49,
        buyback=61.166 + 3.815,
        div_paid=12.316 + 0.243,
        employee_tax=6.238 + 2.139,
    ),
}

P = {
    "AAPL": {
        "cautious": dict(
            cap=[0.030, 0.030, 0.029, 0.028, 0.028],
            wc=[0.045, 0.04, 0.035, 0.035, 0.03],
            da=0.027,
            sbc=0.032,
            vest=1.3,
            withhold=0.35,
            bb=0.40,
            reserve=35,
            other=[8, 8, 8, 8, 8],
            limit=50,
            rate=0.05,
            yield_rate=0.025,
        ),
        "base": dict(
            cap=[0.024, 0.024, 0.023, 0.022, 0.022],
            wc=[0.03, 0.028, 0.025, 0.025, 0.025],
            da=0.028,
            sbc=0.029,
            vest=1.4,
            withhold=0.35,
            bb=0.65,
            reserve=30,
            other=[5, 5, 5, 5, 5],
            limit=50,
            rate=0.045,
            yield_rate=0.03,
        ),
        "optimistic": dict(
            cap=[0.023, 0.022, 0.021, 0.020, 0.020],
            wc=[0.025, 0.02, 0.02, 0.015, 0.015],
            da=0.028,
            sbc=0.027,
            vest=1.5,
            withhold=0.35,
            bb=0.75,
            reserve=25,
            other=[4, 4, 4, 4, 4],
            limit=50,
            rate=0.04,
            yield_rate=0.035,
        ),
    },
    "MSFT": {
        "cautious": dict(
            cap=[190, 195, 185, 170, 155],
            wc=[0.035, 0.03, 0.025, 0.02, 0.02],
            sbc=0.042,
            vest=1.1,
            withhold=0.30,
            bb=0.20,
            reserve=30,
            other=[20, 18, 16, 14, 12],
            lease_draw=[30, 35, 35, 30, 25],
            lease_pay=[6, 8, 10, 12, 14],
            limit=180,
            rate=0.06,
            yield_rate=0.025,
            life=8,
        ),
        "base": dict(
            cap=[175, 185, 180, 165, 150],
            wc=[0.015, 0.015, 0.01, 0.01, 0.01],
            sbc=0.036,
            vest=1.15,
            withhold=0.30,
            bb=0.35,
            reserve=25,
            other=[15, 12, 10, 8, 8],
            lease_draw=[30, 35, 30, 25, 20],
            lease_pay=[5, 7, 9, 11, 13],
            limit=150,
            rate=0.05,
            yield_rate=0.03,
            life=8,
        ),
        "optimistic": dict(
            cap=[185, 200, 200, 185, 170],
            wc=[0.01, 0.005, 0.005, 0, 0],
            sbc=0.034,
            vest=1.2,
            withhold=0.30,
            bb=0.45,
            reserve=20,
            other=[12, 10, 8, 6, 6],
            lease_draw=[35, 40, 40, 35, 30],
            lease_pay=[5, 8, 11, 14, 17],
            limit=150,
            rate=0.045,
            yield_rate=0.035,
            life=8,
        ),
    },
    "NVDA": {
        "cautious": dict(
            cap=[0.05, 0.05, 0.05, 0.045, 0.04],
            wc=[0.16, 0.15, 0.13, 0.11, 0.10],
            da=0.014,
            sbc=0.025,
            vest=2.0,
            withhold=0.45,
            bb=0.25,
            other=[0] * 5,
            limit=100,
            rate=0.055,
            yield_rate=0.025,
            supply_loss=0.12,
        ),
        "base": dict(
            cap=[0.045, 0.045, 0.04, 0.04, 0.035],
            wc=[0.14, 0.12, 0.10, 0.08, 0.065],
            da=0.013,
            sbc=0.021,
            vest=2.0,
            withhold=0.45,
            bb=0.40,
            other=[0] * 5,
            limit=80,
            rate=0.045,
            yield_rate=0.03,
            supply_loss=0.03,
        ),
        "optimistic": dict(
            cap=[0.04, 0.04, 0.035, 0.035, 0.03],
            wc=[0.15, 0.12, 0.10, 0.08, 0.065],
            da=0.013,
            sbc=0.019,
            vest=2.0,
            withhold=0.45,
            bb=0.50,
            other=[0] * 5,
            limit=80,
            rate=0.04,
            yield_rate=0.035,
            supply_loss=0,
        ),
    },
}


def forecast(s, a):
    f = FACT[s]
    g = a["growth"]
    shares = f["shares"]
    rows = []
    ri = 1.0
    for i, v in enumerate(g, 1):
        ri *= 1 + v
        rel = (1 + a["drift"]) ** i
        margin = f["ebit"] / f["rev"] + (a["margin"] - f["ebit"] / f["rev"]) * i / 5
        if s == "NVDA":
            tax = a["ref_tax"] + (a["tax"] - a["ref_tax"]) * i / 5
            e = (
                a["normalized_eps"]
                * ri
                * margin
                / (f["ebit"] / f["rev"])
                * (1 - tax)
                / (1 - a["ref_tax"])
                * (1 + (a["conv"] - 1) * i / 5)
            )
        else:
            c = a["conv0"] + (a["conv"] - a["conv0"]) * i / 5
            e = f["eps"] * ri * margin / (f["ebit"] / f["rev"]) * c / a["conv0"]
        rows.append(
            dict(
                year=i,
                revenue=f["rev"] * ri,
                margin=margin,
                earnings=e * shares,
                shares=shares * rel,
                eps=e / rel,
            )
        )
    return rows


def old(s, n):
    f = FACT[s]
    a = F[s][n]
    rows = forecast(s, a)
    terminal = rows[-1]["eps"] * a["multiple"]
    if s == "NVDA":
        terminal += (a["assets"] - a["claims"]) / rows[-1]["shares"]
    assert abs(terminal - a["terminal"]) < 0.00001, (s, n, terminal, a["terminal"])
    pv = terminal / 1.1**5 + sum(f["div"] / 1.1**i for i in range(1, 6))
    ret = ((terminal + 5 * f["div"]) / f["price"]) ** 0.2 - 1
    assert abs(pv - a["pv"]) < 0.00001 and abs(ret - a["annual"]) < 1e-7
    return dict(rows=rows, terminal=terminal, pv=pv, annual=ret)
