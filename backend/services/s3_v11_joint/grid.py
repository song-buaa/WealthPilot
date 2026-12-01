"""Signed four-axis sensitivity. The levels are diagnostics, without probabilities."""

from itertools import product

from backend.services.s3_v11 import model
from backend.services.s3_v11.shocks import Shock

VERSION = "S3_V11_JOINT_SENSITIVITY_V1"
LEVELS = (-1, 0, 1)
CENTER = (0, 0, 0, 0)
AXES = "ABCD"
CLOUDS = ("AAPL", "GOOG", "META", "MSFT")
OPERATING = {
    "AAPL": (0.02, 0.02),
    "GOOG": (0.03, 0.03),
    "META": (0.03, 0.04),
    "MSFT": (0.03, 0.03),
    "NVDA": (0.05, 0.05),
    "BRK.B": (0.01, 0),
    "ANT": (0.05, 0),
    "TSLA": (0.03, 0.01),
}
TARGETS = tuple((s, None) for s in model.SYMS) + (
    ("META", "HIGHER_MARKET_CAP"),
    ("META", "ELASTIC_RESPONSE"),
)


def parameters(symbol, levels):
    a, b, c, d = levels
    growth, margin = OPERATING[symbol]
    wc, capex, rate, capacity = 1.0, 0.0, 0.0, 1.0
    options = {}
    if symbol in CLOUDS:
        wc, capex = {-1: (1.20, 0.10), 0: (1.0, 0.0), 1: (0.90, 0.0)}[b]
        rate, capacity = {-1: (0.02, 0.65), 0: (0.0, 1.0), 1: (-0.01, 1.0)}[c]
    elif symbol == "NVDA":
        options.update(
            wc_factors={-1: (1.20, 1.25, 0.90), 0: (1, 1, 1), 1: (0.90, 0.90, 1.05)}[b]
        )
        guarantee, mismatch, reinvest, recovery = {
            -1: (0.50, 0.12, 0.50, 0.50),
            0: (0.15, 0.03, 0.25, 0.75),
            1: (0.0, 0.0, 0.0, 1.0),
        }[c]
        options.update(
            guarantee_fraction=guarantee,
            supply_loss=mismatch,
            redeploy=reinvest,
            recovery=recovery,
        )
    elif symbol == "BRK.B":
        bond_coupon = {-1: 0.0, 0: 0.03, 1: 0.04}[b]
        market_scale, reg_new = {-1: (0.85, 0.30), 0: (1.0, 0.20), 1: (1.10, 0.10)}[c]
        options.update(
            coupon=bond_coupon,
            rate_shift=b * 0.01,
            market_scale=market_scale,
            reg_new=reg_new,
        )
    elif symbol == "ANT":
        front = {-1: 0.40, 0: 0.0, 1: 0.20}[b]
        overlap_delta, variable_overlap, tail_overlap = {
            -1: (-0.10, 0.50, 0.70),
            0: (0.0, 0.75, 0.87),
            1: (0.05, 0.90, 0.95),
        }[c]
        overlap_path = tuple(
            min(1.0, max(0.0, float(ratio) + overlap_delta))
            for ratio in model.special.r4.F["ANT"]["cases"]["base"]["contract_overlap"]
        )
        options.update(
            front=front,
            variable_front=front,
            overlap_path=overlap_path,
            variable_overlap=variable_overlap,
            tail_overlap=tail_overlap,
        )
    else:
        fsd, fleet = {-1: (0.85, 0.80), 0: (1.0, 1.0), 1: (1.15, 1.20)}[b]
        rate, space = {-1: (0.02, 0.50), 0: (0.0, 0.75), 1: (-0.01, 1.0)}[c]
        options.update(fsd_scale=fsd, fleet_scale=fleet, spacex_recovery=space)
    return (
        Shock(
            growth=(a * growth,) * 5,
            margin=(a * margin,) * 5,
            overrun=(capex,) * 5,
            wc=(wc,) * 5,
            rate=(rate,) * 5,
            capacity=(capacity,) * 5,
            multiple=1 + d * 0.20,
            tail_rate=d * -0.015 if d else 0.0,
        ),
        options,
    )


def run_one(symbol, alternative, levels):
    if (
        (symbol, alternative) not in TARGETS
        or len(levels) != 4
        or any(type(level) is not int or level not in LEVELS for level in levels)
    ):
        raise ValueError("INVALID_SIGNED_JOINT_GRID_COORDINATE")
    shock, options = parameters(symbol, levels)
    path = model.route(
        symbol, alternative=alternative, joint_shock=shock, issuer_options=options
    )
    return dict(
        combination_id=":".join(
            (
                symbol,
                alternative or "NORMAL",
                *(f"{axis}{level:+d}" for axis, level in zip(AXES, levels)),
            )
        ),
        levels=dict(zip(AXES, levels)),
        issuer_overrides=options,
        path=path,
    )


def summarize(rows, channel):
    by_levels = {tuple(row["levels"][axis] for axis in AXES): row for row in rows}
    valid = [row for row in rows if row["path"][channel]["annual"] is not None]
    ranges = {}
    for metric in ("annual", "pv"):
        ordered = sorted(
            valid, key=lambda r: (r["path"][channel][metric], r["combination_id"])
        )
        ranges[metric] = (
            [
                dict(
                    value=row["path"][channel][metric],
                    combination_id=row["combination_id"],
                )
                for row in (ordered[0], ordered[-1])
            ]
            if ordered
            else None
        )
    impacts = {}
    for i, axis in enumerate(AXES):
        moves = []
        availability_changes = 0
        for key, row in by_levels.items():
            if key[i] != 0:
                continue
            anchor = row["path"][channel]["annual"]
            for treatment in (-1, 1):
                other = by_levels[key[:i] + (treatment,) + key[i + 1 :]]
                value = other["path"][channel]["annual"]
                if (anchor is None) != (value is None):
                    availability_changes += 1
                if anchor is not None and value is not None:
                    moves.append(
                        dict(
                            annual_delta=value - anchor,
                            center=row["combination_id"],
                            treatment=other["combination_id"],
                        )
                    )
        impacts[axis] = dict(
            compared=len(moves),
            availability_changes=availability_changes,
            largest_change=max(
                moves, key=lambda m: abs(m["annual_delta"]), default=None
            ),
        )
    most_sensitive = max(
        (axis for axis, info in impacts.items() if info["largest_change"] is not None),
        key=lambda axis: abs(impacts[axis]["largest_change"]["annual_delta"]),
        default=None,
    )
    return dict(
        total=len(rows),
        valid=len(valid),
        ranges=ranges,
        hurdle_pass=sum(row["path"][channel]["annual"] >= 0.10 for row in valid),
        axis_impacts=impacts,
        most_sensitive_axis=most_sensitive,
    )


def evaluate():
    if not __debug__:
        raise RuntimeError("S3 v1.1 requires invariant checks")
    groups = []
    for symbol, alternative in TARGETS:
        rows = [
            run_one(symbol, alternative, combo) for combo in product(LEVELS, repeat=4)
        ]
        groups.append(
            dict(
                symbol=symbol,
                alternative=alternative,
                rows=rows,
                channels={channel: summarize(rows, channel) for channel in ("M", "E")},
            )
        )
    return dict(
        version=VERSION,
        path_count=sum(len(group["rows"]) for group in groups),
        groups=groups,
        formal_rank=None,
        investment_action="NOT_AUTHORIZED",
        provider_calls=0,
        valuation_llm_calls=0,
        full_l1_calls=0,
    )
