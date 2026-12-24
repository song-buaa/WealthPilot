from base64 import b64decode
from contextlib import closing
from datetime import datetime
from hashlib import sha256

import pytest

from backend.services.weekly_investment import daily_report_job as job
from backend.services.weekly_investment.report_workflow import ReportWorkflow, digest
from tests.test_daily_report_html import DAY, _source


def source(kind, day):
    value = _source(kind, day)
    if kind == "wealth":
        value["document"]["charts"] = []
    return value


@pytest.mark.parametrize("kind,sections", [("wealth", 8), ("investment", 7)])
def test_backend_draft_without_chat_retains_original(tmp_path, kind, sections):
    root = tmp_path / "archive"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root, 1)) as service:
        original = source(kind, DAY)
        record, action = job.draft(service, kind, DAY, original)
        assert action == "CREATED" and record["status"] == "REVIEWING" and record["revision"] == 1
        document = record["document"]
        artifact = document["html_artifact"]
        raw = b64decode(artifact["base64"])
        assert artifact["sha256"] == sha256(raw).hexdigest()
        assert raw.count(b"<section>") == sections
        assert document["markdown"].count("## ") >= sections
        assert record["fingerprint"] == digest({k: v for k, v in record.items() if k not in {"fingerprint", "status"}})
        assert service.latest(kind, DAY, formal_only=True) is None
        assert job.draft(service, kind, DAY, original) == (record, "REUSED")
        changed = source(kind, DAY)
        if kind == "wealth":
            changed["document"]["metrics"]["closing"]["core_net_worth_cny_minor"] = 123
        else:
            changed["metrics"]["report"]["portfolio"]["net_investment_gain"]["value"] = "0.34"
            changed["input_digest"] = digest({k: v for k, v in changed.items() if k != "input_digest"})
        with pytest.raises(ValueError, match="DAILY_REPORT_EXISTING_VERSION"):
            job.draft(service, kind, DAY, changed)
        assert service.latest(kind, DAY) == record


def test_window_and_per_kind_failure(monkeypatch, tmp_path):
    import app.shared_sqlite as shared
    import backend.services.daily_wealth.report_input as wealth
    import backend.services.portfolio_history.report_input as investment
    root = tmp_path / "archive"
    root.mkdir(mode=0o700)
    contract = tmp_path / "contract.json"
    monkeypatch.setattr(shared, "load_contract", lambda _: {"portfolio_id": 1})
    conf = {"root": str(root), "enable_writes": True, "auto_daily_html_first_cutoff": DAY.isoformat()}
    monkeypatch.setattr(job, "read_config", lambda *_: conf)
    def broken(*args, **kwargs):
        raise ValueError("unavailable")
    monkeypatch.setattr(wealth, "read_report_input", broken)
    monkeypatch.setattr(investment, "read_report_inputs", lambda *args, **kwargs: source("investment", DAY))
    assert job.run(None, contract, now=datetime(2026, 12, 20, 0, 17, tzinfo=job.BJT)) == {}
    assert job.run(None, contract, now=datetime(2026, 12, 21, 0, 10, tzinfo=job.BJT)) == {}
    assert job.run(None, contract, now=datetime(2026, 12, 21, 0, 30, tzinfo=job.BJT)) == {}
    outcome = job.run(None, contract, now=datetime(2026, 12, 21, 0, 17, tzinfo=job.BJT))
    assert outcome["wealth"]["action"] == "NOT_READY"
    assert outcome["investment"]["action"] == "CREATED"
    assert job.run(None, contract, now=datetime(2026, 12, 21, 0, 21, tzinfo=job.BJT))["investment"]["action"] == "REUSED"
    conf["auto_daily_html_first_cutoff"] = None
    assert job.run(None, contract, now=datetime(2026, 12, 21, 0, 25, tzinfo=job.BJT)) == {}


def test_private_download_owner_and_exact_bytes(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import report_download
    root = tmp_path / "archive"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root, 1)) as service:
        record, _ = job.draft(service, "wealth", DAY, source("wealth", DAY))
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT", str(tmp_path / "contract.json"))
    monkeypatch.setattr(report_download, "load_contract", lambda *_: {"portfolio_id": 1})
    config = {"root": str(root), "private_html_download": {
        "base_url": "https://synthetic.example.ts.net", "owner_login": "owner@example.invalid"}}
    monkeypatch.setattr(report_download, "read_config", lambda *_: config)
    app = FastAPI()
    app.include_router(report_download.router)
    with TestClient(app, client=("100.64.0.10", 1234)) as client:
        path = f"/html/wealth/{DAY}/1/{record['fingerprint']}"
        assert client.get(path).status_code == 403
        assert client.get(path, headers={"Tailscale-User-Login": "other@example.invalid"}).status_code == 403
        headers = {"Tailscale-User-Login": "owner@example.invalid"}
        assert client.get(path[:-1] + "x", headers=headers).status_code == 404
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"
        assert sha256(response.content).hexdigest() == record["document"]["html_artifact"]["sha256"]
    with TestClient(app, client=("192.0.2.8", 1234)) as client:
        assert client.get(path, headers=headers).status_code == 403
