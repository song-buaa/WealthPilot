"""Read-only investment evidence for the V2 report workflow.

The caller owns draft confirmation and persistence. A legacy automatic report is
only candidate evidence; it is never a confirmed V2 document.
"""
from contextlib import closing
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

from backend.services.weekly_investment.report_workflow import digest, period
from .daily_state import BJT, BROKERS
from .period_performance import query_performance
from .period_performance_contracts import PerformanceRequest, PeriodInputsV1
from .period_inputs import _account_aliases, read_period_inputs
from .period_estimates import supplement
from .broker_reference import load_broker_reference
from .weekly_returns import DAY, boundary

SCHEMA = "wealthpilot.investment-report-input.v2"


def windows(cutoff, *, html=False):
    """Use the last included Beijing day to select calendar month and year."""
    target = period("investment", cutoff)
    last = cutoff - DAY
    starts = {
        "report": date.fromisoformat(target["start"]),
        "month_to_date": last.replace(day=1),
        "year_to_date": last.replace(month=1, day=1),
        **({"last_30_days": cutoff - 30 * DAY,
            "last_365_days": cutoff - 365 * DAY} if target["frequency"] == "weekly" else {}),
    }
    if html and target["frequency"] != "daily":
        raise ValueError("REPORT_HTML_TEMPLATE_INVALID")
    if html:
        starts.update(week_to_date=last - timedelta(days=last.weekday()),
                      quarter_to_date=last.replace(month=1 + 3 * ((last.month - 1) // 3), day=1),
                      half_year_to_date=last.replace(month=1 if last.month <= 6 else 7, day=1))
    return target, starts


def _performance(session, pid, folder, start, cutoff, at, *, detailed):
    request = PerformanceRequest(period={"dates": {
        "start_date": start, "end_date_inclusive": cutoff - DAY}},
        dimension="all" if detailed else "portfolio", limit=100,
        include_broker_reference=True)
    result = query_performance(session, pid, request, at=at)
    payload = result.model_dump(mode="json")
    while result.next_cursor:
        request = request.model_copy(update={"cursor": result.next_cursor})
        result = query_performance(session, pid, request, at=at)
        if result.evidence_digest != payload["evidence_digest"]:
            raise ValueError("INVESTMENT_REPORT_EVIDENCE_CHANGED")
        payload["instruments"].extend(result.model_dump(mode="json")["instruments"])
    payload["next_cursor"] = None
    references_path = Path(folder) / "references.json"
    references = load_broker_reference(references_path, pid, request, result)
    decorated = supplement(references_path, pid, request, result, references,
                           aliases=_account_aliases(session, pid)).model_dump(mode="json")
    for key in ("conditional_estimates", "broker_reference"):
        payload[key] = decorated.get(key, [])
    from .decision_reference import project
    payload["decision_reference"] = project(session, pid, folder, result)
    return payload


def _weekly_candidate(folder, pid, start):
    from backend.services.weekly_investment.archive import WeeklyError
    from backend.services.weekly_investment.performance_archive import open_configured_archive, _slot
    from backend.services.weekly_investment.service import WeeklyInvestment

    try:
        with closing(open_configured_archive(folder, pid)) as archive:
            row = WeeklyInvestment(archive).read_period_record(_slot(start, "performance"), full=True)
    except WeeklyError:
        return {"status": "UNAVAILABLE"}
    if row["status"] != "OK" or row.get("period_match") != "MATCH":
        return {"status": row["status"]}
    return {"status": "CANDIDATE_ONLY", "metadata": row["metadata"], "markdown": row["markdown"]}


def _display_names(session, pid, cutoff, primary):
    """Names only from a prior owner-scoped snapshot with exact canonical listing."""
    from services.broker_sync.models import PositionSnapshot as Holding, PositionSnapshotRun as Run
    from .period_inputs import _canonical_symbol

    pairs = {(row.get("source"), row.get("instrument_ref"))
             for row in [*((primary.get("decision_reference") or {}).get("gross_price_contributions") or []),
                         *((primary.get("trade_activity") or {}).get("executions") or [])]
             if row.get("source") in BROKERS.values() and _canonical_symbol(row.get("instrument_ref"))}
    if not pairs:
        return {}
    stop = boundary(cutoff).astimezone(timezone.utc).replace(tzinfo=None)
    records = (session.query(Holding.symbol, Holding.name, Holding.broker, Run.finished_at, Run.id)
               .join(Run, Holding.run_id == Run.id)
               .filter(Run.portfolio_id == pid, Run.status == "success",
                       Run.finished_at < stop, Run.finished_at >= stop - timedelta(days=45),
                       Holding.symbol.in_({symbol for _, symbol in pairs}),
                       Holding.account_id == Run.account_id, Holding.broker == Run.broker)
               .order_by(Run.finished_at.desc(), Run.id.desc()))
    latest = {}
    for symbol, name, broker, stamp, run_id in records:
        key = (BROKERS.get(broker), symbol)
        if key not in pairs or not name or name.strip() in {symbol, symbol.split(":")[0]}:
            continue
        candidate = latest.setdefault(key, (stamp, set(), set()))
        if stamp == candidate[0]:
            candidate[1].add(name.strip())
            candidate[2].add(run_id)
    result = {}
    for (source, symbol), (_, names, runs) in sorted(latest.items()):
        if len(names) == 1:
            result.setdefault(source, {})[symbol] = {"name": next(iter(names)), "runs": sorted(runs)}
    return result


def read_inputs(session, pid, folder, cutoff, *, at=None, html=False):
    """One caller-bound read transaction; no sync, rendering or archive mutation."""
    at = at or datetime.now(timezone.utc)
    target, starts = windows(cutoff, html=html)
    if at.utcoffset() is None or at < boundary(cutoff):
        raise ValueError("INVESTMENT_REPORT_CUTOFF_NOT_CLOSED")
    connection = session.connection()
    if (connection.dialect.name != "sqlite" or not connection.exec_driver_sql("PRAGMA query_only").scalar()
            or not connection.connection.driver_connection.in_transaction):
        raise ValueError("INVESTMENT_REPORT_READ_SNAPSHOT_REQUIRED")
    results = {}
    for label, start in starts.items():
        try:
            results[label] = _performance(session, pid, folder, start, cutoff, at, detailed=label == "report")
        except ValueError as exc:
            if label == "report" or str(exc) != "PERIOD_INPUTS_LIMIT":
                raise
            # Do not truncate a cumulative window or block a valid daily/weekly report.
            results[label] = {"status": "UNKNOWN", "reason": "PERIOD_INPUTS_LIMIT",
                              "requested_period": {"start": start.isoformat(), "end": cutoff.isoformat()},
                              "effective_period": None, "opening_boundary": None, "closing_boundary": None,
                              "evidence_digest": None, "evidence_refs": [],
                              "conditional_estimates": [], "broker_reference": []}
    primary = results["report"]
    events = []
    valuation_observations = []
    if primary["effective_period"]:
        actual = primary["effective_period"]
        raw_document = read_period_inputs(session, pid, date.fromisoformat(actual["start"]), date.fromisoformat(actual["end"]))
        raw = PeriodInputsV1.model_validate(raw_document)
        from .report_trades import project
        primary["trade_activity"] = project(session, pid, raw, raw_document,
            date.fromisoformat(actual["start"]), date.fromisoformat(actual["end"]), _account_aliases(session, pid), folder=folder)
        if raw.portfolio_id != pid:
            raise ValueError("PORTFOLIO_MISMATCH")
        events = [event.model_dump(mode="json") for event in raw.events]
        for state in (raw.opening_boundary, raw.closing_boundary):
            if state is None:
                continue
            for source in state.payload.sources:
                for account in source.accounts:
                    for component in account.components:
                        valuation_observations.append({
                            "business_date": state.payload.business_date.isoformat(), "source": source.source,
                            "account_ref": account.account_ref, **component.model_dump(mode="json", include={
                                "component_ref", "instrument_ref", "kind", "effective_at", "observed_at",
                                "price_at", "price_basis", "fx_quote_to_cny", "source_ref", "quality"})})
    candidate = (_weekly_candidate(folder, pid, starts["report"])
                 if target["frequency"] == "weekly" else None)
    evidence = [{"kind": "investment_performance", "window": label,
                 "period": result["effective_period"], "digest": result["evidence_digest"],
                 "opening_boundary": result["opening_boundary"], "closing_boundary": result["closing_boundary"],
                 "evidence_refs": result["evidence_refs"],
                 "conditional_evidence": [row["evidence_sha256"] for row in result["conditional_estimates"]],
                 "broker_evidence": [row["source_sha256"] for row in result["broker_reference"]],
                 "decision_reference_digest": (result.get("decision_reference") or {}).get("evidence_digest")}
                for label, result in results.items()]
    if "trade_activity" in primary:
        evidence.append({"kind": "investment_trade_activity", "period": primary["effective_period"],
                         "digest": digest(primary["trade_activity"])})
    if html:
        primary["html_names"] = _display_names(session, pid, cutoff, primary)
        evidence.append({"kind": "investment_html_display_names", "digest": digest(primary["html_names"])})
    if candidate and candidate["status"] == "CANDIDATE_ONLY":
        metadata = candidate["metadata"]
        evidence.append({"kind": "legacy_automated_weekly_candidate", "record_id": metadata["record_id"],
                         "version": metadata["version"], "sha256": metadata["sha256"]})
    document = {"schema": SCHEMA, "period": target, "cutoff": boundary(cutoff).isoformat(),
                "metrics": results, "events": events, "valuation_observations": valuation_observations,
                "weekly_candidate": candidate, "evidence": evidence}
    return {**document, "input_digest": digest(document), "observed_at": at.isoformat()}


def read_report_inputs(database, portfolio_id, cutoff, *, database_contract, at=None, html=False):
    """Adapter for the existing authenticated Reader; the caller supplies the binding."""
    from app.models import Portfolio
    from app.shared_sqlite import load_contract
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot, ReadError
    from sqlalchemy.orm import Session

    if not database_contract or load_contract(database_contract)["portfolio_id"] != portfolio_id:
        raise ReadError("PORTFOLIO_NOT_FOUND")
    with readonly_snapshot(database, database_contract) as connection:
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            if session.get(Portfolio, portfolio_id) is None:
                raise ReadError("PORTFOLIO_NOT_FOUND")
            return read_inputs(session, portfolio_id, Path(database_contract).parent, cutoff, at=at, html=html)
