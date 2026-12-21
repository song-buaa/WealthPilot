"""Exercise V2 registration, archive semantics and exact confirmation over MCP."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from mcp import Client
import pytest

from backend.services.weekly_investment.report_workflow import ReportWorkflow
from pocs.chatgpt_skills.server import create_server
from pocs.chatgpt_skills import report_workflow


def test_report_workflow_protocol(tmp_path, monkeypatch):
    folder = Path(tmp_path).resolve() / "config"
    folder.mkdir(mode=0o700)
    root = folder.parent / "data/report-workflow"
    root.mkdir(parents=True, mode=0o700)
    config = folder / "report-workflow.json"
    settings = SimpleNamespace(real_config=str(folder / "wealth.json"), mock_database=None,
                               portfolio_id=7, web_base_url="")
    document = dict(markdown="Synthetic report", metrics={"total": "12.34"}, charts=[],
                    evidence=[], template_version="2")
    location = dict(kind="wealth", cutoff="2026-12-20")
    names = {"get_report_workflow", "preview_report_workflow", "commit_report_workflow"}

    def configure(writes, **overrides):
        payload = dict(root=str(root), portfolio_id=7, enable_writes=writes)
        config.write_text(json.dumps({**payload, **overrides}))
        config.chmod(0o600)

    def source_input(source_folder, service, kind, cutoff):
        assert source_folder == folder and service.portfolio_id == 7
        assert kind == "wealth" and cutoff.isoformat() == location["cutoff"]
        return {"status": "READY", "document": document}

    monkeypatch.setattr(report_workflow, "report_input", source_input)

    async def run():
        async with Client(create_server(settings), mode="legacy") as client:
            baseline = {t.name: t for t in (await client.list_tools()).tools}
        configure(False)
        async with Client(create_server(settings), mode="legacy") as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == set(baseline) | {"get_report_workflow"}
            assert {key: tools[key] for key in baseline} == baseline
        configure(True)
        async with Client(create_server(settings), mode="legacy") as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == set(baseline) | names
            assert {key: tools[key] for key in baseline} == baseline
            assert tools["get_report_workflow"].annotations.read_only_hint
            assert not tools["preview_report_workflow"].annotations.read_only_hint
            assert not tools["commit_report_workflow"].annotations.open_world_hint

            async def call(name, **arguments):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.content
                return json.loads(result.content[0].text)

            assert (await client.call_tool("get_report_workflow", dict(location, portfolio_id=8))).is_error
            assert (await call("get_report_workflow", **location))["status"] == "MISSING"
            assert (await call("get_report_workflow", **location, view="input"))["document"] == document
            assert (await client.call_tool("get_report_workflow", dict(location, view="input", revision=1))).is_error
            draft = await call("preview_report_workflow", **location, document=document)
            assert draft["status"] == "REVIEWING" and draft["document"] == document
            args = dict(location, revision=draft["revision"], fingerprint=draft["fingerprint"])
            assert (await call("get_report_workflow", **location, revision=1))["status"] == "MISSING"
            assert (await call("get_report_workflow", **location, view="draft")) == draft
            assert (await client.call_tool("commit_report_workflow", args)).is_error
            assert (await client.call_tool("commit_report_workflow", dict(args, confirmed=True,
                        confirmation="confirm", document=document))).is_error
            args.update(confirmed=True, confirmation="I confirm the synthetic report")
            original = ReportWorkflow.publish_confirmed
            with monkeypatch.context() as patch:
                def fail(*args):
                    raise OSError("/private/fixture")
                patch.setattr(ReportWorkflow, "publish_confirmed", fail)
                error = await client.call_tool("commit_report_workflow", args)
                assert error.is_error and "/private/" not in str(error.content)
                assert (await call("get_report_workflow", **location, view="draft"))["status"] == "CONFIRMED"
            assert ReportWorkflow.publish_confirmed is original
            saved = await call("commit_report_workflow", **args)
            assert saved["status"] == "ARCHIVED" and saved["document"] == document
            assert (await call("commit_report_workflow", **args)) == saved
            assert (await call("get_report_workflow", **location)) == saved

        configure(True, portfolio_id=8)
        with pytest.raises(ValueError, match="REPORT_WORKFLOW_CONFIG_INVALID"):
            create_server(settings)
        configure(True, root=str(root.parent))
        with pytest.raises(ValueError, match="REPORT_WORKFLOW_CONFIG_INVALID"):
            create_server(settings)

    asyncio.run(run())
