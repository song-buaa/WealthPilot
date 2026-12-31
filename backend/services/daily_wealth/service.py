"""Immutable daily evidence and reports in the original private report archive.

No source ledger, U1 candidate, Provider, account sync or independent scheduler.
The B-1 owner supplies the same frozen observation; readers never generate.
"""
from contextlib import closing
from copy import deepcopy
from datetime import date as Date, datetime, timedelta
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat

from app.asset_views import MAX_PAYLOAD
from app.shared_sqlite import load_contract, private_file
from backend.services.portfolio_history.daily_state import ANNUAL_BOUNDARY_DAY, BJT, boundary, pending_window
from backend.services.weekly_investment.archive import Archive, ReportFiles
from pocs.chatgpt_skills.position_store import PositionStore, StoreError

LOG = logging.getLogger(__name__)
SCHEMA = "wealthpilot.daily-wealth-report.v1"
GATE = "daily-wealth-enabled.json"
MAX_REPORT = 1024 * 1024


class ReportError(ValueError):
    pass


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode()


def day_value(value):
    try:
        day = Date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError()
        return day
    except (ValueError, TypeError):
        raise ReportError("DAILY_WEALTH_INVALID_DATE") from None


class DailyFiles(ReportFiles):
    NAME_PATTERN = r"(?:receipts\.lock|capture\.json|record\.json|report\.md|\.pending-[a-f0-9]{32})"


class DailyArchive(Archive):
    """Reuse descriptor-anchored private directories, locks and atomic file IO."""

    def __init__(self, root, portfolio_id, quota):
        super().__init__(root, portfolio_id, quota)

    def parts(self, day, revision):
        day_value(day)
        if type(revision) is not int or not 1 <= revision <= 999999:
            raise ReportError("DAILY_WEALTH_INVALID_REVISION")
        return day, f"v{revision:06d}"

    def revisions(self, day):
        day_value(day)
        try:
            with self.directory((day,)) as fd:
                return sorted(int(n[1:]) for n in os.listdir(fd) if re.fullmatch(r"v[0-9]{6}", n))
        except FileNotFoundError:
            return []

    def read_capture(self, day, revision=1):
        try:
            with self.directory(self.parts(day, revision)) as fd:
                try:
                    raw = self._at(fd, DailyFiles).bounded_read("capture.json", MAX_PAYLOAD)
                except FileNotFoundError:
                    if any(n in os.listdir(fd) for n in ("record.json", "report.md")):
                        raise ReportError("DAILY_WEALTH_CORRUPT") from None
                    return None
        except FileNotFoundError:
            return None
        try:
            capture = json.loads(raw)
            digest = capture.pop("sha256")
            if (capture["schema_version"] != SCHEMA or capture["portfolio_id"] != self.portfolio_id
                    or capture["business_date"] != day or capture["revision"] != revision
                    or sha256(encoded(capture)).hexdigest() != digest):
                raise ValueError()
            capture["sha256"] = digest
            return capture
        except (KeyError, TypeError, ValueError):
            raise ReportError("DAILY_WEALTH_CORRUPT") from None

    def read_record(self, day, revision=None):
        revisions = self.revisions(day)
        if not revisions:
            return None
        revision = revision if revision is not None else revisions[-1]
        capture = self.read_capture(day, revision)
        if capture is None:
            return None
        with self.directory(self.parts(day, revision)) as fd:
            files = self._at(fd, DailyFiles)
            try:
                raw = files.bounded_read("record.json", 256 * 1024)
            except FileNotFoundError:
                return dict(status="CAPTURED", business_date=day, revision=revision,
                            snapshot_sha256=capture["sha256"])
            try:
                record = json.loads(raw)
                integrity = record.pop("metadata_sha256")
                if integrity != sha256(encoded(record)).hexdigest():
                    raise ValueError()
                record["metadata_sha256"] = integrity
                body = files.bounded_read("report.md", MAX_REPORT)
                if (record["schema_version"] != SCHEMA or record["status"] != "ARCHIVED"
                        or record["portfolio_id"] != self.portfolio_id or record["business_date"] != day
                        or record["revision"] != revision or record["snapshot_sha256"] != capture["sha256"]
                        or record["report_sha256"] != sha256(body).hexdigest()
                        or record["report_bytes"] != len(body)):
                    raise ValueError()
                return dict(record, markdown=body.decode(), snapshot=capture["view"])
            except (FileNotFoundError, UnicodeError, KeyError, TypeError, ValueError):
                raise ReportError("DAILY_WEALTH_CORRUPT") from None

    def _used(self, directory):
        """Count Finder metadata without opening it or relaxing business-file checks."""
        total = 0
        for name in os.listdir(directory):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if name == ".DS_Store":
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1):
                    raise StoreError("RESULT_STORAGE_UNSAFE")
                total += info.st_size
            elif stat.S_ISDIR(info.st_mode):
                nested = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                try:
                    PositionStore._check(os.fstat(nested), directory=True)
                    total += self._used(nested)
                finally:
                    os.close(nested)
            else:
                PositionStore._check(info)
                total += info.st_size
        return total

    def capacity(self, additional, *, stage="preflight"):
        try:
            available = os.fstatvfs(self.files.fd)
            if (self._used(self.files.fd) + additional > self.quota
                    or additional > available.f_bavail * available.f_frsize):
                raise ReportError("DAILY_WEALTH_CAPACITY")
        except StoreError:
            LOG.warning("Daily wealth capacity failed: stage=%s code=RESULT_STORAGE_UNSAFE", stage)
            raise
        except ReportError:
            LOG.warning("Daily wealth capacity failed: stage=%s code=DAILY_WEALTH_CAPACITY", stage)
            raise
        except OSError:
            LOG.warning("Daily wealth capacity failed: stage=%s code=DAILY_WEALTH_STORAGE_IO", stage)
            raise

    def capture(self, day, view, *, revision=1, approval=None):
        """First durable write is the immutable source, before rendering attempts."""
        with self.files.locked():
            if prior := self.read_capture(day, revision):
                return prior
            if revision > 1:
                prior = self.read_record(day, revision - 1)
                if (not prior or prior["status"] != "ARCHIVED" or not isinstance(approval, dict)
                        or set(approval) != {"owner_ref", "reason", "source_sha256"}
                        or not all(isinstance(v, str) and v.strip() for v in approval.values())
                        or approval["source_sha256"] != sha256(encoded(view)).hexdigest()):
                    raise ReportError("DAILY_WEALTH_REVISION_EVIDENCE_REQUIRED")
            captured = datetime.fromisoformat(view["captured_at"])
            if (view.get("portfolio_id") != self.portfolio_id or view.get("state") != "ready"
                    or captured.utcoffset() is None or not pending_window(day_value(day), captured)):
                raise ReportError("DAILY_WEALTH_CAPTURE_WINDOW_MISSED")
            history = []
            # Freeze the comparison references too: retries cannot gain new hindsight.
            for offset in range(30, 0, -1):
                prev = (day_value(day) - timedelta(days=offset)).isoformat()
                if r := self.read_record(prev):
                    if r["status"] == "ARCHIVED":
                        history.append(dict(r["summary"], report_sha256=r["report_sha256"]))
            capture = dict(schema_version=SCHEMA, portfolio_id=self.portfolio_id, business_date=day,
                           revision=revision, view=deepcopy(view), history=history, approval=approval)
            capture["sha256"] = sha256(encoded(capture)).hexdigest()
            raw = encoded(capture)
            if len(raw) > MAX_PAYLOAD:
                raise ReportError("DAILY_WEALTH_CAPTURE_TOO_LARGE")
            self.capacity(len(raw), stage="capture")
            with self.directory(self.parts(day, revision), create=True) as fd:
                self._at(fd, DailyFiles).write_bytes("capture.json", raw, immutable=True)
            if self.read_capture(day, revision) != capture:
                raise ReportError("DAILY_WEALTH_READBACK_FAILED")
            return capture

    def publish(self, day, revision=1):
        from .render import build
        with self.files.locked():
            prior = self.read_record(day, revision)
            if prior is None:
                raise ReportError("DAILY_WEALTH_MISSING")
            if prior["status"] == "ARCHIVED":
                return prior
            capture = self.read_capture(day, revision)
            rendered = build(capture["view"], day, capture["history"])
            body = rendered.pop("markdown").encode()
            if not body or len(body) > MAX_REPORT:
                raise ReportError("DAILY_WEALTH_REPORT_TOO_LARGE")
            record = dict(rendered, schema_version=SCHEMA, status="ARCHIVED", portfolio_id=self.portfolio_id,
                          business_date=day, revision=revision,
                          record_id=f"daily-wealth:{day}:v{revision:06d}",
                          snapshot_id=f"daily-wealth:{self.portfolio_id}:{day}:v{revision:06d}",
                          snapshot_sha256=capture["sha256"], report_sha256=sha256(body).hexdigest(),
                          report_bytes=len(body), generated_at=datetime.now(BJT).isoformat(),
                          captured_at=capture["view"]["captured_at"],
                          business_boundary=boundary(day_value(day)).isoformat())
            record["metadata_sha256"] = sha256(encoded(record)).hexdigest()
            raw = encoded(record)
            self.capacity(len(body) + len(raw), stage="publish")
            with self.directory(self.parts(day, revision)) as fd:
                files = self._at(fd, DailyFiles)
                try:
                    files.write_bytes("report.md", body, immutable=True)
                except FileExistsError:
                    if files.bounded_read("report.md", MAX_REPORT) != body:
                        raise ReportError("DAILY_WEALTH_RENDER_CONFLICT") from None
                # record.json is the atomic publication marker; readers ignore incomplete bodies.
                files.write_bytes("record.json", raw, immutable=True)
            return self.read_record(day, revision)


def config(folder, portfolio_id):
    try:
        c = json.loads(private_file(Path(folder) / GATE, 0o600).read_bytes())
        if (set(c) != {"enabled", "portfolio_id", "first_business_date", "root", "quota_bytes"}
                or type(c["enabled"]) is not bool or type(c["portfolio_id"]) is not int
                or c["portfolio_id"] != portfolio_id or type(c["quota_bytes"]) is not int
                or not 8 * MAX_PAYLOAD <= c["quota_bytes"] <= 2 * 1024**3):
            raise ValueError()
        day_value(c["first_business_date"])
        expected = Path(folder).absolute().parent / "data" / "daily-wealth"
        if Path(c["root"]) != expected or expected.resolve() != expected:
            raise ValueError()
        return c
    except (OSError, KeyError, TypeError, ValueError):
        raise ReportError("DAILY_WEALTH_NOT_CONFIGURED") from None


def open_archive(folder, portfolio_id):
    c = config(folder, portfolio_id)
    return DailyArchive(c["root"], portfolio_id, c["quota_bytes"])


def query(folder, portfolio_id, *, date=None, start_date=None, end_date=None, revision=None, limit=31, offset=0):
    """Only read and verify existing formal reports. Never fall back to yesterday."""
    if type(limit) is not int or not 1 <= limit <= 31 or type(offset) is not int or offset < 0:
        raise ReportError("DAILY_WEALTH_INVALID_QUERY")
    if date is not None and (start_date is not None or end_date is not None):
        raise ReportError("DAILY_WEALTH_INVALID_QUERY")
    if date is None and (start_date is None) != (end_date is None):
        raise ReportError("DAILY_WEALTH_INVALID_QUERY")
    if date is None and start_date is None:
        date = datetime.now(BJT).date().isoformat()
    start = day_value(date or start_date)
    end = day_value(date or end_date)
    if end < start or (end-start).days > 365 or (revision is not None and date is None):
        raise ReportError("DAILY_WEALTH_INVALID_QUERY")
    if revision is not None and (type(revision) is not int or not 1 <= revision <= 999999):
        raise ReportError("DAILY_WEALTH_INVALID_REVISION")
    try:
        with closing(open_archive(folder, portfolio_id)) as archive:
            if date:
                record = archive.read_record(date, revision)
                if record and record["status"] == "ARCHIVED":
                    record = dict(record)
                    # Public report consumer needs archived output, not U1 internals
                    # or unredacted raw Position/account inventory.
                    record.pop("snapshot", None)
                return record or dict(status="MISSING", business_date=date, portfolio_id=portfolio_id)
            days = [(start + timedelta(days=i)).isoformat() for i in range((end-start).days + 1)]
            page = days[offset:offset+limit]
            items, missing, pending = [], [], []
            for day in page:
                r = archive.read_record(day)
                if not r:
                    missing.append(day)
                elif r["status"] != "ARCHIVED":
                    pending.append(day)
                else:
                    items.append({k: r[k] for k in ("business_date", "revision", "record_id", "summary", "quality",
                                                    "report_sha256", "snapshot_sha256", "captured_at")})
            return dict(status="OK", portfolio_id=portfolio_id, items=items, missing_dates=missing,
                        captured_not_archived=pending, total_days=len(days),
                        next_offset=offset+limit if offset+limit < len(days) else None,
                        trend=[r["summary"] for r in items])
    except (OSError, StoreError, UnicodeError, json.JSONDecodeError):
        raise ReportError("DAILY_WEALTH_ARCHIVE_UNAVAILABLE") from None


def _annual_report_scope(database, contract, pid, day, view):
    """Consume only the verified first U1 from this exact shared observation."""
    from app import asset_views
    from backend.services.portfolio_history import daily_state
    from backend.services.investable_assets import project_investable_assets
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS, digest
    from backend.services.investment_policy.runtime import resolve

    from .render import minor

    link = view["daily_wealth_annual_u1"]
    with daily_state._reader(database, contract) as (conn, owner):
        annual = daily_state.read_boundary(conn, pid, day, revision=1) if owner == pid else None
        if not annual:
            raise ValueError("WEALTH_REPORT_ANCHOR_MISSING")
        reference = annual["payload"]["reference"]
        if (reference.get("wealth_binding") != daily_state.ANNUAL_BINDING
                or link != {k: reference[k] for k in ("u1_ref", "u1_payload_sha256")}):
            raise ValueError("WEALTH_REPORT_ANCHOR_INVALID")
        raw, = conn.execute(
            "SELECT payload_json FROM wealth_snapshots WHERE id=? AND portfolio_id=?",
            (asset_views.snapshot_number(link["u1_ref"]), pid)).fetchone()
    frozen = asset_views.decode(raw)
    registered = frozen["annual_registered_wealth"]["items"]
    if (frozen["captured_at"] != view["captured_at"] or frozen["totals"] != view["totals"]
            or frozen["views"] != {k: v for k, v in view["views"].items() if k != "get_retirement_overview"}):
        raise ValueError("WEALTH_REPORT_OBSERVATION_MISMATCH")
    scope = dict(denominator=REGISTERED_LIQUID_ASSETS, amount_cny_minor=None, qualified=False,
                 revision=annual["revision"], evidence_sha256=annual["evidence_sha256"],
                 boundary_items=[{k: row[k] for k in ("source_ref", "boundary_cny_amount", "boundary_quality", "effective_at")}
                                 for row in registered])
    # Resolve the policy at the cutoff once. Subsequent reads use only the archived receipt.
    try:
        policy = resolve(pid, as_of=boundary(day).isoformat())
        if (policy.get("status") != "ACTIVE"
                or policy["snapshot"]["allocation"]["denominator"] != REGISTERED_LIQUID_ASSETS):
            return {**scope, "gap": "日界生效政策或登记流动资产口径未核实"}
        scope["policy_sha256"] = policy["policy_reference"]["bundle_sha256"]
        projection = project_investable_assets(
            frozen, portfolio_id=pid, snapshot_id=link["u1_ref"], snapshot_sha256=digest(frozen),
            at=datetime.fromisoformat(frozen["captured_at"]), denominator_basis=REGISTERED_LIQUID_ASSETS)
        assets = projection.policy_assets
        if (projection.status == "QUALIFIED" and assets.denominator_qualified and assets.denominator_cny is not None
                and assets.denominator_basis == REGISTERED_LIQUID_ASSETS and assets.pension_exclusion_verified
                and assets.deduplication_verified and assets.fx_qualified and assets.complete_inventory):
            scope.update(qualified=True, amount_cny_minor=minor(assets.denominator_cny))
        else:
            scope["gap"] = "同次冻结的资产范围、持仓去重或估值资格待核"
            scope["issues"] = sorted({code.rsplit(":", 1)[-1] for code in assets.issues})
            if "GUOJIN_CASH_BALANCE_UNKNOWN" in scope["issues"]:
                scope["gap"] = "国金现金缺证，普通可投资资产分母待核"
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError, sqlite3.Error):
        scope["gap"] = "同次冻结的政策或专业投影不可用"
    return scope


def retain_observation(database, contract, day, view):
    pid = load_contract(contract)["portfolio_id"]
    folder = Path(contract).parent
    c = config(folder, pid)
    if not c["enabled"]:
        return None
    key = day.isoformat() if isinstance(day, Date) else day
    if key < c["first_business_date"]:
        return None
    if key == ANNUAL_BOUNDARY_DAY.isoformat():
        try:
            scope = _annual_report_scope(database, contract, pid, day_value(key), view)
        except (ValueError, KeyError, TypeError, OSError, ArithmeticError, sqlite3.Error):
            scope = {"qualified": False, "amount_cny_minor": None, "gap": "年度首版冻结绑定未核实"}
        view = {**view, "annual_report_scope": scope}
    with closing(open_archive(folder, pid)) as archive:
        archive.capture(key, view)
        for attempt in range(2):
            try:
                record = archive.publish(key)
                return {k: record[k] for k in ("record_id", "status", "report_sha256", "snapshot_sha256")}
            except OSError:
                if attempt:
                    raise


def bind_capture(database, contract):
    """Opt-in callback on the original B-1 job, plus bounded frozen-only recovery."""
    if not contract:
        return None
    folder = Path(contract).parent
    if not (folder / GATE).exists():
        return None
    pid = load_contract(contract)["portfolio_id"]
    c = config(folder, pid)
    if not c["enabled"]:
        return None
    def capture(db, cx, day, view):
        return retain_observation(db, cx, day, view)
    def needs_capture(day):
        current = config(folder, pid)
        if not current["enabled"] or day.isoformat() < current["first_business_date"]:
            return False
        with closing(open_archive(folder, pid)) as archive:
            return archive.read_capture(day.isoformat()) is None
    def recover():
        current = config(folder, pid)
        if not current["enabled"]:
            return
        with closing(open_archive(folder, pid)) as archive:
            for delta in range(2, -1, -1):
                key = (datetime.now(BJT).date() - timedelta(days=delta)).isoformat()
                if key < current["first_business_date"]:
                    continue
                if archive.read_capture(key):
                    for attempt in range(2):
                        current = config(folder, pid)
                        if not current["enabled"] or key < current["first_business_date"]:
                            return
                        try:
                            archive.publish(key)
                            break
                        except OSError:
                            if attempt:
                                raise
    capture.needs_capture, capture.recover = needs_capture, recover
    return capture
