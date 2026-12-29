"""Isolated R01 rehearsal. The venue receives no requests, including test orders."""
from datetime import datetime, timezone
from dataclasses import replace
from decimal import Decimal as D
from hashlib import sha256

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base
from backend.services.action.m6_earn import Transfer, dispatch_once
from backend.services.action.m6_monthly import CapitalMovement
from backend.services.action.s2_astar import (
    POOL, METHOD, HOUR, Plan, select, cash_route, qualified_cash, case_authority, eligibility)
from backend.services.action.s2_execution import (
    accounting, cash_blocked, claim, ledger, next_action, observe_result, order_parameters, reclaim)
from backend.services.action.s2_runtime import prepare_batch, m6_priority, transition

T = int(datetime(2026,12,24,5,tzinfo=timezone.utc).timestamp()*1000)
NOW = T+180000
OWNER=[7,"123"]
CONTRACT=dict(status="TRADING",contract="PERPETUAL",margin="USDT",quote="USDT",
              order_types=["LIMIT","MARKET","STOP_MARKET","TAKE_PROFIT_MARKET"])
VENUE={a:dict(tick=".01",lot=".001",minimum=".001",maximum="10000",min_notional="5",
              gate="QUALIFIED") for a in POOL}


@pytest.fixture
def factory(tmp_path):
    engine=create_engine(f"sqlite:///{tmp_path/'s2.sqlite'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def plan(asset="ETH",stop="102",entry="100"):
    ref=sha256(f"{asset}:{T}:Astar".encode()).hexdigest()[:24]
    return Plan(asset,ref,T,entry,stop,"97","d"*64,T+120000)


def choose(*plans,now=NOW,occupied=None,principal="360",cash="500",venue=VENUE):
    return select(plans,now=now,principal=principal,eligible_cash=cash,occupied=occupied or {},venue=venue)


def intent():
    p=choose(plan())[0]
    p.update(owner=OWNER,authority="b"*64,method=METHOD,liquid_cap="500",sequence=0,expiry=p.pop("expires_at"))
    return p


def fact(**overrides):
    return dict(asset="ETH",sample_id=plan().sample_id,owner=OWNER,at=NOW,complete=True,exclusive=True,
                side="SHORT",unknown=False,entry_state="NEW",position="0",entered="0",reduced="0",
                protect_state="NONE",stop_qty="0",take_qty="0",first_fill=NOW,trigger=None,
                owned_entry_id="s2-fixture",funds_confirmed=True,settled=False) | overrides


def test_fixed_pool_and_account_scope(tmp_path):
    assert len(POOL)==20 and "BTC" not in POOL
    assert case_authority(tmp_path,portfolio_id=7,account="123",policy=None,now=NOW) is None
    assert choose(plan("BTC"))[0]["reason"]=="ASSET_EXCLUDED"
    for config,hedge,multi in [(("CROSSED",20),True,True),(("ISOLATED",1),False,False),
                               (("ISOLATED",2),True,False),(("ISOLATED",1),True,True)]:
        assert eligibility(CONTRACT,config,hedge=hedge,multi_asset=multi,authorized=True)!="QUALIFIED"
    assert eligibility(CONTRACT,("ISOLATED",1),hedge=True,multi_asset=False,authorized=False)!="QUALIFIED"
    assert eligibility(CONTRACT,("ISOLATED",1),hedge=True,multi_asset=False,authorized=True)=="QUALIFIED"


def test_frozen_sizing_and_exact_buffer():
    one=choose(plan())[0]
    assert D(one["target"])==90 and D(one["qty"])==D(".90") and D(one["reserve"])==D("90.126")
    assert D(choose(plan(stop="105"))[0]["target"])==36
    assert choose(plan(),cash="100")[0]["reason"]=="CASH_BUFFER"
    assert choose(plan(),cash="100.14")[0]["reason"]=="PLANNED"
    assert choose(plan(),principal="1")[0]["reason"]=="VENUE_MIN_OR_MAX"
    assert choose(plan(),venue={})[0]["reason"]=="VENUE_UNQUALIFIED"
    for stamp in [T+120000,T+179999,T+24*HOUR]:
        assert choose(plan(),now=stamp)[0]["reason"]=="SIGNAL_WINDOW_OR_ID"
    assert choose(replace(plan(),observed=T+180000))[0]["reason"]=="SIGNAL_WINDOW_OR_ID"
    assert choose(replace(plan(),sample_id="spoof"))[0]["reason"]=="SIGNAL_WINDOW_OR_ID"


def test_fcfs_four_no_same_asset_and_no_refill():
    batch=[plan(a) for a in ("ETH","SOL","DOGE","ALGO","ENA")]
    out=choose(*batch[::-1])
    assert [x["sample_id"] for x in out]==sorted(x.sample_id for x in batch)
    assert [x["reason"] for x in out]==["PLANNED"]*4+["FOUR_SLOTS"]
    assert choose(plan(),occupied={"ETH":"30"})[0]["reason"]=="SAME_ASSET"
    with pytest.raises(ValueError,match="DUPLICATE"):
        choose(plan(),plan())
    assert len([x for x in choose(*batch,cash="150") if x["reason"]=="PLANNED"])==1


def test_no_duplicate_principal_or_allocation():
    rows=[CapitalMovement("x","OPENING_ALLOCATION","300",1,True),
          CapitalMovement("y","EXTERNAL_DEPOSIT","80",2,True),
          CapitalMovement("z","EXTERNAL_WITHDRAWAL","20",3,True),
          CapitalMovement("release","ORDER_RELEASE","20",4,True),
          CapitalMovement("move","INTERNAL_TRANSFER","200",5,True)]
    def check(**edits):
        return qualified_cash(rows+[rows[1]],**(dict(now=NOW,independent_cap="360",strategy_settled="400",
            spot_eligible="30",flexible_principal="250",um_owned="120",m6_reserved="100",withheld="20",settled_complete=True)|edits))
    assert check()==(360,280)
    with pytest.raises(ValueError,match="BRIDGE"):
        check(spot_eligible="280")
    with pytest.raises(ValueError,match="INCOMPLETE"):
        check(settled_complete=False)


def test_exact_gap_and_no_action_before_credit():
    cash=dict(demand="90.126",spot="20",redeemable="100",quota="200",m6_need=False,
              idle="0",minimum="1",cap="200")
    assert cash_route(**cash)==("REDEEM",D("70.126"))
    assert cash_route(**(cash|{"spot":"90.126"}))==("SPOT_TO_UM",D("90.126"))
    assert cash_route(**(cash|{"quota":"70"}))[1]==0
    assert cash_route(**(cash|{"m6_need":True}))[1]==0
    assert cash_route(**(cash|{"demand":"0","idle":"16"}))==("SUBSCRIBE",16)
    assert next_action(intent(),fact(entry_state="ABSENT",funds_confirmed=False),now=NOW)=="WAIT_FUNDS"


def test_cash_roundtrip_lost_receipt_restart_and_no_double_spend(factory):
    balances={"spot":D(20),"um":D(0),"earn":D(100)}
    def move(op,value,seq):
        ref=intent() | {"amount":value,"sequence":seq}
        row=claim(factory,OWNER,ref,op,now=NOW,recheck=lambda:True)
        opening=dict(balances)
        for k,sign in zip(("spot","um","earn"),{"REDEEM":(1,0,-1),"SPOT_TO_UM":(-1,1,0),
                                           "UM_TO_SPOT":(1,-1,0),"SUBSCRIBE":(-1,0,1)}[op]):
            balances[k]+=sign*D(value)
        assert claim(factory,OWNER,ref,op,now=NOW,recheck=lambda:True) is None
        proof=dict(owner=OWNER,asset="USDT",operation=op,native_ref=str(seq),client_id=row["client_id"],
                   status="SETTLED",history_complete=True,other_activity=False,opening_at=1,closing_at=2,
                   before=opening,after=dict(balances),amount=value)
        def reconcile(data):
            return observe_result(factory,OWNER,row["key"],client_id=row["client_id"],state="RECONCILED",
                                  native_ref=str(seq),proof=data)
        with pytest.raises(ValueError):
            reconcile(proof | {"after":opening})
        with factory() as db:
            assert cash_blocked(db,*OWNER)
        args=Transfer(*OWNER,"USDT001","subscribe","1.00","idle","b"*64,NOW+1000)
        assert dispatch_once(factory,args,qualify=lambda _:True,send=lambda *_:pytest.fail("double use"),
                             clock=lambda:NOW)[1] is None
        assert reconcile(proof)==reconcile(proof)
        assert sum(balances.values())==120
    move("REDEEM","70.126",1)
    move("SPOT_TO_UM","90.126",2)
    move("UM_TO_SPOT","90.126",3)
    move("SUBSCRIBE","90.126",4)
    assert balances=={"spot":0,"um":0,"earn":120}
    with factory() as db:
        assert not cash_blocked(db,*OWNER) and len(ledger(db,OWNER))==4


def test_partial_protection_exit_and_ownership():
    i=intent()
    partial=fact(entry_state="PARTIALLY_FILLED",position=".3",entered=".3")
    assert next_action(i,partial,now=NOW)=="PROTECT_STOP_FIRST"
    partial.update(stop_qty=".3")
    assert next_action(i,partial,now=NOW)=="PROTECT_TAKE"
    partial.update(take_qty=".3",protect_state="VERIFIED")
    assert next_action(i,partial,now=NOW,paused=True)=="CANCEL_ENTRY"
    partial.update(entry_state="CANCELED")
    assert next_action(i,partial,now=NOW,paused=True)=="PROTECTED"
    assert next_action(i,partial|{"position":".4","entered":".4"},now=NOW)=="PROTECT_STOP_FIRST"
    for reason in ("STOP","TAKE"):
        assert next_action(i,partial|{"trigger":reason},now=NOW)=="CLOSE_SHORT"
    assert next_action(i,partial|{"protect_state":"FAILED"},now=NOW)=="EMERGENCY_CLOSE_ALERT"
    later=NOW+14*24*HOUR
    assert next_action(i,partial|{"at":later},now=later)=="CLOSE_SHORT"
    assert next_action(i,partial|{"position":"0","reduced":".3"},now=NOW)=="CANCEL_OWN_SIBLING"
    assert next_action(i,fact(at=i["expiry"]),now=i["expiry"])=="CANCEL_ENTRY"
    assert next_action(i,fact(exclusive=False),now=NOW)=="HALT_AND_ALERT"
    assert next_action(i,fact(unknown=True),now=NOW)=="QUERY_ONLY_ALERT"
    for op in ("STOP","TAKE","EXIT"):
        params=order_parameters(i,op,quantity=".3",remaining_short=".3",client_id="s2-abc")
        assert params["side"]=="BUY" and params["positionSide"]=="SHORT" and "reduceOnly" not in params
        with pytest.raises(ValueError,match="EXCEEDS"):
            order_parameters(i,op,quantity=".31",remaining_short=".3",client_id="s2-abc")


def test_restart_after_ambiguous_effect(factory):
    class Lost:
        offline_only=True
        calls=0
        def __call__(self,row):
            self.calls+=1
            raise TimeoutError()
    venue=Lost()
    def run():
        return transition(factory,intent(),"ENTRY",now=NOW,recheck=lambda:True,
                          isolated_transport=venue)
    assert run()=="QUERY_ONLY_ALERT"
    assert run()=="QUERY_ONLY" and venue.calls==1
    with pytest.raises(ValueError,match="REVOKED"):
        claim(factory,OWNER,intent()|{"sequence":3},"ENTRY",now=NOW,recheck=lambda:False)


def test_m6_priority_and_accounting():
    first=int(datetime(2027,1,1,1,tzinfo=timezone.utc).timestamp()*1000)
    assert m6_priority(first,0,False)
    assert m6_priority(first+300000,1,False)
    assert not m6_priority(first+300000,0,False)
    other=dict(owner="MANUAL",role="ENTRY",ref="manual",known=True,at=1)
    row=other | dict(owner="S2",ref="a")
    pos=row | dict(role="SHORT",ref="b",qty="2",step=".01",net_unit="50")
    assert reclaim([other,pos,row],gap="11")==[("CANCEL_ENTRY","a")]
    assert reclaim([other,pos],gap="11")==[("REDUCE_FOR_M6","b","0.22")]
    assert accounting(opening="100",sold="80",bought="74",fees=".10",
                      funding=[("a","-.30"),("a","-.30"),("b",".20")],closing="105.80",
                      funding_complete=True,fills_complete=True)==D("5.80")
    with pytest.raises(ValueError,match="CONFLICT"):
        accounting(opening="100",sold="80",bought="74",fees=".10",
                   funding=[("a","-.30"),("a",".30")],closing="105.8",
                   funding_complete=True,fills_complete=True)


def eth_contract(step="0.001"):
    return dict(symbol="ETHUSDT",baseAsset="ETH",contractType="PERPETUAL",status="TRADING",
                marginAsset="USDT",quoteAsset="USDT",orderTypes=CONTRACT["order_types"],
                filters=[dict(filterType="PRICE_FILTER",tickSize="0.01"),
                         dict(filterType="LOT_SIZE",stepSize=".001",minQty=".001",maxQty="999"),
                         dict(filterType="MARKET_LOT_SIZE",stepSize=step,minQty=".001",maxQty="800"),
                         dict(filterType="MIN_NOTIONAL",notional="5")])


def test_clock_through_m6_batch_and_venue(factory):
    from backend.services.action.s2_runtime import contract_grid
    config=[dict(symbol="ETHUSDT",marginType="ISOLATED",leverage=1)]
    args=dict(identity=True,hedge=True,multi_asset=False,futures=True,transfer=True,
              authorization=True,at=NOW,observed_at=NOW)
    actual=contract_grid([eth_contract()],config,**args)
    assert len(actual)==20 and actual["ETH"]["gate"]=="QUALIFIED"
    for field,value in [("identity",False),("transfer",False),("observed_at",NOW-60001)]:
        assert contract_grid([eth_contract()],config,**(args|{field:value}))["ETH"]["gate"]!="QUALIFIED"
    assert contract_grid([eth_contract(".1")],config,**args)["ETH"]["gate"]!="QUALIFIED"
    assert contract_grid([eth_contract(),eth_contract()],config,**args)["ETH"]["gate"]!="QUALIFIED"
    auth=dict(method=METHOD,account=OWNER[1],portfolio_id=OWNER[0],enabled=True,approved_at=T,
              expires_at=T+HOUR,authorization_ref="b"*64,cap_usdt="360")
    def preview(**overrides):
        return prepare_batch(factory,OWNER,[plan()],**(dict(now=NOW,authority=auth,venue=actual,occupied={},
            principal="360",eligible_cash="190",m6_gap="0",m6_pending=False,risk_passed=True,
            reconciled=True,paused=False)|overrides))
    assert preview(authority=None)==("DISABLED",[])
    assert preview(m6_gap="1")[0]=="M6_PRIORITY"
    assert preview(risk_passed=None)[0]=="RISK_PAUSE"
    assert preview(paused=True)[0]=="RISK_PAUSE"
    mode,rows=preview()
    assert mode=="PREVIEW_ONLY" and D(rows[0]["qty"])==D(".9")
    claim(factory,OWNER,rows[0],"ENTRY",now=NOW,recheck=lambda:True)
    assert preview()[0]=="RECONCILE_FIRST"


def test_wallet_handoff_and_protected_lifecycle():
    from backend.services.action.s2_runtime import funding_step, service_tick
    i=intent()
    def route(spot,um,**edit):
        return funding_step(i,**(dict(um_available=um,spot_available=spot,owner_redeemable="80",
                quota="100",cap="100",wallet_fresh=True,m6_block=False,guard=True,
                expires=NOW+60000,now=NOW)|edit))
    op,gap=route("20","0")
    assert op=="REDEEM" and D(gap)==D("70.126")
    assert route("90.126","0")[0]=="SPOT_TO_UM"
    assert route("0","90.126")[0]=="FUNDS_READY"
    assert route("20","0",m6_block=True)[0]=="FREEZE"
    assert route("20","0",wallet_fresh=False)[0]=="FREEZE"
    def step(**changes):
        return service_tick(i,fact(revision=1,**changes),now=NOW,paused=False,m6_gap="0",managed=True,
                            step=".001",net_release="95")
    assert step(entry_state="ABSENT")["params"]["side"]=="SELL"
    partial=dict(entry_state="PARTIALLY_FILLED",position=".30",entered=".30")
    assert step(**partial)["params"]["type"]=="STOP_MARKET"
    assert step(**partial,stop_qty=".30")["params"]["type"]=="TAKE_PROFIT_MARKET"
    partial.update(stop_qty=".30",take_qty=".30",protect_state="VERIFIED",entry_state="CANCELED")
    assert step(**partial,trigger="STOP")["params"]["side"]=="BUY"
    assert step(**partial,trigger="TAKE")["params"]["positionSide"]=="SHORT"
    assert step(**partial)["action"]=="PROTECTED"
    assert step(entry_state="FILLED",entered=".9",reduced=".9",take_qty=".9",
                owned_protection_ids=["manual"])["action"]=="RECONCILE_ALERT"
    assert step(entry_state="FILLED",entered=".9",reduced=".9",settled=True,
                owned_free_um="20")["action"]=="UM_TO_SPOT"


def test_terminal_order_scope_replay_and_slot_proof(factory):
    i=intent()
    row=claim(factory,OWNER,i,"ENTRY",now=NOW,recheck=lambda:True)
    data=dict(owner=OWNER,asset=i["asset"],native_ref="ref",client_id=row["client_id"],
              terminal=True,reconciled=True,flat=False,history_complete=True,no_siblings=True,remaining="0")
    def finish(proof):
        return observe_result(factory,OWNER,row["key"],client_id=row["client_id"],state="RECONCILED",
                              native_ref="ref",proof=proof)
    with pytest.raises(ValueError,match="SLOT"):
        finish(data)
    data["flat"]=True
    assert finish(data)==finish(data)
    with pytest.raises(ValueError):
        claim(factory,OWNER,i|{"sequence":1},"ENTRY",now=NOW,recheck=lambda:True)
    assert claim(factory,OWNER,i,"ENTRY",now=NOW,recheck=lambda:True) is None
    with pytest.raises(ValueError):
        claim(factory,OWNER,i,"ENTRY",now=NOW+60000,recheck=lambda:True)
    with pytest.raises(ValueError):
        transition(factory,i,"ENTRY",now=NOW,recheck=lambda:True,isolated_transport=lambda _:None)


def test_protection_native_templates_and_scoped_cancel(factory):
    from backend.services.action.s2_runtime import command
    def claim_row(op,**changes):
        i=intent()|dict(quantity=".9",remaining_short="0",sequence=0)|changes
        return claim(factory,OWNER,i,op,now=NOW,recheck=lambda:True)
    entry=claim_row("ENTRY")
    assert command(entry)[:2]==("POST","/fapi/v1/order")
    assert command(entry)[2]["price"]==intent()["entry"]
    stop=claim_row("STOP",remaining_short=".3",quantity=".3",sequence=1)
    assert command(stop)[1]=="/fapi/v1/algoOrder"
    assert command(stop)[2]["clientAlgoId"]==stop["client_id"]
    assert command(stop)[2]["triggerPrice"]==intent()["stop"]
    entry=observe_result(factory,OWNER,entry["key"],client_id=entry["client_id"],state="ACCEPTED",
        native_ref="oref",proof=dict(native_ref="oref",client_id=entry["client_id"]))
    cancel=claim_row("CANCEL_ENTRY",cancel_of=entry)
    assert command(cancel)[2]["origClientOrderId"]==entry["client_id"]
    with pytest.raises(ValueError,match="NOT_OWNED"):
        command(cancel|{"intent":cancel["intent"]|{"cancel_of":entry|{"owner":[8,"other"]}}})
    with pytest.raises(ValueError,match="UNCERTAIN"):
        claim_row("STOP",remaining_short=".3",quantity=".3",sequence=2)


@pytest.mark.parametrize("flow,kind",[("SPOT_TO_UM","MAIN_UMFUTURE"),("UM_TO_SPOT","UMFUTURE_MAIN"),
                                     ("REDEEM","redeem"),("SUBSCRIBE","subscribe")])
def test_only_exact_usdt_routes(flow,kind,factory):
    from backend.services.action.s2_runtime import command
    row=claim(factory,OWNER,intent()|dict(product="USDT001",amount="12.34"),
              flow,now=NOW,recheck=lambda:True)
    method,path,params=command(row)
    assert method=="POST" and params["amount"]=="12.34"
    if flow.endswith("SPOT") or flow.endswith("UM"):
        assert path=="/sapi/v1/asset/transfer" and params["type"]==kind and params["asset"]=="USDT"
    else:
        assert path.endswith("/"+kind) and params["productId"]=="USDT001"
    with pytest.raises(ValueError):
        command(row|{"owner":[8,"other"]})


def test_cumulative_fill_m6_and_window_clocks():
    from backend.services.action.s2_runtime import service_tick
    data=fact(revision=1,entry_state="CANCELED",position=".3",entered=".3",
              stop_qty=".3",take_qty=".3",protect_state="VERIFIED")
    def calc(amt="0",now=NOW,**edits):
        return service_tick(intent(),data|{"at":now}|edits,now=now,paused=True,m6_gap=amt,
                            managed=True,step=".001",net_release="95")
    assert D(calc("9.50")["params"]["quantity"])==D(".1")
    assert calc("9.50",entry_state="PARTIALLY_FILLED")["cancel_id"]=="s2-fixture"
    assert calc("0",now=NOW+14*24*HOUR-1)["action"]=="PROTECTED"
    assert calc("0",now=NOW+14*24*HOUR)["action"]=="CLOSE_SHORT"
    assert calc("0",position=".2",reduced=".1")["action"]=="RESIZE_OWN_PROTECTION"
    assert next_action(intent(),fact(entry_state="ABSENT"),now=NOW,paused=True)=="SKIP"
    assert next_action(intent(),fact(entry_state="ABSENT",at=NOW+60000),now=NOW+60000)=="SKIP"


def test_owner_approval_exact_clock_and_risk_separation(tmp_path):
    import json
    from types import SimpleNamespace
    from backend.services.investment_policy.short_direction import ShortDirection
    ctx={"policy_reference":{"bundle_sha256":"9"*64,"scope":"portfolio:7"},"mode":"POLICY_ACTIVE","status":"ACTIVE"}
    doc=dict(schema="wp.s2.astar.v1",account=OWNER[1],portfolio_id=7,method=METHOD,
             policy_ref="9"*64,symbols=sorted(a+"USDT" for a in POOL),instrument="USDT_PERPETUAL",
             margin="ISOLATED",leverage=1,strategy="S2",side="SHORT",source="INDEPENDENT_SETTLED_USDT",
             enabled=True,operations=["OPEN_SHORT","PROTECT","CANCEL_OWN","CLOSE_SHORT","EARN_GAP",
                                "SPOT_TO_UM","UM_TO_SPOT","IDLE_RETURN"],approved_at=T,expires_at=NOW+1,
             approval_ref="fixture-only",cap_usdt="360")
    def check(at=NOW,scope=ctx,**edits):
        f=tmp_path/"s2-astar-authorization.json"
        f.write_text(json.dumps(doc|edits))
        f.chmod(0o600)
        return case_authority(tmp_path,portfolio_id=7,account=OWNER[1],
                            policy=(scope,SimpleNamespace(short_direction=ShortDirection())),now=at)
    assert check()["authorization_ref"]
    from backend.services.action.s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS
    manual = dict(funding_mode=MANUAL_PREFUND, source=MANUAL_PREFUND_SOURCE,
                  operations=list(ORDER_OPERATIONS), cap_usdt="105")
    assert check(**manual)["funding_mode"] == MANUAL_PREFUND
    assert check(**(manual | {"operations": [*ORDER_OPERATIONS, "EARN_GAP"]})) is None
    assert check(**(manual | {"cap_usdt": None})) is None
    for bad in [dict(enabled=False),dict(enabled=1),dict(account="999"),dict(leverage=True),
                dict(policy_ref="8"*64),dict(source="LONG_TERM_SPOT"),dict(symbols=["BTCUSDT"]),
                dict(method="unbound"),dict(at=T-1),dict(at=NOW+1),dict(scope=ctx|{"status":"NOT_ACTIVE"})]:
        assert check(**bad) is None


def test_parallel_intents_cannot_spend_same_cash(factory):
    from concurrent.futures import ThreadPoolExecutor
    def reserve(asset):
        req=choose(plan(asset))[0]
        req.update(owner=OWNER,authority="b"*64,method=METHOD,sequence=0,
                   liquid_cap="102",expiry=req.pop("expires_at"))
        try:
            return claim(factory,OWNER,req,"ENTRY",now=NOW,recheck=lambda:True)["state"]
        except ValueError as err:
            return str(err)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses=list(pool.map(reserve,("SOL","ETH")))
    assert responses.count("CLAIMED")==1
    assert any("QUERY" in r or "BUDGET" in r for r in responses)
    with factory() as db:
        assert len(ledger(db,OWNER))==1


def test_operator_scope_stale_alert_and_missed_clock():
    from backend.services.action.s2_runtime import hourly_batch
    assert next_action(intent(),fact(at=NOW-2001),now=NOW)=="HALT_AND_ALERT"
    assert next_action(intent(),fact(owner=[7,"other"]),now=NOW)=="HALT_AND_ALERT"
    assert next_action(intent(),fact(side="LONG"),now=NOW)=="HALT_AND_ALERT"
    assert next_action(intent(),fact(entry_state="PARTIALLY_FILLED",position=".2",entered=".2",
                         first_fill=NOW-1),now=NOW)=="RECONCILE_ALERT"
    assert next_action(intent(),fact(trigger="STOP"),now=NOW)=="CANCEL_ENTRY"
    assert choose(plan(),now=NOW+60_000)[0]["reason"]=="SIGNAL_WINDOW_OR_ID"
    missing,rows=hourly_batch(None,{},decision=T,received_at={},now=NOW)
    assert len(missing)==21 and not rows
    assert choose(plan(),venue={"ETH":VENUE["ETH"]|dict(price_max="101")})[0]["reason"]=="INVALID_GRID"


def test_revoke_before_effect_no_retry(factory):
    approvals=iter([True,False])
    class NoWrite:
        offline_only=True
        def __call__(self,row):
            pytest.fail("unexpected isolated effect")
    assert transition(factory,intent(),"ENTRY",now=NOW,recheck=lambda:next(approvals),
                      isolated_transport=NoWrite())=="REVOKED_RECONCILE"
    assert transition(factory,intent(),"ENTRY",now=NOW,recheck=lambda:True,
                      isolated_transport=NoWrite())=="QUERY_ONLY"
    with pytest.raises(ValueError):
        observe_result(factory,OWNER,"missing",client_id="s2-fixture",state="ACCEPTED",
                     native_ref="missing",proof=dict(native_ref="missing",client_id="s2-fixture"))


def test_native_signed_lost_reply_only_get_on_restart(factory):
    import json
    from urllib.parse import parse_qs
    from backend.services.action.brokers.binance_s2_execution import S2NativeExecution
    from backend.services.broker_sync.binance.client import Configuration
    calls = []
    def transport(config, method, path, query, headers):
        calls.append((method, path))
        if path.endswith("/time"):
            return 200, {}, json.dumps({"serverTime": NOW}).encode()
        assert "signature" in parse_qs(query) and headers["X-MBX-APIKEY"] == "fixture"
        if method == "POST":
            raise ConnectionError()
        return 400, {}, b'{"code":-2013}'
    i = intent() | {"quantity": ".90", "remaining_short": "0"}
    venue = S2NativeExecution(Configuration(OWNER[1], "fixture", "synthetic", 8080),
                              lambda: NOW, transport=transport)
    with pytest.raises(ValueError, match="REVOKED"):
        venue.execute_once(factory, OWNER, i, "ENTRY", qualify=lambda *_: False)
    assert venue.execute_once(factory, OWNER, i, "ENTRY", qualify=lambda *_: True) == "QUERY_ONLY_ALERT"
    assert venue.execute_once(factory, OWNER, i, "ENTRY", qualify=lambda *_: True) == "QUERY_ONLY"
    with factory() as db:
        key = next(iter(ledger(db, OWNER)))
    with pytest.raises(ConnectionError, match="UNKNOWN"):
        venue.query(factory, OWNER, key)
    assert calls.count(("POST", "/fapi/v1/order")) == 1
    assert calls[-1] == ("GET", "/fapi/v1/order")


def test_signed_dynamic_cap_without_unsigned_fallback(factory):
    auth = dict(method=METHOD, account=OWNER[1], portfolio_id=OWNER[0], enabled=True, approved_at=T,
                expires_at=T+HOUR, authorization_ref="b"*64, cap_usdt=None)
    kwargs = dict(now=NOW, venue=VENUE, occupied={}, principal="360", eligible_cash="40",
                  m6_gap="0", m6_pending=False, risk_passed=True, reconciled=True, paused=False)
    assert prepare_batch(factory, OWNER, [plan()], authority=auth, **kwargs) == ("APPROVED_CAP_UNKNOWN", [])
    signed = auth | {"budget_basis": "QUALIFIED_SHARED_SETTLED_USDT"}
    status, rows = prepare_batch(factory, OWNER, [plan(stop="104")], authority=signed, **kwargs)
    assert status == "PREVIEW_ONLY" and rows[0]["reason"] == "CASH_BUFFER"
    assert prepare_batch(factory, OWNER, [plan()], authority=signed, **(kwargs | {"risk_passed": False})) == ("RISK_PAUSE", [])


def test_live_delta_contiguous_and_receipt_no_backfill():
    from backend.services.action.s2_runtime import archived_delta
    from backend.services.action.spot_sizing import fingerprint
    class Detector:
        digest = staticmethod(fingerprint)

        @staticmethod
        def validate(bars, n):
            assert len(bars) == n
            assert all(r["t"] - l["t"] == HOUR for l, r in zip(bars, bars[1:]))

        @staticmethod
        def hour_bars(minutes):
            return [{"t": int(minutes[0][0])}]

    before = [{"t": T-k*HOUR} for k in range(722, 1, -1)]
    minutes = [[t, 0, 0, 0, 0, 0, t+59_999] for t in range(T-HOUR, T, 60000)]
    receipt = dict(observed=T+50_000, rows=minutes, sha256=fingerprint(minutes))
    assert archived_delta(Detector, before, receipt, decision=T, now=T+120_000)[-1]["t"] == T-HOUR
    with pytest.raises(ValueError, match="DELTA"):
        archived_delta(Detector, before, receipt, decision=T, now=T+180_000)
    broken = minutes[1:] + minutes[-1:]
    with pytest.raises(ValueError, match="GAP"):
        archived_delta(Detector, before, receipt | {"rows": broken, "sha256": fingerprint(broken)},
                       decision=T, now=T+120_000)


@pytest.mark.parametrize("late", [False, True])
def test_native_fill_requires_exact_quantity_and_usdt_fee(factory, late):
    import json
    from backend.services.action.brokers.binance_s2_execution import S2NativeExecution
    from backend.services.broker_sync.binance.client import Configuration
    i = intent() | {"quantity": ".90", "remaining_short": "0"}
    row = claim(factory, OWNER, i, "ENTRY", now=NOW, recheck=lambda: True)
    reply = {"clientOrderId": row["client_id"], "orderId": 44, "symbol": "ETHUSDT",
             "positionSide": "SHORT", "side": "SELL", "executedQty": ".30"}
    def transport(config, method, path, query, headers):
        assert method == "GET"
        value = reply if path.endswith("/order") else [
            {"id": 7, "orderId": 44, "symbol": "ETHUSDT", "positionSide": "SHORT",
             "side": "SELL", "qty": ".20" if late else ".30", "commission": "0.015", "commissionAsset": "USDT"}
        ]
        return 200, {}, json.dumps(value).encode()
    venue = S2NativeExecution(Configuration(OWNER[1], "fixture", "synthetic", 8080),
                              lambda: NOW, transport=transport)
    if late:
        with pytest.raises(ConnectionError, match="INCOMPLETE"):
            venue.entry_trades(factory, OWNER, row["key"])
    else:
        order, trades = venue.entry_trades(factory, OWNER, row["key"])
        assert order["orderId"] == trades[0]["orderId"] == 44


@pytest.mark.parametrize("bad_child", [False, True])
def test_native_triggered_protection_fills(factory, bad_child):
    import json
    from backend.services.action.brokers.binance_s2_execution import S2NativeExecution
    from backend.services.broker_sync.binance.client import Configuration

    i = intent() | {"quantity": ".3", "remaining_short": ".3", "sequence": 1}
    row = claim(factory, OWNER, i, "STOP", now=NOW, recheck=lambda: True)
    child = {"orderId": 16, "symbol": i["asset"] + "USDT", "side": "BUY",
             "positionSide": "LONG" if bad_child else "SHORT", "executedQty": ".3"}
    parent = child | {"algoId": 12, "clientAlgoId": row["client_id"], "actualOrderId": "16",
                      "algoType": "CONDITIONAL", "positionSide": "SHORT", "orderType": "STOP_MARKET",
                      "quantity": ".3", "algoStatus": "FINISHED"}
    def transport(config, method, path, query, headers):
        assert method == "GET"
        fills = [child | {"qty": ".3", "id": 5, "commission": ".04", "commissionAsset": "USDT"}]
        return 200, {}, json.dumps({"/fapi/v1/algoOrder": parent, "/fapi/v1/order": child,
                                   "/fapi/v1/userTrades": fills}[path]).encode()
    venue = S2NativeExecution(Configuration(OWNER[1], "fixture", "synthetic", 8080),
                              lambda: NOW, transport=transport)
    assert venue.recover_claim(factory, OWNER, row["key"])["algoId"] == 12
    if bad_child:
        with pytest.raises(ConnectionError, match="CHILD_UNBOUND"):
            venue.protection_trades(factory, OWNER, row["key"])
    else:
        order, actual, fills = venue.protection_trades(factory, OWNER, row["key"])
        assert order["actualOrderId"] == str(actual["orderId"])
        assert D(fills[0]["qty"]) == D(".3")


def test_paused_cycle_protects_partial_even_when_m6_gap_unknown(factory):
    from backend.services.action.s2_scheduler import run_cycle
    i = intent()
    order = claim(factory, OWNER, i, "ENTRY", now=NOW, recheck=lambda: True)
    observe_result(factory, OWNER, order["key"], client_id=order["client_id"], state="ACCEPTED",
                   native_ref="7", proof={"client_id": order["client_id"], "native_ref": "7"})
    calls = []
    class Native:
        def execute_once(self, factory, owner, payload, action, *, qualify):
            assert owner == OWNER and qualify(owner, payload, action, NOW)
            calls.append((action, payload["quantity"]))
            return "ACCEPTED_VERIFY"
    def restore(row):
        return {"m6_gap": None, "quantity_step": ".001", "net_release": "100",
                "position": fact(position=".3", entered=".3", entry_state="PARTIALLY_FILLED", revision=2)}
    run_cycle(factory, OWNER, Native(), clock=lambda: NOW, enabled=False,
              input_at=lambda *_:pytest.fail("paused read"), restore=restore,
              qualify=lambda _, __, action, ___: action == "STOP", status=lambda state: state)
    assert calls == [("STOP", "0.3")]


@pytest.mark.parametrize(("protection", "consumer_fails"), [
    ("FAILED", False), ("FAILED", True), ("VERIFIED", False),
])
def test_protection_failure_reaches_consumer_when_cancel_succeeds(factory, caplog, protection, consumer_fails):
    from backend.services.action.s2_scheduler import register_scheduler, run_cycle

    order = claim(factory, OWNER, intent(), "ENTRY", now=NOW, recheck=lambda: True)
    observe_result(factory, OWNER, order["key"], client_id=order["client_id"], state="ACCEPTED",
                   native_ref="7", proof={"client_id": order["client_id"], "native_ref": "7"})
    calls = []
    jobs = []

    class Native:
        def execute_once(self, factory, owner, payload, action, *, qualify):
            assert action == "CANCEL_ENTRY"
            assert payload["cancel_of"]["key"] == order["key"]
            calls.append(action)
            return "ACCEPTED_VERIFY"

    class Scheduler:
        def add_job(self, call, *args, **kwargs):
            jobs.append(call)

    def restore(row):
        return {"m6_gap": None, "quantity_step": ".001", "net_release": "100",
                "position": fact(position=".3", entered=".3", entry_state="PARTIALLY_FILLED",
                                 stop_qty=".3", take_qty=".3", protect_state=protection, revision=2, owned_entry_id=row["client_id"])}

    def tick(*, status):
        return run_cycle(factory, OWNER, Native(), clock=lambda: NOW, enabled=False,
                         input_at=lambda *_: pytest.fail("paused read"), restore=restore,
                         qualify=lambda *_: True, status=status)

    delivered = []
    def consume(event):
        delivered.append(event)
        if event["code"] == "PROTECTION_FAILURE":
            calls.append("ALERT")
            if consumer_fails:
                raise OSError("fixture transport unavailable")

    assert not register_scheduler(Scheduler(), tick, health=consume)
    assert jobs == [] and delivered == []
    assert register_scheduler(Scheduler(), tick, enabled=True, health=consume)
    jobs[0]()
    expected = int(protection == "FAILED")
    assert calls == ["ALERT"] * expected + ["CANCEL_ENTRY"]
    assert delivered.count({"component": "s2_usdm", "code": "PROTECTION_FAILURE", "severity": "ERROR"}) == expected
    assert caplog.text.count("component=s2_usdm code=PROTECTION_FAILURE") == expected
    assert ("S2_HEALTH_DELIVERY_FAILED code=PROTECTION_FAILURE" in caplog.text) == consumer_fails


def test_safe_scheduler_opt_in_and_isolated_status_projection():
    from backend.services.action.s2_scheduler import register_scheduler, report_state
    jobs = []
    health = []
    class Scheduler:
        def add_job(self, call, *args, **kwargs):
            jobs.append(call)
    assert not register_scheduler(Scheduler(), lambda: None, health=health.append)
    assert not jobs
    states = iter(["PAUSED_RECOVERY_ONLY", "QUERY_ONLY_ALERT", "EMERGENCY_CLOSE_ALERT"])
    assert register_scheduler(Scheduler(), lambda *, status: status(next(states)), enabled=True, health=health.append)
    assert len(jobs) == 1
    for _ in range(3):
        jobs[0]()
    report_state("NO_QUALIFIED_ENTRY", health.append)
    assert [x["code"] for x in health] == ["PAUSED", "RESULT_UNKNOWN", "PROTECTION_FAILURE"]
    assert all(set(x) == {"code", "severity", "component"} for x in health)


def test_m6_priority_and_fresh_wallet_receipt_round_trip():
    from backend.services.action.s2_scheduler import wallet_plan
    i = intent()
    wallet = {
        "owner": OWNER, "authority": i["authority"], "sample_id": i["sample_id"], "asset": "USDT",
        "observed": NOW, "settled": True, "m6_gap": "0", "m6_pending": False, "inflight": False,
        "flat_reconciled": False, "owned_free_um": "0", "owned_free_spot": "20", "owned_earn": "100",
        "redeem_quota": "100", "transfer_cap": "100", "authority_expires": NOW + 60_000,
    }
    action, amount = wallet_plan(OWNER, i, wallet, now=NOW)
    assert action == "REDEEM" and D(amount) == D("70.126")
    assert wallet_plan(OWNER, i, wallet | {"inflight": True}, now=NOW)[0] == "S2_WALLET_UNQUALIFIED"
    assert wallet_plan(OWNER, i, wallet | {"owned_free_spot": "90.126"}, now=NOW)[0] == "SPOT_TO_UM"
    assert wallet_plan(OWNER, i, wallet | {"owned_free_um": "90.126"}, now=NOW)[0] == "FUNDS_READY"
    reclaim_wallet = wallet | {"owned_free_um": "90", "m6_gap": "17"}
    assert wallet_plan(OWNER, i, reclaim_wallet, now=NOW)[0] == "FREEZE"
    assert wallet_plan(OWNER, i, reclaim_wallet, now=NOW, returning=True)[0] == "WAIT_RECONCILIATION"
    assert wallet_plan(OWNER, i, reclaim_wallet | {"flat_reconciled": True}, now=NOW, returning=True) == ("UM_TO_SPOT", "17")


def test_cycle_dispatches_only_current_plan_with_settled_cash(factory):
    from backend.services.action.s2_scheduler import run_cycle
    base = intent()
    calls = []
    class Native:
        def execute_once(self, factory, owner, payload, action, *, qualify):
            assert payload["wallet_digest"]
            assert qualify(owner, payload, action, NOW)
            calls.append(action)
            return "ACCEPTED_VERIFY"
    class Wallet:
        inflight = True
        def observe(self, owner, payload):
            return {
                "owner": owner, "authority": payload["authority"], "sample_id": payload["sample_id"],
                "asset": "USDT", "observed": NOW, "settled": True, "m6_gap": "0", "m6_pending": False,
                "inflight": self.inflight, "owned_free_um": "100", "owned_free_spot": "0",
                "owned_earn": "0", "redeem_quota": "100", "transfer_cap": "100",
                "authority_expires": NOW + HOUR,
            }
    terms = dict(method=METHOD, account=OWNER[1], portfolio_id=OWNER[0], enabled=True, approved_at=T,
                 expires_at=NOW + HOUR, authorization_ref=base["authority"], cap_usdt="500")
    books = dict(authority=terms, venue=VENUE, occupied={}, principal="360", eligible_cash="500",
                 m6_gap="0", m6_pending=False, risk_passed=True, reconciled=True, paused=False)
    wallet = Wallet()
    def run(now):
        return run_cycle(factory, OWNER, Native(), clock=lambda: now, enabled=True,
                         input_at=lambda *_: ([plan()], books), restore=lambda *_: pytest.fail("no previous orders"),
                         qualify=lambda *_: True, status=lambda s:s, wallet=wallet)
    assert run(NOW) == "S2_WALLET_UNQUALIFIED" and not calls
    wallet.inflight = False
    assert run(NOW+60_000) == "OUTSIDE_ENTRY_WINDOW" and not calls
    assert run(NOW) == "ACCEPTED_VERIFY" and calls == ["ENTRY"]


@pytest.fixture
def owner_receipts():
    from backend.services.action.s2_owner_inputs import SCHEMA
    from backend.services.action.spot_sizing import fingerprint
    common = {"schema": SCHEMA, "owner": OWNER, "method": METHOD, "policy_ref": "a"*64,
              "complete": True, "authority_ref": "b"*64, "observed_at": NOW}
    authority = {"method": METHOD, "portfolio_id": OWNER[0], "account": OWNER[1], "enabled": True,
                 "approved_at": T, "expires_at": NOW+60_000, "policy_ref": "a"*64,
                 "authorization_ref": "b"*64, "cap_usdt": None,
                 "budget_basis": "QUALIFIED_SHARED_SETTLED_USDT"}
    native = common | dict(
        issuer="4.1", denomination="USDT", wallet_settled={"spot": "200", "earn": "900", "um": "100"},
        identity_verified=True, credential_source="BINANCE_QUANT", credential_source_verified=True,
        connect_reachable=True, region_product_eligible=True,
        withdrawals_enabled=False, futures_allowed=True, transfer_allowed=True, hedge=True,
        multi_asset=False, orders_complete=True, position_complete=True, history_complete=True,
        inflight=False, occupied_s2={}, symbols=[], configurations=[], venue_observed_at=NOW,
    )
    def event(kind, amount, ref, *, effective_at=T):
        return dict(event_ref=ref, kind=kind, amount=amount, effective_at=effective_at, settled=True)
    allocation = common | dict(
        issuer="4.5", native_at=NOW, native_digest=fingerprint(native),
        risk_passed=True, settled_complete=True, m6_pending=False, m6_gap="0",
        shared_sleeves={"spot": "175", "earn": "500", "um": "90"}, shared_settled="765",
        m6_reserved="100", withheld="45", occupied_s2={},
        capital_basis="QUALIFIED_EXTERNAL_NET_CONTRIBUTIONS", capital_complete=True, opening_evidence_sha256="1"*64,
        capital_events=[event("OPENING_ALLOCATION", "300", "opening"),
                        event("EXTERNAL_DEPOSIT", "100", "deposit"),
                        event("EXTERNAL_WITHDRAWAL", "40", "withdraw"),
                        event("INTERNAL_TRANSFER", "500", "earn"),
                        event("PROFIT", "25", "earn-profit")],
    )
    return authority, native, allocation


@pytest.mark.parametrize("network_metadata", [{}, {"ip_restrict": False}, {"fixed_egress_verified": False}])
def test_owner_projection_accepts_shared_quant_key_and_proves_p(owner_receipts, network_metadata):
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.spot_sizing import fingerprint
    authority, native, allocation = owner_receipts
    native.update(network_metadata, symbols=[eth_contract()],
                  configurations=[dict(symbol="ETHUSDT", marginType="ISOLATED", leverage=1)])
    allocation["native_digest"] = fingerprint(native)
    book, evidence = project_entry_book(OWNER, now=NOW, authority=authority, native=native, allocation=allocation)
    assert (D(book["principal"]), D(book["eligible_cash"])) == (D(360), D(620))
    assert evidence["method"] == METHOD and evidence["native_digest"] == allocation["native_digest"]
    assert [asset for asset, value in book["venue"].items() if value["gate"] == "QUALIFIED"] == ["ETH"]


@pytest.mark.parametrize("case", ["WRONG_DIGEST", "WRONG_OWNER", "STALE", "MISSING_OPENING",
                                  "UNKNOWN_M6", "FUTURE_EVENT", "DUPLICATE_OCCUPANCY", "OVERALLOCATED",
                                  "P_FROM_EARN", "OPENING_UNPROVEN", "CONNECT_DOWN", "CONNECT_UNPROVEN",
                                  "REGION_UNQUALIFIED", "WRONG_CREDENTIAL_SOURCE", "UNVERIFIED_CREDENTIAL_SOURCE",
                                  "MISSING_CREDENTIAL_SOURCE", "WRONG_CREDENTIAL_ACCOUNT", "FUTURES_UNAUTHORIZED",
                                  "TRANSFER_UNAUTHORIZED", "WITHDRAWALS_ENABLED"])
def test_owner_projection_missing_or_conflicting_facts_stay_blocked(owner_receipts, case):
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.spot_sizing import fingerprint
    authority, native, allocation = owner_receipts
    if case == "WRONG_DIGEST":
        allocation["native_digest"] = "7"*64
    elif case == "WRONG_OWNER":
        native["owner"] = [8, "other"]
        allocation["native_digest"] = fingerprint(native)
    elif case == "WRONG_CREDENTIAL_ACCOUNT":
        native["owner"] = [OWNER[0], "other"]
        allocation["native_digest"] = fingerprint(native)
    elif case == "WRONG_CREDENTIAL_SOURCE":
        native["credential_source"] = "BINANCE_ACCOUNT_READER"
        allocation["native_digest"] = fingerprint(native)
    elif case == "STALE":
        native["observed_at"] = NOW - 10_001
        allocation.update(native_digest=fingerprint(native), native_at=native["observed_at"])
    elif case == "MISSING_OPENING":
        allocation["capital_events"] = allocation["capital_events"][1:]
    elif case == "UNKNOWN_M6":
        allocation["m6_reserved"] = None
    elif case == "FUTURE_EVENT":
        allocation["capital_events"][1]["effective_at"] = NOW + 1
    elif case == "DUPLICATE_OCCUPANCY":
        allocation["occupied_s2"] = {"ETH": "2"}
    elif case == "OVERALLOCATED":
        allocation["shared_sleeves"]["earn"] = "901"
    elif case == "P_FROM_EARN":
        allocation["capital_basis"] = "EARN_PRINCIPAL"
    elif case == "OPENING_UNPROVEN":
        allocation["opening_evidence_sha256"] = ""
    else:
        field = {
            "CONNECT_DOWN": "connect_reachable",
            "CONNECT_UNPROVEN": "connect_reachable",
            "REGION_UNQUALIFIED": "region_product_eligible",
            "UNVERIFIED_CREDENTIAL_SOURCE": "credential_source_verified",
            "MISSING_CREDENTIAL_SOURCE": "credential_source",
            "FUTURES_UNAUTHORIZED": "futures_allowed",
            "TRANSFER_UNAUTHORIZED": "transfer_allowed",
            "WITHDRAWALS_ENABLED": "withdrawals_enabled",
        }[case]
        if case in {"CONNECT_UNPROVEN", "MISSING_CREDENTIAL_SOURCE"}:
            native.pop(field)
        else:
            native[field] = case == "WITHDRAWALS_ENABLED"
        allocation["native_digest"] = fingerprint(native)
    with pytest.raises(ValueError):
        project_entry_book(OWNER, now=NOW, authority=authority, native=native, allocation=allocation)


def test_default_off_cycle_never_requests_owner_books(factory, owner_receipts):
    from backend.services.action.s2_owner_inputs import bind_entry_reader
    from backend.services.action.s2_scheduler import run_cycle
    authority, native, allocation = owner_receipts
    touched = []
    def read_native(*args):
        touched.append("native")
        return native
    input_at = bind_entry_reader(OWNER, clock=lambda: NOW, authority_read=lambda *_: authority,
                                 native_read=read_native, allocation_read=lambda *_: allocation,
                                 signal_read=lambda *_: [plan()])
    def cycle(enabled):
        return run_cycle(factory, OWNER, None, clock=lambda: NOW, enabled=enabled,
                         input_at=input_at, restore=lambda *_: pytest.fail("empty book"),
                         qualify=lambda *_: pytest.fail("no candidate qualified"), status=lambda state: state)
    assert cycle(False) == "PAUSED_RECOVERY_ONLY" and not touched
    assert cycle(True) == "NO_QUALIFIED_ENTRY" and touched == ["native"]


@pytest.mark.parametrize("mode", ["off", "no_consumer", "bound", "installed"])
def test_backend_lifespan_registers_only_bound_s2_runtime(monkeypatch, mode, caplog):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from apscheduler.schedulers import asyncio as apscheduler
    from fastapi import FastAPI
    from backend.core import demo_mode, env
    from backend.services.action import m6_execution_job, m6_signal_job, order_poller
    from backend.services.action.brokers import mock
    from backend.services.daily_wealth import service as daily_wealth
    from backend.services.portfolio_history import daily_state, weekly_job
    from backend.services.weekly_investment import daily_report_job
    from app import fx_service

    monkeypatch.setattr(env, "load_project_environment", lambda _: None)
    from backend import main

    monkeypatch.setattr(main, "startup", Mock())
    monkeypatch.setattr(main.action_api, "_cached_adapter", None)
    monkeypatch.setattr(main, "_settings", SimpleNamespace(ibkr_account=None))
    monkeypatch.setattr(demo_mode, "PUBLIC_DEMO_MODE", False)
    monkeypatch.setenv("BROKER_MODE", "mock")
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT", "isolated")
    monkeypatch.setenv("WEALTHPILOT_S2_SCHEDULER_ENABLED", "0" if mode == "off" else "1")
    for name in ("GUOJIN_NATIVE_CONFIG", "WEALTHPILOT_CONSUMPTION_SYNC_CONFIG",
                 "WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mock, "get_mock_adapter", Mock())
    monkeypatch.setattr(mock, "shutdown_mock_adapter", Mock())
    monkeypatch.setattr(order_poller, "scan_orphan_orders", Mock(return_value=0))
    poller = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr(order_poller, "OrderPoller", Mock(return_value=poller))
    monkeypatch.setattr(fx_service, "configured_daily_path", Mock(return_value=None))
    monkeypatch.setattr(daily_wealth, "bind_capture", Mock(return_value=None))
    for module in (daily_state, weekly_job, daily_report_job, m6_signal_job, m6_execution_job):
        monkeypatch.setattr(module, "register_scheduler", Mock())

    jobs = {}
    scheduler = SimpleNamespace(add_job=lambda handler, *_, id, **__: jobs.setdefault(id, handler),
                                start=Mock(), shutdown=Mock())
    monkeypatch.setattr(apscheduler, "AsyncIOScheduler", Mock(return_value=scheduler))

    app = FastAPI()
    tick = Mock(side_effect=lambda *, status: status("EMERGENCY_CLOSE_ALERT"))
    receiver = Mock()
    app.state.s2_private_runtime = SimpleNamespace(tick=tick, health=None if mode == "no_consumer" else receiver)

    from backend.services.action import s2_manual_host, s2_observation
    if mode == "installed":
        runtime = app.state.s2_private_runtime
        del app.state.s2_private_runtime

        def private_start(host, factory, portfolio_id, *, enabled):
            assert enabled and not hasattr(host.state, "s2_private_runtime")
            host.state.s2_private_runtime = runtime
            return True

        monkeypatch.setattr(s2_manual_host, "install_private_host", private_start)

    async def start_and_stop():
        async with main.lifespan(app):
            scheduler.start.assert_called_once()
            m6_signal_job.register_scheduler.assert_called_once()
            m6_execution_job.register_scheduler.assert_called_once()
            tick.assert_not_called()
            receiver.assert_not_called()
            hourly = [fn for key, fn in jobs.items() if key.startswith("s2_observation_")]
            assert hourly == ([s2_observation.produce] if mode == "installed" else [])
            if mode in {"bound", "installed"}:
                jobs["s2_usdm_qualification"]()
                receiver.assert_called_once_with(
                    {"component": "s2_usdm", "code": "PROTECTION_FAILURE", "severity": "ERROR"}
                )
            else:
                assert "s2_usdm_qualification" not in jobs
        scheduler.shutdown.assert_called_once()

    asyncio.run(start_and_stop())
    assert ("code=HOST_BINDING_UNAVAILABLE" in caplog.text) == (mode == "no_consumer")


@pytest.mark.parametrize("case", ["unbound_connection", "paused", "unqualified_funds", "claim", "cancel_open", "cancel_terminal"])
def test_assembled_tick_isolated_owner_services(factory, owner_receipts, case):
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock

    from backend.services.action.brokers.binance_s2_execution import S2NativeExecution
    from backend.services.action.s2_host import assemble_runtime
    from backend.services.action.s2_scheduler import register_host_scheduler
    from backend.services.broker_sync.binance.client import Configuration

    authority, native, allocation = owner_receipts
    allocation["capital_complete"] = False
    recovering = case in {"claim", "cancel_open", "cancel_terminal"}
    if recovering:
        order = claim(factory, OWNER, intent() | {"quantity": ".90", "remaining_short": "0"},
                      "ENTRY", now=NOW, recheck=lambda: True)
        if case.startswith("cancel_"):
            order = observe_result(factory, OWNER, order["key"], client_id=order["client_id"], state="ACCEPTED",
                                   native_ref="44", proof={"client_id": order["client_id"], "native_ref": "44"})
            cancel = claim(factory, OWNER, intent() | {"cancel_of": order, "sequence": 2},
                           "CANCEL_ENTRY", now=NOW, recheck=lambda: True)

    def transport(config, method, path, query, headers):
        assert recovering and method == "GET" and path == "/fapi/v1/order"
        assert order["client_id"] in query
        receipt = dict(clientOrderId=order["client_id"], orderId=44, symbol="ETHUSDT",
                       positionSide="SHORT", side="SELL",
                       status="CANCELED" if case == "cancel_terminal" else "NEW")
        return 200, {}, json.dumps(receipt).encode()

    venue = S2NativeExecution(Configuration(OWNER[1], "fixture", "synthetic", 8080),
                              lambda: NOW, transport=Mock(side_effect=transport))
    native_read = Mock(return_value=native)
    reject = Mock(side_effect=AssertionError("must not run"))
    receiver = Mock()
    runtime = assemble_runtime(
        factory, OWNER, venue, clock=lambda: NOW,
        connection_ready=lambda *_: case != "unbound_connection",
        entries_enabled=lambda *_: case != "paused",
        authority_read=lambda *_: authority, native_read=native_read,
        allocation_read=lambda *_: allocation, signal_read=lambda *_: [plan()],
        position_read=reject, qualify=reject, health=receiver,
    )
    scheduler = SimpleNamespace(add_job=Mock())
    assert register_host_scheduler(scheduler, runtime)
    scheduler.add_job.call_args.args[0]()
    assert venue.transport.call_count == int(recovering)
    assert native_read.call_count == int(case == "unqualified_funds")
    reject.assert_not_called()
    codes = [call.args[0]["code"] for call in receiver.call_args_list]
    assert codes == {
        "unbound_connection": ["CONNECTION_UNQUALIFIED"],
        "paused": ["PAUSED"],
        "unqualified_funds": ["QUALIFIED_INPUT_UNAVAILABLE"],
        "claim": ["RECONCILIATION_REQUIRED"],
        "cancel_open": ["RESULT_UNKNOWN", "PROTECTION_RECONCILIATION_BLOCKED", "RECONCILIATION_REQUIRED"],
        "cancel_terminal": ["RECONCILIATION_REQUIRED"],
    }[case]
    if recovering:
        with factory() as db:
            state = ledger(db, OWNER)
        assert state[order["key"]]["state"] == "ACCEPTED"
        if case == "cancel_open":
            assert state[cancel["key"]]["state"] == "CLAIMED"
        elif case == "cancel_terminal":
            assert state[cancel["key"]]["state"] == "ACCEPTED"


@pytest.mark.parametrize("pending_action", ["CANCEL_ENTRY", "STOP", "SPOT_TO_UM"])
def test_partial_short_with_same_sample_unresolved_action(factory, pending_action):
    from unittest.mock import Mock

    from backend.services.action.s2_scheduler import run_cycle

    order = claim(factory, OWNER, intent(), "ENTRY", now=NOW, recheck=lambda: True)
    order = observe_result(factory, OWNER, order["key"], client_id=order["client_id"], state="ACCEPTED",
                           native_ref="44", proof={"client_id": order["client_id"], "native_ref": "44"})
    pending = claim(
        factory, OWNER,
        intent() | {"cancel_of": order, "sequence": 2, "quantity": ".3", "remaining_short": ".3"},
        pending_action, now=NOW, recheck=lambda: True,
    )
    history = []

    def restore(row):
        history.append(row["action"])
        if row["state"] == "CLAIMED":
            raise ConnectionError("fixture result unknown")
        return {"m6_gap": None, "quantity_step": ".001", "net_release": "100",
                "position": fact(position=".3", entered=".3", entry_state="PARTIALLY_FILLED", revision=3)}

    def execute_once(factory, owner, payload, action, *, qualify):
        assert pending_action == "SPOT_TO_UM" and action == "STOP"
        assert payload["quantity"] == "0.3"
        assert claim(factory, owner, payload, action, now=NOW, recheck=lambda: qualify(owner, payload, action, NOW))
        return "QUERY_ONLY_ALERT"

    venue = Mock(execute_once=Mock(side_effect=execute_once))
    status = Mock(side_effect=lambda state: state)
    for _ in range(2):
        assert run_cycle(
            factory, OWNER, venue, clock=lambda: NOW, enabled=True, restore=restore, status=status,
            input_at=lambda *_: pytest.fail("unresolved effect must block new entries"),
            qualify=lambda *_: True,
        ) == "RECONCILE_BEFORE_NEW_RISK"
    if pending_action == "SPOT_TO_UM":
        assert venue.execute_once.call_count == 1
        assert history == ["SPOT_TO_UM", "ENTRY", "SPOT_TO_UM", "STOP"]
    else:
        venue.execute_once.assert_not_called()
        assert history == [pending_action, pending_action]
    assert any(call.args == ("S2_PROTECTION_RECONCILIATION_BLOCKED",) for call in status.call_args_list)
    with factory() as db:
        assert ledger(db, OWNER)[pending["key"]]["state"] == "CLAIMED"


@pytest.mark.parametrize("case", ["off", "wrong_owner", "no_authority", "no_funds", "expired_after_signal"])
def test_quant_host_binding_refuses_unqualified_entry_before_io(factory, owner_receipts, monkeypatch, case):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi import FastAPI
    from backend.services.action.brokers import binance_s2_execution
    from backend.services.action.s2_host import bind_quant_runtime
    from backend.services.action.s2_scheduler import register_host_scheduler

    for name, value in {
        "BINANCE_UID": "987" if case == "wrong_owner" else OWNER[1],
        "BINANCE_QUANT_API_KEY": "isolated-fixture-key",
        "BINANCE_QUANT_API_SECRET": "isolated-fixture-secret",
        "BINANCE_HTTPS_CONNECT_PORT": "8080",
        "ENABLE_BINANCE_QUANT_SPOT_TRADING": "false",
    }.items():
        monkeypatch.setenv(name, value)

    app = FastAPI()
    construct = binance_s2_execution.S2NativeExecution
    forbid_transport = Mock(side_effect=AssertionError("fixture forbids any network I/O"))
    configured = Mock(side_effect=lambda config, clock: construct(config, clock, transport=forbid_transport))
    monkeypatch.setattr(binance_s2_execution, "S2NativeExecution", configured)
    authority, native, allocation = owner_receipts
    if case == "no_authority":
        authority["enabled"] = False
    if case == "no_funds":
        allocation["capital_complete"] = False

    stamp = NOW

    def signal(*_):
        nonlocal stamp
        assert case == "expired_after_signal"
        stamp += 10_001
        return [plan()]

    prepare_signal = Mock(side_effect=signal)
    read_native = Mock(return_value=native)
    receiver = Mock()
    args = dict(
        clock=lambda: stamp, connection_ready=lambda *_: True, entries_enabled=lambda *_: True,
        authority_read=lambda *_: authority, native_read=read_native,
        allocation_read=lambda *_: allocation, signal_read=prepare_signal,
        position_read=Mock(side_effect=AssertionError("empty ledger")),
        qualify=Mock(side_effect=AssertionError("no executable authority")), health=receiver,
    )
    if case == "off":
        assert not bind_quant_runtime(app, factory, OWNER, **args)
        configured.assert_not_called()
        assert not hasattr(app.state, "s2_private_runtime")
    elif case == "wrong_owner":
        with pytest.raises(ValueError, match="S2_HOST_BINDING_UNAVAILABLE"):
            bind_quant_runtime(app, factory, OWNER, enabled=True, **args)
        assert not hasattr(app.state, "s2_private_runtime")
    else:
        assert bind_quant_runtime(app, factory, OWNER, enabled=True, **args)
        assert configured.call_args.args[0].account_id == OWNER[1]
        scheduler = SimpleNamespace(add_job=Mock())
        assert register_host_scheduler(scheduler, app.state.s2_private_runtime)
        scheduler.add_job.call_args.args[0]()
        receiver.assert_called_once_with({
            "component": "s2_usdm", "code": "QUALIFIED_INPUT_UNAVAILABLE", "severity": "WARNING",
        })
    assert read_native.call_count == int(case in {"no_funds", "expired_after_signal"})
    assert prepare_signal.call_count == int(case == "expired_after_signal")
    forbid_transport.assert_not_called()
    with factory() as db:
        assert ledger(db, OWNER) == {}


@pytest.fixture
def prefund_receipts(owner_receipts):
    from backend.services.action.s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS
    from backend.services.action.spot_sizing import fingerprint

    authority, native, allocation = owner_receipts
    authority.update(funding_mode=MANUAL_PREFUND, source=MANUAL_PREFUND_SOURCE,
                     operations=list(ORDER_OPERATIONS), cap_usdt="250")
    native.update(transfer_allowed=False, um_available="110", non_s2_um_excluded=True, non_s2_um_positions=[], symbols=[eth_contract()],
                  configurations=[dict(symbol="ETHUSDT", marginType="ISOLATED", leverage=1)])
    native["wallet_settled"]["um"] = "140"
    allocation["shared_sleeves"]["um"] = "140"
    allocation.update(native_digest=fingerprint(native), shared_settled="815",
                      prefund_settlement_sha256="c"*64)
    return authority, native, allocation


@pytest.mark.parametrize(("native_um", "owned_um", "free", "cap", "m6_reserve", "expected"), [
    ("0", "0", "0", "250", "100", "0"),
    ("140", "140", "0", "250", "100", "0"),
    ("140", "55", "55", "250", "100", "55"),
    ("140", "140", "110", "250", "100", "105"),
    ("140", "140", "110", "80", "100", "80"),
    ("140", "140", "110", "250", "710", "60"),
])
def test_manual_prefund_owner_cap(prefund_receipts, factory, native_um, owned_um, free, cap, m6_reserve, expected):
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.spot_sizing import fingerprint

    auth, native, allocation = prefund_receipts
    auth["cap_usdt"] = cap
    native["wallet_settled"]["um"] = native_um
    native["um_available"] = free
    allocation["shared_sleeves"]["um"] = owned_um
    allocation.update(native_digest=fingerprint(native), shared_settled=str(675+int(owned_um)), m6_reserved=m6_reserve)
    book, _ = project_entry_book(OWNER, now=NOW, authority=auth, native=native, allocation=allocation)
    assert D(book["principal"]) == D(360)
    assert D(book["eligible_cash"]) == D(expected)
    assert book["venue"]["ETH"]["gate"] == "QUALIFIED"
    phase, previews = prepare_batch(factory, OWNER, [plan(stop="106")], now=NOW, **book)
    assert phase == "PREVIEW_ONLY"
    if D(expected) >= D("55"):
        assert previews[0]["reason"] == "PLANNED"
        assert previews[0]["funding_mode"] == auth["funding_mode"]
        assert D(previews[0]["liquid_cap"]) == D(expected)
    else:
        assert previews[0]["reason"] == "CASH_BUFFER"


@pytest.mark.parametrize("case", ["owner_um_mismatch", "overstated_free", "missing_settlement",
                                  "automatic_without_transfer", "manual_with_transfer", "mixed_authority"])
def test_manual_and_automatic_funding_contracts_do_not_mix(prefund_receipts, case):
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.spot_sizing import fingerprint

    authority, native, allocation = prefund_receipts
    if case == "owner_um_mismatch":
        native["wallet_settled"]["um"] = "139"
    elif case == "overstated_free":
        native["um_available"] = "141"
    elif case == "missing_settlement":
        allocation.pop("prefund_settlement_sha256")
    elif case == "automatic_without_transfer":
        authority.pop("funding_mode")
    elif case == "manual_with_transfer":
        native["transfer_allowed"] = True
    else:
        authority["operations"].append("UM_TO_SPOT")
    allocation["native_digest"] = fingerprint(native)
    with pytest.raises(ValueError):
        project_entry_book(OWNER, now=NOW, authority=authority, native=native, allocation=allocation)


@pytest.mark.parametrize("case", ["positive_gap", "unknown_gap", "pending", "month_boundary"])
def test_manual_prefund_priority_observable_before_signal(factory, prefund_receipts, case):
    from unittest.mock import Mock
    from backend.services.action.s2_owner_inputs import bind_entry_reader
    from backend.services.action.s2_scheduler import report_state, run_cycle
    from backend.services.action.spot_sizing import fingerprint

    authority, native, allocation = prefund_receipts
    stamp = NOW
    if case == "positive_gap":
        allocation["m6_gap"] = "5"
    elif case == "unknown_gap":
        allocation["m6_gap"] = None
    elif case == "pending":
        allocation["m6_pending"] = True
    else:
        stamp = int(datetime(2027,1,1,1,3,tzinfo=timezone.utc).timestamp()*1000)
        authority["expires_at"] = stamp + HOUR
        native.update(observed_at=stamp, venue_observed_at=stamp)
        allocation.update(observed_at=stamp, native_at=stamp, native_digest=fingerprint(native))

    no_io = Mock(side_effect=AssertionError("no signal, native venue write or wallet write"))
    source = bind_entry_reader(OWNER, clock=lambda: stamp, authority_read=lambda *_: authority,
                               native_read=lambda *_: native, allocation_read=lambda *_: allocation, signal_read=no_io)
    receiver = Mock()
    assert run_cycle(factory, OWNER, no_io, clock=lambda: stamp, enabled=True, input_at=source,
                     restore=no_io, qualify=no_io, status=lambda s: report_state(s, receiver), wallet=no_io) == "M6_PRIORITY"
    no_io.assert_not_called()
    assert [call.args[0]["code"] for call in receiver.call_args_list] == (
        ["PREFUND_M6_GAP_UNKNOWN", "M6_PRIORITY"] if case in {"unknown_gap", "pending"} else ["M6_PRIORITY"]
    )


def test_manual_prefund_admission_uses_90_percent_and_reserved_once():
    req = choose(plan(stop="104"), cash="105")[0]
    assert req["reason"] == "PLANNED"
    threshold = D(req["reserve"])
    occupied = {"SOL": D("94.5") - threshold}
    assert choose(plan(stop="104"), cash="105", occupied=occupied)[0]["reason"] == "PLANNED"
    from backend.services.action.s2_astar import select
    common = dict(now=NOW, principal="360", eligible_cash="105", occupied=occupied, venue=VENUE)
    assert select([plan(stop="104")], **common, available_after_reservations=threshold)[0]["reason"] == "PLANNED"
    assert select([plan(stop="104")], **common, available_after_reservations=threshold-D(".01"))[0]["reason"] == "CASH_BUFFER"


@pytest.mark.parametrize("case", ["success", "low_um", "flat", "protect", "exit"])
def test_manual_prefund_no_wallet_writes_even_on_partial_or_flat(factory, prefund_receipts, case):
    from unittest.mock import Mock
    from backend.services.action.s2_astar import MANUAL_PREFUND
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.s2_scheduler import run_cycle

    auth, native, allocation = prefund_receipts
    book, _ = project_entry_book(OWNER, now=NOW, authority=auth, native=native, allocation=allocation)
    reject = Mock(side_effect=AssertionError("wallet or funding mutation attempted"))
    venue = Mock()
    venue.execute_once.return_value = "ACCEPTED_VERIFY"
    wallet = Mock()
    wallet.execute_once = reject
    statuses = []
    exists = case in {"flat", "protect", "exit"}
    if exists:
        i = intent() | {"funding_mode": MANUAL_PREFUND, "liquid_cap": "105"}
        entry = claim(factory, OWNER, i, "ENTRY", now=NOW, recheck=lambda: True)
        observe_result(factory, OWNER, entry["key"], client_id=entry["client_id"], state="ACCEPTED",
                       native_ref="44", proof={"client_id": entry["client_id"], "native_ref": "44"})

    def restore(row):
        state = {"flat": fact(entry_state="CANCELED", settled=True, owned_free_um="110", revision=2),
                 "protect": fact(position=".3", entered=".3", entry_state="PARTIALLY_FILLED", revision=2),
                 "exit": fact(position=".3", entered=".3", entry_state="CANCELED", protect_state="FAILED", revision=2)}
        return {"m6_gap": None, "m6_pending": True, "quantity_step": ".001", "net_release": "100",
                "position": state[case]}

    def read_wallet(owner, i):
        assert not exists
        return dict(owner=owner, authority=i["authority"], sample_id=i["sample_id"], asset="USDT",
                    observed=NOW, settled=True, inflight=False, m6_gap="0", m6_pending=False,
                    funding_mode=MANUAL_PREFUND, authority_expires=NOW + HOUR,
                    owned_free_um="110" if case == "success" else "1")
    wallet.observe.side_effect = read_wallet
    def status(s):
        statuses.append(s)
        return s
    outcome = run_cycle(factory, OWNER, venue, clock=lambda: NOW, enabled=True, restore=restore,
                        input_at=reject if exists else lambda *_: ([plan()], book), qualify=lambda *_: True,
                        wallet=wallet, status=status)
    if case in {"success", "protect", "exit"}:
        assert venue.execute_once.call_args.args[-1] == {"success": "ENTRY", "protect": "STOP", "exit": "EXIT"}[case]
    else:
        venue.execute_once.assert_not_called()
    if exists:
        wallet.observe.assert_not_called()
        assert "S2_PREFUND_M6_GAP_UNKNOWN" in statuses
    if case == "flat":
        assert "S2_PREFUND_CLOSE_EVIDENCE_REQUIRED" in statuses
    if case == "low_um":
        assert outcome == "S2_PREFUND_WALLET_UNQUALIFIED"
    reject.assert_not_called()


def test_manual_prefund_durable_cap_duplicate_and_all_funding_rejected(factory):
    from backend.services.action.s2_astar import MANUAL_PREFUND
    from backend.services.action.s2_execution import FLOW
    i = intent() | {"funding_mode": MANUAL_PREFUND, "liquid_cap": "105"}
    for leg in FLOW:
        with pytest.raises(ValueError, match="S2_FUNDING_OPERATION_NOT_AUTHORIZED"):
            claim(factory, OWNER, i, leg, now=NOW, recheck=lambda: True)
    with pytest.raises(ValueError, match="S2_PREFUND_CAP_EXCEEDED"):
        claim(factory, OWNER, i | {"liquid_cap": "105.01"}, "ENTRY", now=NOW, recheck=lambda: True)
    row = claim(factory, OWNER, i, "ENTRY", now=NOW, recheck=lambda: True)
    assert claim(factory, OWNER, i, "ENTRY", now=NOW, recheck=lambda: True) is None
    with factory() as db:
        assert list(ledger(db, OWNER)) == [row["key"]]


@pytest.mark.parametrize("proof_change", [None, {"no_siblings": False}, {"history_complete": False},
                                          {"native_ref": "wrong"}, {"at": NOW-2001}, {"flat": False}])
def test_manual_prefund_flat_receipt_releases_slot_on_next_cycle(factory, proof_change):
    from unittest.mock import Mock

    from backend.services.action.s2_astar import MANUAL_PREFUND
    from backend.services.action.s2_scheduler import run_cycle

    i = intent() | {"funding_mode": MANUAL_PREFUND, "liquid_cap": "105"}
    entry = claim(factory, OWNER, i, "ENTRY", now=NOW, recheck=lambda: True)
    observe_result(factory, OWNER, entry["key"], client_id=entry["client_id"], state="ACCEPTED",
                   native_ref="44", proof={"client_id": entry["client_id"], "native_ref": "44"})
    original = dict(at=NOW, sample_id=i["sample_id"], entry_state="CANCELED", client_id=entry["client_id"],
                    native_ref="44", owner=OWNER, asset=i["asset"], terminal=True, reconciled=True,
                    flat=True, remaining="0", history_complete=True, no_siblings=True)
    stamp = NOW
    def restore(row):
        return {"m6_gap": "0", "m6_pending": False, "quantity_step": ".001", "net_release": "100",
                "position": fact(at=stamp, entry_state="CANCELED", entered=".3", reduced=".3",
                                 settled=True, owned_free_um="105", revision=3),
                "order_reconciliation": original | {"at": stamp} | (proof_change or {})}

    native = Mock()
    wallet = Mock()
    source = Mock(return_value=None)
    states = []
    def status(s):
        states.append(s)
        return s
    def tick():
        return run_cycle(factory, OWNER, native, clock=lambda: stamp, enabled=True,
                         input_at=source, restore=restore, qualify=lambda *_: True,
                         wallet=wallet, status=status)
    assert tick() == "RECONCILE_BEFORE_NEW_RISK"
    with factory() as db:
        assert ledger(db, OWNER)[entry["key"]]["state"] == ("RECONCILED" if proof_change is None else "ACCEPTED")
    stamp += HOUR
    if proof_change is None:
        assert "PREFUND_RETAINED" in states
        assert tick() == "S2_SOURCE_OR_LEDGER_UNAVAILABLE"
        source.assert_called_once_with(T + HOUR, stamp)
    else:
        assert "S2_PREFUND_CLOSE_EVIDENCE_REQUIRED" in states
        assert tick() == "RECONCILE_BEFORE_NEW_RISK"
        source.assert_not_called()
    native.execute_once.assert_not_called()
    wallet.observe.assert_not_called()
    wallet.execute_once.assert_not_called()


def test_prefund_not_due_is_distinct_from_unknown_and_foreign_wallet(prefund_receipts):
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.spot_sizing import fingerprint
    auth, native, allocation = prefund_receipts
    def read():
        allocation["native_digest"] = fingerprint(native)
        return project_entry_book(OWNER, now=NOW, authority=auth, native=native, allocation=allocation)
    allocation["m6_gap"] = None
    assert read()[0]["m6_gap"] is None
    allocation["m6_gap_status"] = "NOT_DUE"
    book, _ = read()
    assert book["m6_gap"] == "0" and book["eligible_cash"] == "105"
    native["non_s2_um_excluded"] = False
    with pytest.raises(ValueError, match="NON_STRATEGY_UM"):
        read()


def test_manual_return_notifies_once_until_confirmed_clear(factory, prefund_receipts):
    from unittest.mock import Mock
    from backend.services.action.s2_owner_inputs import bind_entry_reader
    from backend.services.action.s2_scheduler import register_scheduler, run_cycle

    authority, native, allocation = prefund_receipts
    allocation.update(m6_gap="8", s2_idle_returnable_usdt="5")
    never = Mock(side_effect=AssertionError("no broker or wallet writes"))
    receiver = Mock()
    source = bind_entry_reader(OWNER, clock=lambda: NOW, authority_read=lambda *_: authority,
                               native_read=lambda *_: native, allocation_read=lambda *_: allocation, signal_read=lambda *_: [])
    def tick(*, status):
        return run_cycle(factory, OWNER, never, clock=lambda: NOW, enabled=True, input_at=source, restore=never,
                         qualify=never, status=status, wallet=never)
    scheduler = Mock()
    assert register_scheduler(scheduler,tick,enabled=True,health=receiver)
    run = scheduler.add_job.call_args.args[0]
    run()
    run()
    allocation["m6_gap"] = None
    run()
    allocation["m6_gap"] = "8"
    run()
    allocation["m6_gap"] = "0"
    run()
    allocation["m6_gap"] = "8"
    run()
    notices = [c.args[0] for c in receiver.call_args_list if c.args[0]["code"]=="PREFUND_M6_MANUAL_REVIEW"]
    assert notices == [{"code":"PREFUND_M6_MANUAL_REVIEW","severity":"WARNING",
                        "component":"s2_usdm","returnable_usdt":"5"}]*2
    unknown, = [c.args[0] for c in receiver.call_args_list if c.args[0]["code"]=="PREFUND_M6_GAP_UNKNOWN"]
    assert "returnable_usdt" not in unknown
    never.assert_not_called()


@pytest.mark.parametrize("change", [
    None,
    {"margin_type": "CROSSED"},
    {"auto_add_margin": True},
    {"auto_add_margin": None},
    {"isolated_wallet_usdt": "0"},
])
def test_s2_prefund_needs_native_foreign_margin_segregation(prefund_receipts, change):
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.spot_sizing import fingerprint

    auth, native, allocation = prefund_receipts
    position = {"symbol": "XAUUSDT", "margin_type": "ISOLATED",
                "auto_add_margin": False, "isolated_wallet_usdt": "30"}
    assert native["non_s2_um_excluded"] is True
    if change is None:
        native.pop("non_s2_um_positions")
    else:
        native["non_s2_um_positions"] = [position | change]
    allocation["native_digest"] = fingerprint(native)
    with pytest.raises(ValueError, match="S2_NON_STRATEGY_UM_"):
        project_entry_book(OWNER, now=NOW, authority=auth, native=native, allocation=allocation)


def test_s2_prefund_accepts_native_isolation_but_excludes_same_symbol(prefund_receipts):
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.spot_sizing import fingerprint

    auth, native, allocation = prefund_receipts
    position = {"symbol": "XAUUSDT", "margin_type": "ISOLATED",
                "auto_add_margin": False, "isolated_wallet_usdt": "30"}
    def read(symbol):
        native["non_s2_um_positions"] = [position | {"symbol": symbol}]
        allocation["native_digest"] = fingerprint(native)
        return project_entry_book(OWNER, now=NOW, authority=auth, native=native, allocation=allocation)[0]
    assert read("XAUUSDT")["venue"]["ETH"]["gate"] == "QUALIFIED"
    assert read("ETHUSDT")["venue"]["ETH"]["gate"] == "NON_STRATEGY_POSITION"


@pytest.fixture
def native_batch(prefund_receipts):
    """Synthetic local GET receipts only. No key, network or runtime."""
    from base64 import b64encode
    import json
    from backend.services.action.s2_native_reader import _ROUTES
    from backend.services.action.spot_sizing import fingerprint

    auth, native, allocation = prefund_receipts
    bodies = dict(
        spot=dict(uid=OWNER[1], accountType="SPOT", canTrade=True,
                  balances=[dict(asset="USDT", free="200", locked="0")]),
        orders=[], earn=dict(total=1, rows=[dict(asset="USDT", totalAmount="900",
                                                collateralAmount="0", canRedeem=True)]),
        um=dict(assets=[dict(asset="USDT", walletBalance="140", availableBalance="110",
                             initialMargin="0")], positions=[], totalInitialMargin="0"),
        um_orders=[], algo=[],
        rights=dict(enableReading=True, enableWithdrawals=False, enableFutures=True,
                    enableUniversalTransfer=False, enableInternalTransfer=False),
        mode=dict(canTrade=True, dualSidePosition=True, multiAssetsMargin=False),
        venue=dict(symbols=native["symbols"]), config=native["configurations"],
    )
    coverage = {key: native[key] for key in (
        "schema", "issuer", "owner", "method", "policy_ref", "authority_ref", "observed_at",
        "complete", "credential_source", "credential_source_verified", "connect_reachable",
        "region_product_eligible", "orders_complete", "position_complete", "history_complete", "inflight")}
    coverage.update(batch_id="d"*64, history_digest="e"*64, settled_at=NOW, settled_complete=True)

    def capture():
        receipts = {}
        for name, payload in bodies.items():
            raw = json.dumps(payload).encode()
            receipts[name] = dict(owner=OWNER, batch_id=coverage["batch_id"], start=NOW, end=NOW,
                                  status=200, method="GET", unfiltered=True, path=_ROUTES[name],
                                  sha256=sha256(raw).hexdigest(), body_b64=b64encode(raw).decode())
        return dict(coverage=coverage | {"receipts_digest": fingerprint(receipts)}, receipts=receipts)
    return auth, allocation, bodies, coverage, capture


def test_native_snapshot_to_existing_owner_gate(native_batch):
    from unittest.mock import Mock
    from backend.services.action.s2_native_reader import bind_native_reader
    from backend.services.action.s2_owner_inputs import project_entry_book
    from backend.services.action.spot_sizing import fingerprint

    auth, allocation, bodies, _, capture = native_batch
    source = Mock(return_value=capture())
    read = bind_native_reader(OWNER, clock=lambda: NOW, read_once=source)
    native = read(OWNER, auth)
    source.assert_called_once_with()
    assert native["wallet_settled"] == {"spot": "200", "earn": "900", "um": "140"}
    assert native["um_available"] == "110"
    assert "uid" not in native and "body_b64" not in str(native)
    allocation.update(native_digest=fingerprint(native))
    book, evidence = project_entry_book(OWNER, now=NOW, authority=auth, native=native, allocation=allocation)
    assert book["venue"]["ETH"]["gate"] == "QUALIFIED"
    assert evidence["native_digest"] == fingerprint(native)
    bodies["um"]["assets"][0]["availableBalance"] = "100"
    with pytest.raises(ValueError, match="CROSS_OWNER"):
        project_entry_book(OWNER, now=NOW, authority=auth, native=bind_native_reader(
            OWNER, clock=lambda: NOW, read_once=capture)(OWNER, auth), allocation=allocation)


@pytest.mark.parametrize("case", [
    "uid", "wrong_scope", "old", "future", "policy", "approval", "history", "pending", "unsettled",
    "cross_batch", "wrong_leg", "page", "order", "algo", "spot_order", "position", "missing",
    "transfer", "withdraw", "available", "locked", "foreign", "sha", "post", "filtered", "rollback",
    "malformed", "timeout", "duplicate", "negative", "mode", "region", "partial", "empty",
])
def test_native_reader_rejects_incomplete_or_mixed_inputs(native_batch, case):
    from backend.services.action.s2_native_reader import bind_native_reader
    from backend.services.action.spot_sizing import fingerprint

    auth, _, bodies, proof, capture = native_batch
    if case == "uid": bodies["spot"]["uid"] = "wrong"
    if case == "wrong_scope": proof["owner"] = [8, OWNER[1]]
    if case == "old": proof["observed_at"] -= 10_001
    if case == "future": proof["observed_at"] += 1
    if case == "policy": proof["policy_ref"] = "c"*64
    if case == "approval": proof["authority_ref"] = "c"*64
    if case == "history": proof["history_complete"] = False
    if case == "pending": proof["inflight"] = True
    if case == "unsettled": proof["settled_complete"] = False
    if case == "page": bodies["earn"]["total"] = 2
    if case == "order": bodies["um_orders"].append({})
    if case == "algo": bodies["algo"].append({})
    if case == "spot_order": bodies["orders"].append({})
    if case == "position": bodies["um"]["positions"].append(dict(positionAmt="-1", isolatedWallet="0"))
    if case == "transfer": bodies["rights"]["enableUniversalTransfer"] = True
    if case == "withdraw": bodies["rights"]["enableWithdrawals"] = True
    if case == "available": bodies["um"]["assets"][0]["availableBalance"] = "141"
    if case == "locked": bodies["spot"]["balances"][0]["locked"] = "1"
    if case == "foreign": bodies["earn"]["rows"][0]["asset"] = "BTC"
    if case == "duplicate": bodies["um"]["assets"] *= 2
    if case == "negative": bodies["spot"]["balances"][0]["free"] = "-1"
    if case == "mode": bodies["mode"]["multiAssetsMargin"] = True
    if case == "region": proof.pop("region_product_eligible")
    if case == "partial": proof["position_complete"] = False
    if case == "empty": bodies["config"] = []
    batch = capture()
    rows = batch["receipts"]
    if case == "missing": del rows["algo"]
    if case == "cross_batch": rows["earn"]["batch_id"] = "0"*64
    if case == "wrong_leg": rows["um"]["owner"] = [8, OWNER[1]]
    if case == "post": rows["spot"]["method"] = "POST"
    if case == "filtered": rows["orders"]["unfiltered"] = False
    if case == "sha": rows["earn"]["sha256"] = "0"*64
    if case == "malformed": rows["um"]["body_b64"] = "!"
    if case == "timeout": rows["um"]["end"] += 1
    batch["coverage"]["receipts_digest"] = fingerprint(rows)
    times = iter([NOW, NOW, NOW-1 if case == "rollback" else NOW])
    read = bind_native_reader(OWNER, clock=lambda: next(times), read_once=lambda: batch)
    with pytest.raises(ValueError, match="S2_NATIVE_UNVERIFIED"):
        read(OWNER, auth)


def test_native_reader_binds_before_read_and_checks_after(native_batch):
    from unittest.mock import Mock
    from backend.services.action.s2_native_reader import bind_native_reader

    auth, _, _, _, capture = native_batch
    read = Mock(return_value=capture())
    native_read = bind_native_reader(OWNER, clock=lambda: NOW, read_once=read)
    for owner, approval in (([OWNER[0]+1, OWNER[1]], auth), (OWNER, auth | {"enabled": False}),
                            (OWNER, auth | {"funding_mode": None}), (OWNER, auth | {"expires_at": NOW})):
        with pytest.raises(ValueError, match="S2_NATIVE_UNVERIFIED"):
            native_read(owner, approval)
    read.assert_not_called()

    for finish in (NOW+2_001, NOW+10_000):
        times = iter([NOW, NOW, finish])
        result = bind_native_reader(OWNER, clock=lambda: next(times), read_once=read)(OWNER, auth)
        assert result["observed_at"] == NOW
    for finish in (NOW+10_001, NOW+60_000):
        times = iter([NOW, NOW, finish])
        with pytest.raises(ValueError, match="S2_NATIVE_UNVERIFIED"):
            bind_native_reader(OWNER, clock=lambda: next(times), read_once=read)(OWNER, auth)
    batch = capture()
    batch["receipts"]["config"]["start"] -= 1
    with pytest.raises(ValueError, match="S2_NATIVE_UNVERIFIED"):
        bind_native_reader(OWNER, clock=lambda: NOW, read_once=lambda: batch)(OWNER, auth)
    with pytest.raises(ValueError, match="S2_NATIVE_UNVERIFIED"):
        bind_native_reader(OWNER, clock=lambda: NOW, read_once=Mock(side_effect=TimeoutError))(OWNER, auth)


@pytest.mark.parametrize("fault", ["ok", "wrong_uid", "blocked", "stale", "unknown", "error",
                                   "partial", "stale_digest", "mismatch_owner", "wrong_history", "pending_ledger"])
def test_native_read_once_composes_exact_get_batch(native_batch, monkeypatch, fault):
    import json
    from backend.services.action import s2_native_source as src
    from backend.services.action.s2_native_reader import _ROUTES, bind_native_reader
    from backend.services.action.spot_sizing import fingerprint
    from backend.services.broker_sync.binance.client import Configuration, BinanceReadonlyClient

    auth, _, payload, proof, _ = native_batch
    config = Configuration(OWNER[1], "dummy", "unused", 1234)
    calls = []
    moment = [NOW]

    def fake(config, method, path, query, headers, **kwargs):
        assert method == "GET" and path in _ROUTES.values()
        assert ("signature=" in query) == (path != _ROUTES["venue"])
        assert ("X-MBX-APIKEY" in headers) == (path != _ROUTES["venue"])
        assert "symbol=" not in query and "symbolList=" not in query
        calls.append(path)
        name, = [k for k, route in _ROUTES.items() if route == path]
        if name == "earn":
            assert "asset=USDT" in query and "current=1" in query and "size=100" in query
        if fault == "error" and name == "um":
            return 403, {}, b"private venue error"
        return 200, {}, json.dumps(payload[name]).encode()

    monkeypatch.setattr(src, "connect_spot_transport", fake)
    monkeypatch.setattr(src, "connect_usdm_transport", fake)
    visited = []

    def original(path, parameters):
        visited.append(path)
        if path == "/api/v3/account":
            return payload["spot"] | {"uid": "other" if fault == "wrong_uid" else OWNER[1]}
        if fault == "partial":
            return {"total": 1, "rows": []}
        return {"rows": [], "total": 0} if path == "/sapi/v1/asset/transfer" else []

    client = BinanceReadonlyClient(config, attempts=1)
    monkeypatch.setattr(client, "get", original)
    proof.update(manual_redemptions=[], um_exclusive=True)
    if fault == "blocked": proof["settled_complete"] = False
    if fault == "unknown": proof.pop("region_product_eligible")
    if fault == "mismatch_owner": proof["owner"] = [OWNER[0]+1, OWNER[1]]
    if fault == "wrong_history": client.config = Configuration("other", "dummy", "unused", 1234)

    def independent(scope, native, history):
        assert scope == OWNER and history["end"] == NOW and history["start"] == T
        if fault == "stale": moment[0] += 10_001
        return dict(schema=proof["schema"], issuer="4.5", method=proof["method"], complete=True,
                    policy_ref=auth["policy_ref"], authority_ref=auth["authorization_ref"], observed_at=NOW,
                    owner=scope, native_at=NOW, risk_passed=True, m6_pending=fault=="pending_ledger",
                    receipts_digest=native["receipts_digest"],
                    history_digest=fingerprint(history) if fault != "stale_digest" else "f"*64)

    from backend.services.action.s2_coverage import OwnerCoverage

    def synthetic(self, scope, cut):
        assert scope == OWNER and cut == NOW
        if fault in {"blocked", "unknown", "mismatch_owner"}:
            raise ValueError("fixture: coverage failed")
        return lambda *_: proof

    monkeypatch.setattr(OwnerCoverage, "__call__", synthetic)

    def source():
        return src.bind_read_once(OWNER, clock=lambda:moment[0], authority_read=lambda *_: auth,
            opening_at=T, history_client=client, coverage_read=OwnerCoverage(None, OWNER),
            risk_read=independent, quant_read=lambda:config)()

    if fault != "ok":
        with pytest.raises(ValueError):
            source()
        if fault in {"blocked","unknown","mismatch_owner","wrong_history"}:
            assert calls == visited == []
        return
    batch = source()
    assert sorted(calls) == sorted(_ROUTES.values())
    assert set(batch["history"]["pages"]) and len(visited) == 1+len(batch["history"]["pages"])
    result = bind_native_reader(OWNER, clock=lambda:NOW, read_once=lambda:batch)(OWNER, auth)
    assert result["history_digest"] == fingerprint(batch["history"])
    assert result["receipts_digest"] == batch["risk"]["receipts_digest"]
    assert "signature=" not in str(batch) and "dummy" not in str(batch)
