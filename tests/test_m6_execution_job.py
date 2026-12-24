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
