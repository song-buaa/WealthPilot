"""Bound Spot and Flexible inventory. A decision reference, never a wallet coverage certificate."""
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D

from .daily_state import BJT, _instant, boundary
from .weekly_assets import AssetMark, ComponentMark, _binance_mark
from .weekly_returns import DAY, INVALID, Row, Run, _spot_funding_bridge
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


def _registered_cut(session, pid, native, point, day):
    """Reuse #286's mark from exactly the frozen Run. Never query the latest."""
    run = session.query(Run).filter_by(id=point["run_id"], portfolio_id=pid, account_id=native,
                                      broker="binance", sync_source="api", status="success").one()
    meta = json.loads(run.context_json)
    if "binance_valuation" not in meta:
        return None
    rate = D(point["fx_rate_cny_per_usdt"])
    mark = _binance_mark(session, run, meta, day, rate, point["fx_basis"])
    if mark is None or not mark.complete:
        raise ValueError("BINANCE_WALLET_VALUATION_PARTIAL")
    return _bound_wallet(point, meta, mark, day)


def _bound_wallet(point, meta, mark, day):
    proof = meta["binance_valuation"]
    opened = _instant(proof["spot_opened_at"])
    checked = _instant(proof["wallet_checked_at"])
    closed = _instant(proof["observed_at"])
    if (proof["scope_completeness"] != "REGISTERED_WALLETS_RECONCILED"
            or proof["price_complete"] is not True or meta["outside_scope"]
            or opened != _instant(point["observed_at"])
            or not opened <= checked <= closed < boundary(day)
            or closed-opened > DAY/1440 or proof["attribution"] != "UNKNOWN"):
        raise ValueError("BINANCE_WALLET_SCOPE_OR_CLOCK")
    active, empty = proof["active_wallets"], proof["zero_wallets"]
    futures = "USDⓈ-M Futures"
    if (not isinstance(active, list) or not isinstance(empty, list)
            or "Spot" not in active or len(set(active)) != len(active)
            or not {"Spot","Earn",futures} <= set(active) | set(empty)
            or not set(active)-set(empty) <= {"Spot","Earn",futures}):
        raise ValueError("BINANCE_WALLET_COVERAGE_UNKNOWN")
    # Only the provider's same-cut directory can attest an inactive, empty
    # wallet. Missing historical observations can never do so.
    if futures in active:
        um = meta["um_observation"]
        equity, balance, pnl = (D(um[k]) for k in ("equity", "wallet_balance", "unrealized_pnl"))
        when = _instant(um["observed_at"])
        if (not checked <= when <= closed or not all(x.is_finite() for x in (equity, balance, pnl))
                or min(equity,balance) < ZERO or balance+pnl != equity
                or type(um["positions_open"]) is not bool or (not um["positions_open"] and pnl)):
            raise ValueError("BINANCE_UM_EQUITY_UNVERIFIED")
    elif futures in empty and "um_observation" not in meta:
        equity = balance = pnl = ZERO
        when = checked
    else:
        raise ValueError("BINANCE_UM_MISSING")
    known = {a for a,qty in point["inventory"].items() if D(qty)}
    rows = proof["assets"]
    if known | ({"USDT"} if equity else set()) != {a for a,row in rows.items() if D(row["quantity"])}:
        raise ValueError("BINANCE_WALLET_UNKNOWN_ASSET")
    for asset in known | {"USDT"}:
        row = rows[asset]
        spot, earn = D(point["spot"][asset]), D(point["earn"][asset])
        amount = D(point["inventory"][asset]) + (equity if asset == "USDT" else ZERO)
        if (D(row["spot_quantity"]) != spot or D(row["earn_quantity"]) != earn
                or D(row["um_equity"]) != (equity if asset == "USDT" else ZERO)
                or D(row["quantity"]) != amount or _instant(row["observed_at"]) != closed
                or earn and not opened <= _instant(row["earn_observed_at"]) <= closed):
            raise ValueError("BINANCE_WALLET_QUANTITY_UNBOUND")
        if amount:
            component = mark.instruments[asset+":CRYPTO"]
            if (component.quantity != amount or component.price != D(point["prices_usdt"][asset])
                    or component.fx_rate != D(point["fx_rate_cny_per_usdt"])):
                raise ValueError("BINANCE_WALLET_PRICE_CONFLICT")
    return dict(observed_at=when.isoformat(), equity=str(equity), wallet_balance=str(balance),
                unrealized_pnl=str(pnl), mark=mark)


def _registered_marks(reference, endpoints, native_move, legs):
    """Under one valuation scope, verified Spot/UM counterparties cancel exactly."""
    if not any(endpoints):
        return None
    if not all(endpoints):
        raise ValueError("BINANCE_REGISTERED_SPLIT_SCOPE")
    opening, closing = endpoints
    if D(closing["wallet_balance"]) - D(opening["wallet_balance"]) != -native_move:
        # No claim on settled P&L, trading fees or residual capital without a
        # native ledger. Unsettled exposure is already in provider net equity.
        raise ValueError("BINANCE_UM_SETTLED_QUANTITY_UNRECONCILED")
    for leg in legs:
        if not _instant(opening["observed_at"]) < _instant(leg["time"]) <= _instant(closing["observed_at"]):
            raise ValueError("BINANCE_UM_MOVEMENT_CLOCK")
    marks = []
    for side, entry in zip(("opening", "closing"), endpoints, strict=True):
        point = reference[side]
        original = _mark(point, ())
        authority = entry["mark"]
        usdt = D(entry["equity"])
        amount = original.amount + usdt * D(point["fx_rate_cny_per_usdt"])
        if amount != authority.amount:
            raise ValueError("BINANCE_REGISTERED_MARK_MISMATCH")
        point["registered_wallet"] = {k: v for k, v in entry.items() if k != "mark"}
        marks.append(authority)
    return marks


def _scope_funding(window, start, end, ref):
    """Identify only proved native moves between this Spot scope and its own USD-M.

    Never export these internal legs as deposits, external principal or income.
    Require both clocks and original routes, not an inferred balance residual.
    """
    rows = dict(window["rows"])
    transfers = []
    seen = set()
    for route, sign in (("MAIN_UMFUTURE", -1), ("UMFUTURE_MAIN", 1)):
        for record in rows.pop(route, ()):
            clock = record["timestamp"]
            ident = record["tranId"]
            quantity = D(record["amount"])
            if (window.get("scope") != "SPOT_ALLOWED_ROUTES_ONLY" or type(clock) is not int or clock <= 0
                    or type(ident) is not int or ident <= 0 or ident in seen
                    or record["type"] != route or record["status"] != "CONFIRMED" or record["asset"] != "USDT"
                    or not isinstance(record["amount"], str) or not quantity.is_finite()
                    or not ZERO < quantity < D("1e12") or not -8 <= quantity.as_tuple().exponent <= 0):
                raise ValueError("SPOT_SCOPE_TRANSFER_CONFLICT")
            seen.add(ident)
            if not (int(boundary(date.fromisoformat(window["start"])).timestamp())*1000 <= clock
                    < int(boundary(date.fromisoformat(window["end"])).timestamp())*1000):
                raise ValueError("SPOT_SCOPE_TRANSFER_OUTSIDE_PROOF")
            at = datetime.fromtimestamp(clock/1000, timezone.utc)
            day = at.astimezone(BJT).date()
            if not start <= day < end:
                continue
            if not _instant(ref["opening"]["observed_at"]) < at <= _instant(ref["closing"]["observed_at"]):
                raise ValueError("SPOT_SCOPE_TRANSFER_OUTSIDE_OBSERVATION")
            transfers.append(dict(date=day.isoformat(), time=at.isoformat(), route=route,
                                  native_amount=str(sign*quantity), currency="USDT",
                                  principal_scope="INTERNAL_WALLET_NOT_EXTERNAL_PRINCIPAL"))
    funding = spot_account_funding(dict(window, rows=rows), start, end)
    if funding is None:
        raise ValueError("SPOT_WALLET_CONFLICT")
    if transfers:
        funding["wallet_legs"] = transfers
    return funding


def _terminal_segment(folder, book, period):
    # A one-day page set may be adjacent to yesterday's rolling file. Never
    # merge active adjacent pages without a per-segment funding check.
    if not folder or period.start >= period.end-DAY:
        return None
    from .spot_wallet_archive import read_wallet_window as read_span
    suffix = read_span(folder, book, period.end-DAY, period.end)
    if (not suffix or suffix["end"] != period.end.isoformat()
            or any(items for key, items in suffix["rows"].items()
                   if key not in ("MAIN_UMFUTURE", "UMFUTURE_MAIN"))):
        return None
    split = date.fromisoformat(suffix["start"])
    if not period.start < split < period.end:
        return None
    prefix = read_wallet_window(folder, book, period.start, split)
    if not prefix or prefix["end"] != suffix["start"]:
        return None
    return prefix, suffix, split


def _funding(folder, book, period, reference):
    window = read_wallet_window(folder, book, period.start, period.end)
    if window:
        return _scope_funding(window, period.start, period.end, reference)
    # A rolling 29-day page can drop the first day of a still-active month.
    # Require the original owner-bound pages, not the digest alone.
    if folder and reference.get("wallet_coverage") == "ALLOWED_ROUTES_COMPLETE_WINDOW_ONLY":
        from .spot_wallet_archive import read_reference_window
        joined = read_reference_window(folder, book, period.start, period.end)
        if joined and joined.get("segment_refs"):
            return _scope_funding(joined, period.start, period.end, reference)
    segments = _terminal_segment(folder, book, period)
    if segments:
        head, tail, split = segments
        funding = _scope_funding(head, period.start, split, reference)
        latest = _scope_funding(tail, split, period.end, reference)
        if latest["evidence_sha256"] not in reference["evidence_refs"]:
            reference["evidence_refs"].append(latest["evidence_sha256"])
        funding.setdefault("wallet_legs", []).extend(latest.get("wallet_legs", ()))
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
        funding = _scope_funding(window, period.start, stop, reference)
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


def _observed_ledger(session, pid, native, book, period, folder, boundaries):
    """A frozen directory proves units. Only a bound native journal can explain movement."""
    from backend.services.broker_sync.binance.flexible_evidence import _position
    from .registered_activity import read_registered_activity

    if (not boundaries or not folder or period.end != period.start + DAY
            or len(boundaries) != 2 or not all(boundaries)):
        return None
    points, contexts = [], []
    for state, day in zip(boundaries, (period.start, period.end), strict=True):
        point, meta, spot = _position(session, pid, native, book, state, day, {})
        proof = point.get("wallet_cut") or {}
        if (proof.get("scope") != "REGISTERED_WALLETS" or proof["requires_history"]
                or not point["terminal_page"] or point["execution_status"] != "completed_empty"):
            return None
        assets = set(proof["products"])
        if not assets <= point["prices_usdt"].keys():
            return None
        point["spot"] = {a: str(spot.get(a, ZERO)) for a in assets}
        point["earn"] = {a: meta["wallet_flexible_positions"][a]["rows"][0]["totalAmount"] for a in assets}
        point["inventory"] = {a: str(D(point["spot"][a])+D(point["earn"][a])) for a in assets}
        points.append(point)
        contexts.append(meta)
    facts = read_registered_activity(folder, book, *points, session, boundaries)
    if not facts:
        from .um_bridge import wallet_activity
        window = read_wallet_window(folder, book, period.start-DAY, period.end)
        if not window:
            return None
        try:
            funding = _registered_funding(window, period, dict(zip(("opening", "closing"), points)))
            if funding["facts"]:
                return None
            facts = wallet_activity(folder, book, native, period, points, contexts, window,
                                    funding.get("wallet_legs", []))
        except (OSError, FileNotFoundError):
            return None
    opening, closing = points
    return dict(opening=opening, closing=closing, bound_activity=True, activity_start=period.start.isoformat(),
                qualification="CONDITIONAL_NATIVE_REFERENCE",
                owner_bound=True, principal_qualified=False, assets=sorted(opening["inventory"]),
                evidence_refs=facts["evidence_refs"], limits=list(facts["limits"]), scope="REGISTERED_WALLETS",
                wallet_coverage="ALLOWED_ROUTES_COMPLETE_WINDOW_ONLY", account_gain=None,
                external_flows=[]), facts


def _window_routes(window, ref, period):
    """Use verified terminal pages. An earlier, settled leg is outside both clocks."""
    from .spot_wallet_archive import _activity_index

    routes = dict(window["rows"])
    funding = routes.pop("MAIN_FUNDING")
    if any(routes.values()):
        first = min(boundary(period.start), _instant(ref["opening"]["observed_at"]))
        last = max(boundary(period.end), _instant(ref["closing"]["observed_at"]))
        lower, upper = (int(t.timestamp() * 1000) for t in (first, last))
        # The ordinary activity index excludes unknown routes, bad IDs, duplicate
        # rows, pending deposits and contradictory clocks across the whole archive.
        for at, row in _activity_index(dict(window, rows=routes)).values():
            if row.get("completeTime", at) >= lower and at <= upper:
                raise ValueError("SPOT_ACTIVITY_ROUTE_CONFLICT")
    return funding


def _registered_funding(window, period, ref):
    from .spot_wallet_archive import _activity_index
    # A rolling file also contains previous days. Reject every non-paired
    # activity on either clock, not a settled leg outside both cuts.
    prior = window["rows"]["MAIN_FUNDING"]
    if any(r["type"] != "MAIN_FUNDING" or type(r["timestamp"]) is not int
           or r["status"] != "CONFIRMED" or r["timestamp"] >= min(
               boundary(period.start), _instant(ref["opening"]["observed_at"])).timestamp()*1000 for r in prior):
        raise ValueError("SPOT_ACTIVITY_ROUTE_CONFLICT")
    _activity_index(dict(window, rows={k:v for k, v in window["rows"].items() if k != "MAIN_FUNDING"}))
    only = {r: rows if r in ("MAIN_UMFUTURE", "UMFUTURE_MAIN") else []
            for r, rows in window["rows"].items()}
    return _scope_funding(dict(window, rows=only), period.start, period.end, ref)


def _closed_activity(ref, facts, folder, book, period):
    """Reject unaccounted routes, unknown principal or unmatched native units."""
    if "um_ledger" in facts:
        window = read_wallet_window(folder, book, period.start-DAY, period.end)
    else:
        from .spot_wallet_archive import read_wallet_window as read_sealed_window
        window = read_sealed_window(folder, book, period.start-DAY, period.end, exact_close=True)
    if not (window and window["evidence_sha256"] in ref["evidence_refs"]):
        raise ValueError("SPOT_ACTIVITY_WINDOW_CONFLICT")
    if "um_ledger" in facts:
        funding = _registered_funding(window, period, ref)
        ref["um_ledger"] = facts["um_ledger"]
        ref["activity"] = facts["activity"]
    elif _window_routes(window, ref, period) != [facts["funding_leg"]]:
        raise ValueError("SPOT_ACTIVITY_ROUTE_CONFLICT")
    for field, key in (("spot", "spot_delta"), ("earn", "flexible_delta")):
        if set(facts[key]) != set(ref["assets"]):
            raise ValueError("SPOT_ACTIVITY_SCOPE_CONFLICT")
        for coin, change in facts[key].items():
            if D(ref["closing"][field].get(coin, ZERO))-D(ref["opening"][field][coin]) != change:
                raise ValueError("SPOT_ACTIVITY_QUANTITY_CONFLICT")
    left, right = ref["opening"], ref["closing"]
    for key in ("spot", "earn", "inventory"):
        if not set(right[key]) <= set(left[key]):
            raise ValueError("SPOT_ACTIVITY_SCOPE_CONFLICT")
    # Terminal history proves the internal conversion. No synthetic trade,
    # no residual cash adjustment and no second credit of rewards or P&L.
    if "um_ledger" in facts:
        return funding
    ref["limits"] = sorted(set(ref["limits"]) | {"NATIVE_PRODUCT_AND_CONVERSION_RECONCILED"})
    return dict(facts=[], evidence_sha256=window["evidence_sha256"])


def combined_reference(session, pid, native, book, period, events, rates, folder, boundaries):
    """Bind one account, both frozen endpoints, Spot movements and Earn subledger.

    The native bridge can disprove missing capital. Equal offsetting omissions
    are still possible so never pass the principal gate for the six-source row.
    """
    ref = None
    try:
        from backend.services.broker_sync.binance.flexible_evidence import read_evidence
        ref = read_evidence(session, pid, native, book, period, folder=folder, boundaries=boundaries)
        activity = None
        if not ref or ref["qualification"] != "CONDITIONAL_NATIVE_REFERENCE":
            if (not ref or ref.get("qualification") != "PARTIAL"
                    or ref.get("limits") not in (["FLEXIBLE_BOUND_PRODUCT_OR_HISTORY_MISSING"],
                                                 ["ENDPOINT_CLOCK_OWNER_PRODUCT_OR_LEDGER_UNVERIFIED"])):
                return None, ref
            bound = _observed_ledger(session, pid, native, book, period, folder, boundaries)
            if not bound:
                return None, ref
            ref, activity = bound
            funding = _closed_activity(ref, activity, folder, book, period)
        else:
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
        legs = funding.get("wallet_legs", ())
        registered = None
        if session is not None:
            cuts = [_registered_cut(session, pid, native, ref[side], day)
                    for side, day in (("opening", period.start), ("closing", period.end))]
            # Both signed runs still contain independently priced Spot/Earn
            # units across a wallet-directory upgrade. A partial scope needs
            # full route pages and the same exact native bridge on both cuts.
            if (any(cuts) and not all(cuts) and ref.get("wallet_coverage") == "ALLOWED_ROUTES_COMPLETE_WINDOW_ONLY"
                    and funding.get("evidence_sha256") in ref["evidence_refs"]
                    and all(ref[side].get("wallet_cut", {}).get("scope") ==
                            ("REGISTERED_WALLETS" if cut else "SPOT_FLEXIBLE_ONLY")
                            for side, cut in zip(("opening", "closing"), cuts, strict=True))):
                ref["scope"] = "SPOT_AND_BOUND_FLEXIBLE_ONLY"
                ref["wallet_scope_status"] = "DERIVATIVE_EQUITY_UNOBSERVED_AT_ONE_CUT"
                ref["limits"] = sorted(set(ref["limits"]) | {
                    "REGISTERED_SCOPE_CHANGED", "UM_NET_EQUITY_OUTSIDE_COMMON_SCOPE"})
                ref["registered_observation_sides"] = [
                    side for side, cut in zip(("opening", "closing"), cuts, strict=True) if cut is not None]
            else:
                if activity:
                    if (legs and "um_ledger" not in activity) or not all(cuts):
                        raise ValueError("BINANCE_NATIVE_ACTIVITY_SCOPE_CONFLICT")
                    move = -activity["um_native_change"]
                else:
                    move = sum((D(leg["native_amount"]) for leg in legs), ZERO)
                registered = _registered_marks(ref, cuts, move, legs)
        scope_flows = []
        if activity and (not registered or (legs and "um_ledger" not in activity) or owned or funding["facts"]):
            raise ValueError("BINANCE_NATIVE_EVENT_CONFLICT")
        if legs:
            # This leg closes the native Spot balance. Only the wider paired
            # observation also marks its UM counterparty and eliminates the flow.
            amount, label = initial["USDT:CRYPTO"]
            adjustment = sum((D(leg["native_amount"]) for leg in legs), ZERO)
            initial["USDT:CRYPTO"] = amount + adjustment, label
            if not registered:
                for leg in legs:
                    day = date.fromisoformat(leg["date"])
                    scope_flows.append((day, D(leg["native_amount"]) * rates(day)[2]))
        if activity:
            observed = ()
        else:
            observed = _spot_funding_bridge(initial, final, funding, owned, rates, tolerance=ZERO)
        flows = tuple(sorted((*observed, *scope_flows)))
        for reviewed in getattr(book, "reviewed", ()):
            known = sorted((f.day, f.amount) for f in reviewed.flows if period.start <= f.day < period.end)
            overlapping = [(day, value) for day, value in observed if reviewed.period.start <= day < reviewed.period.end]
            if len(known) != len(overlapping) or any(
                    d != day or abs(amt-value) > D("0.005")
                    for (d, amt), (day, value) in zip(known, overlapping)):
                raise ValueError("SPOT_REVIEWED_PRINCIPAL_CONFLICT")
        refs = tuple(ref["evidence_refs"]) + tuple(f"Run {ref[key]['run_id']}" for key in ("opening", "closing"))
        if not ref["evidence_refs"] and not funding.get("evidence_sha256"):
            raise ValueError("SPOT_MISSING_PROVENANCE")
        if funding.get("evidence_sha256") and funding["evidence_sha256"] not in refs:
            refs += (funding["evidence_sha256"],)
        if registered:
            before, after = (replace(point, evidence_refs=refs, complete=False,
                                     native_balances={"USDT": D(ref[k]["inventory"]["USDT"])
                                                       + D(ref[k]["registered_wallet"]["equity"])},
                                     fx_rates={"USDT": D(ref[k]["fx_rate_cny_per_usdt"])})
                             for point, k in zip(registered, ("opening","closing")))
        else:
            before, after = (_mark(ref[k], refs) for k in ("opening", "closing"))
        ref["quantity_bridge"] = "RECONCILED_CONDITIONAL_SCOPE"
        ref["observed_deposits"] = len(observed)
        ref["limits"] = sorted(set(ref["limits"]) | {"QUANTITY_CLOSURE_DOES_NOT_CERTIFY_ALL_TRANSFERS",
                                                    "SUBSCRIPTION_AND_REDEMPTION_NETTED_IN_KIND"})
        ref["deposit_legs"] = [dict(date=f["business_date"], native_amount=f["native_amount"],
                                    currency="USDT", principal_scope="ACCOUNT_ONLY_ORIGIN_UNKNOWN")
                               for f in funding["facts"]]
        if legs:
            ref["internal_wallet_legs"] = legs
            ref["wallet_scope_status"] = ("REGISTERED_BOTH_ENDPOINTS" if registered
                                          else "DERIVATIVE_EQUITY_NOT_OBSERVED_AT_BOTH_CUTS")
            ref["limits"].append("INTERNAL_WALLET_MOVES_NOT_PORTFOLIO_PRINCIPAL")
        ref["account_gain"] = str(after.amount-before.amount-sum((value for _,value in flows), ZERO))
        ref["currency"] = "CNY"
        ref["funding_evidence"] = "VERIFIED_ALLOWED_ROUTES" if funding.get("evidence_sha256") else "QUANTITY_REFERENCE"
        caveat = ""
        if activity and "um_ledger" in activity:
            caveat = "同户现货、活期、合约按净权益合并；成交核已实现损益、手续费，资金费按原账，浮盈仅计两端之差，内划抵销。按实测时点条件估算。"
        elif activity:
            caveat = "同户赎回、经资金钱包兑换均属内部。合约已结损益、费用、资金费只核对钱包变化，不再加至净权益。"

        if ref.get("other_product_legs"):
            caveat = "另有独立产品申购，实扣和权益未证；仅估现货及已核活期，假设其他产品无遗漏净本金。"
        if any(a.get("spot_dividends_paid") for a in ref.get("activity", {}).values()):
            caveat += "已证活动派付计一次，再申购不另计收益。"
        if ref.get("registered_observation_sides"):
            caveat += "登记范围跨端变化，仅比较两端共同现货和已核活期，合约钱包及其损益待核。"
        if registered:
            row = Row(SOURCE, before.amount, after.amount, flows,
                      "两端同户登记钱包按原币底层计一次，现货与合约互划不计本金，合约按净权益；"
                      "假设无遗漏净本金，无法据此证明区间外部资金覆盖。" + caveat,
                      refs, (SCOPE, "REGISTERED_WALLETS_EQUITY_CONDITIONAL", "USDT_USD_PARITY_REFERENCE",
                             "NO_OTHER_NET_PRINCIPAL_ASSUMED", "REWARD_ACCRUAL_CUTOFF_ESTIMATED"))
            ref["registered_wallets_consumed"] = True
            ref["scope"] = "REGISTERED_WALLETS"
            return (row, before, after), ref
        if legs:
            caveat += "现货与同户合约钱包已证划转仅调整本范围，不是组合出入金；合约权益及损益未覆盖。"
        row = Row(SOURCE, before.amount, after.amount, flows,
                  "同户现货与活期按底层份额估值，内部申赎抵销，奖励仅随余额计一次；"
                  "凭证不另计，假设无遗漏净本金；不含独立合约账户。" + caveat,
                  refs, (SCOPE, "NO_OTHER_NET_PRINCIPAL_ASSUMED", "USDT_USD_PARITY_REFERENCE",
                         "DERIVATIVES_AND_OTHER_OWNERS_EXCLUDED", "REWARD_ACCRUAL_CUTOFF_ESTIMATED"))
        return (row, before, after), ref
    except INVALID + (IndexError,):
        if isinstance(ref, dict):
            ref["account_gain"] = None
            ref.pop("registered_wallets_consumed", None)
            ref.pop("um_ledger", None)
            ref.pop("quantity_bridge", None)
            ref["bridge_issue"] = "SPOT_EARN_QUANTITY_OR_FUNDING_UNVERIFIED"
        return None, ref
