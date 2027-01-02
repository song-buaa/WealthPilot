"""Exercise V2 registration, archive semantics and exact confirmation over MCP."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from datetime import date

from mcp import Client
import pytest

from backend.services.weekly_investment.report_workflow import ReportWorkflow
from pocs.chatgpt_skills.server import create_server
from pocs.chatgpt_skills import report_workflow
from tests.test_report_workflow import synthetic_source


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
    names = {"get_report_workflow", "get_report_workflow_html", "preview_report_workflow", "commit_report_workflow"}

    def configure(writes, **overrides):
        payload = dict(root=str(root), portfolio_id=7, enable_writes=writes)
        config.write_text(json.dumps({**payload, **overrides}))
        config.chmod(0o600)

    source = synthetic_source("wealth", date.fromisoformat(location["cutoff"]))

    def source_input(source_folder, service, kind, cutoff, client):
        assert source_folder == folder and service.portfolio_id == 7
        assert kind == "wealth" and cutoff.isoformat() == location["cutoff"]
        return source

    monkeypatch.setattr(report_workflow, "report_input", source_input)

    async def run():
        async with Client(create_server(settings), mode="legacy") as client:
            baseline = {t.name: t for t in (await client.list_tools()).tools}
        configure(False)
        assert report_workflow.read_config(folder, 7)["activation_cutoff"] is None
        configure(False, activation_cutoff=None)
        assert report_workflow.read_config(folder, 7)["activation_cutoff"] is None
        configure(False, activation_cutoff="2027-01-03")
        assert report_workflow.read_config(folder, 7)["activation_cutoff"] == "2027-01-03"
        async with Client(create_server(settings), mode="legacy") as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == set(baseline) | {"get_report_workflow", "get_report_workflow_html"}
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
            input_data = await call("get_report_workflow", **location, view="input")
            qualification = input_data["source_qualification"]
            assert qualification["status"] == "QUALIFIED"
            assert qualification["binding"]["portfolio_id"] == 7
            assert (await client.call_tool("preview_report_workflow", dict(location, document=document))).is_error
            document["evidence"] = qualification["required_evidence"]
            document["metrics"] = qualification["required_metrics"]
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

        for value in ("2026-02-30", "20261221", "2026-12-21T00:00:00", False, 20261221):
            configure(True, activation_cutoff=value)
            with pytest.raises(ValueError, match="REPORT_WORKFLOW_CONFIG_INVALID"):
                create_server(settings)
        configure(True, portfolio_id=8)
        with pytest.raises(ValueError, match="REPORT_WORKFLOW_CONFIG_INVALID"):
            create_server(settings)
        configure(True, root=str(root.parent))
        with pytest.raises(ValueError, match="REPORT_WORKFLOW_CONFIG_INVALID"):
            create_server(settings)

    asyncio.run(run())


def test_investment_input_uses_bound_reader(tmp_path):
    """Real MCP -> business Worker -> R1 query, using disposable six-source evidence."""
    import os
    import subprocess

    python = os.environ["WP_BUSINESS_PYTHON"]
    repo = Path(__file__).resolve().parents[2]
    folder = tmp_path.resolve() / "config"
    folder.mkdir(mode=0o700)
    root = folder.parent / "data/report-workflow"
    root.mkdir(parents=True, mode=0o700)
    subprocess.run([python, "-c", """
from pathlib import Path
import sys
from tests.test_investment_performance_mcp_reader import seed_period_contract
seed_period_contract(Path(sys.argv[1]), qualified_account=True)
""", str(folder)], cwd=repo, check=True, env={
        **os.environ, "PYTHONPATH": os.pathsep.join((str(repo), str(repo / "backend"))),
        "PYTHON_DOTENV_DISABLED": "1", "PUBLIC_DEMO_MODE": "false",
        "WEALTHPILOT_DB_PATH": str(folder / "shared.db"),
    })
    config = folder / "report-workflow.json"
    config.write_text(json.dumps(dict(root=str(root), portfolio_id=7, enable_writes=True)))
    config.chmod(0o600)
    settings = SimpleNamespace(real_config=str(folder / "config.json"), mock_database=None,
                               portfolio_id=7, business_python=python, web_base_url="")
    database = folder / "shared.db"
    before = database.read_bytes()

    async def run():
        async with Client(create_server(settings), mode="legacy") as client:
            (folder / "daily-wealth-enabled.json").write_text(json.dumps(dict(
                enabled=True, portfolio_id=7, first_business_date="2026-12-01",
                root=str(folder.parent / "data/daily-wealth"), quota_bytes=64*1024**2)))
            (folder / "daily-wealth-enabled.json").chmod(0o600)
            (folder.parent / "data/daily-wealth").mkdir(mode=0o700)
            missing = await client.call_tool("get_report_workflow", dict(
                kind="wealth", cutoff="2027-01-02", view="html_input"))
            assert not missing.is_error
            assert (missing.structured_content or json.loads(missing.content[0].text))["status"] == "MISSING"
            arguments = dict(kind="investment", cutoff="2026-01-11", view="input")
            result = await client.call_tool("get_report_workflow", arguments)
            assert not result.is_error, result.content
            data = result.structured_content or json.loads(result.content[0].text)
            assert data["period"]["end_exclusive"] == "2026-01-11"
            assert len(data["metrics"]["report"]["sources"]) == 6
            assert data["input_digest"] and data["evidence"]
            assert data["source_qualification"]["status"] == "QUALIFIED"
            assert (await client.call_tool("get_report_workflow", dict(arguments, portfolio_id=8))).is_error
            assert (await client.call_tool("get_report_workflow", dict(arguments, view="formal"))).is_error is False
            html_source = await client.call_tool("get_report_workflow", dict(arguments, cutoff="2026-01-12", view="html_input"))
            assert not html_source.is_error, html_source.content
            html_data = html_source.structured_content or json.loads(html_source.content[0].text)
            assert "html_names" in html_data["metrics"]["report"]
            assert "html_names" not in data["metrics"]["report"]
            qualification = data["source_qualification"]
            repeat = await client.call_tool("get_report_workflow", arguments)
            second = repeat.structured_content or json.loads(repeat.content[0].text)
            assert second["source_qualification"] == qualification
            document = dict(markdown="Synthetic reader report, UNKNOWN retained", charts=[],
                            metrics=qualification["required_metrics"],
                            evidence=qualification["required_evidence"], template_version="2")
            location = dict(kind="investment", cutoff="2026-01-11")
            from copy import deepcopy
            wrong = deepcopy(document)
            wrong["metrics"]["report"]["portfolio"]["net_investment_gain"] = {"status": "KNOWN", "value": 999}
            rejected = await client.call_tool("preview_report_workflow", dict(location, document=wrong))
            assert rejected.is_error and "REPORT_SOURCE_METRICS_MISMATCH" in str(rejected.content)
            preview = await client.call_tool("preview_report_workflow", dict(location, document=document))
            assert not preview.is_error, preview.content
            draft = preview.structured_content or json.loads(preview.content[0].text)
            approved = await client.call_tool("commit_report_workflow", dict(location, revision=draft["revision"],
                fingerprint=draft["fingerprint"], confirmed=True, confirmation="Fixture confirmation"))
            assert not approved.is_error, approved.content
            result = approved.structured_content or json.loads(approved.content[0].text)
            assert result["status"] == "ARCHIVED"

    asyncio.run(run())
    assert database.read_bytes() == before
    assert (root / "investment/2026-01-11/v000001/record.json").is_file()


def test_cutover_preserves_history_and_blocks_legacy_new_write(tmp_path):
    import os
    folder = tmp_path.resolve() / "config"
    folder.mkdir(mode=0o700)
    root = folder.parent / "data/report-workflow"
    root.mkdir(parents=True, mode=0o700)
    weekly = folder.parent / "weekly"
    weekly.mkdir(mode=0o700)
    configs = {
        "report-workflow.json": dict(root=str(root), portfolio_id=7, enable_writes=True,
                                      activation_cutoff="2026-12-20"),
        "weekly-investment.json": dict(root=str(weekly), portfolio_id=7, enable_writes=True),
    }
    for name, value in configs.items():
        path = folder / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)
    settings = SimpleNamespace(real_config=str(folder / "wealth.json"), mock_database=None,
                               portfolio_id=7, business_python=os.environ["WP_BUSINESS_PYTHON"],
                               web_base_url="")

    async def run():
        async with Client(create_server(settings), mode="legacy") as client:
            post = await client.call_tool("preview_weekly_investment_record", dict(
                year=2026, week=51, record_type="review", markdown="synthetic"))
            assert post.is_error and "REPORT_WORKFLOW_V2_REQUIRED" in str(post.content)
            pre = await client.call_tool("preview_weekly_investment_record", dict(
                year=2026, week=50, record_type="review", markdown="synthetic"))
            assert not pre.is_error
            result = await client.call_tool("get_weekly_investment_records",
                                            dict(view="period", year=2026, week=51))
            assert not result.is_error
            payload = result.structured_content or json.loads(result.content[0].text)
            assert payload["post_cutover_automatic_performance_authority"] == "SYSTEM_EVIDENCE_ONLY"
    asyncio.run(run())


def test_cutover_labels_only_new_automatic_wealth_evidence(tmp_path, monkeypatch):
    from backend.services.daily_wealth import service
    from pocs.chatgpt_skills.daily_wealth import read_archive

    folder = tmp_path.resolve() / "config"
    folder.mkdir(mode=0o700)
    root = folder.parent / "data/report-workflow"
    root.mkdir(parents=True, mode=0o700)
    config = folder / "report-workflow.json"
    config.write_text(json.dumps(dict(root=str(root), portfolio_id=7,
                                      enable_writes=True, activation_cutoff="2026-12-20")))
    config.chmod(0o600)
    monkeypatch.setattr(service, "query", lambda *args, **kwargs: {
        "status": "OK", "items": [{"business_date": "2026-12-19"},
                                      {"business_date": "2026-12-20"}]})
    result = read_archive(folder, 7)
    assert "report_authority" not in result["items"][0]
    assert result["items"][1]["report_authority"] == "SYSTEM_EVIDENCE_ONLY"


def test_unconfigured_legacy_settings_without_portfolio_id(tmp_path):
    settings = SimpleNamespace(real_config=str(tmp_path.resolve() / "wealth.json"),
                               mock_database=None)
    assert report_workflow.configured(settings) == (None, False)


@pytest.mark.parametrize("kind", ["wealth", "investment"])
@pytest.mark.parametrize("version", [1, 2])
def test_daily_html_attachment_exact(tmp_path, monkeypatch, kind, version):
    from base64 import b64decode
    from hashlib import sha256
    from mcp.types import EmbeddedResource
    from backend.services.weekly_investment.daily_html import TEMPLATES, CURRENT_TEMPLATES
    from tests.test_daily_report_html import _source

    folder = tmp_path.resolve() / "config"
    folder.mkdir(mode=0o700)
    root = folder.parent / "data/report-workflow"
    root.mkdir(parents=True, mode=0o700)
    config = folder / "report-workflow.json"
    config.write_text(json.dumps(dict(root=str(root), portfolio_id=7, enable_writes=True)))
    config.chmod(0o600)
    settings = SimpleNamespace(real_config=str(folder / "wealth.json"), mock_database=None,
                               portfolio_id=7, web_base_url="")
    monkeypatch.setattr(report_workflow, "report_input", lambda folder, service, kind, cutoff, client, **kwargs: _source(kind, cutoff))

    async def run():
        async with Client(create_server(settings), mode="legacy") as client:
            location = dict(kind=kind, cutoff="2026-12-21")
            response = await client.call_tool("get_report_workflow", dict(location, view="html_input"))
            assert not response.is_error
            qualified = (response.structured_content or json.loads(response.content[0].text))["source_qualification"]
            doc = dict(markdown="## 准备\n待确认", metrics=qualified["required_metrics"],
                       evidence=qualified["required_evidence"], charts=[], template_version=(TEMPLATES if version == 1 else CURRENT_TEMPLATES)[kind])
            response = await client.call_tool("preview_report_workflow", dict(location, document=doc))
            assert not response.is_error, response.content
            draft = response.structured_content or json.loads(response.content[0].text)
            assert "base64" not in draft["document"]["html_artifact"]
            if kind == "investment":
                result = await client.call_tool("get_report_workflow", dict(location, view="html_input"))
                check = (result.structured_content or json.loads(result.content[0].text))["source_qualification"]
                assert check.pop("draft_source_check") == dict(
                    revision=draft["revision"], fingerprint=draft["fingerprint"], status="SOURCE_MATCH",
                    reason=None, changed_metric_windows=[])
                assert check == qualified
            args = dict(location, revision=draft["revision"])
            missing = await client.call_tool("get_report_workflow_html", args)
            assert (missing.structured_content or json.loads(missing.content[0].text))["status"] == "MISSING"
            response = await client.call_tool("get_report_workflow_html", dict(args, view="draft"))
            assert not response.is_error, response.content
            resource = next(c for c in response.content if isinstance(c, EmbeddedResource))
            raw = b64decode(resource.resource.blob)
            meta = response.structured_content or json.loads(response.content[0].text)
            assert sha256(raw).hexdigest() == meta["sha256"] == draft["document"]["html_artifact"]["sha256"]
            assert meta["fingerprint"] == draft["fingerprint"]
            assert resource.resource.mime_type == "text/html"
            assert meta["filename"] == ("Return" if kind == "investment" else "Wealth") + "_Daily_2026-12-21.html"
            denied = await client.call_tool("get_report_workflow_html", dict(args, portfolio_id=8))
            assert denied.is_error
            committed = await client.call_tool("commit_report_workflow", dict(args,
                fingerprint=draft["fingerprint"], confirmed=True, confirmation="Exact synthetic report"))
            assert not committed.is_error, committed.content
            formal = await client.call_tool("get_report_workflow_html", args)
            assert not formal.is_error
            formal_bytes = next(c for c in formal.content if isinstance(c, EmbeddedResource)).resource.blob
            assert b64decode(formal_bytes) == raw
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["wealth", "investment"])
def test_backend_daily_draft_mcp_read_without_preview(tmp_path, kind):
    from base64 import b64decode
    from contextlib import closing
    from datetime import date
    from hashlib import sha256
    from mcp.types import EmbeddedResource
    from backend.services.weekly_investment.daily_report_job import draft
    from backend.services.weekly_investment.report_workflow import ReportWorkflow
    from tests.test_daily_report_job import source

    folder = tmp_path.resolve() / "config"
    folder.mkdir(mode=0o700)
    root = folder.parent / "data/report-workflow"
    root.mkdir(parents=True, mode=0o700)
    config = folder / "report-workflow.json"
    config.write_text(json.dumps(dict(root=str(root), portfolio_id=7, enable_writes=True,
        activation_cutoff="2026-12-21", auto_daily_html_first_cutoff="2026-12-21",
        private_html_download={"base_url": "https://synthetic.example.ts.net", "owner_login": "owner@example.invalid"})))
    config.chmod(0o600)
    settings = SimpleNamespace(real_config=str(folder / "wealth.json"), mock_database=None,
                               portfolio_id=7, web_base_url="")
    day = date(2026, 12, 21)
    assert report_workflow.read_config(folder, 7)["auto_daily_html_first_cutoff"] == day.isoformat()
    with closing(ReportWorkflow(root, 7)) as service:
        record, action = draft(service, kind, day, source(kind, day))
        assert action == "CREATED"

    async def run():
        async with Client(create_server(settings), mode="legacy") as client:
            location = dict(kind=kind, cutoff=day.isoformat(), revision=record["revision"])
            response = await client.call_tool("get_report_workflow_html", dict(location, view="draft"))
            assert not response.is_error
            resource = next(c for c in response.content if isinstance(c, EmbeddedResource))
            raw = b64decode(resource.resource.blob)
            meta = response.structured_content or json.loads(response.content[0].text)
            assert sha256(raw).hexdigest() == meta["sha256"] == record["document"]["html_artifact"]["sha256"]
            assert meta["fingerprint"] == record["fingerprint"] and meta["status"] == "REVIEWING"
            assert meta["private_download_url"] == f"https://synthetic.example.ts.net/api/report-workflow/html/{kind}/{day}/1/{record['fingerprint']}"
            assert "owner@example.invalid" not in json.dumps(meta)
            formal = await client.call_tool("get_report_workflow_html", location)
            assert (formal.structured_content or json.loads(formal.content[0].text))["status"] == "MISSING"
    asyncio.run(run())


def test_wealth_html_requalification_uses_configured_business_reader(tmp_path):
    from pocs.chatgpt_skills import report_workflow

    def call(op, arguments):
        assert op == "read_wealth_report_input" and arguments == {"cutoff": "2027-01-01"}
        return {"status": "READY"}

    assert report_workflow.report_input(tmp_path, SimpleNamespace(portfolio_id=7), "wealth",
        date(2027, 1, 1), SimpleNamespace(call=call), html=True) == {"status": "READY"}
