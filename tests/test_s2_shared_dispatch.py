"""R07.3 synthetic release, isolated store, fake one-shot venue. No real credentials."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from backend.services.action import s2_execution as book, s2_shared_dispatch as cash, s2_runtime
from tests.test_s2_shared_r07 import (NOW, OWNER, plan, factory, cut, dynamic_case, case,
                                     private_case, native_batch, prefund_receipts, owner_receipts)


@pytest.fixture
def rig(factory, cut, dynamic_case, monkeypatch,native_batch):
    _, batch, auth=cut
    from backend.services.action.s2_astar import MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS
    from backend.services.action.s2_wallet_roll import fingerprint
    auth=auth|dict(operations=list(ORDER_OPERATIONS),source=MANUAL_PREFUND_SOURCE)
    del auth["authorization_ref"]
    auth["authorization_ref"]=fingerprint(auth)
    batch["risk"]["authority_ref"]=batch["coverage"]["authority_ref"]=auth["authorization_ref"]
    rights=native_batch[2]["rights"]
    rights.pop("enableUniversalTransfer")
    rights.update(enableSpotAndMarginTrading=True,permitsUniversalTransfer=True,ipRestrict=False)
    fresh=native_batch[4]()
    batch.update(receipts=fresh["receipts"])
    batch["coverage"]["receipts_digest"]=batch["risk"]["receipts_digest"]=fresh["coverage"]["receipts_digest"]
    reads=dynamic_case[3]
    options=dict(redemption_quota="200",redemption_minimum=".01",transfer_limit="200")
    permit=["a"*64]
    monkeypatch.setattr(s2_runtime, "read_authority", lambda *_:auth)
    monkeypatch.setattr(cash,"_permit",lambda *_:(permit[0],"c"*64,NOW+50000))
    def read(owner,doc):
        wallet=reads["native_read"](owner,doc)
        return wallet,reads["allocation_read"](owner,doc,wallet),[plan()]
    sent=[]
    def submit(row, *, clock, check):
        with factory() as db:
            assert book.cash_blocked(db,*OWNER)
            assert book.ledger(db,OWNER)[row["key"]]==row
        assert check() is True
        sent.append(deepcopy(row))
        return dict(success=True,redeemId=415)
    venue=SimpleNamespace(send_once=submit)
    def run(**edit):
        request=dict(clock=lambda:NOW,product="USDT001",sample_id=plan().sample_id,
                     read_cut=read,receipts={},transport=venue,**options)
        return cash.send_leg(factory,OWNER,**(request|edit))
    return run,sent,venue,permit,batch


def test_durable_before_send_and_query_only_after_ack(rig, factory):
    go, sent, venue, pin, _=rig
    assert go()=="AWAIT_NATIVE_SETTLEMENT"
    assert go()=="QUERY_ONLY"
    assert len(sent)==1
    row,=sent
    assert row["action"]=="REDEEM" and row["intent"]["cash_pin"]==pin[0]
    assert row["intent"]["amount"]!="105"
    with factory() as db:
        snap=book.ledger(db,OWNER)[row["key"]]
        assert snap["state"]=="ACCEPTED" and snap["native_ref"]=="415" and book.cash_blocked(db,*OWNER)


@pytest.mark.parametrize("fault",["reset","bad","revoked","ambiguous","zero","junk"])
def test_prohibited_redispatch(rig,factory,fault):
    go,sent,venue,pin,_=rig
    def fail(row,*,clock,check):
        if fault=="revoked":
            pin[0]="b"*64
            assert not check()
            raise ValueError
        sent.append(row)
        if fault=="reset":
            raise ConnectionError
        return {"success":True, "redeemId":{"bad":False,"ambiguous":None,"zero":0,"junk":"4a"}[fault]}
    venue.send_once=fail
    assert go()=="QUERY_ONLY"
    assert go()=="QUERY_ONLY"
    assert len(sent)==(0 if fault=="revoked" else 1)
    with factory() as db:
        row,=book.ledger(db,OWNER).values()
        assert row["state"]=="CLAIMED" and book.cash_blocked(db,*OWNER)


def test_paused_without_go_receipt(factory,cut,monkeypatch):
    full, _, auth=cut
    assert full()["action"]=="REDEEM"
    monkeypatch.setattr(s2_runtime,"read_authority",lambda *_:auth)
    monkeypatch.delenv("WEALTHPILOT_S2_SHARED_RELEASE_SHA256",raising=False)
    with pytest.raises(ValueError):
        cash.send_leg(factory,OWNER,clock=lambda:NOW, product="USDT001",sample_id=plan().sample_id,
                      read_cut=None,receipts={},transport=None)
    with factory() as db:
        assert not book.ledger(db,OWNER)


def test_transport_token_survives_recreation(rig,factory,monkeypatch):
    from backend.services.action.brokers import binance_s2_funding as funding
    sent = []
    cfg = SimpleNamespace(account_id=OWNER[1],https_connect_port=123,
                          api_key="test-identity",api_secret="offline-fake")
    monkeypatch.setattr(funding, "quant_configuration",lambda:cfg)
    def post(_,method,path,query,headers,*,timeout):
        assert method=="POST" and path.endswith("/redeem")
        assert "productId=USDT001" in query and "redeemAll=false" in query and "destAccount=SPOT" in query
        sent.append(method)
        return 200, {}, b'{"success":true,"redeemId":15}'
    monkeypatch.setattr(funding,"connect_spot_transport",post)
    go,_,venue,_,_=rig
    assert go(transport=funding.QuantWallet(factory,OWNER))=="AWAIT_NATIVE_SETTLEMENT"
    with factory() as db:
        row,=book.ledger(db,OWNER).values()
        assert row["transport"]=="CONSUMED"
        assert row["state"]=="ACCEPTED"
    row.update(state="CLAIMED")
    with pytest.raises(ValueError):
        funding.QuantWallet(factory,OWNER).send_once(row,clock=lambda:NOW,check=lambda:True)
    assert sent==["POST"]


@pytest.mark.parametrize("leg,route,where",[
    ("REDEEM","/redeem",{"destAccount":"SPOT","redeemAll":"false"}),
    ("SUBSCRIBE","/subscribe",{"sourceAccount":"SPOT","autoSubscribe":"false"}),
    ("SPOT_TO_UM","/asset/transfer",{"type":"MAIN_UMFUTURE","asset":"USDT"}),
    ("UM_TO_SPOT","/asset/transfer",{"type":"UMFUTURE_MAIN","asset":"USDT"}),
])
def test_four_routes_only(leg,route,where):
    from backend.services.action.brokers.binance_s2_funding import _route
    from backend.services.action.s2_astar import METHOD
    from backend.services.action.spot_sizing import fingerprint
    item=plan()
    key=fingerprint([OWNER,METHOD,item.sample_id,leg,0])
    row=dict(owner=OWNER,state="CLAIMED",key=key,action=leg, client_id="s2-"+key[:29],
             intent=dict(owner=OWNER,method=METHOD,product="USDT001",sample_id=item.sample_id,
                         authority="b"*64,cash_pin="e"*64,earn_ref="c"*64,asset=item.asset,
                         amount="11.12345678",sequence=0,expiry=NOW+1200))
    verb,path,args=_route(row)
    assert verb=="POST" and path.endswith(route) and where.items()<=args.items()
    assert args["amount"]=="11.12345678"
    for edit in (dict(action="ENTRY"),dict(action="EXTERNAL"),dict(state="ACCEPTED"),
                 dict(intent=row["intent"]|dict(amount="1e8"))):
        with pytest.raises(ValueError):
            _route(row|edit)


def test_pin_binds_scope_and_expires(cut,monkeypatch,tmp_path):
    import json
    import hashlib
    from backend.services.action import quant_ops
    from backend.services.action.s2_astar import ORDER_OPERATIONS, MANUAL_PREFUND_SOURCE
    _, _, sample = cut
    parent=sample | dict(operations=list(ORDER_OPERATIONS),source=MANUAL_PREFUND_SOURCE)
    del parent["authorization_ref"]
    parent["authorization_ref"]=cash.fingerprint(parent)
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT",str(tmp_path/"db.json"))
    monkeypatch.setattr(s2_runtime,"read_authority",lambda *_:parent)
    monkeypatch.setattr(quant_ops,"accepts",lambda *_:True)
    doc=dict(schema="wp.s2.shared.r07.3",owner=OWNER,scope=cash._scope(OWNER,NOW,parent),
             authority=parent["authorization_ref"],policy=parent["policy_ref"],
             basis="QUALIFIED_SHARED_SETTLED_USDT", method=cash.SHARED_METHOD,asset="USDT",
             m6_first=True,gross_usage="1.00",external=False,actions=list(cash.FLOW),
             credential="BINANCE_QUANT",enabled=True,active_at=NOW,expires_at=NOW+1)
    path=tmp_path/"s2-shared-release.json"
    def install(d):
        raw=json.dumps(d).encode()
        path.write_bytes(raw)
        path.chmod(0o600)
        pin=hashlib.sha256(raw).hexdigest()
        monkeypatch.setenv("WEALTHPILOT_S2_SHARED_RELEASE_SHA256",pin)
        return pin
    for change in [dict(external=True),dict(operations=["WITHDRAW"]),dict(asset="BNB"),
                   dict(actions=list(cash.FLOW)+["DEPOSIT"]),dict(owner=[OWNER[0],"555"]),
                   dict(m6_first=1),dict(enabled=False),dict(gross_usage="1.01"),
                   dict(credential="BINANCE_READ"),dict(active_at=NOW+1)]:
        install(doc|change)
        with pytest.raises(ValueError):
            cash.release_scope(OWNER,NOW,parent)
    pin=install(doc)
    assert cash.release_scope(OWNER,NOW,parent)==(pin,NOW+1)
    with pytest.raises(ValueError):
        cash.release_scope(OWNER,NOW+1,parent)
    path.write_bytes(path.read_bytes()+b" ")
    with pytest.raises(ValueError):
        cash.release_scope(OWNER,NOW,parent)


@pytest.mark.parametrize("edit",["ok","age","late","double","side","other","short","history","drift","lost"])
def test_no_spend_until_dual_evidence(rig,factory,edit):
    from decimal import Decimal
    go,sent,_,_,_=rig
    assert go()=="AWAIT_NATIVE_SETTLEMENT"
    row, = sent
    leg=row["intent"]
    key=row["key"]
    after=leg["before"].copy()
    value=Decimal(leg["amount"])
    after.update(spot=str(Decimal(after["spot"])+value),earn=str(Decimal(after["earn"])-value))
    record=dict(redeemId="415",time=NOW+10,asset="USDT",productId=leg["product"],
                amount=leg["amount"],status="PAID",destAccount="SPOT")
    proof=dict(client_id=row["client_id"],native_ref="415",owner=OWNER,operation=row["action"],
               asset="USDT",status="SETTLED",history_complete=True,other_activity=False,
               amount=leg["amount"],history_digest=leg["history_digest"],matched_count=1,records=[record],
               opening_at=leg["opening_at"],closing_at=NOW+99,before=leg["before"],after=after)
    if edit=="age": record.update(time=NOW-1)
    if edit=="late": record.update(time=NOW+101)
    if edit=="double": proof.update(matched_count=2)
    if edit=="side": record.update(destAccount="FUNDING")
    if edit=="other": proof.update(other_activity=True)
    if edit=="short": after.update(earn=str(Decimal(after["earn"])+Decimal(".00000001")))
    if edit=="history": proof.update(history_complete=False)
    if edit=="drift": proof.update(history_digest="d"*64)
    if edit=="lost": proof.update(native_ref="416")
    def consume():
        return cash.close_leg(factory,OWNER,key,clock=lambda:NOW+100,evidence_read=lambda *_:proof)
    if edit=="ok":
        assert consume()["state"]=="RECONCILED"
        from backend.services.action.s2_native_cash import settled_legs
        with factory() as db:
            settled,=settled_legs(db,OWNER,NOW+100)
            assert settled["proof"]==proof
            assert settled["key"]==key and settled["native_ref"]=="415"
            with pytest.raises(ValueError):
                settled_legs(db,OWNER,NOW+99)
    else:
        with pytest.raises(ValueError):
            consume()
    with factory() as db:
        assert book.cash_blocked(db,*OWNER)==(edit!="ok")


def test_entry_and_m6_share_cash_boundary(rig,factory):
    from tests.test_s8_s2_astar import intent
    go,_,_,_,_=rig
    assert go()=="AWAIT_NATIVE_SETTLEMENT"
    with pytest.raises(ValueError,match="S2_FUNDS_RECONCILIATION_REQUIRED"):
        book.claim(factory,OWNER,intent(),"ENTRY",now=NOW,recheck=lambda:True)
    with factory() as db:
        row,=book.ledger(db,OWNER).values()
    assert row["state"]=="ACCEPTED"



@pytest.mark.parametrize("direction",["SPOT_TO_UM","UM_TO_SPOT"])
def test_real_transfer_history_spelling(direction):
    # A native history timestamp, status and owner attribution must all agree.
    from backend.services.action.s2_wallet_roll import _native
    row=dict(action=direction,intent=dict(amount="4.5"),native_ref="7001",claimed_at=NOW)
    native=dict(tranId=7001,asset="USDT",amount="4.50",timestamp=NOW+1,status="CONFIRMED",
                type="MAIN_UMFUTURE" if direction=="SPOT_TO_UM" else "UMFUTURE_MAIN")
    _native(row,dict(closing_at=NOW+2),native)
    for edit in [dict(timestamp=NOW-1),dict(status="PENDING"),dict(amount="4.51"),dict(type="MAIN_FUNDING")]:
        with pytest.raises(ValueError):
            _native(row,dict(closing_at=NOW+2),native|edit)
