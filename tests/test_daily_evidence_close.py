"""Time and eligibility failures at a real cutoff must not become economic facts."""
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.services.portfolio_history import boundary_selection as gate
from backend.services.weekly_investment import daily_report_job as job
from backend.services.weekly_investment.report_workflow import ReportWorkflow, digest
from tests.test_daily_report_job import DAY, source


def _state(stamp, source="BINANCE_SPOT", run=2):
    item = dict(account_ref="scope", source_ref=f"position-sync-run:{run}", source="binance_spot_account",
                last_attempt_status="success", observed_at=stamp.isoformat(), account_synced_at=stamp.isoformat(),
                source_coverage="PARTIAL", components=[{}], reason="BOUNDARY_COVERAGE_UNVERIFIED")
    return {"payload": {"captured_at_utc": (gate.boundary(DAY)+timedelta(minutes=10)).isoformat(),
                        "sources": [dict(source=source, accounts=[item])]}}


def test_same_capture_preserves_raw_binding_and_rejects_unrelated_newer_mark():
    anchor = gate.boundary(DAY)
    before = _state(anchor-timedelta(hours=4), run=1)
    fresh = _state(anchor-timedelta(hours=2))
    assert gate._eligible(before, fresh, "scope", DAY, "BINANCE_SPOT") == "NEWER_OBSERVATION"
    for field, value in [("account_ref", "elsewhere"), ("last_attempt_status","failed"),
                         ("source","unrelated"), ("components",[]), ("source_coverage","UNKNOWN")]:
        changed = _state(anchor-timedelta(hours=2))
        changed["payload"]["sources"][0]["accounts"][0][field] = value
        assert gate._eligible(before, changed, "scope", DAY, "BINANCE_SPOT") != "NEWER_OBSERVATION"
    for delta in (-800, -300, 0, 4, 12):
        wrong = _state(anchor+timedelta(minutes=delta))
        assert gate._eligible(before, wrong, "scope", DAY, "BINANCE_SPOT") != "NEWER_OBSERVATION"
    before["payload"]["sources"][0]["accounts"][0]["source_coverage"] = "COMPLETE"
    assert gate._eligible(before, fresh, "scope", DAY, "BINANCE_SPOT") == "INVENTORY_INCOMPLETE"


def test_capture_rejects_cross_scope_future_and_annual(monkeypatch):
    owners={"TIGER": ("native",SimpleNamespace(account_ref="scope"))}
    retained=_state(gate.boundary(DAY)-timedelta(hours=4), "TIGER",1)
    current=dict(portfolio_id=3,state="ready",captured_at=(gate.boundary(DAY)+timedelta(minutes=12)).isoformat())
    disk=SimpleNamespace(read_capture=lambda *_:dict(view=current,sha256="a"*64),close=lambda:None)
    monkeypatch.setattr(gate,"open_archive",lambda *_:disk)
    assert not gate.select(None,2,DAY,retained,owners)[0]
    current.update(portfolio_id=2,captured_at=(gate.boundary(DAY)+timedelta(hours=5)).isoformat())
    assert not gate.select(None,2,DAY,retained,owners)[0]
    assert gate.select(None,2,gate.ANNUAL_BOUNDARY_DAY,retained,owners)==({},{})


def test_restart_no_early_partial_and_no_duplicate_deadline(monkeypatch,tmp_path,caplog):
    import app.shared_sqlite as shared
    import backend.services.portfolio_history.report_input as reader
    root=tmp_path/"reports"
    root.mkdir(mode=0o700)
    conf={"root":str(root),"enable_writes":True,"auto_daily_html_first_cutoff":DAY.isoformat()}
    monkeypatch.setattr(job,"read_config",lambda *_:conf)
    monkeypatch.setattr(shared,"load_contract",lambda _:{"portfolio_id":1})
    dates=[]
    def read(_,pid,day,**flags):
        dates.append(day)
        assert flags["html"]
        doc=source("investment",day)
        doc["metrics"]["report"].update(sources=[dict(source="TIGER",coverage="PARTIAL")],
                decision_reference=dict(account_selection={"closing":{"checks":{"TIGER":"NEWER_OBSERVATION"}}}))
        doc["input_digest"]=digest({k:v for k,v in doc.items() if k!="input_digest"})
        return doc
    monkeypatch.setattr(reader,"read_report_inputs",read)
    def tick(hour,minute):
        return job.run(None,tmp_path/"contract",now=datetime.combine(DAY,datetime.min.time(),job.BJT)
                +timedelta(hours=hour,minutes=minute))
    assert tick(1,15)["investment"]["error"]=="WAITING_FOR_CLOSED_EVIDENCE"
    assert not tick(3,1)
    assert tick(5,10)["investment"]["revision"]==1
    original=tick(5,30)["investment"]
    assert tick(5,56)["investment"]==original
    assert not tick(6,0)
    with closing(ReportWorkflow(root,1)) as archive:
        assert archive.latest("investment",DAY)["revision"]==1
        assert not archive.latest("investment",DAY,formal_only=True)
    assert set(dates)=={DAY}
    assert "RETURN_CLOSURE" in caplog.text and "NEWER_OBSERVATION" in caplog.text


def test_unavailable_or_already_published_wallet_never_syncs_or_calls_unrelated_route(monkeypatch,tmp_path):
    import backend.services.portfolio_history.wallet_close as wallet
    from backend.services.portfolio_history import weekly_returns
    import backend.services.action.ownership as auth
    import pocs.poc02_wealth_mcp.reader as reader
    import services.broker_sync.binance.client as api
    today=datetime.now(job.BJT).date()
    monkeypatch.setattr(wallet,"enabled",lambda *_:True)
    monkeypatch.setattr(auth,"portfolio_scope",lambda session:2)
    monkeypatch.setattr(reader,"readonly_snapshot",lambda *_:nullcontext(None))
    monkeypatch.setattr(weekly_returns,"bound_books",lambda *_:{"BINANCE_SPOT":("owner",object())})
    monkeypatch.setenv("WEALTHPILOT_ENABLED_SYNC_BROKERS","binance")
    monkeypatch.setattr(api,"configuration",lambda:SimpleNamespace(account_id="other"))
    monkeypatch.setattr(wallet,"read_wallet_window",lambda *_:None)
    assert wallet.close_wallet(None,None,tmp_path,2,today)=="OWNER_CONFLICT"
    client=Mock()
    monkeypatch.setattr(api,"configuration",lambda:SimpleNamespace(account_id="owner"))
    monkeypatch.setattr(api,"BinanceReadonlyClient",lambda *_a,**_k:client)
    identity=Mock(side_effect=ValueError("INVALID_OWNER"))
    monkeypatch.setattr(api,"verify_spot_identity",identity)
    writer=Mock()
    monkeypatch.setattr(wallet,"archive",writer)
    with pytest.raises(ValueError,match="INVALID_OWNER"):
        wallet.close_wallet(None,None,tmp_path,2,today)
    writer.assert_not_called()
    identity.side_effect=None
    monkeypatch.setattr(wallet,"read_wallet_window",Mock(side_effect=[None,{"proof":True}]))
    assert wallet.close_wallet(None,None,tmp_path,2,today)=="CLOSED"
    writer.assert_called_once()
    assert writer.call_args.kwargs["end"]==today
    monkeypatch.setattr(wallet,"read_wallet_window",lambda *_:{"proof":True})
    assert wallet.close_wallet(None,None,tmp_path,2,today)=="ALREADY_COVERED"
    assert wallet.close_wallet(None,None,tmp_path,2,today-timedelta(days=1))=="OUTSIDE_ACTIVE_SCOPE"


def test_closure_has_a_finite_deadline_after_restart_and_no_cross_chat_jobs():
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler()
    job.register_scheduler(scheduler, None, None)
    [task] = scheduler.get_jobs()
    assert task.max_instances == 1 and task.coalesce
    tick = datetime(2027, 3, 7, tzinfo=job.BJT)
    for offset in job.RECHECKS:
        assert offset < 360
        stamp = tick + timedelta(minutes=offset)
        assert task.trigger.get_next_fire_time(None, stamp-timedelta(seconds=1)) == stamp
    friday = tick - timedelta(days=2)
    after = friday + timedelta(hours=4, minutes=18)
    found = task.trigger.get_next_fire_time(None, after)
    assert found.date() == friday.date() and found.hour < 6


def test_invalid_capture_or_failed_capture_does_not_modify_retained_input(monkeypatch):
    original = _state(gate.boundary(DAY)-timedelta(hours=4))
    initial = digest(original)
    def unavailable(*_):
        raise gate.ReportError("ARCHIVE_READ_FAILED")
    monkeypatch.setattr(gate, "open_archive", unavailable)
    assert gate.select(None,1,DAY,original,{"BINANCE_SPOT":object()})[0] == {}
    assert digest(original) == initial


def test_activity_failure_does_not_suppress_independent_collection(monkeypatch, caplog):
    from backend.services.portfolio_history import tiger_sec_close, wallet_close
    one = Mock(side_effect=ValueError("redacted-route-sentinel"))
    other = Mock(return_value="ALREADY_COVERED")
    monkeypatch.setattr(wallet_close, "close_wallet", one)
    monkeypatch.setattr(tiger_sec_close, "close_tiger", other)
    job._collect_activity("isolated", "/local/settings/contract", 1, DAY, datetime.now(job.BJT))
    assert one.call_count == other.call_count == 1
    assert "WALLET_UNAVAILABLE_ValueError" in caplog.text
    assert "SEC_ALREADY_COVERED" in caplog.text
    assert "redacted-route-sentinel" not in caplog.text


@pytest.mark.parametrize("hour,minute", [(5, 57), (5, 58), (5, 59), (6, 5)])
def test_restart_closes_only_current_draft_and_preserves_deadline(monkeypatch, tmp_path, caplog, hour, minute):
    from apscheduler.schedulers.background import BackgroundScheduler
    import app.shared_sqlite as shared
    import backend.services.portfolio_history.report_input as reader

    stamp = datetime(2027, 1, 1, hour, minute, 15, tzinfo=job.BJT)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamp.astimezone(tz)

    root = tmp_path / "reports"
    root.mkdir(mode=0o700)
    config = dict(root=str(root), enable_writes=True, auto_daily_html_first_cutoff="2026-12-25")
    monkeypatch.setattr(job, "datetime", Clock)
    monkeypatch.setattr("backend.services.weekly_investment.report_workflow.datetime", Clock)
    monkeypatch.setattr(job, "read_config", lambda *_: config)
    monkeypatch.setattr(shared, "load_contract", lambda _: {"portfolio_id": 1})
    fetch = Mock(side_effect=AssertionError("provider activity outside original slot"))
    monkeypatch.setattr(job, "_collect_activity", fetch)
    read = Mock(return_value=source("investment", stamp.date()))
    read.side_effect = [TimeoutError(), read.return_value]
    monkeypatch.setattr(reader, "read_report_inputs", read)
    scheduler = BackgroundScheduler()
    job.register_scheduler(scheduler, None, tmp_path / "contract")
    task, = scheduler.get_jobs()
    assert task.next_run_time == stamp
    assert task.coalesce and task.max_instances == 1
    task.func()
    assert "TimeoutError" in caplog.text
    task.func()
    if hour < 6:
        read.side_effect = None
    task.func()
    assert ("MISSED_DEADLINE" in caplog.text) == (hour >= 6)
    assert read.call_count == (2 if hour >= 6 else 3)
    fetch.assert_not_called()
    with closing(ReportWorkflow(root, 1)) as service:
        assert service.latest("investment", stamp.date())["revision"] == 1
        assert not service.latest("investment", stamp.date(), formal_only=True)
        assert not service.latest("wealth", stamp.date())


def test_after_deadline_boot_uses_only_existing_late_reader(monkeypatch, tmp_path):
    from apscheduler.schedulers.background import BackgroundScheduler
    import app.shared_sqlite as shared

    startup = datetime(2027, 1, 1, 8, 45, tzinfo=job.BJT)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return startup.astimezone(tz)

    monkeypatch.setattr(job, "datetime", Clock)
    monkeypatch.setattr(shared, "load_contract", lambda _: {"portfolio_id":1})
    monkeypatch.setattr(job, "read_config", lambda *_: dict(root=str(tmp_path), enable_writes=True,
                                                            auto_daily_html_first_cutoff="2026-12-01"))
    collect, late = Mock(), Mock(return_value={"day":"REUSED"})
    monkeypatch.setattr(job, "_collect_activity", collect)
    monkeypatch.setattr(job, "_late_windows", late)
    scheduler = BackgroundScheduler()
    job.register_scheduler(scheduler, None, tmp_path / "contract")
    task, = scheduler.get_jobs()
    assert task.next_run_time == startup
    task.func()
    late.assert_called_once()
    assert late.call_args.args[4] == startup.date()
    collect.assert_not_called()
    slot = startup.replace(hour=23, minute=35)
    assert task.trigger.get_next_fire_time(None, slot-timedelta(seconds=1)) == slot
