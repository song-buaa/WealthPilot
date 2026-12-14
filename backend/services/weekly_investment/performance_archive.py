"""Private 4.7 weekly report publisher and exact-period 4.5 plan reader."""

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path

from pocs.chatgpt_skills.position_store import StoreError

from .archive import (
    Archive, PERFORMANCE, PERFORMANCE_SOURCE, SCHEMA, WEEK_BASIS, ReportFiles,
    Slot, WeeklyError, performance_bounds, valid_body, validate_performance_metadata,
)
from .service import WeeklyInvestment

CONFIG_NAME = "weekly-investment.json"
PERFORMANCE_FIELDS = ("input_digest", "quality", "generated_at", "sop_version", "cutoff", "observed_at")


class WeeklyConfigFile(ReportFiles):
    NAME_PATTERN = r"weekly-investment\.json"


def open_configured_archive(folder, portfolio_id):
    """Open the same provisioned private root as the existing MCP archive."""
    try:
        with closing(WeeklyConfigFile(Path(folder), 8192)) as files:
            config = json.loads(files.bounded_read(CONFIG_NAME, 8192))
        if (not isinstance(config, dict) or set(config) != {"root", "portfolio_id", "enable_writes"}
                or type(config["portfolio_id"]) is not int or config["portfolio_id"] != portfolio_id
                or type(config["enable_writes"]) is not bool or not isinstance(config["root"], str)):
            raise ValueError("CONFIG_BINDING")
        return Archive(config["root"], portfolio_id)
    except (OSError, StoreError, TypeError, ValueError):
        raise WeeklyError("WEEKLY_INVESTMENT_ARCHIVE_UNAVAILABLE") from None


def _slot(start, kind):
    if type(start) is not date or start.weekday() != 6 or not 2 <= start.year <= 9997:
        raise WeeklyError("INVALID_WEEK_START")
    monday = (start + timedelta(days=1)).isocalendar()
    return Slot(monday.year, monday.week, kind)


def read_plan(folder, portfolio_id, start: date) -> dict:
    """Read a confirmed plan for exactly this Sunday-start investment week."""
    slot = _slot(start, "plan")
    try:
        with closing(open_configured_archive(folder, portfolio_id)) as archive:
            row = WeeklyInvestment(archive).read_period_record(slot, full=True)
    except WeeklyError as exc:
        if str(exc) != "WEEKLY_INVESTMENT_ARCHIVE_UNAVAILABLE":
            raise
        return dict(status="UNAVAILABLE", markdown=None, sha256=None)
    return {**row, "markdown": row.get("markdown"),
            "sha256": row.get("metadata", {}).get("sha256")}


def _now():
    return datetime.now(timezone.utc)


def _receipt(status, record):
    return dict(status=status, record_id=record["record_id"], version=record["version"],
                sha256=record["sha256"], metadata=record)


def publish_report(folder, portfolio_id, start: date, markdown: str, metadata: dict) -> dict:
    """Publish only the performance slot, with immutable versions and real readback."""
    slot = _slot(start, PERFORMANCE)
    _, end = performance_bounds(slot)
    try:
        body = markdown.encode("utf-8")
        valid_body(body)
        fields = {key: metadata[key] for key in PERFORMANCE_FIELDS}
        fields.update(archive_source=PERFORMANCE_SOURCE, week_basis=WEEK_BASIS,
                      week_start=start.isoformat(), end_exclusive=end.isoformat())
        cutoff, observation, generated = validate_performance_metadata(slot, fields)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise WeeklyError("INVALID_PERFORMANCE_REPORT") from None

    now = _now()
    if now < generated:
        raise WeeklyError("PERFORMANCE_GENERATED_IN_FUTURE")
    try:
        with closing(open_configured_archive(folder, portfolio_id)) as archive, archive.files.locked():
            latest = None
            for version in reversed(archive.versions(slot)):
                saved = archive.read(slot, version)
                if saved is None:
                    raise WeeklyError("CORRUPT")
                prior = saved[0]
                if prior["input_digest"] == fields["input_digest"]:
                    return _receipt("ALREADY_ARCHIVED", prior)
                if latest is None:
                    latest = prior
            if latest is None and now >= cutoff + timedelta(days=7):
                raise WeeklyError("PERFORMANCE_HISTORICAL_IMPORT_NOT_ALLOWED")
            if latest is not None:
                _, prior_observation, prior_generated = validate_performance_metadata(slot, latest)
                if observation < prior_observation or generated < prior_generated:
                    raise WeeklyError("PERFORMANCE_EVIDENCE_OUT_OF_ORDER")

            version = latest["version"] + 1 if latest else 1
            record = dict(
                **fields, schema=SCHEMA, portfolio_id=portfolio_id, record_id=slot.record_id(version),
                year=slot.year, week=slot.week, record_type=slot.record_type, version=version,
                parent_version=latest["version"] if latest else None,
                parent_sha256=latest["sha256"] if latest else None,
                revision_reason="PERFORMANCE_INPUT_CHANGED" if latest else None,
                bytes=len(body), sha256=sha256(body).hexdigest(),
                archived_at=now.isoformat(),
            )
            readback, _ = archive.publish(slot, version, record, body)
            return _receipt("SAVED_AND_READ_BACK", readback)
    except (OSError, StoreError):
        raise WeeklyError("WEEKLY_INVESTMENT_ARCHIVE_UNAVAILABLE") from None
