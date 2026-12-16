"""Isolated discovery and authenticated bridge checks with a simulated Owner."""
import asyncio
import json
from types import SimpleNamespace

from mcp import Client

from pocs.chatgpt_skills.manual_wealth import ManualWealthClient
from pocs.chatgpt_skills.server import BusinessClient, create_server


TOKEN = "m" * 40
CONFIRMATION = "确认更新 abcdef123456"
UPDATE = dict(asset_ref="manual:fixture", record_version="v1", currency="USD",
              original_value="123.4500", value_as_of="2026-12-01", update_source="MANUAL")
PREFIX = "/api/wealth/manual-update"


def test_manual_wealth_discovery_confirmation_and_bridge(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text(TOKEN)
    token.chmod(0o600)
    config = tmp_path / "bridge.json"
    config.write_text(json.dumps({"base_url": "http://127.0.0.1:8790", "token_file": str(token)}))
    config.chmod(0o600)

    calls = []
    def transport(self, path, data, *, headers, safe_errors):
        assert self.base == "http://127.0.0.1:8790" + PREFIX
        assert self.token == TOKEN and headers == {"X-WealthPilot-Portfolio": "7"}
        if path == "/preview":
            calls.append(("preview", data["updates"]))
            return dict(preview_token="preview", fingerprint="abcdef123456", required_confirmation=CONFIRMATION)
        assert path == "/commit"
        calls.append(("commit", data["confirmation"]))
        if data["confirmation"] != CONFIRMATION:
            raise ValueError("MANUAL_WEALTH_CONFIRMATION_REQUIRED")
        return dict(saved=True)

    def forbid_worker(*args, **kwargs):
        raise AssertionError("Would call the read Worker")

    monkeypatch.setattr(ManualWealthClient, "_call", transport)
    monkeypatch.setattr(BusinessClient, "call", forbid_worker)

    def settings(bridge=None):
        return SimpleNamespace(real_config=str(tmp_path / "unused"), mock_database=None,
                               business_python="unused", web_base_url="", portfolio_id=7,
                               manual_wealth_config=bridge)

    async def exercise():
        async with Client(create_server(settings()), mode="legacy") as client:
            baseline = {tool.name: tool for tool in (await client.list_tools()).tools}
        async with Client(create_server(settings(config)), mode="legacy") as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            preview_name = "preview_manual_wealth_update"
            commit_name = "commit_manual_wealth_update"
            assert set(tools) - set(baseline) == {preview_name, commit_name}
            assert {key: tools[key] for key in baseline} == baseline
            assert tools[commit_name].input_schema["additionalProperties"] is False
            assert tools[preview_name].input_schema["additionalProperties"] is False
            assert not tools[commit_name].annotations.read_only_hint
            assert tools[preview_name].annotations.read_only_hint
            for updates in [[dict(UPDATE, original_value=1)], [dict(UPDATE, value_as_of="2026-02-30")],
                            [dict(UPDATE, unexpected=True)]]:
                assert (await client.call_tool(preview_name, {"updates": updates})).is_error
            assert (await client.call_tool(preview_name, {"updates": [UPDATE], "snapshot_id": "historical"})).is_error
            assert not calls
            result = await client.call_tool(preview_name, {"updates": [UPDATE]})
            assert not result.is_error
            assert calls == [("preview", [UPDATE])]
            args = dict(preview_token="preview", fingerprint="abcdef123456", confirmation=CONFIRMATION)
            assert (await client.call_tool(commit_name, dict(args, confirmed=True))).is_error
            assert calls == [("preview", [UPDATE])]
            wrong = await client.call_tool(commit_name, dict(args, confirmation="wrong"))
            assert wrong.is_error and "MANUAL_WEALTH_CONFIRMATION_REQUIRED" in str(wrong.content)
            assert not (await client.call_tool(commit_name, args)).is_error
            assert calls[-1] == ("commit", CONFIRMATION)

    asyncio.run(exercise())
