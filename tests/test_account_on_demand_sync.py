"""Original account claim and protected HTTP routes on an isolated SQLite file."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from tests.test_u1_asset_views import context  # noqa: F401


@pytest.fixture
def account_api(context, monkeypatch, tmp_path):
    from backend.api import broker_sync
    from backend.core import demo_mode
    from backend.services.restricted_sync import SyncExecutor

    calls = []
    fixture_factory = context.service().executor.factory

    def factory(broker):
        calls.append(broker)
        return fixture_factory(broker)

    factory.restricted = False

    def executor():
        return SyncExecutor(("tiger", "binance"), 7, factory, session_factory=context.sessions,
            account_resolver=lambda db, broker: "fixture")

    monkeypatch.setattr(broker_sync, "_executor", executor)
    monkeypatch.setattr(broker_sync, "get_session", context.sessions)
    monkeypatch.setattr(demo_mode, "PUBLIC_DEMO_MODE", False)
    monkeypatch.setenv("WEALTHPILOT_ACCOUNT_SYNC_APPROVAL_FILE", str(tmp_path / "approval.json"))
    monkeypatch.setenv("WEALTHPILOT_ENABLED_SYNC_BROKERS", "tiger,binance")
    token = tmp_path / "prepare-token"
    token.write_text("a" * 48)
    token.chmod(0o600)
    monkeypatch.setenv("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE", str(token))
    app = FastAPI()
    app.include_router(broker_sync.router)
    with TestClient(app, headers={"Authorization": "Bearer " + "a" * 48}) as client:
        def post(action, data, **kwargs):
            return client.post("/account-sync/" + action, json=data, **kwargs)

        yield post, executor, calls, tmp_path / "approval.json"


def approval(path, ref, *, request="first", broker="tiger", age=0, portfolio=7):
    now = datetime.now(timezone.utc) - timedelta(minutes=age)
    path.write_text(json.dumps(dict(operation="account_sync", portfolio_id=portfolio,
        request_id=request, broker=broker, account_ref=ref, approved_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=4)).isoformat())))
    path.chmod(0o600)


def test_protected_start_requires_local_bound_approval_and_replays(context, account_api):
    post, _, calls, path = account_api
    body = {"broker": "tiger", "request_id": "first"}
    ref = post("status", {"broker": "tiger"}).json()["items"][0]["account_ref"]
    assert post("start", body, headers={"Authorization": "wrong"}).status_code == 403
    assert post("start", body | {"confirmed": True}).status_code == 422
    assert post("start", {"request_id": "first"}).status_code == 422
    assert post("start", body).json()["detail"] == "ACCOUNT_SYNC_APPROVAL_REQUIRED"
    approval(path, ref, portfolio=8)
    assert post("start", body).json()["detail"] == "ACCOUNT_SYNC_APPROVAL_MISMATCH"
    approval(path, ref, age=6)
    assert post("start", body).json()["detail"] == "ACCOUNT_SYNC_APPROVAL_EXPIRED"
    approval(path, ref)
    assert post("start", body | {"broker": "binance"}).json()["detail"] == "ACCOUNT_SYNC_APPROVAL_MISMATCH"
    path.chmod(0o644)
    assert post("start", body).json()["detail"] == "ACCOUNT_SYNC_APPROVAL_REQUIRED"
    private = path.with_name("operator-file.json")
    approval(private, ref)
    path.unlink()
    path.symlink_to(private)
    assert post("start", body).json()["detail"] == "ACCOUNT_SYNC_APPROVAL_REQUIRED"
    path.unlink()
    assert not calls
    with context.sessions() as db:
        assert db.query(context.Run).count() == 0
    approval(path, ref)
    started = post("start", {"account_ref": ref, "request_id": "first"})
    assert started.status_code == 200, started.text
    run = started.json()["run_id"]
    assert started.json()["state"] == "running"
    path.unlink()
    assert post("start", body).json()["run_id"] == run
    assert post("start", body | {"broker": "binance"}).json()["detail"] == "ACCOUNT_SYNC_REQUEST_CONFLICT"
    polled = post("status", {"request_id": "first"}).json()
    assert polled["items"][0]["run"]["state"] == "success"
    assert polled["items"][0]["last_good"]["run_id"] == run
    assert "fixture" not in json.dumps(polled["items"][0]["run"])
    assert calls == ["tiger"]
    assert post("status", {"run_id": run+100}).status_code == 404


def test_same_claim_concurrent_retry_cron_and_expiry(context, account_api):
    from services.broker_sync.repository import SyncBusy, SyncReusable

    post, executor, calls, path = account_api
    ref = post("status", {"broker": "tiger"}).json()["items"][0]["account_ref"]
    assert not calls
    approval(path, ref)

    def reserve():
        from backend.services.broker_sync.account_sync import authorize

        instance = executor()
        try:
            return instance.reserve_account("tiger", "fixture", "first",
                lambda: authorize(7, "tiger", ref, "first")), instance
        except SyncReusable as exc:
            return exc.run_id, None

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda _: reserve(), range(2))
    assert a[0] == b[0]
    assert sum(instance is not None for _, instance in (a, b)) == 1
    run = a[0]
    assert executor().reserve("tiger", "cron") == ([], ["tiger"])
    with pytest.raises(SyncBusy) as busy:
        executor().reserve_account("tiger", "fixture", "second", lambda: None)
    assert busy.value.run_id == run
    with context.sessions() as db:
        row = db.get(context.Run, run)
        meta = json.loads(row.context_json)
        meta["lease_until"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        row.context_json = json.dumps(meta)
        db.commit()
    assert post("status", {"request_id": "first"}).json()["items"][0]["run"]["reason_code"] == "SYNC_LEASE_EXPIRED"
    assert post("start", {"request_id": "first", "broker": "tiger"}).json()["run_id"] == run
    cron = executor()
    jobs, busy = cron.reserve("tiger", "cron")
    assert not busy and jobs[0]["run_id"] != run
    stale = a[1] or b[1]
    stale.execute("tiger", run)
    assert not calls
    cron.execute("tiger", jobs[0]["run_id"])
    assert calls == ["tiger"]
    with context.sessions() as db:
        assert db.get(context.Run, run).status == "failed"
        assert db.get(context.Run, jobs[0]["run_id"]).triggered_by == "cron"
        assert not db.execute(text("SELECT name FROM sqlite_master WHERE name LIKE '%account_sync%'")).first()


def test_no_implicit_broker_enablement_or_legacy_snowball_for_ibkr(account_api, monkeypatch):
    from backend.services.broker_sync.account_sync import scope
    from core.config import settings

    post, executor, calls, _ = account_api
    monkeypatch.delenv("WEALTHPILOT_ENABLED_SYNC_BROKERS")
    assert post("start", {"broker": "tiger", "request_id": "a"}).json()["detail"] == "ACCOUNT_SYNC_NOT_CONFIGURED"
    assert not calls
    instance = executor()
    instance.enabled = ("snowball",)
    monkeypatch.setattr(settings, "ibkr_account", "")
    monkeypatch.setattr(settings, "snowball_account", "fixture")
    with instance.session_factory() as db:
        with pytest.raises(ValueError, match="ACCOUNT_SYNC_SCOPE_MISMATCH"):
            scope(db, instance, broker="ibkr")
        assert scope(db, instance, broker="snowball")[0] == "snowball"


def test_legacy_ibkr_download_clock_remains_unqualified():
    from types import SimpleNamespace

    from backend.services.broker_sync.account_sync import _data

    legacy = SimpleNamespace(context_json=json.dumps(dict(source="ibkr_account_download",
        quality="current", cash_as_of="2026-12-03T10:00:00Z")))
    data = _data(legacy, published=True)
    assert data["cash_as_of"] is None and data["quality"] == "partial"
    assert "LEGACY_IBKR_CASH_SOURCE_TIME_UNVERIFIED" in data["issues"]
