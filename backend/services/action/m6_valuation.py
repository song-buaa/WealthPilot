"""Passive M6 cash attribution for the existing bound, flat, manual-prefund cut.

Private owner evidence only. This is not an execution receipt. Never return an
order snapshot, settlement permission, policy verdict or checkpoint arguments.
"""
from dataclasses import dataclass
from decimal import Decimal, Inexact, Rounded, localcontext

from . import m6_capital, s2_allocation, s2_coverage, s2_native_reader, s2_principal_only
from .m6_monthly import PREFUND_ROUTES, net_principal, prefunded_cash
from .s2_personal_flow import projection
from .spot_sizing import fingerprint, number


@dataclass(frozen=True)
class CapitalValuation:
    observed_at: int
    strategy_spot: Decimal
    earn_principal: Decimal
    prefunded: Decimal
    personal_spot: Decimal
    paid_bonus: Decimal
    realtime_accrual: Decimal
    cut_digest: str


def _require(ok):
    if not ok:
        raise ValueError("M6_PRIVATE_VALUATION_UNVERIFIED")


def _bridge(owner, opening, events, inventory, view, debit, proofs, source, wallets, product):
    """Two independent legs. Never solve for strategy cash as an account residual."""
    at = source["end"]
    _require(view.evidence == s2_principal_only._PIN and not view.spot_rewards
             and product["productId"] == view.product)
    with localcontext() as ctx:
        ctx.prec = 64
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        principal = number(view.principal - number(debit))
        accrual = number(product["cumulativeRealTimeRewards"])
        _require(principal + accrual == number(wallets["earn"]))
        chain = [m6_capital.CapitalMovement(**opening["event"]), *events]
        funded = prefunded_cash(chain, as_of=at)
        strategy = number(net_principal(chain, as_of=at) + inventory["net_trade_usdt"] - principal - funded)
        gross = number(wallets["spot"])
        split = projection(owner, source, proofs, view, gross, product, settled_strategy_spot=strategy)
        net = number(gross - number(split.personal_spot) - number(split.paid_bonus))
        _require(net == strategy and number(product["cumulativeBonusRewards"]) == split.paid_bonus)
        # Bridge the reduced Spot against the original opening and qualified flows.
        # Earn and the UM pre-funding leg have each been removed once, not twice.
        m6_capital.reconciled_capital(opening, events, inventory, account=owner[1],
                                      cash_total=net, now=at, earn_principal=principal)
        return CapitalValuation(at, net, principal, funded, split.personal_spot, split.paid_bonus,
                                accrual, fingerprint([owner, source, proofs, inventory, wallets, product]))


def _qualified(factory, portfolio_id, account, *, batch, authority, now):
    """Replay an existing private Owner batch only. No client, fetch, settlement or claim."""
    from .s2_native_reader import _ROUTES, _check_body
    from .s2_coverage import _spot_contract

    owner = [portfolio_id, account]
    read = s2_native_reader.bind_native_reader(owner, clock=lambda: now, read_once=lambda: batch)
    native = read(owner, authority)

    opening, chain, inventory, view, claimed = s2_allocation._ledger(factory, owner, flat=True)
    proofs, reds = s2_coverage._private_legs(owner)
    source, coverage = batch["history"], batch["coverage"]
    start, end = opening["event"]["effective_at"], native["observed_at"]
    _require(view.evidence == s2_principal_only._PIN and source["owner"] == owner
             and source["complete"] is True
             and source["um_exclusive"] is True and source["start"] == start and source["end"] == end
             and native["history_digest"] == fingerprint(source)
             and coverage["opening_digest"] == opening["receipt_sha256"]
             and coverage["inventory_digest"] == inventory["receipt_sha256"]
             and source["manual_redemptions"] == reds)
    m6_capital.verify_history(start, end, source["pages"], source.get("segments"))
    data = {name: _check_body(batch["receipts"][name], path) for name, path in _ROUTES.items()}
    _spot_contract(factory, owner, authority, opening, view, data["spot"], data["rights"])
    legs = s2_coverage._movement(owner, opening, chain, view, claimed, proofs, reds, source, data, factory=factory)
    _require(legs == coverage["legs_digest"])
    if source.get("shared_legs"):
        # Private diagnostics only. Re-derive movements, never grant a wallet
        # balance, amend the M6 journal or count transfers as fresh principal.
        projection = s2_allocation.projection_current(
            factory, owner, source["shared_legs"], opening, chain, view, claimed,
            proofs, reds, source, data)
        _require(projection["digest"] == legs)
        split = projection["personal"]
        return CapitalValuation(end, number(projection["spot"]), number(projection["earn"]),
                                number(projection["manual_remaining"]), split.personal_spot,
                                split.paid_bonus, projection["accrual"], legs)
    # Replay the same already verified transfer IDs against the local checkpoint.
    moves = [row for route in sorted(PREFUND_ROUTES)
             for row in m6_capital._rows(source["pages"][route], True)]
    facts = dict(checkpoint_digest=chain[1], external_tail_empty=True, prefund_rows=moves,
                 manual_redemptions=reds)
    events = s2_allocation._flows(owner, start, end, chain, facts, proofs)
    debit = s2_allocation._redeemed(owner, start, end, view.product, reds, claimed, principal_only=True)
    _require("personal" in source and "settled_strategy_spot" not in source)
    product, = data["earn"]["rows"]
    answer = _bridge(owner, opening, events, inventory, view, debit, proofs, source,
                     native["wallet_settled"], product)
    _require((opening, chain, inventory, view, claimed) == s2_allocation._ledger(factory, owner, flat=True)
             and (proofs, reds) == s2_coverage._private_legs(owner))
    return answer
