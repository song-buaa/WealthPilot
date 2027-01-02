"""Two acknowledged local rows, native GETs only, isolated SQLite."""
import json
from unittest.mock import Mock

import pytest

from tests.test_s2_entry_recovery import (
    NOW, OWNER, ORDER, HISTORY, TRADES, ALGOS, REGULAR, CONDITIONAL, ACCOUNT, MODE,
    TIME, Tape, factory, plan,
)
from backend.services.action.s2_cancel_receipt import pair, reconcile, verify_closed
from backend.services.action.s2_entry_recovery import dispatch
from backend.services.action.s2_execution import claim, ledger, observe_result
from backend.services.action.s2_private_evidence import ManualEvidence
from backend.services.action.s2_scheduler import run_cycle


def read(factory):
    with factory() as db:
        return ledger(db, OWNER)


@pytest.fixture
def acknowledged(factory):
    return build(factory, plan())


def build(factory, request):
    root = claim(factory, OWNER, request, "ENTRY", now=NOW, recheck=lambda:True, _fenced=True)
    assert dispatch(factory, OWNER, root, lambda: NOW+10, lambda: True, [])

    def accept(row):
        return observe_result(factory, OWNER, row["key"], client_id=row["client_id"], state="ACCEPTED",
                              native_ref="721", proof=dict(native_ref="721",client_id=row["client_id"]))
    entry = accept(read(factory)[root["key"]])
    cancel = claim(factory, OWNER, entry["intent"] | dict(sequence=1, cancel_of=entry),
                   "CANCEL_ENTRY", now=NOW+14000, recheck=lambda:True)
    cancel = accept(cancel)
    tape = Tape()
    leg = entry["intent"]
    order = dict(orderId=721, clientOrderId=entry["client_id"], type="LIMIT", symbol=leg["asset"]+"USDT",
                 positionSide="SHORT", side="SELL", timeInForce="GTC", origQty=leg["qty"], price=leg["entry"],
                 executedQty="0", avgPrice="0", cumQuote="0", status="CANCELED", time=NOW+381, updateTime=NOW+14441)
    tape.response = 200, order
    tape.snapshots[HISTORY] = [order | dict(avgPrice="0.0000", executedQty="0.00",cumQuote="0.000")]
    return tape, (entry, cancel)


def cycle(factory, tape):
    def forbidden(*args, **kwargs):
        pytest.fail("no write, previous authorization, or signal reader in a query-only cycle")
    return run_cycle(factory, OWNER, tape.client, clock=lambda:tape.now, enabled=False,
                     input_at=forbidden, restore=forbidden, qualify=forbidden, status=lambda code:code)


def test_restart_v12_pair_only_then_fresh_startup(factory, acknowledged, monkeypatch):
    tape, legs = acknowledged
    readers = Mock()
    readers.authority_read.return_value = None
    service = ManualEvidence(factory, OWNER, clock=tape.client.clock, readers=readers, snapshot=None, positions=None)
    assert service.has_own_risk(tape.now)
    with pytest.raises(ValueError):
        service.original_entry(OWNER, legs[0], tape.now)
    readers.authority_read.reset_mock()
    assert service.recovery_only
    assert cycle(factory,tape) == "ZERO_FILL"
    assert all(method=="GET" for method,_ in tape.calls)
    readers.authority_read.assert_not_called()
    rows = list(read(factory).values())
    assert all(r["state"]=="ZERO_FILL" for r in rows) and len(rows)==2
    assert rows[0]["disposition"] == rows[1]["disposition"]
    with factory() as db:
        verify_closed(db,OWNER,rows)
        with pytest.raises(ValueError):
            verify_closed(db,OWNER,[rows[0],rows[1]|{"proof":"0"*64}])
    assert not pair(rows,OWNER)
    with pytest.raises(ValueError):
        reconcile(tape.client, factory, OWNER, legs)
    assert claim(factory,OWNER,legs[0]["intent"],"ENTRY",now=NOW,recheck=lambda:True) is None
    monkeypatch.setattr(service, "connected", lambda *_:True)
    monkeypatch.setattr(service, "check_startup", Mock())
    with pytest.raises(ValueError):
        service.resume_flat(OWNER,tape.now)
    service.check_startup.assert_not_called()
    assert service.recovery_only
    monkeypatch.setattr(service, "approved", lambda *_:True)
    assert service.resume_flat(OWNER,tape.now)
    service.check_startup.assert_called_once()
    assert not service.recovery_only


@pytest.mark.parametrize("fault", [
    "foreign", "ref", "native_history", "partial", "fees", "trade", "saturated", "open", "conditional",
    "hedge", "margin", "exposure", "late", "clock", "cancel_at", "client", "native_qty", "cancel_owner",
    "cancel_seq", "trade_appears", "status", "no_order", "replay", "native_zero_id",
])
def test_any_unsettled_cut_preserves_both(factory, acknowledged, fault):
    tape, legs = acknowledged
    root, cancel = legs
    order, = tape.snapshots[HISTORY]
    single=tape.response[1]
    if fault=="foreign": tape.client.config.account_id="other"
    if fault=="ref": order["orderId"]=860
    if fault=="native_history": tape.snapshots[HISTORY]=[]
    if fault=="partial": single["executedQty"]="0.01"
    if fault=="fees": order["cumQuote"]="0.1"
    if fault=="trade": tape.snapshots[TRADES]=[dict(orderId=721)]
    if fault=="saturated": tape.snapshots[HISTORY]=[order]*1000
    if fault=="open": tape.snapshots[REGULAR]=[{}]
    if fault=="conditional": tape.snapshots[CONDITIONAL]=[{}]
    if fault=="hedge": tape.snapshots[MODE]["dualSidePosition"]=False
    if fault=="margin": tape.snapshots[ACCOUNT]["totalInitialMargin"]="0.1"
    if fault=="exposure": tape.snapshots[ACCOUNT]["positions"]=[dict(positionAmt="-1")]
    if fault=="late": tape.now+=48*3600000
    if fault=="clock": tape.client.clock=lambda:NOW-20000
    if fault=="cancel_at": order["updateTime"]=single["updateTime"]=NOW+1
    if fault=="client": single["clientOrderId"]=cancel["client_id"]
    if fault=="native_qty": order["origQty"]="44"
    if fault=="cancel_owner": legs=(root,cancel|dict(owner=[9,OWNER[1]]))
    if fault=="cancel_seq": legs=(root,cancel|dict(intent=cancel["intent"]|dict(sequence=2)))
    if fault=="trade_appears": order["executedQty"]="1"
    if fault=="status": order["status"]=single["status"]="EXPIRED"
    if fault=="no_order": tape.response=400,dict(code=-2013)
    if fault=="replay": legs=(root|dict(native_ref="12"),cancel)
    if fault=="native_zero_id": single["orderId"]=0
    with pytest.raises((ValueError, ConnectionError, KeyError)):
        reconcile(tape.client, factory, OWNER, legs)
    assert tuple(read(factory).values()) == acknowledged[1]
    assert all(method=="GET" for method,_ in tape.calls)


def test_commit_rollback_and_no_foreign_revision(factory, acknowledged, monkeypatch):
    from sqlalchemy import event
    from backend.services.action.s2_execution import EVENT
    from backend.services.action.models import AuditLog
    tape, legs = acknowledged
    original = tuple(read(factory).values())
    seen = []

    def abort(session, context, instances):
        seen.extend(json.loads(r.payload)["state"] for r in session.new
                    if isinstance(r,AuditLog) and r.event_type==EVENT)
        if seen:
            raise ValueError("synthetic database failure")

    event.listen(factory, "before_flush", abort)
    try:
        assert cycle(factory,tape)=="QUERY_ONLY_ALERT"
        assert seen==["ZERO_FILL","ZERO_FILL"]
    finally:
        event.remove(factory,"before_flush",abort)
    assert tuple(read(factory).values()) == original
    with factory() as db:
        db.add(AuditLog(event_type=EVENT,payload=json.dumps(legs[1])))
        db.commit()
    tape.calls.clear()
    assert cycle(factory,tape)=="QUERY_ONLY_ALERT"
    assert not tape.calls
    assert tuple(read(factory).values())==original


def test_race_after_venue_cut_never_discards_new_receipt(factory, acknowledged, monkeypatch):
    tape, legs = acknowledged
    old = tape.client._request

    def read_then_change(method,route,*args,**kwargs):
        result = old(method,route,*args,**kwargs)
        if route == ACCOUNT:
            with factory() as db:
                from backend.services.action.s2_execution import EVENT
                from backend.services.action.models import AuditLog
                db.add(AuditLog(event_type=EVENT,payload=json.dumps(legs[1]|dict(proof="e"*64))))
                db.commit()
        return result

    monkeypatch.setattr(tape.client, "_request",read_then_change)
    assert cycle(factory,tape) == "QUERY_ONLY_ALERT"
    assert all(r["state"]=="ACCEPTED" for r in read(factory).values())


def test_cancel_does_not_consume_other_known_risk(factory, acknowledged):
    tape, (entry,cancel) = acknowledged
    assert pair([entry], OWNER) is None
    assert pair([entry,cancel,cancel | dict(action="STOP")], OWNER) is None
    assert pair([entry,cancel | dict(state="CLAIMED")], OWNER) is None
    assert pair([entry,cancel | dict(intent=cancel["intent"] | dict(cancel_of=entry|dict(proof="e"*64)))],OWNER) is None
    assert not tape.calls



@pytest.mark.parametrize("fault", ["ok", "tamper", "different_leg", "expired", "unreviewed", "permission", "uid"])
def test_private_host_stale_case_only_pinned_get(factory, monkeypatch, tmp_path, fault):
    from types import SimpleNamespace
    from backend.services.action import s2_readiness, s2_manual_host, s2_runtime, s2_observation
    from backend.services.action.s2_astar import METHOD, MANUAL_PREFUND_SOURCE, MANUAL_PREFUND, ORDER_OPERATIONS
    from backend.services.action.spot_sizing import fingerprint
    from backend.services.action.brokers import binance_spot_execution as spot, binance_s2_execution as native
    from tests.test_s2_closed_review import joint_material
    from tests.test_s8_s2_astar import T
    previous = dict(account=OWNER[1], portfolio_id=OWNER[0], funding_mode=MANUAL_PREFUND,
                  method=METHOD, policy_ref="a"*64, approval_ref="pm-po-sha256:"+"b"*64,
                  approved_at=T-1, expires_at=NOW+90000, enabled=True, cap_usdt="105",
                  source=MANUAL_PREFUND_SOURCE, operations=list(ORDER_OPERATIONS))
    if fault == "expired":
        previous["expires_at"] = NOW
    mandate = fingerprint(previous)
    joint_material(tmp_path, monkeypatch,
                            {"permission":"transfer","uid":"uid","unreviewed":"unreviewed"}.get(fault,"ok"),
                            previous)
    path = tmp_path/"s2-astar-authorization.json"
    path.write_text(json.dumps(previous))
    path.chmod(0o600)
    if fault=="tamper":
        path.write_text(json.dumps(previous|dict(enabled=False)))
    tape,legs = build(factory, plan()|dict(authority="0"*64 if fault=="different_leg" else mandate))
    tape.now = NOW+30000
    monkeypatch.setenv("BINANCE_UID",OWNER[1])
    monkeypatch.setattr(s2_runtime, "read_authority",lambda *_:None)
    monkeypatch.setattr(s2_observation, "milliseconds", lambda:tape.now)
    with pytest.raises(ValueError):
        s2_readiness.region_original(OWNER,tape.now)
    monkeypatch.setattr(native.S2NativeExecution,"execute_once",Mock(side_effect=AssertionError()))
    monkeypatch.setattr(spot,"quant_configuration",lambda:tape.client.config)
    original = native.S2NativeExecution.__init__

    def offline(self,config,clock,**kw):
        original(self,config,clock,transport=tape)

    monkeypatch.setattr(native.S2NativeExecution,"__init__",offline)
    app=SimpleNamespace(state=SimpleNamespace())
    start = s2_manual_host.install_private_host(app, factory, OWNER[0], enabled=True)
    assert start is (fault=="ok")
    if start:
        runtime = app.state.s2_private_runtime
        assert set(vars(runtime)) == {"tick","health"}
        assert runtime.tick(status=lambda s:s)=="S2_CURRENT_CASE_REQUIRED"
        assert all(r["state"]=="ZERO_FILL" for r in read(factory).values())
        paths = list(tape.calls)
        assert paths and all(m=="GET" for m,_ in paths)
        assert runtime.tick(status=lambda s:s)=="S2_CURRENT_CASE_REQUIRED"
        assert tape.calls==paths
        with pytest.raises(ValueError):
            s2_readiness.region_original(OWNER,tape.now)
        assert not s2_manual_host.install_private_host(SimpleNamespace(state=SimpleNamespace()),factory,OWNER[0],enabled=True)
    else:
        assert not tape.calls and not hasattr(app.state,"s2_private_runtime")
        assert tuple(read(factory).values())==legs
