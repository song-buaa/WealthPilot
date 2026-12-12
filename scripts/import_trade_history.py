#!/usr/bin/env python3
"""Private, explicit historical import. Default validates only; no HTTP write API.

No order calls. Production apply/read-only broker access require separate approval.
"""
import argparse
import contextlib
from datetime import date, timedelta
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT));sys.path.append(str(ROOT/'backend'))


def performance_main():
    """Route reviewed broker-native evidence through the original history writer."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.shared_sqlite import private_file, writer_connection
    from backend.services.portfolio_history.imports import owner_scope
    from backend.services.portfolio_history.period_events import append_period_evidence
    from backend.services.portfolio_history.provider_performance import (
        parse_guojin_performance, parse_ibkr_performance,
    )
    from backend.services.portfolio_history.sources import MAX_REPORT
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot

    parser = argparse.ArgumentParser(description="Preflight broker performance evidence. Default has no writes.")
    parser.add_argument("--performance-file", required=True)
    parser.add_argument("--broker", choices=["ibkr", "guojin"], required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--portfolio-id", type=int, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True, help="Exclusive Beijing period boundary.")
    parser.add_argument("--guojin-config")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.start >= args.end:
        raise ValueError("HISTORY_COVERAGE_INVALID")
    source = private_file(args.performance_file, 0o600)
    if source.stat().st_size > MAX_REPORT:
        raise ValueError("HISTORY_QUERY_LIMIT")
    data = source.read_bytes()
    if args.broker == "ibkr":
        account = os.environ["IBKR_ACCOUNT"]
        result = parse_ibkr_performance(data, account,
            zone=os.getenv("IBKR_FLEX_SOURCE_TIMEZONE", "America/New_York"),
            requested_start=args.start - timedelta(days=1), requested_end=args.end)
        channel = "ibkr-performance-flex"
    else:
        from services.broker_sync.guojin.native_exports import read_config

        config = read_config(args.guojin_config)
        account = config["account_id"]
        if config["portfolio_id"] != args.portfolio_id:
            raise ValueError("HISTORY_OWNER_UNPROVEN")
        result = parse_guojin_performance(data, config["shareholder_accounts"], start=args.start, end=args.end)
        channel = "guojin-native-period"
    events = [event for event in result["events"]
              if args.start.isoformat() <= event["business_date"] < args.end.isoformat()]
    with readonly_snapshot(args.database, args.contract) as connection, Session(bind=connection, autoflush=False) as db:
        owner_scope(db, args.portfolio_id, args.broker, account)
    report = {"status": "validated_only", "events": len(events), "source_sha256": result["source_sha256"],
              "issues": result["issues"]}
    if args.apply:
        if not events:
            raise ValueError("HISTORY_COVERAGE_INVALID")
        engine = create_engine("sqlite://", creator=lambda: writer_connection(args.database, args.contract))
        try:
            from app.b2_schema import verify as verify_history_schema

            with engine.connect() as conn:
                verify_history_schema(conn.connection.driver_connection)
            with Session(engine) as db:
                receipt = append_period_evidence(db, args.portfolio_id, args.broker, account, channel=channel,
                    source_sha256=result["source_sha256"], start=args.start, end=args.end, events=events,
                    source_document=data)
            report.update(status="published", receipt_ref=receipt)
        finally:
            engine.dispose()
    print(json.dumps(report))



def main():
    if "--performance-file" in sys.argv[1:]:
        return performance_main()
    if "--download-flex-recent" in sys.argv[1:]:
        from services.broker_sync.snowball.flex_history import FlexHistory

        download = argparse.ArgumentParser(description="Archive a 30-day IBKR Activity Flex report without database access.")
        download.add_argument("--download-flex-recent", action="store_true", required=True)
        download.add_argument("--flex-through", type=date.fromisoformat,
                              help="Override the report end date when a newer formal statement is available.")
        args = download.parse_args()
        account = os.environ.get("IBKR_ACCOUNT")
        if not account:
            raise ValueError("HISTORY_OWNER_UNPROVEN")
        history = FlexHistory(account)
        history.fetch(days=30, through=args.flex_through)
        print(json.dumps(history.receipt))
        return 0 if history.coverage else 1

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.shared_sqlite import verify, private_file, writer_connection
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot
    from backend.services.portfolio_history.imports import Coverage, owner_scope, import_batch, build_evidence, qualified_coverage
    from backend.services.portfolio_history.sources import parse_flex, recent_ibkr, historical_fx, dumps, MAX_REPORT, fail
    parser=argparse.ArgumentParser(description=__doc__, epilog=(
        "Run with --download-flex-recent [--flex-through YYYY-MM-DD] to archive a 30-day report using private runtime environment. "
        "This mode does not open the database."))
    parser.add_argument('--database',required=True);parser.add_argument('--contract',required=True)
    parser.add_argument('--portfolio-id',type=int,required=True);parser.add_argument('--account-id',required=True)
    source=parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--flex-file');source.add_argument('--recent-ibkr',action='store_true')
    parser.add_argument('--evidence-document',action='append',default=[],help='Private independent opening/export-definition evidence; bytes hashed, never stored')
    parser.add_argument('--coverage',required=True,help='Private reviewed evidence JSON, never infer complete from empty rows')
    parser.add_argument('--historical-fx',action='store_true',help='Explicit import-time historical FXService reads, no latest fallback')
    parser.add_argument('--apply',action='store_true',help='Persist only B2 history facts; default no DB writes')
    args=parser.parse_args()
    contract=verify(args.database,args.contract,integrity=True)
    if contract['portfolio_id']!=args.portfolio_id:fail('HISTORY_OWNER_UNPROVEN')
    coverage=Coverage.model_validate_json(private_file(args.coverage,0o600).read_text())
    with readonly_snapshot(args.database,args.contract) as connection, Session(bind=connection,autoflush=False) as db:
        owner_scope(db,args.portfolio_id,'ibkr',args.account_id)
    documents=[]
    for name in args.evidence_document:
        document=private_file(name,0o600)
        if document.stat().st_size>MAX_REPORT:fail()
        documents.append(document.read_bytes())
    metadata={}
    if args.flex_file:
        source_path=private_file(args.flex_file,0o600)
        if source_path.stat().st_size>MAX_REPORT:fail()
        data=source_path.read_bytes();source_sha=hashlib.sha256(data).hexdigest()
        events,metadata=parse_flex(data,args.account_id,zone=coverage.source_timezone)
        source_name='ibkr_trade_confirmation' if metadata.get('report_type') == 'TCF' else 'ibkr_flex'
    else:
        if os.environ.get('IBKR_READ_ONLY_MODE','true').lower()!='true' or os.environ.get('ENABLE_IBKR_LIVE_TRADING','false').lower()!='false':
            fail('HISTORY_OWNER_UNPROVEN')
        from backend.services.action.brokers.factory import get_broker_adapter
        from backend.services.restricted_sync import ReadonlyIBKRClient
        with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            fx_conversions = []
            events=recent_ibkr(ReadonlyIBKRClient(get_broker_adapter('ibkr')),args.account_id,
                               fx_conversions=fx_conversions)
        metadata['fx_conversions'] = fx_conversions
        source_sha=hashlib.sha256(dumps(events).encode()).hexdigest();source_name='ibkr_recent'
    if args.historical_fx:
        from app.fx_service import fx_service
        events=historical_fx(events,fx_service)
    from backend.services.portfolio_history.imports import validate_events
    events=validate_events(events,coverage)
    _,_,proof=build_evidence('ibkr',args.account_id,source_name,source_sha,events,coverage.model_dump(),metadata,evidence_documents=documents)
    qualified,reasons=qualified_coverage(proof)
    result=dict(status='validated_only',events=len(events),source=source_name,
        coverage_quality='complete' if qualified['complete_executions'] and qualified['complete_cashflows'] and qualified['opening_zero_keys'] else 'partial',
        coverage_issues=reasons,
        no_order_or_position_mutation=True,source_issues=metadata.get('issues',[]),
        excluded_fx_count=len(metadata.get('fx_conversions', [])))
    if args.apply:
        engine=create_engine('sqlite://',creator=lambda:writer_connection(args.database,args.contract))
        try:
            from app.b2_schema import verify as verify_history_schema
            with engine.connect() as connection:
                verify_history_schema(connection.connection.driver_connection)
            with Session(engine) as db:
                result.update(import_batch(db,args.portfolio_id,'ibkr',args.account_id,source_name,source_sha,
                    events,coverage.model_dump(),metadata,evidence_documents=documents))
        finally:engine.dispose()
    print(json.dumps(result))


if __name__=='__main__':
    logging.getLogger().handlers=[logging.NullHandler()]
    try:sys.exit(main())
    except Exception as exc:
        from backend.services.portfolio_history.sources import ERRORS
        code=str(exc) if str(exc) in ERRORS else 'HISTORY_IMPORT_REFUSED'
        print(json.dumps(dict(status='refused',reason_code=code)));sys.exit(1)
