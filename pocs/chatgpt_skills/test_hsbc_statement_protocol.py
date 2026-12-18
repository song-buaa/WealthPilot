"""Exercise ChatGPT file metadata and statement confirmation over MCP."""
import asyncio
import json
from types import SimpleNamespace

from mcp import Client

from pocs.chatgpt_skills.hsbc_statement import StatementClient
from pocs.chatgpt_skills.server import create_server


def test_statement_pair_is_opt_in_and_has_file_metadata(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("x" * 40)
    token.chmod(0o600)
    config = tmp_path / "bridge.json"
    config.write_text(json.dumps({"base_url": "http://127.0.0.1:8790", "token_file": str(token)}))
    config.chmod(0o600)
    calls = []
    preview = "preview_hsbc_statement"
    commit = "commit_hsbc_statement"
    pdf = {"file_id": "fixture_id", "download_url": "https://files.oaiusercontent.com/synthetic.pdf"}

    def bridge(self, path, data, *, headers, safe_errors, timeout):
        assert self.base == "http://127.0.0.1:8790/api/wealth/hsbc-statement"
        assert headers == {"X-WealthPilot-Portfolio": "7"} and timeout == 20
        calls.append((path, data))
        return {"status": "fixture"}

    monkeypatch.setattr(StatementClient, "_call", bridge)

    def settings(enabled):
        return SimpleNamespace(real_config=str(tmp_path / "unused"), mock_database=None,
                               web_base_url="", portfolio_id=7, manual_wealth_config=config,
                               enable_hsbc_statement=enabled)

    async def run():
        async with Client(create_server(settings(False)), mode="legacy") as client:
            before = {t.name: t for t in (await client.list_tools()).tools}
        async with Client(create_server(settings(True)), mode="legacy") as client:
            after = {t.name: t for t in (await client.list_tools()).tools}
            assert set(after) - set(before) == {preview, commit}
            assert {key: after[key] for key in before} == before
            assert after[preview].meta["openai/fileParams"] == ["file"]
            schema = after[preview].input_schema
            file_schema = schema["$defs"][next(x["$ref"] for x in schema["properties"]["file"]["anyOf"] if "$ref" in x).split("/")[-1]]
            assert set(file_schema["properties"]) == {"file_id", "download_url", "mime_type", "file_name"}
            assert set(file_schema["required"]) == {"file_id", "download_url"}
            assert after[preview].annotations.open_world_hint
            assert not after[commit].annotations.read_only_hint
            assert (await client.call_tool(preview, {"file": {"file_id": "missing-url"}})).is_error
            assert (await client.call_tool(commit, {"preview_token": "x", "fingerprint": "f",
                                                   "confirmation": "confirm", "file": pdf})).is_error
            assert not calls
            assert not (await client.call_tool(preview, {"file": pdf})).is_error
            assert calls[0] == ("/preview", {"file": {**pdf, "mime_type": "", "file_name": ""}})
            cal = {"balance_date": "2026-12-18", "savings_hkd": "100.00", "savings_usd": "0", "term_hkd": "1000"}
            assert (await client.call_tool(preview, {"file": pdf, "calibration": cal})).is_error
            assert (await client.call_tool(preview, {})).is_error
            assert not (await client.call_tool(preview, {"calibration": cal})).is_error
            assert calls[-1] == ("/preview", {"calibration": cal})
            args = {"preview_token": "x", "fingerprint": "f", "confirmation": "按原文确认"}
            assert not (await client.call_tool(commit, args)).is_error
            assert calls[-1] == ("/commit", args)

    asyncio.run(run())
