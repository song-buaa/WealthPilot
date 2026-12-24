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
