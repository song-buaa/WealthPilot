"""MCP discovery and SQLite-to-C read path on a disposable A/B/C fixture."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import jsonschema
from mcp import Client
import pytest
from pydantic import ValidationError

from pocs.chatgpt_skills.server import create_server


TOOL = "get_investment_performance"
DATES = {"dates": {"start_date": "2026-01-01", "end_date_inclusive": "2026-01-10"}}
SOURCES = ("IBKR", "TIGER", "GUOJIN", "BINANCE_SPOT", "CMB_CHAOCHAOBAO", "HSBC_ONE")


@pytest.fixture
def request_model():
    return pytest.importorskip(
        "backend.services.portfolio_history.period_performance_contracts",
        exc_type=ModuleNotFoundError,
    ).PerformanceRequest


@pytest.mark.parametrize("period", [
    {"preset": {"kind": "ytd", "selection": "previous"}},
    {"preset": {"kind": "day", "selection": "current"}},
    {"preset": {"kind": "week", "selection": "current"}, **DATES},
    {"dates": {"start_date": "2026-1-01", "end_date_inclusive": "2026-02-28"}},
    {"dates": {"start_date": "2026-02-29", "end_date_inclusive": "2026-03-01"}},
    {"dates": {"start_date": "2026-02-28", "end_date_inclusive": "2026-01-01"}},
    {"dates": {"start_date": "9999-12-31", "end_date_inclusive": "9999-12-31"}},
    {"dates": {"start_date": "2026-01-01T00:00:00", "end_date_inclusive": "2026-02-28"}},
])
def test_invalid_period_is_rejected(request_model, period):
    with pytest.raises(ValidationError):
        request_model.model_validate({"period": period})


@pytest.mark.parametrize("changes", [
    {"portfolio_id": 17}, {"path": "/tmp/other.sqlite"}, {"sql": "select 1"}, {"scope": "all_accounts"},
    {"dimension": "other"}, {"dimension": "category", "instrument_ref": "AAPL:US"},
    {"dimension": "portfolio", "cursor": "1." + "a" * 64}, {"limit": True}, {"limit": "30"},
    {"limit": 101}, {"limit": 0},
])
def test_invalid_selector_or_extra_argument_is_rejected(request_model, changes):
    with pytest.raises(ValidationError):
        request_model.model_validate({"period": DATES, **changes})


def test_mock_discovery_never_exposes_real_performance():
    async def run():
        server = create_server(SimpleNamespace(real_config=None, mock_database="mock-unopened"))
        async with Client(server, mode="legacy") as client:
            assert TOOL not in {tool.name for tool in (await client.list_tools()).tools}

    asyncio.run(run())


@pytest.mark.parametrize("qualified_account", [True, False])
def test_real_private_protocol_with_a_and_c(request_model, tmp_path, qualified_account):
    pytest.importorskip("backend.services.portfolio_history.period_performance", exc_type=ModuleNotFoundError)
    # The business-runtime loader uses packages absent from the MCP SDK venv.
    from importlib.util import find_spec
    if find_spec("backend.services.portfolio_history.period_inputs") is None:
        pytest.skip("4.1 period input contract not installed")

    fixture = """from pathlib import Path
import sys
from tests.test_investment_performance_mcp_reader import seed_period_contract
seed_period_contract(Path(sys.argv[1]), qualified_account=sys.argv[2] == "yes")
from backend.services.portfolio_history.estimate_archive import publish
from backend.services.portfolio_history.period_estimates import Evidence
import json
folder = Path(sys.argv[1])
cfg = folder / "config.json"
catalog = folder / "references.json"
catalog.write_text(json.dumps(dict(portfolio_id=7,version=1,references=[])))
catalog.chmod(0o600)
cfg.write_text(json.dumps({**json.loads(cfg.read_text()),"broker_reference_path":str(catalog)}))
from backend.services.action.ownership import stored_account_ref
from backend.services.portfolio_history.period_estimates import owner_digest
from types import SimpleNamespace
ref = stored_account_ref(7, SimpleNamespace(broker="snowball",broker_account_id="test",platform="IBKR"))
publish(folder, Evidence(version=1, portfolio_id=7, source="IBKR", account_ref=ref,
    owner_digest=owner_digest(7, "IBKR", "test", ref),
    reviewed=[dict(period=dict(start="2026-01-01",end="2026-01-11"),
        opening_date="2025-12-31",closing_date="2026-01-10",opening="100",closing="131.567891",
        flows=[dict(day="2026-01-01",amount="20",key="b"*64)], evidence=["c"*64],
        assumptions=["SYNTHETIC_CASH_ONLY"])]))
"""
    python = os.environ["WP_BUSINESS_PYTHON"]
    root = Path(__file__).resolve().parents[2]
    subprocess.run([python, "-c", fixture, str(tmp_path), "yes" if qualified_account else "no"],
                   cwd=root, check=True,
                   env={**os.environ, "PYTHONPATH": os.pathsep.join((str(root), str(root / "backend"))),
                        "PYTHON_DOTENV_DISABLED": "1", "PUBLIC_DEMO_MODE": "false",
                        "WEALTHPILOT_DB_PATH": str(tmp_path / "shared.db")})
    config = tmp_path / "config.json"
    settings = SimpleNamespace(real_config=str(config), mock_database=None, business_python=python,
                               portfolio_id=7, web_base_url="https://mini.example.ts.net")
    database = tmp_path / "shared.db"
    before = database.read_bytes()

    async def run():
        async with Client(create_server(settings), mode="legacy") as client:
            tool = {item.name: item for item in (await client.list_tools()).tools}[TOOL]
            assert tool.annotations.read_only_hint and not tool.annotations.open_world_hint
            assert not tool.annotations.destructive_hint

            async def read(**changes):
                output = await client.call_tool(TOOL, {"request": {"period": DATES, **changes}})
                assert not output.is_error, output.content
                value = output.structured_content or json.loads(output.content[0].text)
                jsonschema.validate(value, tool.output_schema)
                return value

            async def error(code, **changes):
                output = await client.call_tool(TOOL, {"request": {"period": DATES, **changes}})
                assert output.is_error and code in output.content[0].text

            first = await read(limit=1)
            assert tuple(row["source"] for row in first["sources"]) == SOURCES
            assert "conditional_estimates" not in first
            assert "decision_reference" not in first
            assert await read(limit=1, include_broker_reference=False) == first
            enriched = await read(limit=1, include_broker_reference=True)
            estimate, = enriched.pop("conditional_estimates")
            decision = enriched.pop("decision_reference")
            assert decision["decision_portfolio"]["full_six_source_net_gain"]["status"] == "UNKNOWN"
            assert all(row["source_coverage"] == "ACCOUNT_ONLY" for row in
                       (a["conditional_estimate"] for a in decision["accounts"] if a["conditional_estimate"]))
            assert enriched == first
            assert estimate["performance"]["net_investment_gain"]["value"] == "11.567891"
            assert estimate["performance"]["net_investment_gain"]["status"] == "ESTIMATED"
            filtered = await read(account_ref="wealth:6", include_broker_reference=True)
            assert "conditional_estimates" not in filtered
            assert "decision_reference" not in filtered
            assert first["portfolio"]["net_investment_gain"]["status"] == "UNKNOWN"
            assert first["portfolio"]["net_investment_gain"]["value"] is None
            if qualified_account:
                assert first["subset"]["performance"]["net_investment_gain"]["status"] == "PARTIAL"
            else:
                assert first["subset"] is None
            assert first["next_cursor"] and len(first["instruments"]) == 1
            second = await read(cursor=first["next_cursor"], limit=1)
            assert first["evidence_digest"] == second["evidence_digest"]
            assert second["instruments"][0]["instrument_ref"] != first["instruments"][0]["instrument_ref"]
            assert first["portfolio"] == second["portfolio"]
            await error("PERFORMANCE_RESULT_CHANGED", cursor=first["next_cursor"], dimension="instrument")

            account = await read(dimension="account", account_ref="wealth:6")
            measure = account["selected_account"]["performance"]["net_investment_gain"]
            rate = account["selected_account"]["performance"]["modified_dietz"]
            if qualified_account:
                assert measure["value"] == "11.123456" and measure["display"] == "11.12"
                assert rate["value"] == "0.05561728" and rate["status"] == "ESTIMATED"
                assert rate["display"] == "5.56%"
            else:
                assert measure["value"] is None and measure["status"] == "UNKNOWN"
                assert rate["value"] is None and rate["status"] == "UNKNOWN"
            assert (await read(dimension="portfolio"))["portfolio"] == first["portfolio"]
            assert (await read(dimension="category"))["categories"]
            assert (await read(dimension="instrument", instrument_ref="SPY:US"))["instruments"]
            await error("PERFORMANCE_ACCOUNT_NOT_FOUND", dimension="account", account_ref="wealth:19")
            await error("PERFORMANCE_ACCOUNT_NOT_FOUND", dimension="account", account_ref="account_" + "f" * 20)
            await error("PERFORMANCE_INSTRUMENT_NOT_FOUND", dimension="instrument", instrument_ref="OTHER:US")
            missing = await read(period={"dates": {"start_date": "2025-01-01", "end_date_inclusive": "2025-01-02"}})
            assert missing["portfolio"]["modified_dietz"]["value"] is None
            assert all(row["coverage"] == "UNKNOWN" for row in missing["sources"])
            denied = await client.call_tool(TOOL, {"request": {"period": DATES, "portfolio_id": 8}})
            assert denied.is_error

    asyncio.run(run())
    assert database.read_bytes() == before
