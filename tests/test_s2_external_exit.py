"""Offline external terminal conditions. No real account or order route."""
from copy import deepcopy
from decimal import Decimal
import json

import pytest

from tests.test_s2_realized_bridge import cut, example, fixture, factory, OWNER, NOW, HISTORY, TRADES
from tests.test_s2_protection_review import ALGOS, REGULAR
from backend.services.action import s2_protection_case as case, s2_external_exit as ext
from backend.services.action import s2_realized_bridge as bridge
from backend.services.action.s2_execution import EVENT, FINAL, claim, ledger, observe_result
from backend.services.action.models import AuditLog
from backend.services.action.spot_sizing import canonical


@pytest.fixture
def pending(cut,factory,example,monkeypatch):
    read, prior, proof, live, calls = cut
    venue, _, old, _, pages, clock, _ = example
    at = clock[0]+2*3600000
    intent = old["intent"] | dict(sample_id="e"*64, asset="ALGO", ready=at,expiry=at+60000)
    root=claim(factory,OWNER,intent,"ENTRY",now=at,recheck=lambda:True)
    observe_result(factory,OWNER,root["key"],client_id=root["client_id"],state="ACCEPTED",
                   native_ref="5",proof={"client_id":root["client_id"],"native_ref":"5"})
    stop=claim(factory,OWNER,intent | dict(remaining_short=intent["qty"],sequence=1),"STOP",
               now=at+23000,recheck=lambda:True)
    with factory() as db:
        rows=db.query(AuditLog).filter_by(event_type=EVENT).order_by(AuditLog.id.desc()).limit(3).all()[::-1]
        data=[json.loads(rows[0].payload),json.loads(rows[0].payload),json.loads(rows[1].payload)]
        data[0].update(dispatch="RESERVED")
        for v in data[1:]:
            v.update(dispatch="IN_FLIGHT",dispatch_at=at+100)
        for row,body in zip(rows,data):
            row.payload=canonical(body)
        from backend.services.action.s2_entry_recovery import append
        append(db,stop)
    entry=live()[root["key"]]
    case.record_wire(factory,OWNER,stop,"LOCAL_PROOF",at+23500)
    with factory() as db:
        receipt=json.loads(db.query(AuditLog).order_by(AuditLog.id.desc()).first().payload)
    monkeypatch.setattr(ext,"SOURCE",case.seal([data+[stop],receipt]))
    monkeypatch.setattr(ext,"CLAIMS",case.seal([entry,stop]))
    sym="ALGOUSDT"
    for x in pages[HISTORY]+pages[TRADES]+pages[case.INCOME]:
        x["symbol"]=sym
        x["time"]=at+5000 if x.get("orderId")==5 else at+55000
    pages[HISTORY][0]["clientOrderId"]=entry["client_id"]
    pages[TRADES][-1]["realizedPnl"]="0.45"
    for x in pages[case.INCOME]:
        if x["incomeType"]=="REALIZED_PNL":
            x["income"]="0.45"
        x["tranId"]+=100
    q=intent["qty"]
    partial=dict(symbol=sym,positionSide="SHORT",side="BUY",quantity=q,algoType="CONDITIONAL",
                 workingType="CONTRACT_PRICE",priceProtect=True,closePosition=False,reduceOnly=True,
                 createTime=at+25000,updateTime=at+55002)
    pages[ALGOS]=[dict(partial,algoId=99,clientAlgoId="user-1",algoStatus="EXPIRED",triggerTime=0,
                       actualOrderId="",orderType="STOP_MARKET",triggerPrice=intent["stop"]),
                  dict(partial,algoId=100,clientAlgoId="user-2",algoStatus="FINISHED",triggerTime=at+54999,
                       actualOrderId="6",actualType="MARKET",actualQty=q,
                       orderType="TAKE_PROFIT_MARKET",triggerPrice=intent["take"])]
    monkeypatch.setattr(ext,"PARENTS",case.seal(pages[ALGOS]))
    monkeypatch.setattr(ext,"SETTLEMENT",case.seal([pages[HISTORY],pages[TRADES],pages[case.INCOME]]))
    clock[0]=at+2*3600000
    from tests.test_s2_protection_review import ALGO
    from urllib.parse import parse_qs
    transport=venue.transport
    def lookup(cfg, method, path, query, headers):
        assert method=="GET"
        if path==ALGO and parse_qs(query)["clientAlgoId"]==[stop["client_id"]]:
            calls.append((method,path))
            return 400,{},json.dumps({"code":-2013})
        return transport(cfg, method, path, query, headers)
    venue.transport=lookup
    check=case.watcher()
    def tick(enabled=True):
        return check(venue,factory,OWNER,live(),lambda leg:enabled and leg==entry)
    return tick,live,entry,stop,pages,clock,calls,prior,read


def retire(pending):
    tick,live,root,stop,pages,clock,calls,*_=pending
    assert tick() is False
    assert live()[stop["key"]]==stop
    clock[0]+=case.MINUTE
    assert tick() is False
    assert live()[stop["key"]]["state"]==ext.RETIRED


def test_exact_case_no_replay_or_new_authority(pending,factory):
    tick,live,root,stop,pages,clock,calls,*_=pending
    retire(pending)
    closed=live()
    assert all(r["state"] in FINAL for r in closed.values())
    assert case.validate_pair(closed,OWNER)["review"]["auth"]==case.AUTHORIZATION
    assert ext.confirm(closed,OWNER)["review"]["evidence"][1]["exchange_outcome"]=="UNKNOWN"
    assert "native_ref" not in closed[stop["key"]]
    clock[0]+=case.MINUTE
    assert tick() is True and live()==closed
    assert claim(factory,OWNER,stop["intent"],"STOP",now=clock[0],recheck=lambda:True) is None
    assert all(m=="GET" for m,_ in calls)
    clock[0]+=5*case.MINUTE
    pages[ALGOS].append(dict(clientAlgoId=stop["client_id"]))
    assert tick() is False and live()[stop["key"]]["state"]==case.CONFLICT
    assert tick() is False


@pytest.mark.parametrize("fault", ["no_auth","off_ref","missing_cash","transfer","altered","later","early",
                                  "proof","history","new_fills","open","other","stale","extra","restart"])
def test_two_reads_never_bypass(fault,pending,factory,monkeypatch,example):
    tick,live,root,stop,pages,clock,calls,*_=pending
    before=live()
    assert not tick()
    clock[0]+=case.MINUTE
    if fault=="off_ref": pages[ALGOS][-1]["actualOrderId"]="8"
    if fault=="missing_cash": pages[case.INCOME].pop()
    if fault=="transfer": pages[case.INCOME][0]["incomeType"]="TRANSFER"
    if fault=="altered": pages[TRADES][-1]["commission"]="0.05"
    if fault=="later": pages[case.ALGOS].append(dict(clientAlgoId=stop["client_id"]))
    if fault=="early": clock[0]-=case.MINUTE
    if fault=="proof": monkeypatch.setattr(ext,"SOURCE","a"*64)
    if fault=="history": monkeypatch.setattr(ext,"CLAIMS",case.PAIR)
    if fault=="new_fills": monkeypatch.setattr(ext,"SETTLEMENT",case.FILLS)
    if fault=="open": pages[REGULAR]=[{}]
    if fault=="other": pages[case.ACCOUNT]["positions"]=[dict(symbol="OTHER",positionAmt="1")]
    if fault=="stale": clock[0]+=601000
    if fault=="extra": pages[HISTORY].append(pages[HISTORY][0])
    if fault=="restart":
        assert case.watcher()(example[0],factory,OWNER,live(),lambda _:True) is False
    else:
        assert not tick(fault!="no_auth")
    assert live()==before and all(m=="GET" for m,_ in calls)


def test_signed_projection_once_and_cap(pending,factory):
    tick,live,root,stop,pages,clock,calls,prior,read=pending
    retire(pending)
    clock[0]+=1
    inp=bridge.released_entry(factory,OWNER)
    leg=inp["external_exit"]
    assert leg["owner"]==OWNER
    assert inp["review"]["recorded_at"] < leg["claimed_at"]-case.MINUTE*60
    assert leg["claimed_at"]<leg["review"]["recorded_at"]<clock[0]
    assert leg["review"]["evidence"][1]["fills"]==ext.SETTLEMENT
    merged=deepcopy(prior)
    merged.update(end=clock[0],external=dict(orders=pages[HISTORY],trades=pages[TRADES]))
    merged["events"]=sorted(merged["events"]+pages[case.INCOME],key=lambda x:(x["incomeType"],x["tranId"]))
    def calc(amount,**patch):
        return read(history=dict(r07_close=merged),balance=Decimal(amount),
                    available=Decimal(amount),through=clock[0],**patch)
    assert calc("107.31")==Decimal(100)
    assert calc("107.31")==Decimal(100)
    for amount in ["107.32","107","106.88","107.31000001"]:
        with pytest.raises(ValueError):
            calc(amount)
    for mut in (lambda m:m["events"].pop(),lambda m:m["events"].append(m["events"][-1]),
                lambda m:m["external"]["orders"].reverse(),lambda m:m.pop("external"),
                lambda m:m["external"]["trades"][-1].update(symbol="FOREIGN"),
                lambda m:m["events"][-1].update(incomeType="TRANSFER")):
        saved=deepcopy(merged)
        mut(merged)
        with pytest.raises((ValueError,KeyError)):calc("107.31")
        merged=saved



def test_resume_must_pass_startup_and_keep_approval(pending, factory):
    from backend.services.action.s2_private_evidence import ManualEvidence
    from backend.services.action.s2_astar import METHOD
    tick,live,entry,stop,pages,clock,calls,*_=pending
    gate = object.__new__(ManualEvidence)
    gate.factory, gate.owner, gate.recovery_only = factory,OWNER,False
    gate.connected=lambda *_:True
    assert gate.has_own_risk(clock[0]) and gate.recovery_only
    assert not gate.resume_flat(OWNER,clock[0])
    retire(pending)
    gate.approved=lambda *_:False
    assert not gate.resume_flat(OWNER,clock[0]) and gate.recovery_only
    gate.approved=lambda who,method,at: who==OWNER and method==METHOD
    def deny():raise ValueError("NO_CURRENT_CUT")
    gate.check_startup=deny
    with pytest.raises(ValueError):
        gate.resume_flat(OWNER,clock[0])
    assert gate.recovery_only
    gate.check_startup=lambda:None
    assert gate.resume_flat(OWNER,clock[0]) and not gate.recovery_only
    assert not gate.has_own_risk(clock[0])
    assert all(m=="GET" for m,_ in calls)


@pytest.mark.parametrize("defect",["record","dispatch","receipt","initial","duplicate","missing","claim","legacy"])
def test_no_tombstone_election_or_history_rewrite(factory,pending,defect):
    _,live,entry,stop,_,_,_,*_=pending
    retire(pending)
    with factory() as db:
        sequence=db.query(AuditLog).order_by(AuditLog.id).all()
        journals=[r for r in sequence if r.event_type==EVENT]
        chosen= journals[-1]
        if defect=="receipt": chosen=next(x for x in sequence if x.event_type=="s2_astar_protection_observation")
        if defect=="dispatch": chosen=journals[-5]
        if defect=="initial": chosen=journals[-6]
        payload=json.loads(chosen.payload)
        if defect=="missing":db.delete(chosen)
        elif defect=="duplicate":db.add(AuditLog(event_type=EVENT,payload=chosen.payload))
        else:
            if defect=="record":payload["review"]["history"]="a"*64
            if defect=="receipt":payload["retry"]=True
            if defect=="dispatch":payload["dispatch"]="RESERVED"
            if defect=="initial":payload["claimed_at"]+=100
            if defect=="claim":payload["client_id"]="forged"
            if defect=="legacy":payload["state"]=case.RELEASED
            chosen.payload=canonical(payload)
        db.commit()
    with pytest.raises((ValueError,KeyError)):
        live()


def test_review_survives_restart_and_never_reissues(pending,factory,example):
    tick,live,entry,stop,pages,clock,calls,*_=pending
    retire(pending)
    snapshot=live()
    check=case.watcher()
    assert check(example[0],factory,OWNER,live(),None)
    clock[0]+=case.MINUTE
    assert check(example[0],factory,OWNER,live(),None)
    assert all(m=="GET" for m,_ in calls)
    assert live()==snapshot
    with factory() as db:
        assert db.query(AuditLog).filter_by(event_type=EVENT).count()==12

@pytest.mark.parametrize("fault",["later","duplicate","previous_removed","unlinked","wrong_hash","substitute",
                                 "wrong_start","wire_race","unknown_leg","conflict","previous_only"])
def test_closed_review_cannot_bootstrap_another_disposition(pending, factory, monkeypatch, fault):
    from backend.services.action.spot_sizing import fingerprint
    tick,live,entry,stop,pages,clock,calls,*_=pending
    retire(pending)
    flat=live()
    evidence=flat[stop["key"]]
    if fault=="duplicate":
        for key in (entry["key"],stop["key"]):
            flat["foreign"+key]=flat[key]
    elif fault=="previous_removed":
        flat={k:v for k,v in flat.items() if v["state"]!=case.RELEASED}
    elif fault=="conflict":
        flat[stop["key"]]=evidence|dict(state=case.CONFLICT)
    elif fault=="previous_only":
        flat.pop(stop["key"])
    else:
        review=deepcopy(evidence["review"])
        if fault=="later":review["evidence"][0]["through_ms"]=review["evidence"][1]["from_ms"]-1
        if fault=="wrong_hash":review["history"]=case.seal([])
        if fault=="wrong_start":review["evidence"][0]["from_ms"]=True
        if fault=="wire_race":
            for r in review["evidence"]:r["original_dispatch"]="SENT"
        if fault=="unknown_leg":
            for r in review["evidence"]:r["exchange_outcome"]="REJECTED"
        if fault=="substitute":review["auth"]=case.AUTHORIZATION
        if fault=="unlinked":
            for r in review["evidence"]:r["fills"]=case.FILLS
        for row in (entry,stop):
            flat[row["key"]]=flat[row["key"]]|dict(review=review,proof_digest=fingerprint([row,ext.RETIRED,review]))
    with pytest.raises((ValueError,KeyError)):ext.confirm(flat,OWNER)
    assert live()[stop["key"]]==evidence
    assert all(verb=="GET" for verb,_ in calls)
