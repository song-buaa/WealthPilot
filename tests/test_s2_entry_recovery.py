"""Synthetic WAL and fake native receipts. No SDK connections, permissions or writer."""
from types import SimpleNamespace
from urllib.parse import parse_qs
import json
import pytest
from tests.test_s8_s2_astar import NOW, OWNER, intent, factory
from backend.services.action.s2_execution import claim, ledger, FINAL
from backend.services.action.s2_astar import MANUAL_PREFUND
from backend.services.action.s2_entry_recovery import (
    HISTORY, TRADES, ALGOS, REGULAR, CONDITIONAL, ACCOUNT, MODE, TIME, NativeReadError, validate)
from backend.services.action.brokers.binance_s2_execution import S2NativeExecution, ORDER


def plan():
    i = intent()
    return i | dict(quantity=i["qty"], remaining_short="0", funding_mode=MANUAL_PREFUND, liquid_cap="100",reserve="15")


def reserve(factory):
    i = plan()
    row = claim(factory, OWNER, i, "ENTRY", now=NOW, recheck=lambda:True)
    assert validate(row, OWNER)
    return row


def latest(factory):
    with factory() as db:
        row, = ledger(db, OWNER).values()
        return row


class Tape:
    def __init__(self):
        self.calls = []
        self.now = NOW+3_600_000
        self.snapshots = {HISTORY:[], TRADES:[], ALGOS:[], REGULAR:[], CONDITIONAL:[],
                          MODE:{"dualSidePosition":True},
                          ACCOUNT:dict(positions=[], canTrade=True, multiAssetsMargin=False, totalOpenOrderInitialMargin="0",
                                       totalPositionInitialMargin="0",totalInitialMargin="0")}
        self.response = 400,dict(code=-2013)
        self.client = S2NativeExecution(
            SimpleNamespace(account_id=OWNER[1],https_connect_port=443,api_secret="offline",api_key="fixture"),
            lambda:self.now, transport=self)

    def __call__(self, config, method, path, args, headers):
        self.calls.append((method,path))
        if path==TIME:
            return 200,{},json.dumps(dict(serverTime=self.now))
        if path==ORDER:
            code, data=self.response
            return code,{},json.dumps(data)
        if path in (HISTORY,TRADES,ALGOS):
            q=parse_qs(args)
            assert int(q["startTime"][0])<NOW<int(q["endTime"][0])
            assert q["limit"]==["1000"]
        return 200,{},json.dumps(self.snapshots[path])

    def query(self, factory, row):
        return self.client.recover_claim(factory, OWNER,row["key"])


def test_incident_query_only_then_two_distinct_owner_cuts(factory):
    row = reserve(factory)
    tape = Tape()
    # Original GET alone cannot settle an intent.
    with pytest.raises(NativeReadError):
        tape.client.query(factory, OWNER,row["key"])
    for _ in range(2):
        with pytest.raises(NativeReadError):
            tape.query(factory,row)
        assert latest(factory)==row
    assert tape.calls.count(("GET",HISTORY))==1
    tape.now+=300_000
    with pytest.raises(NativeReadError) as e:
        tape.query(factory,row)
    assert e.value.reason == "DISPATCH_UNKNOWN"
    assert latest(factory)==row
    assert all(m=="GET" for m,_ in tape.calls)
    assert claim(factory,OWNER,row["intent"],"ENTRY",now=NOW,recheck=lambda:True) is None


@pytest.mark.parametrize("response",[(400,dict(code=-1021)),(401,{}),(429,{}),(503,{}),
                                      (400,{"code":"-2013"}),(200,dict(code=-2013)),(400,{}),(404,{})])
def test_only_definite_absence_can_start_a_cut(factory,response):
    row=reserve(factory)
    tape=Tape()
    tape.response=response
    for i in range(3):
        with pytest.raises((ConnectionError,ValueError)):
            tape.query(factory,row)
        tape.now+=300_000
        assert latest(factory)==row
    assert not any(x[1]==HISTORY for x in tape.calls)


@pytest.mark.parametrize("venue", [HISTORY,TRADES,ALGOS,REGULAR,CONDITIONAL,ACCOUNT,MODE,TIME])
def test_any_incomplete_or_conflicting_native_leg_holds(factory,venue):
    row=reserve(factory)
    tape=Tape()
    with pytest.raises(NativeReadError):tape.query(factory,row)
    tape.snapshots[venue]=[dict(unrelated=True)]
    if venue==TIME:tape.now+=49*3_600_000
    for i in range(2):
        tape.now+=300_000
        with pytest.raises((NativeReadError, ValueError)):tape.query(factory,row)
    assert latest(factory)==row


def test_terminal_registry_must_be_immutable(factory):
    tape=Tape()
    tape.now=NOW
    tape.response=400,dict(code=-1111)
    tape.client.execute_once(factory, OWNER, plan(), "ENTRY", qualify=lambda *a:True)
    row=old=latest(factory)
    assert row["state"] == "NATIVE_REJECTION"
    from backend.services.action.s2_execution import observe_result
    with pytest.raises(ValueError):
        observe_result(factory, OWNER,row["key"],client_id=row["client_id"],native_ref="8123",
                       state="ACCEPTED",proof={"client_id":row["client_id"],"native_ref":"8123"})
    assert latest(factory)==old


@pytest.mark.parametrize("fail",["precheck","veto","response_lost","definite","server_error"])
def test_only_local_or_definite_failure_is_terminal(factory,fail):
    tape=Tape()
    tape.now=NOW
    i=plan()
    tape.response=(400 if fail=="definite"else 503,dict(code=-1111))
    checks=[]
    def qualify(*args):
        checks.append(1)
        return len(checks)!={"precheck":1,"veto":2}.get(fail)
    def fake(*args):
        if fail=="response_lost" and args[1]=="POST":
            tape.calls.append(("POST",ORDER));raise TimeoutError
        return tape(*args)
    tape.client.transport=fake
    if fail=="precheck":
        with pytest.raises(ValueError):
            tape.client.execute_once(factory,OWNER,i,"ENTRY",qualify=qualify)
        with factory() as db:assert not ledger(db,OWNER)
        return
    verdict = tape.client.execute_once(factory,OWNER,i,"ENTRY",qualify=qualify)
    assert verdict == ("S2_ENTRY_REJECTED" if fail in {"veto", "definite"} else "QUERY_ONLY_ALERT")
    assert latest(factory)["state"]=={"veto":"EXPIRED_UNSENT","definite":"NATIVE_REJECTION"}.get(fail,"CLAIMED")
    assert len([p for m,p in tape.calls if m=="POST"])==int(fail!="veto")


@pytest.mark.parametrize("defect", ["ok","wrong_order","filled","late_fill","other","not_flat","clock","truncated"])
def test_positive_zero_fill_requires_complete_correlated_terminal(factory,defect):
    row=reserve(factory)
    tape=Tape()
    leg=row["intent"]
    receipt=dict(symbol=leg["asset"]+"USDT",clientOrderId=row["client_id"],orderId=721,
                 type="LIMIT",status="EXPIRED",timeInForce="GTC",side="SELL",positionSide="SHORT",
                 origQty=leg["qty"],executedQty="0",cumQuote="0",price=leg["entry"],time=NOW,updateTime=NOW+1)
    if defect=="wrong_order":receipt.update(clientOrderId="alien")
    if defect=="filled":receipt.update(executedQty="0.1")
    if defect=="clock":receipt.update(time=NOW-1500)
    if defect=="late_fill":tape.snapshots[TRADES]=[dict(orderId=721)]
    if defect=="other":tape.snapshots[CONDITIONAL]=[{}]
    if defect=="not_flat":tape.snapshots[ACCOUNT]["positions"]=[dict(positionAmt="1")]
    tape.response=200,receipt
    tape.snapshots[HISTORY]=[receipt]*(1000 if defect=="truncated" else 1)
    if defect=="filled":
        tape.query(factory,row)
        assert latest(factory)["state"]=="ACCEPTED"
        return
    if defect=="ok":
        tape.query(factory,row)
        assert latest(factory)["state"]=="ZERO_FILL"
        tape.query(factory,row)
        assert latest(factory)["state"] == "ZERO_FILL"
        assert claim(factory,OWNER,row["intent"],"ENTRY",now=NOW,recheck=lambda:True) is None
    else:
        with pytest.raises((ConnectionError,ValueError)):tape.query(factory,row)
        assert latest(factory)==row
    assert all(m=="GET" for m,_ in tape.calls)


@pytest.mark.parametrize("conflict", [None,"canTrade", "multiAssetsMargin", "sparse"])
def test_actual_v3_exposure_schema_never_changes_authority(factory,conflict):
    row=reserve(factory)
    tape=Tape()
    snapshot=tape.snapshots[ACCOUNT]
    snapshot.pop("canTrade",None)
    snapshot.pop("multiAssetsMargin",None)
    if conflict=="sparse":
        del snapshot["totalInitialMargin"]
    elif conflict:
        snapshot[conflict]=conflict=="multiAssetsMargin"
    with pytest.raises(NativeReadError) as err:
        tape.query(factory,row)
    assert err.value.reason == ("EVIDENCE_INCOMPLETE" if conflict else "DISPATCH_UNKNOWN")
    assert latest(factory)==row


@pytest.mark.parametrize("jump", [-1, 60_000, True])
def test_reservation_clock_cannot_regress_or_extend_window(factory, jump):
    tape = Tape()
    tape.now = NOW
    def slow(*args):
        tape.now = True if jump is True else NOW + jump
        return True

    with pytest.raises(ValueError, match="S2_RESERVATION_CLOCK_UNQUALIFIED"):
        tape.client.execute_once(factory, OWNER, plan(), "ENTRY", qualify=slow)
    assert tape.calls == [("GET", TIME)]
    with factory() as db:
        assert not ledger(db, OWNER)
