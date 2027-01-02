"""Isolated business subprocess. JSON lines only; no raw errors or financial logs."""
import argparse
import contextlib
import io
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.append(str(Path(__file__).resolve().parents[2] / "backend"))
MOCK_APPLICATION_ID = 0x57504D4B
SAFE_ERRORS = {"PORTFOLIO_NOT_FOUND", "ITEM_NOT_FOUND", "ACCOUNT_NOT_FOUND", "DRAFT_NOT_FOUND",
               "REQUEST_ID_CONFLICT", "EXPLICIT_CONFIRMATION_REQUIRED", "PREVIEW_CHANGED_REVIEW_REQUIRED",
               "RISK_CONFIRMATION_REQUIRED", "DRAFT_NOT_PENDING", "DRAFT_CHANGED_REVIEW_REQUIRED", "BROKER_ORDER_STATE_UNAVAILABLE", "ORDER_CURRENCY_MARKET_MISMATCH", "MOCK_TRADE_FIXTURE_NOT_ENABLED"}
from app.llm_observation import safe_metadata, run_id
from app.analysis_runtime import policy, budget_context, ENV_KEYS as TIME_ENV_KEYS
from pocs.chatgpt_skills.diagnostics import ANALYSIS_OPERATIONS, diagnostic, milliseconds
from app.asset_views import ERRORS as ASSET_ERRORS
from backend.services.investment_thesis.portfolio_sources import PORTFOLIO_SOURCE_ERRORS
SAFE_ERRORS |= ASSET_ERRORS | PORTFOLIO_SOURCE_ERRORS | {
    "E1_PORTFOLIO_ORDER_LINK_OUTSIDE_PLAN", "E1_PORTFOLIO_NEWER_SNAPSHOT_REQUIRED",
    "E1_PORTFOLIO_DECISION_NOT_FOUND", "E1_PORTFOLIO_SCENARIO_ARCHIVE_MISMATCH", "E1_RECORD_NOT_FOUND",
}
from backend.services.allocation_scenarios import TRANSITION_REJECTION_CODES
SAFE_ERRORS |= TRANSITION_REJECTION_CODES | {"REGISTERED_INVENTORY_VIEW_UNAVAILABLE", "POLICY_VERSION_CONFLICT", "POLICY_CONTEXT_UNAVAILABLE",
                                             "CONCENTRATION_POLICY_BINDING_MISMATCH"}
from backend.services.portfolio_history.sources import ERRORS as HISTORY_ERRORS
SAFE_ERRORS |= HISTORY_ERRORS | {"INVALID_PERIOD", "INVESTMENT_REPORT_EVIDENCE_CHANGED",
                                 "INVESTMENT_REPORT_CUTOFF_NOT_CLOSED", "INVESTMENT_REPORT_READ_SNAPSHOT_REQUIRED",
                                 "PORTFOLIO_MISMATCH", "PERIOD_INPUTS_LIMIT"}
SAFE_ERRORS |= {"PERFORMANCE_ACCOUNT_NOT_FOUND", "PERFORMANCE_INSTRUMENT_NOT_FOUND",
                "PERFORMANCE_RESULT_CHANGED", "PERFORMANCE_INPUTS_UNAVAILABLE",
                "PERFORMANCE_RANGE_IN_FUTURE", "PERIOD_INPUTS_RANGE_INVALID"}
SAFE_ERRORS |= {"PUBLIC_KLINE_REQUEST_INVALID", "PUBLIC_KLINE_RANGE_INVALID"}
SAFE_ERRORS |= {"S3_V11_ROOT_ARTIFACT_REQUIRED", "SIGNED_FIXED_PRICE_RECEIPT_REQUIRED",
                "METHOD_DRIFT_REPLAY_REQUIRES_ORIGINAL_VERSION"}
SAFE_ERRORS |= {"S3_PHASE2_ACTIVE_POLICY_UNSUPPORTED_SCOPE", "S3_PHASE2_ACTIVE_POLICY_CHANGED",
                "S3_ACTIVE_POLICY_REQUIRED"}
SAFE_ERRORS |= {"S3_RESEARCH_UNAVAILABLE", "S3_ARTIFACT_UNAVAILABLE", "S3_ARCHIVE_INVALID", "S3_SYNTHETIC_SOURCE_REQUIRED"}

# Transport metadata only; importing it must not load a model client in the
# independent MCP environment. Values come from local operator configuration.
MODEL_ENV_KEYS = {"WEALTHPILOT_LLM_PROFILE", "WEALTHPILOT_LLM_MAIN_MODEL",
                  "WEALTHPILOT_LLM_LIGHT_MODEL", "WEALTHPILOT_LLM_MAIN_EFFORT",
                  "WEALTHPILOT_LLM_LIGHT_EFFORT"}
OWNER_EVIDENCE_ENV_KEY = "WEALTHPILOT_INVESTABLE_EVIDENCE_FILE"


def load_analysis_environment(path, *, model_policy_only=False, sec_identity_only=False, market_data_only=False):
    if sec_identity_only:
        if model_policy_only:raise ValueError("SEC_IDENTITY_LOAD_MODE_CONFLICT")
        from research_v2.sec_identity import SEC_IDENTITY_KEYS, private_identity
        state,identity=private_identity(path)
        if state!='PRESENT':raise ValueError('SEC_DEV_IDENTITY_'+state)
        for key in SEC_IDENTITY_KEYS:os.environ.pop(key,None)
        os.environ.update(identity)
        return
    values = json.loads(Path(path).read_text())
    if not isinstance(values, dict):
        raise ValueError("ANALYSIS_CONFIGURATION_INVALID")
    if market_data_only:
        if "BINANCE_HTTPS_CONNECT_PORT" in values:
            port = values["BINANCE_HTTPS_CONNECT_PORT"]
            os.environ["BINANCE_HTTPS_CONNECT_PORT"] = str(port) if type(port) in {int, str} else "invalid"
        from backend.services.market_data.av_fundamentals_service import AV_KEY_NAMES
        for key in AV_KEY_NAMES:
            os.environ.pop(key, None)
        os.environ.update({key: values[key] for key in AV_KEY_NAMES if isinstance(values.get(key), str)})
        return
    if model_policy_only and MODEL_ENV_KEYS.intersection(values):
        if any(not isinstance(values[key],str) for key in MODEL_ENV_KEYS.intersection(values)):
            raise ValueError("ANALYSIS_MODEL_POLICY_INVALID")
        # An explicit policy in the operator file is one coherent source.
        # Profile-only rollback must not inherit stale IDs/effort from a parent.
        for key in MODEL_ENV_KEYS:
            os.environ.pop(key,None)
    # Model constants are resolved at first business import. A running worker
    # must not mix cached model IDs with a newly reloaded profile or effort.
    allowed = (MODEL_ENV_KEYS | TIME_ENV_KEYS) if model_policy_only else {
        "WEALTHPILOT_OPENAI_API_KEY", "PERPLEXITY_API_KEY", "ALPHA_VANTAGE_API_KEY",
        "ALPHAVANTAGE_API_KEY", "AV_API_KEY", "AV_API_KEY_1", "AV_API_KEY_2",
        "AV_API_KEY_3", "AV_API_KEY_4", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
        "WEALTHPILOT_STAGE_TARGETS_PATH", "WEALTHPILOT_L1_VALUATION_SOURCE_ROOT", "WEALTHPILOT_SEC_ORGANIZATION", "WEALTHPILOT_SEC_CONTACT_EMAIL",
        OWNER_EVIDENCE_ENV_KEY}
    from backend.services.investment_policy.runtime import POLICY_ENV_KEYS
    allowed = allowed | POLICY_ENV_KEYS | {"TIKTOKEN_CACHE_DIR"}
    if "TIKTOKEN_CACHE_DIR" in values and not isinstance(values["TIKTOKEN_CACHE_DIR"],str):
        raise ValueError("ANALYSIS_CONFIGURATION_INVALID")
    if not model_policy_only:
        from backend.services.market_data.av_fundamentals_service import AV_KEY_NAMES
        if any(key in values for key in AV_KEY_NAMES):
            # An operator file's AV configuration is coherent; never inherit an
            # unrelated parent account into an alias or numbered-slot fallback.
            for key in AV_KEY_NAMES:
                os.environ.pop(key, None)
    if not model_policy_only:
        from research_v2.sec_identity import SEC_IDENTITY_KEYS
        # This operator file owns the SEC identity; removing its keys also
        # disables a previously loaded identity in a persistent worker.
        for key in SEC_IDENTITY_KEYS:
            os.environ.pop(key,None)
    if model_policy_only:
        for key in TIME_ENV_KEYS.intersection(values):
            if isinstance(values[key],bool) or not isinstance(values[key],(str,int,float)):
                raise ValueError("ANALYSIS_TIME_POLICY_INVALID")
            os.environ[key]=str(values[key])
    os.environ.update({key:value for key,value in values.items()
                       if key in allowed and isinstance(value,str)})


def init_mock(path, portfolio_id):
    # Explicit fixture creation only; never init/migrate a preexisting database.
    path = Path(path).resolve()
    if path.exists():
        raise ValueError("NEW_FIXTURE_PATH_REQUIRED")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ.update(WEALTHPILOT_DB_PATH=str(path), PUBLIC_DEMO_MODE="true", BROKER_MODE="mock")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.database import Base
    from app.models import Portfolio
    import backend.services.action.models  # noqa: F401
    import backend.services.portfolio_history.models  # noqa: F401 - explicit synthetic fixture only
    import services.broker_sync.models  # noqa: F401 - same synthetic fixture
    engine = create_engine("sqlite:///"+str(path))
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Portfolio(id=portfolio_id, name="Synthetic MCP trade fixture"))
        session.commit()
    engine.dispose()
    with sqlite3.connect(path) as db:
        db.execute(f"PRAGMA application_id={MOCK_APPLICATION_ID}")
        db.execute("PRAGMA journal_mode=WAL")
    path.chmod(0o600)


def checked_mock(path):
    path = Path(path).resolve(strict=True)
    with sqlite3.connect(path.as_uri()+"?mode=ro", uri=True) as db:
        if db.execute("PRAGMA application_id").fetchone()[0] != MOCK_APPLICATION_ID:
            raise ValueError("EXPLICIT_MOCK_FIXTURE_REQUIRED")
    return path


def _pool_quotes(channel, symbols):
    print(json.dumps({"type": "phase2_quotes", "symbols": symbols}), file=channel, flush=True)
    result = json.loads(sys.stdin.readline())
    if not isinstance(result, dict) or not isinstance(result.get("quotes"), list) or (
            [row.get("symbol") for row in result["quotes"] if isinstance(row, dict)] != symbols
            or len(result["quotes"]) != len(symbols) or type(result.get("elapsed_ms")) is not int):
        raise ValueError("QUOTE_OWNER_UNAVAILABLE")
    return result


def pool_worker(args):
    """Single public research request, before any business DB/config setup."""
    try:
        envelope = json.loads(sys.stdin.readline())
        operation, arguments = envelope['operation'], envelope['arguments']
        if operation not in {'compare_company_pool', 'read_company_pool_research'}:
            raise ValueError('S3_RESEARCH_UNAVAILABLE')
        signed_frozen = operation == 'compare_company_pool' and arguments.get('method') == 'v1.1'
        live = operation == 'compare_company_pool' and not args.s3_source_root and not signed_frozen
        if live and args.synthetic_input:
            raise ValueError('S3_SYNTHETIC_SOURCE_REQUIRED')
        os.environ.update(PUBLIC_DEMO_MODE='false' if live else 'true',
            DEMO_ACCESS_PASSWORD='synthetic-only', DEMO_ALLOW_MARKET_DATA='false',
            PYTHON_DOTENV_DISABLED='1', BROKER_MODE='mock', IBKR_READ_ONLY_MODE='true',
            ENABLE_IBKR_LIVE_TRADING='false', ENABLE_TIGER_LIVE_TRADING='false', FUTU_READ_ONLY_MODE='true')
        channel = sys.stdout
        with contextlib.redirect_stdout(io.StringIO()):
            if live:
                if args.analysis_env_file:
                    load_analysis_environment(args.analysis_env_file)
                from research_v2.sec_disclosures import request_identity
                if not request_identity():
                    from research_v2.sec_identity import DEFAULT_PATH
                    load_analysis_environment(DEFAULT_PATH, sec_identity_only=True)
            else:
                import socket
                def denied(*a, **k):
                    raise OSError('S3_FROZEN_NETWORK_DISABLED')
                class OfflineSocket(socket.socket):
                    connect = denied
                    connect_ex = denied
                socket.socket = OfflineSocket
                socket.create_connection = denied
            from backend.services.s3_research_entry import read_company_pool
            if operation == 'read_company_pool_research':
                if set(arguments) != {'artifact_id'}:
                    raise ValueError('S3_ARTIFACT_UNAVAILABLE')
                result = read_company_pool(arguments['artifact_id'], archive_root=args.s3_archive_root,
                    synthetic=args.synthetic_input)
            else:
                from backend.services.decision_service_v3 import run_company_pool_research
                token = None
                if live and arguments.get('method') == 'phase2' and envelope.get('market_reader') is True:
                    from backend.services.market_data.quote_service import regular_quote_reader
                    token = regular_quote_reader.set(lambda symbols: _pool_quotes(channel, symbols))
                try:
                    result = run_company_pool_research(arguments, archive_root=args.s3_archive_root,
                        source_root=args.s3_source_root, reuse_sources=args.s3_reuse_sources,
                        synthetic=args.synthetic_input, **({'portfolio_id': args.portfolio_id}
                            if arguments.get('scope') in ('active_us_direct','active_cross_asset') else {}))
                finally:
                    if token is not None:
                        regular_quote_reader.reset(token)
        response = dict(ok=True, result=result)
    except Exception as error:
        code = str(error) if str(error) in SAFE_ERRORS else (
            'S3_ARTIFACT_UNAVAILABLE' if locals().get('operation') == 'read_company_pool_research' else 'S3_RESEARCH_UNAVAILABLE')
        response = dict(ok=False, error=code)
    print(json.dumps(response, ensure_ascii=False, allow_nan=False), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--init-mock")
    parser.add_argument("--mock-database")
    parser.add_argument("--portfolio-id", type=int, default=1)
    parser.add_argument("--real-config")
    parser.add_argument("--analysis-env-file")
    parser.add_argument("--single-analysis", action="store_true")
    parser.add_argument("--single-pool-research", action="store_true")
    parser.add_argument("--s3-archive-root")
    parser.add_argument("--s3-source-root")
    parser.add_argument("--s3-reuse-sources")
    parser.add_argument("--frozen-database")
    parser.add_argument("--asset-view-source")
    parser.add_argument("--source-contract")
    parser.add_argument("--synthetic-input", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    logging.getLogger().handlers = [logging.NullHandler()]
    if args.single_pool_research:
        pool_worker(args)
        return
    if args.init_mock:
        init_mock(args.init_mock, args.portfolio_id)
        print(json.dumps({"ok": True, "synthetic": True})); return
    workflow = None
    quote_av_loaded = False
    try:
        # app.config can be imported by an earlier read operation. Establish
        # model policy before that first import, not only at analysis time.
        if args.analysis_env_file:
            load_analysis_environment(args.analysis_env_file, model_policy_only=True)
        if args.mock_database:
            path = checked_mock(args.mock_database)
            os.environ.update(WEALTHPILOT_DB_PATH=str(path), PUBLIC_DEMO_MODE="true", DEMO_ACCESS_PASSWORD="synthetic-only", BROKER_MODE="mock",
                              DEMO_ALLOW_MARKET_DATA="false", AV_DEV_MOCK="1")
            from backend.services.action.brokers.mock import MockBrokerAdapter
            from pocs.chatgpt_skills.trades import TradeWorkflow
            workflow = TradeWorkflow(path, args.portfolio_id,
                MockBrokerAdapter(fill_delay_seconds=.1, rejection_probability=0,
                                  partial_fill_probability=0, network_failure_probability=0), synthetic=True)
        config = None
        if args.real_config:
            config = json.loads(Path(args.real_config).read_text())
            if args.mock_database and Path(config["database_path"]).resolve() == path:
                raise ValueError("READ_AND_MOCK_TRADE_DATABASE_MUST_DIFFER")
            from pocs.poc02_wealth_mcp.worker import configure_environment
            configure_environment(config)
        if args.frozen_database or args.asset_view_source:
            if config or workflow:
                raise ValueError("ASSET_VIEW_INVALID")
            config = dict(database_path=str(Path(args.frozen_database or args.asset_view_source).resolve(strict=True)),
                          portfolio_id=args.portfolio_id, database_contract_path=args.source_contract)
        for line in sys.stdin:
            identifier, events, phase = None, False, "request_received"
            result = None
            started = time.monotonic()
            channel = sys.stdout
            def progress(stage):
                if events:
                    channel.write(json.dumps({"type": "analysis_diagnostic", "diagnostic":
                        diagnostic(identifier, stage, elapsed_ms=milliseconds(started))}) + "\n")
                    channel.flush()
            try:
                request = json.loads(line)
                operation, a = request["operation"], request["arguments"]
                if operation in ANALYSIS_OPERATIONS and request.get("analysis_run_id"):
                    identifier = run_id(request["analysis_run_id"])
                    events = request.get("diagnostic_events") is True
                    progress(phase)
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    if operation in {"get_market_quote", "get_market_kline", "get_market_data"}:
                        allow_network = bool(args.real_config and not args.mock_database and not args.synthetic_input)
                        if allow_network and args.analysis_env_file and not quote_av_loaded:
                            load_analysis_environment(args.analysis_env_file, market_data_only=True)
                            quote_av_loaded = True
                        if operation == "get_market_quote":
                            from backend.services.market_data.quote_service import market_quotes
                            result = market_quotes(a["symbols"], allow_network=allow_network,
                                                   session=a.get("session", "regular"))
                        elif operation == "get_market_kline":
                            from backend.services.market_data.public_kline import get_market_kline
                            result = get_market_kline(**a, allow_network=allow_network)
                        else:
                            from backend.services.market_data.standalone import get_market_data
                            result = get_market_data(a, allow_network=allow_network)
                    elif operation in {"get_strategy_status","preview_strategy_config","commit_strategy_config"}:
                        if (not args.real_config or workflow or args.synthetic_input
                                or config["portfolio_id"] != args.portfolio_id
                                or os.environ.get("WEALTHPILOT_QUANT_CHAT") not in ("read","owner")):
                            raise ValueError("QUANT_SCOPE_REQUIRED")
                        from backend.services.action.quant_chat import handle
                        result = handle(config,operation,a)
                    elif operation == 'get_investment_policy_context':
                        from backend.services.investment_policy.runtime import bind, context, current
                        portfolio_id = config['portfolio_id'] if config else args.portfolio_id
                        scope = a.get('scope', 'portfolio')
                        snapshot_id = a.get('snapshot_id')
                        if snapshot_id and (scope != 'risk' or a.get('symbol') is not None):
                            raise ValueError('POLICY_RISK_SNAPSHOT_SCOPE_REQUIRED')
                        with bind(current(portfolio_id)) as session:
                            if scope == 'risk' and not snapshot_id and session.registered_assets:
                                from backend.services.allocation_service import read_risk_context
                                result = read_risk_context(config['database_path'] if config else path, portfolio_id,
                                                           contract=config.get('database_contract_path') if config else None,
                                                           symbol=a.get('symbol'))
                            elif snapshot_id:
                                from backend.services.allocation_service import read_frozen_concentration
                                result = read_frozen_concentration(
                                    config['database_path'] if config else path, portfolio_id, snapshot_id,
                                    config.get('database_contract_path') if config else None,
                                    include_policy_context=True)
                            else:
                                result = context(portfolio_id, consumer='mcp', view=scope, symbol=a.get('symbol'))
                    elif operation == "portfolio_reconciliation":
                        from backend.services.investment_thesis.portfolio_access import production_enabled, require_portfolio_access
                        from backend.services.investment_thesis.reconciliation import reconcile_portfolio
                        from backend.services.investment_thesis.reconciliation_contract import ReconciliationRequest
                        from backend.services.investment_thesis.store import ThesisStore

                        require_portfolio_access("read")
                        if production_enabled() and (not args.real_config or args.mock_database):
                            raise ValueError("E1_PORTFOLIO_SOURCE_SCOPE_MISMATCH")
                        if not config or config.get("portfolio_id") != args.portfolio_id:
                            raise ValueError("E1_PORTFOLIO_SOURCE_SCOPE_MISMATCH")
                        e1 = ThesisStore(os.environ.get("WEALTHPILOT_E1_DB_PATH"), args.portfolio_id)
                        result = reconcile_portfolio(e1, config["database_path"],
                            ReconciliationRequest.model_validate(a), config.get("database_contract_path"))
                    elif operation == "portfolio_governance_sources":
                        from backend.services.investment_thesis.portfolio_access import production_enabled, require_portfolio_access
                        from backend.services.investment_thesis.portfolio_contracts import PortfolioPreviewRequest, PortfolioSourceRequest
                        from backend.services.investment_thesis.portfolio_sources import read_portfolio_sources

                        require_portfolio_access("preview" if "items" in a else "read")
                        if production_enabled() and (not args.real_config or args.mock_database):
                            raise ValueError("E1_PORTFOLIO_SOURCE_SCOPE_MISMATCH")
                        if not config:
                            raise ValueError("ASSET_VIEW_NOT_READY")
                        if config.get("portfolio_id") != args.portfolio_id:
                            raise ValueError("E1_PORTFOLIO_SOURCE_SCOPE_MISMATCH")
                        request_type = PortfolioPreviewRequest if "items" in a else PortfolioSourceRequest
                        result = read_portfolio_sources(config["database_path"], config["portfolio_id"],
                            request_type.model_validate(a), config.get("database_contract_path"))
                    elif operation == "simulate_portfolio_transition":
                        from backend.services.allocation_service import read_frozen_transition
                        from backend.services.allocation_scenarios import TransitionRequest
                        if not config:
                            raise ValueError("ASSET_VIEW_NOT_READY")
                        result = read_frozen_transition(config["database_path"], config["portfolio_id"],
                            TransitionRequest.model_validate(a), config.get("database_contract_path"))
                    elif operation == "capture_asset_view" and args.frozen_database:
                        from pocs.chatgpt_skills.asset_view import capture, attach_market_valuations
                        from app.fx_service import use_daily_valuation
                        with use_daily_valuation():
                            import socket
                            previous_connect = socket.socket.connect
                            def no_network(*_):
                                raise RuntimeError("FROZEN_CAPTURE_NETWORK_FORBIDDEN")
                            socket.socket.connect = no_network
                            try:
                                result = capture(config["database_path"], args.portfolio_id, a["internal"], synthetic=args.synthetic_input)
                            finally:
                                socket.socket.connect = previous_connect
                            if a.get("market_valuation") is True and not args.synthetic_input:
                                try:
                                    attach_market_valuations(result)
                                except (OSError, ValueError, RuntimeError, ImportError):
                                    result["data_quality"]["market_valuation_coverage"] = {
                                        "scope": "REFERENCE_ONLY", "status": "UNAVAILABLE"
                                    }
                    elif a.get("snapshot_id") and operation in ("get_wealth_overview", "get_manual_wealth_items", "get_investment_details"):
                        from app.asset_views import load_view, frozen_result
                        view = load_view(config["database_path"] if config else path,
                            config["portfolio_id"] if config else args.portfolio_id, a["snapshot_id"],
                            config.get("database_contract_path") if config else None)
                        result = frozen_result(view, operation, a)
                    elif operation in ("analyze_position", "review_portfolio", "analyze_performance"):
                        phase = "analyze_peer"
                        progress(phase)
                        import asyncio
                        from pocs.chatgpt_skills.analysis import analyze
                        if args.analysis_env_file:
                            load_analysis_environment(args.analysis_env_file)
                        if config:
                            os.environ["WEALTHPILOT_DB_PATH"] = config["database_path"]
                        if args.single_analysis and operation != "analyze_position":
                            raise ValueError("SINGLE_ANALYSIS_OPERATION_INVALID")
                        async def deliver_analysis():
                            nonlocal phase, result
                            scope=(budget_context(deadline=request.get("analysis_deadline_monotonic"),process_scope=True)
                                   if args.single_analysis else contextlib.nullcontext())
                            with scope:
                                value = await analyze(config["database_path"] if config else path,
                                    config["portfolio_id"] if config else args.portfolio_id, operation, a,
                                    contract=config.get("database_contract_path") if config else None,
                                    synthetic=args.synthetic_input or config is None, worker_process=True,
                                    _analysis_run_id=request.get("analysis_run_id"), async_l1=args.single_analysis,
                                    deadline_monotonic=request.get("analysis_deadline_monotonic") if args.single_analysis else None)
                            if operation == 'review_portfolio' and value.get('status') != 'unavailable':
                                selected = value.get('snapshot_id')
                                reference = value.get('scope', {}).get('policy_reference')
                                if selected and selected == a.get('snapshot_id') and reference:
                                    from backend.services.allocation_service import read_frozen_concentration
                                    value.setdefault('evidence', {})['concentration'] = read_frozen_concentration(
                                        config['database_path'] if config else path,
                                        config['portfolio_id'] if config else args.portfolio_id, selected,
                                        config.get('database_contract_path') if config else None, expected_policy=reference)
                            if args.single_analysis:
                                result=value
                                phase="result_serialization"
                                # Flush before asyncio.run joins slow default-executor threads.
                                progress("result_serialization")
                                serialized=json.dumps({"ok": True, "result": value}, ensure_ascii=False, default=str)
                                deadline=request.get("analysis_deadline_monotonic") or started+policy().total_seconds
                                if time.monotonic()>deadline and value.get('professional_analysis_complete'):
                                    from pocs.chatgpt_skills.analysis import deadline_result
                                    value=deadline_result(value)
                                    serialized=json.dumps({"ok": True, "result": value}, ensure_ascii=False, default=str)
                                channel.write(serialized+"\n")
                                channel.flush()
                            return value
                        result = asyncio.run(deliver_analysis())
                        if args.single_analysis:
                            return  # never read/reuse a second request in this child
                    elif operation == 'get_instrument_tradability' and (workflow or config):
                        from pocs.chatgpt_skills.reader import read_tradability
                        result=read_tradability(config['database_path'] if config else path,
                            config['portfolio_id'] if config else args.portfolio_id,a,
                            database_contract=config.get('database_contract_path') if config else None,
                            synthetic=args.synthetic_input or config is None)
                    elif operation == 'get_trade_history' and (workflow or config):
                        from pocs.chatgpt_skills.reader import read_history
                        result=read_history(config['database_path'] if config else path,
                            config['portfolio_id'] if config else args.portfolio_id,a,
                            database_contract=config.get('database_contract_path') if config else None,
                            synthetic=args.synthetic_input or config is None)
                    elif operation in ("read_investment_report_input", "read_wealth_report_input") and args.real_config and not (
                        workflow or args.synthetic_input or args.single_analysis
                    ):
                        from pocs.chatgpt_skills.reader import read_investment_report_input, read_wealth_report_input
                        reader = read_wealth_report_input if operation == "read_wealth_report_input" else read_investment_report_input
                        result = reader(
                            config["database_path"], config["portfolio_id"], a,
                            database_contract=config.get("database_contract_path"),
                        )
                    elif operation == "get_investment_performance" and args.real_config and not (
                        workflow or args.synthetic_input or args.single_analysis
                    ):
                        from pocs.chatgpt_skills.reader import read_investment_performance
                        result = read_investment_performance(
                            config["database_path"], config["portfolio_id"], a,
                            database_contract=config.get("database_contract_path"),
                            broker_reference_path=config.get("broker_reference_path"),
                        )
                    elif operation == "get_trade_and_sync_status" and (workflow or config):
                        from pocs.poc02_wealth_mcp.reader import readonly_snapshot
                        from sqlalchemy.orm import Session
                        from app.trade_status import query
                        from pocs.chatgpt_skills.contracts import TradeSyncQuery
                        request = TradeSyncQuery.model_validate(a)
                        with readonly_snapshot(config["database_path"] if config else path,
                                config.get("database_contract_path") if config else None) as connection:
                            pid=config["portfolio_id"] if config else args.portfolio_id
                            with Session(bind=connection,autoflush=False,join_transaction_mode="rollback_only") as db:
                                result=query(db,pid,**request.model_dump(),synthetic=config is None)
                    elif operation == "get_wealth_overview" and (workflow or config):
                        from pocs.poc02_wealth_mcp.reader import read_overview
                        result = read_overview(config["database_path"] if config else path,
                            config["portfolio_id"] if config else args.portfolio_id,
                            database_contract=config.get("database_contract_path") if config else None)
                        result["synthetic"] = args.synthetic_input or config is None
                    elif operation == "get_retirement_overview" and (workflow or config):
                        from pocs.chatgpt_skills.reader import read_retirement_overview
                        result = read_retirement_overview(
                            config["database_path"] if config else path,
                            config["portfolio_id"] if config else args.portfolio_id,
                            database_contract=config.get("database_contract_path") if config else None,
                            synthetic=args.synthetic_input or config is None,
                        )
                    elif operation.startswith("get_") and operation in ("get_manual_wealth_items", "get_investment_details"):
                        from pocs.chatgpt_skills.reader import read_details
                        result = read_details(config["database_path"] if config else path,
                            config["portfolio_id"] if config else args.portfolio_id, operation, a,
                            database_contract=config.get("database_contract_path") if config else None,
                            synthetic=config is None, cash_configured=bool(config and config.get("tiger_cash")),
                            live_maintenance=config is not None and not a.get("snapshot_id"))
                    elif workflow is None:
                        raise ValueError("MOCK_TRADE_FIXTURE_NOT_ENABLED")
                    elif operation == "create_trade_draft":
                        result = workflow.create(a["instruction"], a["request_id"], a["order"])
                    elif operation == "get_trade_preview":
                        result = workflow.preview(a["draft_id"])
                    elif operation == "confirm_trade":
                        result = workflow.confirm(a["draft_id"], a["preview_hash"], a["confirmed"], a.get("risk_confirmation", ""))
                    elif operation == "get_trade_order_status":
                        result = workflow.status(a["draft_id"])
                    else:
                        raise ValueError("UNKNOWN_OPERATION")
                phase = "result_serialization"
                progress(phase)
                response = {"ok": True, "result": result}
                serialized = json.dumps(response, ensure_ascii=False, default=str)
            except Exception as error:
                code = str(error) if str(error) in SAFE_ERRORS else "BUSINESS_OPERATION_UNAVAILABLE"
                response = {"ok": False, "error": code,
                            "llm_observation":safe_metadata(getattr(error, "llm_observation", None))}
                if phase == "result_serialization" and isinstance(result, dict):
                    response["llm_observation"] = safe_metadata(result.get("llm_observation"))
                if identifier:
                    response["analysis_diagnostic"] = diagnostic(identifier, phase,
                        category="serialization_failed" if phase == "result_serialization" else "business_error",
                        protocol=phase != "analyze_peer", elapsed_ms=milliseconds(started),
                        observation=response["llm_observation"])
                serialized = json.dumps(response, ensure_ascii=False)
            channel.write(serialized + "\n")
            channel.flush()
            if args.single_analysis:
                return
    finally:
        if workflow:
            workflow.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print(json.dumps({"ok": False, "error": "WORKER_START_REFUSED"}), flush=True)
        raise SystemExit(1)
