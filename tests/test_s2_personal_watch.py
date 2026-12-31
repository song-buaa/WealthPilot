"""Offline tests on the production queue, private probe, one owner and fake HTTPS responses."""
import json
import os
import pytest
from tests.test_s2_entry_recovery import NOW, factory, OWNER, reserve
from backend.services.action import s2_telegram as tg
from backend.services.action.s2_heartbeat import Heartbeat, MINUTE, write_file
from backend.services.action.s2_astar import POOL


def owner():
    return dict(private=46, bot=900001, token="900001:"+("x"*36),verified_at=NOW,receipt=3,binding="PO_PRIVATE_ECHO_V1")


def venue(*args,**kw):
    assert args[1]=="sendMessage" and kw["chat_id"]==46
    return dict(chat=dict(type="private",id=46),message_id=8,text=kw["text"],**{"from":dict(id=900001,is_bot=True)})


def sender(path):
    write_file(path/tg.ROUTE,owner())


def test_fold_backlog_after_reboot_and_separate_delivery(tmp_path,factory):
    reserve(factory)
    at=[NOW+3*60*MINUTE+190000]
    def tick():
        Heartbeat(factory,OWNER,lambda:at[0],root=tmp_path,market=lambda t:None,
                  scan=lambda *_:[]).completed("RECONCILE_BEFORE_NEW_RISK")
    tmp_path.chmod(0o700)
    for i in range(3):
        tick()
        at[0]+=6*MINUTE
    previous=tg.load(tmp_path/"s2-incidents.json")
    assert len(previous["outbox"])>=2
    assert tg.notify(tmp_path,at[0],[],transport=venue)=="OWNER_UNBOUND"
    sender(tmp_path)
    sent=[]
    def route(*a,**kw):
        sent.append(kw["text"])
        return venue(*a,**kw)
    assert tg.notify(tmp_path,at[0],[],transport=route)=="API_ACCEPTED_OWNER_UNCONFIRMED"
    assert len(sent)==1 and "北京时间" in sent[0] and "策略" in sent[0]
    assert "订单" in sent[0] and previous["outbox"][0]["event_id"][:8] not in sent[0]
    assert tg.notify(tmp_path,at[0],[],transport=route)=="NO_CHANGE"
    assert len(sent)==1
    at[0]+=1
    tick()
    assert tg.load(tmp_path/"s2-incidents.json")["outbox"]==[]
    assert tg.load(tmp_path/"s2-health.json")["last_ack"]["route"]=="telegram_api"
    assert all((f.stat().st_mode & 0o777)==0o600 for f in tmp_path.glob("*.json"))


def test_independent_failure_and_restart_without_app(tmp_path):
    tmp_path.chmod(0o700)
    sender(tmp_path)
    sent=[]
    def broken(*args,**kwargs):
        sent.append(kwargs["text"])
        raise TimeoutError("sensitive")
    assert tg.notify(tmp_path,NOW,["SCHEDULER_STALE"],transport=broken)=="FAILED_RETRY"
    assert tg.notify(tmp_path,NOW+1000,["SCHEDULER_STALE"],transport=broken)=="RETRY_WAIT"
    assert len(sent)==1 and "sensitive" not in (tmp_path/tg.QUEUE).read_text()
    def accept(*a,**kw):
        sent.append(kw["text"])
        return venue(*a,**kw)
    assert tg.notify(tmp_path,NOW+61000,["SCHEDULER_STALE"],transport=accept).startswith("API_ACCEPTED")
    assert "定时检查" in sent[-1] and "尚未核实" in sent[-1]
    assert tg.notify(tmp_path,NOW+361000,["SCHEDULER_STALE"],transport=accept).startswith("API_ACCEPTED")
    assert "再次提醒" in sent[-1]
    assert tg.notify(tmp_path,NOW+362000,["SCHEDULER_STALE"],transport=accept)=="NO_CHANGE"


def test_normal_quiet_and_position_receipts(tmp_path,factory):
    tmp_path.chmod(0o700)
    t=NOW//3600000*3600000+201000
    sender(tmp_path)
    heartbeat=Heartbeat(factory,OWNER,lambda:t,root=tmp_path,market=lambda _:True,scan=lambda *_:[])
    heartbeat.completed("NO_QUALIFIED_ENTRY")
    assert tg.notify(tmp_path,t,[],transport=venue)=="NO_CHANGE"
    asset=sorted(POOL)[0]
    heartbeat.confirmed_position(asset)
    heartbeat.completed("PROTECTED")
    journal=tg.load(tmp_path/"s2-incidents.json")
    assert journal["outbox"][0]["code"]=="SHORT_OPEN_"+asset
    assert tg.notify(tmp_path,t,[],transport=venue).startswith("API_ACCEPTED")
    heartbeat.completed("PROTECTED")
    assert tg.notify(tmp_path,t,[],transport=venue)=="NO_CHANGE"
    assert "已核对并平仓" in tg.summarize({"SHORT_OPEN_"+asset:[dict(journal["outbox"][0],stage="RECOVERED",view=tg.context({}))]},t,False)


@pytest.mark.parametrize("bad",["group","channel","wrong","forward","other","old","nonowner"])
def test_no_discovery_or_command(bad):
    message=dict(text="/start proof",chat=dict(type="private",id=46),date=87,
                 **{"from":dict(id=46,is_bot=False)})
    assert tg.private_challenge([dict(message=message)],"proof",87)==46
    if bad in ("group","channel"): message["chat"]["type"]=bad
    if bad=="wrong": message["text"]="/start someone"
    if bad=="forward":message["forward_origin"]={}
    if bad=="other":message["text"]="/buy"
    if bad=="old":message["date"]=81
    if bad=="nonowner":message["from"]["id"]=44
    with pytest.raises(ValueError):
        tg.private_challenge([dict(message=message)],"proof",87)


@pytest.mark.parametrize("violation",["mode","bad_response","wrong_user","wrong_kind","id","none"])
def test_no_receipt_or_public_output(tmp_path,violation):
    tmp_path.chmod(0o700)
    sender(tmp_path)
    if violation=="mode": os.chmod(tmp_path/tg.ROUTE,0o644)
    log=[]
    def wrong(*a, **kw):
        log.append(kw)
        answer=venue(*a,**kw)
        if violation=="bad_response":return {"ok":True}
        if violation=="wrong_user":answer["chat"]["id"]=78
        if violation=="wrong_kind":answer["chat"]["type"]="group"
        if violation=="id":answer["message_id"]=0
        if violation=="none":return None
        return answer
    result=tg.notify(tmp_path,NOW,["HEARTBEAT_UNAVAILABLE"],transport=wrong)
    assert result in {"OWNER_UNBOUND","FAILED_RETRY"}
    if violation=="mode":assert not log
    assert not (tmp_path/tg.ACK).exists()



def test_unseen_update_never_authorizes_second_user():
    def msg(user):
        return dict(message=dict(text="/start pin",chat=dict(type="private",id=user),
                                  date=42,**{"from":dict(id=user,is_bot=False)}))
    with pytest.raises(ValueError):
        tg.private_challenge([msg(33),msg(44)],"pin",42)


def test_untrusted_telegram_route_or_file(tmp_path):
    tmp_path.chmod(0o700)
    other=tmp_path/"other"
    write_file(other,owner())
    (tmp_path/tg.ROUTE).symlink_to(other)
    sent=[]
    assert tg.notify(tmp_path,NOW,["CONTRACT_UNAVAILABLE"],transport=lambda *a,**k:sent.append(k))=="OWNER_UNBOUND"
    assert not sent
    with pytest.raises(ValueError):
        tg.api("bad","setWebhook")
    with pytest.raises(ValueError):
        tg.verified(owner()|dict(binding="group"))


def test_paper_alert_not_a_stream_or_trading_decision(tmp_path,monkeypatch):
    monkeypatch.setattr(tg,"load", lambda *_:dict(observed="2026-12-29T00:00:00+00:00",hard_fault=True,
                                                storage_ok=True,rewarm=["X"]))
    assert tg.paper_unhealthy(NOW)
    assert "模拟" in tg.TITLES["PAPER_FAULT"]
    assert "SHORT_OPEN_" not in tg.TITLES

@pytest.mark.parametrize("url",["http://another:80","https://127.0.0.1:80","http://localhost",
                                "http://user:secret@localhost:80","http://127.0.0.1:80/foo"])
def test_only_existing_local_public_route(monkeypatch,url):
    import urllib.request
    monkeypatch.setattr(urllib.request,"getproxies",lambda:{"https":url})
    with pytest.raises(ValueError):
        tg.tunnel()


def test_fixed_host_under_connect_and_tls(monkeypatch):
    import urllib.request,ssl
    monkeypatch.setattr(urllib.request,"getproxies",lambda:{"https":"http://127.0.0.1:4444"})
    conn=tg.tunnel()
    assert conn._tunnel_host=="api.telegram.org" and conn._tunnel_port==443
    assert conn._context.check_hostname and conn._context.verify_mode==ssl.CERT_REQUIRED
    conn.close()


def test_no_group_or_ordinary_signal_output(monkeypatch,tmp_path):
    tmp_path.chmod(0o700)
    write_file(tmp_path/"s2-incidents.json",dict(schema_version=1,incidents={},outbox=[]))
    sender(tmp_path)
    callback=[]
    assert tg.notify(tmp_path,NOW,[],transport=lambda *q,**kw:callback.append(q))=="NO_CHANGE"
    assert not callback


def test_r07_routine_veto_quiet_and_locally_consumed(tmp_path, factory):
    from backend.services.action.s2_execution import claim
    from backend.services.action.s2_entry_recovery import finish
    from tests.test_s2_entry_recovery import plan
    tmp_path.chmod(0o700)
    sender(tmp_path)
    sent = []

    def route(*args, **kwargs):
        sent.append(kwargs["text"])
        return venue(*args, **kwargs)

    def tick(at, result):
        heartbeat = Heartbeat(factory, OWNER, lambda:at, root=tmp_path,
                              market=lambda _:True, scan=lambda *_:[1])
        heartbeat.completed(result)
        return tg.notify(tmp_path, at, [], transport=route)

    assert tick(NOW+10000, "S2_SOURCE_OR_LEDGER_UNAVAILABLE") == "NO_CHANGE"
    assert not sent
    row = claim(factory, OWNER, plan(), "ENTRY", now=NOW+23000, recheck=lambda:True, _fenced=True)
    finish(factory, OWNER, row, "EXPIRED_UNSENT", {"cause":"LOCAL_VETO","at":NOW+23700})
    assert tick(NOW+24000, "QUERY_ONLY_ALERT") == "NO_CHANGE"
    assert tick(NOW+38000, "NO_QUALIFIED_ENTRY")=="NO_CHANGE"
    tick(NOW+61000, "OUTSIDE_ENTRY_WINDOW")
    assert not sent
    assert not any("accepted" in r for r in tg.load(tmp_path/tg.ACK,{}).values())
    assert not tg.load(tmp_path/"s2-incidents.json")["outbox"]


def test_unconfirmed_and_missing_protection_cannot_wait(tmp_path, factory):
    tmp_path.chmod(0o700)
    sender(tmp_path)
    reserve(factory)
    sent = []
    def route(*a, **kw):
        sent.append(kw["text"])
        return venue(*a, **kw)
    at = NOW+2000
    heartbeat = Heartbeat(factory, OWNER, lambda:at, root=tmp_path, market=lambda _:True, scan=lambda *_:[1])
    heartbeat.completed("QUERY_ONLY_ALERT")
    assert tg.notify(tmp_path, at, [], transport=route).startswith("API_ACCEPTED")
    assert "请立即" in sent[0] and "尚未核实" in sent[0] and "无需操作" not in sent[0]
    assert "未下单" not in sent[0]
    assert tg.notify(tmp_path, at+1000, ["PROTECTION_UNKNOWN"], transport=route).startswith("API_ACCEPTED")
    assert "止损" in sent[-1] and "请立即" in sent[-1]


@pytest.mark.parametrize("result,words", [("ZERO_FILL","成交量为零"), ("NATIVE_REJECTION","拒绝")])
def test_sent_does_not_mean_filled(result, words):
    asset = sorted(POOL)[0]
    event = dict(stage="OPEN", at=NOW, outcome=result, view=tg.context({}))
    msg = tg.summarize({"ENTRY_RESULT_"+asset:[event]}, NOW, False)
    assert words in msg and "未下单" not in msg and "已向币安" in msg


def test_old_unknown_and_untrusted_text_are_never_promoted():
    event = dict(stage="RECOVERED", at=NOW, view=tg.context({"affected":"private-account-id"}))
    msg = tg.summarize({"ENTRY_UNRESOLVED":[event]}, NOW, False)
    assert "未下单" not in msg and "private-account-id" not in msg and "币安账户" in msg


def test_no_false_reassurance_or_stale_summary_on_recovery():
    asset = sorted(POOL)[0]
    view = tg.context({"incidents":{"PROTECTION_UNKNOWN":{}}})
    veto = dict(stage="OPEN", at=NOW, outcome="LOCAL_VETO", view=view)
    text = tg.summarize({"ENTRY_RESULT_"+asset:[veto]}, NOW, False)
    assert "立即" in text and "止损" in text and "无需操作" not in text
    assert "尚未核实" in text and "没有发给币安" in text
    stale = tg.summarize({"ENTRY_RESULT_"+asset:[veto | {"view":tg.context({})}]}, NOW, True)
    assert "立即" in stale and "无需操作" not in stale


def test_old_pending_obeys_complete_fifteen_minutes_and_one_clear(tmp_path):
    tmp_path.chmod(0o700)
    sender(tmp_path)
    data = dict(schema_version=1)
    path = tmp_path/"s2-incidents.json"
    tg.transition(data, {"ENTRY_GATE_BLOCKED":NOW}, NOW)
    write_file(path, data)
    assert tg.notify(tmp_path,NOW,[],transport=venue)=="NO_CHANGE"
    assert tg.notify(tmp_path,NOW+15*MINUTE,[],transport=venue)=="NO_CHANGE"
    assert tg.notify(tmp_path,NOW+16*MINUTE,[],transport=venue).startswith("API_ACCEPTED")
    assert tg.notify(tmp_path,NOW+18*MINUTE,[],transport=venue)=="NO_CHANGE"
    tg.transition(data, {}, NOW+19*MINUTE, clear={"ENTRY_GATE_BLOCKED"})
    write_file(path,data)
    assert tg.notify(tmp_path,NOW+19*MINUTE,[],transport=venue)=="NO_CHANGE"
    assert tg.notify(tmp_path,NOW+20*MINUTE,[],transport=venue).startswith("API_ACCEPTED")
    assert tg.notify(tmp_path,NOW+22*MINUTE,[],transport=venue)=="NO_CHANGE"
