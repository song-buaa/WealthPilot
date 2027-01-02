"""Allowlisted details from existing services; one enforced read-only snapshot."""
from datetime import date, datetime, timezone
import logging

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session
from pocs.poc02_wealth_mcp.reader import readonly_snapshot, service_sessions, ReadError, SourceLogProbe

MANUAL_FIELDS = ("id", "kind", "name", "item_type", "category", "source_type", "sync_mode",
                 "current_value", "currency", "original_value", "fx_rate_to_cny", "fx_rate_date",
                 "included_in_net_worth", "already_investment_accounted", "effective_included_in_net_worth",
                 "value_as_of", "last_verified_at", "updated_at", "freshness",
                 "quality_issues", "review_required", "update_path")
POSITION_FIELDS = ("id", "name", "ticker", "platform", "asset_class", "currency", "quantity",
                   "broker", "broker_security_type", "security_symbol", "security_currency", "holding_channel",
                   "cost_price", "cost_value_cny", "price_basis", "current_price", "market_value_cny", "original_currency", "original_value",
                   "fx_rate_to_cny", "fx_rate_date", "profit_loss_value", "profit_loss_rate", "segment",
                   "vehicle_type", "economic_asset_class", "economic_asset_subclass")


from backend.services.action.ownership import stored_account_ref as account_ref

def read_history(path, portfolio_id, arguments, *, database_contract=None, synthetic=False):
    from pocs.chatgpt_skills.contracts import TradeHistoryQuery
    from backend.services.portfolio_history.query import query
    from app.models import Portfolio
    request=TradeHistoryQuery.model_validate(arguments)
    if request.snapshot_id:
        from app.asset_views import load_view, frozen_input
        view=load_view(path,portfolio_id,request.snapshot_id,database_contract)
        with frozen_input(view) as fixed:
            result=read_history(fixed,portfolio_id,request.model_dump(mode='json',exclude={'snapshot_id'}),synthetic=synthetic)
        result['snapshot_id']=request.snapshot_id
        return result
    with readonly_snapshot(path,database_contract) as connection:
        if database_contract:
            from app.shared_sqlite import load_contract
            if load_contract(database_contract)['portfolio_id']!=portfolio_id:raise ReadError('PORTFOLIO_NOT_FOUND')
        with Session(bind=connection,autoflush=False,join_transaction_mode='rollback_only') as db:
            if db.get(Portfolio,portfolio_id) is None:raise ReadError('PORTFOLIO_NOT_FOUND')
            return query(db,portfolio_id,**request.model_dump(mode='json',exclude={'snapshot_id'}),synthetic=synthetic)


def read_investment_performance(path, portfolio_id, arguments, *, database_contract=None, broker_reference_path=None):
    """Run the 4.7 calculation within the bound Portfolio's existing read snapshot."""
    from app.models import Portfolio
    from backend.services.portfolio_history.period_performance import query_performance
    from backend.services.portfolio_history.period_performance_contracts import PerformanceRequest

    request = PerformanceRequest.model_validate(arguments)
    with readonly_snapshot(path, database_contract) as connection:
        if database_contract:
            from app.shared_sqlite import load_contract
            if load_contract(database_contract)["portfolio_id"] != portfolio_id:
                raise ReadError("PORTFOLIO_NOT_FOUND")
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            if session.get(Portfolio, portfolio_id) is None:
                raise ReadError("PORTFOLIO_NOT_FOUND")
            result = query_performance(session, portfolio_id, request)
            if getattr(request, "include_broker_reference", False) and broker_reference_path:
                from backend.services.portfolio_history.broker_reference import load_broker_reference
                references = load_broker_reference(broker_reference_path, portfolio_id, request, result)
                from backend.services.portfolio_history.period_estimates import supplement
                from backend.services.portfolio_history.period_inputs import _account_aliases
                result = supplement(broker_reference_path, portfolio_id, request, result, references,
                                    aliases=_account_aliases(session, portfolio_id))
                if request.dimension in ("all", "portfolio") and not (request.account_ref or request.instrument_ref):
                    from backend.services.portfolio_history.decision_reference import project
                    from pathlib import Path
                    result = result.model_copy(update={"decision_reference": project(
                        session, portfolio_id, Path(broker_reference_path).parent, result)})
            return result.model_dump(mode="json")



def read_wealth_report_input(path, portfolio_id, arguments, *, database_contract):
    from pathlib import Path
    from backend.services.daily_wealth.report_input import read_report_input

    if set(arguments) != {"cutoff"} or not isinstance(arguments["cutoff"], str) or not database_contract:
        raise ReadError("INVALID_PERIOD")
    cutoff = date.fromisoformat(arguments["cutoff"])
    if cutoff.isoformat() != arguments["cutoff"]:
        raise ReadError("INVALID_PERIOD")
    contract = Path(database_contract)
    return read_report_input(contract.parent, portfolio_id, cutoff, html=True,
                             database=Path(path), contract=contract)


def read_investment_report_input(path, portfolio_id, arguments, *, database_contract):
    from backend.services.portfolio_history.report_input import read_report_inputs

    if (not {"cutoff"} <= set(arguments) <= {"cutoff", "html"}
            or not isinstance(arguments["cutoff"], str)
            or type(arguments.get("html", False)) is not bool):
        raise ReadError("INVALID_PERIOD")
    cutoff = date.fromisoformat(arguments["cutoff"])
    if cutoff.isoformat() != arguments["cutoff"]:
        raise ReadError("INVALID_PERIOD")
    return read_report_inputs(path, portfolio_id, cutoff, database_contract=database_contract, html=arguments.get("html", False))


def read_tradability(path, portfolio_id, arguments, *, database_contract=None, synthetic=False):
    from backend.services.instruments.tradability import query
    with readonly_snapshot(path,database_contract) as connection:
        if database_contract:
            from app.shared_sqlite import load_contract
            if load_contract(database_contract)['portfolio_id']!=portfolio_id:raise ReadError('ACCOUNT_NOT_FOUND')
        with Session(bind=connection,autoflush=False,join_transaction_mode='rollback_only') as db:
            return query(db,portfolio_id,arguments,synthetic=synthetic)


def source_quality(connection, row):
    issues = []
    updated = None
    if row.broker and row.broker_account_id and row.sync_source and "position_snapshot_runs" in inspect(connection).get_table_names():
        runs = connection.execute(text("SELECT status, finished_at, context_json FROM position_snapshot_runs WHERE portfolio_id=:p AND broker=:b AND account_id=:a AND sync_source=:s ORDER BY started_at DESC"),
                                  {"p": row.portfolio_id, "b": row.broker, "a": row.broker_account_id, "s": row.sync_source}).mappings().all()
        if runs and runs[0]["status"] == "failed":
            issues.append("LATEST_POSITION_SYNC_FAILED")
        success = next((r for r in runs if r["status"] == "success" and r["finished_at"]), None)
        if success:
            import json
            meta = json.loads(success["context_json"] or "{}")
            issues.extend(meta.get("issues", []))
            if meta.get("source") == "guojin_manual_market":
                issues.append("GUOJIN_USER_CONFIRMED_MARKET_VALUATION")
            if not meta:
                issues.append("SOURCE_EVIDENCE_UNKNOWN")
            updated = datetime.fromisoformat(str(success["finished_at"])).date().isoformat()
    if updated is None:
        issues.append("VALUATION_DATE_UNKNOWN")
    elif (date.today() - date.fromisoformat(updated)).days > 1:
        issues.append("STALE_COMPONENTS")
    from app.fx_service import fx_observation_date_valid
    if row.currency != "CNY" and not fx_observation_date_valid(row.fx_rate_date):
        issues.append("FX_STORED_VALUATION_UNVERIFIED")
    return updated, issues


def read_retirement_overview(path, portfolio_id, *, database_contract=None, synthetic=False):
    from app.models import Portfolio
    from backend.services.wealth_service import get_retirement_overview

    with readonly_snapshot(path, database_contract) as connection:
        if database_contract:
            from app.shared_sqlite import load_contract
            if load_contract(database_contract)["portfolio_id"] != portfolio_id:
                raise ReadError("PORTFOLIO_NOT_FOUND")
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            if session.get(Portfolio, portfolio_id) is None:
                raise ReadError("PORTFOLIO_NOT_FOUND")
            result = get_retirement_overview(
                session, portfolio_id, position_quality=lambda row: source_quality(connection, row),
            )
    return dict(result, synthetic=synthetic)


def _read_details(path, portfolio_id, operation, arguments, *, database_contract=None, synthetic=False, live_maintenance=False):
    from app.models import Portfolio, Position
    from app.utils import position_aggregator
    from backend.services import wealth_service, portfolio_service
    from app.fx_service import use_daily_valuation
    with use_daily_valuation(), readonly_snapshot(path, database_contract) as connection, service_sessions(connection):
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            if session.get(Portfolio, portfolio_id) is None:
                raise ReadError("PORTFOLIO_NOT_FOUND")
            if database_contract:
                from app.shared_sqlite import load_contract
                if load_contract(database_contract)["portfolio_id"] != portfolio_id:
                    raise ReadError("PORTFOLIO_NOT_FOUND")
            issues, accounts, summary = [], [], None
            if operation == "get_manual_wealth_items":
                items = wealth_service.list_items(portfolio_id, arguments.get("kind"))
                if arguments.get("item_id") is not None:
                    items = [i for i in items if i["id"] == arguments["item_id"]]
                    if not items:
                        raise ReadError("ITEM_NOT_FOUND")
                items = [{k: i[k] for k in (*MANUAL_FIELDS, "valuation_fx", "stored_current_value", "balance_quality", "bank_balance", "registered_currency") if k in i} for i in items]
                if live_maintenance:
                    from backend.services.manual_wealth import enrich_items
                    enrich_items(session, portfolio_id, items)
                for item in items:
                    if not item["value_as_of"]:
                        issues.append("VALUATION_DATE_UNKNOWN")
                    if item.get("balance_quality") in {"REFERENCE_PARTIAL", "BASELINE_CHANGED"}:
                        issues.append("NATIVE_BANK_REFERENCE_PARTIAL")

                scope = "Stored manual WealthItems, including excluded/linked items. current_value is CNY; original_value uses currency. Not an additional net-worth total."
            elif operation == "get_investment_details":
                rows = session.query(Position).filter_by(portfolio_id=portfolio_id, segment="投资").all()
                serialized = portfolio_service.get_positions(portfolio_id, "投资")["items"]
                by_id = {i["id"]: i for i in serialized}
                market_values = {p["id"]: p["market_value_cny"] for p in serialized}
                raw = position_aggregator.load_raw_positions(portfolio_id, market_values=market_values)
                aggregate, _ = position_aggregator.aggregate(raw)
                summary = portfolio_service.get_summary(portfolio_id)
                weights = {} if summary.get("valuation_complete") is False else {
                    i.symbol or i.ticker: i.weight for i in aggregate}
                items, owner_map = [], {}
                for row in rows:
                    ref = account_ref(portfolio_id, row)
                    updated, row_issues = source_quality(connection, row)
                    source = "manual" if "GUOJIN_USER_CONFIRMED_MARKET_VALUATION" in row_issues else row.sync_source
                    owner_map.setdefault(ref, {"account_ref": ref, "broker": row.broker, "platform": row.platform,
                                               "source": source, "identity": "opaque_stored_owner_no_raw_account_id"})
                    if arguments.get("account_ref") and ref != arguments["account_ref"]:
                        continue
                    if arguments.get("symbol") and arguments["symbol"] not in (row.symbol, row.ticker, by_id[row.id].get("security_symbol")):
                        continue
                    item = {k: by_id[row.id].get(k) for k in POSITION_FIELDS}
                    item.update({k: by_id[row.id][k] for k in ("valuation_fx", "stored_market_value_cny")
                                 if k in by_id[row.id]})
                    item.update(symbol=row.symbol, account_ref=ref, source=source,
                                data_updated_date=updated, issues=row_issues,
                                symbol_weight_of_investments=weights.get(by_id[row.id].get("security_symbol") or row.symbol or row.ticker))
                    items.append(item); issues.extend(row_issues)
                accounts = list(owner_map.values())
                if arguments.get("account_ref") is not None:
                    accounts = [a for a in accounts if a["account_ref"] == arguments["account_ref"]]
                    if not accounts:
                        raise ReadError("ACCOUNT_NOT_FOUND")
                if any(i.get("id") == -1 for i in serialized):
                    issues.append("LIVE_CASH_VALUATION_DATE_UNKNOWN")
                scope = "Stored investment holdings. CNY fields are yuan; prices/original_value use their stated currency. Weight is the existing cross-account symbol weight (0..1), not a new account balance. Accounts are stored ownership groups, not a live broker account inventory."
            else:
                raise ReadError("UNKNOWN_OPERATION")
            source_gaps = summary.get("unvalued_assets", []) if summary else []
            if source_gaps:
                issues.extend("GUOJIN_CASH_BALANCE_UNKNOWN" if g["broker"] == "guojin"
                                  else "BINANCE_UNVALUED_ASSETS" for g in source_gaps)
                if any(g.get("reason_code") == "BINANCE_EARN_VALUATION_RECONCILIATION_REQUIRED" for g in source_gaps):
                    issues.append("BINANCE_EARN_VALUATION_RECONCILIATION_REQUIRED")
                from app.asset_views import scoped_valuation_gaps
                source_gaps = scoped_valuation_gaps(source_gaps, arguments.get("account_ref"), arguments.get("symbol"))
                summary["unvalued_assets"] = source_gaps
            return dict(**({"unvalued_assets": source_gaps, "valuation_complete": False,
                        "valuation_scope": summary["valuation_scope"]}
                        if summary and summary.get("valuation_complete") is False else {}),
                        schema_version="wealthpilot.details.v1", synthetic=synthetic,
                        queried_at=datetime.now(timezone.utc).isoformat(), status="partial" if issues else "ok",
                        issues=sorted(set(issues)), amount_unit="major", scope=scope,
                        items=items, accounts=accounts, portfolio_summary=summary,
                        sources={"tiger_cash": "stored_native_cash" if any(
                            p.broker == "tiger" and p.vehicle_type == "CASH" for p in rows) else "not_synced"}
                        if operation == "get_investment_details" else {})


def read_details(path, portfolio_id, operation, arguments, *, database_contract=None, synthetic=False, cash_configured=False, live_maintenance=False):
    root = logging.getLogger()
    probe, handlers = SourceLogProbe(), root.handlers[:]
    root.handlers = [probe]
    try:
        result = _read_details(path, portfolio_id, operation, arguments, database_contract=database_contract, synthetic=synthetic,
                               live_maintenance=live_maintenance)
        if operation == "get_investment_details":
            has_cash = result["sources"].get("tiger_cash") == "stored_native_cash"
            result["sources"]["tiger_cash"] = "stored_native_cash" if has_cash else "not_synced" if cash_configured else "not_configured"
            if cash_configured and not has_cash:
                result["issues"].append("TIGER_CASH_NOT_SYNCED")
                result["portfolio_summary"] = None
        result["issues"] = sorted(set(result["issues"]))
        result["status"] = "partial" if result["issues"] else "ok"
        return result
    finally:
        root.handlers = handlers
