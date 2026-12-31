"""Pinned case, fake venue GETs, real isolated SQL lifecycle, no credentials or broker."""
import json
from types import SimpleNamespace

import pytest
from tests.test_s2_entry_recovery import Tape, reserve, latest, factory, OWNER, NOW, HISTORY, TRADES, ALGOS, REGULAR, CONDITIONAL, ACCOUNT
from backend.services.action import s2_incident as case
from backend.services.action import s2_observation as obs
from backend.services.action.s2_entry_recovery import record, negative_cut, NativeReadError
from backend.services.action.s2_execution import claim, FINAL
from backend.services.action.spot_sizing import fingerprint
from scripts.s2_market_guard import Continuity, FEED


@pytest.fixture
def pinned(factory, monkeypatch):
    row = reserve(factory)
    tape = Tape()
    tape.now = NOW + 10*3600000
    monkeypatch.setattr(case,"START",NOW)
    monkeypatch.setattr(case,"TARGET",fingerprint(fingerprint(row)))
    monkeypatch.setattr(case,"ASSET",row["intent"]["asset"])
    checks=[]
    for i in range(23):
        cut=negative_cut(tape.client, OWNER,row)
        record(factory,row,tape.now,"DISPATCH_UNKNOWN",cut)
        tape.now+=300000
    with factory() as db:
        checks=[json.loads(l.payload) for l in db.query(case.AuditLog).filter_by(event_type=case.CHECK).order_by(case.AuditLog.id)]
    monkeypatch.setattr(case,"REVIEWED",fingerprint(checks))
    return row,tape


def test_no_post_no_resend_after_local_release(pinned,factory):
    row,tape=pinned
    case.retire(tape.client,factory,OWNER,row,lambda:True)
    result=latest(factory)
    assert result["state"]==case.RESULT and case.RESULT in FINAL
    assert result["disposition"]["dispatch_outcome"]=="UNKNOWN"
    assert claim(factory,OWNER,row["intent"],"ENTRY",now=NOW,recheck=lambda:True) is None
    case.monitor(tape.client,factory,OWNER,result)
    assert latest(factory)==result
    tape.response=200,dict(orderId=99)
    with pytest.raises(ValueError):
        case.monitor(tape.client,factory,OWNER,result)
    assert latest(factory)["state"] not in FINAL
    assert set(k for k,_ in tape.calls)=={"GET"}


@pytest.mark.parametrize("bad",["other","revoked","expired","throttle","race","late","concurrent","postfault",
                                 HISTORY,TRADES,ALGOS,REGULAR,CONDITIONAL,ACCOUNT])
def test_ambiguous_still_reserved(factory,pinned,bad,monkeypatch):
    row,tape=pinned
    if bad=="other":monkeypatch.setattr(case,"TARGET","0"*64)
    if bad=="revoked":monkeypatch.setattr(case,"REVIEWED","0"*64)
    if bad=="expired":tape.now=NOW+48*3600000
    if bad=="throttle":tape.response=429,{}
    if bad=="late":tape.response=200,dict(orderId=2)
    if bad=="postfault":record(factory,row,tape.now,"THROTTLED")
    if bad==ACCOUNT:tape.snapshots[ACCOUNT]["positions"]=[dict(positionAmt="1")]
    elif bad in tape.snapshots:tape.snapshots[bad]=[{}]
    checks=[]
    def authorized():
        checks.append(1)
        if bad=="concurrent" and len(checks)==1:
            record(factory,row,tape.now,"TIMEOUT")
        return not (bad=="race" and len(checks)>1)
    with pytest.raises((NativeReadError,ValueError)):
        case.retire(tape.client,factory,OWNER,row,authorized)
    assert latest(factory)==row


def test_throttle_requires_renewed_independent_coverage(factory,pinned):
    row,tape=pinned
    record(factory,row,tape.now,"THROTTLED")
    for _ in range(2):
        with factory() as db:assert not case.due(db,row,tape.now+300000)
        tape.now+=300000
        record(factory,row,tape.now,"DISPATCH_UNKNOWN",negative_cut(tape.client,OWNER,row))
    tape.now+=300000
    with factory() as db:assert case.due(db,row,tape.now)
    case.retire(tape.client,factory,OWNER,row,lambda:True)
    assert latest(factory)["state"]==case.RESULT


def test_historical_gap_does_not_supply_or_deny_live_evidence(tmp_path,monkeypatch):
    monkeypatch.setattr(obs,"SOURCE",tmp_path)
    monkeypatch.setattr(obs,"FOLDER",tmp_path)
    tmp_path.chmod(0o700)
    (tmp_path/"state").mkdir()
    (tmp_path/"state/live-health.json").write_text('{"hard_fault":true}')
    channel=tmp_path/"live-market.json"
    feed=SimpleNamespace(normalize_depth=lambda b:(b["asset"],b),normalize_trade=lambda b:(b["asset"],b["seq"],b),
                         normalize_mark=lambda b:(b["asset"],b))
    guard=Continuity(obs.SCOPE,feed)
    def tick(t,n):
        for asset in obs.SCOPE:
            for kind in ("aggTrade","markPriceUpdate","depthUpdate"):
                guard.accept("public" if kind=="depthUpdate" else "market",
                             dict(asset=asset,e=kind,E=t,at=t,time=t,version=n,previous=n-1,seq=n,
                                  bids=[1],asks=[2],first=n,last=n), t,t)
        receipt=guard.report(t)
        assert receipt["feed"]==FEED
        channel.write_text(json.dumps(receipt))
        channel.chmod(0o600)
        return receipt
    tick(NOW,1)
    with pytest.raises(ValueError):obs.check_stream(NOW)
    for n in range(2,13):
        tick(NOW+(n-1)*5000,n)
    warm=tick(NOW+60000,13)
    # The atomic publisher can win the clock/read race. Never extrapolate
    # a future quote or relax either boundary of the qualification window.
    at = NOW+60000
    with pytest.raises(ValueError):
        obs.check_stream(at-1)
    obs.check_stream(at-1, read_clock=lambda:at)
    for bound in (at-2,at-1,at+5001):
        with pytest.raises(ValueError):
            obs.check_stream(at-1, read_clock=lambda:bound)
    obs.check_stream(NOW+60001)
    with pytest.raises(ValueError):obs.check_stream(NOW+66000)
    with pytest.raises(ValueError):tick(NOW+61000,15)
    for change in ({"trade":20},{"hard_fault":True},{"feed":"tamper"},{"rewarm":["BTC"]},{"assets":[]}):
        channel.write_text(json.dumps(warm|change))
        with pytest.raises(ValueError):obs.check_stream(NOW+60000)

def test_real_host_recovery_sequence(factory,pinned,monkeypatch):
    from backend.services.action import s2_host as host, s2_astar as method
    from backend.services.action.s2_entry_recovery import history
    row, tape = pinned
    assert tape.now < row['intent']['expiry']
    allow = dict(method=method.METHOD, portfolio_id=OWNER[0], account=OWNER[1], enabled=True,
                 approved_at=NOW-1,expires_at=tape.now+3600000,policy_ref="c"*64,
                 funding_mode=method.MANUAL_PREFUND,authorization_ref=row["intent"]["authority"])
    yes=lambda *_:True
    seen=[]
    env=host.assemble_runtime(factory, OWNER,tape.client,clock=lambda:tape.now,connection_ready=yes,
        entries_enabled=lambda *_:False,authority_read=lambda *_:allow,native_read=yes,
        allocation_read=yes,signal_read=yes,position_read=yes,qualify=yes,health=yes)
    tape.response=429,{}
    tape.client.transport=lambda *_:(418,{"Retry-After":"1200"},"unparseable")
    env.tick(status=seen.append)
    with factory()as db:
        assert history(db,row["key"])["next_at"]>=tape.now+1200000, (seen,history(db,row["key"])["reason"])
    tape.client.transport=tape
    tape.response=400,dict(code=-2013)
    tape.now+=1202000
    for _ in range(2):
        env.tick(status=seen.append)
        assert latest(factory)==row
        tape.now+=301000
    env.tick(status=seen.append)
    assert latest(factory)["state"] == case.RESULT
    env.tick(status=seen.append)
    assert latest(factory)["state"] == case.RESULT
    assert all(m=="GET" for m,_ in tape.calls)


def test_one_asset_depth_silent_while_mark_fresh():
    stream=Continuity({"X"},None)
    stream.marks["X"]=NOW
    stream.books["X"]=10
    stream.depth_times["X"]=NOW-61000
    stream.trades["X"]=1,99
    with pytest.raises(ValueError):stream.report(NOW)


@pytest.mark.parametrize("call",[1,2,3])
def test_throttle_at_any_original_lookup_is_persistent(factory, pinned,call):
    from backend.services.action.s2_entry_recovery import history
    from backend.services.action.brokers.binance_s2_execution import ORDER
    row,tape = pinned
    visits=[]
    def transport(cfg,method,path,*args):
        if path == ORDER:
            visits.append(path)
            if len(visits)==call:
                return 429,{"Retry-After":"2200"},""
        return tape(cfg,method,path,*args)
    tape.client.transport=transport
    with pytest.raises(NativeReadError):
        tape.query(factory,row)
    with factory() as db:
        last=history(db,row["key"])
    assert last["reason"]=="THROTTLED" and last["next_at"]>=tape.now+2200000
    tape.now+=301000
    with pytest.raises(NativeReadError):
        tape.query(factory,row)
    assert len(visits)==call and latest(factory)==row
