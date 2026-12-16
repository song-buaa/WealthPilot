"""Protected bridge integration with a simulated 4.1 service and no real database."""
from contextlib import nullcontext
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import database
from backend.api import wealth
from backend import services


TOKEN = "m" * 40
CONFIRMATION = "确认更新 abcdef123456"
UPDATE = dict(asset_ref="manual:fixture", record_version="v1", currency="USD",
              original_value="123.45", value_as_of="2026-12-01", update_source="MANUAL")
PREFIX = "/api/wealth/manual-update"


def test_bridge_binding_and_verbatim_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_ACCESS_PASSWORD", "isolated-tests-only")
    from backend.core import demo_mode

    token = tmp_path / "token"
    token.write_text(TOKEN)
    token.chmod(0o600)
    calls = []
    session = object()

    def preview(db, portfolio_id, updates):
        assert db is session and portfolio_id == 7
        calls.append(("preview", updates))
        return dict(preview_token="preview", fingerprint="abcdef123456", required_confirmation=CONFIRMATION)

    def commit(db, portfolio_id, preview_token, fingerprint, confirmation):
        assert db is session and portfolio_id == 7
        calls.append(("commit", confirmation))
        if confirmation != CONFIRMATION:
            raise ValueError("MANUAL_WEALTH_CONFIRMATION_REQUIRED")
        return dict(saved=True)

    monkeypatch.setattr(wealth, "_pid", lambda: 7)
    monkeypatch.setattr(demo_mode, "PUBLIC_DEMO_MODE", False)
    monkeypatch.setattr(database, "get_session", lambda: nullcontext(session))
    monkeypatch.setattr(services, "manual_wealth", SimpleNamespace(preview=preview, commit=commit), raising=False)
    monkeypatch.setenv("WEALTHPILOT_MANUAL_WEALTH_TOKEN_FILE", str(token))
    monkeypatch.delenv("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE", raising=False)
    app = FastAPI()
    app.include_router(wealth.router, prefix="/api/wealth")
    api = TestClient(app)

    assert api.post(PREFIX + "/preview", json={"updates": [UPDATE]}).status_code == 403
    assert api.post(PREFIX + "/preview", json={"updates": [UPDATE]}, headers={
        "Authorization": "Bearer " + TOKEN, "X-WealthPilot-Portfolio": "8"}).status_code == 403
    with monkeypatch.context() as patch:
        patch.setenv("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE", str(token))
        assert api.post(PREFIX + "/preview", json={"updates": [UPDATE]}, headers={
            "Authorization": "Bearer " + TOKEN, "X-WealthPilot-Portfolio": "7"}).status_code == 503
    assert not calls
    headers = {"Authorization": "Bearer " + TOKEN, "X-WealthPilot-Portfolio": "7"}
    result = api.post(PREFIX + "/preview", json={"updates": [UPDATE]}, headers=headers)
    assert result.status_code == 200
    assert calls == [("preview", [UPDATE])]
    args = dict(preview_token="preview", fingerprint="abcdef123456", confirmation=CONFIRMATION)
    assert api.post(PREFIX + "/commit", json=dict(args, snapshot_id="old"), headers=headers).status_code == 422
    assert calls == [("preview", [UPDATE])]
    rejected = api.post(PREFIX + "/commit", json=dict(args, confirmation="wrong"), headers=headers)
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "MANUAL_WEALTH_CONFIRMATION_REQUIRED"
    assert api.post(PREFIX + "/commit", json=args, headers=headers).json() == {"saved": True}
    assert calls[-1] == ("commit", CONFIRMATION)
