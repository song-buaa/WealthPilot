"""Private fixture with no venue route or permission. Evidence is never a retry permit."""
import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from tests.test_s2_entry_recovery import factory, NOW, OWNER, plan
from backend.services.action import s2_telegram as tg
from backend.services.action.s2_protection_review import exposure, check_parent
from backend.services.action.s2_entry_recovery import ALGOS, TRADES, HISTORY, MODE, NativeReadError
from backend.services.action.s2_native_protection import ACCOUNT, REGULAR, CONDITIONAL
from backend.services.action.s2_runtime import command
from backend.services.action.s2_execution import claim, ledger, observe_result
from backend.services.action.s2_heartbeat import Heartbeat
from backend.services.action.brokers.binance_s2_execution import ALGO, S2NativeExecution


@pytest.fixture
def fixture(factory):
    m=plan() | dict(signal_hash="a"*64)
    asset=m["asset"]
    sym=asset+"USDT"
    root=claim(factory,OWNER,m,"ENTRY",now=NOW,recheck=lambda:True)
    observe_result(factory,OWNER,root["key"],client_id=root["client_id"],state="ACCEPTED",
                   native_ref="5",proof={"client_id":root["client_id"],"native_ref":"5"})
    stop=claim(factory,OWNER,m | dict(remaining_short=m["qty"],sequence=1),"STOP",
               now=NOW+23000,recheck=lambda:True)
    with factory() as db:
        book=ledger(db,OWNER)
    qty=m['qty']
    leg=dict(symbol=sym,positionSide="SHORT",origQty=qty,executedQty=qty,status="FILLED")
    opening=dict(leg,orderId=5,clientOrderId=root["client_id"],type="LIMIT",side="SELL",price=m["entry"])
    closing=dict(leg,orderId=6,clientOrderId="external",type="MARKET",side="BUY",reduceOnly=True)
    fill=dict(symbol=sym,qty=qty,positionSide="SHORT",commissionAsset="USDT")
    pages={MODE:{"dualSidePosition":True},REGULAR:[],CONDITIONAL:[],ACCOUNT:{"positions":[]},
           "/fapi/v3/positionRisk":[],ALGOS:[],HISTORY:[opening,closing],
           TRADES:[dict(fill,side="SELL",orderId=5,id=7,time=NOW+5000),
                   dict(fill,side="BUY",orderId=6,id=8,time=NOW+55000)]}
    calls=[]
    def read(cfg,method,path,*_):
        calls.append((method,path))
        assert method=="GET"
        if path==ALGO:
            return 400,{},json.dumps({"code":-2013})
        return 200,{},json.dumps(pages[path])
    cfg=SimpleNamespace(https_connect_port=443,api_key="offline",api_secret="offline",account_id=OWNER[1])
    native=S2NativeExecution(cfg,lambda:NOW+61000,transport=read)
    return native,book,stop,pages,calls


def test_flat_external_is_not_ledger_final(factory,fixture):
    native,book,row,pages,calls=fixture
    with pytest.raises(NativeReadError) as error:
        native.recover_claim(factory,OWNER,row["key"])
    assert error.value.reason=="ALGO_ABSENT"
    assert native.protection_review(factory,OWNER,row)=="EXTERNAL_FLAT"
    count=len(calls)
    assert native.protection_review(factory,OWNER,row) is None
    with factory() as db:
        assert ledger(db,OWNER)==book
    assert len(calls)==count and all(m=="GET" for m,_ in calls)


@pytest.mark.parametrize("fault",["partial","wrong_symbol","targeted","missing","commission","stale","order",
                                  "unknown","claim","lag","reopened","throttle","another"])
def test_ambiguous_flat_is_not_recovery(fixture,fault):
    native,book,row,p,calls=fixture
    if fault=="partial":p[TRADES][-1]["qty"]="0.000001"
    if fault=="wrong_symbol":p[HISTORY][-1]["symbol"]="OTHER"
    if fault=="targeted":p[HISTORY][-1]["clientOrderId"]="s2-owned"
    if fault=="missing":p[TRADES].pop()
    if fault=="commission":p[TRADES][1]["commissionAsset"]="OTHER"
    if fault=="stale":native.clock=lambda:NOW+6*86400000
    if fault=="order":p[CONDITIONAL]=[{}]
    if fault=="unknown":p[ALGOS]=[{}]
    if fault=="claim":row["client_id"]="tampered"
    if fault=="lag":p[REGULAR]=[{}]
    if fault=="reopened":p[ACCOUNT]["positions"]=[dict(symbol=p[HISTORY][0]['symbol'],positionSide="SHORT",positionAmt="-1")]
    if fault=="throttle":p[TRADES]=[{}]*1000
    if fault=="another":p[HISTORY].append(dict(p[HISTORY][-1]))
    with pytest.raises((ValueError,NativeReadError)):
        exposure(native,book,OWNER,row)
    assert not any(m!="GET" for m,_ in calls)


def test_live_or_later_external_close_explains_but_never_unlocks(fixture, tmp_path, factory):
    native,book,row,p,calls=fixture
    intent=row["intent"]
    name=intent["asset"]
    fact=dict(symbol=name+"USDT",positionSide="SHORT",positionAmt="-"+intent["qty"])
    p[ACCOUNT]["positions"]=[fact]
    p["/fapi/v3/positionRisk"]=[fact]
    assert exposure(native,book,OWNER,row)=="EXPOSED"
    for offset,cut,expected in ((0,"EXPOSED","未见有效"), (61_000,"EXTERNAL_FLAT","外部"),(250_000,None,"止损")):
        now=NOW+61_000+offset
        monitor=Heartbeat(factory,OWNER,lambda:now,root=tmp_path,market=lambda _:None,scan=lambda *_:[])
        if not offset: monitor.confirmed_position(name)
        if cut:monitor.exposure_receipt(row["key"],cut)
        monitor.completed("QUERY_ONLY_ALERT")
        snap=json.loads((tmp_path/"s2-incidents.json").read_bytes())
        view=tg.context(snap)
        text=tg.summarize({k:[dict(stage="OPEN",at=now,view=view)] for k in view["active"]},now,False)
        assert expected in text and name in text and "保护" in text
        assert row["client_id"] not in text
        if cut=="EXTERNAL_FLAT":
            assert name not in snap["live_positions"] and "SHORT_OPEN_"+name not in view["active"]
            assert "勿" in text and "已做空" not in text
        assert not view["flat"] or cut=="EXTERNAL_FLAT"
    with factory() as db:
        assert ledger(db,OWNER)==book


def test_read_after_authorization_preserves_veto_and_cutoff(fixture):
    native,_,_,_,_=fixture
    timeline=[]
    at=[NOW]
    def qualify():
        timeline.append("check")
        at[0]+=1000
        return True
    def isolated(config,method,path,query,headers):
        assert int(parse_qs(query)["timestamp"][0])==NOW+1000
        timeline.append("isolated")
        return 200,{},'{}'
    native.clock=lambda:at[0]
    native.transport=isolated
    native._request("POST",ALGO,{},authorize=qualify)
    assert timeline==["check","isolated"]
    for value in [None,lambda:False,lambda:True]:
        times=iter([NOW,NOW+2001])
        native.clock=lambda:next(times)
        with pytest.raises(ValueError):
            native._request("POST",ALGO,{},authorize=value)
    assert len(timeline)==2


@pytest.mark.parametrize("key",["ok","wrong_trigger","wrong_qty","wrong_type","wrong_basis","bypass"])
def test_active_protection_requires_exact_terms(fixture,key):
    _,_,row,_,_=fixture
    p=command(row)[2]
    receipt=p | dict(orderType=p["type"],closePosition=False,priceProtect=False,algoStatus="NEW")
    if key=="ok":
        check_parent(row,receipt)
        return
    receipt.update({"wrong_trigger":{"triggerPrice":"999"},"wrong_qty":{"quantity":"100"},
                    "wrong_type":{"orderType":"MARKET"},"wrong_basis":{"workingType":"MARK_PRICE"},
                    "bypass":{"closePosition":True}}[key])
    with pytest.raises(ValueError):
        check_parent(row,receipt)


def test_host_lost_parent_to_heartbeat_no_writes(factory, fixture, tmp_path):
    from backend.services.action.s2_scheduler import run_cycle, report_state

    native, book, row, _, calls = fixture
    monitor = Heartbeat(factory, OWNER, native.clock, root=tmp_path, market=lambda _: None, scan=lambda *_: [])
    monitor.confirmed_position(row["intent"]["asset"])

    def status(result):
        return report_state(result, monitor)

    status.exposure_receipt = monitor.exposure_receipt

    def restore(r):
        assert r["key"] == row["key"]
        return native.recover_claim(factory, OWNER, r["key"])

    result = run_cycle(factory, OWNER, native, clock=native.clock, enabled=True, input_at=None,
                       restore=restore, qualify=None, status=status)
    assert result == "RECONCILE_BEFORE_NEW_RISK"
    monitor.completed(result)
    data = json.loads((tmp_path/"s2-health.json").read_bytes())
    assert "FLAT_HELD" in data["active_faults"] and data["live_positions"] == []
    assert "PROTECTION_UNKNOWN" in data["active_faults"] and data["admission"] == "阻断"
    with factory() as db:
        assert ledger(db, OWNER) == book
    assert calls and all(method == "GET" for method, _ in calls)


@pytest.mark.parametrize("elapsed", [0, 2023])
def test_reserved_stop_remains_single_when_local_qualification_is_late(factory, fixture, elapsed):
    native, book, existing, _, _ = fixture
    # An independent sample models the claim/authorization interval.
    at = [NOW]
    routes = []
    leg = existing["intent"] | dict(sample_id="b"*64)
    def wire(cfg, method, path, query, headers):
        routes.append((method, path))
        if method == "GET" and path.endswith("/time"):
            return 200, {}, json.dumps({"serverTime": at[0]})
        assert path == ALGO and elapsed == 0
        params = {k: v[0] for k,v in parse_qs(query).items()}
        if method == "POST":
            wire.reply = params | dict(algoId=999, orderType=params["type"], algoStatus="NEW",
                                       closePosition=False, priceProtect=False)
        return 200, {}, json.dumps(wire.reply)
    def proof(owner, intent, action, when):
        assert action == "STOP"
        at[0] += elapsed
        return when - NOW <= 2000
    native.clock = lambda: at[0]
    native.transport = wire
    result = native.execute_once(factory, OWNER, leg, "STOP", qualify=proof)
    assert result == ("QUERY_ONLY_ALERT" if elapsed else "ACCEPTED_VERIFY")
    assert native.execute_once(factory, OWNER, leg, "STOP", qualify=proof) == "QUERY_ONLY"
    assert sum(method == "POST" for method, _ in routes) == (0 if elapsed else 1)
    if not elapsed:
        assert routes[1:3] == [("POST", ALGO), ("GET", ALGO)]


@pytest.mark.parametrize("action", ["STOP", "TAKE", "EXIT", "CANCEL_ENTRY", "CANCEL_PROTECTION"])
@pytest.mark.parametrize("delay", [1, 1018, 2001])
def test_recovery_reservation_spans_clock_tick(factory, action, delay):
    """No outbound route. Exercise the actual two-pass proof and durable reservation."""
    from backend.services.action.s2_private_evidence import ManualEvidence
    from backend.services.action.spot_sizing import fingerprint
    from backend.services.action.s2_astar import MANUAL_PREFUND

    cfg = SimpleNamespace(https_connect_port=443, api_key="offline", api_secret="offline", account_id=OWNER[1])
    native = S2NativeExecution(cfg, lambda: NOW, transport=None)
    at = [NOW]
    pending = [None]
    calls = []
    leg = plan() | dict(sample_id="c"*64, funding_mode=MANUAL_PREFUND, sequence=1)
    if action != "CANCEL_ENTRY":
        leg.update(remaining_short=leg["qty"])
    if action.startswith("CANCEL"):
        target = "STOP" if action == "CANCEL_PROTECTION" else "ENTRY"
        origin = claim(factory, OWNER, leg | dict(quantity=leg["qty"], remaining_short="0", sequence=0),
                       target, now=NOW, recheck=lambda: True)
        observe_result(factory, OWNER, origin["key"], client_id=origin["client_id"], state="ACCEPTED",
                       native_ref="91", proof=dict(client_id=origin["client_id"], native_ref="91"))
        with factory() as session:
            leg = leg | dict(cancel_of=ledger(session, OWNER)[origin["key"]], sequence=2)
    def proof(owner, intent, op, when):
        if not calls:
            at[0] += delay
            when = at[0]
        calls.append(when)
        with factory() as session:
            rows = ledger(session, owner)
        try:
            pending[0] = ManualEvidence.recheck(rows,owner,fingerprint(intent),op,when,NOW,pending[0])
            return True
        except ValueError:
            return False

    routed = []
    def fake(cfg, method, path, *args):
        if path.endswith("/time"):
            return 200, {}, json.dumps({"serverTime": at[0]})
        routed.append(method)
        raise ConnectionError("offline simulated lost response")
    native.clock = lambda: at[0]
    native.transport = fake
    assert native.execute_once(factory, OWNER, leg, action, qualify=proof) == "QUERY_ONLY_ALERT"
    assert routed == ([] if delay > 2000 else ["DELETE" if action.startswith("CANCEL") else "POST"])
    assert native.execute_once(factory, OWNER, leg, action, qualify=proof) == "QUERY_ONLY"
    assert len(calls) == 2


@pytest.mark.parametrize("fault", ["ok", "size", "side", "type", "symbol", "price", "owner", "role",
                                    "duplicate", "triggered", "wrong_clock", "extra", "open", "basis"])
def test_external_pair_is_evidence_only(factory, fixture, fault):
    native, book, stop, pages, calls = fixture
    intent = stop["intent"]
    asset = intent["asset"]
    symbol = asset+"USDT"
    pos = dict(symbol=symbol, positionSide="SHORT", positionAmt="-"+intent["qty"])
    pages[ACCOUNT]["positions"] = [pos]
    pages["/fapi/v3/positionRisk"] = [pos]
    legs = pages[CONDITIONAL] = [
        dict(symbol=symbol, positionSide="SHORT", side="BUY", quantity=intent["qty"], algoId=i,
             clientAlgoId="external-"+str(i), algoStatus="NEW", algoType="CONDITIONAL",
             orderType=kind, workingType="CONTRACT_PRICE", priceProtect=True, closePosition=False,
             reduceOnly=True, actualOrderId="", actualQty="0.0", triggerTime=0,
             triggerPrice=intent[target], createTime=NOW+25_000)
        for i,kind,target in [(1,"STOP_MARKET","stop"), (2,"TAKE_PROFIT_MARKET","take")]]
    faults = dict(size=dict(quantity="0.01"), side=dict(side="SELL"), type=dict(orderType="STOP"),
                  symbol=dict(symbol="OTHER"), price=dict(triggerPrice="1.111"),
                  owner=dict(clientAlgoId=stop["client_id"]), role=dict(reduceOnly=False),
                  duplicate=dict(algoId=2), triggered=dict(triggerTime=NOW),
                  wrong_clock=dict(createTime=NOW), basis=dict(workingType="MARK_PRICE"))
    legs[0].update(faults.get(fault, {}))
    if fault == "extra":
        legs.append(dict(legs[0]))
    if fault == "open":
        pages[REGULAR] = [{}]
    if fault == "ok":
        assert exposure(native,book,OWNER,stop) == "EXTERNAL_PAIR"
    else:
        with pytest.raises(ValueError):
            exposure(native,book,OWNER,stop)
    with factory() as session:
        assert ledger(session,OWNER) == book
    assert calls and all(method == "GET" for method,_ in calls)


@pytest.mark.parametrize("fault", ["ok","still_live","parent","missing","third","repeat","wrong_amount",
                                   "wrong_basis","strategy","extra_fill","earlier","orphan","after_cut","wrong_leg",
                                   "wrong_stop","second_child","both_dead","partial","reverse","open"])
def test_external_conditional_exit_is_observation_only(factory, fixture, fault):
    client, book, stop, pages, calls = fixture
    intent = stop["intent"]
    symbol = intent["asset"] + "USDT"
    common = dict(symbol=symbol, positionSide="SHORT", side="BUY", quantity=intent["qty"],
                  algoType="CONDITIONAL", workingType="CONTRACT_PRICE", priceProtect=True,
                  closePosition=False, reduceOnly=True, createTime=NOW+25000, updateTime=NOW+55010)
    dead = dict(common, algoId=1, clientAlgoId="external-a", algoStatus="EXPIRED", triggerTime=0,
                actualOrderId="", orderType="STOP_MARKET", triggerPrice=intent["stop"])
    fired = dict(common, algoId=2, clientAlgoId="external-b", algoStatus="FINISHED", triggerTime=NOW+54999,
                 actualOrderId="6", actualType="MARKET", actualQty=intent["qty"],
                 orderType="TAKE_PROFIT_MARKET", triggerPrice=intent["take"])
    pages[HISTORY][-1]["time"] = NOW+55000
    pages[ALGOS] = [fired, dead]
    dead.update({"still_live":dict(algoStatus="NEW"), "repeat":dict(algoId=2),
                 "wrong_stop":dict(triggerPrice="1.111"), "second_child":dict(actualOrderId="7"),
                 "extra_fill":dict(actualQty="1")}.get(fault,{}))
    fired.update({"parent":dict(actualOrderId="7"), "wrong_amount":dict(actualQty="0.01"),
                  "wrong_basis":dict(workingType="MARK_PRICE"), "strategy":dict(clientAlgoId=stop["client_id"]),
                  "earlier":dict(createTime=NOW+300), "orphan":dict(actualOrderId=""),
                  "after_cut":dict(updateTime=NOW+62000), "wrong_leg":dict(side="SELL"),
                  "both_dead":dict(algoStatus="EXPIRED",actualOrderId="",actualQty="0",triggerTime=0),
                  "reverse":dict(triggerTime=NOW+55005)}.get(fault,{}))
    if fault=="missing": pages[ALGOS].pop()
    if fault=="third": pages[ALGOS].append(dead.copy())
    if fault=="partial": pages[TRADES][-1]["qty"]="0.01"
    if fault=="open": pages[REGULAR]=[{}]
    if fault=="ok":
        assert client.protection_review(factory,OWNER,stop)=="EXTERNAL_FLAT"
    else:
        with pytest.raises(ValueError):
            client.protection_review(factory,OWNER,stop)
    with factory() as db:
        assert ledger(db,OWNER)==book
    assert all(m=="GET" for m,_ in calls)


@pytest.mark.parametrize("fault",["ok","lost_stop","wrong_stop","wrong_take","missing_take","late"])
def test_protected_pair_only_after_both_native_parents(factory,fault):
    """No network. Cross a transaction clock boundary on each of two independent protection legs."""
    from urllib.parse import parse_qs
    from backend.services.action.s2_private_evidence import ManualEvidence
    from backend.services.action.spot_sizing import fingerprint
    from backend.services.action.s2_astar import MANUAL_PREFUND
    cfg = SimpleNamespace(https_connect_port=443, api_key="offline", api_secret="offline", account_id=OWNER[1])
    venue = S2NativeExecution(cfg, lambda: NOW, transport=None)
    leg=plan() | dict(signal_hash="a"*64)
    reserved=dict(intent=leg | dict(remaining_short=leg["qty"]))
    at=[NOW]
    venue.clock=lambda:at[0]
    routed=[]
    parents={}
    def offline(config,verb,path,query,headers):
        info={k:v[0] for k,v in parse_qs(query).items()}
        if path.endswith("/time"):
            assert verb=="GET"
            return 200,{},json.dumps(dict(serverTime=at[0]))
        assert path==ALGO
        ref=info["clientAlgoId"]
        routed.append((verb,ref))
        if verb=="POST":
            assert ref not in parents
            parents[ref]=info | dict(algoId=len(parents)+40,orderType=info["type"],
                                     algoStatus="NEW",closePosition=False,priceProtect=False)
            if fault=="lost_stop":raise TimeoutError()
        observed=parents[ref].copy()
        if verb=="GET":
            if fault=="wrong_stop" and observed["orderType"]=="STOP_MARKET":
                observed["positionSide"]="LONG"
            if fault=="missing_take" and observed["orderType"]=="TAKE_PROFIT_MARKET":
                return 400,{},json.dumps(dict(code=-2013))
            if fault=="wrong_take" and observed["orderType"]=="TAKE_PROFIT_MARKET":
                observed["triggerPrice"]="0"
        return 200,{},json.dumps(observed)
    venue.transport=offline
    legs=[]
    for seq,action in enumerate(("STOP","TAKE"),1):
        requested=reserved["intent"]|dict(sequence=seq,sample_id="9"*64,funding_mode=MANUAL_PREFUND)
        pending=[None]
        observed=at[0]
        def proof(who,body,op,at_ms):
            if pending[0] is None:
                at[0]+=2001 if fault=="late" else 1097
                at_ms=at[0]
            with factory() as db:
                rows=ledger(db,who)
            try:
                pending[0]=ManualEvidence.recheck(rows,who,fingerprint(body),op,at_ms,observed,pending[0])
                return True
            except ValueError:
                return False
        result=venue.execute_once(factory,OWNER,requested,action,qualify=proof)
        assert venue.execute_once(factory,OWNER,requested,action,qualify=proof)=="QUERY_ONLY"
        if result!="ACCEPTED_VERIFY":
            break
        legs.append(action)
    assert legs=={"ok":["STOP","TAKE"],"wrong_take":["STOP"],"missing_take":["STOP"]}.get(fault,[])
    assert len({key for verb,key in routed if verb=="POST"})==sum(verb=="POST" for verb,key in routed)
    if fault=="ok":
        assert [method for method,_ in routed]==["POST","GET","POST","GET"]
        assert [p["orderType"] for p in parents.values()]==["STOP_MARKET","TAKE_PROFIT_MARKET"]
        assert all(p["side"]=="BUY" and p["positionSide"]=="SHORT"
                   and p["quantity"]==reserved["intent"]["qty"] for p in parents.values())
    if fault=="late":
        assert not routed
