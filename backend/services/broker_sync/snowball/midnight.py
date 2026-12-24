"""The existing IBKR read-only Run, once per Beijing midnight."""
from datetime import datetime, timedelta, timezone
import logging
from zoneinfo import ZoneInfo

BJT = ZoneInfo("Asia/Shanghai")
TRIGGER = "ibkr_midnight"
JOB_ID = "ibkr_midnight_boundary_sync"
GRACE_SECONDS = 60
MAX_RETRIES = 2
RETRY_DELAY_SECONDS = 20
PUBLICATION_WINDOW = timedelta(minutes=7)
ATTEMPT_RESERVE = timedelta(seconds=60)
LATE = "IBKR_MIDNIGHT_WINDOW_CLOSED"
log = logging.getLogger(__name__)


def boundary_for(now):
    local = now.astimezone(BJT)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def run(executor_factory):
    """Use existing account ownership, durable claim and last-good fencing."""
    from services.broker_sync.models import PositionSnapshotRun

    try:
        executor = executor_factory()
        jobs, busy = executor.reserve("snowball", TRIGGER)
        if busy:
            log.warning("IBKR_MIDNIGHT_BUSY existing account claim retained")
        for job in jobs:
            run_id = executor.execute(job["broker"], job["run_id"])
            with executor.session_factory() as session:
                record = session.get(PositionSnapshotRun, run_id)
                if record is None or record.status != "success":
                    log.warning("IBKR_MIDNIGHT_FAILED run=%s", run_id)
                else:
                    log.info("IBKR_MIDNIGHT_SUCCESS run=%s", run_id)
    except ValueError as exc:
        log.warning("IBKR_MIDNIGHT_NOT_STARTED %s", LATE if str(exc) == LATE else "CONFIGURATION_OR_CLAIM")
    except Exception:
        log.warning("IBKR_MIDNIGHT_NOT_STARTED EXECUTOR_UNAVAILABLE")


def register_scheduler(scheduler, executor_factory):
    from apscheduler.triggers.cron import CronTrigger

    return scheduler.add_job(run, CronTrigger(hour=0, minute=0, timezone=BJT),
                             args=(executor_factory,), id=JOB_ID, replace_existing=True,
                             max_instances=1, coalesce=True, misfire_grace_time=GRACE_SECONDS)
