"""Bound Spot and Flexible inventory. A decision reference, never a wallet coverage certificate."""
from datetime import date
from decimal import Decimal as D

from .weekly_assets import AssetMark, ComponentMark
from .weekly_returns import DAY, INVALID, Row, _spot_funding_bridge
from .spot_wallet_archive import read_reference_window as read_wallet_window, spot_account_funding

SOURCE = "BINANCE_SPOT"
SCOPE = "SPOT_FLEXIBLE_QUANTITY_BRIDGE_ONLY"
ZERO = D(0)


def _mark(endpoint, refs):
    # Keep this price independent of the LD* placeholder and of the subscription price.
    cash = D(endpoint["inventory"]["USDT"])
    fx = D(endpoint["fx_rate_cny_per_usdt"])
    if not cash.is_finite() or not fx.is_finite() or cash < 0 or fx <= 0:
        raise ValueError("BINANCE_INVALID_MARK")
    categories, instruments = {"CASH": cash * fx}, {}
    details = [f"数量观察 {endpoint['observed_at']}"]
    for coin, amount in sorted(endpoint["inventory"].items()):
        if coin == "USDT":
            continue
        quantity = D(amount)
        if "prices_usdt" in endpoint:
            if not quantity and coin not in endpoint["prices_usdt"]:
                # No exposure on this side. No invented opening quote or price attribution.
                continue
            price = D(endpoint["prices_usdt"][coin])
            clock, basis = endpoint["price_clocks"][coin], endpoint["price_bases"][coin]
        else:
            if coin != "BTC":
                raise ValueError("MISSING_UNDERLYING_QUOTE")
            price, clock, basis = D(endpoint["btc_price_usdt"]), endpoint["price_as_of"], endpoint["price_basis"]
        if not clock or not basis or not price.is_finite() or price <= 0:
            raise ValueError("BINANCE_INVALID_QUOTE")
        key = coin + ":CRYPTO"
        category = "BTC" if coin == "BTC" else "OTHER"
        value = quantity * price
        instruments[key] = ComponentMark("USDT", quantity, price, value, fx, category, key,
                                         basis, "USDT_USD_PARITY_REFERENCE")
        categories[category] = categories.get(category, ZERO) + value * fx
        details.append(f"{coin}/USDT 取价 {clock}")
    return AssetMark(sum(categories.values(), ZERO), "现货与同户活期底层资产，剔除理财凭证；" + "，".join(details),
                     categories, complete=False, evidence_refs=refs, native_balances={"USDT": cash},
                     fx_rates={"USDT": fx}, instruments=instruments)


def _funding(folder, book, period, reference):
    window = read_wallet_window(folder, book, period.start, period.end)
    if window:
        funding = spot_account_funding(window, period.start, period.end)
        if funding is None:
            raise ValueError("SPOT_WALLET_CONFLICT")
        return funding
    # An older, verified wallet page can prove *positive* deposits up to its
    # terminal date. Never extend the dates of its empty pages to the tail.
    if (reference.get("wallet_coverage") not in {"PARTIAL_HASH_ONLY_NO_RAW_BYTES", "PRIOR_CLOSED_WINDOW_ONLY"}
            or date.fromisoformat(reference["wallet_terminal_date"]) < period.end-DAY):
        raise ValueError("SPOT_UNBOUNDED_WALLET")
    cutoff = min(period.end, date.fromisoformat(reference["wallet_terminal_date"]))
    reference["limits"] = sorted(set(reference["limits"]) | {"WALLET_ROUTES_NOT_RAW_VERIFIED_FOR_WHOLE_PERIOD"})
    if period.start >= cutoff:
        return {"facts": []}
    if reference["wallet_coverage"] == "PARTIAL_HASH_ONLY_NO_RAW_BYTES":
        # For the historical twelve-route digest the earlier segment is only
        # required to establish positive facts. The unarchived interval stays
        # explicitly conditional and every native movement must still close.
        cutoff = min(cutoff, date.fromisoformat(reference["activity_start"]))
        if period.start >= cutoff:
            return {"facts": []}
    candidates = ((cutoff, cutoff-DAY)
                  if reference["wallet_coverage"] == "PARTIAL_HASH_ONLY_NO_RAW_BYTES" else (cutoff,))
    for stop in candidates:
        if stop <= period.start:
            break
        window = read_wallet_window(folder, book, period.start, stop)
        if window is None:
            continue
        funding = spot_account_funding(window, period.start, stop)
        if funding is None:
            raise ValueError("SPOT_WALLET_CONFLICT")
        reference["deposit_window_end"] = stop.isoformat()
        return funding
    raise ValueError("SPOT_NO_PRIOR_WALLET")


def _inventories(reference):
    first, last = reference["opening"], reference["closing"]
    if (not reference["owner_bound"] or reference["qualification"] != "CONDITIONAL_NATIVE_REFERENCE"
            or not first["receipts_excluded"] or not last["receipts_excluded"]
            or first["run_id"] == last["run_id"]):
        raise ValueError("EARN_SCOPE_UNPROVEN")
    opening, closing = {}, {}
    assets = set(reference.get("assets", reference["activity"]))
    if ("USDT" not in assets or assets != set(reference["activity"])
            or any(set(point[field]) != assets for point in (first, last)
                   for field in ("inventory", "spot", "earn"))):
        raise ValueError("FLEXIBLE_SCOPE_MISMATCH")
    for coin in sorted(assets):
        key = coin + ":CRYPTO"
        for side, inventory in ((first, opening), (last, closing)):
            spot, earn = D(side["spot"][coin]), D(side["earn"][coin])
            if not spot.is_finite() or not earn.is_finite() or min(spot, earn) < 0 or spot+earn != D(side["inventory"][coin]):
                raise ValueError("FLEXIBLE_INVENTORY_CONFLICT")
            inventory[key] = (spot+earn, None)
        activity = reference["activity"][coin]
        # A credited reward and a cumulative movement may describe the same
        # interest. Use only the actual native increase after internal capital.
        net_subscription = D(activity["subscribed"]) - D(activity["redeemed"])
        increase = D(last["earn"][coin])-D(first["earn"][coin])-net_subscription
        if (min(increase, D(activity["subscribed"]), D(activity["redeemed"]), D(activity["rewards_paid"])) < 0
                or increase != D(activity["realtime_delta"]) + D(activity["rewards_paid"])
                or increase != D(activity["cumulative_movement"])):
            raise ValueError("FLEXIBLE_ACTIVITY_UNRECONCILED")
        # Tier bonuses credit Spot directly. Only this side of the combined
        # inventory receives them; the subledger change excludes those credits.
        bonus = D(activity.get("bonus_paid", "0"))
        if not bonus.is_finite() or bonus < ZERO:
            raise ValueError("FLEXIBLE_BONUS_INVALID")
        payout = D(activity.get("spot_dividends_paid", "0"))
        if not payout.is_finite() or payout < ZERO:
            raise ValueError("FLEXIBLE_CREDIT_INVALID")
        if payout or activity.get("spot_dividend_legs"):
            credits = activity["spot_dividend_legs"]
            if (len({r["reference"] for r in credits}) != len(credits)
                    or any(r["asset"] != coin or r["destination"] != "SPOT" or D(r["quantity"]) <= ZERO
                           or r["principal"] is not False or r["additional_inventory"] is not False for r in credits)
                    or sum((D(r["quantity"]) for r in credits), ZERO) != payout):
                raise ValueError("FLEXIBLE_CREDIT_CONFLICT")
        opening[key] = (opening[key][0]+increase+bonus+payout, None)
    return opening, closing


def combined_reference(session, pid, native, book, period, events, rates, folder, boundaries):
    """Bind one account, both frozen endpoints, Spot movements and Earn subledger.

    The native bridge can disprove missing capital. Equal offsetting omissions
    are still possible so never pass the principal gate for the six-source row.
    """
    ref = None
    try:
        from backend.services.broker_sync.binance.flexible_evidence import read_evidence
        ref = read_evidence(session, pid, native, book, period, folder=folder, boundaries=boundaries)
        if not ref or ref["qualification"] != "CONDITIONAL_NATIVE_REFERENCE":
            return None, ref
        initial, final = _inventories(ref)
        funding = _funding(folder, book, period, ref)
        owned = [e for e in events if e.account_ref == book.account_ref]
        # Outside-product application records do not establish a Spot
        # cash debit, extinguishment or redeemable balance. Never cancel a
        # missing funding leg with the application face value. Require the
        # native inventory to close independently of this optional assumption.
        if ref.get("other_product_legs"):
            ref["limits"] = sorted(set(ref["limits"]) | {
                "DISTINCT_PRODUCT_RIGHTS_AND_SETTLEMENT_UNVERIFIED",
                "CONDITIONAL_ON_NO_UNOBSERVED_NET_FUNDING_FROM_OTHER_PRODUCTS"})
        flows = _spot_funding_bridge(initial, final, funding, owned, rates, tolerance=ZERO)
        for reviewed in getattr(book, "reviewed", ()):
            known = sorted((f.day, f.amount) for f in reviewed.flows if period.start <= f.day < period.end)
            overlapping = [(day, value) for day, value in flows if reviewed.period.start <= day < reviewed.period.end]
            if len(known) != len(overlapping) or any(
                    d != day or abs(amt-value) > D("0.005")
                    for (d, amt), (day, value) in zip(known, overlapping)):
                raise ValueError("SPOT_REVIEWED_PRINCIPAL_CONFLICT")
        refs = tuple(ref["evidence_refs"]) + tuple(f"Run {ref[key]['run_id']}" for key in ("opening", "closing"))
        if not ref["evidence_refs"] and not funding.get("evidence_sha256"):
            raise ValueError("SPOT_MISSING_PROVENANCE")
        if funding.get("evidence_sha256"):
            refs += (funding["evidence_sha256"],)
        before, after = (_mark(ref[k], refs) for k in ("opening", "closing"))
        ref["quantity_bridge"] = "RECONCILED_CONDITIONAL_SCOPE"
        ref["observed_deposits"] = len(flows)
        ref["limits"] = sorted(set(ref["limits"]) | {"QUANTITY_CLOSURE_DOES_NOT_CERTIFY_ALL_TRANSFERS",
                                                    "SUBSCRIPTION_AND_REDEMPTION_NETTED_IN_KIND"})
        ref["deposit_legs"] = [dict(date=f["business_date"], native_amount=f["native_amount"],
                                    currency="USDT", principal_scope="ACCOUNT_ONLY_ORIGIN_UNKNOWN")
                               for f in funding["facts"]]
        ref["account_gain"] = str(after.amount-before.amount-sum((value for _,value in flows), ZERO))
        ref["currency"] = "CNY"
        ref["funding_evidence"] = "VERIFIED_ALLOWED_ROUTES" if funding.get("evidence_sha256") else "QUANTITY_REFERENCE"
        caveat = ""
        if ref.get("other_product_legs"):
            caveat = "另有独立产品申购，实扣和权益未证；仅估现货及已核活期，假设其他产品无遗漏净本金。"
        if any(a.get("spot_dividends_paid") for a in ref["activity"].values()):
            caveat += "已证活动派付计一次，再申购不另计收益。"
        row = Row(SOURCE, before.amount, after.amount, flows,
                  "同户现货与活期按底层份额估值，内部申赎抵销，奖励仅随余额计一次；"
                  "凭证不另计，假设无遗漏净本金；不含独立合约账户。" + caveat,
                  refs, (SCOPE, "NO_OTHER_NET_PRINCIPAL_ASSUMED", "USDT_USD_PARITY_REFERENCE",
                         "DERIVATIVES_AND_OTHER_OWNERS_EXCLUDED", "REWARD_ACCRUAL_CUTOFF_ESTIMATED"))
        return (row, before, after), ref
    except INVALID + (IndexError,):
        if isinstance(ref, dict):
            ref["account_gain"] = None
            ref.pop("quantity_bridge", None)
            ref["bridge_issue"] = "SPOT_EARN_QUANTITY_OR_FUNDING_UNVERIFIED"
        return None, ref
