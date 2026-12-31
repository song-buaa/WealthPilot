"""Owner-only read model: sealed principal is not an Earn/Spot permission."""
from decimal import Decimal as D

import pytest

from backend.services.action import m6_valuation as valuation
from backend.services.action.m6_monthly import CapitalMovement
from tests.test_s2_personal_convert import sample  # noqa: F401
from tests.test_s2_personal_flows import fresh, replay, _wallet  # noqa: F401


def bridge(fresh, *, journal=".5", delta="-1", debit="3", product_id="P"):
    args, _, pages = fresh
    owner, history, proofs, view, observed, product = args
    opening = dict(account=owner[1], event=dict(event_ref="opening", kind="OPENING_ALLOCATION",
                   amount="10", effective_at=1, settled=True))
    transfer = CapitalMovement("s2-prefund:MAIN_UMFUTURE:1", "INTERNAL_TRANSFER", "3", 10, True)
    # Funding occurs once. Trading deltas are not external principal.
    inventory = {"net_trade_usdt": D(delta)}
    events = [transfer, CapitalMovement("external", "EXTERNAL_DEPOSIT", journal, 12, True)]
    product.update(totalAmount="7.1")
    return valuation._bridge(owner, opening, events, inventory, view, debit, proofs, history,
                             dict(spot=observed, earn=product["totalAmount"]), product | {"productId":product_id})


def test_independent_settled_spot_across_both_bridges(fresh):
    args, _, pages = fresh
    replay(fresh)
    args[4] = "7.06"
    args[1]["personal"]["wallets"][0] = _wallet("Spot", args[4])
    before = bridge(fresh, journal="4")
    assert before.strategy_spot == 3 and before.earn_principal == 7 and before.prefunded == 3
    assert before.personal_spot == 4 and before.paid_bonus == D(".06") and before.realtime_accrual == D(".1")
    assert before == bridge(fresh, journal="4")
    assert not hasattr(before, "snapshot") and not hasattr(before, "eligible_cash")
    with pytest.raises(ValueError):
        bridge(fresh, journal="4.00000001")
    with pytest.raises(ValueError):
        bridge(fresh, journal="3.99999999")


def test_personal_and_rewards_never_fill_a_strategy_gap(fresh):
    replay(fresh)
    result = bridge(fresh, journal="0", delta="0")
    assert result.strategy_spot == 0 and result.earn_principal == 7 and result.prefunded == 3
    with pytest.raises(ValueError):
        bridge(fresh, journal="0", delta="-.01")
    with pytest.raises(ValueError):
        bridge(fresh, journal="0", delta="0", debit="2.99")
    with pytest.raises(ValueError):
        bridge(fresh, journal="0", delta="0", product_id="foreign")
