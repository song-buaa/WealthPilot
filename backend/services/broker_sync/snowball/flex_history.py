"""Optional Activity Flex evidence on the original IBKR account sync."""
from datetime import date, datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import stat
import tempfile
from zoneinfo import ZoneInfo

from sqlalchemy import func

from backend.services.portfolio_history.imports import Coverage, validate_events
from backend.services.portfolio_history.sources import ERRORS, dumps, flex_trade_rows, parse_flex
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import context
from services.broker_sync.snowball.execution_history import COUNT_KEYS, publish_history
from services.broker_sync.snowball.flex_client import FlexClient, FlexError, parse_xml


def archive_report(root, body, digest):
    """Use a pre-provisioned, owner-only store and write exact source bytes once."""
    root = Path(root)
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise FlexError("IBKR_FLEX_ARCHIVE_UNAVAILABLE")
    info = root.stat()
    if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        raise FlexError("IBKR_FLEX_ARCHIVE_UNAVAILABLE")
    dest = root / (digest + ".xml")
    fd, temp = tempfile.mkstemp(dir=root)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp, dest, follow_symlinks=False)
        except FileExistsError:
            info = dest.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != len(body)
                    or dest.read_bytes() != body):
                raise FlexError("IBKR_FLEX_ARCHIVE_UNAVAILABLE")
    finally:
        os.unlink(temp)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return dest.name


def coverage_watermark(previous, start, end):
    """Merge only actual committed report periods. Keep the latest bounded gaps."""
    previous = previous or {}
    intervals = [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in previous.get("intervals", [])]
    merged = []
    for lower, upper in sorted([*intervals, (start, end)]):
        if merged and (lower - merged[-1][1]).days <= 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], upper))
        else:
            merged.append((lower, upper))
    recent = merged[-16:]
    return dict(continuous_from=recent[-1][0].isoformat(), through=recent[-1][1].isoformat(),
                intervals=[[a.isoformat(), b.isoformat()] for a, b in recent],
                gaps=[dict(from_date=(left[1] + timedelta(days=1)).isoformat(),
                           through=(right[0] - timedelta(days=1)).isoformat())
                      for left, right in zip(recent, recent[1:])],
                older_intervals_omitted=previous.get("older_intervals_omitted", False) or len(merged) > len(recent))


CONFIRMATION_QUERY_ENV = "IBKR_TRADE_CONFIRMATION_QUERY_ID"
FLEX_BUDGET_SECONDS = 35
SYNC_FLEX_BUDGET_SECONDS = 55


class FlexHistory:
    def __init__(self, account, *, confirmation=False):
        self.account = account
        self.confirmation = confirmation
        scope = "trade_confirmation_observed_report_only" if confirmation else "activity_flex_observed_report_only"
        self.receipt = dict(scope=scope, queried_count=None,
                            failed_or_conflict_count=0, deduplicated_count=0, unprocessed_count=0,
                            committed=False, **dict.fromkeys(COUNT_KEYS, 0))
        self.events = []
        self.coverage = None
        self.metadata = {}

    def fetch(self, *, days=7, through=None, budget=FLEX_BUDGET_SECONDS):
        query_key = CONFIRMATION_QUERY_ENV if self.confirmation else "IBKR_FLEX_QUERY_ID"
        token, query, root = (os.getenv(name) for name in ("IBKR_FLEX_TOKEN", query_key, "IBKR_FLEX_ARCHIVE_DIR"))
        if not all((token, query, root)):
            configured = any((token, query, root))
            self.receipt.update(status="unavailable", reason_code=(
                "IBKR_FLEX_CONFIG_INCOMPLETE" if configured else "IBKR_FLEX_NOT_CONFIGURED"))
            return
        self.receipt["started_at"] = datetime.now(timezone.utc).isoformat()
        zone = os.getenv("IBKR_FLEX_SOURCE_TIMEZONE", "America/New_York")
        try:
            ZoneInfo(zone)
        except (KeyError, ValueError):
            self.receipt.update(status="failed", reason_code="IBKR_FLEX_CONFIG_INVALID", failed_or_conflict_count=1,
                                finished_at=datetime.now(timezone.utc).isoformat())
            return
        # The Beijing evening schedule predates the close of the US report day.
        # Target completed calendar days and retain the actual returned interval.
        today = datetime.now(ZoneInfo(zone)).date()
        end = through or today - timedelta(days=1)
        start = end - timedelta(days=days - 1)
        self.receipt.update(requested_from=start.isoformat(), requested_through=end.isoformat())
        try:
            if end > today:
                raise FlexError("IBKR_FLEX_RANGE_INVALID")
            if self.confirmation and (days != 1 or through is None or query == os.getenv("IBKR_FLEX_QUERY_ID")):
                raise FlexError("IBKR_FLEX_CONFIG_INVALID")
            client = FlexClient(token, query)
            options = {} if budget == FLEX_BUDGET_SECONDS else {"budget": budget}
            report = client.download(start, end, **options)
            self.prepare(report, start, end, zone, root)
        except FlexError as exc:
            self.receipt.update(status="failed", reason_code=str(exc), failed_or_conflict_count=1)
        except ValueError as exc:
            self.receipt.update(status="evidence_rejected", reason_code=(
                str(exc) if str(exc) in ERRORS else "IBKR_FLEX_RESPONSE_INVALID"), failed_or_conflict_count=1)
        except OSError:
            self.receipt.update(status="failed", reason_code="IBKR_FLEX_ARCHIVE_UNAVAILABLE", failed_or_conflict_count=1)
        finally:
            self.receipt["finished_at"] = datetime.now(timezone.utc).isoformat()

    def prepare(self, report, requested_start, requested_end, zone, root):
        doc = parse_xml(report.body)
        statements = doc.findall("FlexStatements/FlexStatement")
        if doc.tag != "FlexQueryResponse" or len(statements) != 1 or statements[0].get("accountId") != self.account:
            raise FlexError("HISTORY_OWNER_UNPROVEN")
        statement = statements[0]
        report_type = doc.get("type")
        if report_type not in ({"TCF"} if self.confirmation else {None, "", "AF"}):
            raise FlexError("IBKR_FLEX_REPORT_TYPE_MISMATCH")
        start, end = (date.fromisoformat(statement.get(key) or "") for key in ("fromDate", "toDate"))
        if start < requested_start or end > requested_end or start > end:
            raise FlexError("HISTORY_COVERAGE_INVALID")
        tags = ("Trade", "CashTransaction", "TradeConfirm")
        if any(row.get("accountId", None if self.confirmation else self.account) != self.account
               for tag in tags for row in statement.iter(tag)):
            raise FlexError("HISTORY_OWNER_UNPROVEN")
        digest = hashlib.sha256(report.body).hexdigest()
        locator = archive_report(root, report.body, digest)
        self.receipt.update(report_from=start.isoformat(), report_through=end.isoformat(),
                            fetched_at=report.fetched_at, source_sha256=digest)
        section = "TradeConfirms" if self.confirmation else "Trades"
        if statement.find(section) is None:
            raise FlexError("IBKR_FLEX_TRADES_SECTION_MISSING")
        trade_count = len(flex_trade_rows(statement, confirmation=self.confirmation))
        self.receipt.update(queried_count=trade_count, unprocessed_count=trade_count)
        events, metadata = parse_flex(report.body, self.account, zone=zone)
        lower, upper = metadata["report_bounds_utc"][0]
        label = "Trade Confirmation" if self.confirmation else "Activity"
        coverage = Coverage(coverage_start=lower, coverage_end=upper, source_timezone=zone,
                            scope="account", evidence_ref=f"IBKR {label} Flex SHA256 " + digest)
        events = validate_events(events, coverage)
        excluded = len(metadata["fx_conversions"])
        self.receipt.update(excluded_fx_count=excluded, deduplicated_count=len(events),
                            unprocessed_count=len(events), status="completed_with_events" if events else "completed_empty",
                            requested_range_covered=start == requested_start and end == requested_end)
        if excluded:
            self.receipt["exclusion_reason_code"] = "EXCLUDED_FROM_SECURITY_EXECUTIONS"
        self.events, self.coverage = events, coverage
        self.metadata = {**metadata, "archive_locator": locator}

    def publish(self, session, run_id):
        run = session.get(PositionSnapshotRun, run_id)
        meta = context(run)
        source = "ibkr_trade_confirmation" if self.confirmation else "ibkr_flex"
        result = publish_history(session, run, source, self.receipt, self.events, self.coverage,
                                 self.receipt.get("source_sha256"), self.metadata)
        if self.confirmation:
            meta["trade_confirmation_query"] = result
        else:
            result["last_successful_coverage"] = self.activity_watermark(session, run, result)
            meta["flex_history_query"] = result
        run.context_json = dumps(meta)

    @staticmethod
    def activity_watermark(session, run, result=None):
        previous = session.query(PositionSnapshotRun).filter_by(portfolio_id=run.portfolio_id,
            broker=run.broker, account_id=run.account_id, sync_source=run.sync_source, status="success").filter(
            func.json_extract(PositionSnapshotRun.context_json, "$.flex_history_query.last_successful_coverage").is_not(None)
        ).order_by(PositionSnapshotRun.id.desc()).first()
        watermark = (context(previous)["flex_history_query"]["last_successful_coverage"] if previous else None)
        if result and result["committed"]:
            watermark = coverage_watermark(watermark, date.fromisoformat(result["report_from"]),
                                           date.fromisoformat(result["report_through"]))
        return watermark
