"""Optional performance evidence on the existing single-account sync."""
from collections import Counter
from datetime import date, datetime, timedelta
import os
from zoneinfo import ZoneInfo

from backend.services.portfolio_history.period_events import append_period_evidence
from backend.services.portfolio_history.provider_performance import parse_ibkr_performance
from backend.services.portfolio_history.sources import dumps
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import context
from services.broker_sync.snowball.flex_client import FlexClient, FlexError
from services.broker_sync.snowball.flex_history import archive_report


PERFORMANCE_QUERY_ENV = "IBKR_PERFORMANCE_FLEX_QUERY_ID"
PERFORMANCE_BUDGET_SECONDS = 16


class PerformanceHistory:
    def __init__(self, account):
        self.account = account
        self.receipt = {"status": "not_attempted", "committed": False}
        self.observation = self.report = None

    def fetch(self, *, budget, through=None):
        query = os.getenv(PERFORMANCE_QUERY_ENV)
        token, root = (os.getenv(key) for key in ("IBKR_FLEX_TOKEN", "IBKR_FLEX_ARCHIVE_DIR"))
        if not all((query, token, root)) or query in {
            os.getenv("IBKR_FLEX_QUERY_ID"), os.getenv("IBKR_TRADE_CONFIRMATION_QUERY_ID"),
        }:
            self.receipt.update(status="failed", reason_code="IBKR_PERFORMANCE_CONFIG_INVALID")
            return
        try:
            zone = os.getenv("IBKR_FLEX_SOURCE_TIMEZONE", "America/New_York")
            end = through or datetime.now(ZoneInfo(zone)).date() - timedelta(days=1)
            self.receipt["requested_through"] = end.isoformat()
            if budget < 8:
                self.receipt["reason_code"] = "IBKR_FLEX_BUDGET_EXHAUSTED"
                return
            start = end - timedelta(days=6)
            report = FlexClient(token, query).download(start, end, budget=budget)
            observation = parse_ibkr_performance(report.body, self.account, zone=zone,
                                                 requested_start=start, requested_end=end)
            locator = archive_report(root, report.body, observation["source_sha256"])
            self.observation, self.report = observation, report
            self.receipt.update(status="archived", source_sha256=observation["source_sha256"],
                                archive_locator=locator, report_dates=sorted(observation["days"]),
                                fetched_at=report.fetched_at,
                                event_counts=dict(Counter(e["kind"] for e in observation["events"])),
                                issues=observation["issues"])
        except FlexError as exc:
            self.receipt.update(status="failed", reason_code=str(exc))
        except (ValueError, TypeError, KeyError, OSError):
            self.receipt.update(status="evidence_rejected", reason_code="IBKR_PERFORMANCE_EVIDENCE_INVALID")

    def publish(self, session, run_id):
        run = session.get(PositionSnapshotRun, run_id)
        if self.observation is not None:
            observed = self.observation
            days = [date.fromisoformat(day) for day in observed["days"]]
            days.extend(date.fromisoformat(row["business_date"]) for row in observed["events"])
            try:
                with session.begin_nested():
                    ref = append_period_evidence(
                        session, run.portfolio_id, "ibkr", self.account,
                        channel="ibkr-performance-flex", source_sha256=observed["source_sha256"],
                        start=min(days), end=max(days) + timedelta(days=1), events=observed["events"],
                        source_document=self.report.body, commit=False,
                    )
            except ValueError:
                self.receipt.update(status="evidence_rejected", reason_code="IBKR_PERFORMANCE_EVENT_CONFLICT")
            else:
                self.receipt.update(status="published", committed=True, receipt_ref=ref)
        meta = context(run)
        meta["performance_flex_query"] = self.receipt
        run.context_json = dumps(meta)
