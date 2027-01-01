"""R07 Revision 2: frozen time, local files, synthetic correlated native fills, no network."""
from datetime import datetime
from decimal import Decimal
import json

import pytest

from backend.services.action import s2_telegram as tg
from backend.services.action import s2_owner_notice as notice
from backend.services.action.s2_heartbeat import write_file
from tests.test_s2_personal_watch import sender, venue
from .test_s2_entry_recovery import NOW, factory, OWNER
from .test_s2_heartbeat import Heartbeat

M=60_000
T=int(datetime(2026,12,31,8,0,tzinfo=notice.LOCAL).timestamp()*1000)
ASSET="XLM"


def view(at,*items, mode=None):
    x=dict(schema_version=1,observed_at=at,incidents=dict.fromkeys(items,{}),outbox=[],
           watch_facts={}, pending_stops=[],live_positions=[])
    if mode:
        x["watch_facts"][ASSET]=dict(scope="case",stop_at=T,protected=mode=="safe")
        if mode!="safe":
            x["incidents"].update(PROTECTION_UNKNOWN={},ENTRY_UNRESOLVED={})
            x["pending_stops"]=[ASSET]
            x["protection_observations"]={ASSET:dict(value=mode,claimed=T,at=at)}
        if mode!="EXTERNAL_FLAT":
            x["live_positions"]=[ASSET]
    return x


def test_hours_same_risk_do_not_let_other_checks_raise_or_clear():
    state={}
    for minute,expected in [(0,1),(1,0),(4,0),(5,1),(6,0),(33,0),(35,1),(37,0)]:
        now=T+minute*M
        doc=view(now,"STREAM_UNQUALIFIED" if minute%2 else "PAPER_FAULT",mode="EXPOSED")
        lines=notice.plan(state,doc,[],now)
        assert len(lines)==expected
    changed=T+38*M
    end=view(changed,mode="EXTERNAL_FLAT")
    recovery,=notice.plan(state,end,[],changed)
    assert "外部" in recovery and "未知" in recovery and "紧急" not in recovery
    for j in range(1,40):
        at=changed+j*20_000
        assert not any("止损" in s or "有仓" in s for s in
                       notice.plan(state,view(at,mode="EXTERNAL_FLAT"),[],at))
    assert not any("解除" in s for s in notice.plan(state,view(at),[],at))


def test_worse_is_immediate_unknown_not_flat_and_distinct_samples():
    z={}
    assert notice.plan(z,view(T,mode="unknown"),[],T)
    assert any("止损" in k for k in notice.plan(z,view(T+20,mode="EXPOSED"),[],T+20))
    assert not notice.plan(z,view(T+21,mode="unknown"),[],T+21)
    doc=view(T+22,mode="EXTERNAL_FLAT")
    doc["protection_observations"][ASSET]["claimed"]-=1
    assert not notice.plan(z,doc,[],T+22)
    assert notice.plan(z,view(T+23,mode="safe"),[],T+23)
    assert notice.plan(z,view(T+24,mode="EXPOSED"),[],T+24)
    doc=view(T+25,mode="EXPOSED")
    doc["watch_facts"][ASSET]["scope"]="next"
    assert notice.plan(z,doc,[],T+25)


def test_ordinary_latch_and_nontrading_noise():
    z={}
    for code in ("PAPER_FAULT","ENTRY_REJECTED","PAUSED","M6_PRIORITY"):
        assert not notice.plan(z,view(T,code),[],T)
    for minutes,code in [(0,"SCAN_MISSING"),(5,"STREAM_UNQUALIFIED"),(10,"SCAN_INCOMPLETE"),(14,None),(15,"STREAM_UNQUALIFIED")]:
        at=T+minutes*M
        assert not notice.plan(z,view(at,*([code] if code else [])),[],at)
    at+=1
    assert len(notice.plan(z,view(at,"STREAM_UNQUALIFIED"),[],at))==1
    assert not notice.plan(z,view(at+M,"STREAM_UNQUALIFIED"),[],at+M)
    assert not notice.plan(z,view(at+2*M),[],at+2*M)
    assert len(notice.plan(z,view(at+3*M),[],at+3*M))==1
    assert not notice.plan(z,view(at+4*M),[],at+4*M)


def fill(qty="2", role="ENTRY"):
    leg=dict(symbol=ASSET+"USDT",orderId=9,positionSide="SHORT",side="SELL" if role=="ENTRY" else "BUY")
    return notice.receipt(ASSET,role,leg|dict(executedQty=qty),[
        leg|dict(id=1,qty="1",price="4"),leg|dict(id=2,qty=str(Decimal(qty)-1),price="6")])


def test_native_partial_cumulative_dedup_separate_risk():
    state={}
    for q,n in (("2",2),("2",0),("3",1),("2",0)):
        data=view(T,mode="EXPOSED")
        k,f=fill(q)
        lines=notice.plan(state,data|dict(fill_notes={k:f}),[],T)
        assert len(lines)==n
        if n==2:
            assert all(s in lines[0] for s in ("累计成交 2","均价 5","10.0000","保护状态待核"))
            assert "紧急" in lines[1]
    for side in ("STOP","TAKE","EXIT","EXTERNAL"):
        _,row=fill("2",side)
        assert "净损益待核" in notice.trade_line(row,"")
    with pytest.raises(ValueError):
        notice.receipt(ASSET,"ENTRY",{},[])


def test_critical_retry_recomputes_latest_and_restart(tmp_path):
    tmp_path.chmod(0o700)
    sender(tmp_path)
    log=[]
    def fail(*a,**kw):
        log.append(kw["text"])
        raise TimeoutError()
    def accept(*a,**kw):
        log.append(kw["text"])
        return venue(*a,**kw)
    path=tmp_path/"s2-incidents.json"
    write_file(path,view(T,mode="EXPOSED"))
    assert tg.notify(tmp_path,T,[],transport=fail)=="FAILED_RETRY"
    write_file(path,view(T+M,mode="EXTERNAL_FLAT"))
    assert tg.notify(tmp_path,T+M,[],transport=accept).startswith("API_ACCEPTED")
    assert "外部" in log[-1] and "没有有效止损" not in log[-1]
    assert tg.notify(tmp_path,T+M+500,[],transport=accept)=="NO_CHANGE"
    assert not tg.load(tmp_path/tg.QUEUE)["failed"]


def test_daily_clock_private_and_no_restart_duplicate(tmp_path):
    tmp_path.chmod(0o700)
    sender(tmp_path)
    sent=[]
    def send(*a,**kw):
        sent.append(kw["text"])
        return venue(*a,**kw)
    for i in (-1,0,1,9000,3_600_000,86_400_000):
        now=T+60*M+i
        write_file(tmp_path/"s2-incidents.json",view(now)|dict(stream_ready=True,scan="NO_SETUP"))
        tg.notify(tmp_path,now,[],transport=send)
    assert len(sent)==2
    assert all(k in sent[0] for k in ("09:00","GLDM","M6","Astar","USDT","待核","正常"))
    assert "2026-12-31" in tg.load(tmp_path/tg.QUEUE)["digest_accepted"] or "2027-01-01" in tg.load(tmp_path/tg.QUEUE)["digest_accepted"]


def test_monthly_projection_is_read_only(tmp_path,factory):
    from backend.services.action.models import AuditLog
    with factory() as session:
        original=session.query(AuditLog).count()
        data=notice.business_summary(session,OWNER,T)
        assert session.query(AuditLog).count()==original and not session.dirty and not session.new
        assert "long" not in data


def test_retirement_has_one_scope_and_late_contradiction_escalates():
    state={}
    closed=view(T,"PROTECTION_UNKNOWN","ENTRY_UNRESOLVED") | dict(
        external_exit_review={"local_risk":"RETIRED"},retired_assets=[ASSET],retired_scopes={ASSET:"v1"})
    first,=notice.plan(state,closed,[],T)
    assert "未知" in first and "重复平仓" in first
    assert not notice.plan(state,closed,[],T+2*M)
    page=notice.plan(state,view(T+2*M,mode="EXPOSED")|dict(late_conflict=True),[],T+2*M)
    assert any("冲突" in text for text in page)
    assert any("没有有效止损" in text for text in page)


def test_receipt_scope_cumulative_no_order_alias_and_cash_no_invented_net():
    source=dict(symbol=ASSET+"USDT",side="BUY",positionSide="SHORT",orderId=333777)
    row=source | dict(qty="1.5",price="2",id=4,time=T,commissionAsset="USDT",
                      realizedPnl="2.1",commission="0.01")
    native=source | dict(executedQty="1.5")
    key,fact=notice.receipt(ASSET,"TAKE",native,[row])
    line=notice.trade_line(fact,"当前覆盖待核。")
    assert all(s in line for s in ("2.1","0.01","待核","3.0000"))
    assert "333777" not in line+json.dumps(fact)
    for override in ({"id":None},{"orderId":12},{"positionSide":"LONG"},{"side":"SELL"},
                     {"qty":"0.01"},{"price":"NaN"},{"symbol":"other"}):
        with pytest.raises((ArithmeticError, ValueError)):
            notice.receipt(ASSET,"TAKE",native,[row | override])
    with pytest.raises(ValueError):
        notice.receipt(ASSET,"TAKE",native | dict(executedQty="3"),[row,row])


def test_one_day_expired_daily_not_replayed_after_ambiguous_response(tmp_path):
    tmp_path.chmod(0o700)
    sender(tmp_path)
    now=T+60*M
    log=[]
    def ambiguous(*args,**kwargs):
        log.append(kwargs["text"])
        raise TimeoutError()
    write_file(tmp_path/"s2-incidents.json",view(now))
    assert tg.notify(tmp_path,now,[],transport=ambiguous)=="FAILED_RETRY"
    for delta in (2*M,8*M,59*M,61*M):
        write_file(tmp_path/"s2-incidents.json",view(now+delta))
        tg.notify(tmp_path,now+delta,[],transport=ambiguous)
    assert len(log)==1
    assert "digest_accepted" not in tg.load(tmp_path/tg.QUEUE)


def test_independent_symbol_not_silenced_by_another_flat():
    from backend.services.action.s2_astar import POOL
    second=next(x for x in POOL if x!=ASSET)
    data=view(T,mode="EXTERNAL_FLAT")
    data["pending_stops"].append(second)
    data["live_positions"]=[second]
    data["watch_facts"][second]=dict(scope="new",stop_at=T)
    first=notice.plan({},data,[],T)
    assert any(second in line and "紧急" in line for line in first)
    assert not any(ASSET in line and "紧急" in line for line in first)


def test_legacy_pending_stop_after_retirement_suppressed_even_on_market_flap():
    state={}
    for minute in range(45):
        at=T+minute*M
        data=view(at, "PROTECTION_UNKNOWN","ENTRY_UNRESOLVED",
                  "PAPER_FAULT" if minute%2 else "STREAM_UNQUALIFIED")
        data.update(external_exit_review=dict(native_terminal="UNKNOWN"),retired_assets=[ASSET],
                    retired_scopes={ASSET:"retired"})
        text=" ".join(notice.plan(state,data,[],at))
        assert "空头没有有效止损" not in text and "止损及持仓状态" not in text
        if minute:
            assert "原仓" not in text
    data["uncertain_entries"]=True
    assert any("订单" in t for t in notice.plan(state,data,[],at))


def test_no_raw_text_in_private_digest():
    doc=view(T)|dict(business={"asof":T,"btc":"fake_identity","principal":None},
                     stream_ready=True,scan="NO_SETUP",strategy_pnl="unsafe")
    body=notice.daily(doc,T)
    assert "fake_identity" not in body and "unsafe" not in body and "待核" in body
    assert notice.digest_date(T+60*M-1) is None
    assert notice.digest_date(T+120*M) is None


def test_one_asset_fresh_success_does_not_reset_another_fund_risk():
    state={}
    assert len(notice.plan(state,view(T,"PREFUND_WALLET_UNQUALIFIED",mode="EXPOSED"),[],T))==2
    closed=view(T+10*M,"PREFUND_WALLET_UNQUALIFIED",mode="EXTERNAL_FLAT")
    messages=notice.plan(state,closed,[],T+10*M)
    assert any("资金" in x for x in messages) and any("外部平仓" in x for x in messages)
    assert "funds" in state["reported"]


def test_unknown_cannot_become_flat_after_an_older_asset_receipt():
    state={}
    open_risk=view(T,mode="EXPOSED")
    notice.plan(state,open_risk,[],T)
    missing=view(T+M)
    missing.update(retired_assets=[ASSET],retired_scopes={ASSET:"other"})
    assert not notice.plan(state,missing,[],T+M)
    assert any(k.startswith(ASSET+"/") for k in state["reported"])


def test_no_accepted_trade_from_a_request_or_counting_any_legacy_exit():
    state={}
    result = view(T)
    result["outbox"]=[dict(stage="OPEN",code="ENTRY_RESULT_"+ASSET,outcome="NATIVE_REJECTION")]
    assert not notice.plan(state,result,[],T)
    result["outbox"]=[dict(stage="RECOVERED",code="SHORT_OPEN_"+ASSET)]
    assert not notice.plan(state,result,[],T)


def test_nine_am_rollover_after_local_midnight():
    # The marked summary is based on a day key; no user clock input.
    assert notice.digest_date(T+60*M)==datetime.fromtimestamp((T+60*M)/1000,notice.LOCAL).date().isoformat()
    assert notice.digest_date(T+24*60*M) is None


def test_external_pair_remains_blocked_and_coverage_loss_is_immediate():
    state = {}
    for ms, mode, expected in [(0,"EXPOSED","没有有效"), (1000,"EXTERNAL_PAIR","外部全量"),
                               (2000,"UNKNOWN","尚未核实"), (3000,"EXPOSED","没有有效")]:
        doc = view(T+ms,mode=mode)
        lines = notice.plan(state,doc,[],T+ms)
        assert len(lines)==1 and expected in lines[0]
        assert not notice.classify(doc | dict(now=T+ms),[])[3]
    stale = view(T,mode="EXTERNAL_PAIR")
    assert "尚未核实" in notice.plan({},stale,[],T+90000)[0]
