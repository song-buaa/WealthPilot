"""S2: consume the frozen S8 R3.6 detector, never an externally supplied signal.

Private planning only. An isolated plan does not grant a broker capability.
"""
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from hashlib import sha256
import json
from pathlib import Path

from backend.services.investment_policy.short_direction import short_eligibility
from .m6_earn import buy_redemption, idle_subscription
from .m6_monthly import net_principal
from .spot_sizing import fingerprint, floor_units, number

D = Decimal
HOUR = 3_600_000
POOL = frozenset("ALGO ATOM DOGE ENA ETH HBAR HYPE INJ KAS LINK QNT RENDER SOL TAO VIRTUAL WLD XLM XMR XRP ZEC".split())
DETECTOR = "49ea8545c55802a6008e3fc626fca868035b449c06eb6f44fdb57010e1005448"
PARAMETERS = "f64c52d7d5847eb97663059e3643881f74fd1f7531fc57a598488bba9c9f8343"
METHOD = fingerprint(["S2-Astar-B-v1", DETECTOR, PARAMETERS, sorted(POOL),
                      "0.005", "0.25", "0.90", "0.0014", 4, 1, "ISOLATED"])


SHARED_PREVIEW = "R07_SHARED_READ_ONLY"
SHARED_METHOD = fingerprint([METHOD, SHARED_PREVIEW, "1.00", "FLOOR_AFTER_COST"])
MANUAL_PREFUND = "MANUAL_PREFUND"
MANUAL_PREFUND_CAP = D("105")
MANUAL_PREFUND_SOURCE = "MANUAL_PREFUNDED_UM_USDT"
ORDER_OPERATIONS = ("OPEN_SHORT", "PROTECT", "CANCEL_OWN", "CLOSE_SHORT")


@dataclass(frozen=True)
class Plan:
    asset: str
    sample_id: str
    decision: int
    entry: str
    stop: str
    take: str
    prefix: str
    observed: int

    @property
    def expiry(self):
        return self.decision + 24*HOUR


def observe(detector, asset, bars, *, decision, observed):
    """Consume an internally imported, hash-pinned detector and its actual paper clock."""
    path = Path(detector.__file__)
    if (sha256(path.read_bytes()).hexdigest() != DETECTOR
            or sha256(path.with_name("parameters.json").read_bytes()).hexdigest() != PARAMETERS
            or set(detector.ASSETS) != POOL | {"BTC"}):
        raise ValueError("S2_METHOD_CHANGED")
    if (asset not in POOL | {"BTC"} or type(decision) is not int or type(observed) is not int
            or not bars or decision % HOUR or bars[-1]["t"]+HOUR != decision):
        raise ValueError("S2_UNKNOWN_SOURCE_OR_CLOCK")
    if not decision+120000 <= observed < decision+180000:
        raise ValueError("S2_LATE_OR_EARLY_PUBLICATION")
    detector.validate(bars, 721)
    detector.indicator_points(bars[-600:])[599]
    if not detector.raw_plans(asset, bars[-600:]) or asset == "BTC":
        return None
    atr = detector.features(bars)[0]
    row = detector.standard(asset, decision, bars[-1]["close"], atr, detector.key(asset, decision, "Astar"))
    if not row:
        return None
    return Plan(asset, row["id"], decision, str(row["entry"]), str(row["stop"]),
                str(row["take"]), detector.digest(bars), observed)


def eligibility(spec, config, *, hedge, multi_asset, authorized):
    """Keep market eligibility separate from the account settings and the PO grant."""
    if (spec.get("contract") != "PERPETUAL" or spec.get("status") != "TRADING"
            or spec.get("margin") != "USDT" or spec.get("quote") != "USDT"
            or not {"LIMIT", "STOP_MARKET", "TAKE_PROFIT_MARKET", "MARKET"} <= set(spec.get("order_types", ()))):
        return "CONTRACT_UNKNOWN"
    if (config != ("ISOLATED", 1) or type(config[1]) is not int or hedge is not True
            or multi_asset is not False):
        return "ISOLATED_1X_HEDGE_SINGLE_ASSET_REQUIRED"
    return "QUALIFIED" if authorized is True else "INDIVIDUAL_APPROVAL_REQUIRED"


def case_authority(folder, *, portfolio_id, account, policy, now):
    """Only a private Owner-issued, expiring, exact mandate can qualify a new entry."""
    from app.shared_sqlite import private_file
    path = Path(folder)/"s2-astar-authorization.json"
    if not path.exists() and not path.is_symlink():
        return None
    from .s2_allocation import _unique_fields
    raw = private_file(path, 0o600).read_bytes()
    doc = json.loads(raw, object_pairs_hook=_unique_fields)
    context, snapshot = policy
    ref = context["policy_reference"]["bundle_sha256"]
    expected = dict(schema="wp.s2.astar.v1", account=account, portfolio_id=portfolio_id,
                    method=METHOD, policy_ref=ref, symbols=sorted(a+"USDT" for a in POOL),
                    instrument="USDT_PERPETUAL", margin="ISOLATED", leverage=1, strategy="S2",
                    side="SHORT", source="INDEPENDENT_SETTLED_USDT", enabled=True,
                    operations=[*ORDER_OPERATIONS, "EARN_GAP", "SPOT_TO_UM", "UM_TO_SPOT", "IDLE_RETURN"])
    manual = isinstance(doc, dict) and doc.get("funding_mode") == MANUAL_PREFUND
    rollover = manual and doc.get("policy_ref") != ref
    if rollover:
        from .s2_continuation import OLD
        expected["policy_ref"] = OLD
    if manual:
        expected.update(funding_mode=MANUAL_PREFUND, source=MANUAL_PREFUND_SOURCE,
                        operations=list(ORDER_OPERATIONS))
    required = set(expected) | {"approved_at", "expires_at", "approval_ref", "cap_usdt"}
    dynamic = isinstance(doc, dict) and doc.get("budget_basis") == "QUALIFIED_SHARED_SETTLED_USDT"
    if dynamic:
        required.add("budget_basis")
    if (not isinstance(doc,dict) or set(doc) != required
            or any(type(doc[k]) is not type(v) or doc[k] != v for k,v in expected.items())
            or not isinstance(doc["approval_ref"],str) or not doc["approval_ref"].strip()
            or not isinstance(ref,str) or len(ref)!=64 or context["policy_reference"].get("scope")!=f"portfolio:{portfolio_id}"
            or type(doc["approved_at"]) is not int or type(doc["expires_at"]) is not int
            or not doc["approved_at"] <= now < doc["expires_at"]
            or context.get("mode") != "POLICY_ACTIVE" or context.get("status") != "ACTIVE"
            or short_eligibility(getattr(snapshot,"short_direction",None),asset="CRYPTO",
                                 identity_verified=True,individual_approval_verified=True)["status"]
            != "INDIVIDUALLY_APPROVED_DIRECTION_REQUIRES_EXECUTION_GATES"):
        return None
    if manual and doc["cap_usdt"] is None:
        return None
    if not dynamic or doc["cap_usdt"] is not None:
        number(doc["cap_usdt"],positive=True)
    if rollover:
        if dynamic:
            return None
        from .s2_continuation import continuation
        return continuation(folder, raw, doc, context, now)
    return doc | {"authorization_ref":fingerprint(doc)}


def grid(value, step, rounding):
    return (number(value,positive=True)/step).to_integral_value(rounding=rounding)*step


def select(plans, *, now, principal, eligible_cash, occupied, venue, fee_slip="0.0014",
           available_after_reservations=None, _shared_preview=False, _settled_release=False):
    """Single-clock FCFS. Existing reservations are counted once against gross cash.

    eligible_cash covers the disjoint authorized strategy wallet *including*
    existing S2 reservations, excluding Spot protected amounts and M6 priority.
    """
    principal = number(principal)
    rate = max(number(fee_slip), D(".0014"))
    if rate >= 1 or not set(occupied) <= POOL or len(occupied)>4:
        raise ValueError("S2_EXPOSURE_UNQUALIFIED")
    if _settled_release is not False and (_settled_release is not True or _shared_preview
                                         or occupied or available_after_reservations is None):
        raise ValueError("S2_AMBIGUOUS_SETTLED_CASH")
    full_budget = _shared_preview or _settled_release
    utilization = D(1) if full_budget else D(".9")
    locked = sum((number(r, positive=True) for r in occupied.values()), D(0))
    room = number(eligible_cash) * utilization - locked
    if available_after_reservations is not None:
        room = min(room, number(available_after_reservations))
    busy = set(occupied)
    result = []
    plans=list(plans)
    if len({plan.sample_id for plan in plans}) != len(plans):
        raise ValueError("S2_DUPLICATE_SAMPLE")
    for plan in sorted(plans,key=lambda p:(p.decision,p.sample_id)):
        def reject(reason):
            result.append({"sample_id":plan.sample_id,"reason":reason})
        if plan.asset not in POOL:
            reject("ASSET_EXCLUDED")
            continue
        if (len(plan.prefix)!=64 or plan.decision % HOUR or not plan.decision+120000 <= plan.observed < plan.decision+180000
                or not plan.decision+180000 <= now < plan.decision+240000
                or plan.sample_id != sha256(f"{plan.asset}:{plan.decision}:Astar".encode()).hexdigest()[:24]):
            reject("SIGNAL_WINDOW_OR_ID")
            continue
        if plan.asset in busy or len(busy)>=4:
            reject("SAME_ASSET" if plan.asset in busy else "FOUR_SLOTS")
            continue
        spec=venue.get(plan.asset)
        if not spec or spec.get("gate")!="QUALIFIED":
            reject("VENUE_UNQUALIFIED")
            continue
        tick=number(spec["tick"],positive=True)
        step=number(spec["lot"],positive=True)
        entry=grid(plan.entry,tick,ROUND_HALF_UP)
        stop=grid(plan.stop,tick,ROUND_CEILING)
        take=floor_units(number(plan.take,positive=True),tick)
        if (not 0 < take < entry < stop or take<number(spec.get("price_min","0"))
                or (spec.get("price_max") and stop>number(spec["price_max"],positive=True))):
            reject("INVALID_GRID")
            continue
        # Divide the two exact bounds only after applying the price grid.
        # An intermediate rounded distance can lose a full lot at equality.
        with localcontext() as context:
            context.prec = 60
            target=min(principal*D(".25"),principal*D(".005")*entry/(stop-entry))
            if full_budget:
                # Cap the last lot by remaining settled cash including execution cost.
                # Cash can only reduce the original notional and stop-distance bounds.
                spend = max(D(0), room).quantize(D(".00000001"), rounding=ROUND_FLOOR)
                target = min(target, spend / (1 + rate))
            quantity=floor_units(target/entry,step)
            if quantity*entry>principal*D(".25") or quantity*(stop-entry)>principal*D(".005"):
                reject("NUMERIC_BOUNDARY")
                continue
        notional=quantity*entry
        exposure = notional if full_budget else target
        reserve=(exposure*(1+rate)).quantize(D(".00000001"),rounding=ROUND_CEILING)
        if (not quantity or quantity<number(spec["minimum"],positive=True) or quantity>number(spec["maximum"],positive=True)
                or notional<number(spec["min_notional"],positive=True)):
            reject("VENUE_MIN_OR_MAX")
            continue
        if reserve>room:
            reject("CASH_BUFFER")
            continue
        busy.add(plan.asset)
        room-=reserve
        result.append(dict(sample_id=plan.sample_id, reason="PLANNED", asset=plan.asset,
                    entry=str(entry), stop=str(stop), take=str(take), qty=str(quantity),
                    target=str(target), reserve=str(reserve), notional=str(notional),
                    signal_hash=fingerprint(asdict(plan)), ready=plan.decision+180000, expires_at=plan.expiry))
        if _shared_preview:
            result[-1].update(funding_mode=SHARED_PREVIEW, method=SHARED_METHOD)
    return result


def cash_route(*, demand, spot, redeemable, quota, m6_need, idle, minimum, cap):
    """One next step. Every wallet change requires new native settlement evidence."""
    amount,free=number(demand),number(spot)
    if m6_need is not False:
        return "M6_PRIORITY", D(0)
    if amount > number(cap):
        return "CAP", D(0)
    if amount and amount > free:
        gap=buy_redemption(qualified_buy=True,in_window=True,spot_free=free,required_cash=amount,
                           owned_redeemable=redeemable,quota=quota,cap=cap)
        return ("REDEEM",gap) if gap else ("CASH_UNAVAILABLE",D(0))
    if amount:
        return "SPOT_TO_UM",amount
    idle_cash=idle_subscription(band_open=True,spot_free=free,owned_settled=idle,reserve=0,
                                venue_minimum=minimum,quota=quota,cap=cap)
    return ("SUBSCRIBE",idle_cash) if idle_cash else ("IDLE", D(0))


def qualified_cash(events, *, now, independent_cap, strategy_settled, spot_eligible,
                   flexible_principal, um_owned, m6_reserved, withheld, settled_complete):
    """Sum only disjoint, settled, owner-qualified sleeves. Never count strategy BTC or manual locks."""
    if settled_complete is not True:
        raise ValueError("S2_CAPITAL_INCOMPLETE")
    principal = net_principal(events, as_of=now)
    owned = number(spot_eligible) + number(flexible_principal) + number(um_owned)
    if owned != number(strategy_settled):
        raise ValueError("S2_ALLOCATION_BRIDGE")
    cash = max(D(0), owned - number(m6_reserved) - number(withheld))
    return principal, min(cash, number(independent_cap))
