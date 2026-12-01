"""Shared back-end owner for explicit and scheduled Gmail sync runs."""

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import AuthorizedSession
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.services.consumption.analytics import ConsumptionAnalyticsService
from backend.services.consumption.contracts import source_file_hash
from backend.services.consumption.gmail_auth import private_directory
from backend.services.consumption.gmail_auth import refresh
from backend.services.consumption.gmail_collector import CCB, CMB, Gmail, GmailRequestError, collect
from backend.services.consumption.gmail_ingest import CCB_QUALITY_DECISIONS, CCB_REVIEWS, RECEIPTS, ingest_archive
from backend.services.consumption.models import ImportBatch

SHANGHAI = ZoneInfo("Asia/Shanghai")
CONFIG_ENV = "WEALTHPILOT_CONSUMPTION_SYNC_CONFIG"
_IMPORT_TABLES = frozenset({
    "consumption_accounts", "consumption_payment_instruments", "consumption_import_batches",
    "consumption_raw_transactions", "consumption_economic_events", "consumption_event_raw_links",
    "consumption_event_projection_revisions", "consumption_interpretations",
    "consumption_interpretation_audits", RECEIPTS.name, CCB_REVIEWS.name, CCB_QUALITY_DECISIONS.name,
})


def _production_authorizer(action, table, _field, database, source):
    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
        if database != "main" or table not in _IMPORT_TABLES or source is not None:
            return sqlite3.SQLITE_DENY
    elif action not in (
        sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_RECURSIVE,
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _retry(operation):
    for attempt in range(3):
        try:
            return operation()
        except GmailRequestError as exc:
            if exc.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
        except (TransportError, OSError):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)


class SyncRuntime:
    def __init__(self, config):
        from app.database import DB_PATH

        self.archive = Path(config["archive"]).resolve(strict=True)
        self.oauth = Path(config["oauth_state"]).resolve(strict=True)
        self.contract = None
        self.write_enabled = True
        production = Path(DB_PATH)
        if "production_db" in config:
            from app.shared_sqlite import verify

            if "isolated_db" in config:
                raise ValueError("CONSUMPTION_DATABASE_MODE_AMBIGUOUS")
            self.db = Path(config["production_db"]).absolute()
            self.contract = os.environ["WEALTHPILOT_SQLITE_CONTRACT"]
            if self.db != production.absolute() or self.db.stat().st_nlink != 1:
                raise ValueError("CONSUMPTION_PRODUCTION_DB_MISMATCH")
            verify(self.db, self.contract)
            self.write_enabled = config.get("production_sync_enabled") is True
        else:
            self.db = Path(config["isolated_db"]).resolve(strict=True)
            if not self.db.is_relative_to(self.archive) or self.db.stat().st_nlink != 1:
                raise ValueError("ISOLATED_DB_REQUIRED")
            if self.db == production.resolve() or (production.exists() and self.db.samefile(production)):
                raise ValueError("ISOLATED_DB_REQUIRED")
        self.manual = tuple((CMB, Path(path).resolve(strict=True)) for path in config["manual_cmb"])
        if self.contract and self.write_enabled and not self.manual:
            raise ValueError("MANUAL_BASELINE_REQUIRED")
        self.manual += tuple((CCB, Path(path).resolve(strict=True)) for path in config.get("manual_ccb", ()))
        self.ccb_enabled = config.get("ccb_auto_import", False) is True
        self.cron = config.get("cron_enabled", False) is True and self.write_enabled

    @classmethod
    def configured(cls):
        from pocs.chatgpt_skills.prepare import _private
        return cls(json.loads(_private(os.environ[CONFIG_ENV])))

    @contextmanager
    def session(self, *, write=False):
        if write and not self.write_enabled:
            raise ValueError("CONSUMPTION_SYNC_DISABLED")

        def connect():
            if self.contract and write:
                from app.shared_sqlite import writer_connection

                connection = writer_connection(self.db, self.contract)
            else:
                uri = self.db.as_uri() + ("?mode=rw" if write else "?mode=ro")
                connection = sqlite3.connect(uri, uri=True, timeout=8)
            try:
                connection.execute("PRAGMA foreign_keys=ON")
                if not write:
                    connection.execute("PRAGMA query_only=ON")
                    if self.contract:
                        from app.shared_sqlite import verify

                        verify(self.db, self.contract, connection=connection)
                return connection
            except BaseException:
                connection.close()
                raise

        engine = create_engine("sqlite://", creator=connect)
        try:
            with sessionmaker(bind=engine)() as session:
                conn = session.connection()
                if write:
                    if self.contract:
                        conn.connection.driver_connection.set_authorizer(_production_authorizer)
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                    if self.contract:
                        # Provisioned in the maintenance window; online runs never perform DDL.
                        conn.execute(RECEIPTS.select().limit(0))
                        if self.ccb_enabled:
                            for table in (CCB_REVIEWS, CCB_QUALITY_DECISIONS):
                                conn.execute(table.select().limit(0))
                    else:
                        RECEIPTS.create(conn, checkfirst=True)
                else:
                    conn.exec_driver_sql("BEGIN")
                yield session
                if write:
                    session.commit()
        finally:
            engine.dispose()

    def _journal(self, write=False):
        path = self.archive / "gmail-runs.sqlite3"
        if write:
            fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        if not path.is_file() or path.is_symlink():
            return None
        return sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=3)

    def status(self, run_id=None):
        db = self._journal()
        if db is None:
            return None
        try:
            with db:
                query = "SELECT payload FROM runs"
                row = db.execute(query + " WHERE id=?" if run_id else query + " ORDER BY rowid DESC LIMIT 1",
                                 (run_id,) if run_id else ()).fetchone()
                return json.loads(row[0]) if row else None
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            return None
        finally:
            db.close()

    def _write(self, result, *, insert=False):
        db = self._journal(write=True)
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                payload = json.dumps(result, ensure_ascii=False)
                if insert:
                    db.execute("INSERT INTO runs VALUES(?,?)", (result["run_id"], payload))
                else:
                    db.execute("UPDATE runs SET payload=? WHERE id=?", (payload, result["run_id"]))
        finally:
            db.close()

    def start(self, run_id, *, trigger):
        if not self.write_enabled:
            return {"state": "DISABLED", "error": "CONSUMPTION_SYNC_DISABLED"}
        private_directory(self.archive)
        prior = self.status(run_id)
        if prior and prior["state"] != "RUNNING":
            return prior
        fd = os.open(self.archive / "gmail-sync.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return self.status() or {"state": "BUSY"}
        try:
            previous = self.status()
            if previous and previous["state"] == "RUNNING":
                previous.update(state="INTERRUPTED", finished_at=_now(), error="WORKER_INTERRUPTED")
                self._write(previous)
            if prior := self.status(run_id):
                os.close(fd)
                return prior
            result = {"run_id": run_id, "trigger": trigger, "state": "RUNNING", "started_at": _now(),
                      "data_updated_at": (previous or {}).get("data_updated_at"),
                      "bank_latest_statement_date": (previous or {}).get("bank_latest_statement_date", {})}
            self._write(result, insert=True)
            threading.Thread(target=self._run, args=(dict(result), fd), daemon=True, name="gmail-consumption-sync").start()
            return result
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _eligible(session):
        from datetime import date
        from backend.services.consumption.classification_design import EligibilityStatus
        from backend.services.consumption.economic_events import EventType

        adapter = ConsumptionAnalyticsService(session).adapter
        return {p.event_id: p.base_net_amount for p, i in adapter.active_events(
            adapter.expected_account_ids(), date.min, date.max
        ) if p.base_net_amount is not None and i.eligibility_status == EligibilityStatus.ELIGIBLE
            and p.event_type in {EventType.CONSUMPTION, EventType.OTHER}}

    def _net(self, session):
        return sum(self._eligible(session).values(), Decimal(0))

    def public_status(self, run_id=None):
        record = self.status(run_id)
        if not record or record["state"] != "RUNNING":
            return record
        try:
            fd = os.open(self.archive / "gmail-sync.lock", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return record | {"state": "INTERRUPTED", "error": "WORKER_INTERRUPTED"}
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return record
            current = self.status(record["run_id"])
            if current["state"] == "RUNNING":
                return current | {"state": "INTERRUPTED", "error": "WORKER_INTERRUPTED"}
            return current
        finally:
            os.close(fd)

    def _run(self, result, fd):
        result.update(state="FAILED", banks={}, notify=False, authorization="UNKNOWN")
        try:
            if self.manual:
                with self.session() as db:
                    existing = set(db.query(ImportBatch.institution, ImportBatch.source_file_hash).filter_by(
                        statement_type="CREDIT_CARD", status="COMPLETED",
                    ))
                if any((("CMB" if kind == CMB else "CCB"), source_file_hash(path.read_bytes())) not in existing
                       for kind, path in self.manual):
                    result["error"] = "MANUAL_BASELINE_NOT_IMPORTED"
                    return
            credentials = _retry(lambda: refresh(self.oauth))
            result["authorization"] = "REFRESHED"
            with AuthorizedSession(credentials) as session:
                gmail = Gmail(session)
                for kind in (CMB, CCB):
                    try:
                        report = _retry(lambda: collect(gmail, self.archive, (kind,), self.manual, incremental=True))[kind.value]
                        result["banks"][kind.value] = report | {
                            "state": "REVIEW_ONLY" if kind == CCB and not self.ccb_enabled else (
                                "PARTIAL" if report["parse_failed"] or report["missing_payload"] else "OK"
                            ),
                        }
                        if report["latest_statement_date"]:
                            dates = result["bank_latest_statement_date"]
                            dates[kind.value] = max(dates.get(kind.value, ""), report["latest_statement_date"])
                    except Exception as exc:
                        result["banks"][kind.value] = {"state": "FAILED", "error": _error(exc)}
            with self.session(write=True) as db:
                before = self._eligible(db)
                inserted = {}
                imported = ingest_archive(
                    db, self.archive, ccb_enabled=self.ccb_enabled,
                    bank_insertions=inserted, schema_provisioned=self.contract is not None,
                )
                after = self._eligible(db)
                result["net_consumption_change_cny"] = str(sum(after.values(), Decimal(0)) - sum(before.values(), Decimal(0)))
                result["new_consumption_cny"] = str(sum((after[key] for key in after.keys() - before.keys()), Decimal(0)))
            result["import"] = imported
            result["duplicate_and_review_scope"] = "archive"
            for kind in (CMB, CCB):
                result["banks"].setdefault(kind.value, {})["inserted"] = inserted.get(
                    kind.value, {"statements": 0, "transactions": 0},
                )
            if imported["new"]:
                result["data_updated_at"] = _now()
                result["notify"] = True
            errors = [b for b in result["banks"].values() if b["state"] in {"FAILED", "PARTIAL"}]
            result["state"] = ("PARTIAL" if len(errors) < 2 else "FAILED") if errors else "COMPLETED"
        except RefreshError as exc:
            invalid = any(isinstance(arg, dict) and arg.get("error") in {"invalid_grant", "invalid_client"}
                          for arg in exc.args)
            result["authorization"] = "REAUTH_REQUIRED" if invalid else "REFRESH_FAILED"
            result["error"] = result["authorization"]
        except Exception as exc:
            result["error"] = _error(exc)
        finally:
            result["finished_at"] = _now()
            try:
                self._write(result)
            finally:
                os.close(fd)


def _error(exc):
    if isinstance(exc, GmailRequestError):
        return f"GMAIL_HTTP_{exc.status_code}"
    if isinstance(exc, (TransportError, OSError)):
        return "TRANSPORT_OR_IO_ERROR"
    return "SYNC_OPERATION_FAILED"


def register_scheduler(scheduler, runtime):
    from apscheduler.triggers.cron import CronTrigger

    if runtime.cron:
        scheduler.add_job(
            lambda: runtime.start("daily-" + datetime.now(SHANGHAI).date().isoformat(), trigger="schedule"),
            trigger=CronTrigger(hour=9, minute=0, timezone=SHANGHAI),
            id="daily_consumption_gmail", replace_existing=True, coalesce=True,
            max_instances=1, misfire_grace_time=3600,
        )
