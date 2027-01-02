"""Deterministic owner evidence and the original isolated SQLite funding journal only."""
from copy import deepcopy
from decimal import Decimal as D

import pytest

from backend.services.action import s2_execution as journal, s2_wallet_roll as roll
from tests.test_s2_shared_r07 import (NOW, OWNER, plan, intent, factory, cut, dynamic_case, case,
                                      private_case, native_batch, prefund_receipts, owner_receipts)  # noqa: F401


def record(factory, auth, op, amount, at, wallets, history, ref="41", *, corrupt=None):
    value = D(amount)
    before = {k:D(v) for k,v in wallets.items()}
    delta = dict(zip(("spot","um","earn"), {"REDEEM":(value,0,-value),"SPOT_TO_UM":(-value,value,0),
                                            "UM_TO_SPOT":(value,-value,0),"SUBSCRIBE":(-value,0,value)}[op]))
    after = {k:str(before[k]+delta[k]) for k in before}
    leg = intent() | dict(amount=amount, product="USDT001", authority=auth["authorization_ref"])
    row = journal.claim(factory, OWNER, leg, op, now=at, recheck=lambda:True)
    native = dict(asset="USDT", amount=amount)
    if op in {"REDEEM","SUBSCRIBE"}:
        native.update(time=at, productId="USDT001")
        if op=="REDEEM":
            native.update(redeemId=ref,status="PAID",destAccount="SPOT")
        else:
            native.update(purchaseId=ref,status="SUCCESS",sourceAccount="SPOT")
    else:
        native.update(tranId=ref,timestamp=at,status="CONFIRMED",
                      type="MAIN_UMFUTURE" if op=="SPOT_TO_UM" else "UMFUTURE_MAIN")
    proof = dict(client_id=row["client_id"], native_ref=ref, owner=OWNER, operation=op, asset="USDT",
                 status="SETTLED", history_complete=True, other_activity=False, records=[native | (corrupt or {})],
                 opening_at=at, closing_at=at+1, amount=amount, before=wallets, after=after)
    journal.observe_result(factory, OWNER, row["key"],client_id=row["client_id"], state="RECONCILED",
                           native_ref=ref,proof=proof)
    history[row["key"]]=proof
    return after


def replay(factory, auth, balances, archive, **replace):
    with factory() as session:
        rows=journal.ledger(session, OWNER)
    options=dict(observed=NOW+10, wallets=balances, sample_id=plan().sample_id,
                 authority=auth["authorization_ref"],receipts=archive)
    return roll.replay(OWNER, rows, **(options | replace))


def test_fresh_plan_and_no_resend_when_receipt_lost(cut, dynamic_case, factory):
    simulate, batch, auth = cut
    hooks = dynamic_case[3]
    def read(owner, auth):
        wallet = hooks["native_read"](owner, auth)
        return wallet, hooks["allocation_read"](owner, auth, wallet), [plan()]
    def tick(**edits):
        args = dict(read_cut=read,clock=lambda:NOW, authority_read=lambda *_:auth,
                    sample_id=plan().sample_id, receipts={}, redemption_quota="200",
                    redemption_minimum=".01",transfer_limit="200")
        return roll.next_leg(factory,OWNER, **(args | edits))
    outcome=simulate()
    assert tick()==("REDEEM", outcome["amount"])
    times=iter([NOW,NOW,NOW+60000])
    with pytest.raises(ValueError):
        tick(clock=lambda:next(times))
    docs=iter([auth,None])
    with pytest.raises(ValueError):
        tick(authority_read=lambda *_:next(docs))
    assert tick(sample_id="new") == ("SIGNAL_GONE", "0")
    with pytest.raises(ValueError):
        tick(authority_read=lambda *a:None)
    row = journal.claim(factory,OWNER,intent()|dict(amount=outcome["amount"], product="USDT001"),
                        "REDEEM",now=NOW,recheck=lambda:True)
    assert tick(read_cut=None)==("QUERY_ONLY","0")
    refs=dict(native_ref="7",client_id=row["client_id"])
    journal.observe_result(factory, OWNER,row["key"],**refs,state="ACCEPTED",proof=refs)
    assert tick(read_cut=None)==("QUERY_ONLY","0")


@pytest.mark.parametrize("path",[("REDEEM","SPOT_TO_UM"), ("UM_TO_SPOT","SUBSCRIBE")])
def test_round_trip_after_process_restart(factory,cut,path):
    _,_,auth=cut
    opening=dict(spot="1", um="20", earn="170")
    archive={}
    wallets=record(factory,auth,path[0],"5",NOW,opening,archive)
    assert replay(factory,auth,wallets,archive)==path[:1]
    balances=record(factory,auth,path[1],"5",NOW+2,wallets,archive,"42")
    assert replay(factory,auth,balances,archive)==path
    with pytest.raises(ValueError):
        replay(factory,auth,balances,archive,observed=NOW+2)
    with pytest.raises(ValueError):
        replay(factory,auth,balances|{"spot":"5"},archive)
    with pytest.raises(ValueError):
        replay(factory,auth,balances,archive,authority="new")
    with pytest.raises(ValueError):
        replay(factory,auth,balances,{})
    altered=deepcopy(archive)
    next(iter(altered.values()))["records"][0]["amount"]="4"
    with pytest.raises(ValueError):
        replay(factory,auth,balances,altered)


@pytest.mark.parametrize("op,edit", [
    ("SPOT_TO_UM",{"type":"UMFUTURE_MAIN"}), ("UM_TO_SPOT",{"status":"PENDING"}),
    ("REDEEM",{"destAccount":"FUNDING"}), ("SUBSCRIBE",{"sourceAccount":"FUNDING"}),
    ("SUBSCRIBE",{"amtFromFunding":"1"}), ("SUBSCRIBE",{"productId":"OTHER"}), ("REDEEM",{"redeemId":"foreign"}),
    ("SPOT_TO_UM",{"timestamp":NOW-1}), ("UM_TO_SPOT",{"amount":"6"}),
    ("REDEEM",{"status":"WAITING"}), ("UM_TO_SPOT",{"asset":"USDC"}),
])
def test_native_receipt_must_match_even_if_totals_conserve(factory,cut,op,edit):
    archive={}
    _,_,auth=cut
    current=record(factory,auth,op,"5",NOW,dict(spot="10",um="10",earn="10"),archive,corrupt=edit)
    with pytest.raises(ValueError):
        replay(factory,auth,current,archive)


def test_same_hour_qualified_cut_does_not_write_or_register(factory, dynamic_case, cut):
    from types import SimpleNamespace
    projection, batch, auth=cut
    reads=SimpleNamespace(authority_read=lambda *_:auth, signal_read=lambda *_:[plan()])
    reads_seen=[]
    def capture():
        reads_seen.append(1)
        return batch

    def once(**change):
        return roll.inspect_cycle(factory, OWNER, **(dict(
            readers=reads, snapshot=capture, clock=lambda:NOW, decision=plan().decision,
            history_read=lambda *_:{}, redemption_quota="200", redemption_minimum=".01",
            transfer_limit="200") | change))

    assert once()==("REDEEM", projection()["amount"])
    assert reads_seen == [1]
    batch["risk"]["m6_gap"]="3"
    assert once()==("M6_PRIORITY","0")
    batch["risk"]["m6_gap"]="0"
    assert once(redemption_quota="0")[0] == "CASH_OBSERVED"
    reads_seen.clear()
    reads.signal_read = lambda *_:[]
    assert once() == ("IDLE","0")
    assert once(clock=lambda: NOW+60_000)==("SIGNAL_EXPIRED","0")
    assert reads_seen == []
    values=iter([[plan()],[plan("SOL")]])
    reads.signal_read=lambda *_:next(values)
    with pytest.raises(ValueError):
        once()
    with factory() as session:
        assert not journal.ledger(session,OWNER)


def test_replay_rejects_unrelated_receipt_and_wrong_direction(factory,cut):
    _,_,auth=cut
    opening=dict(spot="3", um="21", earn="30")
    evidence={}
    balances=record(factory,auth,"UM_TO_SPOT","2",NOW,opening,evidence)
    assert replay(factory,auth,balances,evidence)==("UM_TO_SPOT",)
    with pytest.raises(ValueError):
        replay(factory,auth,balances,evidence,sample_id="other")
    with pytest.raises(ValueError):
        replay(factory,auth,balances,evidence | {"spare":{}})
    balance=record(factory,auth,"SPOT_TO_UM","2",NOW+2,balances,evidence,"924")
    with pytest.raises(ValueError):
        replay(factory,auth,balance,evidence)
