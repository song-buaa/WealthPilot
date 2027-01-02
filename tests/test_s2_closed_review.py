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


@pytest.mark.parametrize("age", [2_001, 5_726, 10_000])
def test_same_funding_cut_survives_history_delay(bound, age):
    inspect, events, readers, *_ = bound
    assert inspect(clock=lambda: NOW + age) == "READ_ONLY_BOOK"
    assert not events
    readers.signal_read.assert_called_once_with(T, NOW + age)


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
    if why=="old":change.update(clock=lambda:NOW+10_001)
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
    assert sum(record.name == "uvicorn.error.s2_health" and record.levelname == "ERROR"
               and "code=PROTECTION_FAILURE severity=ERROR event_ref=" in record.getMessage()
               and record.getMessage().endswith("sink=LOCAL_LOG") for record in caplog.records) == 1
    assert "execution=OFF" in caplog.text
    assert leg["client_id"] not in caplog.text
    assert not hasattr(readers, "s2_private_runtime")
    with factory() as db:
        assert db.query(AuditLog).count() == 3


@pytest.mark.parametrize("fault", ["ok", "foreign", "stale", "hidden", "alien", "wrong_uid", "unknown"])
def test_real_protection_reader_only_queries_scoped_legs_in_off(factory, bound, fault):
    import json
    from backend.services.action.s2_native_protection import bind_position_reader, ACCOUNT, REGULAR, CONDITIONAL
    from backend.services.action.brokers.binance_s2_execution import ORDER

    line, _ = exposure()
    plan = line["intent"]
    plan.update(quantity=plan["qty"], remaining_short="0")
    inspect, records, inputs, *_ = bound
    ref = int(line["native_ref"])
    if fault == "unknown":
        line["state"] = "CLAIMED"
    with factory() as db:
        db.add(AuditLog(event_type=s2_execution.EVENT,payload=canonical(line)))
        db.commit()
    symbol = plan["asset"]+"USDT"
    position = dict(symbol=symbol, positionSide="SHORT", positionAmt="-"+plan["qty"], isolatedWallet="1")
    ticket = dict(symbol=symbol, positionSide="SHORT", side="SELL", orderId=ref, status="FILLED",
                  clientOrderId=line["client_id"], origQty=plan["qty"], price=plan["entry"],
                  type="LIMIT", timeInForce="GTC", executedQty=plan["qty"])
    fill = dict(symbol=symbol, positionSide="SHORT", side="SELL", orderId=ref, id=1, qty=plan["qty"],
                time=NOW, commissionAsset="USDT", commission="0.01")
    pages = {ORDER:ticket, "/fapi/v1/userTrades":[fill], ACCOUNT:dict(positions=[position]),
             REGULAR:[], CONDITIONAL:[]}
    if fault == "foreign":position["symbol"]="BTCUSDT"
    if fault == "hidden": pages[REGULAR].append(ticket)
    if fault == "alien":ticket["clientOrderId"]="not-mine"
    calls=[]
    def get(config, method, route, *args, **kwargs):
        assert method=="GET" and route in pages
        calls.append(route)
        return 200, {}, canonical(pages[route]).encode()
    config=SimpleNamespace(account_id="unknown" if fault=="wrong_uid" else OWNER[1], api_secret="offline",
                           api_key="fixture",https_connect_port=1234)
    def clock():
        return NOW + (2001 if fault=="stale" and calls else 0)
    read=bind_position_reader(factory,clock=clock,config_read=lambda:config,transport=get)
    if fault=="ok":
        snap = read(OWNER, line["key"])
        from backend.services.action.s2_protection_read import read_position
        assert read_position(OWNER, line, [line], snap, NOW) == "EMERGENCY_CLOSE_ALERT"
        calls.clear()
    assert inspect(position_read=read) == ("EMERGENCY_CLOSE_ALERT" if fault=="ok" else
            "QUERY_ONLY_ALERT" if fault=="unknown" else "S2_PROTECTION_RECONCILIATION_BLOCKED")
    assert len(records)==1
    if fault in ("unknown","wrong_uid"):
        assert not calls
    if fault=="ok":
        assert sorted(calls)==sorted(pages)
    inputs.authority_read.assert_not_called()
    with factory() as db:
        assert db.query(AuditLog).count()==3


@pytest.mark.parametrize("issue", ["ok", "missing", "wrong", "expired", "package", "tamper", "empty", "reading", "token"])
def test_region_original_must_be_verified_and_exactly_scoped(tmp_path, monkeypatch, issue):
    from hashlib import sha256
    from backend.services.action.s2_astar import METHOD
    from backend.services.action.s2_readiness import region_original
    original = tmp_path/"s2-product-original.bin"
    meta = tmp_path/"s2-product-scope.json"
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT",str(tmp_path/"contract"))
    original.write_bytes(b"" if issue=="empty" else b"synthetic offline product determination")
    original.chmod(0o600)
    details = dict(owner=OWNER, schema="wp.s2.verified-scope.v1", method=METHOD,
                   venue="BINANCE",product="USDT_PERPETUAL",disposition="ELIGIBLE",source="VENUE_ORIGINAL",
                   original_sha256=sha256(original.read_bytes()).hexdigest(), verified_at=T,expires_at=NOW+5000,
                   review_ref="isolated")
    if issue=="expired":details.update(expires_at=NOW)
    if issue=="package":details.update(product="SPOT")
    if issue=="wrong":details.update(owner=[7,"other"])
    if issue=="reading":details.update(disposition="UNKNOWN")
    meta.write_text(canonical(details))
    meta.chmod(0o600)
    monkeypatch.setenv("WEALTHPILOT_S2_VERIFIED_SCOPE_SHA256",sha256(meta.read_bytes()).hexdigest())
    if issue=="token":meta.write_text(canonical(details)+" ")
    if issue=="tamper":original.write_bytes(b"changed")
    if issue=="missing":monkeypatch.delenv("WEALTHPILOT_S2_VERIFIED_SCOPE_SHA256")
    if issue=="ok":
        assert region_original(OWNER,NOW)==original.read_bytes()
    else:
        with pytest.raises(ValueError):
            region_original(OWNER,NOW)



@pytest.mark.parametrize("fault", ["ok", "owner_missing", "po_changed", "unreviewed", "denied", "uid",
                                   "future", "stale", "contract", "leverage", "other_case", "revoked",
                                   "transfer", "wrong_route", "incomplete", "duplicated", "usdm_only", "restricted", "missing_applicability", "key_only"])
def test_owner_and_bound_gets_need_both_sources(tmp_path, monkeypatch, fault):
    raw,_ = joint_material(tmp_path, monkeypatch, fault)
    from backend.services.action import s2_readiness
    if fault=="ok":
        assert s2_readiness.region_original(OWNER,NOW)==raw
    else:
        with pytest.raises(ValueError):
            s2_readiness.region_original(OWNER,NOW)


def joint_material(tmp_path, monkeypatch, fault, mandate=None):
    from base64 import b64encode
    from hashlib import sha256
    from backend.services.action import s2_runtime, s2_readiness
    from backend.services.action.s2_astar import MANUAL_PREFUND, METHOD, POOL
    from backend.services.action.s2_native_reader import _ROUTES
    from backend.services.action.spot_sizing import fingerprint
    from tests.test_s8_s2_astar import eth_contract

    statement = "b"*64
    auth = dict(account=OWNER[1], portfolio_id=OWNER[0], funding_mode=MANUAL_PREFUND,
                method=METHOD, policy_ref="a"*64, approval_ref="pm-po-sha256:"+statement,
                approved_at=T-1, expires_at=NOW+9999, enabled=True)
    if mandate is not None:
        auth=mandate.copy()
    auth["authorization_ref"] = fingerprint(auth)
    monkeypatch.setattr(s2_runtime, "read_authority", lambda *_: None if fault=="revoked" else auth)
    batch = fingerprint([OWNER,T,auth["policy_ref"],auth["authorization_ref"]])
    spot = dict(uid=int(OWNER[1]), accountType="SPOT", canTrade=True)
    mode = dict(canTrade=True, dualSidePosition=True, multiAssetsMargin=False)
    rights = dict(enableReading=True,enableFutures=True,enableWithdrawals=False,enableSpotAndMarginTrading=True,
                  enableInternalTransfer=False,permitsUniversalTransfer=False)
    venue = dict(symbols=[eth_contract() | dict(symbol=a+"USDT",baseAsset=a) for a in sorted(POOL)])
    configs = [dict(symbol=a+"USDT",marginType="ISOLATED",leverage=1) for a in sorted(POOL)]
    if fault=="restricted":mode.update(isRestricted=True)
    if fault=="denied":mode.update(canTrade=False)
    if fault=="transfer":rights.update(enableInternalTransfer=True)
    if fault=="uid":spot.update(uid=888)
    if fault=="contract":venue["symbols"][0]["status"]="BREAK"
    if fault=="leverage":configs[0].update(leverage=2)
    if fault=="duplicated":configs.append(configs[0])
    packet = {}
    for k, obj in dict(spot=spot,rights=rights,mode=mode,venue=venue,config=configs).items():
        body = canonical(obj).encode()
        packet[k] = dict(batch_id=batch, owner=OWNER, start=T, end=T+1, method="GET",
                         path=_ROUTES[k], unfiltered=True, status=200,
                         body_b64=b64encode(body).decode(), sha256=sha256(body).hexdigest())
    if fault=="future":packet["mode"]["end"]=NOW+1
    if fault=="wrong_route":packet["rights"]["path"]=_ROUTES["mode"]
    if fault=="incomplete":packet.pop("venue")
    if fault=="usdm_only":packet={"mode":packet["mode"]}
    raw = canonical(packet).encode()
    scope = dict(owner=OWNER,schema="wp.s2.verified-scope.v2",method=METHOD,venue="BINANCE",
                 product="USDT_PERPETUAL",disposition="OWNER_CONFIRMED",source="OWNER_AND_NATIVE_GET",
                 original_sha256=sha256(raw).hexdigest(),captured_at=T,verified_at=T+100,
                 expires_at=NOW+(50000 if mandate else 5000),review_ref="a"*64,authorization_ref=auth["authorization_ref"],
                 owner_statement_sha256=statement)
    if fault=="owner_missing":scope.update(disposition="UNKNOWN")
    if fault=="missing_applicability":scope.update(review_ref="")
    if fault=="key_only":scope.update(source="VENUE_ORIGINAL")
    if fault=="po_changed":scope.update(owner_statement_sha256="c"*64)
    if fault=="other_case":scope.update(authorization_ref="d"*64)
    if fault=="stale":scope.update(expires_at=NOW)
    meta=canonical(scope).encode()
    for name,blob in [("s2-product-original.bin",raw),("s2-product-scope.json",meta)]:
        path=tmp_path/name
        path.write_bytes(blob)
        path.chmod(0o600)
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT",str(tmp_path/"contract"))
    if fault!="unreviewed":
        monkeypatch.setenv("WEALTHPILOT_S2_VERIFIED_SCOPE_SHA256",sha256(meta).hexdigest())
    return raw,auth


def test_release_unavailable_does_not_construct_runtime(factory,monkeypatch):
    from backend.services.action import s2_manual_host as host, s2_host
    app = SimpleNamespace(state=SimpleNamespace())
    hook = Mock(side_effect=AssertionError("key lookup"))
    monkeypatch.setattr(s2_host, "bind_quant_runtime", hook)
    assert not host.install_private_host(app, factory, OWNER[0], enabled=True)
    app.state.s2_private_release=Mock(side_effect=AssertionError("not approved"))
    assert not host.install_private_host(app, factory, OWNER[0])
    hook.assert_not_called()
    assert not hasattr(app.state, "s2_private_runtime")


@pytest.mark.parametrize("problem", ["normal","unknown","stale","other","missing","withdrawn","flow","foreign","changed","callback"])
def test_scoped_final_gate_and_paused_recovery_before_mandate(factory,bound,problem):
    from backend.services.action.s2_manual_host import private_services
    from backend.services.action.s2_astar import METHOD, MANUAL_PREFUND
    from backend.services.action.spot_sizing import fingerprint
    from backend.services.action.s2_runtime import service_tick
    _, _, inputs, _, _, _ = bound
    doc=inputs.authority_read.return_value
    leg, snap=exposure()
    intent=leg["intent"]
    intent.update(funding_mode=MANUAL_PREFUND,liquid_cap="30",authority=doc["authorization_ref"],
                  funds_digest="2"*64,wallet_digest="3"*64)
    snap["journal_digest"]=fingerprint([leg])
    with factory() as db:
        db.add(AuditLog(event_type=s2_execution.EVENT,payload=canonical(leg)))
        db.commit()
    release=SimpleNamespace(connected=Mock(return_value=True),approved=Mock(return_value=False),
        entry_gate=Mock(return_value=False), funding_receipt=Mock(side_effect=AssertionError("cash")),
        contract_step=Mock(return_value=dict(owner=OWNER,asset=intent["asset"],method=METHOD,observed_at=NOW,
                          complete=True,step="0.001")),owner_guard=Mock())
    proof = dict(owner=OWNER,method=METHOD,action="EXIT",intent_digest=fingerprint(intent),
                 complete=True,exclusive=True,unknown=False,authority=intent["authority"],passed=True,
                 observed_at=NOW,recovery_only=True)
    release.owner_guard.return_value=proof
    services=private_services(factory,OWNER,inputs,clock=lambda:NOW,batch_read=Mock(),position_read=lambda *_:snap,release=release)
    facts=services["position_read"](OWNER,leg,NOW)
    forecast=service_tick(intent,facts["position"],now=NOW,paused=True,m6_gap="0",managed=True,
                         step=facts["quantity_step"],net_release=facts["net_release"])
    assert forecast["protection_failure"] and forecast["operation"]=="EXIT"
    assert not services["entries_enabled"](OWNER,NOW)
    if problem=="unknown":proof.update(unknown=True)
    if problem=="stale":proof.update(observed_at=NOW-2001)
    if problem=="other":proof.update(action="STOP")
    if problem=="missing":proof.pop("owner")
    if problem=="withdrawn":release.connected.return_value=False
    if problem=="foreign":proof.update(owner=[99,"foreign"])
    if problem=="changed":proof.update(intent_digest="4"*64)
    if problem=="callback":release.owner_guard.side_effect=ValueError("unknown")
    assert services["qualify"](OWNER,intent,"REDEEM" if problem=="flow" else "EXIT",NOW) is (problem=="normal")
    assert not services["qualify"](OWNER,intent,"ENTRY",NOW)
    with factory() as db:
        assert db.query(AuditLog).count()==3
    release.funding_receipt.assert_not_called()


def scoped_artifacts(batch, path, monkeypatch, *, valid_ms=5000):
    from backend.services.action import s2_readiness
    from backend.services.action.s2_astar import METHOD
    from hashlib import sha256
    import json
    file_data=json.loads(path.read_bytes())
    file_data.update(manual_redemptions=batch["history"]["manual_redemptions"])
    path.write_text(canonical(file_data))
    original=path.with_name("s2-product-original.bin")
    meta=path.with_name("s2-product-scope.json")
    original.write_bytes(b"isolated fixture")
    original.chmod(0o600)
    meta.write_text(canonical(dict(owner=OWNER, schema="wp.s2.verified-scope.v1", method=METHOD,
                   venue="BINANCE",product="USDT_PERPETUAL",disposition="ELIGIBLE",source="VENUE_ORIGINAL",
                   original_sha256=sha256(original.read_bytes()).hexdigest(), verified_at=T,expires_at=NOW+valid_ms,
                   review_ref="isolated")))
    meta.chmod(0o600)
    monkeypatch.setenv("WEALTHPILOT_S2_VERIFIED_SCOPE_SHA256",sha256(meta.read_bytes()).hexdigest())
    assert s2_readiness.region_original(OWNER,NOW) == original.read_bytes()


def test_original_private_tick_stays_paused_and_never_calls_venue_in_rehearsal(factory, monkeypatch, caplog, dynamic_case):
    from backend.services.action import s2_manual_host as startup, s2_scheduler
    from backend.services.action.brokers import binance_spot_execution, binance_s2_execution
    from backend.services.action import s2_observation as obs
    from backend.services.action.s2_astar import METHOD
    from backend.services.broker_sync.binance.client import Configuration
    from unittest.mock import Mock

    monkeypatch.setenv("BINANCE_UID", OWNER[1])
    monkeypatch.setattr(obs, "milliseconds", lambda:NOW)
    monkeypatch.setattr(binance_spot_execution,"quant_configuration",
                        lambda:Configuration(OWNER[1],"isolated","unused",1234))
    fail=Mock(side_effect=AssertionError("no transport, no entry, no transfer"))
    monkeypatch.setattr(binance_s2_execution.S2NativeExecution, "_request", fail)
    app = SimpleNamespace(state=SimpleNamespace())
    release=SimpleNamespace(approved=Mock(return_value=False),connected=Mock(return_value=True),
        funding_receipt=fail,contract_step=fail,entry_gate=fail,owner_guard=fail)
    # A foreign object in app.state is inert even when the scheduler branch is selected.
    app.state.s2_private_release = release
    assert not startup.install_private_host(app, factory, OWNER[0])
    assert not startup.install_private_host(app, factory, OWNER[0], enabled=True)
    assert not hasattr(app.state,"s2_private_runtime")
    release.approved.assert_not_called()
    from backend.services.action import s2_runtime
    # Keep the real local factory and independent startup gates. No caller
    # can turn the injected application's affirmative flag into eligibility.
    assert not hasattr(app.state,"s2_private_runtime")
    from backend.services.action import s2_closed_review, s2_readiness
    from backend.services.broker_sync.binance import client
    batch, _, calls, _, approved, _, path = dynamic_case
    # Existing isolated 4.1+4.5 receipts; exercise binding with no live transport.
    monkeypatch.setattr(s2_runtime,"read_authority",lambda *_:approved.copy())
    monkeypatch.setattr(client, "configuration", lambda:Configuration(OWNER[1],"isolated","unused",1234))
    scoped_artifacts(batch, path, monkeypatch)
    capture = Mock(return_value=batch)
    with monkeypatch.context() as missing:
        missing.setattr(s2_runtime,"read_authority",lambda *_:None)
        missing.setattr(client,"configuration",fail)
        assert not startup.install_private_host(app, factory, OWNER[0], enabled=True)
        assert not hasattr(app.state, "s2_private_runtime")
    # A live wiring error (constructor, type, opening or matching UID) cannot
    # hide behind the offline adapter. Block the first native GET explicitly.
    from backend.services.action import s2_native_source
    with monkeypatch.context() as get_only:
        get_only.setattr(client.BinanceReadonlyClient, "get", Mock(side_effect=ValueError("isolated history")))
        untouched = Mock(side_effect=AssertionError("no live read"))
        get_only.setattr(s2_native_source,"_capture",untouched)
        assert not startup.install_private_host(app, factory, OWNER[0])
        untouched.assert_not_called()
        get_only.setattr(s2_native_source, "_capture",
            Mock(side_effect=ValueError("offline stop before first native read")))
        assert not startup.install_private_host(app, factory, OWNER[0], enabled=True)
        assert sorted(c.args[1] for c in s2_native_source._capture.call_args_list)==sorted(s2_native_source._ROUTES)
        assert not hasattr(app.state,"s2_private_runtime")
    def offline_source(*args, **kwargs):
        assert args[0] is factory and args[1] == OWNER
        assert isinstance(kwargs["coverage_read"], startup_coverage)
        assert kwargs["current"] is current
        return capture
    from backend.services.action.s2_coverage import OwnerCoverage as startup_coverage
    from backend.services.action.s2_allocation import flat_current as current
    monkeypatch.setattr(s2_closed_review,"compose_source",offline_source)
    assert s2_readiness.preflight(factory,OWNER,NOW) == "LOCAL_ONLY"
    from copy import deepcopy
    invalid = deepcopy(batch)
    invalid["risk"]["m6_pending"] = True
    capture.return_value = invalid
    assert not startup.install_private_host(app, factory, OWNER[0], enabled=True)
    assert not hasattr(app.state,"s2_private_runtime")
    capture.assert_called_once_with()
    capture.reset_mock()
    capture.return_value = batch
    assert startup.install_private_host(app, factory, OWNER[0], enabled=True)
    capture.assert_called_once_with()
    monkeypatch.setattr(obs,"milliseconds",lambda: NOW+1)
    scheduler=Mock()
    assert s2_scheduler.register_host_scheduler(scheduler,app.state.s2_private_runtime)
    callback=scheduler.add_job.call_args.args[0]
    callback()
    assert not startup.install_private_host(app, factory, OWNER[0], enabled=True)
    fail.assert_not_called()
    with factory() as db:
        assert not s2_execution.ledger(db,OWNER)


@pytest.mark.parametrize("case_state", ["active","expired","changed","missing","revoked","invalid_time","initial"])
def test_scope_before_and_after_claim_with_real_local_guard(factory, dynamic_case, monkeypatch, case_state):
    from backend.services.action.s2_private_evidence import ManualEvidence
    from backend.services.action.s2_manual_host import private_services
    from backend.services.action.s2_astar import METHOD, MANUAL_PREFUND
    from backend.services.action.s2_runtime import service_tick
    from backend.services.action.spot_sizing import fingerprint
    _, _, _, _, auth, *_ = dynamic_case
    stamp = [NOW]
    original, native = exposure()
    original["claimed_at"]=NOW
    auth["expires_at"] = NOW+1 if case_state=="expired" else NOW+1000
    after=NOW+2
    stamp[0]=after
    if case_state=="invalid_time":
        original["claimed_at"]=T-1
    intent = original["intent"]
    intent.update(funding_mode=MANUAL_PREFUND, liquid_cap="30", authority=auth["authorization_ref"],
                  funds_digest="2"*64, wallet_digest="3"*64)
    if case_state=="initial":
        native["protect_state"]="PENDING"
    native["journal_digest"] = fingerprint([original])
    with factory() as db:
        db.add(AuditLog(event_type=s2_execution.EVENT, payload=canonical(original)))
        db.commit()
    def archived(scope, at):
        if case_state == "missing" or at >= auth["expires_at"]:
            return None
        if case_state == "revoked":
            return auth | {"enabled":False}
        return auth.copy() if case_state!="changed" else auth | {"authorization_ref":"e"*64}
    readers=SimpleNamespace(authority_read=archived, signal_read=Mock(side_effect=AssertionError))
    read = Mock(return_value=native)
    clock = lambda: stamp[0]
    scoped_artifacts(dynamic_case[0],dynamic_case[-1],monkeypatch)
    release=ManualEvidence(factory,OWNER,clock=clock,readers=readers,snapshot=Mock(side_effect=AssertionError),
                           positions=read)
    monkeypatch.setattr(release, "contract_step", lambda *_:dict(owner=OWNER,asset=intent["asset"],method=METHOD,
                                        observed_at=NOW, complete=True, step="0.001"))
    services=private_services(factory,OWNER,readers,clock=clock,batch_read=release.batch,position_read=read,release=release)
    facts=services["position_read"](OWNER,original,after)
    step=service_tick(intent,facts["position"],now=NOW,paused=True,m6_gap="0",managed=True,
                      step=facts["quantity_step"],net_release="0")
    operation = "STOP" if case_state=="initial" else "EXIT"
    assert step["operation"] == operation
    payload = intent | dict(quantity=step["params"]["quantity"], sequence=step["sequence"],
                            remaining_short=facts["position"]["position"])
    check=services["qualify"]
    assert release.has_own_risk(NOW)
    assert not services["entries_enabled"](OWNER,after)
    if case_state not in {"active","expired","initial"}:
        assert not check(OWNER,payload,operation,after)
        return
    assert not check(OWNER,payload | {"quantity":"999"},operation,after)
    key=fingerprint([OWNER,METHOD,intent["sample_id"],operation,payload["sequence"]])
    reservation=dict(owner=OWNER,key=key,action=operation,intent=payload,client_id="s2-"+key[:29],
                     state="CLAIMED",claimed_at=after)
    assert check(OWNER,payload,operation,after)
    with factory() as db:
        db.add(AuditLog(event_type=s2_execution.EVENT,payload=canonical(reservation)))
        db.commit()
    # No command, signed request or transport. The very next validation only.
    assert check(OWNER,payload,operation,after)
    assert not check(OWNER,payload,operation,after)
    assert not check(OWNER,payload,operation,after)
    assert not check(OWNER,payload,"ENTRY",after)
    # A new process cannot treat an old pending reservation as this call's own.
    restarted = ManualEvidence(factory, OWNER, clock=clock, readers=readers,
                               snapshot=Mock(side_effect=AssertionError), positions=read)
    assert restarted.has_own_risk(after)
    with pytest.raises(ValueError,match="QUERY_ONLY"):
        restarted.owner_guard(OWNER, fingerprint(payload),operation,after)
    readers.signal_read.assert_not_called()


def test_local_manual_readers_share_the_original_cut_only(factory, dynamic_case, monkeypatch):
    from backend.services.action.s2_private_evidence import ManualEvidence
    from backend.services.action.s2_manual_host import private_services
    from backend.services.action.s2_runtime import prepare_batch
    from backend.services.action.s2_scheduler import wallet_plan
    from backend.services.action.spot_sizing import fingerprint
    from tests.test_s8_s2_astar import plan
    batch, _, _, _, auth, _, path = dynamic_case
    scoped_artifacts(batch,path,monkeypatch,valid_ms=20_000)
    readers=SimpleNamespace(authority_read=lambda *_:auth.copy(),signal_read=lambda *_:[plan(stop="104")])
    stamp=[NOW]
    clock=lambda:stamp[0]
    read=Mock(side_effect=AssertionError("no positions"))
    release=ManualEvidence(factory,OWNER,clock=clock,readers=readers,snapshot=lambda:batch,positions=read)
    services=private_services(factory,OWNER,readers,clock=clock,batch_read=release.batch,position_read=read,release=release)
    from backend.services.action.s2_owner_inputs import bind_entry_reader
    collect=bind_entry_reader(OWNER,clock=clock,authority_read=readers.authority_read,signal_read=readers.signal_read,
                             native_read=services["native_read"],allocation_read=services["allocation_read"])
    plans, book = collect(T,NOW)
    state, preview = prepare_batch(factory,OWNER,plans,now=NOW,**book)
    assert state == "PREVIEW_ONLY"
    intent, = preview
    assert intent["reason"]=="PLANNED"
    received=services["wallet"].observe(OWNER,intent)
    assert wallet_plan(OWNER,intent,received,now=NOW)==("FUNDS_READY","0")
    assert services["entries_enabled"](OWNER,NOW)
    assert intent["ready"] <= NOW < intent["expiry"]
    assert intent["authority"]==auth["authorization_ref"]
    assert "liquid_cap" in intent
    complete=intent | dict(quantity=intent["qty"],remaining_short="0",wallet_digest=fingerprint(received))
    proof=release.owner_guard(OWNER,fingerprint(complete),"ENTRY",NOW)
    assert proof["funds_digest"]==intent["funds_digest"]
    assert proof["wallet_digest"]==fingerprint(received)
    assert proof["m6_pending"] is False and proof["m6_gap"]=="0"
    assert not services["qualify"](OWNER,intent,"ENTRY",NOW)
    assert services["qualify"](OWNER,complete,"ENTRY",NOW)
    from backend.services.action.s2_scheduler import run_cycle
    class OfflineBoundary:
        def execute_once(self, factory, scope, payload, action, *, qualify):
            assert payload == complete and action == "ENTRY"
            assert qualify(scope,payload,action,NOW)
            return "OFFLINE_EVIDENCE_ONLY"
    assert run_cycle(factory,OWNER,OfflineBoundary(),clock=clock,enabled=True,input_at=collect,
                     restore=Mock(side_effect=AssertionError),qualify=services["qualify"],
                     status=lambda state:state,wallet=services["wallet"])=="OFFLINE_EVIDENCE_ONLY"
    for changed in ({"quantity":"10000"},{"reserve":"0"},{"wallet_digest":"x"},{"asset":"BTC"}):
        assert not services["qualify"](OWNER,complete|changed,"ENTRY",NOW)
    # A still-fresh balance cannot extend a shorter signed authority.
    stamp[0] = NOW + 5_000
    readers.authority_read = lambda *_: auth | {"expires_at": stamp[0]}
    assert not services["qualify"](OWNER,complete,"ENTRY",stamp[0])
    readers.authority_read = lambda *_: auth.copy()
    # The local wallet and both entry gates retain the original cut.
    stamp[0] = NOW + 10_000
    assert services["wallet"].observe(OWNER,intent) == received
    assert wallet_plan(OWNER,intent,received,now=stamp[0]) == ("FUNDS_READY","0")
    assert services["qualify"](OWNER,complete,"ENTRY",stamp[0])
    stamp[0] += 1
    assert wallet_plan(OWNER,intent,received,now=stamp[0])[0] == "S2_WALLET_UNQUALIFIED"
    with pytest.raises(ValueError):
        services["wallet"].observe(OWNER,intent)
    assert not services["qualify"](OWNER,complete,"ENTRY",stamp[0])
    with factory() as db:
        assert not s2_execution.ledger(db,OWNER)

    # Both checks run in one process but not necessarily in one millisecond.
    from tests.test_s2_entry_recovery import Tape, latest
    stamp[0] = NOW
    tape = Tape()
    tape.now = NOW
    tape.client.clock = clock
    checks = []
    def advancing(scope, payload, action, at):
        checks.append(at)
        stamp[0] += 2
        return services["qualify"](scope, payload, action, stamp[0])
    tape.response = (400, dict(code=-1111))
    result = tape.client.execute_once(factory, OWNER, complete, "ENTRY", qualify=advancing)
    assert len(checks) == 2
    assert result == "S2_ENTRY_REJECTED"
    assert latest(factory)["claimed_at"] >= checks[0] + 2
    assert sum(method == "POST" for method, _ in tape.calls) == 1



@pytest.mark.parametrize("condition",["accepted","unresolved","unrelated","flat","off"])
def test_original_restart_never_admits_entries_on_recovery(factory, dynamic_case, monkeypatch, condition):
    from backend.services.action import s2_manual_host as host, s2_runtime, s2_observation as obs
    from backend.services.action.brokers import binance_spot_execution as spot, binance_s2_execution as s2
    from backend.services.broker_sync.binance.client import Configuration
    from backend.services.action.s2_astar import MANUAL_PREFUND
    batch, _, _, _, auth, _, path = dynamic_case
    scoped_artifacts(batch,path,monkeypatch)
    monkeypatch.setenv("BINANCE_UID",OWNER[1])
    monkeypatch.setattr(obs,"milliseconds",lambda: NOW+2)
    auth["expires_at"]=NOW+1
    def original(*args):
        return auth.copy() if args[-1] < auth["expires_at"] else None
    monkeypatch.setattr(s2_runtime,"read_authority",original)
    boundary=Mock(side_effect=AssertionError("no transport"))
    monkeypatch.setattr(s2.S2NativeExecution,"_request",boundary)
    monkeypatch.setattr(spot, "quant_configuration",
                        lambda:Configuration(OWNER[1],"isolated","unused",1234))
    old, _ = exposure()
    old.update(claimed_at=NOW)
    old["intent"].update(funding_mode=MANUAL_PREFUND,liquid_cap="30",authority=auth["authorization_ref"])
    if condition=="unresolved":
        old["state"]="CLAIMED"
        old.pop("native_ref")
    if condition=="unrelated":
        old["client_id"]="unrelated"
    if condition!="flat":
        with factory() as db:
            db.add(AuditLog(event_type=s2_execution.EVENT,payload=canonical(old)))
            db.commit()
    app=SimpleNamespace(state=SimpleNamespace())
    ok=host.install_private_host(app,factory,OWNER[0],enabled=condition!="off")
    assert ok is (condition in {"accepted","unresolved"})
    assert hasattr(app.state,"s2_private_runtime") is ok
    # Even a still-current mandate would not revive this recovery-only host.
    if ok:
        auth["expires_at"]=NOW+9000
        from backend.services.action import s2_host
        def stop_here(*args, **opts):
            assert opts["enabled"] is False
            return "PAUSED_RECOVERY_ONLY"
        with monkeypatch.context() as m:
            m.setattr(s2_host,"run_cycle",stop_here)
            assert app.state.s2_private_runtime.tick(status=lambda msg:msg)=="PAUSED_RECOVERY_ONLY"
    boundary.assert_not_called()
    with factory() as db:
        assert list(s2_execution.ledger(db,OWNER).values()) == ([] if condition=="flat" else [old])


@pytest.mark.parametrize("condition", ["new","fresh","late","missing","stray","partial","stop","take_only","failed_stop","unmatched","missing_ref","foreign_order","stale_cut"])
def test_manual_first_protection_from_native_get(factory, condition):
    import json
    from backend.services.action.s2_native_protection import bind_position_reader, ACCOUNT, REGULAR, CONDITIONAL
    from backend.services.action.brokers.binance_s2_execution import ORDER

    line, _ = exposure()
    plan = line["intent"]
    plan.update(quantity=plan["qty"], remaining_short="0")
    ref = int(line["native_ref"])
    with factory() as db:
        db.add(AuditLog(event_type=s2_execution.EVENT,payload=canonical(line)))
        db.commit()
    symbol = plan["asset"]+"USDT"
    position = dict(symbol=symbol, positionSide="SHORT", positionAmt="-"+plan["qty"], isolatedWallet="1")
    ticket = dict(symbol=symbol, positionSide="SHORT", side="SELL", orderId=ref, status="FILLED",
                  clientOrderId=line["client_id"], origQty=plan["qty"], price=plan["entry"],
                  type="LIMIT", timeInForce="GTC", executedQty=plan["qty"])
    fill = dict(symbol=symbol, positionSide="SHORT", side="SELL", orderId=ref, id=1, qty=plan["qty"],
                time=NOW, commissionAsset="USDT", commission="0.01")
    pages = {ORDER:ticket, "/fapi/v1/userTrades":[fill], ACCOUNT:dict(positions=[position]),
             REGULAR:[], CONDITIONAL:[]}
    if condition in {"new", "stray"}:
        ticket.update(status="NEW", executedQty="0")
        pages["/fapi/v1/userTrades"] = []
        pages[REGULAR] = [ticket]
        if condition == "new":
            pages[ACCOUNT]["positions"] = []
    if condition == "partial":
        ticket.update(status="PARTIALLY_FILLED", executedQty="0.001")
        fill["qty"] = "0.001"
        position.update(positionAmt="-0.001")
        pages[REGULAR] = [ticket]
    if condition in {"stop","take_only","failed_stop"}:
        from backend.services.action.brokers.binance_s2_execution import ALGO
        from backend.services.action.spot_sizing import fingerprint
        action = "TAKE" if condition == "take_only" else "STOP"
        key = fingerprint([OWNER, plan["method"], plan["sample_id"], action, 1])
        child = dict(line, key=key, client_id="s2-"+key[:29], native_ref="55",
                     action=action, intent=plan | dict(sequence=1, remaining_short=plan["qty"]))
        with factory() as db:
            db.add(AuditLog(event_type=s2_execution.EVENT,payload=canonical(child)))
            db.commit()
        pages[ALGO] = dict(clientAlgoId=child["client_id"], algoId=55, symbol=symbol, side="BUY",
                           positionSide="SHORT", algoType="CONDITIONAL", quantity=plan["qty"],
                           algoStatus="CANCELED" if condition=="failed_stop" else "NEW",
                           closePosition=False, priceProtect=False, triggerPrice=plan[action.lower()],
                           workingType="CONTRACT_PRICE", orderType="STOP_MARKET" if action=="STOP" else "TAKE_PROFIT_MARKET")
        pages[CONDITIONAL] = [pages[ALGO]]
    if condition == "foreign_order":
        pages[CONDITIONAL] = [dict(symbol=symbol, positionSide="SHORT", clientAlgoId="other", algoId=303)]
    if condition == "missing_ref":
        ticket.update(status="NEW", executedQty="0")
        pages["/fapi/v1/userTrades"] = []
        pages[ACCOUNT]["positions"] = []
    if condition == "unmatched":
        position["positionAmt"]="-0.00000001"
    if condition == "missing":
        pages[ACCOUNT]["positions"] = []
    if condition == "late":
        fill["time"] = plan["expiry"]
    calls=[]
    def get(config, method, route, *args, **kwargs):
        assert method=="GET" and route in pages
        calls.append(route)
        return 200, {}, canonical(pages[route]).encode()
    config=SimpleNamespace(account_id=OWNER[1], api_secret="offline",
                           api_key="fixture",https_connect_port=1234)
    def clock():
        return NOW + (2001 if condition=="stale_cut" and calls else 0)
    read=bind_position_reader(factory,clock=clock,config_read=lambda:config,transport=get,servicing=True)
    from backend.services.action.s2_protection_read import read_position
    if condition in {"missing", "failed_stop", "missing_ref", "foreign_order", "stale_cut"}:
        with pytest.raises(ValueError):
            read(OWNER, line["key"])
        return
    snap = read(OWNER, line["key"])
    if condition in {"stray","unmatched"}:
        with pytest.raises(ValueError):
            read_position(OWNER, line, [line], snap, NOW)
        return
    siblings = [line,child] if condition in {"stop","take_only"} else [line]
    verdict = read_position(OWNER, line, siblings, snap, NOW)
    assert verdict == {"new":"CANCEL_ENTRY", "fresh":"PROTECT_STOP_FIRST",
                       "partial":"PROTECT_STOP_FIRST", "late":"RECONCILE_ALERT",
                       "stop":"PROTECT_TAKE", "take_only":"EMERGENCY_CLOSE_ALERT"}[condition]
