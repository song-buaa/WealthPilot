"""Exact strategy funding after the historical Earn receipt, with personal Spot excluded."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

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


def read(factory, owner, service, receipt, owned):
    """Monthly/idle owner only. No mark, permission, journal repair or settlement inferred here."""
    from .m6_earn_history import bridge_receipt
    opening, chain, inv, view, claimed = s2_allocation._ledger(factory, owner)
    _require(inv == owned and not view.spot_rewards and not receipt["orders"])
    proofs, reds = s2_coverage._private_legs(owner)
    with factory() as session:
        anchor = bridge_receipt(session, owner)
        _require(anchor and m6_earn.journal(session, *owner)[3] is None)
    source, product, fresh = _observe(service, opening, receipt, view)
    start, end = source["start"], source["end"]
    events = _events(owner, start, end, source["pages"], chain, proofs, reds)
    debit = s2_allocation._redeemed(owner, start, end, view.product, reds, claimed, principal_only=True)
    cash, = [r for r in fresh["balance_inventory"] if r["asset"] == "USDT"]
    _require(not number(cash["locked"]) and number(cash["free"]) == number(cash["quantity"]))
    wallets = dict(spot=cash["free"], earn=product["totalAmount"])
    result = _bridge(owner, opening, events, inv, view, debit, proofs, source, wallets, product)
    with factory() as session:
        _require(bridge_receipt(session, owner) == anchor)
    _require((opening, chain, inv, view, claimed) == s2_allocation._ledger(factory, owner)
             and (proofs, reds) == s2_coverage._private_legs(owner))
    # Gross Spot stays intact for the original broker, physical cash and allocation checks.
    # Only the second, independently derived strategy sleeve can fund an instruction.
    bound = fresh | dict(m6_earn_principal=str(result.earn_principal),
                         m6_owned_spot=str(result.strategy_spot), m6_bridge=result.cut_digest)
    return bound, result.strategy_spot + result.earn_principal, [
        m6_capital.CapitalMovement(**opening["event"]), *events], None


def verified_principal(factory, owner, principal, receipt):
    proof, = s2_coverage._private_legs(owner)[1]
    from .m6_earn_history import bridge_receipt
    with factory() as session:
        _require(bridge_receipt(session, owner) is not None)
    # Only the original manual debit is journal-external. All later strategy
    # redemptions are already reflected in the subscription journal.
    net = number(principal - number(proof["amount"], positive=True))
    _require(net == number(receipt["m6_earn_principal"]))
    return net
