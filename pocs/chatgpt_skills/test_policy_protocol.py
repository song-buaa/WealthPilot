"""Independent real MCP protocol against one synthetic private policy store."""
import asyncio
from types import SimpleNamespace
import os
import json

from mcp import Client

from tests.test_policy_integration import active  # explicit synthetic sources only
from pocs.chatgpt_skills.server import BusinessClient,create_server
from backend.services.investment_policy.runtime import context
from backend.services.investment_thesis.store import ThesisStore
from backend.services.investment_thesis.monitoring import migrate_monitoring
from tests.test_policy_publisher import formal_portfolio
from tests.test_policy_colocated import shared,stage


def settings(path,prepare_path):
    return SimpleNamespace(real_config='not-opened-read-contract',mock_database=None,
        business_python=os.environ['WP_BUSINESS_PYTHON'],portfolio_id=7,web_base_url='',
        e1_db_path=str(path),e1_enable_writes=True,prepare_config=str(prepare_path))


def test_existing_tools_plus_policy_read_and_transition_without_writes(active,tmp_path,monkeypatch):
    e1=ThesisStore(tmp_path/'e1'/'synthetic.sqlite',7);e1.init();migrate_monitoring(e1)
    token=tmp_path/'synthetic-token';token.write_text('TEST_ONLY_'+'x'*32);token.chmod(0o600)
    config=tmp_path/'synthetic-prepare.json';config.write_text(json.dumps({'base_url':'http://127.0.0.1:9','token_file':str(token)}));config.chmod(0o600)
    before_policy=active[0].path.read_bytes();before_e1=e1.path.read_bytes()
    def forbidden(*a,**k):raise AssertionError('Policy query called a business/PEER/account worker')
    monkeypatch.setattr(BusinessClient,'call',forbidden)
    async def run():
        with monkeypatch.context() as isolated:
            isolated.delenv('WEALTHPILOT_POLICY_DB_PATH')
            async with Client(create_server(settings(e1.path,config)),mode='legacy') as c:
                original={t.name for t in (await c.list_tools()).tools}
        server = create_server(settings(e1.path, config))
        assert 'Follow the returned evidence_workflow' in server.instructions
        assert 'CMB_CHAOCHAOBAO (招商银行朝朝宝, 招行朝朝宝, 朝朝宝) → 招商银行' in server.instructions
        assert 'HSBC_ONE (汇丰 One, 汇丰One, HSBC One) → 汇丰银行' in server.instructions
        assert 'BINANCE_SPOT (Binance Spot) → Binance' in server.instructions
        assert 'Binance remains Spot only' in server.instructions
        assert 'count=300' not in server.instructions
        async with Client(server, mode='legacy') as c:
            tools={t.name:t for t in (await c.list_tools()).tools}
            assert 'get_open_orders' in original
            assert set(tools) == original | {'get_investment_policy_context', 'simulate_portfolio_transition', 'evaluate_rebalance_budget'}
            unsupported = await c.call_tool("evaluate_rebalance_budget", {"request": dict(
                scope="us_equity_etf", currency="USD", budget=10, fee_rate=0, values={})})
            assert unsupported.is_error
            tool=tools['get_investment_policy_context']
            assert tool.annotations.read_only_hint and not tool.annotations.destructive_hint
            assert 'database_path' not in str(tool.input_schema) and 'portfolio_id' not in str(tool.input_schema)
            for scope in ['portfolio','position','risk','full']:
                r=await c.call_tool('get_investment_policy_context',{'scope':scope,'symbol':'SYN2'})
                assert not r.is_error
                value=r.structured_content or json.loads(r.content[0].text)
                assert value['policy_reference']==context(7)['policy_reference']
                assert value['synthetic'] is True
                assert 'execution_timing_method' not in value
            from backend.services.investment_policy.execution_timing import reference

            assert 'evidence_workflow' in tools['get_position_analysis_result'].description
            assert 'evidence_workflow' in tools['review_portfolio'].description
            for scope in ('portfolio', 'position'):
                timing = await c.call_tool('get_investment_policy_context', {'scope': scope, 'execution_timing': True})
                value = timing.structured_content or json.loads(timing.content[0].text)
                method = value['execution_timing_method']
                assert method == reference() and method['status'] == 'PO_APPROVED' and method['version'] == '2.0'
                assert 'THIRD_PARTY_REFERENCE' in method['guidance']
                assert method['execution_authorized'] is False
                assert value['policy_reference'] == context(7)['policy_reference']
            for scope, focus, evidence in (('position', 'event_risk', 'Polymarket'),
                                            ('portfolio', 'macro_risk', 'CME FedWatch')):
                focused = await c.call_tool('get_investment_policy_context', {'scope': scope, 'evidence_focus': focus})
                assert not focused.is_error
                value = focused.structured_content or json.loads(focused.content[0].text)
                method = value['execution_timing_method']
                assert method == reference(focus) and evidence in method['evidence_workflow']
                assert not method['execution_authorized']
                assert value['policy_reference'] == context(7)['policy_reference']
            invalid_focus = await c.call_tool('get_investment_policy_context', {'evidence_focus': 'new_provider'})
            assert invalid_focus.is_error
            for tool_name in ('get_investment_policy_context', 'start_position_analysis', 'review_portfolio'):
                assert 'evidence_focus' in tools[tool_name].description
            with monkeypatch.context() as broken:
                broken.setenv('WEALTHPILOT_POLICY_DB_PATH',str(tmp_path/'PRIVATE_PATH_SENTINEL.sqlite'))
                missing=await c.call_tool('get_investment_policy_context',{'scope':'full'})
                assert missing.is_error
                text=' '.join(block.text for block in missing.content if hasattr(block,'text'))
                assert 'POLICY_CONTEXT_UNAVAILABLE' in text
                assert str(tmp_path) not in text and 'PRIVATE_PATH_SENTINEL' not in text
                timing = await c.call_tool('get_investment_policy_context', {'scope': 'full', 'execution_timing': True})
                assert not timing.is_error
                value = timing.structured_content or json.loads(timing.content[0].text)
                assert value['mode'] == 'UNAVAILABLE' and value['policy_reference'] is None
                assert value['execution_timing_method'] == reference()
            invalid=await c.call_tool('get_investment_policy_context',{'scope':'../../any-db'})
            assert invalid.is_error
    asyncio.run(run())
    assert active[0].path.read_bytes()==before_policy and e1.path.read_bytes()==before_e1


def test_formal_publisher_receipt_via_actual_readonly_mcp_protocol(formal_portfolio,monkeypatch):
    cfg=settings(None,None);cfg.e1_db_path=None;cfg.e1_enable_writes=False;cfg.prepare_config=None
    before=formal_portfolio[0].path.read_bytes()
    def forbidden(*a,**k):raise AssertionError('Formal policy query invoked PEER/broker')
    monkeypatch.setattr(BusinessClient,'call',forbidden)
    async def run():
        async with Client(create_server(cfg),mode='legacy') as client:
            result=await client.call_tool('get_investment_policy_context',{'scope':'portfolio'})
            assert not result.is_error
            value=result.structured_content or json.loads(result.content[0].text)
            assert value['policy_reference']==context(7)['policy_reference']
            assert value['release']['environment']=='ISOLATED_REHEARSAL'
            assert value['precision']=='UNKNOWN_REQUIRES_QUALIFIED_ASSET_VIEW'
            assert not value['execution_authorized']
    asyncio.run(run())
    assert formal_portfolio[0].path.read_bytes()==before


def test_colocated_policy_uses_original_contract_in_real_mcp_protocol(shared,monkeypatch):
    from backend.services.investment_policy.colocated import CoLocatedPolicyStore
    from backend.services.investment_policy.formal_publisher import PolicyPublisher
    from backend.services.investment_policy.store import utc_now
    from backend.services.investment_policy.contracts import digest
    from tests.test_policy_publisher import approval,installation
    store=CoLocatedPolicyStore(*shared[:2]);bundle=stage(store,shared[2])
    store.transition(scope=bundle['scope'],bundle_id=bundle['bundle_id'],state='VALIDATED',expected_state='DRAFT',request_id='validate',at=utc_now())
    pub=PolicyPublisher(store,environment='ISOLATED_REHEARSAL')
    a=approval(store,bundle);a['approved_at']=utc_now();pub.approve(authorization=a,request_id='approve')
    i=installation(bundle,installed_at=utc_now());a=approval(store,bundle,'ACTIVATE')
    a.update(approved_at=utc_now(),installation_sha256=digest(i))
    pub.release(authorization=a,installation=i,request_id='release')
    monkeypatch.setenv('WEALTHPILOT_POLICY_DB_PATH',str(shared[0]))
    monkeypatch.setenv('WEALTHPILOT_POLICY_SCOPE',bundle['scope'])
    monkeypatch.setenv('WEALTHPILOT_POLICY_SHARED_CONTRACT',str(shared[1]))
    cfg=settings(None,None);cfg.e1_db_path=None;cfg.e1_enable_writes=False;cfg.prepare_config=None
    def forbidden(*a,**k):raise AssertionError('Policy read called business worker')
    monkeypatch.setattr(BusinessClient,'call',forbidden)
    async def run():
        async with Client(create_server(cfg),mode='legacy') as client:
            result=await client.call_tool('get_investment_policy_context',{'scope':'full'})
            assert not result.is_error
            value=result.structured_content or json.loads(result.content[0].text)
            assert value['policy_reference']['bundle_sha256']==digest(bundle)
            assert not value['execution_authorized']
    asyncio.run(run())


def test_explicit_risk_snapshot_uses_existing_readonly_tool(active, monkeypatch):
    cfg = settings(None, None)
    cfg.e1_db_path = None
    cfg.e1_enable_writes = False
    cfg.prepare_config = None
    calls = []

    def read(self, operation, arguments):
        calls.append((operation, arguments))
        return {"concentration": {"status": "CONDITIONAL_RISK", "execution_authorized": False,
            "etf_observation": {"status": "CONDITIONAL", "basis": "OFFICIAL_DISCLOSURE_ESTIMATE"}}}

    monkeypatch.setattr(BusinessClient, 'call', read)

    async def run():
        async with Client(create_server(cfg), mode='legacy') as client:
            for args in ({'scope':'portfolio', 'snapshot_id':'asset-view:v1:1'},
                         {'scope':'risk', 'snapshot_id':'../invalid'},
                         {'scope':'risk', 'symbol':'AAPL', 'snapshot_id':'asset-view:v1:1'}):
                assert (await client.call_tool('get_investment_policy_context', args)).is_error
            args = {'scope':'risk', 'snapshot_id':'asset-view:v1:1'}
            result = await client.call_tool('get_investment_policy_context', args)
            assert not result.is_error
            assert 'OFFICIAL_DISCLOSURE_ESTIMATE' in str(result.content)
            assert calls == [('get_investment_policy_context', args)]

    asyncio.run(run())


def test_business_child_receives_only_etf_reader_settings(monkeypatch):
    import subprocess

    cfg = settings(None, None)
    cfg.real_config = None
    public = {
        "WEALTHPILOT_ETF_RELEASE_DIRECTORY": "/isolated/not-opened",
        "WEALTHPILOT_ETF_RELEASE_PUBLIC_KEY": "a"*64,
        "WEALTHPILOT_ETF_RELEASE_OWNER_UID": "900",
    }
    for key, value in public.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("WEALTHPILOT_ETF_OWNER_PRIVATE_KEY", "TEST_ONLY")
    spawn = subprocess.Popen

    def inspect(command, **kwargs):
        probe = """
import json, os, sys
json.loads(sys.stdin.readline())
print(json.dumps({"ok": True, "result": {k: v for k, v in os.environ.items()
      if k.startswith("WEALTHPILOT_ETF_")}}), flush=True)
"""
        return spawn([command[0], "-c", probe], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", inspect)
    client = BusinessClient(cfg)
    try:
        received = client.call("get_investment_policy_context", {"scope": "risk"})
        assert all(received[key] == value for key, value in public.items())
        assert "WEALTHPILOT_ETF_OWNER_PRIVATE_KEY" not in received
    finally:
        client.close()


def test_transition_mcp_uses_readonly_frozen_worker(tmp_path, monkeypatch):
    import sqlite3

    from app.asset_views import VERSION, PIPELINE
    from backend.services.investment_policy.contracts import digest
    from tests import test_policy_integration as policy_fixtures

    monkeypatch.setattr(policy_fixtures, "POLICY", policy_fixtures.POLICY.replace(b"SYN1", b"AAPL"))
    active = policy_fixtures.active.__wrapped__(tmp_path, monkeypatch)
    db = tmp_path / "mock-frozen.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE wealth_snapshots(id INTEGER, portfolio_id INTEGER, analysis_request_id TEXT, payload_json TEXT)")
        frozen = dict(schema_version=VERSION, pipeline=PIPELINE, state="ready", snapshot_id="asset-view:v1:1",
            captured_at="2001-01-01T15:00:00+00:00", portfolio_id=7, data_quality={},
            views={"get_manual_wealth_items": {"items": []}})
        conn.execute("INSERT INTO wealth_snapshots VALUES(1,7,'TEST_ONLY',?)", (json.dumps(frozen),))
    db.chmod(0o400)
    config = tmp_path / "read-only.json"
    config.write_text(json.dumps({"database_path": str(db), "portfolio_id": 7}))
    config.chmod(0o600)
    cfg = settings(None, None)
    cfg.e1_db_path = cfg.prepare_config = None
    cfg.e1_enable_writes = False
    cfg.real_config = str(config)
    policy_before = active[0].path.read_bytes()
    db_before = db.read_bytes()
    payload = dict(snapshot_id=frozen["snapshot_id"], snapshot_sha256=digest(frozen),
        policy_bundle_sha256=context(7)["policy_reference"]["bundle_sha256"],
        paths={"A": [{"label": "Blocked transfer", "actions": [{
            "kind": "TRANSFER_CASH", "action_id": "test", "cash_ref": "position:1", "amount": "5",
            "fee": "0", "outcome": "FAILED", "assumption": "TEST_ONLY fixture",
            "destination_account": "account_test", "destination_currency": "CNY", "destination_per_source": "1",
        }]}]})

    async def run():
        async with Client(create_server(cfg), mode="legacy") as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            transition = tools["simulate_portfolio_transition"]
            assert transition.annotations.read_only_hint and not transition.annotations.open_world_hint
            result = await client.call_tool(transition.name, {"request": payload})
            assert not result.is_error, result.content
            value = result.structured_content or json.loads(result.content[0].text)
            assert value["schema_version"] == "wealthpilot.portfolio-transition.v1"
            assert value["paths"]["A"][0]["concentration"]["status"] == "CONDITIONAL_RISK"
            assert value["paths"]["A"][1]["actions"][0]["blocked_reason"] == "SCENARIO_ACTION_FAILED"
            assert not value["execution_authorized"]
            rejected = await client.call_tool(transition.name, {"request": {**payload, "snapshot_sha256": "9"*64}})
            assert rejected.is_error and "SCENARIO_SNAPSHOT_BINDING_MISMATCH" in str(rejected.content)

    asyncio.run(run())
    assert db.read_bytes() == db_before and active[0].path.read_bytes() == policy_before


def test_e_candidate_uses_actual_mcp_worker_and_private_e1(tmp_path, monkeypatch):
    import sqlite3
    from datetime import datetime, timedelta, timezone
    from app.asset_views import PIPELINE, VERSION
    from backend.services.investment_thesis.portfolio_store import migrate_portfolio_governance
    from backend.services.investment_policy.contracts import digest
    from tests import test_policy_integration as policy_fixtures

    monkeypatch.setattr(policy_fixtures, "POLICY", policy_fixtures.POLICY.replace(b"SYN1", b"AAPL"))
    policy = policy_fixtures.active.__wrapped__(tmp_path, monkeypatch)[0]
    db = tmp_path/"frozen-e.sqlite"
    source = {"schema_version": VERSION, "pipeline": PIPELINE, "state": "ready", "snapshot_id": "asset-view:v1:1",
              "captured_at":"2001-01-01T15:00:00+00:00", "portfolio_id":7, "data_quality":{},
              "views":{"get_manual_wealth_items":{"items":[]}}}
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE wealth_snapshots(id INTEGER, portfolio_id INTEGER, analysis_request_id TEXT, payload_json TEXT)")
        conn.execute("INSERT INTO wealth_snapshots VALUES(1,7,'TEST_ONLY',?)", (json.dumps(source),))
    db.chmod(0o400)
    config = tmp_path/"e-read.json"
    config.write_text(json.dumps({"database_path":str(db), "portfolio_id":7})); config.chmod(0o600)
    e1 = ThesisStore(tmp_path/"e-private"/"research.sqlite", 7)
    e1.init()
    migrate_portfolio_governance(e1)
    cfg = settings(e1.path, None)
    cfg.prepare_config = None
    cfg.e1_enable_writes = False
    cfg.real_config = str(config)
    before = (db.read_bytes(), policy.path.read_bytes())
    bound = {"snapshot_id":source["snapshot_id"], "snapshot_sha256":digest(source),
             "policy_bundle_sha256":context(7)["policy_reference"]["bundle_sha256"]}
    at = datetime.now(timezone.utc)
    scenario = {**bound,"paths":{"A":[{"label":"S1","actions":[{
        "kind":"TRANSFER_CASH","action_id":"stalled","cash_ref":"position:1","amount":"100","fee":"0",
        "outcome":"FAILED","assumption":"TEST_ONLY",
        "destination_account":"account_fixture","destination_currency":"CNY","destination_per_source":"1",
    }]}]}}
    proposal = {**bound, "bundle_id":"e-mcp-demo", "request_id":"e-mcp-once","expected_revision":0, "scenario":scenario,
                "selected_path":"A","items":[{"item_id":"mvp","kind":"PLANNED_TRANSITION_HOLD","reason":"Test research",
                 "stage_index":1,"review_due_at":(at+timedelta(days=1)).isoformat(),
                 "expires_at":(at+timedelta(days=2)).isoformat(),"revoke_when":"If facts change"}]}

    async def run():
        async with Client(create_server(cfg), mode="legacy") as client:
            assert "commit_portfolio_review_decision" not in {tool.name for tool in (await client.list_tools()).tools}
        monkeypatch.setenv("WEALTHPILOT_E1_PORTFOLIO_MODE", "ISOLATED")
        async with Client(create_server(cfg), mode="legacy") as client:
            tools = {tool.name:tool for tool in (await client.list_tools()).tools}
            assert tools["preview_portfolio_review_decision"].annotations.read_only_hint is True
            assert tools["commit_portfolio_review_decision"].annotations.read_only_hint is False
            assert "commit_e1_record" not in tools

            async def call(name, arguments):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.content
                return result.structured_content or json.loads(result.content[0].text)

            p = await call("preview_portfolio_review_decision", {"request":proposal})
            saved = await call("commit_portfolio_review_decision", {"request":{
                **{key:p[key] for key in ("preview_token", "preview_fingerprint", "request_id")},
                "selected_item_ids":["mvp"],"confirmed":True,"confirmation":"保存这次组合决定"}})
            assert saved["record"]["decisions"][0]["disposition_state"] == "RESEARCH_DECISION_WITH_ASSUMPTIONS"
            readback = await call("get_portfolio_review_followups", {"request":{"bundle_id":"e-mcp-demo","revision":1}})
            archive = readback["records"][0]["evidence_archive"]
            archived_input = archive["scenario"]["evidence_archive"]["normalized_input"]
            assert archived_input["paths"] == scenario["paths"]
            assert all(archived_input[key] == value for key, value in bound.items())
            assert not saved["execution_authorized"] and not readback["risk_events"]

            # Publish a second TEST_ONLY receipt after the executed E fixture
            # confirmation. The F tool reads through the actual read-only IPC.
            latest = {**source,"snapshot_id":"asset-view:v1:2","captured_at":datetime.now(timezone.utc).isoformat()}
            db.chmod(0o600)
            with sqlite3.connect(db) as connection:
                connection.execute("INSERT INTO wealth_snapshots VALUES(2,7,'TEST_ONLY',?)", (json.dumps(latest),))
            db.chmod(0o400)
            before_f = (db.read_bytes(), e1.path.read_bytes())
            req = {"snapshot_id":latest["snapshot_id"],"snapshot_sha256":digest(latest)}
            reviewed = await call("get_portfolio_review_followups", {"reconciliation":req})
            assert reviewed["decision_revision_ref"] == "e-mcp-demo:1"
            assert reviewed["checkpoints"][0]["observation_status"] == "COVERAGE_UNKNOWN"
            assert reviewed["checkpoints"][0]["actions"][0]["execution"]["status"] == "EVIDENCE_PENDING"
            assert await call("get_portfolio_review_followups", {"reconciliation":req}) == reviewed
            assert before_f == (db.read_bytes(), e1.path.read_bytes())

        config.write_text(json.dumps({"database_path":str(db),"portfolio_id":8}))
        async with Client(create_server(cfg), mode="legacy") as client:
            wrong = await client.call_tool("get_portfolio_review_followups", {"source":bound})
            assert wrong.is_error and "E1_PORTFOLIO_SOURCE_SCOPE_MISMATCH" in str(wrong.content)

    asyncio.run(run())
    assert policy.path.read_bytes() == before[1]


def test_ef_production_mcp_uses_private_read_and_never_registers_confirmation(tmp_path, monkeypatch):
    from backend.services.investment_thesis.portfolio_store import migrate_portfolio_governance

    e1 = ThesisStore(tmp_path / "e1-private" / "e1.sqlite", 7)
    e1.init()
    migrate_portfolio_governance(e1)
    cfg = settings(e1.path, None)
    real_config = tmp_path / "fixture-real-config.json"
    real_config.write_text(json.dumps({"portfolio_id": 7, "database_path": "test-db", "database_contract_path": "fixture"}))
    cfg.real_config = str(real_config)
    from app import shared_sqlite
    monkeypatch.setattr(shared_sqlite, "verify", lambda path, contract: {"portfolio_id": 7})
    cfg.prepare_config = None
    cfg.e1_enable_writes = False
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "false")
    monkeypatch.setenv("WEALTHPILOT_E1_PORTFOLIO_MODE", "PRODUCTION")
    before = e1.path.read_bytes()

    async def run():
        for access in (None, "READ", "PREVIEW", "CONFIRM"):
            if access is None:
                monkeypatch.delenv("WEALTHPILOT_E1_PORTFOLIO_ACCESS", raising=False)
            else:
                monkeypatch.setenv("WEALTHPILOT_E1_PORTFOLIO_ACCESS", access)
            async with Client(create_server(cfg), mode="legacy") as client:
                tools = {tool.name for tool in (await client.list_tools()).tools}
                assert "get_investment_thesis" in tools and "get_investment_reviews" in tools
                assert ("get_portfolio_review_followups" in tools) == bool(access)
                assert ("preview_portfolio_review_decision" in tools) == (access in {"PREVIEW", "CONFIRM"})
                assert "commit_portfolio_review_decision" not in tools
                if access:
                    result = await client.call_tool("get_portfolio_review_followups", {})
                    assert not result.is_error
                    payload = result.structured_content or json.loads(result.content[0].text)
                    assert payload["records"] == [] and payload["execution_authorized"] is False

    asyncio.run(run())
    assert e1.path.read_bytes() == before


def test_current_cdef_through_live_mcp_protocol(tmp_path, monkeypatch):
    from copy import deepcopy
    from datetime import datetime, timedelta, timezone

    from app.asset_views import cache_root
    from backend.services.investment_thesis.portfolio_sources import binding
    from backend.services.investment_thesis.portfolio_store import migrate_portfolio_governance
    from backend.services.investment_thesis.transition_receipts import recall
    from tests.test_investment_thesis import sample
    # Business fixture creation runs in the real backend environment, separate from the MCP server.
    import subprocess

    subprocess.run([os.environ["WP_BUSINESS_PYTHON"], "-c", """
from pathlib import Path
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import sys
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.models import Position
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import published_positions
from tests.test_analysis_skills import analysis_db
from tests.test_policy_colocated import bind_contract
from backend.services.investment_policy.store import SCHEMA
from tests.test_policy_fast_release_v11 import CODE, SCOPE, preview_content, registered_candidate, registered_sources, run, sources_for

root = Path(sys.argv[1])
with pytest.MonkeyPatch.context() as env:
    root.chmod(0o700)
    database = analysis_db.__wrapped__(root, env)
    at = datetime.now(timezone.utc)
    with Session(create_engine("sqlite:///" + str(database))) as db:
        position = db.get(Position, 1)
        position.broker, position.broker_account_id, position.sync_source = "tiger", "TEST_ONLY", "api"
        position.ticker, position.symbol = "600519", "600519:SH"
        position.currency, position.original_currency = "CNY", "CNY"
        position.vehicle_type, position.economic_asset_class = "COMMON_STOCK", "EQUITY"
        position.classification_verification_status = "VERIFIED"
        position.classification_source, position.classification_version = "TEST_ONLY", "canonical-v1"
        run_record = PositionSnapshotRun(portfolio_id=7, broker="tiger", account_id="TEST_ONLY",
            sync_source="api", started_at=at - timedelta(hours=1), finished_at=at - timedelta(hours=1), status="success")
        db.add(run_record)
        db.flush()
        db.expire_all()
        run_record.context_json = json.dumps(dict(quality="current", complete=True, issues=[],
            positions_as_of=at.isoformat(), price_as_of=at.isoformat(),
            published_positions=published_positions(db, run_record)))
        db.commit()
    database.chmod(0o600)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.executescript(SCHEMA)
    contract = root / "analysis-contract.json"
    bind_contract(database, contract)
    evidence = registered_candidate(root, env, (database, contract, root))
    sources = registered_sources(*sources_for(evidence[0]))
    draft = preview_content(evidence[0], SCOPE, sources, code_sha=CODE)
    run(evidence, root, draft, sources)
""", str(tmp_path)], check=True, timeout=60)
    analysis_db = tmp_path / "analysis.db"
    monkeypatch.setenv("WEALTHPILOT_POLICY_DB_PATH", str(analysis_db))
    monkeypatch.setenv("WEALTHPILOT_POLICY_SCOPE", "portfolio:7")
    monkeypatch.setenv("WEALTHPILOT_POLICY_SHARED_CONTRACT", str(tmp_path / "analysis-contract.json"))
    cache = tmp_path / "private-cache"
    monkeypatch.setenv("WEALTHPILOT_ANALYSIS_CACHE_DIR", str(cache))
    monkeypatch.setenv("WEALTHPILOT_E1_PORTFOLIO_MODE", "ISOLATED")
    e1 = ThesisStore(tmp_path / "private-e1" / "research.sqlite", 7)
    e1.init()
    thesis = e1.save(sample("meituan-v1"), 0, "current-test-thesis")
    migrate_portfolio_governance(e1)
    config = tmp_path / "read.json"
    analysis_contract = tmp_path / "analysis-contract.json"
    config.write_text(json.dumps({"database_path": str(analysis_db), "portfolio_id": 7,
                                  "database_contract_path": str(analysis_contract)}))
    config.chmod(0o600)
    cfg = settings(e1.path, None)
    cfg.prepare_config = None
    cfg.e1_enable_writes = False
    cfg.real_config = str(config)
    before = analysis_db.read_bytes(), e1.path.read_bytes()
    policy_reference = context(7)["policy_reference"]
    paths = {path: [{"label": "S1", "actions": [
        {"kind": "SELL_TO_CASH", "action_id": "sale", "position_ref": "position:1", "amount": "1",
         "fee": "0", "outcome": outcome, "assumption": "TEST_ONLY"}
    ]}] for path, outcome in (("A", "APPLIED"), ("B", "FAILED"))}
    now = datetime.now(timezone.utc)
    proposal = {"bundle_id": "current-mcp", "request_id": "current-mcp-1", "expected_revision": 0,
                "items": [{"item_id": "plan", "kind": "PLANNED_TRANSITION_HOLD", "reason": "TEST_ONLY",
                           "stage_index": 1, "review_due_at": (now+timedelta(days=1)).isoformat(),
                           "expires_at": (now+timedelta(days=2)).isoformat(), "revoke_when": "Facts change"}]}

    async def run_protocol():
        async with Client(create_server(cfg), mode="legacy") as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert "prepare_asset_analysis" not in tools

            async def call(name, arguments):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.content
                return result.structured_content or json.loads(result.content[0].text)

            allocation = await call("review_portfolio", {"request": {"question": "查看当前组合配置"}})
            assert allocation["snapshot_id"] is None
            assert allocation["evidence"]["allocation"]["denominator_qualified"]
            risk = await call("get_investment_policy_context", {"scope": "risk"})
            assert risk["concentration"]["status"] in {"DIAGNOSTIC", "CONDITIONAL_RISK"}, risk
            assert "REGISTERED_INVENTORY_VIEW_UNAVAILABLE" not in risk["risk_diagnostic"]["asset_issues"]
            simulation = await call("simulate_portfolio_transition", {"request": {"paths": paths}})
            assert simulation["source_mode"] == "CURRENT"
            assert simulation["paths"]["A"][0]["investment_assets_cny"] == allocation["evidence"]["allocation"]["denominator_cny"]
            assert simulation["paths"]["A"][0] == simulation["paths"]["B"][0]
            research_sale = simulation["paths"]["A"][1]["actions"][0]["holding_basis"]
            assert research_sale["basis"] == "LAST_SUCCESSFUL_STORED_HOLDING"
            assert datetime.fromisoformat(research_sale["account_synced_at"]) < now - timedelta(minutes=5)
            assert research_sale["actual_availability_verified"] is False
            assert not simulation["execution_authorized"]
            assert simulation["paths"]["B"][1]["actions"][0]["blocked_reason"] == "SCENARIO_ACTION_FAILED"
            invalid_buy = deepcopy(paths)
            invalid_buy["A"][0]["actions"].append({
                "kind": "BUY_WITH_CASH", "action_id": "buy", "cash_ref": "action:sale",
                "symbol": "GLDM:US", "amount": "1", "fee": "0", "outcome": "APPLIED", "assumption": "TEST_ONLY",
            })
            rejected_currency = await client.call_tool(
                "simulate_portfolio_transition", {"request": {"paths": invalid_buy}})
            assert rejected_currency.is_error
            assert "SCENARIO_BUY_CURRENCY_UNSUPPORTED" in str(rejected_currency.content)
            approved = {**proposal, "analysis_ref": simulation["analysis_ref"], "selected_path": "A"}
            await call("preview_portfolio_review_decision", {"request": approved})
            independent = {**proposal, "request_id": "separate",
                "items": [{k: v for k, v in proposal["items"][0].items() if k != "stage_index"}
                          | {"kind": "CONDITIONAL_HOLD", "research": [
                              {"thesis_id": thesis["thesis_id"], "revision": 1, "sha256": thesis["sha256"]}]}]}
            await call("preview_portfolio_review_decision", {"request": independent})
            empty = await call("get_portfolio_review_followups", {"reconciliation": {}})
            assert empty["decision_state"] == "NO_REVIEW_OBJECT"
            assert before == (analysis_db.read_bytes(), e1.path.read_bytes())
            mismatch = await client.call_tool("preview_portfolio_review_decision",
                {"request": {**approved, "analysis_ref": "f" * 64}})
            assert mismatch.is_error and "INVALID_REANALYZE" in str(mismatch.content)
            rejected = await client.call_tool("simulate_portfolio_transition",
                {"request": {"paths": paths, "snapshot_id": "asset-view:v1:1"}})
            assert rejected.is_error
            spoofed = await client.call_tool("simulate_portfolio_transition",
                {"request": {"paths": paths, "positions": [{"market_value_cny": 1}]}})
            assert spoofed.is_error
            source = recall(simulation["analysis_ref"], 7)
            rows = source["snapshot"]["data_quality"]["security_inputs"]
            rows[0]["market_valuation"] = {"source": "TEST_ONLY", "price": "100", "price_as_of": "2026-12-02",
                                            "fx_rate_to_cny": "7", "fetched_at": "2026-12-02T15:00:00Z"}
            reread = deepcopy(source)
            observation = reread["snapshot"]["data_quality"]["security_inputs"][0]["market_valuation"]
            observation["fetched_at"] = "2026-12-02T15:01:00Z"
            assert binding(source) == binding(reread)
            for field, change in (("price", "101"), ("price_as_of", "2026-12-01"), ("fx_rate_to_cny", "7.1")):
                previous = observation[field]
                observation[field] = change
                assert binding(source) != binding(reread)
                observation[field] = previous

            # The same receipt crosses into the private Web process, where the real
            # access and same-origin guards control confirmation.
            subprocess.run([cfg.business_python, "-c", """
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import database
from backend.api import portfolio_governance
from backend.services.investment_policy import runtime

approved, paths = json.load(sys.stdin)
root = Path(sys.argv[1])
prefix = "/api/allocation"
original_resolve = runtime.resolve

def production_release(portfolio_id):
    value = original_resolve(portfolio_id)
    return {**value, "release": {**value["release"], "synthetic": False, "environment": "PRODUCTION"}}

with pytest.MonkeyPatch.context() as env:
    env.setenv("WEALTHPILOT_E1_PORTFOLIO_MODE", "PRODUCTION")
    env.setenv("PUBLIC_DEMO_MODE", "false")
    env.setenv("WEALTHPILOT_E1_PORTFOLIO_ACCESS", "CONFIRM")
    env.setenv("WEALTHPILOT_E1_DB_PATH", str(root / "private-e1" / "research.sqlite"))
    env.setenv("WEALTHPILOT_SQLITE_CONTRACT", str(root / "analysis-contract.json"))
    env.setattr(database, "DB_PATH", root / "analysis.db")
    # Admit only the signed isolated policy fixture as a stand-in for production release provenance.
    env.setattr(runtime, "resolve", production_release)
    app = FastAPI()
    app.state.portfolio_governance_scope = 7
    app.include_router(portfolio_governance.router, prefix=prefix)
    with TestClient(app) as client:
        route = prefix + "/governance"
        local = {"origin": "http://testserver"}
        def preview(request):
            response = client.post(route + "/preview", json=request)
            assert response.status_code == 200, response.text
            return response.json()
        def confirmation(value):
            return {**{key: value[key] for key in ("preview_token", "preview_fingerprint", "request_id")},
                    "selected_item_ids": ["plan"], "confirmed": True, "confirmation": "保存这次组合决定"}

        reviewed = confirmation(preview(approved))
        assert client.post(route + "/commit", json=reviewed).status_code == 403
        assert client.post(route + "/commit", json={**reviewed, "confirmed": False}, headers=local).status_code == 409
        saved = client.post(route + "/commit", json=reviewed, headers=local)
        assert saved.status_code == 200, saved.text
        assert client.post(route + "/commit", json=reviewed, headers=local).json() == saved.json()
        record = client.get(route, params={"bundle_id": "current-mcp", "revision": 1}).json()["records"][0]
        assert record["evidence_archive"]["scenario"]["paths"] == paths
        assert record["evidence_archive"]["snapshot"]["snapshot_id"] == "current-observation"

        stale = confirmation(preview({**approved, "request_id": "stale-preview", "bundle_id": "stale-bundle"}))
        with closing(sqlite3.connect(database.DB_PATH)) as db:
            db.execute("UPDATE positions SET market_value_cny=11000 WHERE id=1")
            db.commit()
        blocked = client.post(route + "/commit", json=stale, headers=local)
        assert blocked.status_code == 409 and blocked.json()["detail"] == "E1_PORTFOLIO_SOURCE_CHANGED_REPREVIEW"
""", str(tmp_path)], input=json.dumps([approved, simulation["paths"]]), text=True, check=True, timeout=60)
            changed = await client.call_tool("preview_portfolio_review_decision",
                {"request": {**approved, "request_id": "current-mcp-after-change"}})
            assert changed.is_error and "SOURCE_CHANGED_REPREVIEW" in str(changed.content)
            actual = await call("get_portfolio_review_followups", {"reconciliation": {}})
            assert actual["decision_revision_ref"] == "current-mcp:1"
            assert actual["checkpoints"][0]["actions"][0]["execution"]["status"] == "EVIDENCE_PENDING"
            receipt = cache_root() / f"portfolio-transition-{simulation['analysis_ref']}.json"
            info = receipt.stat()
            os.utime(receipt, (info.st_atime, info.st_mtime - 301))
            expired = await client.call_tool("preview_portfolio_review_decision", {"request": approved})
            assert expired.is_error and "INVALID_REANALYZE" in str(expired.content)
            os.utime(receipt, ns=(info.st_atime_ns, info.st_mtime_ns))
            receipt.write_bytes(receipt.read_bytes() + b" ")
            tampered = await client.call_tool("preview_portfolio_review_decision", {"request": approved})
            assert tampered.is_error and "INVALID_REANALYZE" in str(tampered.content)
        assert context(7)["policy_reference"] == policy_reference

    asyncio.run(run_protocol())


def test_s7_readonly_actual_mcp(request, monkeypatch):
    from tests import test_policy_integration as policies
    sample = policies.POLICY.decode().replace("AAA／BBB／CCC", "QQQ／VOO／SPMO").replace(
        "20%／60%／20%", "50%／30%／20%")
    monkeypatch.setattr(policies, "POLICY", sample.encode())
    active = request.getfixturevalue("active")

    def forbidden(*args, **kwargs):
        raise AssertionError("S7 cannot invoke a Worker")

    monkeypatch.setattr(BusinessClient, 'call', forbidden)
    before = active[0].path.read_bytes()

    async def run():
        server = create_server(SimpleNamespace(real_config='not-opened',portfolio_id=7,web_base_url=''))
        name = "evaluate_rebalance_budget"
        assert name in server.instructions
        async with Client(server, mode="legacy") as c:
            tool = next(t for t in (await c.list_tools()).tools if t.name == name)
            assert tool.annotations.read_only_hint and not tool.annotations.destructive_hint
            assert not tool.annotations.open_world_hint and tool.annotations.idempotent_hint
            assert set(tool.input_schema["properties"]) == {"request"}
            req = dict(scope="us_equity_etf", currency="USD", values=dict(QQQ=56000, VOO=26000, SPMO=18000),
                       fee_rate="0.0005", budget=1000, band="0.03", consider_sales=True)
            r = await c.call_tool(name, {"request": req})
            assert not r.is_error
            value = r.structured_content or json.loads(r.content[0].text)
            assert not value["execution_authorized"] and value["available"] is None
            assert value["continuous"]["minimum"]["sell"].startswith("2471.57")
            assert value["policy_reference"] == context(7)["policy_reference"]
            light = req | dict(values=dict(QQQ=52000, VOO=29000, SPMO=19000))
            small = await c.call_tool(name, {"request": light})
            assert (small.structured_content or json.loads(small.content[0].text))["exact"]["required"] == "4002"
            lots = req | dict(values=dict(QQQ=0, VOO=0, SPMO=0), consider_sales=False,
                              quotes=dict(VOO=dict(price=250, fee=1, lot=1), SPMO=dict(price=120, fee=1, lot=1)))
            for split, remainder in [(520, "138"), (501, "18")]:
                case = lots | dict(allocation=dict(VOO=split, SPMO=1000-split))
                res = await c.call_tool(name, {"request": case})
                assert (res.structured_content or json.loads(res.content[0].text))["fixed_fee_units"]["user"]["remaining"] == remainder
            for spoof in (dict(targets={}), dict(portfolio_id=8), dict(scope="portfolio")):
                assert (await c.call_tool(name, {"request": req | spoof})).is_error

    asyncio.run(run())
    assert before == active[0].path.read_bytes()
