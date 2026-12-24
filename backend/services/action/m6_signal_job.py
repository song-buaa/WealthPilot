"""Original monthly UTC signal acquisition, using public GET and existing audit storage."""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import logging

from sqlalchemy import text

from backend.services.broker_sync.binance.client import BinanceReadonlyClient
from .m6_monthly import METHOD, monthly_signal
from .models import AuditLog
from .spot_sizing import canonical

EVENT = "m6_signal_frozen"
logger = logging.getLogger(__name__)


def clock_ms():
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def month_observations(rows, anchor):
    if not isinstance(rows, list) or len(rows) != 10:
        raise ValueError("M6_MONTH_HISTORY_INCOMPLETE")
    end = anchor
    observations = []
    for row in reversed(rows):
        start = (end - timedelta(days=1)).replace(day=1)
        if (not isinstance(row, list) or len(row) < 7
                or type(row[0]) is not int or type(row[6]) is not int
                or row[0] != int(start.timestamp()*1000)
                or row[6] != int(end.timestamp()*1000)-1):
            raise ValueError("M6_MONTH_HISTORY_NOT_CONTIGUOUS")
        observations.append(((end-timedelta(days=1)).date().isoformat(), row[4]))
        end = start
    return list(reversed(observations))


def read_frozen(session, portfolio_id, account, opportunity):
    matching = []
    for row in session.query(AuditLog).filter_by(event_type=EVENT):
        payload = json.loads(row.payload)
        if (payload["portfolio_id"], payload["account"], payload["opportunity"]) == (portfolio_id, account, opportunity):
            matching.append(payload)
    if len(matching) > 1:
        raise ValueError("M6_FROZEN_SIGNAL_CONFLICT")
    if not matching:
        return None
    saved = matching[0]
    anchor = datetime.fromisoformat(opportunity).date()
    signal = monthly_signal(anchor, saved["observations"], known_at=saved["known_at"])
    if saved["method"] != METHOD or canonical(asdict(signal)) != canonical(saved["signal"]):
        raise ValueError("M6_FROZEN_SIGNAL_CONFLICT")
    return signal


def freeze(factory, portfolio_id, account, *, authority_reader, client_factory=BinanceReadonlyClient.public_market_data, clock=clock_ms):
    now = clock()
    moment = datetime.fromtimestamp(now/1000, timezone.utc)
    anchor = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    boundary = int(anchor.timestamp()*1000)
    if not boundary <= now < boundary + 60_000:
        return "OUTSIDE_FREEZE_WINDOW"
    if not authority_reader(portfolio_id, account, now_ms=now):
        return "AUTHORIZATION_DISABLED"
    opportunity = anchor.date().isoformat()
    with factory() as session:
        if read_frozen(session, portfolio_id, account, opportunity):
            return "REPLAYED"
    rows = client_factory().get("/api/v3/klines", {"symbol":"BTCUSDT", "interval":"1M", "limit":10, "endTime":boundary-1})
    known_at = clock()
    observations = month_observations(rows, anchor)
    signal = monthly_signal(anchor.date(), observations, known_at=known_at)
    with factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        if read_frozen(session, portfolio_id, account, opportunity):
            return "REPLAYED"
        if not authority_reader(portfolio_id, account, now_ms=clock()):
            return "AUTHORIZATION_DISABLED"
        if clock() >= boundary + 60_000:
            return "OUTSIDE_FREEZE_WINDOW"
        session.add(AuditLog(event_type=EVENT, payload=canonical({"portfolio_id":portfolio_id,
                    "account":account, "opportunity":opportunity, "method":METHOD,
                    "known_at":known_at, "observations":observations, "signal":asdict(signal)})))
        session.commit()
    return "FROZEN"


def register_scheduler(scheduler, factory, portfolio_id):
    """Register only the on-time acquisition; the owner-only authority gates every run."""
    from backend.core.env import normalized_optional_env
    from .m6_authorization import runtime_reader

    def acquire():
        account = normalized_optional_env("BINANCE_UID")
        if not account:
            return
        try:
            state = freeze(factory, portfolio_id, account, authority_reader=runtime_reader)
            logger.info("M6 monthly signal: %s", state)
        except (ValueError, OSError, TypeError, KeyError):
            logger.warning("M6 monthly signal acquisition unavailable")

    scheduler.add_job(acquire, "cron", id="m6_monthly_signal", day=1, hour=0, minute=0,
                      second="10,25,40", timezone="UTC", max_instances=1, coalesce=True,
                      misfire_grace_time=3, replace_existing=True)
