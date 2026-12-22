"""Scope and safe projections for the original account sync writer and Run."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

from sqlalchemy import text

from app.models import Position
from app.sync_status import _public_quality, safe_sync_reason
from backend.services.action.ownership import stored_account_ref
from backend.services.portfolio_history.models import HistoryEvent, HistoryImport
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import account_request_run, context


ERRORS = {
    "ACCOUNT_SYNC_NOT_CONFIGURED", "ACCOUNT_SYNC_SCOPE_MISMATCH", "ACCOUNT_SYNC_REQUEST_CONFLICT",
    "ACCOUNT_PORTFOLIO_AMBIGUOUS", "ACCOUNT_SYNC_RUN_NOT_FOUND",
}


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
    if "flex_history_query" in value:
        data["flex_history_query"] = value["flex_history_query"]
    if "trade_confirmation_query" in value:
        data["trade_confirmation_query"] = value["trade_confirmation_query"]
    data["unvalued_assets"] = [{key: item.get(key) for key in ("asset", "valuation", "reason_code")}
        for item in value.get("unvalued_assets", []) if item.get("asset") == "BTC"]
    data["balances"] = [{key: item[key] for key in ("asset", "free", "locked", "quantity")}
        for item in value.get("balance_inventory", []) if item.get("asset") in {"BTC", "USDT"}] if published else []
    return data


def _execution(db, runs, selected, external_id):
    """Verify original B2 identity and matched import evidence, never infer from a cursor."""
    if selected.broker == "binance" and external_id.startswith("BTCUSDT:"):
        broker, sources = "binance", {"binance_spot"}
    elif selected.broker == "snowball" and context(selected).get("source") == "ibkr_account_download":
        broker, sources = "ibkr", {"ibkr_recent", "ibkr_flex", "ibkr_trade_confirmation"}
    else:
        return {"status": "UNKNOWN"}
    event = db.query(HistoryEvent).filter_by(portfolio_id=selected.portfolio_id,
        broker=broker, account_id=selected.account_id, kind="EXECUTION", external_id=external_id).one_or_none()
    if event is None or (broker == "ibkr" and json.loads(event.payload_json).get("sec_type") == "CASH"):
        return {"status": "UNKNOWN"}
    original = db.query(HistoryImport).filter_by(id=event.import_id, portfolio_id=selected.portfolio_id,
        broker=broker, account_id=selected.account_id).filter(HistoryImport.source.in_(sources)).one_or_none()
    if original is None or ["EXECUTION", external_id] not in json.loads(original.evidence_json).get("event_identities", []):
        return {"status": "UNKNOWN"}
    # A zero-increment Run can coexist with an earlier, proven B2 import.
    run = runs.filter_by(status="success").filter(
        text("(json_extract(context_json, '$.history_import_id') = :account_history_import OR "
             "json_extract(context_json, '$.flex_history_query.import_id') = :account_history_import OR "
             "json_extract(context_json, '$.trade_confirmation_query.import_id') = :account_history_import)")
    ).params(account_history_import=original.id).order_by(PositionSnapshotRun.id).first()
    status = "IMPORTED_BY_THIS_RUN" if run and run.id == selected.id else "IMPORTED_IN_ACCOUNT"
    if broker == "ibkr" and selected.status == "success" and status != "IMPORTED_BY_THIS_RUN":
        meta = context(selected)
        ids = [meta.get("history_import_id"), (meta.get("flex_history_query") or {}).get("import_id"),
               (meta.get("trade_confirmation_query") or {}).get("import_id")]
        evidence = db.query(HistoryImport).filter_by(portfolio_id=selected.portfolio_id,
            broker=broker, account_id=selected.account_id).filter(
                HistoryImport.id.in_(ids), HistoryImport.source.in_(sources))
        if any(["EXECUTION", external_id] in json.loads(row.evidence_json).get("event_identities", [])
               for row in evidence):
            status = "CONFIRMED_BY_THIS_RUN"
    return dict(status=status, import_run_id=run.id if run else None, executed_at=event.executed_at)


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
    if getattr(query, "earn", None) is not None:
        if broker != "binance":
            raise ValueError("ACCOUNT_SYNC_SCOPE_MISMATCH")
        from backend.services.broker_sync.binance.earn import public_observation, read_reference
        window = dict(start_ms=int(query.earn.start.timestamp() * 1000),
                      end_ms=int(query.earn.end.timestamp() * 1000) - 1) if query.earn.start else {}
        if chosen is not None:
            reference = {"run_id": chosen.id, "observation": context(chosen).get("usdt_flexible_observation")}
        else:
            reference = read_reference(db.connection(), pid, account, **window) or {}
        item["usdt_flexible"] = public_observation(reference.get("observation"), **window)
        item["usdt_flexible"]["run_id"] = reference.get("run_id")
        item["usdt_flexible"]["freshness"] = reference.get("freshness", "STORED_OBSERVATION_ONLY")
    if query.execution_id:
        item["execution_coverage"] = (_execution(db, runs, selected, query.execution_id)
                                      if selected else {"status": "UNKNOWN"})
    partial = (not selected or item["run"]["state"] != "success"
               or item["run_data"]["quality"] != "current"
               or (query.execution_id and item["execution_coverage"]["status"] == "UNKNOWN"))
    if getattr(query, "earn", None) is not None and query.earn.refresh_quote:
        from backend.services.broker_sync.binance.earn import refresh_quote
        db.rollback()  # explicit network read occurs outside the read snapshot
        try:
            item["usdt_flexible"]["live_quote"] = refresh_quote(account)
        except ValueError as exc:
            item["usdt_flexible"]["live_quote"] = {"status": "UNKNOWN", "reason": str(exc), "rows": None}
    if getattr(query, "earn", None) is not None:
        earned = item["usdt_flexible"]
        partial = (partial or not earned.get("endpoints")
                   or any(page["status"] not in {"OBSERVED", "OBSERVED_EMPTY"} for page in earned.get("endpoints", {}).values())
                   or ("live_quote" in earned and earned["live_quote"]["status"] != "OBSERVED"))
    return dict(schema_version="wealthpilot.trade-sync.v1", synthetic=False,
        queried_at=datetime.now(timezone.utc).isoformat(), status="partial" if partial else "ok",
        scope=("Stored account sync runs and imported executions; explicitly requested read-only USDT Flexible quote. No sync or trading operation."
               if getattr(query, "earn", None) is not None and query.earn.refresh_quote else
               "Stored account sync runs and imported executions. No live refresh or trading operation."), items=[item])
