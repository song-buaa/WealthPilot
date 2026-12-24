"""Delayed retries for individual failed evening Flex reports, never for the portfolio."""
from datetime import date, datetime, timedelta, timezone
import logging

from backend.services.portfolio_history.sources import dumps
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import PositionSnapshotRepository, context
from services.broker_sync.snowball.flex_history import FlexHistory
from services.broker_sync.snowball.midnight import BJT
from services.broker_sync.snowball.performance_history import PerformanceHistory, PERFORMANCE_BUDGET_SECONDS

DELAY = timedelta(minutes=10)
MAX_RETRIES = 3
QUERIES = ("flex_history_query", "trade_confirmation_query", "performance_flex_query")
TRANSIENT = {"IBKR_FLEX_NETWORK_FAILED", "IBKR_FLEX_RATE_LIMITED", "IBKR_FLEX_REPORT_PENDING",
             "IBKR_FLEX_BUDGET_EXHAUSTED", "IBKR_FLEX_SERVER_FAILED"}
log = logging.getLogger(__name__)


def retryable(receipt):
    return (receipt.get("status") in {"failed", "not_attempted"} and not receipt.get("committed")
            and receipt.get("reason_code") in TRANSIENT)


def arm(run):
    """Enroll only new scheduled failures, atomically with the original Run."""
    meta = context(run)
    pending = {key: {"original": meta[key], "attempts": []} for key in QUERIES
               if retryable(meta.get(key, {})) and meta[key].get("requested_through")
               and (key != "trade_confirmation_query" or meta[key].get("attempted"))}
    if pending:
        meta["ibkr_flex_retries"] = pending
        run.context_json = dumps(meta)


def _due(run, key, now):
    meta = context(run)
    state = meta.get("ibkr_flex_retries", {}).get(key)
    if not state or not retryable(meta[key]) or len(state["attempts"]) >= MAX_RETRIES:
        return False
    # A crashed worker consumes its slot; never replay three missed calls in a burst.
    attempts = state["attempts"]
    last = attempts[-1] if attempts else {}
    anchor = datetime.fromisoformat(last.get("finished_at") or last["started_at"]) if last else run.finished_at
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    return now >= anchor + DELAY


def _candidate(db, pid, account, now):
    # Never carry stale work across the Beijing boundary or publish over a newer Run.
    cutoff = now.astimezone(BJT).replace(hour=22, minute=0, second=0, microsecond=0)
    latest = db.query(PositionSnapshotRun).filter_by(
        portfolio_id=pid, account_id=account, broker="snowball", sync_source="api"
    ).filter(PositionSnapshotRun.started_at >= cutoff.astimezone(timezone.utc).replace(tzinfo=None))
    return latest.filter(PositionSnapshotRun.status.in_(("running", "success"))).order_by(
        PositionSnapshotRun.id.desc()).first()


def _claim(db, account, key, now):
    repo = PositionSnapshotRepository(db)
    repo._begin()
    pid = repo._portfolio_id()
    repo._owner_check(pid, "snowball", account)
    run = _candidate(db, pid, account, now)
    if not run or run.triggered_by != "cron" or run.status != "success" or not _due(run, key, now):
        return None
    meta = context(run)
    if meta.get("source") != "ibkr_account_download":
        return None
    state = meta["ibkr_flex_retries"][key]
    state["attempts"].append({"started_at": now.isoformat()})
    run.context_json = dumps(meta)
    claim = run.id, len(state["attempts"]), meta[key]
    db.commit()
    return claim


def retry_one(executor, account, key, *, clock=lambda: datetime.now(timezone.utc)):
    with executor.session_factory() as db:
        db.info["portfolio_id"] = executor.portfolio_id
        now = clock()
        local = now.astimezone(BJT)
        if local.hour < 22 or (local.hour == 23 and local.minute >= 58):
            return
        claim = _claim(db, account, key, now)
        if not claim:
            return
        run_id, attempt, previous = claim
        # No session transaction or worker sleep during the ten-minute delay / network call.
        if key == "performance_flex_query":
            report = PerformanceHistory(account)
            report.fetch(budget=PERFORMANCE_BUDGET_SECONDS, through=date.fromisoformat(previous["requested_through"]))
        else:
            confirmation = key == "trade_confirmation_query"
            report = FlexHistory(account, confirmation=confirmation)
            if confirmation:
                report.receipt.update({k: previous[k] for k in ("attempted", "baseline_run_id", "gap_reason_code")})
            report.fetch(days=1 if confirmation else 7, through=date.fromisoformat(previous["requested_through"]))

        repo = PositionSnapshotRepository(db)
        repo._begin()
        run = db.get(PositionSnapshotRun, run_id)
        if (run is None or run.portfolio_id != repo._portfolio_id() or run.account_id != account
                or run.status != "success" or run.broker != "snowball"):
            return
        repo._owner_check(run.portfolio_id, run.broker, account)
        meta = context(run)
        attempts = meta["ibkr_flex_retries"][key]["attempts"]
        if len(attempts) != attempt or "finished_at" in attempts[-1] or meta[key] != previous:
            return
        if db.query(PositionSnapshotRun.id).filter_by(portfolio_id=run.portfolio_id, broker=run.broker,
                account_id=account, sync_source="api").filter(PositionSnapshotRun.id > run_id,
                PositionSnapshotRun.status.in_(("running", "success"))).first():
            return
        # Same owner-checked Run and atomic history + receipt transaction as after_upsert.
        db.info["sync_publish_run_id"] = run_id
        report.publish(db, run_id)
        meta = context(run)
        receipt = meta[key]
        attempts = meta["ibkr_flex_retries"][key]["attempts"]
        attempts[-1].update(finished_at=clock().isoformat(), status=receipt["status"],
                            reason_code=receipt.get("reason_code"), committed=receipt["committed"])
        run.context_json = dumps(meta)
        db.commit()
        if key == "performance_flex_query" and receipt["committed"]:
            from backend.services.portfolio_history.estimate_archive import refresh
            refresh(db, "IBKR", account, report)
        if not receipt["committed"] and (attempt == MAX_RETRIES or not retryable(receipt)):
            log.warning("IBKR_FLEX_RETRY_STOPPED run=%s query=%s retry=%s reason=%s",
                        run_id, key, attempt, receipt.get("reason_code"))
        else:
            log.info("IBKR_FLEX_RETRY run=%s query=%s retry=%s committed=%s",
                     run_id, key, attempt, receipt["committed"])


def tick(executor_factory):
    from core.config import settings
    executor = executor_factory()
    if "snowball" not in executor.enabled or not settings.ibkr_account or settings.snowball_account:
        return
    # Common case: a single read, no SQLite writer lock, no provider request.
    now = datetime.now(timezone.utc)
    with executor.session_factory() as db:
        run = _candidate(db, executor.portfolio_id, settings.ibkr_account, now)
        if not run or run.status != "success":
            return
        pending = [key for key in QUERIES if _due(run, key, now)]
    for key in pending:
        try:
            retry_one(executor, settings.ibkr_account, key)
        except Exception:
            log.warning("IBKR_FLEX_RETRY_UNAVAILABLE query=%s", key)


def register_scheduler(scheduler, executor_factory):
    from apscheduler.triggers.cron import CronTrigger

    return scheduler.add_job(tick, CronTrigger(hour="22-23", minute="*", timezone=BJT),
                             args=(executor_factory,), id="ibkr_flex_retry", replace_existing=True,
                             max_instances=1, coalesce=True, misfire_grace_time=60)
