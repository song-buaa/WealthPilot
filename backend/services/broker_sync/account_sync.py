"""Scope and safe projections for the original account sync writer and Run."""
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.models import Position
from app.sync_status import _public_quality, safe_sync_reason
from backend.services.action.ownership import stored_account_ref
from backend.services.portfolio_history.models import HistoryEvent, HistoryImport
from pocs.chatgpt_skills.contracts import ACCOUNT_REF_PATTERN, SYNC_REQUEST_PATTERN, SyncBroker
from pocs.chatgpt_skills.prepare import _private
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import account_request_run, context


APPROVAL_ENV = "WEALTHPILOT_ACCOUNT_SYNC_APPROVAL_FILE"
MAX_APPROVAL_AGE = timedelta(minutes=5)
ERRORS = {
    "ACCOUNT_SYNC_NOT_CONFIGURED", "ACCOUNT_SYNC_SCOPE_MISMATCH", "ACCOUNT_SYNC_REQUEST_CONFLICT",
    "ACCOUNT_SYNC_APPROVAL_REQUIRED", "ACCOUNT_SYNC_APPROVAL_EXPIRED", "ACCOUNT_SYNC_APPROVAL_MISMATCH",
    "ACCOUNT_PORTFOLIO_AMBIGUOUS", "ACCOUNT_SYNC_RUN_NOT_FOUND",
}


class Approval(BaseModel):
    """Operator-owned capability. The MCP caller supplies only the request ID."""
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["account_sync"]
    request_id: str = Field(pattern=SYNC_REQUEST_PATTERN)
    portfolio_id: int = Field(gt=0)
    broker: SyncBroker
    account_ref: str = Field(pattern=ACCOUNT_REF_PATTERN)
    approved_at: AwareDatetime
    expires_at: AwareDatetime


def authorize(portfolio_id, broker, account_ref, request_id):
    try:
        approval = Approval.model_validate_json(_private(os.environ[APPROVAL_ENV]))
    except (KeyError, OSError, ValueError):
        raise ValueError("ACCOUNT_SYNC_APPROVAL_REQUIRED") from None
    if (approval.portfolio_id, approval.broker, approval.account_ref, approval.request_id) != (
        portfolio_id, broker, account_ref, request_id
    ):
        raise ValueError("ACCOUNT_SYNC_APPROVAL_MISMATCH")
    now = datetime.now(timezone.utc)
    if not approval.approved_at <= now < approval.expires_at <= approval.approved_at + MAX_APPROVAL_AGE:
        raise ValueError("ACCOUNT_SYNC_APPROVAL_EXPIRED")


def scope(db, executor, *, broker=None, account_ref=None):
    from backend.api.broker_sync import BROKER_PLATFORM_MAP

    if broker == "ibkr":
        from core.config import settings

        if not settings.ibkr_account or settings.snowball_account:
            raise ValueError("ACCOUNT_SYNC_SCOPE_MISMATCH")
        broker = "snowball"
    targets = [broker] if broker else executor.enabled
    matches = []
    for name in targets:
        if name not in executor.enabled:
            continue
        account = executor.account_resolver(db, name)
        if not account or account in {"pending", "unknown", "__unconfigured__"}:
            continue
        platforms = [row[0] for row in db.query(Position.platform).filter_by(
            portfolio_id=executor.portfolio_id, broker=name, broker_account_id=account, sync_source="api"
        ).distinct()]
        canonical = stored_account_ref(executor.portfolio_id, SimpleNamespace(
            broker=name, broker_account_id=account, platform=BROKER_PLATFORM_MAP[name]))
        refs = {canonical} | {stored_account_ref(executor.portfolio_id, SimpleNamespace(
            broker=name, broker_account_id=account, platform=platform)) for platform in platforms}
        if account_ref is None or account_ref in refs:
            matches.append((name, account, canonical))
    if len(matches) != 1:
        raise ValueError("ACCOUNT_SYNC_SCOPE_MISMATCH")
    return matches[0]


def _utc(value):
    if value and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat() if value else None


def receipt(run, account_ref, *, state=None):
    from app.fill_sync import lease_expired

    expired = lease_expired({"status": run.status, "context_json": run.context_json})
    return dict(run_id=run.id, broker=run.broker, account_ref=account_ref,
        state=state or ("failed" if expired else run.status), accepted_at=None if state == "busy" else _utc(run.started_at),
        finished_at=_utc(run.finished_at), reason_code=("SYNC_LEASE_EXPIRED" if expired else safe_sync_reason(run)))


def _data(run, *, published=False):
    if run is None:
        return None
    value = context(run)
    qualified = _public_quality(run)
    data = {key: qualified.get(key) for key in (
        "source", "quality", "issues", "account_response_at", "account_update_time",
        "positions_as_of", "cash_as_of", "price_as_of", "price_time_basis", "asset_price_times",
        "time_evidence", "fx", "fetched_at", "history_coverage", "history_reason_code", "retry_after_seconds",
    )}
    data["history_query"] = value.get("history_query")
    data["unvalued_assets"] = [{key: item.get(key) for key in ("asset", "valuation", "reason_code")}
        for item in value.get("unvalued_assets", []) if item.get("asset") == "BTC"]
    data["balances"] = [{key: item[key] for key in ("asset", "free", "locked", "quantity")}
        for item in value.get("balance_inventory", []) if item.get("asset") in {"BTC", "USDT"}] if published else []
    return data


def _execution(db, runs, selected, external_id):
    """Verify original B2 identity and matched import evidence, never infer from a cursor."""
    if selected.broker != "binance" or not external_id.startswith("BTCUSDT:"):
        return {"status": "UNKNOWN"}
    event = db.query(HistoryEvent).filter_by(portfolio_id=selected.portfolio_id,
        broker=selected.broker, account_id=selected.account_id, kind="EXECUTION", external_id=external_id).one_or_none()
    if event is None:
        return {"status": "UNKNOWN"}
    original = db.query(HistoryImport).filter_by(id=event.import_id, portfolio_id=selected.portfolio_id,
        broker=selected.broker, account_id=selected.account_id, source="binance_spot").one_or_none()
    if original is None or ["EXECUTION", external_id] not in json.loads(original.evidence_json).get("event_identities", []):
        return {"status": "UNKNOWN"}
    # A zero-increment Run can coexist with an earlier, proven B2 import.
    run = runs.filter_by(status="success").filter(
        text("json_extract(context_json, '$.history_import_id') = :account_history_import")
    ).params(account_history_import=original.id).order_by(PositionSnapshotRun.id).first()
    return dict(status="IMPORTED_BY_THIS_RUN" if run and run.id == selected.id else "IMPORTED_IN_ACCOUNT",
        import_run_id=run.id if run else None, executed_at=event.executed_at)


def status(db, executor, query):
    # Establish one SQLite read snapshot for the Run, Last-good and B2 evidence.
    if not db.connection().connection.driver_connection.in_transaction:
        db.execute(text("BEGIN"))
    pid = executor.portfolio_id
    chosen = None
    broker = query.broker
    if query.request_id:
        chosen = account_request_run(db, pid, query.request_id)
    elif query.run_id:
        chosen = db.query(PositionSnapshotRun).filter_by(
            id=query.run_id, portfolio_id=pid, sync_source="api").one_or_none()
    if query.request_id or query.run_id:
        if chosen is None:
            raise ValueError("ACCOUNT_SYNC_RUN_NOT_FOUND")
        broker = chosen.broker
    broker, account, ref = scope(db, executor, broker=broker, account_ref=query.account_ref)
    if chosen is not None and chosen.account_id != account:
        raise ValueError("ACCOUNT_SYNC_RUN_NOT_FOUND")
    runs = db.query(PositionSnapshotRun).filter_by(
        portfolio_id=pid, broker=broker, account_id=account, sync_source="api")
    recent = runs.order_by(PositionSnapshotRun.id.desc())
    attempt, last_good = recent.first(), recent.filter_by(status="success").first()
    selected = chosen or attempt
    item = dict(broker=broker, account_ref=ref,
        run=receipt(selected, ref) if selected else None,
        latest_attempt=receipt(attempt, ref) if attempt else None,
        last_good=receipt(last_good, ref) if last_good else None,
        run_data=_data(selected, published=bool(selected and selected.status == "success")),
        last_good_data=_data(last_good, published=True))
    if query.execution_id:
        item["execution_coverage"] = (_execution(db, runs, selected, query.execution_id)
                                      if selected else {"status": "UNKNOWN"})
    partial = (not selected or item["run"]["state"] != "success"
               or item["run_data"]["quality"] != "current"
               or (query.execution_id and item["execution_coverage"]["status"] == "UNKNOWN"))
    return dict(schema_version="wealthpilot.trade-sync.v1", synthetic=False,
        queried_at=datetime.now(timezone.utc).isoformat(), status="partial" if partial else "ok",
        scope="Stored account sync runs and imported executions. No live refresh or trading operation.", items=[item])
