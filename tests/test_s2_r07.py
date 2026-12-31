"""Exact-case simulation with the original ledger and a GET-only fake native route."""
import json
from urllib.parse import parse_qs

import pytest

from tests.test_s2_protection_review import (factory, fixture, OWNER, NOW, MODE, TRADES, HISTORY,
        ACCOUNT, REGULAR, CONDITIONAL, ALGOS, ALGO, NativeReadError)
from backend.services.action import s2_protection_case as case
from backend.services.action.s2_entry_recovery import TIME, append
from backend.services.action.s2_execution import EVENT, FINAL, claim, ledger
from backend.services.action.models import AuditLog
from backend.services.action.spot_sizing import canonical
from backend.services.action.brokers.binance_s2_execution import ORDER


@pytest.fixture
def example(fixture,factory,monkeypatch):
    venue, book, stop, pages, calls=fixture
    opening, closing=pages[HISTORY]
    root=next(r for r in book.values() if r["action"]=="ENTRY")
    with factory() as db:
        # Represent a real double-fenced ENTRY and a claim with no proof of dispatch.
        records=db.query(AuditLog).filter_by(event_type=EVENT).order_by(AuditLog.id).all()
        initial=json.loads(records[0].payload)
        body=dict(initial,dispatch="IN_FLIGHT",dispatch_at=NOW+100)
        root.update(dispatch="IN_FLIGHT",dispatch_at=NOW+100)
        for record, data in zip(records,[initial|dict(dispatch="RESERVED"),body,root]):
            record.payload=canonical(data)
        append(db,stop)
    pages["/fapi/v1/multiAssetsMargin"]=dict(multiAssetsMargin=False)
    pages[ACCOUNT].update(totalOpenOrderInitialMargin="0",totalPositionInitialMargin="0",totalInitialMargin="0")
    for item in (opening,closing):
        item.setdefault("reduceOnly", False)
    money=[]
    for fill in pages[TRADES]:
        fill.update(commission="0.01",realizedPnl="-0.1" if fill["side"]=="BUY" else "0")
        for code,value in [("COMMISSION","-0.01"), ("REALIZED_PNL",fill["realizedPnl"])]:
            if value!="0":
                money.append(dict(asset="USDT", symbol=opening["symbol"],income=value,
                                  incomeType=code,tradeId=str(fill["id"]),tranId=len(money)+1))
    pages[case.INCOME]=money
    monkeypatch.setattr(case,"PAIR", case.seal([root,stop]))
    monkeypatch.setattr(case,"FILLS", case.seal([pages[HISTORY],pages[TRADES],money]))
    current=[NOW+3*3600_000]
    venue.clock=lambda:current[0]
    def read(config,method,path,query,headers):
        assert method=="GET"
        calls.append((method,path))
        params=parse_qs(query)
        if path==TIME:
            current[0]+=500
            value=dict(serverTime=current[0])
        elif path==ORDER:
            value=next(x for x in pages[HISTORY] if str(x["orderId"])==params["orderId"][0])
        elif path==ALGO and path not in pages:
            assert params["clientAlgoId"]==[stop["client_id"]]
            return 400,{},json.dumps({"code":-2013})
        else:
            value=pages[path]
        return 200,{},json.dumps(value)
    venue.transport=read
    def live():
        with factory() as db:
            return ledger(db,OWNER)
    return venue, live, root, stop, pages, current, calls


def test_atomic_retirement_after_two_independent_cuts_no_reopen(example,factory):
    venue,live,entry,stop,pages,clock,calls=example
    tick=case.watcher()
    before=live()
    def cycle():
        return tick(venue,factory,OWNER,live(),lambda e:e==entry)
    assert not cycle() and live()==before
    n=len(calls)
    assert not cycle() and len(calls)==n
    clock[0]+=case.MINUTE
    assert not cycle()
    book=live()
    assert {row["state"] for row in book.values()}=={case.RELEASED}<=FINAL
    assert case.validate_pair(book,OWNER)["review"]["evidence"][-1]["exchange_outcome"]=="UNKNOWN"
    assert "native_ref" not in book[stop["key"]]
    assert claim(factory,OWNER,entry["intent"],"ENTRY",now=NOW,recheck=lambda:True) is None
    assert claim(factory,OWNER,stop["intent"],"STOP",now=NOW,recheck=lambda:True) is None
    restarted=case.watcher()
    assert restarted(venue,factory,OWNER,live(),None) and live()==book
    clock[0]+=300_001
    pages[ALGO]={"algoId":123}
    assert not restarted(venue,factory,OWNER,live(),None)
    assert live()[stop["key"]]["state"]==case.CONFLICT
    assert all(m=="GET" for m,p in calls)


@pytest.mark.parametrize("fault",["permission","trade","fund","conditional","owner","prior","late","active",
                                  "nonce","changed","child","history","trigger","ref","clock","risk","balance"])
def test_doubt_keeps_originals(factory,example,fault,monkeypatch):
    venue,live,entry,stop,pages,clock,calls=example
    tick=case.watcher()
    def cycle():
        return tick(venue,factory,OWNER,live(),lambda _:fault!="permission")
    before=live()
    assert not cycle()
    clock[0]+=case.MINUTE
    if fault=="trade": pages[TRADES][0]["commission"]="0.02"
    if fault=="fund": pages[case.INCOME].pop()
    if fault=="conditional": pages[CONDITIONAL]=[{}]
    if fault=="owner": venue.config.account_id="other"
    if fault=="prior": monkeypatch.setattr(case,"PAIR","f"*64)
    if fault=="late": clock[0]+=600001
    if fault=="active": pages[ACCOUNT]["positions"]=[dict(symbol="OTHER",positionAmt="1")]
    if fault=="nonce": pages[HISTORY][0]["clientOrderId"]="wrong"
    if fault=="changed": pages[REGULAR]=[{}]
    if fault=="child": pages[ALGOS]=[dict(actualOrderId="6")]
    if fault=="history": pages[HISTORY]*=500
    if fault=="trigger": pages[ALGO]={"algoId":888,"algoStatus":"NEW"}
    if fault=="ref": pages[TRADES][1]["orderId"]=5
    if fault=="clock": clock[0]+=47*3600_000
    if fault=="risk": pages["/fapi/v3/positionRisk"]=[dict(positionAmt="-3")]
    if fault=="balance": pages[ACCOUNT]["totalInitialMargin"]="1"
    if fault=="prior":
        assert case.pair(live()) is None  # Routed to the original claim handler.
    else:
        assert not cycle()
    assert live()==before and all(m=="GET" for m,_ in calls)


def test_cold_restart_does_not_promote_before_original_preflight(example, factory, monkeypatch):
    from backend.services.action.s2_private_evidence import ManualEvidence
    from backend.services.action.s2_astar import METHOD
    venue, live, entry, stop, pages, clock, calls = example
    proof = object.__new__(ManualEvidence)
    proof.factory=factory
    proof.owner=OWNER
    proof.connected=lambda *_:True
    proof.recovery_only=False
    assert proof.has_own_risk(clock[0]) and proof.recovery_only
    assert proof._entry_recovery == {entry["key"], stop["key"]}
    assert not proof.resume_flat(OWNER,clock[0])
    tick=case.watcher()
    def stream():
        return tick(venue,factory,OWNER,live(),lambda _:True)
    assert not stream()
    clock[0]+=90_000
    assert not stream()
    clock[0]+=case.MINUTE
    assert stream()
    proof.approved=lambda *_: False
    assert not proof.resume_flat(OWNER,clock[0]) and proof.recovery_only
    proof.approved=lambda who,method,_: who==OWNER and method==METHOD
    def deny():raise ValueError("S2_STARTUP_CUT_UNQUALIFIED")
    proof.check_startup=deny
    with pytest.raises(ValueError):proof.resume_flat(OWNER,clock[0])
    assert proof.recovery_only
    proof.check_startup=lambda:None
    assert proof.resume_flat(OWNER, clock[0]) and not proof.recovery_only


def test_case_is_not_a_generic_close_and_contests_are_permanent(example, factory):
    native,live,root,stop,_,clock,calls=example
    tick=case.watcher()
    cycle=lambda:tick(native,factory,OWNER,live(),lambda _:True)
    assert not cycle()
    clock[0]+=case.MINUTE
    with factory() as db:
        append(db,root | dict(proof="other"))
    assert not cycle() and live()[stop["key"]]==stop
    assert not case.pair(live())
    assert not case.pair({entry["key"]:entry for entry in (root,stop | dict(client_id="foreign"))})


def test_atomic_close_cannot_lose_sibling(example, factory, monkeypatch):
    venue,live,entry,stop,_,current,_=example
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    tick=case.watcher()
    before=live()
    assert not tick(venue,factory,OWNER,before,lambda _:True)
    current[0]+=case.MINUTE
    with factory() as db:
        engine=db.get_bind()
    n=[]
    def fail(conn,cursor,stmt,params,ctx,many):
        if "INSERT INTO audit_logs" in stmt:
            n.append(True)
            if len(n)==2:
                raise OperationalError("rollback",{},None)
    event.listen(engine,"before_cursor_execute",fail)
    try:
        with pytest.raises(OperationalError):
            tick(venue,factory,OWNER,before,lambda _:True)
    finally:
        event.remove(engine,"before_cursor_execute",fail)
    assert len(n)==2 and live()==before


def test_protection_stage_classification_does_not_modify_claim(example,factory):
    venue,live,entry,stop,_,current,_=example
    old=live()
    case.record_wire(factory,OWNER,stop,"LOCAL_PROOF",current[0])
    with factory() as db:
        item,=db.query(AuditLog).filter_by(event_type="s2_astar_protection_observation").all()
        assert set(json.loads(item.payload))=={"claim","stage","at","original_state","retry"}
        assert stop["client_id"] not in item.payload and json.loads(item.payload)["retry"] is False
    for bad in ("\nsecret", "LOCAL_VETO ", "RESEND"):
        with pytest.raises(ValueError):
            case.record_wire(factory,OWNER,stop,bad,current[0])
    assert live()==old


@pytest.mark.parametrize("response",["lost", "rejected", "mismatch", "wrong_order","wrong_mode","valid"])
def test_each_leg_must_be_read_back_by_its_reference(example, factory, response):
    venue,live,entry,stop,pages,clock,calls=example
    from backend.services.action.brokers.binance_s2_execution import ALGO
    from backend.services.action.spot_sizing import fingerprint
    from backend.services.action.s2_astar import METHOD
    intent=stop["intent"]
    cid=lambda name:"s2-"+fingerprint([OWNER,METHOD,intent["sample_id"],name,intent["sequence"]])[:29]
    # Fake wire only. Isolate the two-leg contract independently of the historical case.
    from urllib.parse import parse_qs
    wire=[]
    def fake(cfg,method,path,query,headers):
        wire.append((method,path))
        params = {k:v[0] for k,v in parse_qs(query).items()}
        if path==TIME:
            return 200,{},json.dumps(dict(serverTime=clock[0]))
        assert path==ALGO
        if method=="POST":
            assert params["type"] == "TAKE_PROFIT_MARKET"
            if response=="lost":raise TimeoutError()
            if response=="rejected":return 400,{},json.dumps(dict(code=-1111))
            fake.receipt=params|dict(algoId=71,orderType=params["type"],algoStatus="NEW",
                                     closePosition=False,priceProtect=False)
            return 200,{},json.dumps(fake.receipt)
        data=fake.receipt.copy()
        assert params["clientAlgoId"]==cid("TAKE")
        if response=="mismatch": data["quantity"]="0"
        if response=="wrong_order":data["algoId"]=72
        if response=="wrong_mode":data["positionSide"]="LONG"
        return 200,{},json.dumps(data)
    venue.transport=fake
    # Use a clean isolated cohort, never authorize a sibling on the disputed position.
    other=intent | dict(sample_id="f"*64)
    intent=other
    result=venue.execute_once(factory,OWNER,intent,"TAKE",qualify=lambda *_:True)
    if response=="valid":
        assert result=="ACCEPTED_VERIFY"
    else:
        assert result in ("S2_PROTECTION_RECONCILIATION_BLOCKED","QUERY_ONLY_ALERT")
    assert venue.execute_once(factory,OWNER,intent,"TAKE",qualify=lambda *_:True)=="QUERY_ONLY"
    assert wire.count(("POST",ALGO))==1
