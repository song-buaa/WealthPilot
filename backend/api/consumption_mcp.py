"""Token-protected private bridge for the existing WealthPilot MCP server."""

from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
import logging
import os
import re
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import func, inspect, select

from backend.services.consumption.analytics import ConsumptionAnalyticsService
from backend.services.consumption.analytics_design import AverageMetric, DataCoverageStatus, evaluate_spending
from backend.services.consumption.candidate_review import ConsumptionCandidateReviewService
from backend.services.consumption.classification_design import ClassificationStatus, PrimaryCategory
from backend.services.consumption.gmail_sync import SHANGHAI, SyncRuntime
from backend.services.consumption.mcp_contracts import DetailQuery, RUN_ID, SpendingQuery, SyncRequest
from backend.services.consumption.models import Account, EconomicEvent, ImportBatch
from backend.services.consumption.presentation import account_display_label

router = APIRouter()


def _runtime(authorization: str | None = Header(default=None)):
    from pocs.chatgpt_skills.prepare import private_token

    try:
        token = private_token(os.environ["WEALTHPILOT_CONSUMPTION_MCP_TOKEN_FILE"])
    except (ValueError, OSError, KeyError):
        raise HTTPException(503, "CONSUMPTION_MCP_NOT_CONFIGURED") from None
    if not authorization or not secrets.compare_digest(authorization, "Bearer " + token):
        raise HTTPException(403, "CONSUMPTION_MCP_FORBIDDEN")
    try:
        return SyncRuntime.configured()
    except (ValueError, OSError, KeyError):
        raise HTTPException(503, "CONSUMPTION_MCP_NOT_CONFIGURED") from None


Runtime = Annotated[SyncRuntime, Depends(_runtime)]


def _response(value):
    return JSONResponse(jsonable_encoder(value, custom_encoder={Decimal: lambda amount: format(amount, "f")}))


@router.post("/sync")
def start_sync(request: SyncRequest, runtime: Runtime):
    if request.request_id.startswith("daily-"):
        raise HTTPException(422, "RESERVED_REQUEST_ID")
    return runtime.start(request.request_id, trigger="mcp")


@router.get("/runs/{run_id}")
def run_status(run_id: Annotated[str, Path(pattern=RUN_ID)], runtime: Runtime):
    return runtime.public_status(run_id) or {"state": "UNKNOWN", "run_id": run_id}


def _month_end(value):
    return date(value.year + (value.month == 12), value.month % 12 + 1, 1) - timedelta(days=1)


def _anchor(service, account_ids):
    return service.adapter.latest_consumption_date(
        service.adapter.expected_account_ids(account_ids), include_unassigned=account_ids is None,
    )


@router.post("/statistics")
def statistics(query: SpendingQuery, runtime: Runtime):
    accounts = tuple(query.account_ids) or None
    with runtime.session() as db:
        service = ConsumptionAnalyticsService(db)
        latest = _anchor(service, accounts)
        end = query.end_date or (_month_end(date.fromisoformat(query.end_month + "-01")) if query.end_month else latest)
        if end is None:
            return {"state": "NO_CONSUMPTION_DATA"}
        months = query.months
        if query.start_month or query.start_date:
            start = query.start_date or date.fromisoformat(query.start_month + "-01")
            months = 12 * (end.year - start.year) + end.month - start.month + 1
            if not 1 <= months <= 24:
                raise HTTPException(422, "MONTH_RANGE_MUST_BE_1_TO_24")
        if query.start_date:
            adapter = service.adapter
            ids = adapter.expected_account_ids(accounts)
            rows = adapter.active_events(ids, query.start_date, end, include_unassigned=accounts is None)
            summary = evaluate_spending(
                (event for event, _ in rows), (i for _, i in rows), adapter.coverage(ids, query.start_date, end),
                as_of_date=end, expected_account_ids=ids, month_count=months,
            )
            if query.start_date.day != 1:
                partial = replace(summary.months[0], is_partial_month=True, comparison_available=False,
                                  comparison_reason="PARTIAL_START", data_coverage_status=DataCoverageStatus.PARTIAL)
                points = (partial, *summary.months[1:])

                def complete_average(window):
                    amounts = [p.total_spending_cny for p in window
                               if p.data_coverage_status == DataCoverageStatus.COMPLETE and p.amount_complete]
                    return AverageMetric(sum(amounts, Decimal(0)) / len(amounts) if amounts else None, len(amounts))

                complete = complete_average(points)
                summary = replace(summary, months=points,
                                  complete_month_average_cny=complete.amount_cny,
                                  complete_month_count=complete.months_used,
                                  three_month_average=complete_average(points[-3:]),
                                  twelve_month_average=complete_average(points[-12:]))
        else:
            summary = service.summary(as_of=end, months=months, account_ids=accounts)
        points = summary.months
        total = sum((p.total_spending_cny for p in points), Decimal(0))
        point = points[-1]
        previous_end = point.month - timedelta(days=1)
        previous = points[-2] if len(points) > 1 else service.summary(
            as_of=previous_end, months=1, account_ids=accounts,
        ).months[0]
        comparable = (
            point.comparison_available and previous.comparison_available and previous.total_spending_cny > 0
        )
        return _response({
            **asdict(summary),
            "period_total_cny": total, "period_calendar_month_average_cny": total / len(points),
            "period_start_date": query.start_date or points[0].month, "period_end_date": end,
            "latest_data_date": latest,
            "latest_month_mom": {
                "previous_month": previous.month, "previous_total_cny": previous.total_spending_cny,
                "change_ratio": (point.total_spending_cny - previous.total_spending_cny) / previous.total_spending_cny
                if comparable else None,
                "reason": None if comparable else point.comparison_reason or previous.comparison_reason or "NO_COMPARABLE_PREVIOUS_MONTH",
            },
            "primary_totals_cny": {
                "DAILY": sum((p.daily_cny for p in points), Decimal(0)),
                "HOUSING": sum((p.housing_cny for p in points), Decimal(0)),
                "TRAVEL": sum((p.travel_cny for p in points), Decimal(0)),
                "UNCLASSIFIED": sum((p.unclassified_eligible_cny for p in points), Decimal(0)),
            },
        })


def _safe_text(value):
    if not value:
        return value
    value = re.sub(r"(?<!\d)(?:\d[\s‐‑–—-]?){6,}\d(?!\d)", "[redacted]", value)
    return re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[redacted]", value)[:240]


@router.post("/details")
def details(query: DetailQuery, runtime: Runtime):
    with runtime.session() as db:
        service = ConsumptionAnalyticsService(db)
        accounts = tuple(query.account_ids) or None
        end = query.end_date or _anchor(service, accounts)
        if end is None:
            return {"items": [], "total": 0, "limit": query.limit, "offset": query.offset, "state": "NO_CONSUMPTION_DATA"}
        ordinal = end.year * 12 + end.month - 12
        start = query.start_date or date(ordinal // 12, ordinal % 12 + 1, 1)
        if start > end or (end - start).days > 731:
            raise HTTPException(422, "DETAIL_RANGE_OUT_OF_BOUNDS")
        paging = dict(limit=query.limit, offset=query.offset, min_amount_cny=query.min_amount_cny,
                      max_amount_cny=query.max_amount_cny)
        if query.view == "candidates":
            page = ConsumptionCandidateReviewService(db).list_candidates(
                start=start, end=end, account_ids=accounts or (), **paging,
            )
        else:
            page = service.adapter.detail_in_period(
                start, end + timedelta(days=1), service.adapter.expected_account_ids(accounts),
                classification_status=ClassificationStatus(query.classification_status) if query.classification_status else None,
                primary_category=PrimaryCategory(query.primary_category) if query.primary_category else None,
                secondary_category=query.secondary_category, include_unassigned=accounts is None, **paging,
            )
        result = asdict(page)
        if query.view == "candidates" and result["items"]:
            review_ids = set(db.scalars(select(EconomicEvent.id).where(
                EconomicEvent.id.in_([item["event_id"] for item in result["items"]]),
                EconomicEvent.resolution_reason == "RECURRING_RENT_LINK_REVIEW",
            )))
            for item in result["items"]:
                if item["event_id"] in review_ids:
                    item["review_reason"] = "RECURRING_RENT_LINK_REVIEW"
        for item in result["items"]:
            for name in {"raw_description", "account_display_name", "user_note"} & item.keys():
                item[name] = _safe_text(item[name])
        return _response(result | {"start_date": start, "end_date": end, "view": query.view})


@router.get("/quality")
def quality(runtime: Runtime):
    last = runtime.public_status()
    from backend.services.consumption.gmail_collector import CCB, CMB, WECHAT, archive_artifacts, statement_facts
    from backend.services.consumption.gmail_ingest import CCB_QUALITY_DECISIONS, CCB_REVIEWS
    from backend.services.consumption.wechat_ingest import WECHAT_RECEIPTS
    from backend.services.consumption.recurring_rent import RENT_AUDIT

    pending = {
        CMB: archive_artifacts(runtime.archive / CMB.value / "review", CMB),
        CCB: [path for folder in (("review",) if runtime.ccb_enabled else ("review", "originals"))
              for path in archive_artifacts(runtime.archive / CCB.value / folder, CCB)],
        WECHAT: archive_artifacts(runtime.archive / WECHAT.value / "review", WECHAT),
    }
    with runtime.session() as db:
        inspector = inspect(db.connection())
        rent_receipts = [json.loads(payload) for payload in db.scalars(select(RENT_AUDIT.c.payload).where(
            RENT_AUDIT.c.kind == "MONTH",
        ).order_by(RENT_AUDIT.c.audit_key.desc()).limit(12))] if inspector.has_table(RENT_AUDIT.name) else []
        wallet_receipts = list(db.execute(select(
            WECHAT_RECEIPTS.c.period_start, WECHAT_RECEIPTS.c.period_end,
            WECHAT_RECEIPTS.c.accepted_at, WECHAT_RECEIPTS.c.reason,
        ).order_by(WECHAT_RECEIPTS.c.period_end.desc(), WECHAT_RECEIPTS.c.accepted_at.desc()))) if inspector.has_table(WECHAT_RECEIPTS.name) else []
        decisions = list(db.execute(select(
            CCB_QUALITY_DECISIONS.c.source_hash, CCB_QUALITY_DECISIONS.c.statement_date,
            CCB_QUALITY_DECISIONS.c.status, CCB_QUALITY_DECISIONS.c.reason,
        ).order_by(CCB_QUALITY_DECISIONS.c.statement_date.desc()))) if inspector.has_table(CCB_QUALITY_DECISIONS.name) else []
        resolved = {digest for digest, *_ in decisions}
        pending[CCB] = [path for path in pending[CCB] if path.stem not in resolved]
        stored = dict()
        if inspector.has_table(CCB_REVIEWS.name):
            stored = {digest: {"bank": CCB.value, "statement_date": day, "reason": reason}
                      for digest, day, reason in db.execute(select(
                          CCB_REVIEWS.c.source_hash, CCB_REVIEWS.c.statement_date, CCB_REVIEWS.c.reason,
                      ).order_by(CCB_REVIEWS.c.statement_date.desc())) if digest not in resolved}
    held = []
    if any(pending.values()):
        logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)
    for bank, paths in pending.items():
        for path in sorted(paths)[:5]:
            if bank == CCB and path.stem in stored:
                continue
            cycle = None
            if not path.is_symlink() and path.is_file():
                try:
                    _, _, cycle = statement_facts(bank, path.read_bytes())
                except Exception:
                    pass
            held.append({"bank": bank.value, "statement_date": cycle,
                         "reason": "CCB_VALIDATION_PENDING" if bank == CCB and not runtime.ccb_enabled else "SOURCE_OR_CYCLE_REVIEW"})
    held.extend(list(stored.values())[:20])
    wallet_reviews = [{"bank": WECHAT.value, "statement_date": end, "reason": reason}
                      for _, end, accepted_at, reason in wallet_receipts if not accepted_at]
    held.extend(wallet_reviews[:20])
    wallet_coverage = [r for r in wallet_receipts if r.accepted_at]
    with runtime.session() as db:
        coverage = db.query(
            ImportBatch.institution, ImportBatch.statement_type, func.min(ImportBatch.observed_transaction_start),
            func.max(ImportBatch.observed_transaction_end), func.max(ImportBatch.statement_period_end),
            func.max(ImportBatch.imported_at),
        ).filter_by(status="COMPLETED").group_by(ImportBatch.institution, ImportBatch.statement_type).all()
        refunds = db.query(
            EconomicEvent.currency, func.count(), func.sum(EconomicEvent.amount), func.sum(EconomicEvent.base_amount),
        ).filter_by(event_type="REFUND", is_active=True, original_event_id=None).group_by(EconomicEvent.currency).all()
        baseline_time = max((r[5] for r in coverage), default=None)
        if baseline_time is not None and baseline_time.tzinfo is None:
            baseline_time = baseline_time.replace(tzinfo=timezone.utc)
        return _response({
            "last_run": last, "authorization_state": (last or {}).get("authorization", "UNVERIFIED"),
            "reauthorize_command": "python -m backend.scripts.collect_gmail_statements --state-dir <private-state> authorize --client-json <desktop-client-json>",
            "data_updated_at": (last or {}).get("data_updated_at") or baseline_time,
            "latest_discovered_statement_dates": (last or {}).get("bank_latest_statement_date", {}),
            "credit_card_coverage": _credit_card_coverage(last or {}, coverage, pending, runtime.ccb_enabled),
            "coverage": [{"bank": b, "account_type": t, "observed_start": start, "observed_end": end,
                          "latest_explicit_statement_end": cycle} for b, t, start, end, cycle, _ in coverage],
            "accounts": [{"account_id": a.id, "label": account_display_label(None, a.institution, a.account_type, include_mask=False)}
                         for a in db.query(Account).filter_by(status="ACTIVE").all()],
            "unmatched_refunds": [{"currency": c, "count": n, "original_amount": a, "known_cny": base}
                                  for c, n, a, base in refunds],
            "held_files": {CMB.value: len(pending[CMB]),
                           CCB.value: len(set(stored) | {path.stem for path in pending[CCB]}),
                           WECHAT.value: len(pending[WECHAT]) + len(wallet_reviews)},
            "held_statements_preview": held,
            "ccb_quality_warnings": [{"statement_date": day, "status": status, "reason": reason}
                                     for _, day, status, reason in decisions if status == "PASS_WITH_WARNING"][:20],
            "ccb_auto_import": "QUALITY_GATED" if runtime.ccb_enabled else "REVIEW_ONLY",
            "fixed_rent": {"recent_months": [
                {key: row[key] for key in ("month", "outcome", "scheduled_at", "executed_at")}
                for row in rent_receipts
            ]},
            "wechat_coverage": {
                "coverage_start": min((row.period_start for row in wallet_coverage), default=None),
                "coverage_end": max((row.period_end for row in wallet_coverage), default=None),
                "latest_export_range": [wallet_coverage[0].period_start, wallet_coverage[0].period_end] if wallet_coverage else None,
                "last_successful_import_at": max((row.accepted_at for row in wallet_coverage), default=None),
                "latest_gmail_check": ((last or {}).get("wechat_last_checked_at")
                                       or (last or {}).get("banks", {}).get(WECHAT.value, {}).get("checked_at")),
            },
        })


def _credit_card_coverage(run, coverage, pending, ccb_enabled):
    """Report the expected cycle using the last scheduled check, in Beijing time."""
    started = run.get("started_at")
    checked_at = datetime.fromisoformat(started).astimezone(SHANGHAI) if started else None
    sources = {}
    bank_data = {row[0]: row for row in coverage if row[1] == "CREDIT_CARD"}
    for bank, day, first in (("CMB", 12, None), ("CCB", 5, date(2027, 1, 5))):
        kind = bank + "_CREDIT"
        row = bank_data.get(bank)
        observed, imported = (row[3], row[4]) if row else (None, None)
        discovered = run.get("bank_latest_statement_date", {}).get(kind)
        expected = None
        reason = "NO_RUN_EVIDENCE"
        if checked_at:
            current_cycle = checked_at.date().replace(day=day)
            # A morning check on the day after issue can precede delivery.
            if checked_at.date() < current_cycle:
                current_cycle = (current_cycle.replace(day=1) - timedelta(days=1)).replace(day=day)
            expected = max(current_cycle, first) if first else current_cycle
            threshold = datetime.combine(expected + timedelta(days=2), time(9), SHANGHAI)
            if checked_at < threshold:
                reason = "AWAITING_EXPECTED_STATEMENT"
            elif imported and imported >= expected:
                reason = "CYCLE_IMPORTED"
            elif bank == "CCB" and not ccb_enabled:
                reason = "REVIEW_ONLY"
            elif discovered and discovered >= expected.isoformat():
                reason = "DISCOVERED_NOT_IMPORTED"
            elif observed and observed >= expected:
                reason = "OBSERVED_WITHOUT_VERIFIED_CYCLE"
            else:
                reason = "STATEMENT_NOT_DISCOVERED"
        latest = run.get("banks", {}).get(kind, {})
        sources[kind] = {
            "expected_statement_date": expected,
            "expected_arrival_check_at": threshold if expected else None,
            "status": reason,
            "latest_imported_statement_date": imported,
            "latest_observed_transaction_date": observed,
            "last_successful_gmail_query_at": run.get("source_last_query_at", {}).get(kind),
            "query_matches": latest.get("query_matches"), "already_discovered": latest.get("already_discovered"),
            "parsed": latest.get("parsed"), "parse_failed": latest.get("parse_failed"),
            "pending_files": len(pending.get(kind, ())),
        }
    return sources
