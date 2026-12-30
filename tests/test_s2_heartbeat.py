"""No scheduler, socket, private contract or real receiver used."""
import json

from tests.test_s2_entry_recovery import factory, reserve, NOW, OWNER
from backend.services.action.s2_heartbeat import Heartbeat, transition, deliver, MINUTE, BLOCKED
from backend.services.action.s2_observation import HOUR
from scripts.s2_health_watch import probe


def test_durable_alert_while_qualification_blocked(tmp_path, factory):
    row = reserve(factory)
    start = NOW // HOUR * HOUR + HOUR + 185_000
    clock = [start]
    sent = []
    def rejected(*args):
        sent.append(args)
        return True  # no recipient proof
    def worker():
        return Heartbeat(factory, OWNER, lambda:clock[0], root=tmp_path,
                         market=lambda _:None,scan=lambda *_:[],receiver=rejected)
    def cycle():
        beat=worker()
        beat.completed("RECONCILE_BEFORE_NEW_RISK")
        return json.loads((tmp_path/"s2-incidents.json").read_bytes())
    data=cycle()
    assert data["scan"]=="NO_SETUP" and data["delivery_state"]=="UNVERIFIED"
    assert data["incidents"][BLOCKED]["since"]==row["claimed_at"]
    assert "ASTAR" in sent[0][1].upper() and row["client_id"] not in sent[0][1]
    clock[0]+=1000
    cycle()
    assert len(sent)==1
    clock[0]+=15_000
    data=cycle()
    assert sent[0][0]==sent[1][0]
    assert len(data["outbox"])==1
    assert (tmp_path/"s2-health.json").stat().st_mode & 0o777 == 0o600
    assert probe(tmp_path/"s2-health.json",lambda:clock[0], lambda _:None)==["DELIVERY_UNVERIFIED"]
    assert "SCHEDULER_STALE" in probe(tmp_path/"s2-health.json",lambda:clock[0]+30000, lambda _:None)


def test_escalation_recovery_dedup_and_verified_route():
    data=dict(affected="全池",admission="阻断",risk="未知")
    start=NOW
    fault={"PROTECTION_UNKNOWN":start}
    for minutes in [0,1,4,5,6,34,35,36]:
        transition(data, fault,start+minutes*MINUTE)
    for _ in range(2):
        transition(data, {},start+37*MINUTE,clear=fault)
    assert [e["stage"] for e in data["outbox"]]==["OPEN","ESCALATED","SUMMARY","RECOVERED"]
    def primary(*a):raise TimeoutError
    def secondary(k,msg):
        assert "北京时间" in msg
        return {"event_id":k,"accepted":True,"receipt":"offline"}
    for _ in range(4):
        deliver(data,start+38*MINUTE,primary,secondary)
    assert data["last_ack"]["route"]=="backup" and not data["outbox"]
    transition(data, {"PROTECTION_UNKNOWN":start+39*MINUTE},start+39*MINUTE)
    assert data["outbox"][0]["stage"]=="OPEN"


def test_unavailable_not_recovery_or_successful_scan(tmp_path, factory):
    def fault(*_):raise ValueError
    at=NOW//HOUR*HOUR+181000
    monitor=Heartbeat(factory,OWNER,lambda:at,root=tmp_path,market=fault,scan=fault)
    monitor.completed("PAUSED_RECOVERY_ONLY")
    beat=json.loads((tmp_path/"s2-health.json").read_bytes())
    assert beat["last_scan_completed_at"] is None
    assert {"SCAN_MISSING","SCAN_INCOMPLETE","STREAM_UNQUALIFIED"} <= set(beat["active_faults"])
    assert beat["admission"]=="阻断"


def test_healthy_empty_never_alerts(tmp_path,factory):
    at=NOW//HOUR*HOUR+182000
    monitor=Heartbeat(factory,OWNER,lambda:at,root=tmp_path,market=lambda _:None,scan=lambda *_:[])
    monitor.completed("NO_QUALIFIED_ENTRY")
    state=json.loads((tmp_path/"s2-health.json").read_bytes())
    assert state["delivery_state"]=="IDLE" and not state["active_faults"]
    assert state["scan"]=="NO_SETUP"
    assert not probe(tmp_path/"s2-health.json",lambda:at, lambda _:None)
