"""Exercise daily wealth archive discovery and dispatch over the MCP protocol."""
import asyncio
import json
from types import SimpleNamespace

from mcp import Client

from pocs.chatgpt_skills import daily_wealth
from pocs.chatgpt_skills.server import BusinessClient, create_server


def test_daily_wealth_read_only_contract(tmp_path, monkeypatch):
    calls = []
    archived = {"status": "ARCHIVED", "quality": "PARTIAL", "markdown": "Synthetic report"}

    def read(folder, portfolio_id, **filters):
        calls.append((folder, portfolio_id, filters))
        if filters["revision"] == 99:
            raise OSError("/private/archive")
        if filters["start_date"] is None:
            return archived
        return {"missing_dates": ["2026-12-19"], "trend": []}

    def forbid_worker(*args, **kwargs):
        raise AssertionError("Archive reads must not start the Worker")

    monkeypatch.setattr(daily_wealth, "read_archive", read)
    monkeypatch.setattr(BusinessClient, "call", forbid_worker)

    def settings(enabled):
        return SimpleNamespace(real_config=str(tmp_path / "real.json"), portfolio_id=7,
                               mock_database=None, web_base_url="", enable_daily_wealth_report=enabled)

    async def exercise():
        name = "get_daily_wealth_report"
        async with Client(create_server(settings(False)), mode="legacy") as client:
            baseline = {tool.name: tool for tool in (await client.list_tools()).tools}
        async with Client(create_server(settings(True)), mode="legacy") as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert set(tools) == {*baseline, name}
            assert {key: tools[key] for key in baseline} == baseline
            assert tools[name].annotations.read_only_hint
            assert not tools[name].annotations.open_world_hint
            for arguments in ({"date": "2026-02-30"}, {"start_date": "2026-12-18"},
                              {"start_date": "2025-01-01", "end_date": "2026-12-19"},
                              {"date": "2026-12-19", "end_date": "2026-12-20"},
                              {"start_date": "2026-12-20", "end_date": "2026-12-19"},
                              {"date": "2026-12-19", "revision": "2"}):
                assert (await client.call_tool(name, arguments)).is_error
            assert not calls
            default = await client.call_tool(name, {})
            assert not default.is_error and json.loads(default.content[0].text) == archived
            assert calls[-1][2]["date"] is None
            result = await client.call_tool(name, {"date": "2026-12-19", "revision": 2})
            assert not result.is_error and json.loads(result.content[0].text) == archived
            assert calls[-1] == (tmp_path, 7, dict(date="2026-12-19", revision=2, start_date=None,
                                                  end_date=None, limit=31, offset=0))
            result = await client.call_tool(name, {"start_date": "2026-12-18", "end_date": "2026-12-19",
                                                   "offset": 1, "limit": 1})
            assert not result.is_error and json.loads(result.content[0].text)["missing_dates"] == ["2026-12-19"]
            assert calls[-1][2]["offset"] == 1
            error = await client.call_tool(name, {"date": "2026-12-19", "revision": 99})
            assert error.is_error and "DAILY_WEALTH_ARCHIVE_UNAVAILABLE" in str(error.content)
            assert "/private/" not in str(error.content)

    asyncio.run(exercise())


def test_actual_archive_is_read_without_mutation(tmp_path):
    from contextlib import closing
    from backend.services.daily_wealth.service import DailyArchive, GATE
    from tests.test_daily_wealth_archive import source
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    (tmp_path / "data").mkdir(mode=0o700)
    root = tmp_path / "data" / "daily-wealth"
    root.mkdir(mode=0o700)
    gate = config / GATE
    gate.write_text(json.dumps(dict(enabled=True, portfolio_id=7, first_business_date="2026-12-20",
                                   root=str(root), quota_bytes=64 * 1024**2)))
    gate.chmod(0o600)
    with closing(DailyArchive(root, 7, 64 * 1024**2)) as a:
        a.capture("2026-12-20", source())
        a.publish("2026-12-20")
    settings = SimpleNamespace(real_config=str(config / "real.json"), portfolio_id=7,
                               mock_database=None, web_base_url="", enable_daily_wealth_report=True)
    def files():
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
    before = files()
    async def exercise():
        async with Client(create_server(settings), mode="legacy") as client:
            result = await client.call_tool("get_daily_wealth_report", {"date": "2026-12-20"})
            assert not result.is_error
            report = json.loads(result.content[0].text)
            assert report["status"] == "ARCHIVED" and report["markdown"].count("\n## ") == 8
            assert "snapshot" not in report
            missing = await client.call_tool("get_daily_wealth_report", {"date": "2026-12-21"})
            assert json.loads(missing.content[0].text)["status"] == "MISSING"
    asyncio.run(exercise())
    assert files() == before
