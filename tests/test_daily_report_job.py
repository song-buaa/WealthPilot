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


def test_late_evidence_retries_then_one_immutable_review_only(tmp_path):
    root = tmp_path / "archive"
    root.mkdir(mode=0o700)

    def version(*accounts):
        value = source("investment", DAY)
        primary = value["metrics"]["report"]
        primary["sources"] = [dict(source="TIGER", coverage="PARTIAL")]
        primary["decision_reference"]["accounts"] = [
            dict(source=name, conditional_estimate=dict(performance=dict(net_investment_gain=dict(value="2"))))
            for name in accounts]
        value["input_digest"] = digest({k:v for k,v in value.items() if k != "input_digest"})
        return value

    with closing(ReportWorkflow(root, 1)) as service:
        initial = version("TIGER")
        for slot in (13, 17, 21):
            with pytest.raises(ValueError, match="WAITING_FOR_CLOSED_EVIDENCE"):
                job.draft(service, "investment", DAY, initial, slot=slot)
            assert service.latest("investment", DAY) is None
        first, action = job.draft(service, "investment", DAY, initial, slot=25)
        assert action == "CREATED" and service.natural_parent(DAY) == first
        assert job.draft(service, "investment", DAY, version("IBKR"), slot=28)[1] == "NO_IMPROVEMENT"
        improved = version("TIGER","IBKR")
        second, action = job.draft(service, "investment", DAY, improved, slot=28)
        assert action == "SUPPLEMENTED" and second["parent"] == first["fingerprint"]
        assert service.natural_parent(DAY) is None and service.read("investment", DAY, 1) == first
        assert job.draft(service, "investment", DAY, improved, slot=28)[1] == "REUSED"
        with pytest.raises(ValueError, match="DAILY_REPORT_EXISTING_VERSION"):
            job.draft(service, "investment", DAY, version("TIGER","IBKR","BINANCE_SPOT"), slot=28)
        assert service.latest("investment", DAY, formal_only=True) is None


def test_late_preserves_user_draft_and_rejects_quality_loss(tmp_path):
    root = tmp_path / "archive"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root, 1)) as service:
        initial = source("investment", DAY)
        job.draft(service, "investment", DAY, initial)
        assert service.natural_parent(DAY) is None
        initial["metrics"]["report"]["sources"] = [dict(source="TIGER",principal_coverage="COMPLETE")]
        initial["input_digest"] = digest({k:v for k,v in initial.items() if k != "input_digest"})
        with pytest.raises(ValueError, match="DAILY_REPORT_EXISTING_VERSION"):
            job.draft(service, "investment", DAY, initial, slot=28)
        earlier = job._coverage(initial["metrics"])
        report = initial["metrics"]["report"]
        report["sources"][0]["principal_coverage"] = "PARTIAL"
        report["trade_activity"]["executions"].append({"event_ref":"extra"})
        assert not earlier < job._coverage(initial["metrics"])


def test_monday_bounded_previous_check_keeps_sunday_weekly(monkeypatch, tmp_path):
    from datetime import timedelta
    import app.shared_sqlite as shared
    import backend.services.daily_wealth.report_input as wealth
    import backend.services.portfolio_history.report_input as investment
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    prior = DAY - timedelta(days=2)
    conf = {"root": str(root), "enable_writes": True, "auto_daily_html_first_cutoff": prior.isoformat()}
    monkeypatch.setattr(shared, "load_contract", lambda _: {"portfolio_id": 1})
    monkeypatch.setattr(job, "read_config", lambda *_: conf)
    monkeypatch.setattr(wealth, "read_report_input", lambda _, pid, day, **kwargs: source("wealth", day))
    calls = []
    arrived = set()

    def reader(_, pid, day, **kwargs):
        calls.append(day)
        value = source("investment", day)
        report = value["metrics"]["report"]
        report["sources"] = [dict(source="IBKR",coverage="PARTIAL")]
        if day in arrived:
            report["trade_activity"]["executions"][0]["event_ref"] = "new-trade"
        value["input_digest"] = digest({k: v for k, v in value.items() if k != "input_digest"})
        return value

    monkeypatch.setattr(investment, "read_report_inputs", reader)

    def tick(day, minute):
        return job.run(None,tmp_path/"contract.json",now=datetime(day.year, day.month, day.day,0,minute,tzinfo=job.BJT))

    assert tick(prior,13)["investment"]["error"] == "WAITING_FOR_CLOSED_EVIDENCE"
    assert tick(prior,25)["investment"]["revision"] == 1
    assert tick(prior,28)["investment"]["action"] == "REUSED"
    assert tick(prior+timedelta(days=1),28) == {}
    assert calls == [prior]*3
    arrived.add(prior)
    assert tick(DAY,25)["wealth"]["revision"] == 1
    assert tick(DAY,28)["investment"]["revision"] == 1
    assert calls[-2:] == [DAY,prior]
    assert tick(DAY,28)["wealth"]["action"] == "REUSED"
    assert calls[-1] == DAY and calls.count(prior) == 4
    with closing(ReportWorkflow(root, 1)) as service:
        assert service.latest("investment", prior)["revision"] == 2
        assert service.latest("investment", prior)["status"] == "REVIEWING"
        assert service.latest("wealth", prior)["revision"] == 1


def test_early_slot_requires_six_distinct_bound_estimates_and_no_eligibility_loss():
    from backend.services.portfolio_history.daily_state import SOURCES
    accounts = [dict(source=name, opening={"value":"1"}, closing={"value":"2"},
                     conditional_estimate=dict(source_coverage="BOUND_ACCOUNT",
                         performance={key:{"status":"ESTIMATED","value":"0"}
                                      for key in ("net_investment_gain","modified_dietz")}))
                for name in SOURCES]
    data = dict(report=dict(sources=[dict(source=s) for s in SOURCES], trade_activity=dict(status="COMPLETE"),
                decision_reference=dict(accounts=accounts, decision_portfolio=dict(conditional_six_source={"quality":"PARTIAL"}))))
    assert not job._waiting(data)
    earlier = job._coverage(data)
    accounts[-1]["source"] = accounts[0]["source"]
    assert job._waiting(data)
    accounts[-1]["source"] = SOURCES[-1]
    accounts[-1]["closing"]["value"] = None
    data["report"]["trade_activity"]["executions"] = [dict(event_ref="real-activity")]
    assert job._waiting(data) and not earlier < job._coverage(data)
    accounts[-1]["closing"]["value"] = "1"
    accounts[-1]["conditional_estimate"]["performance"]["modified_dietz"]["value"] = None
    assert job._waiting(data) and not earlier < job._coverage(data)


def test_late_cash_correction_is_bound_and_only_supplements_once(tmp_path):
    root = tmp_path / "late"
    root.mkdir(mode=0o700)

    def revision(amount, evidence):
        data = source("investment", DAY)
        data["metrics"]["report"]["decision_reference"]["accounts"] = [
            dict(source="IBKR", conditional_estimate=dict(
                evidence_refs=[evidence], source_coverage="BOUND_ACCOUNT",
                performance=dict(net_investment_gain=dict(status="ESTIMATED", value=amount))))]
        data["input_digest"] = digest({k: v for k, v in data.items() if k != "input_digest"})
        return data

    with closing(ReportWorkflow(root, 1)) as service:
        first, _ = job.draft(service, "investment", DAY, revision("10", "initial"), slot=25)
        for amount, ref in (("11", "initial"), ("10", "later")):
            assert job.draft(service, "investment", DAY, revision(amount, ref), slot=28)[1] == "NO_IMPROVEMENT"
        later = revision("9", "cash")
        record, action = job.draft(service, "investment", DAY, later, slot=28)
        assert action == "SUPPLEMENTED" and record["parent"] == first["fingerprint"]
        assert job.draft(service, "investment", DAY, later, slot=28)[1] == "REUSED"
        assert service.read("investment", DAY, 1) == first


def test_late_weekend_read_requalifies_inputs_only(monkeypatch, tmp_path):
    from datetime import timedelta
    import app.shared_sqlite as shared
    import backend.services.portfolio_history.report_input as investment
    from apscheduler.schedulers.background import BackgroundScheduler

    root = tmp_path / "archive"
    root.mkdir(mode=0o700)
    conf = {"root": str(root), "enable_writes": True, "auto_daily_html_first_cutoff": (DAY-timedelta(days=7)).isoformat()}
    monkeypatch.setattr(shared, "load_contract", lambda _: {"portfolio_id": 1})
    monkeypatch.setattr(job, "read_config", lambda *_: conf)
    calls = []

    def reader(db, pid, day, *, database_contract, html):
        calls.append((day, html))
        return source("investment", day)

    monkeypatch.setattr(investment, "read_report_inputs", reader)
    scheduler = BackgroundScheduler()
    job.register_scheduler(scheduler, None, tmp_path/"contract.json")
    tick = scheduler.get_jobs()[0].trigger
    sunday = datetime(2026, 12, 20, 22, 49, tzinfo=job.BJT)
    closed = tick.get_next_fire_time(None, sunday)
    assert closed == sunday + timedelta(minutes=1)
    for delay in (0, 60):
        result = job.run(None, tmp_path/"contract.json", now=closed + timedelta(seconds=delay))
        assert set(result.values()) == {"RECALCULATED"}
    assert calls[:4] == [(DAY-timedelta(days=i), i != 1) for i in range(1, 5)]
    assert calls[:4] == calls[4:]
    with closing(ReportWorkflow(root, 1)) as service:
        assert service.latest("investment", sunday.date()) is None
        assert service.latest("investment", sunday.date()-timedelta(days=1)) is None
