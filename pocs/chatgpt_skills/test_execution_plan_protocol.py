"""S6 MCP transport and authorization boundary, using a synthetic evaluator."""
import asyncio
import json
import socket
import sys
from types import ModuleType, SimpleNamespace

from mcp import Client
from pydantic import BaseModel, ConfigDict, StrictInt

from pocs.chatgpt_skills.server import BusinessClient, create_server


def test_execution_plan_discovers_one_read_only_tool_and_uses_local_evaluator(monkeypatch):
    class PlanRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        target: StrictInt

    requests = []

    def evaluate(request):
        assert isinstance(request, PlanRequest)
        requests.append(request.target)
        if request.target < 0:
            raise ValueError("opaque private diagnostic")
        return {"status": "PARTIAL", "remaining_units": request.target}

    backend = ModuleType("backend.services.execution_plan.evaluation")
    backend.PlanRequest = PlanRequest
    backend.evaluate = evaluate
    monkeypatch.setitem(sys.modules, backend.__name__, backend)

    def forbidden(*args, **kwargs):
        raise AssertionError("S6 tried to call a Worker or network")

    monkeypatch.setattr(BusinessClient, "call", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)

    async def run():
        server = create_server(SimpleNamespace(real_config="not-opened", web_base_url=""))
        assert "Use evaluate_execution_plan" in server.instructions
        async with Client(server, mode="legacy") as client:
            tools = (await client.list_tools()).tools
            matches = [tool for tool in tools if tool.name == "evaluate_execution_plan"]
            assert len(matches) == 1
            tool, = matches
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.open_world_hint is False
            assert tool.annotations.destructive_hint is False
            assert tool.annotations.idempotent_hint is True
            assert set(tool.input_schema["properties"]) == {"request"}
            for request in ({"target": "5"}, {"target": 5, "authorize_trade": True}):
                assert (await client.call_tool(tool.name, {"request": request})).is_error
            assert not requests
            response = await client.call_tool(tool.name, {"request": {"target": 5}})
            assert not response.is_error
            value = response.structured_content or json.loads(response.content[0].text)
            assert value == {"status": "PARTIAL", "remaining_units": 5}
            failed = await client.call_tool(tool.name, {"request": {"target": -1}})
            assert failed.is_error and "EXECUTION_PLAN_INVALID" in str(failed.content)
            assert "opaque private diagnostic" not in str(failed.content)
            assert requests == [5, -1]

    asyncio.run(run())


def test_execution_plan_actual_schema_and_progress_use_confirmed_evidence(monkeypatch):
    """Exercise the real S6 model and calculation in the standalone MCP environment."""
    from decimal import Decimal

    from backend.services.execution_plan.evaluation import PlanRequest

    def forbidden(*args, **kwargs):
        raise AssertionError("S6 tried to call a Worker or network")

    monkeypatch.setattr(BusinessClient, "call", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)

    scope = {"account": "fixture-account", "symbol": "EXAMPLE:US", "side": "SELL", "currency": "USD"}
    fill = {**scope, "ref": "fixture-fill", "linked": True, "quantity": "245"}
    order = {**scope, "ref": "fixture-order", "linked": True, "quantity": "80", "state": "ACTIVE"}
    request = {
        **scope, "purpose": "EXIT", "starting_quantity": "790", "target_quantity": "640",
        "price": "17", "lot": "1", "fee": "3", "net_sellable": "42",
        "deadline": 5, "elapsed_session": 2, "due_quantity": "410", "as_of": "2026-01-06",
        "stages": [{"session": 0, "cumulative_quantity": "170"},
                   {"session": 2, "cumulative_quantity": "410"},
                   {"session": 5, "cumulative_quantity": "640"}],
        "fills": [fill, fill], "orders": [order],
    }

    async def run():
        server = create_server(SimpleNamespace(real_config="not-opened", web_base_url=""))
        async with Client(server, mode="legacy") as client:
            tools = (await client.list_tools()).tools
            tool = next(t for t in tools if t.name == "evaluate_execution_plan")
            discovered = tool.input_schema["properties"]["request"]
            if "$ref" in discovered:
                discovered = tool.input_schema["$defs"][discovered["$ref"].split("/")[-1]]
            model = PlanRequest.model_json_schema()
            assert discovered["additionalProperties"] is False
            assert set(discovered["properties"]) == set(model["properties"])
            invalid = {"request": {**request, "orders": [{"state": "ACTIVE"}]}}
            assert (await client.call_tool(tool.name, invalid)).is_error
            response = await client.call_tool(tool.name, {"request": request})
            assert not response.is_error, response.content
            value = response.structured_content or json.loads(response.content[0].text)
            assert value["execution_authorized"] is False
            assert Decimal(str(value["progress"]["due_uncovered"])) == 85
            assert Decimal(str(value["progress"]["remaining"])) == 395
            assert Decimal(str(value["progress"]["new_quantity_cap"])) == 42

            unverified_request = {key: val for key, val in request.items() if key != "orders"}
            unknown = await client.call_tool(tool.name, {"request": unverified_request})
            assert not unknown.is_error, unknown.content
            result = unknown.structured_content or json.loads(unknown.content[0].text)
            assert result["status"] == "PARTIAL"
            assert result["progress"]["due_uncovered"] is None
            assert result["progress"]["new_quantity_cap"] is None
            assert result["execution_authorized"] is False

    asyncio.run(run())
