"""Existing MCP tools discover, deduplicate, poll and read a Phase 2 artifact."""
import asyncio
import json
import os
import subprocess
from threading import Event
from types import SimpleNamespace

from mcp import Client

from pocs.chatgpt_skills import server as module
from tests.test_s3_phase2_production import REQUEST


def test_mcp_phase2_route_job_dedup_and_full_read(tmp_path,monkeypatch):
    entered, release = Event(), Event()
    archive=tmp_path/'archive'
    work=[]
    failures=[]
    probe = """
import json, os, sys
from types import SimpleNamespace
from backend.services.investment_policy import runtime
from backend.services.s3_phase2 import sources
from pocs.chatgpt_skills.worker import pool_worker
from research_v2 import sec_disclosures
from tests.test_s3_phase2_production import T0, inputs, policy
os.umask(0o077)
runtime.resolve = lambda _: policy()
sec_disclosures.request_identity = lambda: None
import pocs.chatgpt_skills.worker as worker
worker.load_analysis_environment = lambda *args, **kwargs: None
sources.utcnow = lambda: T0
sources.capture = lambda *args, **kwargs: inputs()
pool_worker(SimpleNamespace(synthetic_input=False, s3_source_root=None,
    analysis_env_file=None, s3_archive_root=sys.argv[1], s3_reuse_sources=None, portfolio_id=7))
"""

    class LocalWorker:
        def __init__(self,*args):
            pass

        def call(self,operation,args):
            if operation=='compare_company_pool':
                work.append('capture')
                entered.set()
                assert release.wait(8)
            else:
                assert operation=='read_company_pool_research'
            completed = subprocess.run([os.environ['WP_BUSINESS_PYTHON'],'-c',probe,str(archive)],
                input=json.dumps(dict(operation=operation,arguments=args))+'\n',
                text=True,capture_output=True,timeout=20)
            if completed.returncode:
                failures.append((completed.returncode,completed.stderr[-1500:]))
                raise RuntimeError('Isolated worker process failed')
            try:
                envelope=json.loads(completed.stdout)
            except ValueError:
                failures.append(('NON_JSON_WORKER_STDOUT',completed.stderr[-1500:]))
                raise
            if not envelope['ok']:
                failures.append(envelope.get('error'))
                raise RuntimeError('Isolated worker rejected fixture')
            return envelope['result']

        def close(self):
            pass

    monkeypatch.setattr(module,'BusinessClient',LocalWorker)
    server=module.create_server(SimpleNamespace(real_config='isolated-not-opened',
        web_base_url='https://mini.example.ts.net',s3_archive_root=str(archive)))

    async def call(c,name,args):
        out=await c.call_tool(name,args)
        assert not out.is_error, out.content
        return out.structured_content or json.loads(out.content[0].text)

    async def run():
        async with Client(server, mode='legacy') as client:
            tools={t.name:t for t in (await client.list_tools()).tools}
            schema=tools['start_company_pool_research'].input_schema
            assert 'active_cross_asset' in json.dumps(schema) and 'phase2' in json.dumps(schema)
            start=dict(request_id='phase2-protocol-one',request=REQUEST)
            first=await call(client,'start_company_pool_research',start)
            assert await asyncio.to_thread(entered.wait,5)
            second=await call(client,'start_company_pool_research',start)
            assert first['job_id']==second['job_id']
            release.set()
            for _ in range(240):
                row=await call(client,'get_company_pool_research_result',{'job_id':first['job_id']})
                if row['state']!='running':
                    break
                await asyncio.sleep(.1)
            assert row.get('result'), (row,failures)
            assert row['result']['evidence']['report_card_count']==19
            report=row['result']
            artifact=report['evidence']['artifact_id']
            again=await call(client,'read_company_pool_research',{'artifact_id':artifact})
            assert report['conclusion']==again['conclusion']
            assert report['evidence']['report_sha256']==again['evidence']['report_sha256']
            assert len(again['professional_result']['cards'])==19
            assert work==['capture']

    try:
        asyncio.run(run())
    finally:
        release.set()


def test_live_pool_uses_one_public_quote_frame_only(tmp_path, monkeypatch):
    import sys
    from mcp.server.mcpserver.exceptions import ToolError
    from backend.services.s3_phase2 import research
    from tests.test_s3_phase2_production import policy

    symbols = [row["quote_symbol"] for row in research.active_scope(policy())["assets"]
               if row["id"] != "BTC"] + ["2015:HK"]
    assert len(symbols) == 19
    calls = []
    def prices(operation, arguments, *, _deadline):
        calls.append((operation, arguments))
        if len(calls) > 1:
            raise ToolError("private failure detail")
        return dict(elapsed_ms=12, quotes=[dict(symbol=s,
            status="UNAVAILABLE" if s == "ANT:US" else "AVAILABLE") for s in symbols])

    market = module.BusinessClient(SimpleNamespace())
    market.call = prices
    settings = SimpleNamespace(real_config="not-shared", mock_database=None, portfolio_id=7,
        business_python=sys.executable, s3_archive_root=str(tmp_path),
        phase2_market_client=market)
    monkeypatch.setattr(module.overview, "record_analysis_event", lambda *a: None)
    popen = subprocess.Popen
    probe = """
from pocs.chatgpt_skills import worker
from backend.services.market_data import standalone, l1_valuation
from backend.services.s3_phase2 import sources, research, professional, history
from tests.test_s3_phase2_production import policy
from backend.services import decision_service_v3
from types import SimpleNamespace
from research_v2 import sec_disclosures, official_disclosures
sec_disclosures.request_identity=lambda: True
sources.signed_history=lambda root: {}
sources.capture_btc=lambda directory: {}
sources.capture_bond=lambda *args: {}
standalone.get_market_data=lambda *a, **kw: {"results":[]}
l1_valuation.read_inputs=lambda *args: {}
official_disclosures.collect=lambda s: ([],None)
history.capture=lambda t, assets: {}
professional.acquire=lambda *args: (None,"fixture")
def capture(*a,**kw):
    return sources.capture(None, research.active_scope(policy()), None, portfolio_id=7, purpose="fixture")
decision_service_v3.run_company_pool_research=capture
worker.pool_worker(SimpleNamespace(synthetic_input=False,s3_source_root=None,analysis_env_file=None,
    s3_archive_root='fixture',s3_reuse_sources=None,portfolio_id=7))
"""
    def launch(cmd, **options):
        assert "--real-config" not in cmd and not any(k.startswith("TIGER_") for k in options["env"])
        return popen([os.environ["WP_BUSINESS_PYTHON"], "-c", probe], **options)
    monkeypatch.setattr(subprocess, "Popen", launch)
    for failure in (False, True):
        client = module.BusinessClient(settings)
        try:
            result = client.call("compare_company_pool", REQUEST)
            assert "private failure detail" not in json.dumps(result)
            if failure:
                assert result["quote_failure"] == "QUOTE_OWNER_UNAVAILABLE"
            else:
                assert sum(q.get("status") == "AVAILABLE" for q in result["quotes"].values()) == 18
        finally:
            client.close()
    assert calls == [("get_market_quote", {"symbols":symbols})] * 2
