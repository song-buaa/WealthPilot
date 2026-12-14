"""Immutable Markdown and metadata in the private, operator-provisioned archive."""
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import NamedTuple
from zoneinfo import ZoneInfo

from pocs.chatgpt_skills.position_store import PositionStore, StoreError, encode

MAX_BODY = 48 * 1024
MAX_META = 8 * 1024
DEFAULT_QUOTA = 64 * 1024 * 1024
SCHEMA = "wealthpilot.weekly-investment.v1"
YEAR = r"[0-9]{4}"
WEEK = r"W[0-9]{2}"
VERSION = r"v[0-9]{6}"
HUMAN_TYPES = ("plan", "review")
PERFORMANCE = "performance"
TYPES = (*HUMAN_TYPES, PERFORMANCE)
WEEK_BASIS = "ASIA_SHANGHAI_SUNDAY"
PERFORMANCE_SOURCE = "WEEKLY_PERFORMANCE_ENGINE"
BEIJING = ZoneInfo("Asia/Shanghai")
HEX = r"[0-9a-f]{64}"
RECORD = re.compile(rf"({YEAR})-W([0-9]{{2}})-(plan|review|performance)-v([0-9]{{6}})")


class WeeklyError(ValueError):
    pass


class Slot(NamedTuple):
    year: int
    week: int
    record_type: str

    def parts(self):
        iso_monday(self.year, self.week)
        if self.record_type not in TYPES:
            raise WeeklyError("INVALID_RECORD_TYPE")
        return f"{self.year:04d}", f"W{self.week:02d}", self.record_type

    def record_id(self, version):
        if type(version) is not int or not 1 <= version <= 999999:
            raise WeeklyError("INVALID_RECORD_VERSION")
        return "-".join((*self.parts(), f"v{version:06d}"))


def iso_monday(year, week):
    # Leave room on either side for the entire four-week window.
    if type(year) is not int or type(week) is not int or not 2 <= year <= 9998:
        raise WeeklyError("INVALID_ISO_WEEK")
    try:
        return date.fromisocalendar(year, week, 1)
    except ValueError:
        raise WeeklyError("INVALID_ISO_WEEK") from None


def performance_bounds(slot):
    start = iso_monday(slot.year, slot.week) - timedelta(days=1)
    return start, start + timedelta(days=7)


def aware_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("TIMEZONE_REQUIRED")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("TIMEZONE_REQUIRED")
    return stamp


def validate_performance_metadata(slot, metadata):
    start, end = performance_bounds(slot)
    cutoff = aware_timestamp(metadata.get("cutoff"))
    observed = aware_timestamp(metadata.get("observed_at"))
    generated = aware_timestamp(metadata.get("generated_at"))
    if (metadata.get("archive_source") != PERFORMANCE_SOURCE
            or any(key in metadata for key in ("confirmation_source", "confirmed_on",
                                                "token_sha256", "confirmation_sha256", "preview_fingerprint"))
            or metadata.get("week_basis") != WEEK_BASIS
            or metadata.get("week_start") != start.isoformat()
            or metadata.get("end_exclusive") != end.isoformat()
            or cutoff != datetime.combine(end, time.min, BEIJING)
            or generated < cutoff or observed > generated
            or not isinstance(metadata.get("input_digest"), str)
            or not re.fullmatch(HEX, metadata["input_digest"])
            or any(not isinstance(metadata.get(key), str) or not metadata[key].strip()
                   for key in ("quality", "sop_version"))):
        raise ValueError("INVALID_PERFORMANCE_METADATA")
    return cutoff, observed, generated


def decode_id(record_id):
    match = RECORD.fullmatch(record_id)
    if not match:
        raise WeeklyError("INVALID_RECORD_ID")
    year, week, kind, version = match.groups()
    slot = Slot(int(year), int(week), kind)
    slot.record_id(int(version))
    return slot, int(version)


def valid_body(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise WeeklyError("INVALID_MARKDOWN") from None
    if not raw or len(raw) > MAX_BODY or not text.strip() or "\0" in text:
        raise WeeklyError("INVALID_MARKDOWN")
    return text


class ReportFiles(PositionStore):
    NAME_PATTERN = r"(?:receipts\.lock|report\.md|record\.json|\.pending-[a-f0-9]{32})"

    def bounded_read(self, name, limit):
        with os.fdopen(self._open(name, os.O_RDONLY), "rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise WeeklyError("CORRUPT")
        return raw


class Archive:
    def __init__(self, root, portfolio_id, quota=DEFAULT_QUOTA):
        if type(portfolio_id) is not int or portfolio_id < 1:
            raise WeeklyError("ARCHIVE_PORTFOLIO_INVALID")
        self.root = Path(root)
        self.portfolio_id = portfolio_id
        self.quota = quota
        self.files = ReportFiles(self.root, quota)

    def close(self):
        self.files.close()

    @contextmanager
    def directory(self, parts, *, create=False):
        fd = os.dup(self.files.fd)
        try:
            for component in parts:
                if create:
                    try:
                        os.mkdir(component, 0o700, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
                PositionStore._check(os.fstat(fd), directory=True)
            yield fd
        finally:
            os.close(fd)

    def versions(self, slot):
        try:
            with self.directory(slot.parts()) as directory:
                return sorted(int(n[1:]) for n in os.listdir(directory) if re.fullmatch(VERSION, n))
        except FileNotFoundError:
            return []

    def keys(self, year=None, week=None, record_type=None):
        def children(parts, pattern):
            with self.directory(parts) as directory:
                return sorted(n for n in os.listdir(directory) if re.fullmatch(pattern, n))

        years = children((), YEAR)
        for y in reversed(years):
            if year is not None and y != f"{year:04d}":
                continue
            for w in reversed(children((y,), WEEK)):
                if week is not None and int(w[1:]) != week:
                    continue
                for kind in children((y, w), r"plan|review|performance"):
                    if record_type is not None and kind != record_type:
                        continue
                    slot = Slot(int(y), int(w[1:]), kind)
                    for version in reversed(self.versions(slot)):
                        yield slot, version

    def read(self, slot, version=None):
        if version is None:
            versions = self.versions(slot)
            if not versions:
                return None
            version = versions[-1]
        record_id = slot.record_id(version)
        try:
            with self.directory((*slot.parts(), f"v{version:06d}")) as directory:
                files = self._at(directory)
                try:
                    metadata = json.loads(files.bounded_read("record.json", MAX_META))
                    if (not isinstance(metadata, dict)
                            or metadata.get("schema") != SCHEMA
                            or metadata.get("portfolio_id") != self.portfolio_id
                            or metadata.get("record_id") != record_id
                            or metadata.get("version") != version
                            or metadata.get("parent_version") != (version - 1 or None)
                            or metadata.get("year") != slot.year or metadata.get("week") != slot.week
                            or metadata.get("record_type") != slot.record_type
                            or not isinstance(metadata.get("archived_at"), str)):
                        raise WeeklyError("CORRUPT")
                    if slot.record_type == PERFORMANCE:
                        validate_performance_metadata(slot, metadata)
                        aware_timestamp(metadata["archived_at"])
                    else:
                        if (metadata.get("confirmation_source") not in {
                                "CLIENT_ATTESTED_EXPLICIT_USER_CONFIRMATION", "PO_APPROVED_ORIGINAL_IMPORT"}
                                or not isinstance(metadata.get("confirmed_on"), str)):
                            raise WeeklyError("CORRUPT")
                        date.fromisoformat(metadata["confirmed_on"])
                        if metadata["confirmation_source"] == "CLIENT_ATTESTED_EXPLICIT_USER_CONFIRMATION" and any(
                            not isinstance(metadata.get(key), str) or not re.fullmatch(HEX, metadata[key])
                            for key in ("confirmation_sha256", "preview_fingerprint", "token_sha256")
                        ):
                            raise WeeklyError("CORRUPT")
                    body = files.bounded_read("report.md", MAX_BODY)
                    valid_body(body)
                    if metadata.get("sha256") != sha256(body).hexdigest() or metadata.get("bytes") != len(body):
                        raise WeeklyError("CORRUPT")
                except (FileNotFoundError, ValueError, UnicodeError):
                    raise WeeklyError("CORRUPT") from None
        except FileNotFoundError:
            return None
        return metadata, body

    def _at(self, directory, files_type=ReportFiles):
        # Borrow the anchored directory descriptor. The surrounding context owns it.
        files = files_type.__new__(files_type)
        files.fd, files.quota = directory, self.quota
        return files

    def _used(self, directory):
        total = 0
        for name in os.listdir(directory):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                PositionStore._check(info)
                total += info.st_size
                continue
            nested = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            try:
                PositionStore._check(os.fstat(nested), directory=True)
                total += self._used(nested)
            finally:
                os.close(nested)
        return total

    def publish(self, slot, version, metadata, body):
        """Called while holding the root writer lock. Rename publishes both files."""
        if slot.record_type == PERFORMANCE:
            validate_performance_metadata(slot, metadata)
        raw = encode(metadata)
        available = os.fstatvfs(self.files.fd)
        needed = len(raw) + len(body)
        if (len(raw) > MAX_META or self._used(self.files.fd) + needed > self.quota
                or needed > available.f_bavail * available.f_frsize):
            raise WeeklyError("ARCHIVE_CAPACITY")
        target = f"v{version:06d}"
        stage = ".stage-" + secrets.token_hex(16)
        with self.directory(slot.parts(), create=True) as parent:
            try:
                os.stat(target, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise WeeklyError("VERSION_CONFLICT")
            os.mkdir(stage, 0o700, dir_fd=parent)
            with self.directory((*slot.parts(), stage)) as directory:
                files = self._at(directory)
                files.write_bytes("report.md", body)
                files.write_bytes("record.json", raw)
                if files.bounded_read("report.md", MAX_BODY) != body or files.bounded_read("record.json", MAX_META) != raw:
                    raise WeeklyError("ARCHIVE_VERIFICATION_FAILED")
                os.rename(stage, target, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
        saved = self.read(slot, version)
        if saved != (metadata, body):
            raise WeeklyError("ARCHIVE_VERIFICATION_FAILED")
        return saved
