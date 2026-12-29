"""Only synthetic receipts and ephemeral SQLite. Host cannot sign or form an order."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from backend.services.action import s2_execution, m6_earn
from backend.services.action.s2_closed_review import review
from backend.services.action.s2_health_receipt import isolated_health
from backend.services.action.models import AuditLog
from backend.services.action.spot_sizing import canonical
from tests.test_s2_allocation import case, private_case, dynamic_case  # noqa: F401
from tests.test_s8_s2_astar import factory, native_batch, prefund_receipts, owner_receipts, OWNER, T, NOW  # noqa: F401


@pytest.fixture
def bound(dynamic_case, factory):
    batch, _, _, _, auth, sub, path = dynamic_case
    records = []
    hook = isolated_health(lambda x: records.append(x) or True)
    seen = []
    readers = SimpleNamespace(authority_read=Mock(return_value=auth), signal_read=Mock(return_value=[]))
    run = dict(decision=T, read_once=Mock(return_value=batch), clock=lambda:NOW, health=hook)

    def inspect(**changes):
        with event_listener(factory.kw["bind"],seen):
            return review(factory, OWNER, readers, **(run | changes))
    return inspect, records, readers, path, batch, sub


@contextmanager
def event_listener(engine, seen):
    def check(conn, cursor, sql, *rest):
        seen.append(sql.split()[0])
        assert seen[-1] in {"SELECT","BEGIN"}
    event.listen(engine, "before_cursor_execute", check)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", check)


def test_real_native_and_ledger_contracts_same_cut_off(bound):
    inspect, events, readers, path, batch, _ = bound
    assert inspect() == "READ_ONLY_BOOK"
    readers.signal_read.assert_called_once_with(T,NOW)
    assert events==[]
    original=path.read_bytes()
    path.chmod(0o644)
    assert inspect()=="INPUT_UNKNOWN"
    assert path.read_bytes()==original
    assert events[0]["code"]=="QUALIFIED_INPUT_UNAVAILABLE"
    path.chmod(0o600)
    batch["receipts"]["spot"]["sha256"]="0"*64
    assert inspect()=="INPUT_UNKNOWN"
    readers.signal_read.assert_called_once()


@pytest.mark.parametrize("why", ["missing", "late", "old", "case", "read_fail","signal"])
def test_partial_is_never_liquidity(bound, why):
    inspect, events, readers, _, _, _ = bound
    change={}
    if why=="missing":change.update(read_once=None)
    if why=="late":change.update(clock=lambda:T+240000)
    if why=="old":change.update(clock=lambda:NOW+2001)
    if why=="case":readers.authority_read.return_value=None
    if why=="read_fail":change.update(read_once=Mock(side_effect=OSError("sensitive")))
    if why=="signal":readers.signal_read.side_effect=ValueError("S2_STREAM")
    assert inspect(**change) in {"INPUT_UNKNOWN","NATIVE_UNBOUND","HOUR_EXPIRED"}
    assert len(events)==1 and "sensitive" not in str(events)
    if why!="signal":
        readers.signal_read.assert_not_called()


@pytest.mark.parametrize("state", ["ACCEPTED","CLAIMED","PENDING"])
def test_protection_before_mandate_and_reconciliation_before_new_facts(factory,bound,state):
    inspect, events, readers, _, _, sub = bound
    if state=="PENDING":
        payload=dict(sub,state="ACCEPTED")
        kind=m6_earn.EVENT
    else:
        payload=dict(owner=OWNER,key="unresolved",action="ENTRY",state=state)
        kind=s2_execution.EVENT
    with factory() as db:
        db.add(AuditLog(event_type=kind,payload=canonical(payload)))
        db.commit()
    get=Mock(side_effect=AssertionError("pending before fresh reads"))
    result=inspect(read_once=get)
    assert result==dict(ACCEPTED="RECONCILE_BEFORE_NEW_RISK",CLAIMED="QUERY_ONLY_ALERT",PENDING="M6_PRIORITY")[state]
    assert len(events)==1
    with factory() as db:
        assert db.query(AuditLog).count()==3
    get.assert_not_called()
    readers.authority_read.assert_not_called()
    readers.signal_read.assert_not_called()


def exposure():
    from tests.test_s8_s2_astar import intent
    from backend.services.action.spot_sizing import fingerprint
    x = intent()
    k = fingerprint([OWNER, x["method"], x["sample_id"], "ENTRY", 0])
    line = dict(owner=OWNER, key=k, client_id="s2-"+k[:29], native_ref="12",
                action="ENTRY", state="ACCEPTED", intent=x)
    order = dict(owner=OWNER, sample_id=x["sample_id"], client_id=line["client_id"], native_ref="12",
                 asset=x["asset"], side="SELL", position_side="SHORT", action="ENTRY",
                 fills_complete=True, unknown=False, state="FILLED", limit_price=x["entry"], quantity=x["qty"], filled=x["qty"], first_fill=NOW)
    snap = dict(owner=OWNER, entry_key=k, method=x["method"], journal_digest=fingerprint([line]),
                complete=True, exclusive=True, history_complete=True, inflight=False, observed_at=NOW,
                orders=[order], reduced="0", quantity=x["qty"], trigger=None, protect_state="FAILED")
    return line, snap


@pytest.mark.parametrize("fault", ["none","late","foreign","long","child","inflated","unresolved","ref","digest","empty","price"])
def test_recovery_in_off_never_reissues_or_writes(factory,bound,fault):
    from backend.services.action.spot_sizing import fingerprint
    inspect, events, readers, *_ = bound
    leg, snapshot = exposure()
    rows = [leg]
    order = snapshot["orders"][0]
    if fault=="late":snapshot["observed_at"]-=2001
    if fault=="foreign":order["owner"]=[1,"unknown"]
    if fault=="long":order["position_side"]="LONG"
    if fault=="child":snapshot["reduced"]="0.1"
    if fault=="inflated":snapshot["quantity"]="100"
    if fault=="unresolved":rows.append(leg | dict(action="STOP",key="other",state="CLAIMED"))
    if fault=="price":order["limit_price"]="0"
    if fault=="ref":order["native_ref"]="22"
    if fault=="digest":snapshot["journal_digest"]=fingerprint([])
    if fault=="empty":snapshot["orders"]=[]
    with factory() as db:
        for r in rows:
            db.add(AuditLog(event_type=s2_execution.EVENT,payload=canonical(r)))
        db.commit()
    pos=Mock(return_value=snapshot)
    for n in range(2):
        assert inspect(position_read=pos)==("EMERGENCY_CLOSE_ALERT" if fault=="none"
                                           else "S2_PROTECTION_RECONCILIATION_BLOCKED")
    assert len(events)==1
    assert events[0]["code"]==("PROTECTION_FAILURE" if fault=="none" else "PROTECTION_RECONCILIATION_BLOCKED")
    assert pos.call_count==(0 if fault=="unresolved" else 2)
    readers.authority_read.assert_not_called()
    with factory() as db:
        assert db.query(AuditLog).count()==2+len(rows)


def test_host_checks_claims_with_case_absent_and_entries_off(bound, factory, monkeypatch, caplog):
    import logging
    from backend.services.action import s2_host, s2_observation as obs, s2_runtime

    leg, picture = exposure()
    with factory() as db:
        db.add(AuditLog(event_type=s2_execution.EVENT, payload=canonical(leg)))
        db.commit()
    readers = SimpleNamespace(s2_position_snapshot_read=Mock(return_value=picture))
    app = SimpleNamespace(state=readers)
    monkeypatch.setattr(obs, "milliseconds", lambda: NOW)
    monkeypatch.setattr(obs, "inspect_hour", lambda: "NO_SETUP")
    monkeypatch.setattr(obs, "read_current_hour", lambda *_: [])
    monkeypatch.setenv("BINANCE_UID", OWNER[1])
    monkeypatch.setattr(s2_runtime, "read_authority", lambda *_: None)
    monkeypatch.setattr(s2_host, "assemble_runtime", Mock(side_effect=AssertionError("writer")))
    hourly = s2_host.bind_observation(app, OWNER[0], factory=factory)
    with caplog.at_level(logging.INFO):
        assert hourly() == "CASE_UNQUALIFIED"
    readers.s2_position_snapshot_read.assert_called_once_with(OWNER, leg["key"])
    assert "PROTECTION_FAILURE" in caplog.text
    assert "execution=OFF" in caplog.text
    assert leg["client_id"] not in caplog.text
    assert not hasattr(readers, "s2_private_runtime")
    with factory() as db:
        assert db.query(AuditLog).count() == 3
