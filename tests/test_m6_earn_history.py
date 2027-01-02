"""Offline archive, funding and segregation regressions. No exchange adapter."""
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backend.services.action import m6_earn_history as archive, m6_earn, m6_earn_runtime, m6_split_cash
from backend.services.action.models import AuditLog
from backend.services.action.spot_sizing import canonical, number
from tests.test_s2_principal_only import case  # noqa: F401


@pytest.fixture
def custody(case, monkeypatch):
    claim = case.accepted
    claim["transfer"]["deadline_ms"] = 165
    row = dict(asset="USDT", productId=case.transfer.product, sourceAccount="SPOT", purchaseId=1235,
               amount="3", time=115, status="SUCCESS", type="NORMAL")
    paid = dict(redeemId=55, status="PAID")
    data = dict(start=100, cut=350,
                history={"history/subscriptionRecord":[row], "history/redemptionRecord":[paid],
                         "history/rewardsRecord":[dict(type="BONUS", time=132, rewards="0.04")]},
                product=dict(totalAmount="8.03", cumulativeRealTimeRewards=".03"), wallets={"Spot":[dict(free="2")]})
    before = dict(earn_total="10.02", spot_free=".04", cumulativeRealtimeRewards=".02")
    after = dict(earn="8", spot="2.04", um="1")
    red = dict(opening_at=190, closing_at=197, native=dict(opening=before, redemptions=[paid]), after=after)
    proof = dict(opening_at=211, closing_at=219, amount="2", before=after.copy(),
                 after=dict(earn="8", spot=".04", um="3"))
    # Independent S2 tests cover native manual settlement and the pair of
    # sealed wallets. These stubs isolate chronology and the subscription.
    monkeypatch.setattr(archive.s2_allocation, "_redeemed", lambda *a, **k: Decimal("2"))
    monkeypatch.setattr(archive.s2_personal_convert, "_verify", lambda *a: Decimal(1))
    view = SimpleNamespace(evidence=archive.s2_principal_only._PIN, spot_rewards=0, principal=Decimal(10),
                           product=case.transfer.product)
    return SimpleNamespace(owner=case.owner, accepted=claim, view=view, doc=data, proofs=[proof], reds=[red],
                           claimed=set(), pages={})


def test_historical_two_wallet_cut_not_today_and_no_interest_credit(custody):
    settled = archive._historical(**vars(custody))
    assert settled["state"] == "SETTLED" and settled["spot_delta"] == "-3"
    assert "reward_ids" not in settled and settled["observed_through"] == 350
    assert custody.accepted["state"] == "ACCEPTED"


@pytest.mark.parametrize("fault", [
    "duplicate", "wrong_id", "redelivery", "wallet", "bonus", "counter", "early",
    "source", "time", "inflight", "um_debit", "extra", "paid", "locked", "orders",
])
def test_any_new_or_unexplained_leg_fails(custody, fault):
    src = deepcopy(vars(custody))
    doc = src["doc"]
    buys = doc["history"]["history/subscriptionRecord"]
    old = src["accepted"]["opening"]
    if fault == "duplicate":
        buys.append(buys[0])
    elif fault == "wrong_id":
        buys[0]["purchaseId"] += 1
    elif fault == "redelivery":
        src["accepted"]["state"] = "SETTLED"
    elif fault == "wallet":
        src["reds"][0]["native"]["opening"]["spot_free"] = "0.04000001"
    elif fault == "bonus":
        doc["history"]["history/rewardsRecord"][0]["rewards"] = "0.03"
    elif fault == "counter":
        src["reds"][0]["native"]["opening"]["cumulativeRealtimeRewards"] = ".01"
    elif fault == "early":
        buys[0]["time"] = 99
    elif fault == "source":
        buys[0]["sourceAccount"] = "FUNDING"
    elif fault == "time":
        buys[0]["time"] = 165
    elif fault == "inflight":
        buys[0]["status"] = "PENDING"
    elif fault == "um_debit":
        src["proofs"][0]["after"]["um"] = "3.00000001"
    elif fault == "extra":
        doc["product"]["totalAmount"] = "8.03000001"
    elif fault == "paid":
        doc["history"]["history/redemptionRecord"] = [dict(redeemId=56)]
    elif fault == "locked":
        old["locked_usdt"] = ".01"
    elif fault == "orders":
        old["open_refs"] = ["7"]
    with pytest.raises(ValueError):
        archive._historical(**src)


def test_unique_locked_append_duplicates_and_later_claim(case, monkeypatch):
    case.install()
    accepted, owner = case.accepted, case.owner
    doc = dict(cut=300)
    proofs, reds = [{"amount":"2"}], [{"amount":"2","native_ref":"101","closing_at":301}]
    monkeypatch.setattr(archive.s2_personal_convert, "_receipt", lambda: doc)
    monkeypatch.setattr(archive.s2_coverage, "_private_legs", lambda scope: (proofs, reds))
    def checked(session, scope, pending, pages):
        assert pending == accepted and scope == owner
        return accepted | dict(state="SETTLED", source=archive.SOURCE, spot_delta="-3",
                               observed_through=300, proof=archive.fingerprint([archive.SOURCE, accepted, doc, proofs, reds]))
    monkeypatch.setattr(archive, "_case", checked)
    with pytest.raises(ValueError):
        archive._append_verified(case.factory, accepted, {}, 300)
    assert archive._append_verified(case.factory, accepted, {}, 301)
    assert not archive._append_verified(case.factory, accepted, {}, 302)
    with case.factory() as db:
        assert m6_earn.journal(db, *owner)[:2] == (8, 0)
        assert m6_earn.journal(db, *owner)[3] is None
        assert archive.s2_principal_only.prefund_view(db, *owner).principal == 10
        assert m6_split_cash.verified_principal(case.factory, owner, Decimal(8), {"m6_earn_principal":"8"}) == 8
        with pytest.raises(ValueError):
            m6_split_cash.verified_principal(case.factory, owner, Decimal(8), {"m6_earn_principal":"10"})
        from backend.services.action import s2_native_cash
        from tests.test_s2_settled_sleeves import proof
        product = accepted["transfer"]["product"]
        booked = proof("REDEEM", at=450)
        booked["intent"].update(product=product, opening_at=448)
        booked["proof"]["records"][0]["productId"] = product
        with monkeypatch.context() as scoped:
            scoped.setattr(s2_native_cash, "settled_legs", lambda *args: [booked])
            assert m6_earn.journal(db, *owner)[:2] == (4, 0)
            assert archive.s2_principal_only.prefund_view(db, *owner).principal == 10
            assert m6_split_cash.verified_principal(case.factory, owner, 4, {"m6_earn_principal":"4"})==4
            with pytest.raises(ValueError):
                m6_split_cash.verified_principal(case.factory, owner, 8, {"m6_earn_principal":"8"})
            for fault in (booked | {"native_ref":reds[0]["native_ref"]},
                          booked | {"intent":booked["intent"] | {"product":"other"}},
                          booked | {"intent":booked["intent"] | {"opening_at":reds[0]["closing_at"]}}):
                scoped.setattr(s2_native_cash, "settled_legs", lambda *args: [fault])
                with pytest.raises(ValueError, match="M6_EARN_RECEIPT_CONFLICT"):
                    m6_earn.journal(db,*owner)
        more = accepted | dict(key="future", state="CLAIMED")
        del more["broker_id"]
        db.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(more)))
        db.commit()
        assert m6_earn.journal(db, *owner)[3] == more
        with pytest.raises(ValueError):
            archive.s2_principal_only.prefund_view(db, *owner)
        db.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(accepted)))
        db.commit()
        with pytest.raises(ValueError):
            archive.bridge_receipt(db, owner)


def test_gross_personal_spot_cannot_suppress_a_qualified_gap(monkeypatch):
    from dataclasses import make_dataclass
    snap = make_dataclass("Cut", [("account_free_usdt", str)])("8")
    order = {"side":"BUY", "reserve_usdt":"6.00000001"}
    evidence = dict(snapshot=snap, account_receipt=dict(m6_earn_principal="8", m6_owned_spot="2"),
                    capital_events=[],quote={})
    result = dict(bounded_limits=True, risk_result=SimpleNamespace(passed=True))
    monkeypatch.setattr(m6_earn_runtime, "net_principal", lambda *a, **k: 10)
    monkeypatch.setattr(m6_earn_runtime, "current_target", lambda *a, **k: {"signal":True})
    def price_target(_, projected, *args, **kwargs):
        assert number(projected.account_free_usdt) == 10
        return {"intent":order}
    monkeypatch.setattr(m6_earn_runtime,"calculate_intent",price_target)
    assert m6_earn_runtime.projected_buy(None,evidence,result,100) == Decimal("4.00000001")
    order["side"] = "SELL"
    assert m6_earn_runtime.projected_buy(None,evidence,result,100) is None
    order["side"] = "BUY"
    result["risk_result"].passed = False
    assert m6_earn_runtime.projected_buy(None,evidence,result,100) is None
