from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
import json
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

from backend.scripts.ingest_gmail_statements import import_sandbox
from backend.services.consumption import gmail_sync
from backend.services.consumption.gmail_collector import CCB, GmailRequestError


def test_shanghai_schedule_includes_weekends():
    jobs = []
    scheduler = SimpleNamespace(add_job=lambda func, **kw: jobs.append(kw))
    runtime = object.__new__(gmail_sync.SyncRuntime)
    runtime.contract = None
    runtime.hsbc_source = None
    runtime.cron = False
    gmail_sync.register_scheduler(scheduler, runtime)
    assert not jobs
    runtime.cron = True
    gmail_sync.register_scheduler(scheduler, runtime)
    trigger = jobs[0]["trigger"]
    zone = gmail_sync.SHANGHAI
    saturday = trigger.get_next_fire_time(None, datetime(2026, 11, 27, 10, tzinfo=zone))
    sunday = trigger.get_next_fire_time(saturday, saturday)
    assert saturday == datetime(2026, 11, 28, 9, tzinfo=zone)
    assert sunday == datetime(2026, 11, 29, 9, tzinfo=zone)


def test_run_retry_concurrency_durable_receipts_and_bank_isolation(tmp_path, monkeypatch):
    import_sandbox(tmp_path)
    config = dict(archive=str(tmp_path), oauth_state=str(tmp_path),
                  isolated_db=str(tmp_path / "p2-sandbox/gmail-consumption.sqlite3"), manual_cmb=[])
    runtime = gmail_sync.SyncRuntime(config)
    assert runtime.status() is None and not (tmp_path / "gmail-runs.sqlite3").exists()
    ready, proceed = Event(), Event()
    attempts = []

    def refresh(_):
        ready.set()
        assert proceed.wait(5)
        return object()

    def collect(_gmail, _archive, kinds, *_args, **_kw):
        kind, = kinds
        attempts.append(kind)
        if kind == CCB:
            raise GmailRequestError(503)
        return {kind.value: {"parse_failed": 0, "missing_payload": 0, "latest_statement_date": "2026-11-12"}}

    monkeypatch.setattr(gmail_sync, "refresh", refresh)
    monkeypatch.setattr(gmail_sync, "AuthorizedSession", lambda _: nullcontext(object()))
    monkeypatch.setattr(gmail_sync, "collect", collect)
    monkeypatch.setattr(gmail_sync.time, "sleep", lambda _: None)
    running = runtime.start("request-test-0001", trigger="mcp")
    assert running["state"] == "RUNNING" and ready.wait(3)
    with ThreadPoolExecutor(1) as pool:
        concurrent = pool.submit(gmail_sync.SyncRuntime(config).start, "request-test-0002", trigger="mcp").result()
    assert concurrent["run_id"] == running["run_id"]
    proceed.set()
    deadline = monotonic() + 5
    while runtime.status()["state"] == "RUNNING" and monotonic() < deadline:
        sleep(0.02)
    first = gmail_sync.SyncRuntime(config).start("request-test-0001", trigger="mcp")
    assert first["state"] == "PARTIAL" and first["authorization"] == "REFRESHED"
    assert first["banks"]["CCB_CREDIT"]["error"] == "GMAIL_HTTP_503" and attempts.count(CCB) == 3
    assert first["banks"]["CMB_CREDIT"]["state"] == "OK"
    assert first["import"]["new"] == 0 and first["notify"] is False


def test_read_bridge_uses_active_amounts_exact_interval_and_no_writes(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import consumption_mcp
    from backend.services.consumption.classification_design import PrimaryCategory
    from backend.services.consumption.gmail_auth import write_private
    from backend.services.consumption.manual_events import ManualConsumptionSpec, upsert_manual_consumption

    import_sandbox(tmp_path)
    business = tmp_path / "p2-sandbox/gmail-consumption.sqlite3"
    config = dict(archive=str(tmp_path), oauth_state=str(tmp_path), isolated_db=str(business), manual_cmb=[])
    runtime = gmail_sync.SyncRuntime(config)
    with runtime.session(write=True) as session:
        for suffix, day, amount in (("first", date(2026, 11, 1), "100"), ("second", date(2026, 11, 15), "50")):
            upsert_manual_consumption(session, ManualConsumptionSpec(
                id="manual-" + suffix, occurred_on=day, amount=Decimal(amount),
                description="fixture", primary_category=PrimaryCategory.HOUSING, secondary_category="RENT",
            ))
    token = "test-token-" + "a" * 40
    config_path, token_path = tmp_path / "config.json", tmp_path / "token"
    write_private(config_path, json.dumps(config).encode())
    write_private(token_path, token.encode())
    monkeypatch.setenv(gmail_sync.CONFIG_ENV, str(config_path))
    monkeypatch.setenv("WEALTHPILOT_CONSUMPTION_MCP_TOKEN_FILE", str(token_path))
    app = FastAPI()
    app.include_router(consumption_mcp.router)
    client = TestClient(app)
    assert client.get("/quality").status_code == 403
    headers = {"Authorization": "Bearer " + token}
    before = business.read_bytes()
    data = client.post("/statistics", json={"start_date": "2026-11-10", "end_date": "2026-11-20"}, headers=headers).json()
    assert Decimal(data["period_total_cny"]) == Decimal("50")
    assert data["months"][0]["comparison_reason"] == "PARTIAL_START"
    assert data["complete_month_count"] == 0
    detail = client.post("/details", json={"min_amount_cny": "55"}, headers=headers).json()
    assert detail["total"] == 1 and Decimal(detail["items"][0]["amount_cny"]) == Decimal("100")
    assert before == business.read_bytes() and runtime.status() is None


def test_revoked_authorization_is_terminal_and_requires_reauthorization(tmp_path, monkeypatch):
    from google.auth.exceptions import RefreshError

    import_sandbox(tmp_path)
    db = tmp_path / "p2-sandbox/gmail-consumption.sqlite3"
    runtime = gmail_sync.SyncRuntime(dict(archive=str(tmp_path), oauth_state=str(tmp_path),
                                          isolated_db=str(db), manual_cmb=[]))

    def rejected(_):
        raise RefreshError("synthetic provider detail", {"error": "invalid_grant"})

    monkeypatch.setattr(gmail_sync, "refresh", rejected)
    before = db.read_bytes()
    runtime.start("request-test-revoked", trigger="mcp")
    deadline = monotonic() + 5
    result = runtime.status()
    while result["state"] == "RUNNING" and monotonic() < deadline:
        sleep(0.02)
        result = runtime.status()
    assert result["state"] == "FAILED" and result["authorization"] == "REAUTH_REQUIRED"
    assert "synthetic provider detail" not in repr(result) and before == db.read_bytes()
