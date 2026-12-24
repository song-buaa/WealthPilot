from decimal import Decimal
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import pytest
from app.database import Base
from backend.services.action.m6_capital import opening, reconciled_capital, settled_deposits
from backend.services.action.m6_monthly import CapitalMovement
from backend.services.portfolio_history.spot_wallet_archive import _routes


def test_opening_once_and_exact_principal_bridge(tmp_path):
    import backend.services.action.models
    engine = create_engine('sqlite:///' + str(tmp_path/'test.sqlite'))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    inv = {'allocated_btc': Decimal(0), 'trade_count': 0, 'net_trade_usdt': Decimal(0)}
    receipt = {'account':'123','observed_at':1000,'balance_inventory':[{'asset':'USDT','free':'80','quantity':'100'}]}
    auth = {'portfolio_id':4,'account':'123','authorization_ref':'approved'}
    with factory() as session:
        original=opening(session,4,'123',receipt,authority=auth,inventory=inv,eligible_reserved_usdt='20')
        replay=opening(session,4,'123',receipt,authority=auth,inventory=inv,eligible_reserved_usdt='20')
    assert original == replay
    deposit=CapitalMovement('deposit:1','EXTERNAL_DEPOSIT','50',2000,True)
    inv['net_trade_usdt']=Decimal('-10')
    assert len(reconciled_capital(original,[deposit],inv,account='123',cash_total='140',now=3000))==2
    with pytest.raises(ValueError, match='CASH_BRIDGE'):
        reconciled_capital(original,[deposit],inv,account='123',cash_total='141',now=3000)


def test_actual_wallet_routes_and_qualified_native_deposits(monkeypatch):
    from backend.services.action import m6_capital
    routes = {label:([{'total':0}] if transfer else [[]]) for label,_,transfer in _routes()}
    routes['deposit']=[[{'id':'1','coin':'USDT','walletType':0,'transferType':0,'status':1,
                         'amount':'10.5','insertTime':1100,'completeTime':1200}]]
    class Client:
        def get(self,path,params):
            assert path == '/api/v3/account'
            return {'uid':123,'accountType':'SPOT'}
    monkeypatch.setattr(m6_capital,'collect_interval',lambda client,lower,upper:routes)
    result,digest=settled_deposits(Client(),'123',1000,2000)
    assert result==(CapitalMovement('binance:deposit:1','EXTERNAL_DEPOSIT','10.5',1200,True),)
    assert len(digest)==64
    routes['withdraw']=[[{'id':'unowned'}]]
    with pytest.raises(ValueError,match='UNCLASSIFIED_MOVEMENT'):
        settled_deposits(Client(),'123',1000,2000)


def test_checkpoint_reuses_qualified_prior_settlements(tmp_path):
    from backend.services.action.m6_capital import capital_history,checkpoint
    import backend.services.action.models
    engine=create_engine('sqlite:///'+str(tmp_path/'checkpoint.sqlite'))
    Base.metadata.create_all(engine)
    factory=sessionmaker(bind=engine)
    inv={'allocated_btc':Decimal(0),'trade_count':0,'net_trade_usdt':Decimal(0),'receipt_sha256':'inventory'}
    auth={'portfolio_id':4,'account':'123','authorization_ref':'approved'}
    receipt={'account':'123','observed_at':1000,'balance_inventory':[{'asset':'USDT','free':'100','quantity':'100','locked':'0'}]}
    with factory() as db:
        baseline=opening(db,4,'123',receipt,authority=auth,inventory=inv)
        start,previous,events=capital_history(db,4,'123',baseline)
        assert start==1000 and events==()
        after={'account':'123','observed_at':2000,'balance_inventory':[{'asset':'USDT','free':'120','quantity':'120','locked':'0'}]}
        deposit=CapitalMovement('deposit:1','EXTERNAL_DEPOSIT','20',1500,True)
        checkpoint(db,4,'123',baseline,start=start,end=2000,previous=previous,deposits=(deposit,),source_digest='source',account_receipt=after,inventory=inv)
        through,_,history=capital_history(db,4,'123',baseline)
        assert through==2000 and history==(deposit,)


def test_earn_principal_remains_strategy_equity_without_becoming_spot_funds():
    opening_receipt={"account":"123","event":{"event_ref":"owned","kind":"OPENING_ALLOCATION",
                     "amount":"100","effective_at":1000,"settled":True}}
    inv={"net_trade_usdt":Decimal("-10")}
    deposits=[CapitalMovement("deposit:1","EXTERNAL_DEPOSIT","20",2000,True)]
    kwargs=dict(account="123",now=4000,earn_principal="30",earn_spot_rewards="1")
    assert len(reconciled_capital(opening_receipt,deposits,inv,cash_total="81",**kwargs)) == 2
    with pytest.raises(ValueError,match="CASH_BRIDGE"):
        reconciled_capital(opening_receipt,deposits,inv,cash_total="111",**kwargs)


def test_s2_bank_legs_are_owned_and_idempotent_not_external_principal(monkeypatch):
    from dataclasses import replace
    from backend.services.action import m6_capital
    from backend.services.action.m6_monthly import net_principal, prefunded_cash

    class ReadOnly:
        def get(self, path, params):
            assert path == "/api/v3/account"
            return {"uid": 123, "accountType": "SPOT"}

    pages = {k: ([{"total": 0}] if t else [[]]) for k, _, t in _routes()}
    monkeypatch.setattr(m6_capital, "collect_interval", lambda *_: pages)

    def leg(route, ref, at, amount, before, after):
        raw = dict(status="CONFIRMED", asset="USDT", type=route, tranId=ref, amount=amount, timestamp=at)
        pages[route] = [{"total": 1, "rows": [raw]}]
        return dict(owner=[4, "123"], asset="USDT", native_ref=str(ref), amount=amount,
                    operation="SPOT_TO_UM" if route == "MAIN_UMFUTURE" else "UM_TO_SPOT",
                    funding_mode="MANUAL_PREFUND", attribution="S2_ONLY",
                    opening_at=at-10, closing_at=at+20, other_activity=False, history_complete=True, status="SETTLED",
                    before=dict(spot=before[0], um=before[1], earn="0"),
                    after=dict(spot=after[0], um=after[1], earn="0"),
                    native_receipt_sha256="1"*64, allocation_receipt_sha256="2"*64)

    out = leg("MAIN_UMFUTURE", 65, 1200, "75", ("200", "0"), ("125", "75"))
    back = leg("UMFUTURE_MAIN", 66, 1500, "15", ("125", "75"), ("140", "60"))
    def capture(proofs):
        return settled_deposits(ReadOnly(), "123", 1000, 2000, portfolio_id=4, prefund_proofs=proofs)[0]

    moves = capture([out, back])
    base = CapitalMovement("opening", "OPENING_ALLOCATION", "200", 900, True)
    pending = CapitalMovement("month-01", "EXTERNAL_DEPOSIT", "25", 2100, True)
    deposit = replace(pending, effective_at=1700)
    assert net_principal([base, *moves, pending], as_of=2000) == 200
    assert prefunded_cash([*moves, *moves], as_of=2000) == 60
    qualified = reconciled_capital({"account":"123", "event":base.__dict__},
                                  [*moves, *moves, deposit, deposit], {"net_trade_usdt":Decimal(0)},
                                  account="123", cash_total="165", now=2000)
    assert net_principal(qualified, as_of=2000) == 225
    with pytest.raises(ValueError, match="UNCLASSIFIED"):
        capture(())
    for rejected in ([out | {"owner": [4, "999"]}, back],
                     [out | {"attribution": "FOREIGN_UM"}, back],
                     [out | {"amount": "74"}, back]):
        with pytest.raises(ValueError):
            capture(rejected)
    pages["MAIN_UMFUTURE"][0]["rows"][0]["status"] = "PENDING"
    with pytest.raises(ValueError, match="SOURCE_UNQUALIFIED"):
        capture([out, back])
