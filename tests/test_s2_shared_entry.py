"""Isolated sizing and claim boundary. Never form an exchange request."""
import pytest
from decimal import Decimal as D

from backend.services.action import quant_ops, s2_runtime, s2_shared_dispatch as dispatch, s2_execution
from backend.services.action import s2_shared_entry as gate
from backend.services.action.s2_astar import MANUAL_PREFUND, ORDER_OPERATIONS, MANUAL_PREFUND_SOURCE
from tests.test_s2_shared_r07 import (factory, plan, VENUE, NOW, OWNER, T, cut, dynamic_case,
                                    private_case, case, owner_receipts, native_batch, prefund_receipts)


@pytest.fixture
def fresh(cut,monkeypatch):
    _,_,parent=cut
    monkeypatch.setattr(quant_ops,"operations",lambda *_a,**_kw:quant_ops.DEFAULT.copy())
    auth=parent | dict(source=MANUAL_PREFUND_SOURCE, operations=list(ORDER_OPERATIONS))
    monkeypatch.setattr(s2_runtime,"read_authority",lambda *_:auth.copy())
    monkeypatch.setattr(dispatch,"release_scope",lambda *_:("b"*64, NOW+12000))
    monkeypatch.setenv(gate.PIN,"b"*64)
    native=dict(wallet_settled=dict(spot="5",earn="120",um="130"),observed_at=NOW,um_available="125",
                transfer_allowed=True,occupied_s2={},credential_source="BINANCE_QUANT",
                credential_source_verified=True)
    from backend.services.action.s2_owner_inputs import quant_receipt_ref
    native.update(owner=OWNER,authority_ref=auth["authorization_ref"],policy_ref=auth["policy_ref"],
                  receipts_digest="4"*64,history_digest="5"*64)
    native["quant_scope_ref"]=quant_receipt_ref(native)
    allocation=dict(shared_sleeves=dict(spot="5",earn="120",um="130"),
                    shared_settled="255", m6_reserved="125", withheld="0",m6_pending=False,occupied_s2={})
    return auth,native,allocation


def batch(factory,fresh,changed=None):
    parent,native,allocation=fresh
    stamp=gate.settled(OWNER,NOW,parent,native,allocation)
    payload=dict(authority=parent,now=NOW,principal="500",eligible_cash=stamp["cap"],venue=VENUE,
                 available_after_reservations=stamp["cap"],occupied={},m6_pending=False,
                 risk_passed=True,reconciled=True,paused=False,m6_gap="0",
                 owner_evidence=dict(shared_release=stamp,method=gate.METHOD,as_of_ms=NOW,
                                     native_digest=gate.fingerprint(native), capital_digest=gate.fingerprint(allocation)))
    _, rows=s2_runtime.prepare_batch(factory,OWNER,[plan()],**(payload | (changed or {})))
    return rows[0]


def test_last_lot_against_real_um_only_and_revoke(fresh,factory,monkeypatch):
    row=batch(factory,fresh)
    assert row["reason"]=="PLANNED"
    assert D(row["liquid_cap"])==125
    assert D("124")<D(row["reserve"])<=125
    assert row["funding_mode"]==MANUAL_PREFUND and row["method"]==gate.METHOD
    assert D(row["qty"])*(D(row["stop"])-D(row["entry"])) <= D("2.5")
    assert gate.check_entry(OWNER,NOW,row)==1
    monkeypatch.setattr(dispatch,"release_scope",lambda *_:("a"*64,NOW+12000))
    with pytest.raises(ValueError):
        gate.check_entry(OWNER,NOW,row)
    # No resurrection of ENTRY. Correlating already accepted own legs remains possible.
    assert gate.verify(OWNER,fresh[0],NOW,row[gate.FIELD],active=False)==125


def test_cash_room_still_requires_an_original_fenced_journal(fresh,factory,monkeypatch):
    row=batch(factory,fresh)
    def take(leg,**flags):
        return s2_execution.claim(factory,OWNER,leg,"ENTRY",now=NOW,recheck=lambda:True,**flags)
    with pytest.raises(ValueError):
        take(row)
    with pytest.raises(ValueError):
        take(row|{"liquid_cap":"300"},_fenced=True,reservation_clock=lambda:NOW)
    with pytest.raises(ValueError):
        take(row|{"reserve":"125.00000001"},_fenced=True,reservation_clock=lambda:NOW)
    with pytest.raises(ValueError):
        take(row,_fenced=True,reservation_clock=lambda:NOW+11000)
    with factory() as db:
        assert not s2_execution.ledger(db,OWNER)
    accepted=take(row,_fenced=True,reservation_clock=lambda:NOW)
    assert accepted["state"]=="CLAIMED" and accepted["dispatch"]=="RESERVED"


@pytest.mark.parametrize("conflict",["cash","held","reserved","short","cut","freshness","grant","off","risk"])
def test_no_extension_without_settled_owner_budget(factory,fresh,conflict,monkeypatch):
    doc,native,allocation=fresh
    if conflict=="held": allocation["withheld"]="1"
    if conflict=="reserved":allocation["m6_reserved"]="126"
    if conflict=="short":native["occupied_s2"]={"ATOM":"2"}
    if conflict=="freshness":native["observed_at"]-=40000
    if conflict=="grant":native["transfer_allowed"]=False
    if conflict=="off":monkeypatch.setattr(dispatch,"release_scope",lambda *a:("",0))
    if conflict=="risk":allocation["m6_pending"]=True
    with pytest.raises(ValueError):
        batch(factory,fresh,{"eligible_cash":"160"} if conflict=="cash" else {"available_after_reservations":"135"} if conflict=="cut" else None)
    with factory() as db:
        assert not s2_execution.ledger(db,OWNER)


@pytest.mark.parametrize("installed", [True,False])
def test_installed_default_requires_real_release_and_honors_controls(fresh,factory,monkeypatch,installed):
    if installed:
        monkeypatch.setenv(quant_ops.ENV,"private")
    else:
        monkeypatch.delenv(quant_ops.ENV,raising=False)
    row=batch(factory,fresh)
    def check(leg):
        return quant_ops.accepts(OWNER[0],"astar_entry",intent=leg,at=NOW)
    assert check(row) and gate.check_entry(OWNER,NOW,row)==1
    if installed:
        assert not check({k:v for k,v in row.items() if k!=gate.FIELD})
        assert not check(row|{"liquid_cap":"300"})
        assert not check(row|{"owner":[OWNER[0]+1,OWNER[1]]})
        assert not check(row|{gate.FIELD:row[gate.FIELD]|{"pin":"d"*64}})
    for override in (dict(astar_entry=False),dict(astar_limit_usdt=84)):
        monkeypatch.setattr(quant_ops,"operations",lambda *a,**kw:quant_ops.DEFAULT|override)
        with pytest.raises(ValueError):
            gate.check_entry(OWNER,NOW,row)
        if installed:
            assert not check(row)
