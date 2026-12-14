"""Opt-in, portfolio-bound weekly archive job in the existing Backend process."""
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import logging
from pathlib import Path


from app.shared_sqlite import load_contract, private_file
from .daily_state import BJT, enabled

LOG = logging.getLogger(__name__)
GATE = "weekly-performance-enabled.json"
SOP = "1.0"


def due(config, pid, now):
    if (type(config.get("portfolio_id")) is not int or config.get("portfolio_id") != pid
            or config.get("enabled") is not True):
        return None
    from .weekly_returns import DAY, boundary
    first = date.fromisoformat(config["first_cutoff"])
    today = now.astimezone(BJT).date()
    end = today - (today.weekday()+1) % 7 * DAY
    if first.weekday() != 6 or first > end or now < boundary(end)+timedelta(minutes=30):
        return None
    return end


def render(session, pid, folder, end, plan):
    from .weekly_report import build
    from .weekly_returns import DAY, boundary
    body, observed, sources = build(session, pid, folder, end, plan)
    start = end-7*DAY
    stamp = datetime.now(BJT)
    # Only substantive changes enter revision identity. Read and publish clocks are separate.
    identity = json.dumps([SOP, pid, str(start), plan.get("sha256"), sources, body], ensure_ascii=False)
    digest = sha256(identity.encode()).hexdigest()
    metadata = dict(input_digest=digest, quality="PARTIAL", generated_at=stamp.isoformat(),
                    sop_version=SOP, cutoff=boundary(end).isoformat(), observed_at=observed.isoformat())
    markdown = (f"# WealthPilot 周度投资收益分析报告\n\n"
                f"投资周 {start} 至 {end-DAY}（北京时间） · SOP {SOP} · 条件估算 / 部分覆盖\n\n"
                f"统计截止 {end} 00:00（不含） · 读取 {observed.astimezone(BJT):%Y-%m-%d %H:%M:%S} · "
                f"生成 {stamp:%Y-%m-%d %H:%M:%S} · 北京时间\n\n{body}\n")
    if len(markdown.encode()) > 48*1024:
        raise ValueError("WEEKLY_SIZE")
    return markdown, metadata


def run(database, contract):
    from backend.services.weekly_investment.performance_archive import publish_report, read_plan
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot
    from sqlalchemy.orm import Session
    from .weekly_returns import DAY
    folder = Path(database).resolve().parents[1] / "config"
    gate = folder / GATE
    if not gate.exists() or not enabled(database, contract):
        return None
    pid = load_contract(contract)["portfolio_id"]
    def cutoff():
        return due(json.loads(private_file(gate, 0o600).read_text()), pid, datetime.now(BJT))
    end = cutoff()
    if not end:
        return None
    start = end-7*DAY
    plan = read_plan(folder, pid, start)
    with readonly_snapshot(database, contract) as conn, Session(
            bind=conn, autoflush=False, join_transaction_mode="rollback_only") as session:
        markdown, metadata = render(session, pid, folder, end, plan)
    if cutoff() != end or load_contract(contract)["portfolio_id"] != pid:
        raise ValueError("WEEKLY_SCOPE_CHANGED")
    return publish_report(folder, pid, start, markdown, metadata)


def register_scheduler(scheduler, database, contract):
    from apscheduler.triggers.cron import CronTrigger

    def execute():
        try:
            receipt = run(database, contract)
            if receipt:
                LOG.info("Weekly performance %s %s", receipt["record_id"], receipt["status"])
        except Exception as exc:
            LOG.error("Weekly performance not published (%s)", type(exc).__name__)

    # Sunday initial publication. Subsequent nights check the same key for late evidence.
    scheduler.add_job(execute, CronTrigger(hour=0, minute=30, timezone=BJT), id="weekly_performance",
                      replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=3600)
