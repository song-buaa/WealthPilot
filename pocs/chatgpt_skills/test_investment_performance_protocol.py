"""D before C integration: real MCP discovery against an isolated test receiver."""
import asyncio
import json

from mcp import Client
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
import pytest
from pydantic import ValidationError

from pocs.chatgpt_skills.contracts import InvestmentPerformanceQuery
from pocs.chatgpt_skills.server import _register_investment_performance


PRESET = {"preset": {"kind": "quarter", "selection": "previous"}}
ACCOUNT = "account_" + "a" * 20
DATES = {"dates": {"start_date": "2026-01-01", "end_date_inclusive": "2026-02-28"}}


@pytest.mark.parametrize("period", [
    {"preset": {"kind": "ytd", "selection": "previous"}},
    {"preset": {"kind": "day"}},
    {"preset": {"kind": "week"}, **DATES},
    {"dates": {"start_date": "2026-1-01", "end_date_inclusive": "2026-02-28"}},
    {"dates": {"start_date": "2026-02-29", "end_date_inclusive": "2026-03-01"}},
    {"dates": {"start_date": "2026-02-28", "end_date_inclusive": "2026-01-01"}},
    {"dates": {"start_date": "9999-12-31", "end_date_inclusive": "9999-12-31"}},
    {"dates": {"start_date": "2026-01-01T00:00:00", "end_date_inclusive": "2026-02-28"}},
])
def test_invalid_period_is_rejected(period):
    with pytest.raises(ValidationError):
        InvestmentPerformanceQuery.model_validate({"period": period})


@pytest.mark.parametrize("changes", [
    {"portfolio_id": 17}, {"path": "/tmp/other.sqlite"}, {"sql": "select 1"}, {"scope": "all_accounts"},
    {"dimension": "other"}, {"dimension": "category", "instrument_ref": "AAPL:US"},
    {"dimension": "account", "account_ref": "123456"}, {"dimension": "portfolio", "account_ref": ACCOUNT},
    {"dimension": "instrument", "instrument_ref": "../../other"},
    {"dimension": "portfolio", "cursor": "continued"}, {"limit": True}, {"limit": "30"},
    {"limit": 101}, {"limit": 0},
])
def test_invalid_selector_or_extra_argument_is_rejected(changes):
    with pytest.raises(ValidationError):
        InvestmentPerformanceQuery.model_validate({"period": PRESET, **changes})


def test_bank_ref_is_forwarded_without_account_id_conversion():
    request = InvestmentPerformanceQuery.model_validate({
        "period": PRESET, "dimension": "account", "account_ref": "wealth:19",
    })
    assert request.model_dump(mode="json")["account_ref"] == "wealth:19"


def test_discovery_and_transport_preserve_opaque_results_without_rounding():
    # Arbitrary sentinel fields are deliberate. C owns the actual output DTO.
    result = {
        "fixture_amount": "123.4567890123456789",
        "fixture_rate": "0.01234567890123456789",
        "fixture_coverage": [
            {"reason": "PARTIAL", "qualifier": "ESTIMATE", "value": "12.34567891"},
            {"reason": "UNKNOWN", "value": None},
        ],
    }
    calls = []

    class Receiver:
        def call(self, operation, arguments):
            calls.append((operation, arguments))
            if arguments.get("cursor") == "stale":
                raise ToolError("RESULT_CHANGED")
            return result

    async def run():
        server = MCPServer("isolated D protocol")
        _register_investment_performance(server, Receiver(), {"securitySchemes": [{"type": "noauth"}]})
        async with Client(server, mode="legacy") as client:
            tools = (await client.list_tools()).tools
            assert [tool.name for tool in tools] == ["get_investment_performance"]
            tool = tools[0]
            assert tool.annotations.read_only_hint and not tool.annotations.open_world_hint
            assert not tool.annotations.destructive_hint
            assert "Modified Dietz" in tool.description
            for dimension in ("all", "portfolio", "account", "category", "instrument"):
                request = {"period": DATES, "dimension": dimension}
                if dimension in {"account", "instrument"}:
                    request["account_ref"] = ACCOUNT
                if dimension == "instrument":
                    request["instrument_ref"] = "AAPL:US"
                output = await client.call_tool(tool.name, {"request": request})
                assert not output.is_error
                assert (output.structured_content or json.loads(output.content[0].text)) == result
                assert calls[-1] == (tool.name, InvestmentPerformanceQuery.model_validate(request).model_dump(mode="json"))
            invalid = await client.call_tool(tool.name, {"request": {"period": PRESET, "portfolio_id": 12}})
            assert invalid.is_error and len(calls) == 5
            stale = await client.call_tool(tool.name, {"request": {"period": PRESET, "cursor": "stale"}})
            assert stale.is_error and "RESULT_CHANGED" in stale.content[0].text

    asyncio.run(run())
