"""Recent IBKR executions use the original account Run and B2 transaction."""
from datetime import datetime, timedelta, timezone
import hashlib

from backend.services.portfolio_history.imports import Coverage, import_batch, validate_events
from backend.services.portfolio_history.sources import ERRORS, dumps, recent_ibkr
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import context


OWNER_ERRORS = {"HISTORY_OWNER_UNPROVEN", "HISTORY_ACCOUNT_AMBIGUOUS"}
EVIDENCE_ERRORS = ERRORS - OWNER_ERRORS - {"HISTORY_SCHEMA_REQUIRED"}
COUNT_KEYS = ("inserted_count", "existing_count", "fee_enriched_count")


class ExecutionHistory:
    def __init__(self, client, account):
        self.client = client
        self.account = account
        self.receipt = dict(scope="current_gateway_visible_executions", queried_count=None,
                            exec_details_end=False, deduplicated_count=0, unprocessed_count=0,
                            failed_or_conflict_count=0, committed=False, **dict.fromkeys(COUNT_KEYS, 0))
        self.events = []
        self.fx_conversions = []
        self.coverage = None

    def fetch(self, positions):
        held_listings = {}
        for pos in positions:
            raw = pos.raw_data or {}
            if raw.get("con_id") and raw.get("sec_type") and ":" in pos.symbol:
                held_listings[f"conid:{raw['con_id']}"] = (pos.symbol, pos.currency, raw["sec_type"])
        self.receipt["started_at"] = datetime.now(timezone.utc).isoformat()
        try:
            if not callable(getattr(self.client, "list_execution_details", None)):
                self.receipt.update(status="unavailable", reason_code="IBKR_EXECUTION_QUERY_UNAVAILABLE")
                return
            events = recent_ibkr(self.client, self.account, receipt=self.receipt, held_listings=held_listings,
                                 fx_conversions=self.fx_conversions)
            self.receipt["excluded_fx_count"] = len(self.fx_conversions)
            if self.fx_conversions:
                self.receipt["exclusion_reason_code"] = "EXCLUDED_FROM_SECURITY_EXECUTIONS"
            if not events:
                self.receipt["status"] = "completed_empty"
                return
            end = datetime.fromisoformat(max(event["executed_at"] for event in events)) + timedelta(microseconds=1)
            self.coverage = Coverage(
                coverage_start=min(event["executed_at"] for event in events),
                coverage_end=end.isoformat(), source_timezone="UTC", scope="account",
                evidence_ref="IBKR account-filtered recent execution response")
            self.events = sorted(validate_events(events, self.coverage),
                                 key=lambda event: (event["kind"], event["external_id"]))
            self.receipt.update(status="completed_with_events", deduplicated_count=len(self.events),
                                unprocessed_count=len(self.events))
        except TimeoutError:
            self.receipt.update(status="failed", reason_code="IBKR_EXECUTION_QUERY_TIMEOUT", failed_or_conflict_count=1)
        except (ConnectionError, OSError) as exc:
            reason = ("IBKR_EXECUTION_QUERY_REJECTED" if str(exc) == "IBKR_EXECUTION_QUERY_REJECTED"
                      else "IBKR_EXECUTION_QUERY_UNAVAILABLE")
            self.receipt.update(status="failed", reason_code=reason, failed_or_conflict_count=1)
        except ValueError as exc:
            if str(exc) not in EVIDENCE_ERRORS:
                raise
            self.receipt.update(status="evidence_rejected", reason_code=str(exc),
                                failed_or_conflict_count=1,
                                unprocessed_count=max(0, (self.receipt["queried_count"] or 0) - 1))
        finally:
            self.receipt["finished_at"] = datetime.now(timezone.utc).isoformat()

    def publish(self, session, run_id):
        run = session.get(PositionSnapshotRun, run_id)
        meta = context(run)
        result = publish_history(session, run, "ibkr_recent", self.receipt, self.events, self.coverage,
                                 hashlib.sha256(dumps(self.events).encode()).hexdigest())
        if result["committed"]:
            meta["history_import_id"] = result["import_id"]
        if self.fx_conversions:
            meta["ibkr_gateway_fx_exclusions"] = self.fx_conversions
        meta["history_query"] = result
        meta["history_reason_code"] = result.get("reason_code")
        run.context_json = dumps(meta)


def publish_history(session, run, source, receipt, events, coverage, source_sha, metadata=None):
    """Run owns the outer transaction. Expected source conflicts roll back only this import."""
    result = dict(receipt)
    if coverage is None:
        result["persistence_status"] = "no_events" if result["status"] == "completed_empty" else "not_attempted"
        return result
    try:
        with session.begin_nested():
            imported = import_batch(session, run.portfolio_id, "ibkr", run.account_id, source,
                source_sha, events, coverage.model_dump(), metadata, commit=False)
    except ValueError as exc:
        if str(exc) not in EVIDENCE_ERRORS:
            raise
        result.update(persistence_status="evidence_rejected", reason_code=str(exc),
                      failed_or_conflict_count=1, unprocessed_count=max(0, len(events) - 1))
    else:
        result.update({key: imported[key] for key in COUNT_KEYS})
        result.update(import_id=imported["import_id"], persistence_status="reconciled",
                      committed=True, unprocessed_count=0)
    return result
