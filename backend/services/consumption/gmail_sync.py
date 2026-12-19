"""Shared back-end owner for explicit and scheduled Gmail sync runs."""

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
import logging
import os
from pathlib import Path
import re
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
from backend.services.consumption.gmail_auth import private_directory, write_private
from backend.services.consumption.gmail_auth import refresh
from backend.services.consumption.gmail_collector import CCB, CMB, WECHAT, Gmail, GmailRequestError, collect
from backend.services.consumption.gmail_ingest import CCB_QUALITY_DECISIONS, CCB_REVIEWS, RECEIPTS, ingest_archive
from backend.services.consumption.models import ImportBatch
from backend.services.consumption.wechat_ingest import WECHAT_RECEIPTS, ingest_wechat

logger = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")
CONFIG_ENV = "WEALTHPILOT_CONSUMPTION_SYNC_CONFIG"
_IMPORT_TABLES = frozenset({
    "consumption_accounts", "consumption_payment_instruments", "consumption_import_batches",
    "consumption_raw_transactions", "consumption_economic_events", "consumption_event_raw_links",
    "consumption_event_projection_revisions", "consumption_interpretations",
    "consumption_interpretation_audits", RECEIPTS.name, CCB_REVIEWS.name, CCB_QUALITY_DECISIONS.name,
    WECHAT_RECEIPTS.name,
})


def _production_authorizer(action, table, _field, database, source, *, recurring_rent=False):
    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
        rent_tables = {"consumption_economic_events", "consumption_manual_entries",
                       "consumption_event_projection_revisions", "consumption_interpretations",
                       "consumption_recurring_rent_audit"}
        permitted = (recurring_rent and action == sqlite3.SQLITE_INSERT and table in rent_tables
                     or not recurring_rent and table in _IMPORT_TABLES)
        if database != "main" or not permitted or source is not None:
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
        self.wechat = config.get("wechat_source")
        if self.wechat is not None and (
            not isinstance(self.wechat, dict) or set(self.wechat) != {"sender", "profile"}
            or not isinstance(self.wechat["sender"], str)
            or not re.fullmatch(r"[a-z0-9._+-]+@[a-z0-9.-]+\.[a-z]{2,}", self.wechat["sender"])
            or not isinstance(self.wechat["profile"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", self.wechat["profile"])
        ):
            raise ValueError("WECHAT_SOURCE_CONFIG_INVALID")
        self.cron = config.get("cron_enabled", False) is True and self.write_enabled
        self.hsbc_source = config.get("hsbc_source")
        self.hang_seng_source = config.get("hang_seng_cn_source")
        self.native_sms_source = config.get("native_sms_source")
        self.installment_source = config.get("native_installment_source")
        self.fixed_rent = config.get("fixed_rent")

    @classmethod
    def configured(cls):
        from pocs.chatgpt_skills.prepare import _private
        path = os.environ[CONFIG_ENV]
        runtime = cls(json.loads(_private(path)))
        runtime._native_config_path = path
        return runtime

    def _native_source(self, key, current):
        # Re-read only the newly introduced opt-in sources. Existing Gmail and
        # HSBC settings retain their original boot-time behavior.
        path = getattr(self, "_native_config_path", None)
        if path is None:
            return current
        from pocs.chatgpt_skills.prepare import _private
        try:
            config = json.loads(_private(path))
            return config.get(key) if isinstance(config, dict) else None
        except (ValueError, OSError):
            return None

    @contextmanager
    def session(self, *, write=False, recurring_rent=False):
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
                        conn.connection.driver_connection.set_authorizer(
                            lambda *args: _production_authorizer(*args, recurring_rent=recurring_rent),
                        )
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
                      "wechat_last_checked_at": (previous or {}).get("wechat_last_checked_at"),
                      "bank_latest_statement_date": (previous or {}).get("bank_latest_statement_date", {}),
                      "source_last_query_at": (previous or {}).get("source_last_query_at", {})}
            self._write(result, insert=True)
            threading.Thread(target=self._run, args=(dict(result), fd), daemon=True, name="gmail-consumption-sync").start()
            return result
        except BaseException:
            os.close(fd)
            raise

    def hsbc_interval(self):
        source = self.hsbc_source
        if not (self.cron and self.contract and isinstance(source, dict)
                and source.get("enabled") is True):
            return None
        minutes = source.get("poll_minutes")
        floor = source.get("discover_after_ms")
        if (type(minutes) is int and 5 <= minutes <= 60 and type(floor) is int
                and len(str(floor)) == 13):
            return minutes
        return None

    def poll_hsbc(self):
        """Use the existing Gmail lock, configuration and investment evidence writer."""
        from app.shared_sqlite import private_file
        from backend.services.portfolio_history.hsbc_evidence import scheduled_hsbc

        if self.hsbc_interval() is None:
            return {"state": "DISABLED"}
        fd = os.open(self.archive / "gmail-sync.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"state": "BUSY"}
            folder = private_directory(self.archive / "hsbc-evidence")
            path = folder / "poll-cursor.json"
            now = int(time.time() * 1000)
            configured_floor = self.hsbc_source["discover_after_ms"]
            if now < configured_floor:
                return {"state": "NOT_YET_ACTIVE"}
            cursor = json.loads(private_file(path).read_bytes()) if path.exists() else {}
            if cursor and cursor["activation_ms"] != configured_floor:
                raise ValueError("HSBC_POLL_ACTIVATION_CHANGED")
            previous = cursor.get("checked_ms", configured_floor)
            retry_at = cursor.get("retry_at_ms", 0)
            if now < retry_at:
                return {"state": "BACKOFF"}
            # Do not move the cursor over messages arriving while the query runs.
            overlap = 2 * 86400000
            source = dict(self.hsbc_source, discover_after_ms=max(configured_floor, previous - overlap))
            status = {"state": "PARTIAL"}
            try:
                credentials = _retry(lambda: refresh(self.oauth))
                with AuthorizedSession(credentials) as session:
                    status = scheduled_hsbc(Gmail(session), self.archive, self.db, self.contract,
                                            source, incremental=True)
            except Exception as exc:
                status["error"] = _error(exc)
            good = status["state"] == "OK"
            failures = 0 if good else min(8, cursor.get("failures", 0) + 1)
            delay = min(3600000, (2 ** failures) * 60000) if failures else 0
            write_private(path, json.dumps(dict(activation_ms=configured_floor,
                                                checked_ms=now if good else previous,
                                                retry_at_ms=now + delay, failures=failures)).encode())
            from backend.services.portfolio_history.hsbc_balance import poll_health_path
            health = poll_health_path(self.db)
            private_directory(health.parent)
            write_private(health, json.dumps(dict(state="OK" if good else "PARTIAL",
                                                  valid_until_ms=now + 3 * self.hsbc_interval() * 60000)).encode())
            return status
        finally:
            os.close(fd)

    def poll_bank_notifications(self):
        """Run both banks using the existing schedule and Gmail lock."""
        try:
            hsbc = self.poll_hsbc()
        except Exception as exc:
            hsbc = {"state": "PARTIAL", "error": _error(exc)}
            logger.warning("HSBC notification poll did not complete: %s", hsbc["error"])
        source = getattr(self, "hang_seng_source", None)
        if not (self.cron and self.contract and isinstance(source, dict) and source.get("enabled") is True):
            return hsbc
        try:
            from backend.services.portfolio_history.hang_seng_cn_gmail import Source, poll_hang_seng

            validated = Source.model_validate(source)
            fd = os.open(self.archive / "gmail-sync.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                credentials = _retry(lambda: refresh(self.oauth))
                with AuthorizedSession(credentials) as session:
                    hang_seng = poll_hang_seng(Gmail(session), self.archive, self.db, self.contract,
                                               validated, int(time.time() * 1000))
            finally:
                os.close(fd)
        except BlockingIOError:
            hang_seng = {"state": "BUSY"}
        except Exception as exc:
            hang_seng = {"state": "PARTIAL", "error": _error(exc)}
        if hang_seng["state"] == "PARTIAL":
            logger.warning("Hang Seng notification poll incomplete (rejected=%s, error=%s)",
                           hang_seng.get("rejected", 0), hang_seng.get("error", "NONE"))
        return {"hsbc": hsbc, "hang_seng_cn": hang_seng}

    def poll_native_sms(self):
        source = self._native_source("native_sms_source", getattr(self, "native_sms_source", None))
        if not (self.cron and self.contract and isinstance(source, dict) and source.get("enabled") is True):
            return {"state": "DISABLED"}
        try:
            from sqlalchemy.pool import NullPool
            from app.shared_sqlite import verify, writer_connection
            from backend.services.portfolio_history.native_bank_spool import Rule, poll_spool

            pid = verify(self.db, self.contract)["portfolio_id"]
            rules = [Rule.model_validate(raw) for raw in source["rules"]]
            if not rules or len(rules) > 50 or any(rule.portfolio_id != pid for rule in rules):
                raise ValueError("NATIVE_BANK_SCOPE_UNVERIFIED")
            engine = create_engine("sqlite://", poolclass=NullPool,
                                   creator=lambda: writer_connection(self.db, self.contract))
            try:
                folder = private_directory(self.archive / "native-sms-evidence")
                originals = private_directory(folder / "originals")
                result = poll_spool(engine, source["spool"], rules, archive=originals)
            finally:
                engine.dispose()
            folder = private_directory(self.archive / "native-sms-evidence")
            write_private(folder / "status.json", json.dumps(dict(result, checked_at=_now())).encode())
            return result
        except Exception as exc:
            logger.warning("Native SMS evidence poll incomplete: %s", _error(exc))
            return {"state": "PARTIAL", "error": _error(exc)}

    def poll_native_installment(self):
        source = self._native_source("native_installment_source", getattr(self, "installment_source", None))
        if not (self.cron and self.contract and isinstance(source, dict) and source.get("enabled") is True):
            return {"state": "DISABLED"}
        try:
            from sqlalchemy.pool import NullPool
            from app.shared_sqlite import verify, writer_connection
            from backend.services.portfolio_history.native_installment_statement import poll_installment_archive
            if source["portfolio_id"] != verify(self.db, self.contract)["portfolio_id"]:
                raise ValueError("INSTALLMENT_SCOPE_UNVERIFIED")
            fd = os.open(self.archive / "gmail-sync.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                folder = private_directory(self.archive / "native-installment-evidence")
                # Avoid OAuth/network on most five-minute ticks.
                status = folder / "status.json"
                if status.exists():
                    from app.shared_sqlite import private_file
                    checked = json.loads(private_file(status).read_bytes())["checked_at"]
                    if (datetime.now(timezone.utc) - datetime.fromisoformat(checked)).total_seconds() < 43200:
                        return {"state": "RECENTLY_CHECKED"}
                engine = create_engine("sqlite://", poolclass=NullPool,
                                       creator=lambda: writer_connection(self.db, self.contract))
                try:
                    credentials = _retry(lambda: refresh(self.oauth))
                    with AuthorizedSession(credentials) as session:
                        return poll_installment_archive(Gmail(session), engine, folder, source,
                                                        now=datetime.now(SHANGHAI))
                finally:
                    engine.dispose()
            finally:
                os.close(fd)
        except BlockingIOError:
            return {"state": "BUSY"}
        except Exception as exc:
            logger.warning("Native installment poll incomplete: %s", _error(exc))
            return {"state": "PARTIAL", "error": _error(exc)}

    def poll_financial_notifications(self):
        banks = self.poll_bank_notifications()
        native = self.poll_native_sms()
        installment = self.poll_native_installment()
        if native["state"] == installment["state"] == "DISABLED":
            return banks
        return {"banks": banks, "native_sms": native, "installment": installment}

    def poll_icloud_wise(self):
        source = self._native_source("icloud_wise_source", None)
        if not self.cron or not isinstance(source, dict) or source.get("enabled") is not True:
            return {"state": "DISABLED"}
        try:
            from backend.services.consumption.icloud_mail import poll

            if set(source) != {"enabled", "credentials"} or not isinstance(source["credentials"], str):
                return {"state": "FAILED", "reason": "CREDENTIAL_CONFIG_INVALID"}
            return poll(self.archive / "icloud-wise-evidence", Path(source["credentials"]))
        except (OSError, ValueError):
            logger.warning("iCloud Wise evidence poll could not update private state")
            return {"state": "FAILED", "reason": "PRIVATE_STATE_UNAVAILABLE"}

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
            bank_baseline_missing = False
            if self.manual:
                with self.session() as db:
                    existing = set(db.query(ImportBatch.institution, ImportBatch.source_file_hash).filter_by(
                        statement_type="CREDIT_CARD", status="COMPLETED",
                    ))
                bank_baseline_missing = any(
                    (("CMB" if kind == CMB else "CCB"), source_file_hash(path.read_bytes())) not in existing
                    for kind, path in self.manual
                )
            bank_job = (result.get("trigger") == "schedule" and self.cron and self.contract
                        and isinstance(self.hsbc_source, dict) and self.hsbc_source.get("enabled") is True
                        and self.hsbc_interval() is None)
            if bank_baseline_missing and not self.wechat and not bank_job:
                result["error"] = "MANUAL_BASELINE_NOT_IMPORTED"
                return
            credentials = _retry(lambda: refresh(self.oauth))
            result["authorization"] = "REFRESHED"
            kinds = (CMB, CCB, WECHAT) if self.wechat else (CMB, CCB)
            with AuthorizedSession(credentials) as session:
                gmail = Gmail(session, wechat_sender=self.wechat["sender"]) if self.wechat else Gmail(session)
                if bank_job:
                    try:
                        from backend.services.portfolio_history.hsbc_evidence import scheduled_hsbc
                        scheduled_hsbc(
                            gmail, self.archive, self.db, self.contract, self.hsbc_source)
                    except Exception:
                        logging.getLogger(__name__).warning("HSBC_EVIDENCE_REFRESH_FAILED")
                    if bank_baseline_missing and not self.wechat:
                        result["error"] = "MANUAL_BASELINE_NOT_IMPORTED"
                        return
                for kind in kinds:
                    if bank_baseline_missing and kind != WECHAT:
                        result["banks"][kind.value] = {"state": "FAILED", "error": "MANUAL_BASELINE_NOT_IMPORTED"}
                        continue
                    try:
                        report = _retry(lambda: collect(gmail, self.archive, (kind,), self.manual, incremental=True))[kind.value]
                        result.setdefault("source_last_query_at", {})[kind.value] = _now()
                        result["banks"][kind.value] = report | {
                            "state": "REVIEW_ONLY" if kind == CCB and not self.ccb_enabled else (
                                "PARTIAL" if report["parse_failed"] or report["missing_payload"] else "OK"
                            ),
                        }
                        if kind == WECHAT:
                            result["wechat_last_checked_at"] = _now()
                            result["banks"][kind.value]["checked_at"] = result["wechat_last_checked_at"]
                        if report["latest_statement_date"]:
                            dates = result["bank_latest_statement_date"]
                            dates[kind.value] = max(dates.get(kind.value, ""), report["latest_statement_date"])
                    except Exception as exc:
                        result["banks"][kind.value] = {"state": "FAILED", "error": _error(exc)}
            with self.session(write=True) as db:
                before = self._eligible(db)
                inserted = {}
                imported = dict(new=0, duplicate=0, review=0, inserted_raw=0)
                try:
                    if not bank_baseline_missing:
                        with db.begin_nested():
                            imported = ingest_archive(
                                db, self.archive, ccb_enabled=self.ccb_enabled, bank_insertions=inserted,
                                schema_provisioned=self.contract is not None,
                            )
                except Exception as exc:
                    if not self.wechat:
                        raise
                    inserted.clear()
                    for kind in (CMB, CCB):
                        result["banks"][kind.value].update(state="FAILED", error=_error(exc))
                if self.wechat and result["banks"][WECHAT.value]["state"] != "FAILED":
                    try:
                        with db.begin_nested():
                            wallet = ingest_wechat(db, self.archive, **self.wechat, schema_provisioned=self.contract is not None)
                        result["banks"][WECHAT.value]["import"] = wallet
                        inserted[WECHAT.value] = {"statements": wallet["new"], "transactions": wallet["inserted_raw"]}
                        for key in imported:
                            imported[key] += wallet[key]
                        if wallet["review"]:
                            result["banks"][WECHAT.value]["state"] = "PARTIAL"
                    except Exception as exc:
                        result["banks"][WECHAT.value].update(state="FAILED", error=_error(exc))
                after = self._eligible(db)
                result["net_consumption_change_cny"] = str(sum(after.values(), Decimal(0)) - sum(before.values(), Decimal(0)))
                result["new_consumption_cny"] = str(sum((after[key] for key in after.keys() - before.keys()), Decimal(0)))
            result["import"] = imported
            result["duplicate_and_review_scope"] = "archive"
            for kind in kinds:
                result["banks"].setdefault(kind.value, {})["inserted"] = inserted.get(
                    kind.value, {"statements": 0, "transactions": 0},
                )
            if imported["new"]:
                result["data_updated_at"] = _now()
                result["notify"] = True
            errors = [b for b in result["banks"].values() if b["state"] in {"FAILED", "PARTIAL"}]
            result["state"] = ("PARTIAL" if len(errors) < len(kinds) else "FAILED") if errors else "COMPLETED"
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
    if minutes := runtime.hsbc_interval():
        scheduler.add_job(runtime.poll_financial_notifications, trigger="interval", minutes=minutes,
                          id="hsbc_notification_poll", replace_existing=True,
                          coalesce=True, max_instances=1, misfire_grace_time=60)

    # Separate job on the existing scheduler so IMAP latency cannot delay Gmail.
    icloud = runtime._native_source("icloud_wise_source", None)
    if runtime.cron and isinstance(icloud, dict) and icloud.get("enabled") is True:
        scheduler.add_job(runtime.poll_icloud_wise, trigger="interval", minutes=5,
                          id="icloud_wise_evidence_poll", replace_existing=True,
                          coalesce=True, max_instances=1, misfire_grace_time=60)
