"""Independent MCP runtime exercises business subprocesses on a marked synthetic DB."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen
from urllib.error import HTTPError

import jsonschema
from mcp import Client
import pytest

ROOT = Path(__file__).resolve().parents[2]
BUSINESS = os.environ['WP_BUSINESS_PYTHON']


def test_worker_receives_operator_model_policy_without_broker_or_key_inheritance(monkeypatch):
    import io
    from types import SimpleNamespace
    from pocs.chatgpt_skills import server
    from pocs.chatgpt_skills.worker import MODEL_ENV_KEYS
    seen={}
    policy={key:"fixture-policy" for key in MODEL_ENV_KEYS}
    for key,value in policy.items():monkeypatch.setenv(key,value)
    monkeypatch.setenv("WEALTHPILOT_OPENAI_API_KEY","PRIVATE_SENTINEL")
    monkeypatch.setenv("ENABLE_IBKR_LIVE_TRADING","true")
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR","operator-public-vocabulary-cache")
    child=SimpleNamespace(stdin=io.StringIO(),stdout=io.StringIO('{"ok":true,"result":{"fixture":true}}\n'))
    def spawn(*args,**kwargs):seen.update(kwargs);return child
    monkeypatch.setattr(server.subprocess,"Popen",spawn)
    monkeypatch.setattr(server.select,"select",lambda *args:([child.stdout],[],[]))
    client=server.BusinessClient(SimpleNamespace(business_python=BUSINESS,portfolio_id=7,
        real_config=None,mock_database="synthetic-not-opened",analysis_env_file=None))
    assert client.call("get_wealth_overview",{})=={"fixture":True}
    assert {key:seen["env"][key] for key in MODEL_ENV_KEYS}==policy
    assert "WEALTHPILOT_OPENAI_API_KEY" not in seen["env"]
    assert seen['env']['TIKTOKEN_CACHE_DIR']=='operator-public-vocabulary-cache'
    assert seen["env"]["ENABLE_IBKR_LIVE_TRADING"]=="false" and seen["env"]["BROKER_MODE"]=="mock"


@pytest.fixture
def endpoint(tmp_path):
    db=tmp_path/'synthetic.db'
    env={k:os.environ[k] for k in ('PATH','HOME','LANG','TMPDIR') if k in os.environ}
    env.update(PYTHON_DOTENV_DISABLED='1',WEALTHPILOT_DB_PATH=str(db),PUBLIC_DEMO_MODE='true',
               DEMO_ACCESS_PASSWORD='synthetic-fixture',BROKER_MODE='mock',DEMO_ALLOW_MARKET_DATA='false')
    subprocess.run([BUSINESS,str(ROOT/'pocs/chatgpt_skills/worker.py'),'--init-mock',str(db),'--portfolio-id','7'],
                   env=env,cwd=ROOT,check=True,capture_output=True)
    seed="""from app.models import Position,get_session
s=get_session();s.add(Position(portfolio_id=7,name='Synthetic asset',ticker='AAPL',symbol='AAPL:US',platform='fixture',currency='USD',asset_class='股票',segment='投资',market_value_cny=10000,quantity=100));s.commit();s.close()
"""
    subprocess.run([BUSINESS,'-c',seed],env=env,cwd=ROOT,check=True,capture_output=True)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    log=tempfile.TemporaryFile()
    process=subprocess.Popen([sys.executable,str(ROOT/'pocs/chatgpt_skills/server.py'),'--port',str(port),
                              '--web-base-url','https://mini.example.ts.net',
                              '--business-python',BUSINESS,'--mock-database',str(db),'--portfolio-id','7'],
                             cwd=ROOT,env=env,stdout=log,stderr=log)
    endpoint=f'http://127.0.0.1:{port}/mcp'
    try:
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            if process.poll() is not None:
                log.seek(0);raise AssertionError(log.read().decode()[-3000:])
            try:urlopen(endpoint,timeout=.2)
            except HTTPError:break
            except OSError:time.sleep(.05)
        else:raise AssertionError('server did not start')
        yield endpoint
    finally:
        process.terminate()
        try:process.wait(timeout=8)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=3)
        log.close()


def test_market_quote_is_readonly_and_never_uses_seed_in_fixture_mode(endpoint, tmp_path):
    async def run():
        db = tmp_path / "synthetic.db"
        before = hashlib.sha256(db.read_bytes()).digest()
        async with Client(endpoint, mode="legacy") as client:
            result = await client.call_tool("get_market_quote", {"symbols": ["AAPL:US", "BTCUSDT"]})
            assert not result.is_error
            value = result.structured_content or json.loads(result.content[0].text)
            assert value["status"] == "UNAVAILABLE"
            assert all(row["reasons"] == ["MARKET_DATA_DISABLED"] for row in value["quotes"])
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            quote = tools["get_market_quote"]
            session = quote.input_schema["properties"]["session"]
            assert session["default"] == "regular" and set(session["enum"]) == {"regular", "current"}
            assert quote.annotations.read_only_hint and quote.annotations.open_world_hint
            current = await client.call_tool("get_market_quote", {"symbols": ["AAPL:US"], "session": "current"})
            assert not current.is_error
            view = current.structured_content or json.loads(current.content[0].text)
            assert view["quotes"][0]["current_session_available"] is False
            assert view["quotes"][0]["reasons"] == ["MARKET_DATA_DISABLED"]
            invalid_session = await client.call_tool("get_market_quote", {"symbols": ["AAPL:US"], "session": "overnight"})
            assert invalid_session.is_error
            kline = tools["get_market_kline"]
            props = kline.input_schema["properties"]
            assert (props["count"]["default"], props["count"]["minimum"], props["count"]["maximum"]) == (100, 1, 500)
            assert "even inside an explicit date range" in props["count"]["description"]
            assert "Supply end too" in props["start"]["description"]
            assert "Supply start too" in props["end"]["description"]
            assert "complete_range_verified=false alone does not prove a gap" in kline.description
            candles = await client.call_tool("get_market_kline", {"symbol": "AAPL:US", "period": "1d"})
            assert not candles.is_error
            view = candles.structured_content or json.loads(candles.content[0].text)
            assert view["reasons"] == ["MARKET_DATA_DISABLED"]
            fundamentals = tools["get_market_data"]
            assert fundamentals.annotations.read_only_hint and fundamentals.annotations.open_world_hint
            assert len(fundamentals.input_schema["properties"]["data_type"]["enum"]) == 7
            disabled = await client.call_tool("get_market_data", {"data_type": "company_overview", "symbols": ["AAPL:US"]})
            assert not disabled.is_error
            data = disabled.structured_content or json.loads(disabled.content[0].text)
            assert data["results"][0]["reasons"] == ["MARKET_DATA_DISABLED"]
            for params in ({"period": "annual"}, {"url": "https://example.test"}, {"apikey": "placeholder"}):
                invalid_data = await client.call_tool("get_market_data", {
                    "data_type": "company_overview", "symbols": ["AAPL:US"], "parameters": params,
                })
                assert invalid_data.is_error
            wrong_period = await client.call_tool("get_market_kline", {"symbol": "AAPL:US", "period": "2m"})
            assert wrong_period.is_error
            invalid = await client.call_tool("get_market_quote", {"symbols": ["AAPL:US"] * 21})
            assert invalid.is_error
        assert hashlib.sha256(db.read_bytes()).digest() == before

    asyncio.run(run())


def test_link_tool_never_persists_a_draft(endpoint, tmp_path):
    async def run():
        before=hashlib.sha256((tmp_path/'synthetic.db').read_bytes()).hexdigest()
        async with Client(endpoint,mode='legacy') as client:
            result=await client.call_tool('prepare_trade_confirmation_link', {'order': {
                'symbol':'NVDA:US','side':'BUY','quantity':10,'order_type':'LIMIT',
                'limit_price':'180','currency':'USD'}})
            assert not result.is_error, result.content
            value=result.structured_content
            assert value['url'].startswith('https://mini.example.ts.net/#/action?')
            assert value['draft_created'] is False and value['order_submitted'] is False
        assert hashlib.sha256((tmp_path/'synthetic.db').read_bytes()).hexdigest()==before
    asyncio.run(run())


def test_ib01_budget_link_is_pure_and_exposes_verified_identity(endpoint, tmp_path):
    async def run():
        before=hashlib.sha256((tmp_path/'synthetic.db').read_bytes()).hexdigest()
        async with Client(endpoint,mode='legacy') as client:
            result=await client.call_tool('prepare_trade_confirmation_link', {'order': {
                'broker':'IBKR','symbol':'IB01:UK','side':'BUY','order_type':'LIMIT',
                'target_amount':'4000','currency':'USD'}})
            assert not result.is_error,result.content
            value=result.structured_content
            assert value['instrument']['con_id']==354802220
            assert value['execution_path']=='ibkr_batch'
            assert value['order']['symbol']=='IB01:LSE'
            assert value['order']['target_amount']=='4000'
            assert value['draft_created'] is False and value['order_submitted'] is False
        assert hashlib.sha256((tmp_path/'synthetic.db').read_bytes()).hexdigest()==before
    asyncio.run(run())


def test_real_endpoint_preserves_seven_tools_and_adds_readonly_trade_sync_query():
    from types import SimpleNamespace
    from pocs.chatgpt_skills.server import create_server
    async def run():
        server=create_server(SimpleNamespace(real_config='not-opened',web_base_url='https://mini.example.ts.net'))
        async with Client(server,mode='legacy') as client:
            tools=(await client.list_tools()).tools
            assert {t.name for t in tools} - {'get_investment_performance'} == {'get_wealth_overview','get_retirement_overview','get_manual_wealth_items','get_investment_details','evaluate_execution_plan','prepare_trade_confirmation_link','analyze_position','review_portfolio','analyze_performance','get_trade_and_sync_status','get_trade_history','get_instrument_tradability','get_market_quote','get_market_kline','get_market_data','start_position_analysis','get_position_analysis_result','save_research_evaluation','query_research_evaluations','save_research_feedback','export_research_evaluations'}
            assert all(t.annotations.read_only_hint for t in tools if t.name not in {'save_research_evaluation','save_research_feedback','start_position_analysis'})
    asyncio.run(run())


def test_consumption_tools_are_opt_in_and_reuse_private_bridge(monkeypatch):
    from types import SimpleNamespace
    from pocs.chatgpt_skills import consumption
    from pocs.chatgpt_skills.server import create_server

    requests = []

    def call(path, body=None, *, base=None):
        requests.append((base, path, body))
        return {"state": "TEST"}

    monkeypatch.setenv("WEALTHPILOT_CONSUMPTION_MCP_BRIDGE_FILE", "synthetic")
    monkeypatch.setattr(consumption, "PrepareClient", lambda _: SimpleNamespace(
        base="http://127.0.0.1:8000/api/asset-analysis", _call=call,
    ))

    async def run():
        server = create_server(SimpleNamespace(real_config="not-opened", web_base_url="https://mini.example.ts.net"))
        async with Client(server, mode="legacy") as client:
            tools = {tool.name: tool.annotations.read_only_hint for tool in (await client.list_tools()).tools
                     if "consumption" in tool.name}
            assert tools == {
                "start_consumption_sync": False, "get_consumption_status": True,
                "get_consumption_statistics": True, "list_consumption_details": True,
            }
            invalid = await client.call_tool("start_consumption_sync", {
                "request": {"request_id": "sample-request-00001", "confirmed": False},
            })
            assert invalid.is_error and requests == []
            for name, args in (
                ("get_consumption_status", {}),
                ("get_consumption_statistics", {"query": {}}),
                ("list_consumption_details", {"query": {"view": "candidates"}}),
                ("start_consumption_sync", {"request": {"request_id": "sample-request-00001", "confirmed": True}}),
                ("get_consumption_status", {"run_id": "sample-request-00001"}),
            ):
                assert not (await client.call_tool(name, args)).is_error
            assert {base for base, _, _ in requests} == {"http://127.0.0.1:8000/api/internal/consumption"}
            assert [path for _, path, _ in requests] == ["/quality", "/statistics", "/details", "/sync", "/runs/sample-request-00001"]

    asyncio.run(run())


def test_partial_valuation_roundtrip_preserves_opaque_ref_and_overview_privacy(monkeypatch):
    """Validate structured output as well as text; no provider, credentials or live DB."""
    from types import SimpleNamespace
    from pocs.chatgpt_skills.server import create_server, BusinessClient

    ref = "account_" + "d"*20
    gaps = [{"asset": "PRIVATE_SAMPLE", "account_ref": ref, "market_value_cny": None}]
    scope = "STORED_KNOWN_AND_LAST_GOOD_SUBTOTAL"

    def call(self, operation, arguments):
        common = dict(synthetic=True, status="partial", issues=["BINANCE_UNVALUED_ASSETS"],
                      valuation_complete=False, valuation_scope=scope, unvalued_assets=gaps,
                      queried_at="2026-01-01T00:00:00+00:00", scope="synthetic")
        if operation == "get_wealth_overview":
            return dict(common, schema_version="poc02.wealth-overview.v1", currency="CNY", amount_unit="minor",
                        minor_unit_scale=2, total_assets_minor=12, total_liabilities_minor=0, net_worth_minor=12,
                        data_updated_date=None, oldest_component_date=None, sources={}, notice="synthetic")
        assert operation == "get_investment_details" and arguments["account_ref"] in (None, ref)
        return dict(common, accounts=[{"account_ref": ref}], items=[], portfolio_summary=dict(unvalued_assets=gaps))

    monkeypatch.setattr(BusinessClient, "call", call)

    async def run():
        server = create_server(SimpleNamespace(real_config="not-opened", web_base_url="https://mini.example.invalid"))
        async with Client(server, mode="legacy") as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            for name, args in (("get_investment_details", {}), ("get_investment_details", {"account_ref": ref}),
                               ("get_wealth_overview", {"snapshot_id": "fixture"})):
                result = await client.call_tool(name, args)
                assert not result.is_error
                payload = result.structured_content
                jsonschema.validate(payload, tools[name].output_schema)
                assert payload["valuation_complete"] is False and payload["valuation_scope"] == scope
                if name == "get_wealth_overview":
                    assert "unvalued_assets" not in payload and "PRIVATE_SAMPLE" not in str(result.content)
                else:
                    assert payload["unvalued_assets"] == gaps and payload["accounts"][0]["account_ref"] == ref
    asyncio.run(run())


def test_analysis_discovery_and_calls_keep_nonblank_validation_without_regex(monkeypatch):
    """Live tools/list + call over the MCP runtime, no business/provider I/O."""
    from types import SimpleNamespace
    from pocs.chatgpt_skills.server import create_server, BusinessClient
    calls = []
    def original_business_contract(self, operation, arguments):
        calls.append((operation, arguments))
        return dict(synthetic=True,scenario=operation,status='partial',issues=['SYNTHETIC_ONLY'],
            queried_at='2026-10-20T00:00:00+00:00',conclusion=arguments['question'])
    monkeypatch.setattr(BusinessClient, 'call', original_business_contract)
    async def run():
        server = create_server(SimpleNamespace(real_config='not-opened',web_base_url='https://mini.example.ts.net'))
        async with Client(server,mode='legacy') as client:
            tools = {t.name:t for t in (await client.list_tools()).tools}
            assert len(set(tools) - {'get_investment_performance'}) == 21 and all(t.annotations.read_only_hint for name,t in tools.items() if name not in {'save_research_evaluation','save_research_feedback','start_position_analysis'})
            start = tools['start_position_analysis']
            assert start.annotations.read_only_hint is False
            assert start.annotations.destructive_hint is False and start.annotations.idempotent_hint is True
            assert 'persists private job receipts' in start.description
            get = tools['get_position_analysis_result']
            assert get.annotations.read_only_hint is True and get.annotations.open_world_hint is False
            assert 'reconcile the same private job receipt' in get.description
            assert 'saving an AI initial evaluation requires separate user authorization' in get.description
            assert all('paid models' in tools[name].description for name in
                       ('analyze_position', 'review_portfolio', 'analyze_performance'))
            for name in ('review_portfolio','analyze_position','analyze_performance'):
                schema = tools[name].input_schema
                # Resolve through JSON Schema, not a handwritten mirror of it.
                for question in ('请重新评估我的投资组合', 'Review my portfolio allocation'):
                    arguments = {'request':{'question':question,'analysis_scope':'net_worth'}}
                    jsonschema.validate(arguments, schema)
                    result = await client.call_tool(name, arguments)
                    assert not result.is_error, result.content
                    assert result.structured_content['conclusion'] == question
                    assert calls[-1][1]['analysis_scope'] == 'net_worth'
                assert '"pattern": "\\\\S"' not in json.dumps(schema)
                assert 'analysis_scope' in json.dumps(schema)
                before = len(calls)
                for request in ({'question':' \t\n\u3000'}, {'question':''}, {'question':'x'*6001},
                        {'question':'Valid question','analysis_scope':'all'},
                        {'question':'Valid question','force':True},
                        {'question':'Valid question','snapshot_id':'invalid'}):
                    result = await client.call_tool(name, {'request':request})
                    assert result.is_error
                assert len(calls) == before  # Reject before reaching business/PEER.
    asyncio.run(run())


def test_trade_and_sync_query_is_readonly_and_does_not_expose_raw_sdk(endpoint,tmp_path):
    import sqlite3
    db=tmp_path/'synthetic.db'
    with sqlite3.connect(db) as s:
        s.execute("INSERT INTO symbol_strategies(id,symbol,side,target_quantity,cumulative_filled_quantity,order_type,status,created_at,updated_at) VALUES('u2-strategy','IB01:LSE','BUY',2,2,'LIMIT','completed',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)")
        s.execute("INSERT INTO order_records(id,strategy_id,broker_name,portfolio_id,broker_account_id,symbol,side,quantity,filled_quantity,order_type,status,raw_broker_response,fill_sync_json,created_at) VALUES('u2-order','u2-strategy','ibkr',7,'DO_NOT_EXPOSE','IB01:LSE','BUY',2,2,'LIMIT','filled',?, ?,CURRENT_TIMESTAMP)",
            (json.dumps({'raw_error_message':'DO_NOT_EXPOSE_TOKEN'}),json.dumps({'version':1,'anchor':None,'target_quantity':2})))
    before=hashlib.sha256(db.read_bytes()).hexdigest()
    async def run():
        async with Client(endpoint,mode='legacy') as client:
            result=await client.call_tool('get_trade_and_sync_status',{'request':{'symbol':'IB01:LSE'}})
            assert not result.is_error,result.content
            item=result.structured_content['items'][0]
            assert item['trade_status']=='filled' and item['asset_sync']['status']=='SYNC_PENDING'
            assert item['actual_commission']['status']=='UNKNOWN'
            assert 'DO_NOT_EXPOSE' not in json.dumps(result.structured_content)
            tools={t.name:t for t in (await client.list_tools()).tools}
            assert tools['get_trade_and_sync_status'].annotations.read_only_hint
            rejected=await client.call_tool('get_trade_and_sync_status',{'request':{'order_id':'u2-order','refresh':True}})
            assert rejected.is_error
    asyncio.run(run())
    assert hashlib.sha256(db.read_bytes()).hexdigest()==before


def test_discovery_annotations_and_existing_overview_contract(endpoint):
    async def run():
        async with Client(endpoint,mode='legacy',read_timeout_seconds=50) as client:
            tools=(await client.list_tools()).tools
            by_name={t.name:t for t in tools}
            assert set(by_name)=={'get_wealth_overview','get_retirement_overview','get_manual_wealth_items','get_investment_details','evaluate_execution_plan','prepare_trade_confirmation_link','create_trade_draft','get_trade_preview','confirm_trade','get_trade_order_status','analyze_position','review_portfolio','analyze_performance','get_trade_and_sync_status','get_trade_history','get_instrument_tradability','get_market_quote','get_market_kline','get_market_data','start_position_analysis','get_position_analysis_result','save_research_evaluation','query_research_evaluations','save_research_feedback','export_research_evaluations'}
            assert by_name['get_trade_and_sync_status'].annotations.read_only_hint
            assert by_name['prepare_trade_confirmation_link'].annotations.read_only_hint
            assert all(tool.meta['securitySchemes'] == [{'type':'noauth'}] for tool in tools)
            assert by_name['get_investment_details'].annotations.read_only_hint
            assert not by_name['create_trade_draft'].annotations.read_only_hint
            assert by_name['confirm_trade'].annotations.destructive_hint
            assert not by_name['get_trade_order_status'].annotations.read_only_hint
            for name in ('get_wealth_overview','get_retirement_overview','get_manual_wealth_items','get_investment_details'):
                result=await client.call_tool(name,{})
                assert not result.is_error, result.content
                jsonschema.validate(result.structured_content,by_name[name].output_schema)
                assert result.structured_content['synthetic'] is True
            retirement = (await client.call_tool('get_retirement_overview', {})).structured_content
            assert retirement['status'] == 'no_records' and retirement['registered_amount_cny_minor'] is None
            overview=(await client.call_tool('get_wealth_overview',{})).structured_content
            assert overview['total_assets_minor']==1000000 and overview['schema_version']=='poc02.wealth-overview.v1'
    asyncio.run(run())


def test_retirement_overview_mcp_uses_readonly_worker(endpoint, tmp_path):
    db = tmp_path / "synthetic.db"
    seed = """
from backend.services.wealth_service import create_item
create_item(7, dict(kind="asset", item_type="basic_pension", name="Synthetic region",
                    current_value=101.23, value_as_of="2024-01-01", notes="PRIVATE_NOTE"))
create_item(7, dict(kind="asset", item_type="housing_fund", name="Excluded",
                    current_value=666.66, value_as_of="2024-01-01"))
"""
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "TMPDIR") if key in os.environ}
    env.update(PYTHON_DOTENV_DISABLED="1", WEALTHPILOT_DB_PATH=str(db), PUBLIC_DEMO_MODE="true",
               DEMO_ACCESS_PASSWORD="synthetic-fixture", BROKER_MODE="mock", DEMO_ALLOW_MARKET_DATA="false")
    subprocess.run([BUSINESS, "-c", seed], cwd=ROOT, env=env, check=True, capture_output=True)
    before = hashlib.sha256(db.read_bytes()).hexdigest()

    async def run():
        async with Client(endpoint, mode="legacy") as client:
            tool = next(t for t in (await client.list_tools()).tools if t.name == "get_retirement_overview")
            assert tool.annotations.read_only_hint
            assert not tool.annotations.destructive_hint and not tool.annotations.open_world_hint
            result = await client.call_tool(tool.name, {})
            assert not result.is_error, result.content
            assert "PRIVATE_NOTE" not in json.dumps(result.structured_content)
            jsonschema.validate(result.structured_content, tool.output_schema)
            view = result.structured_content
            assert view["status"] == "partial" and view["coverage"] == "unknown"
            assert view["registered_amount_cny_minor"] == 10123 and view["record_count"] == 1
            assert view["pillars"][0]["items"][0]["value_as_of"] == "2024-01-01"
            assert view["pillars"][1]["registered_amount_cny_minor"] is None

    asyncio.run(run())
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_retirement_overview_reports_source_failure_as_mcp_error(endpoint, tmp_path):
    # This fixture has never started a worker, so its first request opens the bad source.
    (tmp_path / "synthetic.db").write_bytes(b"invalid SQLite fixture")

    async def run():
        async with Client(endpoint, mode="legacy") as client:
            result = await client.call_tool("get_retirement_overview", {})
            assert result.is_error
            assert "BUSINESS_OPERATION_UNAVAILABLE" in result.content[0].text
            assert "Traceback" not in result.content[0].text

    asyncio.run(run())


def test_mcp_confirm_and_broker_state_end_to_end(endpoint):
    async def run():
        async with Client(endpoint,mode='legacy',read_timeout_seconds=50) as client:
            schemas={tool.name: tool.output_schema for tool in (await client.list_tools()).tools}
            arguments={'instruction':'合成测试：限价1美元买AAPL 1股','request_id':'e2e-request',
                       'order':{'symbol':'AAPL:US','side':'BUY','quantity':1,'limit_price':'1','currency':'USD'}}
            pending=await client.call_tool('create_trade_draft',arguments)
            assert not pending.is_error, pending.content
            jsonschema.validate(pending.structured_content, schemas['create_trade_draft'])
            p=pending.structured_content
            assert p['draft_status']=='draft' and p['orders']==[]
            preview=await client.call_tool('get_trade_preview',{'draft_id':p['draft_id']})
            assert preview.structured_content['preview_hash']==p['preview_hash']
            confirm={'draft_id':p['draft_id'],'preview_hash':p['preview_hash'],'confirmed':False}
            denied=await client.call_tool('confirm_trade',confirm)
            assert denied.is_error and 'EXPLICIT_CONFIRMATION_REQUIRED' in denied.content[0].text
            placed=await client.call_tool('confirm_trade',confirm|{'confirmed':True,'risk_confirmation':'我已知晓风险并坚持下单'})
            assert not placed.is_error, placed.content
            jsonschema.validate(placed.structured_content, schemas['confirm_trade'])
            assert placed.structured_content['synthetic'] and placed.structured_content['broker']=='mock'
            for _ in range(30):
                status=await client.call_tool('get_trade_order_status',{'draft_id':p['draft_id']})
                assert not status.is_error,status.content
                if status.structured_content['orders'][0]['status']=='filled':break
                await asyncio.sleep(.05)
            jsonschema.validate(status.structured_content, schemas['get_trade_order_status'])
            assert status.structured_content['orders'][0]['status']=='filled'
            replay=await client.call_tool('confirm_trade',confirm|{'confirmed':True,'risk_confirmation':'我已知晓风险并坚持下单'})
            assert not replay.is_error
            assert replay.structured_content['orders'][0]['order_id']==placed.structured_content['orders'][0]['order_id']
    asyncio.run(run())


@pytest.mark.parametrize('name,args',[('place_order',{}),('get_wealth_overview',{'currency':'USD'}),
    ('create_trade_draft',{'instruction':'猜价格','request_id':'invalid','order':{'symbol':'AAPL:US','side':'BUY','quantity':1}})])
def test_errors_do_not_break_subsequent_read(endpoint,name,args):
    async def run():
        async with Client(endpoint,mode='legacy',read_timeout_seconds=50) as client:
            result=await client.call_tool(name,args)
            assert result.is_error and 'Traceback' not in result.content[0].text
            result=await client.call_tool('get_investment_details',{})
            assert not result.is_error
    asyncio.run(run())


def test_analysis_failure_contract_and_original_reads_survive(endpoint,tmp_path):
    async def run():
        before=hashlib.sha256((tmp_path/'synthetic.db').read_bytes()).hexdigest()
        async with Client(endpoint,mode='legacy',read_timeout_seconds=60) as client:
            tools={t.name:t for t in (await client.list_tools()).tools}
            for name in ('analyze_position','review_portfolio','analyze_performance'):
                invalid=await client.call_tool(name,{'request':{'question':' '}})
                assert invalid.is_error
            result=await client.call_tool('analyze_performance',{'request':{'question':'fixture current P&L only'}})
            assert not result.is_error,result.content
            jsonschema.validate(result.structured_content,tools['analyze_performance'].output_schema)
            assert result.structured_content['status'] in ('partial','unavailable')
            assert result.structured_content['order_created'] is False
            assert result.structured_content['synthetic'] is True
            original=await client.call_tool('get_investment_details',{})
            assert not original.is_error
        assert hashlib.sha256((tmp_path/'synthetic.db').read_bytes()).hexdigest()==before
    asyncio.run(run())


def test_trade_history_protocol_scoped_readonly_facts_and_no_import_tool(endpoint,tmp_path):
    seed='''from app.database import get_engine
from sqlalchemy.orm import Session
from app.models import Position
from tests.test_b2_history import persist
from types import SimpleNamespace
engine=get_engine()
with Session(engine) as db:
    db.add(Position(portfolio_id=7,name='Closed synthetic IB01',ticker='IB01',symbol='IB01:LSE',platform='IBKR',asset_class='固收',broker='snowball',broker_account_id='fixture',sync_source='api',currency='USD',original_currency='USD',quantity=0,classification_evidence_json='{"con_id":354802220}'));db.commit()
persist(SimpleNamespace(engine=engine))
'''
    db=tmp_path/'synthetic.db'
    env={k:os.environ[k] for k in ('PATH','HOME','LANG','TMPDIR') if k in os.environ}
    env.update(PYTHON_DOTENV_DISABLED='1',WEALTHPILOT_DB_PATH=str(db),PUBLIC_DEMO_MODE='true',
        DEMO_ACCESS_PASSWORD='synthetic-fixture',BROKER_MODE='mock',DEMO_ALLOW_MARKET_DATA='false')
    subprocess.run([BUSINESS,'-c',seed],env=env,cwd=ROOT,check=True,capture_output=True)
    before=hashlib.sha256(db.read_bytes()).hexdigest()
    async def run():
        async with Client(endpoint,mode='legacy') as client:
            tools={t.name:t for t in (await client.list_tools()).tools}
            tool=tools['get_trade_history']
            assert tool.annotations.read_only_hint and not tool.annotations.destructive_hint
            assert 'import_trade_history' not in tools and 'sync_trade_history' not in tools
            args={'request':{'symbol':'IB01','start':'2025-01-01T00:00:00Z'}}
            jsonschema.validate(args,tool.input_schema)
            result=await client.call_tool('get_trade_history',args)
            assert not result.is_error,result.content
            r=result.structured_content
            assert r['synthetic'] and len(r['items'])==1 and r['items'][0]['side']=='SELL'
            assert r['attribution'][0]['realized_pnl']=='198'
            assert 'fixture' not in json.dumps(r) and 'account_id' not in json.dumps(r)
            for invalid in ({'force':True},{'refresh':True},{'portfolio_id':8},{'account_id':'fixture'},
                            {'limit':201},{'account_ref':'raw-account'}):
                rejected=await client.call_tool('get_trade_history',{'request':invalid})
                assert rejected.is_error
    asyncio.run(run())
    assert hashlib.sha256(db.read_bytes()).hexdigest()==before


def test_b3_tradability_tool_is_readonly_unknown_without_account_evidence(endpoint,tmp_path):
    import sqlite3
    with sqlite3.connect(tmp_path/'synthetic.db') as db:
        db.execute("UPDATE positions SET broker='snowball',broker_account_id='synthetic-owner',sync_source='api' WHERE portfolio_id=7")
    async def run():
        before=hashlib.sha256((tmp_path/'synthetic.db').read_bytes()).hexdigest()
        async with Client(endpoint,mode='legacy') as client:
            tools={t.name:t for t in (await client.list_tools()).tools}
            tool=tools['get_instrument_tradability']
            assert tool.annotations.read_only_hint and not tool.annotations.destructive_hint
            result=await client.call_tool(tool.name,{'request':{'broker':'ibkr','symbol':'IB01:LSE'}})
            assert not result.is_error,result.content
            assert result.structured_content['tradability']=='UNKNOWN'
            assert result.structured_content['fees']['status']=='UNKNOWN'
            assert result.structured_content['account_ref'].startswith('account_')
            assert 'synthetic-owner' not in json.dumps(result.structured_content)
            for changes in ({'account_id':'raw-secret'},{'portfolio_id':999},{'force':True},{'refresh':True},{'submit':True}):
                rejected=await client.call_tool(tool.name,{'request':{'broker':'ibkr','symbol':'IB01:LSE'}|changes})
                assert rejected.is_error
            foreign=await client.call_tool(tool.name,{'request':{'broker':'ibkr','symbol':'IB01:LSE','account_ref':'account_'+'0'*20}})
            assert foreign.is_error
        assert hashlib.sha256((tmp_path/'synthetic.db').read_bytes()).hexdigest()==before
    asyncio.run(run())


def test_trade_status_real_worker_without_fastapi_or_web_imports(tmp_path):
    """Physical minimal venv + real MCP/worker path, not a mocked query.

    Copy only six already-installed runtime distributions into a fresh venv;
    no pip/network, no system-site-packages, no FastAPI/Starlette installation.
    Fixture construction uses the normal test interpreter, queries use the
    isolated minimal interpreter with network/Web imports/RW SQLite prohibited.
    """
    build = r'''
from pathlib import Path
import importlib.metadata as md
import shutil, sys, sysconfig, venv, subprocess, json
folder=Path(sys.argv[1]);venv.EnvBuilder(with_pip=False).create(folder)
python=folder/('Scripts/python.exe' if sys.platform=='win32' else 'bin/python')
site=Path(subprocess.check_output([str(python),'-I','-c','import sysconfig; print(sysconfig.get_path("purelib"))'],text=True).strip())
# The synchronous read path does not require SQLAlchemy's optional greenlet.
for name in ('SQLAlchemy','pydantic','pydantic-core','annotated-types','typing-extensions','typing-inspection'):
    dist=md.distribution(name)
    for rel in dist.files:
        if '..' in rel.parts or rel.is_absolute():continue
        source=Path(dist.locate_file(rel));target=site/rel
        if source.is_file():target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,target)
(site/'sitecustomize.py').write_text(r"""
import importlib.abc, socket, sys
class NoWeb(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if (fullname.split('.')[0] in {'fastapi','starlette'} or fullname=='backend.api' or fullname.startswith('backend.api.')
            or fullname.startswith('backend.services.action.brokers') or fullname=='backend.services.action.order_manager'):
            raise AssertionError('READONLY_WORKER_IMPORTED_WEB_API')
sys.meta_path.insert(0,NoWeb())
def audit(event,args):
    if event in {'socket.connect','socket.getaddrinfo'}:raise AssertionError('READONLY_WORKER_NETWORK')
    if event=='sqlite3.connect' and 'mode=ro' not in str(args[0]):raise AssertionError('READONLY_WORKER_RW_DATABASE')
sys.addaudithook(audit)
""")
print(str(python))
'''
    env = {k:os.environ[k] for k in ('PATH','HOME','LANG','TMPDIR') if k in os.environ}
    env.update(PYTHON_DOTENV_DISABLED='1', PUBLIC_DEMO_MODE='true', BROKER_MODE='mock',
               DEMO_ALLOW_MARKET_DATA='false', AV_DEV_MOCK='1')
    built = subprocess.run([BUSINESS, '-c', build, str(tmp_path/'minimal-worker')],
        env=env, cwd=ROOT, capture_output=True, text=True)
    assert built.returncode == 0, built.stderr[-2000:]
    minimal = built.stdout.strip()
    # Probe with -S (no sitecustomize) to establish actual physical absence,
    # then use normal interpreter startup for the guarded real worker.
    probe = "import importlib.util,sys; sys.path.append(sys.argv[1]); assert importlib.util.find_spec('fastapi') is None; assert importlib.util.find_spec('starlette') is None; assert importlib.util.find_spec('greenlet') is None"
    # Use normal startup for the venv purelib path (3.11 -S reports base prefix).
    site = subprocess.check_output([minimal, '-I', '-c',
        'import sysconfig; print(sysconfig.get_path("purelib"))'], env=env, text=True).strip()
    subprocess.run([minimal, '-I', '-S', '-c', probe, site], env=env, check=True)
    db = tmp_path/'SYNTHETIC_ONLY.sqlite'
    env['WEALTHPILOT_DB_PATH'] = str(db)
    subprocess.run([BUSINESS, str(ROOT/'pocs/chatgpt_skills/worker.py'), '--init-mock', str(db),
                    '--portfolio-id','7'], env=env, cwd=ROOT, check=True, capture_output=True)
    seed = r'''
from app.models import Portfolio, get_session
from sqlalchemy import text
import json
with get_session() as s:
    s.add(Portfolio(id=8,name='Synthetic other scope'));s.flush()
    import sys
    sys.path.append('backend')
    from services.broker_sync.models import PositionSnapshotRun
    s.add(PositionSnapshotRun(id=1,portfolio_id=7,broker='snowball',account_id='SYNTHETIC_PRIVATE_ACCOUNT',
        status='failed',error_message='SDK token=DO_NOT_EXPOSE',context_json='{}'))
    for pid,oid in [(7,'synthetic-order'),(8,'other-scope-order')]:
        sid='strategy-'+str(pid)
        s.execute(text("INSERT INTO symbol_strategies(id,symbol,side,target_quantity,cumulative_filled_quantity,order_type,status,created_at,updated_at) VALUES(:s,'IB01:LSE','BUY',2,2,'LIMIT','completed',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"),{'s':sid})
        s.execute(text("INSERT INTO order_records(id,strategy_id,broker_name,portfolio_id,broker_account_id,symbol,side,quantity,filled_quantity,order_type,status,fill_sync_json,created_at) VALUES(:i,:s,'ibkr',:p,'SYNTHETIC_PRIVATE_ACCOUNT','IB01:LSE','BUY',2,2,'LIMIT','filled',:f,CURRENT_TIMESTAMP)"),{'i':oid,'s':sid,'p':pid,'f':json.dumps({'version':1,'last_run_id':1,'target_quantity':2})})
    s.commit()
'''
    seeded = subprocess.run([BUSINESS,'-c',seed], env=env, cwd=ROOT, capture_output=True, text=True)
    assert seeded.returncode == 0, seeded.stderr[-2000:]
    config = tmp_path/'synthetic-read-config.json'
    config.write_text(json.dumps({'database_path':str(db),'portfolio_id':7}));config.chmod(0o600)
    from types import SimpleNamespace
    from pocs.chatgpt_skills.server import create_server
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    async def run():
        server = create_server(SimpleNamespace(real_config=str(config),mock_database=None,
            business_python=minimal,portfolio_id=7,web_base_url=''))
        async with Client(server,mode='legacy') as client:
            tools = {t.name:t for t in (await client.list_tools()).tools}
            assert tools['get_trade_and_sync_status'].annotations.read_only_hint
            for request in ({}, {'order_id':'synthetic-order'}, {'symbol':'IB01:LSE'}):
                result = await client.call_tool('get_trade_and_sync_status', {'request':request})
                assert not result.is_error, result.content
                value = result.structured_content
                assert value['schema_version'] == 'wealthpilot.trade-sync.v1'
                assert len(value['items']) == 1
                assert value['items'][0]['order_id'] == 'synthetic-order'
                assert value['items'][0]['asset_sync']['reason_code'] == 'SYNC_SOURCE_FAILED'
                assert value['items'][0]['actual_commission']['status'] == 'UNKNOWN'
                assert 'DO_NOT_EXPOSE' not in json.dumps(value) and 'SYNTHETIC_PRIVATE_ACCOUNT' not in json.dumps(value)
            empty = await client.call_tool('get_trade_and_sync_status', {'request':{'order_id':'other-scope-order'}})
            assert not empty.is_error and empty.structured_content['items'] == []
            rejected = await client.call_tool('get_trade_and_sync_status', {'request':{'refresh':True}})
            assert rejected.is_error
    asyncio.run(run())
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_live_open_orders_discovery_and_protected_bridge(monkeypatch):
    from types import SimpleNamespace
    from pocs.chatgpt_skills.prepare import PrepareClient
    from pocs.chatgpt_skills.server import create_server

    calls = []
    def call(_self, path, body=None, *, base=None, timeout=5):
        calls.append((path, body, base, timeout))
        if body["broker"] == "tiger":
            raise ValueError("private-network-error")
        return {"status": "OK", "brokers": [
            {"broker": "ibkr", "scope": "AUTHORIZED_ACCOUNT", "status": "OK",
             "coverage": "COMPLETE", "orders": []},
        ]}

    monkeypatch.setattr(PrepareClient, "__init__", lambda self, _: setattr(self, "base", "http://127.0.0.1:9000/api/asset-analysis"))
    monkeypatch.setattr(PrepareClient, "_call", call)

    async def run():
        for settings, enabled in [
            (SimpleNamespace(real_config="configured", web_base_url=""), False),
            (SimpleNamespace(real_config=None, prepare_config="configured", web_base_url=""), False),
            (SimpleNamespace(real_config="configured", prepare_config="configured", web_base_url=""), True),
        ]:
            async with Client(create_server(settings), mode="legacy") as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                assert ("get_open_orders" in tools) is enabled
                assert tools["get_trade_and_sync_status"].annotations.open_world_hint is False
                if not enabled:
                    continue
                annotation = tools["get_open_orders"].annotations
                assert annotation.read_only_hint and annotation.open_world_hint and not annotation.destructive_hint
                rejected = await client.call_tool("get_open_orders", {"request": {"account_id": "private"}})
                assert rejected.is_error and not calls
                response = await client.call_tool("get_open_orders", {"request": {"broker": "ibkr", "symbol": "NVDA:US"}})
                assert not response.is_error and response.structured_content["brokers"][0]["orders"] == []
                assert calls[0][:3] == ("/open-orders", {"broker": "ibkr", "symbol": "NVDA:US"},
                                       "http://127.0.0.1:9000/api/action")
                response = await client.call_tool("get_open_orders", {"request": {"broker": "tiger"}})
                assert not response.is_error and response.structured_content["brokers"][0]["orders"] is None
                assert "private-network-error" not in json.dumps(response.structured_content)
    asyncio.run(run())


def test_account_sync_opt_in_and_compatible_read_branch(monkeypatch):
    from types import SimpleNamespace
    from pocs.chatgpt_skills.prepare import PrepareClient
    from pocs.chatgpt_skills.server import BusinessClient, create_server

    calls = []
    status = dict(schema_version="wealthpilot.trade-sync.v1", synthetic=False,
        queried_at="2026-12-03T10:00:00Z", status="partial", scope="fixture", items=[])

    def orders(_self, operation, body):
        calls.append(("stored", operation, body))
        return status

    def bridge(_self, path, body):
        calls.append(("bridge", path, body))
        if path == "/start":
            if body["request_id"] == "lost":
                raise ValueError("ANALYSIS_PREPARE_UNAVAILABLE")
            return dict(run_id=5, broker="binance", account_ref="account_" + "0"*20,
                state="running", accepted_at="2026-12-03T10:00:00Z", finished_at=None, reason_code=None)
        return status

    monkeypatch.setattr(BusinessClient, "call", orders)
    monkeypatch.setattr(PrepareClient, "__init__", lambda self, _: None)
    monkeypatch.setattr(PrepareClient, "account_sync", bridge)

    async def run():
        settings = SimpleNamespace(real_config="configured", prepare_config="configured", web_base_url="")
        for enabled in ("0", "1"):
            monkeypatch.setenv("WEALTHPILOT_ACCOUNT_SYNC_ENABLED", enabled)
            async with Client(create_server(settings), mode="legacy") as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                assert ("start_account_sync" in tools) == (enabled == "1")
                read = "get_trade_and_sync_status"
                assert tools[read].annotations.read_only_hint and tools[read].annotations.open_world_hint == (enabled == "1")
                assert not (await client.call_tool(read, {"request": {}})).is_error
                assert calls[-1] == ("stored", read, {"order_id": None, "batch_id": None, "symbol": None, "limit": 10})
                assert (await client.call_tool(read, {"request": {"account_sync": {"run_id": 5}, "symbol": "BTC"}})).is_error
                queried = await client.call_tool(read, {"request": {"account_sync": {"request_id": "lost"}}})
                assert queried.is_error == (enabled == "0")
                if enabled == "1":
                    assert not tools["start_account_sync"].annotations.read_only_hint
                    assert tools["start_account_sync"].annotations.open_world_hint
                    assert calls[-1][0:2] == ("bridge", "/status")
                    body = {"broker": "binance", "request_id": "ready"}
                    bad = await client.call_tool("start_account_sync", {"request": body | {"confirmed": True}})
                    assert bad.is_error and calls[-1][1] == "/status"
                    started = await client.call_tool("start_account_sync", {"request": body})
                    assert started.structured_content["run_id"] == 5
                    uncertain = await client.call_tool("start_account_sync", {"request": body | {"request_id": "lost"}})
                    assert uncertain.is_error and "QUERY_REQUEST_ID" in str(uncertain.content)
                    count = len(calls)
                    recovered = await client.call_tool(read, {"request": {"account_sync": {"request_id": "lost"}}})
                    assert not recovered.is_error
                    assert len(calls) == count + 1 and calls[-1][0:2] == ("bridge", "/status")
                    assert calls[-1][2]["request_id"] == "lost"
    asyncio.run(run())
