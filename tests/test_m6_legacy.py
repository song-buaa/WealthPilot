from datetime import datetime, timezone
from types import SimpleNamespace
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import pytest
from app.database import Base
from backend.services.action.m6_legacy import release, pending_release, reconcile_release
from backend.services.action.m6_monthly import monthly_signal
from tests.test_s8_m6_monthly import MONTHS, BASE

NOW=BASE+3605000


class Adapter:
    _account_id='123'
    def __init__(self):
        self.calls=[]; self.sent=False; self.fail=False
    def _identity(self):
        return None
    def _send(self,method,path,params,**kwargs):
        self.calls.append((method,path,params))
        if method=='DELETE':
            kwargs['before_transport']()
            self.sent=True
            if self.fail:
                raise ConnectionError('unknown after send')
            return {'status':'CANCELED'}
        return {'orderId':9,'symbol':'BTCUSDT','side':'BUY','type':'LIMIT','timeInForce':'GTC',
                'status':'CANCELED' if self.sent else 'NEW','clientOrderId':'legacy-9',
                'origQty':'1','executedQty':'0','cummulativeQuoteQty':'0','price':'20'}
    def _trades_for_order(self,ref):
        return []


def setup(tmp_path):
    import backend.services.action.models
    engine=create_engine('sqlite:///'+str(tmp_path/'legacy.sqlite'))
    Base.metadata.create_all(engine)
    factory=sessionmaker(bind=engine)
    adapter=Adapter()
    authority={'authorization_ref':'approved','legacy_buy_order_refs':['9']}
    signal=monthly_signal(datetime(2027,1,1,tzinfo=timezone.utc).date(),MONTHS[:-1]+[("2026-12-31","110")],known_at=BASE+1000)
    receipt={'account':'123','orders':[{'native_id':9,'remaining_quantity':'1','limit_price':'20'}],
             'balance_inventory':[{'asset':'USDT','free':'80','locked':'20'}],'observed_at':NOW}
    after={'account':'123','orders':[],'balance_inventory':[{'asset':'USDT','free':'100','locked':'0'}],'observed_at':NOW}
    intent={'side':'BUY','account':'123','symbol':'BTCUSDT','strategy':'M6','policy_ref':'policy','expires_at':NOW+10000}
    args=dict(adapter=adapter,signal=signal,authority=authority,receipt=receipt,planned_refs=['9'],validated_buy_intent=intent,
              refresh=lambda:after,authority_reader=lambda *a,**k:authority,policy_reader=lambda _: 'policy',clock=lambda:NOW)
    return factory,adapter,args,after


def test_only_authorized_buy_releases_and_reconciles(tmp_path):
    factory,adapter,args,after=setup(tmp_path)
    bad=dict(args,validated_buy_intent={**args['validated_buy_intent'],'side':'SELL'})
    with pytest.raises(ValueError,match='NOT_AUTHORIZED'):
        release(factory,1,'123',**bad)
    assert adapter.calls==[]
    assert release(factory,1,'123',**args)==after
    assert not pending_release(factory,1,'123')
    assert release(factory,1,'123',**args)==after
    assert sum(m=='DELETE' for m,_,_ in adapter.calls)==1


def test_uncertain_send_is_read_only_reconciled(tmp_path):
    factory,adapter,args,after=setup(tmp_path)
    adapter.fail=True
    with pytest.raises(ConnectionError):
        release(factory,1,'123',**args)
    assert len(pending_release(factory,1,'123'))==1
    with pytest.raises(ValueError,match='UNLOCK_MISMATCH'):
        reconcile_release(factory,1,'123',adapter=adapter,refresh=lambda:{**after,'balance_inventory':[{'asset':'USDT','free':'99','locked':'0'}]},clock=lambda:NOW)
    assert reconcile_release(factory,1,'123',adapter=adapter,refresh=lambda:after,clock=lambda:NOW)==after
    assert not pending_release(factory,1,'123')
    assert sum(m=='DELETE' for m,_,_ in adapter.calls)==1
