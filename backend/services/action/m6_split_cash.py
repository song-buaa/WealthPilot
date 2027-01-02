"""Exact strategy funding after the historical Earn receipt, with personal Spot excluded."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, Inexact, Rounded, localcontext

from ..broker_sync.binance.earn import _page
from . import m6_capital, m6_earn, s2_allocation, s2_coverage, s2_personal_flow
from .m6_monthly import PREFUND_ROUTES
from .m6_valuation import _bridge
from .spot_sizing import fingerprint, number


def _require(ok):
    if not ok:
        raise ValueError("M6_SPLIT_CAPITAL_CONFLICT")


def _events(owner, start, end, pages, chain, proofs, reds):
    moves = []
    for route, _, transfer in m6_capital._routes():
        rows = m6_capital._rows(pages[route], transfer)
        if route in PREFUND_ROUTES:
            moves.extend(rows)
        elif route not in s2_personal_flow.ROUTES:
            _require(not rows)
    facts = dict(checkpoint_digest=chain[1], external_tail_empty=True,
                 prefund_rows=moves, manual_redemptions=reds)
    return s2_allocation._flows(owner, start, end, chain, facts, proofs)


def _observe(service, opening, receipt, view):
    from .spot_order_execution import capture_spot_account
    from .m6_earn_runtime import clock_ms

    start = opening["event"]["effective_at"]
    at = receipt["observed_at"]
    client = service.client
    _require(at > start and service.account_id == receipt["account"] == opening["account"])
    from ..broker_sync.binance.client import verify_spot_identity
    verify_spot_identity(client.get("/api/v3/account", {"omitZeroBalances":"true"}), service.account_id)
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = _page(client, "position", {})["rows"]
        product, = rows
        _require(product["productId"] == view.product and product["canRedeem"] is True)
        pages, segments = m6_capital.collect_history(client, start, at, executor=pool)
        m6_capital.verify_history(start, at, pages, segments)
        personal = s2_personal_flow.capture(client, pages, at, pool, product)
        position, = _page(client, "position", {})["rows"]
    refreshed = capture_spot_account(service)
    _require(not receipt["orders"] and not refreshed["orders"]
             and refreshed["account"] == receipt["account"]
             and receipt["balance_inventory"] == refreshed["balance_inventory"]
             and at <= refreshed["observed_at"] <= refreshed["orders_observed_at"] <= clock_ms() <= at+60_000
             and all(position[k] == product[k] for k in
                     ("productId","asset","totalAmount","cumulativeRealTimeRewards","cumulativeBonusRewards",
                      "cumulativeTotalRewards","canRedeem","autoSubscribe","collateralAmount")))
    return dict(start=start, end=at, pages=pages, segments=segments, personal=personal), product, refreshed


def _settled_bridge(owner, opening, chain, inv, view, claimed, proofs, reds,
                    source, wallets, product, legs):
    """Value only owned, physically observed Spot and Earn. Never spend UM."""
    from .s2_settled_sleeves import funded_basis, split_personal
    from .m6_monthly import net_principal
    from .m6_valuation import CapitalValuation
    from .s2_principal_only import _PIN

    end = source["end"]
    _require(legs and source["start"] == opening["event"]["effective_at"]
             and number(product["collateralAmount"]) == 0 and product["autoSubscribe"] is False
             and view.evidence == _PIN and product["productId"] == view.product
             and not view.spot_rewards and "personal" in source
             and not number(inv["allocated_btc"]) and product["canRedeem"] is True)
    with localcontext() as ctx:
        ctx.prec = 64
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        delta, original, _, events, old_earn, manual = funded_basis(
            owner, legs, proofs, reds, claimed, view, source, chain)
        chain = [m6_capital.CapitalMovement(**opening["event"]), *events]
        # The UM strategy's P&L and margin are not M6 Spot cash. Neither
        # earns two claims nor creates a synthetic deposit/checkpoint.
        owned = net_principal(chain, as_of=end) + inv["net_trade_usdt"]
        at_spot = number(owned - old_earn - manual + delta["spot"])
        # Even a subscribed amount must have strategy ownership before it
        # can be placed in Earn. Stop on negative or unlocated legacy principal.
        _require(old_earn >= 0 and manual + delta["um"] >= 0)
        principal = number(old_earn + delta["earn"])
        reserved = number(manual + delta["um"])
        accrual = number(product["cumulativeRealTimeRewards"])
        _require(not number(view.spot_rewards) and principal + accrual == number(wallets["earn"])
                 and owned == at_spot + principal + reserved)
        side = split_personal(owner, source, legs, original, proofs, view, wallets, product, at_spot)
        _require(side.paid_bonus == number(product["cumulativeBonusRewards"])
                 and at_spot + side.personal_spot + side.paid_bonus == number(wallets["spot"]))
        m6_capital.reconciled_capital(opening, events, inv, account=owner[1], now=end,
                                      cash_total=at_spot-delta["spot"], earn_principal=old_earn)
        return CapitalValuation(end, at_spot, principal, reserved, side.personal_spot,
                                side.paid_bonus, accrual, fingerprint(
                                    [owner, source, proofs, inv, wallets, product, legs])), events


def read(factory, owner, service, receipt, owned):
    """Monthly/idle owner only. No mark, permission, journal repair or settlement inferred here."""
    from .m6_earn_history import bridge_receipt
    from .s2_native_cash import settled_legs
    opening, chain, inv, view, claimed = s2_allocation._ledger(factory, owner)
    _require(inv == owned and not view.spot_rewards and not receipt["orders"])
    proofs, reds = s2_coverage._private_legs(owner)
    with factory() as session:
        anchor = bridge_receipt(session, owner)
        principal, _, _, pending = m6_earn.journal(session, *owner)
        _require(anchor and pending is None)
        closed = settled_legs(session, owner, receipt["observed_at"])
    source, product, fresh = _observe(service, opening, receipt, view)
    _require(source["start"] == opening["event"]["effective_at"]
             and source["end"] == receipt["observed_at"] <= fresh["observed_at"])
    start, end = source["start"], source["end"]
    cash, = [r for r in fresh["balance_inventory"] if r["asset"] == "USDT"]
    _require(not number(cash["locked"]) and number(cash["free"]) == number(cash["quantity"]))
    wallets = dict(spot=cash["free"], earn=product["totalAmount"])
    if closed:
        result, events = _settled_bridge(
            owner, opening, chain, inv, view, claimed, proofs, reds, source, wallets, product, closed)
    else:
        events = _events(owner, start, end, source["pages"], chain, proofs, reds)
        debit = s2_allocation._redeemed(owner, start, end, view.product, reds, claimed, principal_only=True)
        result = _bridge(owner, opening, events, inv, view, debit, proofs, source, wallets, product)
    with factory() as session:
        _require(settled_legs(session, owner, end) == closed
                 and bridge_receipt(session, owner) == anchor and principal == result.earn_principal
                 and m6_earn.journal(session, *owner) == (principal, view.spot_rewards, view.product, None))
    _require((opening, chain, inv, view, claimed) == s2_allocation._ledger(factory, owner)
             and (proofs, reds) == s2_coverage._private_legs(owner))
    # Gross Spot stays intact for the original broker, physical cash and allocation checks.
    # Only the second, independently derived strategy sleeve can fund an instruction.
    bound = fresh | dict(m6_earn_principal=str(result.earn_principal),
                         m6_owned_spot=str(result.strategy_spot), m6_bridge=result.cut_digest)
    return bound, result.strategy_spot + result.earn_principal, [
        m6_capital.CapitalMovement(**opening["event"]), *events], None


def verified_principal(factory, owner, principal, receipt):
    from .m6_earn_history import bridge_receipt
    with factory() as session:
        _require(bridge_receipt(session, owner) is not None)
        actual, _, _, pending = m6_earn.journal(session, *owner)
        _require(pending is None and number(principal) == actual)
    _require(number(principal) == number(receipt["m6_earn_principal"]))
    return principal
