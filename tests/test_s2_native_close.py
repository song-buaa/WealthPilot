"""Synthetic receipts on the original GET reader. No provider, server, order or asset."""
from types import SimpleNamespace
from copy import deepcopy
import pytest

from backend.services.action import s2_native_close as reader
from backend.services.action.brokers import binance_s2_execution as wire, binance_spot_execution as spot

NOW = 1795521000000
START = NOW-3600000
OWNER = [17,"unit-scope"]
ASSET = sorted(reader.POOL)[0]
SYMBOL = ASSET+"USDT"


def capture(monkeypatch):
    config = SimpleNamespace(account_id=OWNER[1],https_connect_port=1111)
    monkeypatch.setattr(spot,"quant_configuration",lambda:config)
    key=reader.fingerprint([OWNER,reader.METHOD,"synthetic","ENTRY",0])
    intent=dict(owner=OWNER,asset=ASSET,sequence=0,method=reader.METHOD,sample_id="synthetic",
                entry="13",qty="2",shared_release={"pin":"8"*64})
    row=dict(owner=OWNER,intent=intent,key=key,claimed_at=START+20000,action="ENTRY",
             client_id="s2-"+key[:29],native_ref="71",state="ACCEPTED",proof="a"*64)
    first=dict(symbol=SYMBOL,side="SELL",positionSide="SHORT",orderId=71,clientOrderId=row["client_id"],
               status="FILLED",type="LIMIT",timeInForce="GTC",time=START+20001,updateTime=START+20003,
               price="13",origQty="2",executedQty="2")
    second=first|dict(side="BUY",orderId=72,clientOrderId="native-child",type="MARKET",
                      time=START+51000,updateTime=START+51003,price="0")
    t=dict(symbol=SYMBOL,id=8,orderId=71,positionSide="SHORT",side="SELL",commissionAsset="USDT",
           time=START+20002,qty="2",commission="0.01",realizedPnl="0")
    t2=t|dict(side="BUY",id=9,time=START+51002,realizedPnl="2",orderId=72)
    f=dict(symbol=SYMBOL,asset="USDT",time=t["time"],incomeType="COMMISSION",tranId=8,tradeId="8",income="-0.01")
    e=[f,f|dict(tranId=9,tradeId="9",time=t2["time"]),
       f|dict(tranId=10,incomeType="REALIZED_PNL",income="2",tradeId="9",time=t2["time"]),
       f|dict(tranId=11,incomeType="FUNDING_FEE",tradeId="",income="-0.02",time=START+49000)]
    stop=dict(symbol=SYMBOL,side="BUY",positionSide="SHORT",clientAlgoId="stop",algoId=3,
              algoStatus="FINISHED",orderType="STOP_MARKET",triggerPrice="15",quantity="2",
              createTime=START+21000,updateTime=START+51004,actualOrderId="72")
    take=stop|dict(clientAlgoId="take",algoId=4,algoStatus="CANCELED",orderType="TAKE_PROFIT_MARKET",
                   actualOrderId="",triggerPrice="11")
    usd=dict(asset="USDT",walletBalance="81",availableBalance="81")
    account=dict(assets=[usd],totalWalletBalance="81",availableBalance="81",positions=[],canTrade=True,
                 multiAssetsMargin=False,totalOpenOrderInitialMargin="0",totalInitialMargin="0",
                 totalPositionInitialMargin="0",totalMaintMargin="0")
    table={reader.HISTORY:[first,second],reader.TRADES:[t2,t],reader.INCOME:e,reader.ALGOS:[stop,take],
           reader.REGULAR:[],reader.CONDITIONAL:[],reader.TIME:dict(serverTime=NOW+1),
           reader.ACCOUNT:account,"/fapi/v1/multiAssetsMargin":dict(multiAssetsMargin=False),
           "/fapi/v1/positionSide/dual":dict(dualSidePosition=True)}
    calls=[]
    def access(client,method,path,params,**kwargs):
        assert method=="GET"
        calls.append((path,params))
        if path==wire.ORDER:
            return deepcopy({71:first,72:second}[params["orderId"]])
        if path==wire.ALGO:
            return deepcopy({3:stop,4:take}[params["algoId"]])
        return deepcopy(table[path])
    monkeypatch.setattr(wire.S2NativeExecution,"_request",access)
    return row, table, calls, config


def test_raw_close_cut_and_both_scopes(monkeypatch):
    row, table, calls,_ = capture(monkeypatch)
    proof=reader.read_close(OWNER,row,start=START,end=NOW,clock=lambda:NOW+2)
    assert proof["entry_key"]==row["key"] and proof["observed_at"]==NOW+1
    assert proof["events"]==sorted(table[reader.INCOME],key=lambda r:(r["incomeType"],r["tranId"]))
    assert proof["income_pages"]==[(START,NOW-1,reader.seal(proof["events"]))]
    assert [p for r,p in calls if r==reader.INCOME]==[dict(startTime=START,endTime=NOW-1,limit=1000)]
    assert len([x for x in calls if x[0]==reader.ACCOUNT])==2
    assert "flat" not in proof and "qualified" not in proof


@pytest.mark.parametrize("kind",["stale","foreign","legacy","client","moved","empty","imbalance","wrong_id","foreign_fee",
                                  "missing_fee","duplicate","wrong_pnl","unsettled","open","late","wrong_mode",
                                  "old_case","open_algo","truncated","clock","wrong_trade","position","blocked"])
def test_denied_not_flat_by_local_result(monkeypatch,kind):
    row, t, calls, config=capture(monkeypatch)
    if kind=="stale": row["intent"]["sequence"]=1
    if kind=="foreign": config.account_id="foreign"
    if kind=="legacy": row["intent"].pop("shared_release")
    if kind=="client": row["client_id"]="old"
    if kind=="moved": t[reader.INCOME].append(t[reader.INCOME][0]|dict(incomeType="UNKNOWN",tranId=99))
    if kind=="empty": t[reader.TRADES]=[]
    if kind=="imbalance": t[reader.TRADES][0]["qty"]="1.99"
    if kind=="wrong_id": row["native_ref"]="74"
    if kind=="foreign_fee": t[reader.TRADES][1]["commissionAsset"]="BNB"
    if kind=="missing_fee": t[reader.INCOME].pop(0)
    if kind=="duplicate": t[reader.INCOME].append(t[reader.INCOME][0])
    if kind=="wrong_pnl": t[reader.INCOME][2]["income"]="3"
    if kind=="unsettled": t[reader.ALGOS][1]["algoStatus"]="NEW"
    if kind=="open": t[reader.REGULAR]=[{}]
    if kind=="late": t[reader.INCOME][-1]["time"]=NOW
    if kind=="wrong_mode": t[reader.ACCOUNT]["multiAssetsMargin"]=True
    if kind=="old_case": row["state"]="R07_LATE_EVIDENCE"
    if kind=="open_algo": t[reader.CONDITIONAL]=[{}]
    if kind=="truncated": t[reader.TRADES]*=1000
    if kind=="clock": t[reader.TIME]["serverTime"]=NOW-5000
    if kind=="wrong_trade": t[reader.TRADES][1]["orderId"]=300
    if kind=="position": t[reader.ACCOUNT]["positions"]=[dict(positionAmt="-1",isolatedWallet="1")]
    if kind=="blocked": t[reader.ACCOUNT]["totalInitialMargin"]="1"
    with pytest.raises(ValueError,match="S2_SHARED_CLOSE_UNVERIFIED"):
        reader.read_close(OWNER,row,start=START,end=NOW,clock=lambda:NOW+2)
    if kind in {"legacy","foreign","old_case","client","stale"}:
        assert not calls


def _protected(monkeypatch):
    from backend.services.action.s2_astar import MANUAL_PREFUND,SHARED_METHOD
    row, table, _, _=capture(monkeypatch)
    case=dict(authorization_ref="auth",policy_ref="v13",funding_mode=MANUAL_PREFUND,
              approved_at=START-10,expires_at=NOW+3600000)
    intent=row["intent"]
    intent.update(ready=START,expiry=START+60000,liquid_cap="100",authority="auth",
                  funding_mode=MANUAL_PREFUND,stop="15",take="11")
    intent["shared_release"].update(policy="v13",authority="auth",cap="100",method=SHARED_METHOD,
                                    expires=NOW+60000,settled_at=START+19999,snapshot="3"*64,allocation="4"*64)
    book={row["key"]:row}
    for i,p in enumerate(table[reader.ALGOS],1):
        op="STOP" if i==1 else "TAKE"
        k=reader.fingerprint([OWNER,reader.METHOD,"synthetic",op,i])
        leg=row|dict(key=k,client_id="s2-"+k[:29],action=op,native_ref=str(p["algoId"]),claimed_at=START+20999,
                     intent=intent|dict(sequence=i,quantity="2",remaining_short="2"))
        p.update(clientAlgoId=leg["client_id"],closePosition=False,priceProtect=False,
                 workingType="CONTRACT_PRICE",algoType="CONDITIONAL")
        book[k]=leg
    return row,book,case


@pytest.mark.parametrize("bad",["", "legacy", "swapped", "missing", "sibling", "unknown",
                                "fee", "cash", "halt", "foreign", "trigger", "late", "duplicate"])
def test_correlate_protected_round_trip(monkeypatch,bad):
    from backend.services.action.s2_shared_close import project_close, read_round_trip
    row,book,case=_protected(monkeypatch)
    intent=row["intent"]
    k=list(book)[-1]
    raw=reader.read_close(OWNER,row,start=START,end=NOW,clock=lambda:NOW+2)
    stop,take=raw["parents"]
    if bad=="legacy": intent.pop("shared_release")
    if bad=="swapped": stop["actualOrderId"]="71"
    if bad=="missing": book.pop(k)
    if bad=="sibling": take["algoStatus"]="NEW"
    if bad=="unknown": book[k]["state"]="UNKNOWN"
    if bad=="fee": raw["events"].pop(0)
    if bad=="cash": raw["events"][0]["income"]="-7"
    if bad=="halt": row["state"]="RECONCILED"
    if bad=="foreign": raw["owner"]=[4,"other"]
    if bad=="trigger": stop["triggerPrice"]="14"
    if bad=="late": raw["end"]+=1
    if bad=="duplicate": raw["trades"].append(raw["trades"][0])
    if bad:
        with pytest.raises((ValueError,KeyError)):
            project_close(OWNER,book,row,raw,case=case,start=START,end=NOW)
    else:
        out,second=read_round_trip(OWNER,book,row,case=case,start=START,end=NOW,clock=lambda:NOW+2)
        assert second==raw
        assert out["delta"]=="1.96" and out["trigger"]=="STOP" and out["filled"]=="2"
        assert row["state"]=="ACCEPTED" and "round_trip" not in row


def test_close_replay_and_restart(monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.services.action import s2_shared_close as close, s2_runtime, s2_execution as journal
    row,book,case=_protected(monkeypatch)
    engine=create_engine("sqlite://")
    journal.AuditLog.__table__.create(engine)
    factory=sessionmaker(bind=engine)
    with factory() as db:
        for leg in book.values():
            db.add(journal.AuditLog(event_type=journal.EVENT,payload=journal.canonical(leg)))
        db.commit()
    auth=lambda *_:case
    monkeypatch.setattr(s2_runtime,"read_authority",auth)
    host=SimpleNamespace(owner=OWNER,clock=lambda:NOW+2,connected=lambda *_:True,
                         readers=SimpleNamespace(authority_read=auth),factory=factory,original_entry=lambda *_:"auth")
    close.reconcile_close(host,OWNER,row)
    with factory() as db:
        final=journal.ledger(db,OWNER)
    assert len(final)==3 and all(x["state"]=="RECONCILED" for x in final.values())
    root=final[row["key"]]
    income=root["close_evidence"]["events"]
    assert close.replay_closes(factory,OWNER,income,START,NOW+3)==([],reader.Decimal("1.96"))
    for corrupt in (income[:-1],income+income, [income[0]|dict(income="-1")]+income[1:]):
        with pytest.raises(ValueError):
            close.replay_closes(factory,OWNER,corrupt,START,NOW+3)
    with pytest.raises(ValueError):
        close.reconcile_close(host,OWNER,row)
    with factory() as db:
        assert journal.ledger(db,OWNER)==final
    engine.dispose()


@pytest.mark.parametrize("reason,shared,fail,expected",[
    ("S2_RESTORE_PROTECTION_TRIGGERED",True,False,1),
    ("S2_RESTORE_PROTECTION_TRIGGERED",True,True,1),
    ("S2_RESTORE_PROTECTION_TRIGGERED",False,False,0),
    ("S2_TIMEOUT",True,False,0)])
def test_no_dispatch_in_close_cycle(monkeypatch,reason,shared,fail,expected):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from backend.services.action import s2_scheduler as cycle
    row,book,_=_protected(monkeypatch)
    if not shared:
        row["intent"].pop("shared_release")
    monkeypatch.setattr(cycle,"ledger",lambda *_:book)
    alerts=[]
    calls=[]
    def query(leg):
        raise ValueError(reason)
    def reconcile(scope,parent):
        assert scope==OWNER and parent==row
        calls.append(parent["key"])
        if fail:
            raise ValueError("unattributed")
    result=cycle.run_cycle(nullcontext,OWNER,object(),clock=lambda:NOW,enabled=True,
                            input_at=lambda *_:pytest.fail("no entry on settlement tick"),
                            restore=query,qualify=lambda *_:pytest.fail("no write"),
                            status=lambda code:alerts.append(code) or code,wallet=SimpleNamespace(reconcile_flat=reconcile))
    assert len(calls)==expected
    assert result=="RECONCILE_BEFORE_NEW_RISK"
    assert ("S2_PROTECTION_RECONCILIATION_BLOCKED" in alerts)==(fail or not expected)
