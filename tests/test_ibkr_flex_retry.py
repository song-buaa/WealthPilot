"""Offline delayed recovery of a failed report inside a successful evening Run."""
from datetime import datetime, timedelta, timezone, date
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from backend.services.portfolio_history.models import HistoryEvent
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import context
from services.broker_sync.snowball import flex_retry as retry
from services.broker_sync.snowball.flex_client import FlexClient, FlexError, FlexReport
from tests.test_ibkr_history_sync import sync, history_db, flex  # noqa: F401


@pytest.fixture
def evening(sync, monkeypatch, tmp_path):
    tmp_path.chmod(0o700)
    monkeypatch.setenv("IBKR_FLEX_ARCHIVE_DIR", str(tmp_path))
    monkeypatch.setenv("IBKR_FLEX_TOKEN", "123456789")
    monkeypatch.setenv("IBKR_FLEX_QUERY_ID", "101")
    monkeypatch.delenv("IBKR_PERFORMANCE_FLEX_QUERY_ID", raising=False)
    monkeypatch.delenv("IBKR_TRADE_CONFIRMATION_QUERY_ID", raising=False)
    calls = []
    failures = ["IBKR_FLEX_NETWORK_FAILED"]

    def download(self, start, end, *, budget=35):
        calls.append((self._query_id, start, end))
        if failures:
            raise FlexError(failures.pop(0))
        xml = ET.fromstring(flex([dict(symbol="NVDA", conid=4815747, ibExecID="retry.01",
            dateTime=end.strftime("%Y%m%d")+";100000", ibCommission="0")]))
        xml.find(".//FlexStatement").attrib.update(fromDate=start.strftime("%Y%m%d"), toDate=end.strftime("%Y%m%d"))
        return FlexReport(ET.tostring(xml), datetime.now(timezone.utc).isoformat())

    monkeypatch.setattr(FlexClient, "download", download)
    # Make the window independent of machine time, including UTC date rollover.
    start = datetime.now(timezone.utc).replace(hour=14, minute=0, second=0, microsecond=0)
    run_id = sync.run()
    with sync.db() as db:
        run = db.get(PositionSnapshotRun, run_id)
        assert run.status == "success" and context(run)["ibkr_flex_retries"]
        run.started_at = start
        run.finished_at = start + timedelta(seconds=20)
        db.commit()

    def check(minutes, key="flex_history_query", **kwargs):
        retry.retry_one(sync.executor(), "fixture", key,
                        clock=lambda: start + timedelta(minutes=minutes, seconds=20), **kwargs)

    def read():
        with sync.db() as db:
            run = db.get(PositionSnapshotRun, run_id)
            assert db.query(PositionSnapshotRun).count() == 1 and run.status == "success"
            assert run.finished_at.replace(tzinfo=timezone.utc) == start + timedelta(seconds=20)
            return context(run)

    return SimpleNamespace(check=check, read=read, calls=calls, failures=failures, run_id=run_id, start=start)


def test_activity_recovery_once_after_ten_minutes(evening, sync):
    before = evening.read()
    evening.check(9.99)
    evening.check(10, "performance_flex_query")
    assert len(evening.calls) == 1
    evening.check(10)
    evening.check(21)
    assert evening.calls == evening.calls[:1] * 2
    after = evening.read()
    assert after["flex_history_query"]["committed"]
    assert after["flex_history_query"]["last_successful_coverage"]["through"] == evening.calls[0][2].isoformat()
    assert after["published_positions"] == before["published_positions"]
    assert after["history_query"] == before["history_query"]
    state = after["ibkr_flex_retries"]["flex_history_query"]
    assert state["original"] == before["flex_history_query"] and len(state["attempts"]) == 1
    with sync.db() as db:
        assert db.query(HistoryEvent).filter_by(external_id="retry.01").count() == 1


def test_rate_limit_and_timeout_stop_after_three_even_across_restart(evening):
    evening.failures.extend(["IBKR_FLEX_RATE_LIMITED", "IBKR_FLEX_REPORT_PENDING", "IBKR_FLEX_NETWORK_FAILED"])
    for minute in (10, 10, 19, 20, 29, 30, 40, 50, 118, 120, 1450):
        evening.check(minute)
    assert len(evening.calls) == 4
    proof = evening.read()["ibkr_flex_retries"]["flex_history_query"]
    assert len(proof["attempts"]) == 3 and all(not x["committed"] for x in proof["attempts"])


def test_terminal_failure_and_account_mismatch(evening, sync):
    retry.retry_one(sync.executor(), "other", "flex_history_query", clock=lambda: evening.start + timedelta(minutes=12))
    assert len(evening.calls) == 1
    evening.failures.append("IBKR_FLEX_AUTH_REJECTED")
    evening.check(11)
    evening.check(31)
    assert len(evening.calls) == 2
    assert evening.read()["flex_history_query"]["reason_code"] == "IBKR_FLEX_AUTH_REJECTED"


def test_performance_recovery_preserves_original_range_and_activity(evening, sync, monkeypatch):
    from backend.services.portfolio_history.sources import dumps
    monkeypatch.setenv("IBKR_PERFORMANCE_FLEX_QUERY_ID", "103")
    with sync.db() as db:
        run = db.get(PositionSnapshotRun, evening.run_id)
        data = context(run)
        data["performance_flex_query"] = dict(status="not_attempted", committed=False,
            reason_code="IBKR_FLEX_BUDGET_EXHAUSTED", requested_through="2026-12-01")
        run.context_json = dumps(data)
        retry.arm(run)
        db.commit()
    calls = []

    def download(self, start, end, *, budget):
        calls.append((start, end))
        document = b"""<FlexQueryResponse type="AF"><FlexStatements>
        <FlexStatement accountId="fixture" fromDate="20261201" toDate="20261201">
        <EquitySummaryInBase><EquitySummaryByReportDateInBase reportDate="20261201" currency="USD" total="200"/></EquitySummaryInBase>
        <CashReport><CashReportCurrency currency="USD" levelOfDetail="Currency" endingCash="18" endingSettledCash="16"/></CashReport>
        <CashTransactions/><StmtFunds/>
        </FlexStatement></FlexStatements></FlexQueryResponse>"""
        return FlexReport(document, "2026-12-02T17:00:00+00:00")

    monkeypatch.setattr(FlexClient, "download", download)
    evening.check(10, "performance_flex_query")
    evening.check(20, "performance_flex_query")
    assert calls == [(date(2026, 11, 25), date(2026, 12, 1))]
    assert evening.read()["performance_flex_query"]["committed"]
    assert evening.read()["flex_history_query"] == data["flex_history_query"]
    with sync.db() as db:
        assert db.query(HistoryEvent).count() == 1


def test_superseded_claim_cannot_publish(evening, sync, monkeypatch):
    original = FlexClient.download

    def interleave(self, *args, **kwargs):
        with sync.db() as db:
            run = db.get(PositionSnapshotRun, evening.run_id)
            db.add(PositionSnapshotRun(portfolio_id=run.portfolio_id, broker=run.broker, account_id=run.account_id,
                triggered_by="manual", sync_source="api", started_at=evening.start+timedelta(minutes=11),
                status="success", context_json="{}"))
            db.commit()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(FlexClient, "download", interleave)
    evening.check(11)
    evening.check(25)
    with sync.db() as db:
        assert not context(db.get(PositionSnapshotRun, evening.run_id))["flex_history_query"]["committed"]
        assert db.query(HistoryEvent).filter_by(external_id="retry.01").count() == 0
    assert len(evening.calls) == 2


def test_manual_and_permanent_failures_never_armed(sync, monkeypatch, tmp_path):
    monkeypatch.setenv("IBKR_FLEX_ARCHIVE_DIR", str(tmp_path))
    monkeypatch.setenv("IBKR_FLEX_TOKEN", "123456789")
    monkeypatch.setenv("IBKR_FLEX_QUERY_ID", "101")
    monkeypatch.delenv("IBKR_PERFORMANCE_FLEX_QUERY_ID", raising=False)
    errors = ["IBKR_FLEX_NETWORK_FAILED", "IBKR_FLEX_TOKEN_EXPIRED"]

    def fail(*_args, **_kwargs):
        raise FlexError(errors.pop(0))

    monkeypatch.setattr(FlexClient, "download", fail)
    for run_id in (sync.run("manual-retry"), sync.run()):
        with sync.db() as db:
            assert "ibkr_flex_retries" not in context(db.get(PositionSnapshotRun, run_id))
    assert not errors


def test_scheduler_uses_existing_timezone_and_avoids_midnight():
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler()
    job = retry.register_scheduler(scheduler, lambda: None)
    stamp = datetime(2026, 12, 24, 15, 59, tzinfo=timezone.utc)
    assert job.max_instances == 1 and job.coalesce
    assert job.trigger.get_next_fire_time(stamp, stamp).astimezone(retry.BJT).hour == 22


def test_tick_survives_restart_and_skips_missed_slots(evening, sync, monkeypatch):
    from core.config import settings

    class Clock(datetime):
        @classmethod
        def now(cls, zone):
            return (evening.start + timedelta(minutes=37)).astimezone(zone)

    monkeypatch.setattr(retry, "datetime", Clock)
    monkeypatch.setattr(settings, "snowball_account", None)
    monkeypatch.setattr(sync.executor().factory, "restricted", False)
    retry.tick(sync.executor)
    retry.tick(sync.executor)
    assert len(evening.calls) == 2
    assert evening.read()["flex_history_query"]["committed"]


def test_retry_single_day_confirmation_only_if_originally_attempted(evening, sync, monkeypatch):
    from backend.services.portfolio_history.sources import dumps
    monkeypatch.setenv("IBKR_TRADE_CONFIRMATION_QUERY_ID", "102")
    with sync.db() as db:
        run = db.get(PositionSnapshotRun, evening.run_id)
        meta = context(run)
        meta["trade_confirmation_query"] = dict(attempted=True, baseline_run_id=2, gap_reason_code="fixture",
            status="failed", committed=False, requested_through="2026-12-18", reason_code="IBKR_FLEX_NETWORK_FAILED")
        run.context_json = dumps(meta)
        retry.arm(run)
        db.commit()
    evening.failures.append("IBKR_FLEX_NETWORK_FAILED")
    evening.check(10, "trade_confirmation_query")
    assert evening.calls[-1] == ("102", date(2026, 12, 18), date(2026, 12, 18))
    assert evening.read()["trade_confirmation_query"]["baseline_run_id"] == 2


@pytest.mark.parametrize("code,reason", [(503,"IBKR_FLEX_SERVER_FAILED"), (401,"IBKR_FLEX_AUTH_REJECTED"),
                                          (404,"IBKR_FLEX_HTTP_FAILED")])
def test_transport_error_classification(monkeypatch, code, reason):
    from urllib.error import HTTPError
    from services.broker_sync.snowball import flex_client
    from time import monotonic

    def unavailable(*args, **kwargs):
        raise HTTPError("https://invalid.example/?t=private", code, "private", {}, None)

    monkeypatch.setattr(flex_client, "pace", lambda _: None)
    client = FlexClient("12345678", "101")
    monkeypatch.setattr(client._opener, "open", unavailable)
    with pytest.raises(FlexError) as exc:
        client._get("SendRequest", "101", monotonic() + 15)
    assert str(exc.value) == reason
    assert retry.retryable(dict(status="failed", reason_code=reason)) == (code == 503)


def test_interrupted_worker_slot_is_not_reused(evening, sync):
    # A committed claim followed by process exit counts even without a completion receipt.
    executor = sync.executor()
    with sync.db() as db:
        db.info["portfolio_id"] = executor.portfolio_id
        assert retry._claim(db, "fixture", "flex_history_query", evening.start + timedelta(minutes=12))
    evening.check(13)
    assert len(evening.calls) == 1
    evening.failures.extend(["IBKR_FLEX_NETWORK_FAILED"] * 3)
    for minute in (22, 32, 42, 52):
        evening.check(minute)
    assert len(evening.calls) == 3
    assert len(evening.read()["ibkr_flex_retries"]["flex_history_query"]["attempts"]) == 3


def test_wrong_owner_report_stops_without_changing_holdings(evening, sync, monkeypatch):
    previous = evening.read()

    def wrong_owner(self, start, end, *, budget=35):
        evening.calls.append((self._query_id, start, end))
        return FlexReport(flex([]).replace(b'accountId="fixture"', b'accountId="other"'),
                          evening.start.isoformat())

    monkeypatch.setattr(FlexClient, "download", wrong_owner)
    evening.check(10)
    evening.check(25)
    assert len(evening.calls) == 2
    after = evening.read()
    assert not after["flex_history_query"]["committed"]
    assert after["published_positions"] == previous["published_positions"]
    assert after["flex_history_query"]["reason_code"] == "HISTORY_OWNER_UNPROVEN"
