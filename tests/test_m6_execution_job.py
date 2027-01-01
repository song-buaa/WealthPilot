from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base
from app.models import Portfolio
from backend.services.action import m6_execution_job as job
from backend.services.action.m6_monthly import monthly_signal
from tests.test_s8_m6_monthly import MONTHS, BASE

NOW=BASE+3605000


def test_no_execution_until_policy_and_owner_evidence_are_real(tmp_path,monkeypatch):
    engine=create_engine('sqlite:///'+str(tmp_path/'m6.sqlite'))
    Base.metadata.create_all(engine)
    factory=sessionmaker(bind=engine)
    with factory.begin() as db:
        db.add(Portfolio(id=1,name='test'))
    signal=monthly_signal(datetime(2027,1,1,tzinfo=timezone.utc).date(), MONTHS,known_at=BASE+1000)
    monkeypatch.setattr(job,'read_frozen',lambda *args:signal)
    calls=[]
    def evidence(*args):
        calls.append('evidence')
        return None
    def adapter(*args,**kwargs):
        raise AssertionError('unqualified may not access the trading adapter')
    args=dict(evidence_reader=evidence,adapter_factory=adapter,authority_reader=lambda *a,**k:{'enabled':True},clock=lambda:NOW)
    assert job.execute_once(factory,1,'123',policy_check=lambda _:False,**args)=='POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED'
    assert calls==[]
    assert job.execute_once(factory,1,'123',policy_check=lambda _:True,**args)=='M6_OWNER_EVIDENCE_UNAVAILABLE'
    assert calls==['evidence']
    args['clock']=lambda:BASE+1000
    assert job.execute_once(factory,1,'123',policy_check=lambda _:True,**args)=='OUTSIDE_M6_WINDOW'


def test_earn_funding_rebuilds_from_credited_spot_and_never_dispatches_late(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pytest

    engine=create_engine('sqlite:///'+str(tmp_path/'m6-earn.sqlite'))
    Base.metadata.create_all(engine)
    factory=sessionmaker(bind=engine)
    signal=monthly_signal(datetime(2027,1,1,tzinfo=timezone.utc).date(), MONTHS,known_at=BASE+1000)
    monkeypatch.setattr(job,'read_frozen',lambda *args:signal)
    clock=[NOW]
    prepared=[]
    reads=[]
    pending=[False]
    expired=[False]
    with factory.begin() as db:
        db.add(Portfolio(id=1,name='test'))

    def evidence(*args):
        cash = "17" if not reads else "26"
        reads.append(cash)
        return dict(snapshot=SimpleNamespace(account="123",allocated_btc="0",account_free_usdt=cash),
                    account_receipt={"m6_earn_principal":"9" if cash=="17" else "0"})

    def prepare(portfolio, signal, *, now, snapshot, **_):
        prepared.append(snapshot.account_free_usdt)
        return {"reason":"REBUILT_FROM_SPOT","intent":None}

    def fund(signal, evidence, result):
        assert evidence["snapshot"].account_free_usdt == "17"
        if expired[0]:
            clock[0] = BASE+3_900_000
        return "EARN_RECONCILIATION_PENDING" if pending[0] else "EARN_SETTLED_REBUILD"

    def forbidden(*args,**kwargs):
        pytest.fail("a redemption status can't dispatch an order")

    monkeypatch.setattr(job,"prepare_monthly_policy",prepare)
    args=dict(evidence_reader=evidence,adapter_factory=forbidden,authority_reader=lambda *a,**k:{"authorization_ref":"spot"},
              policy_check=lambda _:True,clock=lambda:clock[0],fund_buy=fund)
    assert job.execute_once(factory,1,"123",**args) == "REBUILT_FROM_SPOT"
    assert reads == prepared == ["17","26"]

    reads.clear(); prepared.clear(); pending[0]=True
    assert job.execute_once(factory,1,"123",**args) == "EARN_RECONCILIATION_PENDING"
    assert reads == prepared == ["17"]

    reads.clear(); prepared.clear(); pending[0]=False; expired[0]=True
    assert job.execute_once(factory,1,"123",**args) == "OUTSIDE_M6_WINDOW"
    assert reads == prepared == ["17"]


def test_exact_zero_target_with_unsettled_subscription_has_no_execution_path(tmp_path, monkeypatch):
    from dataclasses import replace
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import Mock
    import pytest
    from backend.services.action import m6_owner_inputs as inputs, m6_earn
    from backend.services.action.models import OrderRecord, SymbolStrategy

    engine=create_engine("sqlite:///"+str(tmp_path/"flat.sqlite"))
    Base.metadata.create_all(engine)
    factory=sessionmaker(bind=engine)
    long_signal=monthly_signal(datetime(2027,1,1,tzinfo=timezone.utc).date(), MONTHS, known_at=BASE+1000)
    frozen=replace(long_signal, long=False)
    prior=dict(allocated_btc=0, trade_count=0)
    held=dict(state="ACCEPTED",broker_id="1",transfer=dict(operation="subscribe"),
              opening=dict(observed_at=BASE-5000))
    cut=dict(account="123",orders=[],observed_at=NOW+3,orders_observed_at=NOW+4,
             balance_inventory=[dict(asset="BTC",free="0",locked="0"),dict(asset="USDT",free="1",locked="0")])
    refused=Mock(side_effect=AssertionError("no risk proposal, transfer, approval, or order"))
    monkeypatch.setattr(job,"read_frozen",lambda *_:frozen)
    monkeypatch.setattr(job,"inventory",lambda *_:prior)
    monkeypatch.setattr(inputs,"BinanceSyncService",lambda:SimpleNamespace(account_id="123"))
    monkeypatch.setattr(inputs,"capture_spot_account",lambda _:cut)
    monkeypatch.setattr(inputs,"pending_release",lambda *_:False)
    monkeypatch.setattr(inputs,"_opening",lambda *_:{"event":{}})
    monkeypatch.setattr(m6_earn,"journal",lambda *_:(0,0,"USDT001",held))
    monkeypatch.setattr(job,"prepare_monthly_policy",refused)
    monkeypatch.setattr(inputs,"create_runtime_adapter",refused)
    def unresolved():
        raise ValueError("M6_EARN_SETTLEMENT_UNVERIFIED")
    args=dict(evidence_reader=partial(inputs.evidence_reader,factory,warm_earn=unresolved),
              authority_reader=lambda *_,**kwargs:{"enabled":True},policy_check=lambda _:True,
              adapter_factory=refused, fund_buy=refused, clock=lambda:NOW+2)
    def check():
        tick=iter([NOW, NOW+10])
        return job.execute_once(factory,1,"123",**(args | dict(clock=lambda:next(tick))))
    for _ in range(2):
        assert check()=="M6_TARGET_ZERO_ALREADY_FLAT_EARN_UNRESOLVED"
    for row, patch in [(prior, dict(allocated_btc=1)),(prior, dict(trade_count=1)),
                       (cut,dict(account="other")), (cut,dict(orders=[{}])),
                       (cut,dict(orders_observed_at=NOW-1)),(cut,dict(orders_observed_at=NOW+60_004)),
                       (cut,dict(balance_inventory=[dict(asset="BTC",free="0",locked=".01"),dict(asset="USDT",free="1",locked="0")])),
                       (held,dict(state="CLAIMED")), (held,dict(transfer=dict(operation="redeem")))]:
        with monkeypatch.context() as isolated:
            for key,value in patch.items():
                isolated.setitem(row,key,value)
            with pytest.raises(ValueError,match="M6_EARN_SETTLEMENT_UNVERIFIED"):
                check()
    with monkeypatch.context() as isolated:
        isolated.setattr(inputs,"pending_release",lambda *_:True)
        with pytest.raises(ValueError,match="M6_EARN_SETTLEMENT_UNVERIFIED"):
            check()
    with monkeypatch.context() as isolated:
        isolated.setitem(cut,"balance_inventory",cut["balance_inventory"][:1])
        with pytest.raises(ValueError):
            check()
    with monkeypatch.context() as isolated:
        isolated.setitem(args,"evidence_reader",partial(inputs.evidence_reader,factory,warm_earn=lambda:True))
        assert check()=="M6_TARGET_ZERO_ALREADY_FLAT_EARN_UNRESOLVED"
    with monkeypatch.context() as isolated:
        isolated.setitem(args,"policy_check",lambda _:False)
        assert check()=="POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED"
        isolated.setitem(args,"authority_reader",lambda *_,**kw:None)
        assert check()=="AUTHORIZATION_DISABLED"
    frozen=long_signal
    with pytest.raises(ValueError,match="M6_EARN_SETTLEMENT_UNVERIFIED"):
        check()
    with factory() as session:
        assert not session.query(SymbolStrategy).count() and not session.query(OrderRecord).count()
    refused.assert_not_called()
