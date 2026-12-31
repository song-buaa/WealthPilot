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
