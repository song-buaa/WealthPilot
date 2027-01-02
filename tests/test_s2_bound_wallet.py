"""Only fake client and synthetic owner batch. No scheduler registration or remote calls."""
from types import SimpleNamespace
import pytest

from backend.services.action import s2_bound_wallet as host, m6_earn_runtime as earn
from backend.services.action.brokers import binance_s2_funding as broker
from tests.test_s2_shared_dispatch import (NOW, OWNER, factory, dynamic_case, cut, native_batch, rig, plan, case,
                                     private_case, prefund_receipts, owner_receipts)


def test_original_clock_and_cut_only(rig,factory,dynamic_case,monkeypatch,caplog):
    caplog.set_level("INFO", logger="uvicorn.error.s2_health")
    run,sent,venue,pin,batch=rig
    from backend.services.action import quant_ops
    from backend.services.action import s2_shared_dispatch, s2_runtime
    monkeypatch.setattr(host,"_permit",s2_shared_dispatch._permit)
    monkeypatch.setattr(s2_shared_dispatch,"release_scope",lambda *_:(pin[0],NOW+50000))
    monkeypatch.setattr(quant_ops,"operations",lambda *a,**kw:quant_ops.DEFAULT.copy())
    auth=s2_runtime.read_authority(*OWNER,NOW)
    hooks=dynamic_case[3]
    fresh=hooks["native_read"](OWNER,auth)
    claims=hooks["allocation_read"](OWNER,auth,fresh)
    plan1=plan()
    readers=SimpleNamespace(signal_read=lambda *_:[plan1])
    bound=SimpleNamespace(factory=factory,owner=OWNER,clock=lambda:NOW,readers=readers,
                          entry_gate=lambda *_:True,_current=(fresh,claims,batch))
    state={"authority":auth,"occupied":{}}
    bound._cut=state,{host.FIELD:dict(snapshot=host.fingerprint(fresh),allocation=host.fingerprint(claims),pin=pin[0])}
    wallet=host.bind_wallet(bound,SimpleNamespace(observe=lambda *_:None))
    monkeypatch.delenv(host.PIN,raising=False)
    assert wallet.advance(OWNER,plan1.decision,[plan1],state) is None
    monkeypatch.setenv(host.PIN,pin[0])
    monkeypatch.setattr(host,"_terms",lambda *_:(dict(redemption_quota="200",redemption_minimum=".01",transfer_limit="200"),0,0))
    monkeypatch.setattr(earn,"authority",lambda *_:dict(product="USDT001"))
    monkeypatch.setattr(broker,"QuantWallet",lambda *args:venue)
    with pytest.raises(ValueError):
        wallet.advance(OWNER,plan1.decision-3600000,[plan1],state)
    readers.signal_read=lambda *_:[]
    with pytest.raises(ValueError):
        wallet.advance(OWNER,plan1.decision,[plan1],state)
    assert sent==[]
    assert not any("SHARED_IDLE_CUT" in rec.getMessage() for rec in caplog.records)
    assert wallet.advance(OWNER,plan1.decision,[],state) is None
    receipts = [rec.getMessage() for rec in caplog.records if "SHARED_IDLE_CUT" in rec.getMessage()]
    assert receipts == [f"component=s2_health decision={plan1.decision} code=SHARED_IDLE_CUT"]
    assert not sent
    readers.signal_read=lambda *_:[plan1]
    assert wallet.advance(OWNER,plan1.decision,[plan1],state)=="RECONCILE_BEFORE_NEW_RISK"
    assert len(sent)==1 and sent[0]["action"]=="REDEEM"
    with pytest.raises(ValueError):
        wallet.advance(OWNER,plan1.decision,[plan1],state)
    assert len(sent)==1
    assert wallet.reconcile(OWNER,sent[0])=="QUERY_ONLY_ALERT"


@pytest.mark.parametrize("terminal",["RECONCILED","ZERO_FILL","R07_RISK_ONLY","R07_EXTERNAL_ONLY","ACCEPTED"])
def test_history_or_resolved_digest_cannot_release_preset(factory,terminal):
    prior=dict(action="ENTRY",state=terminal,owner=OWNER,key="h",proof="sealed",
               intent={"authority":"legacy","sample_id":"old"},claimed_at=NOW-555)
    assert host._sweep(factory,OWNER,{"h":prior},{"authorization_ref":"legacy"},
                       {},{"m6_gap":"0"},lambda:NOW) is None


def test_previous_entry_is_never_a_fallback(factory):
    old=dict(action="ENTRY",state="RECONCILED",owner=OWNER,key="1",proof="sealed",
             intent={host.FIELD:{"pin":"pin"}},claimed_at=NOW-500)
    recent=dict(action="ENTRY",state="ZERO_FILL",owner=OWNER,key="2",claimed_at=NOW-200,intent={})
    assert host._sweep(factory,OWNER,{"1":old,"2":recent},{},{},{"m6_gap":"0"},lambda:NOW) is None


def test_signal_qualified_stub_without_paid_trade_is_never_returnable(factory,monkeypatch):
    monkeypatch.setenv(host.PIN,"d"*64)
    intent={host.FIELD:{"pin":"d"*64},"authorization_ref":"case","sample_id":"closed"}
    row=dict(action="ENTRY",state="RECONCILED",owner=OWNER,key="entry",proof="sealed",
             intent=intent,claimed_at=NOW-500,native_ref="10")
    assert not host.eligible_parent(OWNER,{"entry":row},row,{"authorization_ref":"case"})
    assert host._sweep(factory,OWNER,{"entry":row},{"authorization_ref":"case"},
                       {},{"m6_gap":"0"},lambda:NOW) is None


@pytest.mark.parametrize("pnl,expected",[("5","50"),("0","50"),("-1.23","48.77"),("-50",None),("-51",None)])
def test_return_cannot_sweep_preset_or_profit(monkeypatch,pnl,expected):
    parent = dict(action="ENTRY",state="RECONCILED",key="root",claimed_at=NOW-2000,
                  intent=dict(sample_id="funded"),round_trip=dict(delta=pnl,closed_at=NOW-1))
    book=dict(entry=parent)
    native=dict(observed_at=NOW,um_available="145",occupied_s2=False,non_s2_um_positions=False,
                inflight=False,orders_complete=True,position_complete=True)
    allocation=dict(m6_gap="0",shared_sleeves=dict(um="140"),settled_complete=True,withheld="0",
                    occupied_s2=False,m6_pending=False)
    monkeypatch.setattr(host,"eligible_parent",lambda *_:True)
    monkeypatch.setattr(host,"project_entry_book",lambda *a,**kw:(dict(occupied=False,m6_gap="0"),{}))
    def evaluate():
        return host._sweep(None,OWNER,book,dict(authorization_ref="auth"),native,allocation,lambda:NOW)
    assert evaluate() is None
    book["leg"]=dict(action="SPOT_TO_UM",state="RECONCILED",claimed_at=NOW-3000,
                     intent=dict(sample_id="funded",amount="50"))
    back=evaluate()
    assert (back and back["owned_idle"])==expected
    book["leg"]["intent"]["sample_id"]="older"
    assert evaluate() is None
