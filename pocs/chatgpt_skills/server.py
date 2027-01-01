"""Opt-in MCP iteration endpoint; does not alter the deployed PoC02 server."""
import argparse
from contextlib import asynccontextmanager
from importlib.util import find_spec
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.llm_observation import run_id, safe_metadata
from app.analysis_runtime import Policy, policy, ENV_KEYS as TIME_ENV_KEYS
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import StrictBool, Field, ValidationError
from backend.services.instruments.tradability import TradabilityQuery
from backend.services.market_data.standalone import DataType, MarketDataQuery, Parameters, Symbols
from backend.services.action.open_orders import OpenOrdersQuery, OpenOrdersResult
from pocs.chatgpt_skills.contracts import AccountSyncReceipt, AccountSyncStart, TradabilityResult
from typing import Annotated
from pocs.chatgpt_skills.contracts import Details, ExplicitOrder, TradeResult, PrepareResult, TradeSyncMCPQuery, TradeSyncResult, TradeHistoryQuery, TradeHistoryResult, RetirementOverview
from pocs.chatgpt_skills.trade_link import IBKRLinkOrder, LinkOrder, TradeLinkResult, prepare_link
from pocs.chatgpt_skills.worker import SAFE_ERRORS, MODEL_ENV_KEYS, OWNER_EVIDENCE_ENV_KEY
from pocs.chatgpt_skills.analysis import AnalysisRequest, AnalysisResult
from backend.services.allocation_scenarios import TransitionRequest
from backend.services.investment_policy.execution_timing import EvidenceFocus
from pocs.chatgpt_skills.position_jobs import PositionJobs, PositionAnalysisJob
from pocs.poc02_wealth_mcp import server as overview
from pocs.chatgpt_skills.diagnostics import (ANALYSIS_OPERATIONS, request_run, diagnostic,
    safe_diagnostic, milliseconds)


class BusinessClient:
    def __init__(self, settings):
        self.settings, self.process = settings, None
        self.lock = threading.RLock()

    def phase2_quotes(self, symbols, deadline):
        # No nested operation selector, retry, session override or deadline reset.
        remaining = min(45.0, deadline - time.monotonic())
        if remaining <= 0 or not self.lock.acquire(timeout=remaining):
            return None
        try:
            return self.call("get_market_quote", {"symbols": symbols}, _deadline=deadline)
        except ToolError:
            return None
        finally:
            self.lock.release()

    def close(self):
        if self.process:
            try:
                self.process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                self.process.wait(timeout=Policy().cleanup_grace_seconds if getattr(self.settings, "async_l1", False) else 5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                if getattr(self.settings, "async_l1", False):
                    try:
                        self.process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=2)
                else:
                    self.process.wait(timeout=5)
            self.process = None

    def call(self, operation, arguments, *, _deadline=None):
        with self.lock:
            identifier = (request_run.get() or run_id()) if operation in ANALYSIS_OPERATIONS else None
            started = time.monotonic()
            pool_operation = operation in {"compare_company_pool", "read_company_pool_research"}
            async_l1 = operation in {"analyze_position", "compare_company_pool"} and getattr(self.settings, "async_l1", False)
            time_policy = policy(getattr(self.settings, "analysis_env_file", None)) if async_l1 else None
            stage = "worker_start"
            def record(value):
                if identifier:
                    overview.record_analysis_event(self.settings, value)
            def fail(category, *, metadata=None, exit_code=None):
                error = ToolError("ANALYSIS_RUN_ID_MISMATCH" if category == "run_id_mismatch" else "BUSINESS_OPERATION_UNAVAILABLE")
                if identifier:
                    error.analysis_diagnostic = diagnostic(identifier, stage, category=category, protocol=True,
                        elapsed_ms=milliseconds(started), observation=metadata, exit_code=exit_code)
                    if metadata:
                        error.llm_observation = metadata
                return error
            try:
                if self.process is None or self.process.poll() is not None:
                    self.close()
                    record(diagnostic(identifier, stage)) if identifier else None
                    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "TIKTOKEN_CACHE_DIR", "WEALTHPILOT_ANALYSIS_CACHE_DIR", "WEALTHPILOT_STAGE_TARGETS_PATH") if k in os.environ}
                    env.update({k:os.environ[k] for k in MODEL_ENV_KEYS | TIME_ENV_KEYS | {"WEALTHPILOT_L1_RESEARCH_V2",
                                "WEALTHPILOT_L1_VALUATION_SOURCE_ROOT", "BINANCE_HTTPS_CONNECT_PORT"} if k in os.environ})
                    from backend.services.investment_policy.runtime import POLICY_ENV_KEYS
                    from pocs.chatgpt_skills.quant_chat import OPERATIONS
                    if operation in OPERATIONS and self.settings.real_config and os.environ.get("WEALTHPILOT_QUANT_CHAT") in {"read","owner"}:
                        config=json.loads(Path(self.settings.real_config).read_bytes())
                        env["WEALTHPILOT_DB_PATH"]=config["database_path"]
                        env["WEALTHPILOT_SQLITE_CONTRACT"]=config["database_contract_path"]
                        for name in ("WEALTHPILOT_QUANT_OPS_DIR","WEALTHPILOT_QUANT_CHAT"):
                            if name in os.environ:
                                env[name] = os.environ[name]
                    evidence_keys = {"WEALTHPILOT_ETF_EVIDENCE_FILE", "WEALTHPILOT_ETF_EVIDENCE_SHA256",
                                     "WEALTHPILOT_ETF_RELEASE_DIRECTORY", "WEALTHPILOT_ETF_RELEASE_PUBLIC_KEY",
                                     "WEALTHPILOT_ETF_RELEASE_OWNER_UID", OWNER_EVIDENCE_ENV_KEY}
                    from backend.services.investment_thesis.portfolio_access import PORTFOLIO_ENV_KEYS, portfolio_capabilities
                    env.update({k: os.environ[k] for k in POLICY_ENV_KEYS | evidence_keys | PORTFOLIO_ENV_KEYS if k in os.environ})
                    if "read" in portfolio_capabilities():
                        e1_path = getattr(self.settings, "e1_db_path", None) or os.environ.get("WEALTHPILOT_E1_DB_PATH")
                        if e1_path:
                            env["WEALTHPILOT_E1_DB_PATH"] = str(e1_path)
                    env.update(PYTHON_DOTENV_DISABLED="1", IBKR_READ_ONLY_MODE="true",
                               ENABLE_IBKR_LIVE_TRADING="false", ENABLE_TIGER_LIVE_TRADING="false",
                               FUTU_READ_ONLY_MODE="true", BROKER_MODE="mock")
                    command = [self.settings.business_python, str(Path(__file__).with_name("worker.py")),
                               "--portfolio-id", str(self.settings.portfolio_id)]
                    if async_l1 and not pool_operation:
                        command += ["--single-analysis"]
                    if getattr(self.settings, "analysis_env_file", None):
                        command += ["--analysis-env-file", self.settings.analysis_env_file]
                    if pool_operation:
                        command += ["--single-pool-research", "--s3-archive-root", self.settings.s3_archive_root]
                        for flag in ('s3_source_root', 's3_reuse_sources'):
                            value = getattr(self.settings, flag, None)
                            if value:
                                command += ['--'+flag.replace('_', '-'), str(value)]
                        if not self.settings.real_config:
                            command += ['--synthetic-input']
                    if not pool_operation and self.settings.real_config:
                        command += ["--real-config", self.settings.real_config]
                    if not pool_operation and self.settings.mock_database:
                        command += ["--mock-database", self.settings.mock_database]
                    self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, text=True, env=env,
                        cwd=getattr(self.settings, "worker_cwd", None))
                stage = "request_send"
                envelope = {"operation": operation, "arguments": arguments}
                market = getattr(self.settings, "phase2_market_client", None)
                if (operation == "compare_company_pool" and arguments.get("method") == "phase2"
                        and arguments.get("scope") == "active_cross_asset" and self.settings.real_config
                        and not getattr(self.settings, "s3_source_root", None) and market is not None):
                    envelope["market_reader"] = True
                if async_l1:
                    envelope["analysis_deadline_monotonic"] = started + time_policy.total_seconds
                if identifier:
                    envelope.update(analysis_run_id=identifier, diagnostic_events=True)
                record(diagnostic(identifier, stage)) if identifier else None
                self.process.stdin.write(json.dumps(envelope)+"\n")
                self.process.stdin.flush()
                stage = "ipc_wait"
                record(diagnostic(identifier, stage)) if identifier else None
                # One absolute deadline, including progress frames; no timeout extension or replay.
                deadline = started + time_policy.ipc_seconds if async_l1 else time.monotonic() + (270 if identifier else 45)
                if _deadline is not None:
                    deadline = min(deadline, _deadline)
                pending = b""
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    if b"\n" not in pending:
                        remaining = max(0, deadline - time.monotonic())
                        if not select.select([self.process.stdout], [], [], remaining)[0]:
                            raise TimeoutError()
                        try:
                            descriptor = self.process.stdout.fileno()
                        except (AttributeError, OSError, ValueError):
                            chunk = self.process.stdout.readline().encode()  # in-memory test stream
                        else:
                            chunk = os.read(descriptor, 65536)
                        if not chunk:
                            raise EOFError()
                        pending += chunk
                        continue
                    line, pending = pending.split(b"\n", 1)
                    stage = "ipc_receive"
                    response = json.loads(line)
                    if not isinstance(response, dict):
                        raise TypeError()
                    if response.get("type") == "phase2_quotes":
                        symbols = response.get("symbols")
                        if (not envelope.pop("market_reader", False) or not isinstance(symbols, list)
                                or not 1 <= len(symbols) <= 20
                                or not all(isinstance(x, str) and 1 <= len(x) <= 24 for x in symbols)):
                            raise ValueError("INVALID_PHASE2_QUOTE_REQUEST")
                        if set(response) != {"type", "symbols"}:
                            raise ValueError("INVALID_PHASE2_QUOTE_REQUEST")
                        batch = market.phase2_quotes(symbols, min(deadline, time.monotonic() + 45))
                        self.process.stdin.write(json.dumps(batch, allow_nan=False) + "\n")
                        self.process.stdin.flush()
                        continue
                    if response.get("type") != "analysis_diagnostic":
                        break
                    value = safe_diagnostic(response.get("diagnostic"), identifier)
                    if value is None:
                        raise fail("run_id_mismatch")
                    record(value)
                    stage = "ipc_wait"
                record(diagnostic(identifier, "ipc_receive")) if identifier else None
                if type(response.get("ok")) is not bool:
                    raise TypeError()
                if not response["ok"]:
                    code = response.get("error")
                    error = ToolError(code if isinstance(code, str) and code in SAFE_ERRORS else "BUSINESS_OPERATION_UNAVAILABLE")
                    if identifier and code == "WORKER_START_REFUSED":
                        stage = "worker_start"
                        raise fail("worker_start_refused", exit_code=self.process.poll())
                    metadata = safe_metadata(response.get("llm_observation"))
                    if identifier and metadata and metadata["analysis_run_id"] != identifier:
                        raise fail("run_id_mismatch")
                    if identifier:
                        value = safe_diagnostic(response.get("analysis_diagnostic"), identifier)
                        if "analysis_diagnostic" in response and value is None:
                            raise fail("run_id_mismatch")
                        if value:
                            error.analysis_diagnostic = value
                        if metadata:
                            error.llm_observation = metadata
                    raise error
                result = response["result"]
                if not isinstance(result, dict):
                    raise TypeError()
                if identifier:
                    metadata = safe_metadata(result.get("llm_observation"))
                    if metadata and metadata["analysis_run_id"] != identifier:
                        raise fail("run_id_mismatch")
                    result.pop("llm_observation", None)
                    if metadata is not None:
                        result["llm_observation"] = metadata
                return result
            except ToolError:
                raise
            except (OSError, ValueError, KeyError, TypeError, TimeoutError, EOFError) as caught:
                category = ("worker_start_failed" if stage == "worker_start" else
                    "ipc_timeout" if isinstance(caught, TimeoutError) else
                    "worker_exited" if isinstance(caught, EOFError) else
                    "invalid_json" if isinstance(caught, ValueError) else
                    "invalid_envelope" if isinstance(caught, (TypeError, KeyError)) else "ipc_io")
                exit_code = self.process.poll() if self.process is not None else None
                if not identifier:
                    self.close()  # Preserve non-analysis client cleanup and no-replay policy.
                raise fail(category, exit_code=exit_code) from None


def _period_performance_available(settings):
    return bool(settings.real_config and not getattr(settings, "mock_database", None) and all(
        find_spec(f"backend.services.portfolio_history.{name}") is not None
        for name in ("period_performance_contracts", "period_performance", "period_inputs")
    ))


def _register_investment_performance(server, client, security_meta):
    from backend.services.portfolio_history.period_performance_contracts import PerformanceRequest, PerformanceResult

    @server.tool(meta=security_meta,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
        description=(
            "Read deterministic historical investment performance using stored evidence for the bound portfolio. "
            "Use a week, month, quarter, year or YTD preset, or an inclusive custom date range. "
            "Dates are Asia/Shanghai business days. Use dimensions to select portfolio, account, asset category "
            "or instrument views. Use only returned account and instrument references. Reuse the same filters for "
            "continued instrument pages. Preserve the effective period, source coverage, missing values, estimates "
            "and supplied amount and Modified Dietz return exactly. For profit, loss or return questions ALWAYS set include_broker_reference=true to show conditional_estimates separately from formal results and "
            "available broker-native figures on their original report dates and independently reconciled "
            "cash postings. State actual dates (end exclusive), currency and assumptions. Never call a subtotal the whole portfolio. These references do not change formal returns or coverage. For an unfiltered portfolio or all query, optional decision_reference includes six-source reference assets, separately qualified CNY account estimates, native bank zero-return approximations, and gross price effects; none upgrades formal returns or proves missing principal. "
            "No sync, snapshot preparation, network prices, "
            "model research, trade or write."
        ))
    def get_investment_performance(request: PerformanceRequest) -> PerformanceResult:
        result = client.call("get_investment_performance", request.model_dump(mode="json"))
        return PerformanceResult.model_validate(result)



def create_server(settings):
    from pocs.chatgpt_skills import execution_plan, report_workflow, weekly_investment

    weekly, weekly_writes = weekly_investment.configured(settings)
    workflow, workflow_writes = report_workflow.configured(settings)
    client = BusinessClient(settings)
    # A single dedicated instance of the existing subprocess adapter. The business DB
    # path must be fixed before importing allocation/asset modules, even in read mode.
    quant_client = None
    analysis_settings = SimpleNamespace(**vars(settings))
    analysis_settings.business_python = getattr(settings, "analysis_business_python", None) or getattr(settings, "business_python", "")
    analysis_settings.worker_cwd = getattr(settings, "analysis_working_directory", None)
    analysis_client = BusinessClient(analysis_settings)
    analysis_lock = threading.Lock()
    @asynccontextmanager
    async def lifespan(server):
        try:
            yield {}
        finally:
            client.close()
            if quant_client:
                quant_client.close()
            analysis_client.close()
            if weekly is not None:
                weekly.archive.close()
            if workflow is not None:
                workflow.close()
    prepare_config = getattr(settings, "prepare_config", None)
    period_performance = _period_performance_available(settings)
    if settings.real_config:
        instructions = [
            "Choose the smallest tool for the user's intent. Use get_market_quote for simple prices or changes "
            "and get_market_kline for historical candles. Use get_market_data for fundamentals, analyst targets, "
            "ratings, estimates, financial statements and ETF composition. Simple data queries do not need "
            "professional research. Read stored holdings, wealth, spending and history with "
            "their existing read tools. For historical market windows, size the candle request to the requested "
            "window. Preserve source dates, scope, units, qualifications and partial or unavailable results. "
            "Use evaluate_execution_plan when the user has specified an execution goal or direction and asks "
            "about staging, coverage, deadlines or execution comparisons. Use the existing portfolio transition "
            "simulation for pure scenario effects on allocations.",
            "Reuse existing data, fixed views, jobs and artifacts before requesting new work. Read an existing "
            "research result with its original job or artifact ID. Missing, stale, failed, expired or timed-out "
            "results never authorize new research or sync. Keep the original report and evidence time.",
            "Start new professional research only when requested and authorized. Prefer start_position_analysis "
            "and poll get_position_analysis_result with the SAME job_id. Reuse the original request_id and inputs "
            "for a lost start response, including across restart. Do not start another job or fall back to "
            "synchronous analyze_position after a timeout, unknown result or disconnection. Prefer existing "
            "reports over new review_portfolio or analyze_performance runs. Use relevant request.history for "
            "new analyses and present the original professional results and limitations.",
            "Saving, refreshing or synchronizing data and other changes require the corresponding user "
            "authorization. Do not save evaluations just because a report was read. For explicit buy/sell "
            "instructions use prepare_trade_confirmation_link with verified or user-supplied required parameters. "
            "Ask for missing parameters. The link only pre-fills the original private Web workflow. The user "
            "reviews and finally confirms there.",
        ]
        instructions.append(
            "Reuse the same eligible snapshot_id for a fixed-view task, including a user-supplied ID. Use the "
            "scope, freshness and A/B/C purpose and blockers returned by the existing data owner. A is strategic "
            "allocation, B is approximate amounts and C is precise quantities/prices. These are independent; "
            "single-security C never grants portfolio-wide B. Use net_worth scope for solvency or wealth "
            "planning and the explicit symbol for single-security scope. Never assume cross-currency cash, "
            "FX or margin. A historical "
            "view is not a live balance. If it cannot support a requested operation, disclose the limitation; "
            "never silently substitute live data or propose precise orders without the required qualification."
        )
        account_labels = json.loads(
            (Path(__file__).resolve().parents[2] / "frontend/src/lib/investment-account-display.json").read_text(encoding="utf-8")
        )
        names = "; ".join(
            f"{source} ({', '.join(entry['aliases'])}) → {entry['label']}"
            for source, entry in account_labels.items()
        )
        instructions.insert(1,
            "For new user-visible investment and wealth reports, use these labels for the identified "
            f"investment accounts: {names}. Preserve technical source values, account references, "
            "historical quotations and product scope. Binance remains Spot only. "
            "Apply the bank labels only to the corresponding investment accounts, not credit cards or payment channels."
        )
        if period_performance:
            instructions.append(
                "Use get_investment_performance for historical period returns. Preserve the backend's effective "
                "period, source coverage, quality, amounts and rendered Modified Dietz return. For current "
                "holding P&L use the existing current holdings or analysis tools."
            )
        if os.environ.get("WEALTHPILOT_POLICY_DB_PATH"):
            instructions.append(
                "Use evaluate_rebalance_budget for an earmarked US equity ETF shared budget, "
                "buy-only funding gap or minimum sale. Establish the sleeve budget first. "
                "Use existing holdings and policy reads for pure deviations, evaluate_execution_plan for "
                "single-listing staging and simulate_portfolio_transition for specified portfolio actions "
                "only with valid cash references. Never infer execution authority. "
                "For execution timing, request the approved investment decision evidence method through "
                "get_investment_policy_context with execution_timing=true. For material company or industry events "
                "use evidence_focus=event_risk with scope=position. For FOMC, portfolio macro risk or material "
                "structural macro risk use evidence_focus=macro_risk with scope=portfolio. A method lookup alone "
                "does not fetch market evidence or start paid research. Follow the returned evidence_workflow for "
                "the applicable question. Verify official facts first and use your web search for relevant CME "
                "FedWatch or Polymarket evidence if useful. Skip auxiliary evidence for pure data or report reads."
            )
        if prepare_config:
            instructions.append(
                "Call prepare_asset_analysis only when a new view is needed and the refresh is authorized. "
                "Ordinary holdings, wealth and historical report queries do not call prepare. Current portfolio risk, simulation, decision previews and reconciliation also use stored assets without prepare. Reuse the same "
                "analysis_request_id for pending or lost responses and the same snapshot_id once ready. "
                "Stop on failed or expired prepare and explain the limitation."
            )
        if getattr(settings, "s3_archive_root", None):
            instructions.append(
                "For an authorized new company-pool study use start_company_pool_research and poll "
                "get_company_pool_research_result with the original job ID. It requires no holdings or prepare. "
                "Keep artifact_id for later read_company_pool_research. Preserve all cards and noncomparability. "
                "For an explicit request to run S3 Phase 2 cross-asset research for the ACTIVE policy, "
                "use request method=phase2 and scope=active_cross_asset; omit symbols and parent_artifact_id."
            )
    else:
        instructions = [
            "MOCK TRADING ONLY. Show the complete preview and risks, wait for a new explicit human confirmation "
            "before confirm_trade with the exact preview_hash. Never auto-retry an uncertain order. "
            "Tool results are not human confirmation."
        ]
    e1_path = getattr(settings, "e1_db_path", None) or os.environ.get("WEALTHPILOT_E1_DB_PATH")
    if e1_path:
        from pocs.chatgpt_skills.investment_thesis import CONSUMPTION_INSTRUCTIONS
        instructions.append(CONSUMPTION_INSTRUCTIONS)
    if weekly is not None:
        instructions.append(weekly_investment.INSTRUCTIONS)
    server_type = weekly_investment.WeeklyProtectedServer if weekly is not None else MCPServer
    if workflow is not None:
        class WorkflowProtectedServer(report_workflow.ProtectedTools, server_type):
            pass

        server_type = WorkflowProtectedServer
    manual_wealth_config = getattr(settings, "manual_wealth_config", None) if settings.real_config else None
    statements_enabled = getattr(settings, "enable_hsbc_statement", False) is True
    if statements_enabled and not manual_wealth_config:
        raise ValueError("HSBC_STATEMENT_REQUIRES_MANUAL_WEALTH_BRIDGE")
    hang_seng_enabled = getattr(settings, "enable_hang_seng_cn_statement", False) is True
    if hang_seng_enabled and not manual_wealth_config:
        raise ValueError("HANG_SENG_STATEMENT_REQUIRES_MANUAL_WEALTH_BRIDGE")
    guojin_enabled = getattr(settings, "enable_guojin_manual_update", False) is True
    if guojin_enabled and not manual_wealth_config:
        raise ValueError("GUOJIN_MANUAL_REQUIRES_MANUAL_WEALTH_BRIDGE")
    if manual_wealth_config:
        from pocs.chatgpt_skills.manual_wealth import ManualWealthProtectedTools

        enabled_request_models = ManualWealthProtectedTools.request_models
        if statements_enabled:
            from pocs.chatgpt_skills.hsbc_statement import REQUESTS
            enabled_request_models = {**enabled_request_models, **REQUESTS}
        if hang_seng_enabled:
            from pocs.chatgpt_skills.hang_seng_cn_statement import REQUESTS as HANG_SENG_REQUESTS
            enabled_request_models = {**enabled_request_models, **HANG_SENG_REQUESTS}

        if guojin_enabled:
            from pocs.chatgpt_skills.guojin_manual import REQUESTS as GUOJIN_REQUESTS
            enabled_request_models = {**enabled_request_models, **GUOJIN_REQUESTS}

        class ProtectedServer(ManualWealthProtectedTools, server_type):
            request_models = enabled_request_models

        server_type = ProtectedServer
    server = server_type("WealthPilot ChatGPT Skills", version="0.1.0", lifespan=lifespan,
                         instructions="\n\n".join(instructions))
    overview.settings = settings
    security_meta = {"securitySchemes": [{"type": "noauth"}]}  # Private Tunnel supplies access control.
    channel = os.environ.get("WEALTHPILOT_QUANT_CHAT")
    if channel in ("read","owner") and settings.real_config and not getattr(settings,"mock_database",None):
        from pocs.chatgpt_skills.quant_chat import register as register_quant
        quant_client = BusinessClient(settings)
        register_quant(server,quant_client,security_meta,writable=channel=="owner")
    if weekly is not None:
        weekly_investment.register(server, weekly, security_meta, write_enabled=weekly_writes,
                                   workflow_folder=Path(settings.real_config).parent)
    if workflow is not None:
        report_workflow.register(server, workflow, security_meta, write_enabled=workflow_writes,
                                 folder=Path(settings.real_config).parent, client=client)
    if getattr(settings, "enable_daily_wealth_report", False):
        if not settings.real_config or getattr(settings, "mock_database", None):
            raise ValueError("DAILY_WEALTH_REPORT_REQUIRES_BOUND_PORTFOLIO")
        from pocs.chatgpt_skills import daily_wealth

        daily_wealth.register(server, settings, security_meta)
    if period_performance:
        _register_investment_performance(server, client, security_meta)
    execution_plan.register(server, security_meta)
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)
    @server.tool(meta=security_meta, annotations=read,
        description="Read public market quotes for 1–20 symbols. Prefer this for simple prices and changes; do not start PEER research. Use explicit market, e.g. AAPL:US, 3690.HK, IB01:LSE, or BTCUSDT. Defaults to regular equities. Use session=current for US pre-market or after-hours; check current_session_available and the timestamp before comparing prices. BTCUSDT Spot uses rolling 24 hours. Preserve missing data, source times and freshness. No portfolio, orders or model calls.")
    def get_market_quote(symbols: Annotated[list[Annotated[str, Field(min_length=1, max_length=24)]],
                                            Field(min_length=1, max_length=20)],
                         session: Literal["regular", "current"] = "regular") -> dict:
        arguments = {"symbols": symbols}
        if session != "regular":
            arguments["session"] = session
        return client.call("get_market_quote", arguments)

    @server.tool(meta=security_meta, annotations=read,
        description=(
            "Read bounded historical OHLCV for one explicit-market symbol. For long windows (such as one-year "
            "drawdown), set count explicitly to cover the requested window. Inspect complete bars and coverage "
            "before concluding a date is missing. complete_range_verified=false alone does not prove a gap. "
            "Raw OHLC is standard; adjusted_close is additional data for eligible US daily series and does not "
            "attest strict total return or point-in-time qualification. Preserve actual period, source, session, "
            "coverage and unsupported or unavailable responses. No portfolio or trading operations."))
    def get_market_kline(symbol: Annotated[str, Field(min_length=1, max_length=24)],
                         period: Literal["1m", "5m", "15m", "30m", "60m", "1d", "1w"] = "1d",
                         count: Annotated[int, Field(ge=1, le=500, description=(
                             "Maximum bars returned, 1–500, default 100. Caps the latest bars even inside "
                             "an explicit date range. Request enough bars for the full observation window."))] = 100,
                         start: Annotated[str | None, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description=(
                             "Inclusive first trading date. Supply end too, at most 732 days later."))] = None,
                         end: Annotated[str | None, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description=(
                             "Inclusive last trading date. Supply start too; the range is still capped by count."))] = None,
                         basis: Literal["raw", "adjusted_close"] = "raw") -> dict:
        return client.call("get_market_kline", dict(symbol=symbol, period=period, count=count,
                                                    start=start, end=end, basis=basis))

    @server.tool(meta=security_meta, annotations=read, description=(
        "Read one independent Alpha Vantage data type for 1–5 explicit US-market securities. "
        "Use company_overview (empty parameters) for analyst targets, five rating categories and valuation. "
        "For earnings_estimates use horizon and limit for separate native EPS and revenue forecasts and revisions. "
        "For the next two fiscal years use annual, upcoming (default) and limit 2. Upcoming uses fiscal ends "
        "on or after the UTC query date, nearest first; ended and all read available older estimates. "
        "For income_statement, balance_sheet, cash_flow and earnings_history use period and limit "
        "(4 latest per selected fiscal period type by default, max 20). For etf_profile use holdings_limit "
        "(default 20, max 100) for highest available native weights; disclose missing ticker identities and any unrankable rows. "
        "Aggregate allocations remain provider-supplied. Report coverage lists returned fiscal ends and missing "
        "key fields; OK alone does not establish complete periods or all source fields. Reports and estimates "
        "default to both annual and quarterly. Preserve source dates, nulls, units, coverage and "
        "per-symbol failures. Cache hits preserve the original fetch time. Coverage and entitlement vary. "
        "Uses the existing external market-data allowance on cache misses; no model, professional research, "
        "account sync, portfolio write or trading. Provider observations carry no formal evidence qualification."
    ))
    def get_market_data(data_type: DataType, symbols: Symbols, parameters: Parameters | None = None) -> dict:
        try:
            query = MarketDataQuery(data_type=data_type, symbols=symbols,
                                    parameters=parameters if parameters is not None else {})
        except ValidationError:
            raise ToolError("MARKET_DATA_PARAMETERS_NOT_APPLICABLE") from None
        return client.call("get_market_data", query.model_dump())

    if consumption_config := os.environ.get("WEALTHPILOT_CONSUMPTION_MCP_BRIDGE_FILE"):
        from pocs.chatgpt_skills.consumption import register as register_consumption
        register_consumption(server, consumption_config, security_meta)
    if os.environ.get('WEALTHPILOT_POLICY_DB_PATH'):
        execution_plan.register_rebalance(server, security_meta, settings.portfolio_id)
        @server.tool(meta=security_meta,annotations=ToolAnnotations(read_only_hint=True,destructive_hint=False,open_world_hint=False),
            description='Read the same verified active Policy Bundle as original Web/PEER/Allocation. No policy writes, broker sync or orders. NOT_ACTIVE is not activation. Scope is a projection only; portfolio and private path are server-controlled. For scope=risk, read current registered assets by default. An explicit snapshot_id selects a historical U1. No prepare or snapshot is generated. ETF observation amounts are research estimates with unknown tails. Use only formal policy_hits for risk decisions. Explain structured thresholds, never redefine them. For actual execution timing retain execution_timing=true. For material company or industry events or FOMC/portfolio/structural macro risk use evidence_focus=event_risk or macro_risk without setting execution_timing unless there is also a timing question. Use scope=position or portfolio to read only policy and the same approved evidence method. Current scope=risk may use existing public valuation. Method lookup itself fetches no observations and starts no research. Follow evidence_workflow with applicable existing tools and client web search. Disclose version and evidence limits. Skip for pure quotes, holdings, balances, historic reports, or valuation without a material evidence question.')
        def get_investment_policy_context(scope: Literal['portfolio','position','risk','full']='portfolio', symbol: str | None = None,
                snapshot_id: Annotated[str, Field(pattern=r'^asset-view:v1:[1-9][0-9]{0,17}$')] | None = None,
                execution_timing: StrictBool = False, evidence_focus: EvidenceFocus | None = None) -> dict:
            include_method = execution_timing or evidence_focus is not None
            if snapshot_id is not None:
                if scope != 'risk' or symbol is not None:
                    raise ToolError('POLICY_RISK_SNAPSHOT_SCOPE_REQUIRED')
                result = client.call('get_investment_policy_context', {'scope': scope, 'snapshot_id': snapshot_id})
            else:
                from backend.services.investment_policy.runtime import context, current
                from backend.services.investment_policy.parser import PolicyError
                try:
                    if scope == 'risk' and current(settings.portfolio_id).registered_assets:
                        result = client.call('get_investment_policy_context', {'scope': scope, 'symbol': symbol})
                    else:
                        result = context(settings.portfolio_id,consumer='mcp',view=scope,symbol=symbol)
                except PolicyError:
                    if not include_method:
                        raise ToolError('POLICY_CONTEXT_UNAVAILABLE') from None
                    result = {"mode": "UNAVAILABLE", "status": "UNAVAILABLE", "policy_reference": None,
                              "reason": "POLICY_CONTEXT_UNAVAILABLE", "execution_authorized": False}
            if include_method:
                from backend.services.investment_policy.execution_timing import reference
                return {**result, 'execution_timing_method': reference(evidence_focus)}
            return result
        @server.tool(meta=security_meta,
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
            description=("Deterministic A/B simulation on one current registered portfolio and ACTIVE bundle. Omit all technical references for current analysis; supply all three original references only for explicit historical U1. Pass the returned analysis_ref to decision preview. "
                         "Amounts and fees use source currency (external salary is CNY). Transfer rate is destination "
                         "units per source unit. Refer to scenario cash as action:<prior action_id>. Settle an unsettled sale with "
                         "an APPLIED transfer of its full net lot to the same account/currency, rate 1 and fee 0. "
                         "For cross-account transfer, use IN_FLIGHT then an APPLIED arrival against that lot before buying. "
                         "Use market-qualified symbols. All proceeds and arrivals are assumptions. No model, sync, orders or policy writes."))
        def simulate_portfolio_transition(request: TransitionRequest) -> dict:
            return client.call("simulate_portfolio_transition", request.model_dump(mode="json"))
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
    # 4.3 E1 research-only store: opt-in reads; original business DB stays read-only.
    if e1_path:
        from pocs.chatgpt_skills.investment_thesis import register_read_tools
        register_read_tools(server, e1_path, settings.portfolio_id, security_meta)
    e1_writes = getattr(settings, "e1_enable_writes", False) is True
    if e1_writes:
        if not e1_path:
            raise ValueError("E1_EXPLICIT_STORE_REQUIRED_FOR_WRITES")
        from pocs.chatgpt_skills.investment_thesis import register_write_tools
        register_write_tools(server, e1_path, settings.portfolio_id, security_meta)

    from backend.services.investment_thesis.portfolio_access import (
        portfolio_capabilities, production_enabled, require_production_scope,
    )
    if e1_path and portfolio_capabilities() and settings.real_config:
        if production_enabled():
            import sqlite3
            try:
                source = json.loads(Path(settings.real_config).read_text())
                if source["portfolio_id"] != settings.portfolio_id or getattr(settings, "mock_database", None):
                    raise ValueError("E1_PORTFOLIO_SOURCE_SCOPE_MISMATCH")
                require_production_scope(source["database_path"], settings.portfolio_id,
                                         source.get("database_contract_path"))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
                # An invalid E/F binding leaves all original MCP tools intact.
                source = None
        else:
            source = settings.real_config
        if source:
            from pocs.chatgpt_skills.investment_thesis import register_portfolio_tools
            register_portfolio_tools(server, e1_path, settings.portfolio_id, security_meta, client)

    submit = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
    if prepare_config:
        from pocs.chatgpt_skills.prepare import PrepareClient
        prepare_client = PrepareClient(prepare_config)
        @server.tool(meta=security_meta,
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True),
            description="Prepare only when a new fixed view is needed and the refresh is authorized. Reuse an eligible existing snapshot_id; ordinary holdings, wealth and historical report reads do not need prepare. May read configured broker accounts and persist local snapshots through a separately authorized backend; NOT a pure read. No order capabilities. Reuse analysis_request_id for all retries; returns preparing/ready/failed/expired, snapshot_id and quality. On ready use the same snapshot_id for original read/analysis tools; do not repeatedly refresh each tool.")
        def prepare_asset_analysis(analysis_request_id: Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')]) -> PrepareResult:
            try:
                result = prepare_client.prepare(analysis_request_id)
                if result.get('state') == 'ready':
                    from app.asset_views import snapshot_number
                    snapshot_number(result.get('snapshot_id'))
                    base = getattr(settings, 'web_base_url', '')
                    if base:
                        result['web_view_url'] = base.rstrip('/')+'/#/asset-view/'+result['snapshot_id']
                return PrepareResult.model_validate(result)
            except ValueError as exc:
                raise ToolError(str(exc)) from None

    if settings.real_config and prepare_config:
        @server.tool(meta=security_meta,
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
            description="Read current activity for authorized IBKR and Tiger accounts or Binance BTCUSDT spot only. Default all supported brokers, or choose a broker. "
                "Call only for live open orders or when the user asks to include them in a what-if allocation. An optional canonical symbol filters the completed account snapshot. "
                "Use get_trade_and_sync_status for stored order/fill state, or get_trade_history for imported executions. "
                "This queries broker APIs on demand and does not sync, write, research, bind or trade. Guojin is not connected. UNAVAILABLE is unknown, not no orders. "
                "Use remaining quantities only as conditional exposure. Orders disappearing from this snapshot do not establish fills, holdings or available funds.")
        def get_open_orders(request: OpenOrdersQuery) -> OpenOrdersResult:
            try:
                return OpenOrdersResult.model_validate(prepare_client.open_orders(request.model_dump()))
            except ValueError:
                from backend.services.action.open_orders import unavailable
                return unavailable(request, "BROKER_QUERY_BRIDGE_UNAVAILABLE")

    @server.tool(meta=security_meta, annotations=ToolAnnotations(read_only_hint=True,destructive_hint=False,open_world_hint=True),
        description="Read account-scoped stock/ETF tradability evidence (YES/NO/UNKNOWN). Reuse opaque account_ref from holdings (stored snowball means IBKR); never pass raw accounts/Portfolio/credentials. With the existing protected prepare bridge, query original broker contract metadata read-only; otherwise stored identity only. Contract existence, past fills, trade=True or successful WhatIf do NOT prove account BUY permission. Missing authoritative account permission returns UNKNOWN. Fees remain UNKNOWN without a real estimate; never place/test/cancel an order or assume mutual fund subscription support.")
    def get_instrument_tradability(request: TradabilityQuery) -> TradabilityResult:
        arguments=request.model_dump()
        if getattr(settings,'prepare_config',None):
            try:
                return TradabilityResult.model_validate(prepare_client.tradability(arguments))
            except ValueError:
                result=client.call('get_instrument_tradability',arguments)
                result['issues'] = list(dict.fromkeys(
                    [v for v in result['issues'] if v != 'LIVE_ACCOUNT_QUERY_NOT_CONFIGURED']
                    + ['LIVE_ACCOUNT_QUERY_UNAVAILABLE']))
                return TradabilityResult.model_validate(result)
        return TradabilityResult.model_validate(client.call('get_instrument_tradability',arguments))

    @server.tool(meta=security_meta, annotations=read, description="Existing wealth overview contract and WealthService calculations. Preserve synthetic, integer CNY minor units and partial/unavailable warnings.")
    def get_wealth_overview(currency: Literal["CNY"] = "CNY", snapshot_id: str | None = None) -> overview.Overview:
        if snapshot_id:
            return overview.Overview.model_validate(client.call("get_wealth_overview", {"snapshot_id":snapshot_id}))
        if settings.real_config:
            return overview.get_wealth_overview(currency)
        return overview.Overview.model_validate(client.call("get_wealth_overview", {}))

    @server.tool(meta=security_meta, annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, open_world_hint=False),
        description="Use for current registered retirement assets, the three pension pillars, basic pension "
                    "personal accounts, employer/occupational annuities, personal pension funds and commercial "
                    "retirement insurance (养老资产、三大支柱、基本养老保险、企业年金、职业年金、个人养老金、商业养老险). "
                    "Returns recorded CNY cents, registration shares, coverage, dates and limitations. "
                    "Registration amounts may mix valuations and insurance premiums; report them as recorded "
                    "amounts and keep unknown coverage, vesting and insurance basis. Use get_wealth_overview "
                    "for net worth or housing provident fund. Reads stored data only, without sync, external "
                    "quotes, writes, forecasting or trades.")
    def get_retirement_overview() -> RetirementOverview:
        return RetirementOverview.model_validate(client.call("get_retirement_overview", {}))

    @server.tool(meta=security_meta, annotations=read, description="Read existing manual asset/liability detail, including excluded or linked items. CNY current_value and original currency value in major units. For event-maintained bank records, current_value may be a reference projection; stored_current_value is the confirmed registration and bank_balance identifies its quality. Current records include asset_ref, record_version and update eligibility for manual asset previews. No writes or notes/credentials.")
    def get_manual_wealth_items(kind: Literal["ASSET", "LIABILITY"] | None = None, item_id: int | None = None, snapshot_id: str | None = None) -> Details:
        return Details.model_validate(client.call("get_manual_wealth_items", dict(kind=kind, item_id=item_id, snapshot_id=snapshot_id)))

    @server.tool(meta=security_meta, annotations=read, description="Read stored investment account groups and holdings via existing Portfolio services. Returns quantities, CNY market value and P/L, original prices/currency, existing cross-account symbol weights and source dates. Optional opaque account_ref and canonical symbol filter; never raw account credentials. Not live broker balances.")
    def get_investment_details(account_ref: str | None = None, symbol: str | None = None, snapshot_id: str | None = None) -> Details:
        return Details.model_validate(client.call("get_investment_details", dict(account_ref=account_ref, symbol=symbol, snapshot_id=snapshot_id)))

    if manual_wealth_config:
        from pocs.chatgpt_skills.manual_wealth import ManualWealthClient
        from pocs.chatgpt_skills.manual_wealth import register_tools

        register_tools(server, ManualWealthClient(manual_wealth_config, settings.portfolio_id), security_meta)

    if statements_enabled:
        from pocs.chatgpt_skills.hsbc_statement import StatementClient, register_tools as register_statement_tools

        register_statement_tools(server, StatementClient(manual_wealth_config, settings.portfolio_id), security_meta)

    if hang_seng_enabled:
        from pocs.chatgpt_skills.hang_seng_cn_statement import HangSengStatementClient, register_tools

        register_tools(server, HangSengStatementClient(manual_wealth_config, settings.portfolio_id), security_meta)

    if guojin_enabled:
        from pocs.chatgpt_skills.guojin_manual import GuojinManualClient, register_tools

        register_tools(server, GuojinManualClient(manual_wealth_config, settings.portfolio_id), security_meta)

    account_sync_enabled = bool(settings.real_config and prepare_config and
                                os.environ.get("WEALTHPILOT_ACCOUNT_SYNC_ENABLED") == "1")
    if account_sync_enabled:
        @server.tool(meta=security_meta, annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True),
            description="Use the private connection to refresh exactly one configured account when the user asks to refresh, "
                        "asks for current broker data, or wants to verify a new fill. Generate a unique request_id yourself "
                        "and retain it for the same request. Reads the broker and writes the original account Run, holdings "
                        "and supported executions. No prepare, analysis snapshot, research, or orders. "
                        "For stored data use the read tools. On timeout query get_trade_and_sync_status with account_sync.request_id. "
                        "A busy result points to another active Run and did not accept this request. "
                        "Read that Run without automatically retrying the start.")
        def start_account_sync(request: AccountSyncStart) -> AccountSyncReceipt:
            try:
                return AccountSyncReceipt.model_validate(prepare_client.account_sync("/start", request.model_dump()))
            except ValidationError:
                raise ToolError("ACCOUNT_SYNC_RESULT_UNCERTAIN_QUERY_REQUEST_ID") from None
            except ValueError as exc:
                if str(exc) == "ANALYSIS_PREPARE_UNAVAILABLE":
                    raise ToolError("ACCOUNT_SYNC_RESULT_UNCERTAIN_QUERY_REQUEST_ID") from None
                raise ToolError(str(exc)) from None

    @server.tool(meta=security_meta, annotations=ToolAnnotations(read_only_hint=True,destructive_hint=False,open_world_hint=account_sync_enabled),
        description="Read stored original order/fill and asset-sync coverage. Optional order_id/batch_id/canonical symbol, or latest ten orders. Never sync or submit/cancel/retry. Only explicit account_sync.earn.refresh_quote=true may query current Binance USDT Flexible APR, with cache and rate limits. Distinguish filled from SYNC_PENDING/RUNNING/DELAYED/FAILED/UNVERIFIED/SYNCED; only SYNCED proves target coverage. UNKNOWN commission is not WhatIf fees. A later analysis needs a new prepare only if it requires a new view and refresh is authorized. Existing fixed views retain their original time. When account sync is enabled, the mutually exclusive account_sync branch reads stored account Runs and Last-good, including a specific run_id or request_id. Execution coverage comes from actual stored import evidence. For Binance USDT Flexible quote, held balance, and bounded stored rewards/subscriptions/redemptions, explicitly set account_sync.earn (optional start/end, end exclusive). It returns observation clocks and scope; never treats Earn as trading cash or investment return.")
    def get_trade_and_sync_status(request: TradeSyncMCPQuery) -> TradeSyncResult:
        if request.account_sync is not None:
            if not account_sync_enabled:
                raise ToolError("ACCOUNT_SYNC_NOT_CONFIGURED")
            try:
                result = prepare_client.account_sync("/status", request.account_sync.model_dump(mode="json"))
                return TradeSyncResult.model_validate(result)
            except ValidationError:
                raise ToolError("ACCOUNT_SYNC_UNAVAILABLE") from None
            except ValueError as exc:
                raise ToolError(str(exc)) from None
        return TradeSyncResult.model_validate(client.call("get_trade_and_sync_status",
            request.model_dump(exclude={"account_sync"})))

    @server.tool(meta=security_meta, annotations=ToolAnnotations(read_only_hint=True,destructive_hint=False,open_world_hint=False),
        description="Read imported broker execution history and deterministic moving-weighted-cost attribution. Never refresh/import or trade. Optional opaque history account_ref, canonical symbol/conid, inclusive start/exclusive end and snapshot_id. Reuse the current analysis snapshot_id; dates filter displayed facts, not reset cost basis. Actual fees may be UNKNOWN. Distinguish current broker book P&L, broker-reported realized P&L, system-calculated realized/unrealized, and holding return; missing opening/coverage/FX blocks unsupported conclusions. No portfolio TWR/MWR or synthetic dividends/interest. Returns separate account/security/currency groups and coverage evidence.")
    def get_trade_history(request: TradeHistoryQuery) -> TradeHistoryResult:
        return TradeHistoryResult.model_validate(client.call('get_trade_history',request.model_dump(mode='json')))

    @server.tool(meta=security_meta,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
        description="Prepare a clickable private WealthPilot Web trade-confirmation URL from explicit BUY/SELL parameters. Pure validation/URL generation: never creates a draft, changes data, connects to a broker or submits an order. Ask for missing required fields instead of guessing. Show the link and order summary; user opens the existing Web, edits/reviews, and finally confirms there. LIMIT needs limit_price; CONDITIONAL_LIMIT also needs trigger_price. US/HK single-order GTC only. For IB01 use the IBKR budget variant: broker=IBKR, symbol=IB01 (or IB01:LSE/IB01:UK/IB01:LSEETF), side=BUY, order_type=LIMIT, currency=USD, target_amount=the user total USD outlay cap INCLUDING fees and safety cushion, time_in_force=DAY. It opens the unified existing Web confirmation dialogs backed by the qualified LSEETF/USD/SMART ExecutionBatch; do not invent quantity or limit_price or relabel IB01 as US. Preserve all P1 data-quality warnings; do not call Mock trade tools for real requests.")
    def prepare_trade_confirmation_link(order: LinkOrder | IBKRLinkOrder) -> TradeLinkResult:
        try:
            return prepare_link(getattr(settings, "web_base_url", ""), order)
        except ValueError as error:
            raise ToolError(str(error)) from None

    def analysis_call(operation, request, *, _client=None, _identifier=None, _reserved=False):
        if not _reserved and not analysis_lock.acquire(blocking=False):
            raise ToolError("ANALYSIS_BUSY")
        worker_client = _client if _client is not None else analysis_client
        identifier, started = _identifier or run_id(), time.monotonic()
        token = request_run.set(identifier)
        final = diagnostic(identifier, "mcp_received")
        overview.record_analysis_event(settings, final)
        stage = "ipc_receive"
        try:
            try:
                value = worker_client.call(operation, request.wire_payload())
                stage = "pydantic_validation"
                overview.record_analysis_event(settings, diagnostic(identifier, stage))
                result = AnalysisResult.model_validate(value)
                final = diagnostic(identifier, "analysis_result_ready" if _reserved else "mcp_return", status=result.status,
                    category="business_unavailable" if result.status == "unavailable" else "NONE",
                    observation=result.llm_observation)
                return result
            except ToolError as error:
                detail = safe_diagnostic(getattr(error, "analysis_diagnostic", None), identifier)
                final = detail or diagnostic(identifier, stage, category="business_error", protocol=True)
                # Only an observed business analysis failure may degrade into a business result.
                # Launch/IPC/JSON/identity failures remain actual MCP errors.
                metadata = safe_metadata(getattr(error, "llm_observation", None))
                if (str(error) in SAFE_ERRORS or detail and detail["protocol_is_error"] or
                        metadata is None):
                    final["protocol_is_error"] = True
                    raise
                from datetime import datetime, timezone
                result = AnalysisResult(synthetic=bool(getattr(settings, "mock_database", None)), scenario=operation,
                    status="unavailable", issues=["ANALYSIS_WORKER_UNAVAILABLE"],
                    queried_at=datetime.now(timezone.utc).isoformat(), conclusion="专业分析未完成；未创建交易。",
                    llm_observation=metadata)
                final = diagnostic(identifier, "analyze_peer", category="business_error",
                    status="unavailable", observation=metadata)
                return result
            except ValidationError:
                final = diagnostic(identifier, stage, category="validation_failed", protocol=True,
                    observation=value.get("llm_observation") if isinstance(value, dict) else None)
                raise ToolError("ANALYSIS_RESULT_INVALID") from None
            except Exception:
                final = diagnostic(identifier, stage, category="unexpected_error", protocol=True)
                raise ToolError("BUSINESS_OPERATION_UNAVAILABLE") from None
            finally:
                try:
                    worker_client.close()
                except Exception:
                    # Cleanup is diagnostic only; do not replace an already known business/protocol result.
                    overview.record_analysis_event(settings, diagnostic(identifier, "worker_cleanup",
                        category="cleanup_failed", elapsed_ms=milliseconds(started)))
        finally:
            final["elapsed_ms"] = milliseconds(started)
            overview.record_analysis_event(settings, final)
            request_run.reset(token)
            if not _reserved:
                analysis_lock.release()

    def execute_position_job(request, identifier):
        # Never owned/closed by a streamable-HTTP request/session lifespan.
        return analysis_call("analyze_position", request, _client=BusinessClient(SimpleNamespace(**{**vars(analysis_settings), "async_l1":True})),
            _identifier=identifier, _reserved=True)

    # Production must explicitly provision a private root/quota/retention. Only
    # the existing synthetic protocol server gets a temporary test-only store.
    result_root=getattr(settings,'analysis_results_dir',None)
    result_quota=getattr(settings,'analysis_results_quota_bytes',None)
    result_retention=getattr(settings,'analysis_results_retention_seconds',None)
    if getattr(settings,'mock_database',None) and not getattr(settings,'real_config',None) and result_root is None:
        import tempfile
        result_root=tempfile.mkdtemp(prefix='wp-synthetic-position-results-')
        result_quota=128*1024*1024
        result_retention=7200
    configured=(result_root is not None,result_quota is not None,result_retention is not None)
    if any(configured) and not all(configured):
        raise ValueError('ANALYSIS_RESULTS_CONFIG_INCOMPLETE')
    from backend.services.research_evaluation import code_revision
    position_jobs = PositionJobs(execute_position_job, analysis_lock, source_revision=code_revision(),
        storage_root=result_root, quota_bytes=result_quota,
        retention_seconds=7200 if result_retention is None else result_retention,
        event=lambda value:overview.record_position_storage_event(settings,value))

    from pocs.chatgpt_skills.research_evaluation import register as register_evaluation
    register_evaluation(server, position_jobs, security_meta)

    @server.tool(meta=security_meta, annotations=ToolAnnotations(read_only_hint=False,
        destructive_hint=False, idempotent_hint=True, open_world_hint=True),
        description=("Start new single-symbol professional research only when authorized. Runs the original read-only "
            "business Worker, may request external Providers and paid models, and persists private job receipts, "
            "results and evaluation samples. No sync, prepare or trades. "
            "Generate a unique request_id (for example a UUID; 1-128 letters/digits/:/_/-). No scope prefix is required; legacy scoped IDs are also accepted. "
            "For actual timing set request.execution_timing=true. For material company or industry events or macro risks set request.evidence_focus=event_risk or macro_risk. The read-only method can be obtained separately without starting a job. Omit both for pure valuation or routine company research. "
            "Keep the EXACT ID and identical request parameters when retrying a lost start response; it returns the existing job. "
            "Same ID with changed parameters is rejected across processes. request_scope is informational only. Receipts are durable in the configured private store: across restart the same ID never restarts accepted work. Never automatically re-submit after restart or unknown/expired job; only an explicit new user research request authorizes new work. "
            "Supply the same original AnalysisRequest (question, optional symbol/history/snapshot). No snapshot is required for normal LI research. "
            "Preserve user's current holding/reduction/exit intent and explicit review date in question/history; optional research_context carries only user research assumptions (objective, review_date, reference_quantity, tranche_fractions, historical_price_bands, conditional_valuation), never verified holdings or confirmed allocation. Conditional valuation requires explicit complete user research hypotheses; do not invent missing assumptions or ask the user to construct JSON. "
            "Save returned job_id and query get_position_analysis_result; do not call sync analyze_position or start again while waiting. "
            "One analysis at a time; busy/capacity errors do not start work. Results use versioned report delivery plus a private full artifact; completed jobs survive restart. Interrupted jobs never automatically resume. Retention is operator configured; expired receipts never authorize new work."))
    def start_position_analysis(request_id: Annotated[str, Field(min_length=1, max_length=128,
            pattern=r"^[A-Za-z0-9:_-]+$")], request: AnalysisRequest) -> PositionAnalysisJob:
        return position_jobs.start(request_id, request)

    # Result retrieval never starts work; private receipt/sample reconciliation is disclosed below.
    @server.tool(meta=security_meta, annotations=ToolAnnotations(read_only_hint=True,
        destructive_hint=False, idempotent_hint=True, open_world_hint=False),
        description="Quickly read the SAME opaque job_id returned by start_position_analysis. Get may reconcile the same private job receipt and recover its evaluation sample. No model, Provider, Worker launch or PEER execution on get. Running: wait about 15 seconds between queries; no busy polling or new start ID. Completed: display result.conclusion as the main server-written report, including its limits. For pure report reads, present the saved result and its method version without extra evidence calls. When completing an active timing, material event or macro analysis, reuse its current result.scope.execution_timing_method when available. Otherwise read the current approved method via get_investment_policy_context with execution_timing=true or evidence_focus. Follow the applicable evidence_workflow and attribute new evidence separately with its limitations. Do not restart research to retrieve the method or rewrite the historical report. Preserve the fiscal period, disclosure and evidence timestamps separately. Keep external supplements separately attributed and preserve stored holding, snapshot qualification, research intent and policy distinctions. Do not dump or paraphrase diagnostic JSON in the main reply. Use view=audit only when asked for citation mapping or technical receipts; it returns the original qualified conclusion and machine evidence in the same report schema; artifact metadata identifies the complete private wealthpilot.analysis.v1 result without exposing paths. Preserve report/full_artifact distinctions and original queried_at; this is NOT refreshed market data or new trading qualification. Respect partial/unavailable and original qualification/trading restrictions. Unknown/expired/restarted: disclose unavailable, never automatically re-run. Reports expire at configured retention; private artifacts and idempotency tombstones remain. Queries never start work. For an authorized evaluation, query_research_evaluations(job_id) reads the private sample and rubric; saving an AI initial evaluation requires separate user authorization. Evaluate actual content; report absence is N/R. Client draft submission never proves final user-visible delivery.")
    def get_position_analysis_result(job_id: Annotated[str, Field(min_length=32, max_length=64,
            pattern=r"^[A-Za-z0-9_-]+$")], view: Literal['reader', 'audit'] = 'reader') -> PositionAnalysisJob:
        return position_jobs.get(job_id, view=view)

    @server.tool(meta=security_meta, annotations=read, description="Synchronous compatibility only. A new request may use external Providers and paid models without a durable async job. For ChatGPT long single-symbol research use start_position_analysis + get_position_analysis_result to avoid the 120-second tunnel deadline. Do not use this as a fallback while a job is running. Single-symbol professional decision via existing PositionDecision/position_single PEER, rules, signals, research and new-entry logic. Supply user's question, optional symbol and relevant history. Pass target_versions and scenario_legs in request; bind each scenario to the same snapshot_id. Client claimed target confirmation is an assumption unless server evidence verifies it. Returns original conclusion/evidence/quality. Set request.execution_timing=true for execution timing or request.evidence_focus for material event or macro risk. No trades. Ask for clarification when needed; fallback/unavailable is not a valid recommendation.")
    def analyze_position(request: AnalysisRequest) -> AnalysisResult:
        return analysis_call("analyze_position", request)

    @server.tool(meta=security_meta, annotations=read, description="Run a new portfolio review via original PortfolioReview/AssetAllocation PEER and AllocationService. May use external Providers and paid models. Reuse an eligible existing snapshot_id; this tool does not refresh accounts or prepare a view. Pass target_versions and scenario_legs in request with one snapshot_id; client claimed target confirmation alone is unverified. Weights refer to investment holdings, NOT full personal wealth. No sector inference without evidence. Preserve partial/failed sources. For execution timing set request.execution_timing=true after establishing policy need and budget. For material events or portfolio macro risk set request.evidence_focus=event_risk or macro_risk. Follow the returned evidence_workflow for the applicable question. Use the read-only policy context directly if you only need the method. Omit both for ordinary reviews without those questions. No trades.")
    def review_portfolio(request: AnalysisRequest) -> AnalysisResult:
        return analysis_call("review_portfolio", request)

    @server.tool(meta=security_meta, annotations=read, description="Run a new analysis of CURRENT holdings P&L and contributors via original PerformanceAnalysis PEER. May use paid models and external evidence Providers. Uses existing holdings or the supplied eligible snapshot_id; does not prepare or refresh accounts. NOT period returns, TWR/MWR, realized P&L or historical trade attribution. Explicit source dates/quality/scope; never fabricate returns. No trades.")
    def analyze_performance(request: AnalysisRequest) -> AnalysisResult:
        return analysis_call("analyze_performance", request)

    if getattr(settings, 's3_archive_root', None):
        from pocs.chatgpt_skills.company_pool import register_pool_tools
        pool_settings = SimpleNamespace(**vars(analysis_settings), phase2_market_client=client)
        register_pool_tools(server, pool_settings, analysis_lock, security_meta, BusinessClient)

    # Real production: P1 + pure P2 URL + three analysis reads.
    # The original Mock workflow stays available to isolated automated tests.
    if settings.real_config:
        return server

    @server.tool(meta=security_meta, annotations=write, description="Persist a pending ActionDraft from explicit user order parameters; no broker submission. ChatGPT extracts parameters using this schema, without additional server LLM. Reuse the same request_id for retries; changed order needs a new ID. Return complete preview and existing risk warnings; show them to the user and wait.")
    def create_trade_draft(instruction: str, request_id: Annotated[str, Field(min_length=1, max_length=36)], order: ExplicitOrder) -> TradeResult:
        return TradeResult.model_validate(client.call("create_trade_draft", dict(instruction=instruction, request_id=request_id, order=order.model_dump(mode="json"))))

    @server.tool(meta=security_meta, annotations=read, description="Read full pending order preview and current original risk checks. Show symbol/side/quantity/type/prices/currency/GTC/broker/scope/fees-not-estimated, risk warnings and preview_hash. No execution.")
    def get_trade_preview(draft_id: str) -> TradeResult:
        return TradeResult.model_validate(client.call("get_trade_preview", dict(draft_id=draft_id)))

    @server.tool(meta=security_meta, annotations=submit, description="Consequential write: only after showing this exact preview and receiving a new explicit human confirmation in ChatGPT, pass confirmed=true and preview_hash. Preserve original risk_confirmation text when required. Calls original confirm_draft and OrderManager.place_order. This iteration exposes only an isolated Mock broker; do not claim real submission. Duplicate confirmations return the existing attempt; unknown is not retryable.")
    def confirm_trade(draft_id: str, preview_hash: str, confirmed: bool, risk_confirmation: str = "") -> TradeResult:
        return TradeResult.model_validate(client.call("confirm_trade", dict(draft_id=draft_id, preview_hash=preview_hash, confirmed=confirmed, risk_confirmation=risk_confirmation)))

    @server.tool(meta=security_meta, annotations=write, description="Refresh broker-authoritative order state through original OrderManager.sync_order_status; persists state/fills/audit, so NOT a read-only tool. No order submission or automatic retry. Preserve pending/partial/rejected/unknown states. Mock results are synthetic.")
    def get_trade_order_status(draft_id: str) -> TradeResult:
        return TradeResult.model_validate(client.call("get_trade_order_status", dict(draft_id=draft_id)))
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8810)
    parser.add_argument('--analysis-results-dir', help='Explicit private durable L1 store (0700), outside Git')
    parser.add_argument('--analysis-results-quota-bytes', type=int, help='Explicit private L1 disk quota; no automatic cleanup')
    parser.add_argument('--analysis-results-retention-seconds', type=float, help='Explicit report retention; tombstones/full artifacts are not automatically deleted')
    parser.add_argument("--events", help="Optional private metadata-only completion ledger, outside Git")
    parser.add_argument("--business-python", required=True)
    parser.add_argument("--real-config")
    parser.add_argument("--access-evidence")
    parser.add_argument("--analysis-working-directory", help="Reuse the existing complete Web working directory for relative knowledge/rules assets")
    parser.add_argument("--analysis-business-python", help="Reuse the existing complete Web business Python for PEER dependencies")
    parser.add_argument("--analysis-env-file", help="Existing local runtime JSON; only original analysis provider settings are read")
    parser.add_argument("--enable-daily-wealth-report", action="store_true",
                        help="Expose the existing private Daily Wealth Report archive for read only access")
    parser.add_argument("--enable-hsbc-statement", action="store_true", help="Enable HSBC statement tools on the existing private manual wealth bridge")
    parser.add_argument("--enable-guojin-manual-update", action="store_true",
                        help="Enable the private Guojin manual preview/commit bridge.")
    parser.add_argument("--enable-hang-seng-cn-statement", action="store_true",
                        help="Enable Hang Seng China statement tools on the existing private manual wealth bridge")
    parser.add_argument("--manual-wealth-config", help="Opt-in private loopback config with a dedicated manual wealth update token")
    parser.add_argument("--prepare-config", help="Opt-in private loopback prepare URL/token-file configuration; seven existing tools stay read-only")
    parser.add_argument("--e1-db-path", help="4.3 opt-in private research store; read-only unless separately enabled, no creation or business writes")
    parser.add_argument("--e1-enable-writes", action="store_true", help="Separately authorized E1 preview/confirmed research save ONLY; default off; never enables business/trading writes")
    parser.add_argument("--s3-archive-root", help="Opt-in private S3 research archive and three company-pool tools; no account writes")
    parser.add_argument("--s3-source-root", help="Operator-only frozen source manifest directory; original clocks and qualification remain")
    parser.add_argument("--s3-reuse-sources", help="Operator-only public raw-source seed for original capture Owner")
    parser.add_argument("--mock-database")
    parser.add_argument("--portfolio-id", type=int, default=1)
    parser.add_argument("--web-base-url", default=os.environ.get("WEALTHPILOT_WEB_BASE_URL", ""))
    args = parser.parse_args()

    overview.validate_real_access(args, parser)
    if not args.real_config and not args.mock_database:
        parser.error("an explicit synthetic fixture or reviewed read configuration is required")
    # Real reads and Mock writes intentionally use different business processes/configurations.
    if args.real_config and args.mock_database:
        parser.error("use separate endpoint processes for real reads and mock trade fixtures")
    create_server(args).run(transport="streamable-http", host="127.0.0.1", port=args.port,
        json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*"]))


if __name__ == "__main__":
    main()
