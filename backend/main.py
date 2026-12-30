# M1.2: LangGraph DecisionState 已定义，见 backend/graph/decision_graph.py
# M1.3: 将迁移 run_chat_stream 到 StateGraph
"""
WealthPilot — FastAPI 入口

启动方式：
    uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000
"""

import os as _os
from backend.core.env import load_project_environment
# 显式指定 .env 路径，避免从 worktree 等非项目根目录启动时找不到
_project_root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
load_project_environment(_os.path.join(_project_root, ".env"))

from backend.core.config import settings as _settings
print(
    "[startup] Tiger credentials: "
    + ("loaded" if _settings.tiger_credentials_loaded else "missing"),
    flush=True,
)

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.state import startup
from backend.api import portfolio, discipline, research, decision, tasks, profile, allocation
from backend.api import conversations as conversations_api
from backend.api import broker_sync as broker_sync_api
from backend.api import asset_analysis as asset_analysis_api
from backend.api import action as action_api
from backend.api import knowledge as knowledge_api
from backend.api import philosophy as philosophy_api
from backend.api import execution_plan as execution_plan_api
from backend.api import execution_batch as execution_batch_api
from backend.api import consumption as consumption_api
from backend.api import consumption_mcp as consumption_mcp_api
from backend.api import wealth as wealth_api


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 初始化数据库 + 确保默认 portfolio 存在
    startup()

    from backend.core.demo_mode import PUBLIC_DEMO_MODE as _DEMO

    if _DEMO:
        print("[lifespan] PUBLIC_DEMO_MODE=True — 跳过 broker/scheduler/poller 初始化")
        # 种子数据加载
        from backend.services.demo_seed_loader import (
            load_seed_positions_if_empty, load_seed_profile_if_empty,
            load_seed_liability_if_empty, load_seed_research_docs_if_empty,
        )
        seed_count = load_seed_positions_if_empty()
        if seed_count > 0:
            print(f"[lifespan] 导入 {seed_count} 条种子持仓")
        if load_seed_profile_if_empty():
            print("[lifespan] 导入演示用户画像")
        if load_seed_liability_if_empty():
            print("[lifespan] 导入演示负债")
        if load_seed_research_docs_if_empty():
            print("[lifespan] 导入演示已导入资料")
        yield
        return

    # v3.4 M3: Broker Adapter 初始化(通过 BROKER_MODE 环境变量切换)
    _broker_mode = _os.getenv("BROKER_MODE", "mock")
    if _broker_mode == "mock":
        from backend.services.action.brokers.mock import get_mock_adapter
        get_mock_adapter()
    else:
        # tiger.paper / tiger.live — 工厂函数按需创建,不需要全局单例
        pass

    # v3.4 M3: 孤儿订单启动扫描 + 轮询 worker
    from backend.services.action.order_poller import OrderPoller, scan_orphan_orders
    from backend.services.action.brokers.factory import get_broker_adapter
    from app.state import get_session

    def _get_adapter():
        # 复用 action.py 的 adapter 单例（避免 IBKR client_id 冲突）
        from backend.api.action import _get_adapter as _action_get_adapter
        return _action_get_adapter()

    def _order_adapter(broker):
        return action_api._get_ibkr_adapter() if broker == "ibkr" else _get_adapter()

    orphan_count = scan_orphan_orders(get_session, _get_adapter, _order_adapter)
    if orphan_count:
        print(f"[lifespan] 发现并处理 {orphan_count} 笔孤儿订单")

    order_poller = OrderPoller(
        get_session=get_session,
        get_broker_adapter=_get_adapter,
        get_broker_adapter_for_order=lambda broker: (
            action_api._get_ibkr_adapter() if broker == "ibkr" else _get_adapter()
        ),
        sync_fills=lambda: broker_sync_api._executor().sync_fills(),
    )
    await order_poller.start()

    # APScheduler: 每天北京时间 22:00 自动同步券商持仓
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger
    import pytz

    scheduler = AsyncIOScheduler(timezone=pytz.timezone("Asia/Shanghai"))
    if _os.environ.get("WEALTHPILOT_CONSUMPTION_SYNC_CONFIG"):
        from backend.services.consumption.gmail_sync import SyncRuntime, register_scheduler
        try:
            consumption_runtime = SyncRuntime.configured()
            register_scheduler(scheduler, consumption_runtime)
            from backend.services.consumption.recurring_rent import register_rent_scheduler
            try:
                register_rent_scheduler(scheduler, consumption_runtime)
            except (ValueError, OSError, KeyError, TypeError):
                print("[scheduler] fixed rent configuration unavailable", flush=True)
        except (ValueError, OSError, KeyError, TypeError):
            print("[scheduler] consumption Gmail sync configuration unavailable", flush=True)
    if _os.environ.get("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE"):
        # Reuse the existing lifecycle/scheduler for private task-input expiry.
        # No broker I/O, no new worker/queue and no cleanup of unrelated files.
        from app.asset_views import cleanup, cache_root
        cleanup(cache_root())
        scheduler.add_job(lambda: cleanup(cache_root()), "interval", minutes=5,
                          id="expire_analysis_inputs", replace_existing=True)
    scheduler.add_job(
        # Guojin's obsolete MiniQMT pull is retired. Native export generation
        # is explicitly decoupled; no GUI schedule is enabled by this release.
        lambda: [broker_sync_api._run_sync(b, "cron") for b in ["tiger", "futu", "snowball"] + (["binance"] if "binance" in {b.strip() for b in _os.environ.get("WEALTHPILOT_ENABLED_SYNC_BROKERS", "").split(",")} else [])],
        trigger=CronTrigger(hour=22, minute=0),
        id="daily_broker_sync",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    if _settings.ibkr_account and not _settings.snowball_account:
        from backend.services.broker_sync.snowball.midnight import register_scheduler as register_ibkr_midnight
        from backend.services.broker_sync.snowball.flex_retry import register_scheduler as register_flex_retry
        register_ibkr_midnight(scheduler, broker_sync_api._executor)
        register_flex_retry(scheduler, broker_sync_api._executor)
        print("[scheduler] ibkr_midnight_boundary_sync registered (00:00 Asia/Shanghai)", flush=True)
    # M6: 触发评估循环(盘中每 15 分钟)
    from apscheduler.triggers.interval import IntervalTrigger

    def _run_trigger_evaluation():
        from app.database import get_session as _gs
        from backend.services.execution_plan.trigger_evaluator import (
            evaluate_triggers, backfill_missed_triggers, get_last_scan_time,
        )
        from datetime import datetime, timezone
        session = _gs()
        try:
            last_scan = get_last_scan_time()
            now = datetime.now(timezone.utc)
            if last_scan and (now - last_scan).total_seconds() > 900 + 60:
                bf = backfill_missed_triggers(session, since=last_scan, now=now)
                if bf["armed"] > 0 or bf["failed_fetch"] > 0:
                    print(f"[trigger] 补扫完成: {bf}", flush=True)
                session.commit()

            result = evaluate_triggers(session, now=now)
            if result["armed"] > 0 or result["skipped_interval"] > 0:
                print(f"[trigger] 评估完成: {result}", flush=True)
            session.commit()
        except Exception as e:
            session.rollback()
            print(f"[trigger] 评估异常: {e}", flush=True)
        finally:
            session.close()

    scheduler.add_job(
        _run_trigger_evaluation,
        trigger=IntervalTrigger(minutes=15),
        id="trigger_evaluation",
        replace_existing=True,
        misfire_grace_time=900,
    )

    from app.fx_service import configured_daily_path, refresh_configured_rates
    if configured_daily_path() is not None:
        scheduler.add_job(refresh_configured_rates, trigger=CronTrigger(hour=8, minute=0, timezone="Asia/Shanghai"),
                          id="daily_fx_refresh", replace_existing=True, max_instances=1, coalesce=True)
    if _os.environ.get("GUOJIN_NATIVE_CONFIG") and _os.environ.get("WEALTHPILOT_SQLITE_CONTRACT"):
        from backend.services.broker_sync.guojin.manual_management import refresh as refresh_guojin_manual
        scheduler.add_job(refresh_guojin_manual, trigger=CronTrigger(hour=18, minute=10, timezone="Asia/Shanghai"),
                          id="guojin_manual_market_valuation", replace_existing=True, max_instances=1, coalesce=True)
    from backend.services.portfolio_history.daily_state import register_scheduler as register_daily_asset_state
    from app.database import DB_PATH
    if daily_state_contract := _os.environ.get("WEALTHPILOT_SQLITE_CONTRACT"):
        from backend.services.daily_wealth.service import bind_capture
        try:
            wealth_capture = bind_capture(DB_PATH, daily_state_contract)
        except (OSError, ValueError):
            wealth_capture = None
            print("[scheduler] daily wealth archive gate unavailable", flush=True)
        register_daily_asset_state(scheduler, DB_PATH, daily_state_contract,
                                   wealth_report_capture=wealth_capture)
        from backend.services.portfolio_history.weekly_job import register_scheduler as register_weekly
        register_weekly(scheduler, DB_PATH, daily_state_contract)
        from backend.services.weekly_investment.daily_report_job import register_scheduler as register_daily_html
        register_daily_html(scheduler, DB_PATH, daily_state_contract)
        from app.state import portfolio_id as m6_portfolio_id
        from backend.services.action.m6_signal_job import register_scheduler as register_m6_signal
        register_m6_signal(scheduler, get_session, m6_portfolio_id)
        from backend.services.action.m6_execution_job import register_scheduler as register_m6_execution
        register_m6_execution(scheduler, get_session, m6_portfolio_id)
        if _os.environ.get("WEALTHPILOT_S2_SCHEDULER_ENABLED") == "1":
            from backend.services.action.s2_manual_host import install_private_host
            installed = install_private_host(app, get_session, m6_portfolio_id, enabled=True)
            from backend.services.action.s2_scheduler import register_host_scheduler
            if installed:
                from backend.services.action.s2_observation import register_observation
                register_observation(scheduler, inspect=None)
            register_host_scheduler(scheduler, getattr(app.state, "s2_private_runtime", None))
        elif _os.environ.get("WEALTHPILOT_S2_OBSERVE_ONLY") == "1":
            from backend.services.action.s2_observation import register_observation
            from backend.services.action.s2_host import bind_observation
            register_observation(scheduler, inspect=bind_observation(app, m6_portfolio_id, factory=get_session))
        print("[scheduler] daily_portfolio_asset_state registered (00:10 Asia/Shanghai, gated)", flush=True)
    if _os.environ.get("WEALTHPILOT_QUANT_OPS_DIR") and daily_state_contract:
        from backend.services.action.quant_review import register_monthly
        register_monthly(scheduler, m6_portfolio_id)
        from backend.services.action.quant_ops import register_receipt
        register_receipt(scheduler, m6_portfolio_id)
    scheduler.start()
    print("[scheduler] 定时同步(22:00) + 触发评估(每15分钟) 已启动")

    yield

    # shutdown
    await order_poller.stop()

    scheduler.shutdown()
    print("[scheduler] 定时同步已停止")

    if action_api._cached_adapter is not None:
        action_api._cached_adapter.shutdown()

    if _broker_mode == "mock":
        from backend.services.action.brokers.mock import shutdown_mock_adapter
        shutdown_mock_adapter()


app = FastAPI(
    title="WealthPilot API",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS：允许本地前端开发服务器 + 单端口部署访问
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173",
                   "http://localhost:8000", "http://127.0.0.1:8000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# PUBLIC_DEMO_MODE 中间件：密码门 + action 路由拦截
from backend.core.demo_mode import PUBLIC_DEMO_MODE
if PUBLIC_DEMO_MODE:
    from backend.core.demo_middleware import DemoMiddleware
    app.add_middleware(DemoMiddleware)

# 路由注册
app.include_router(portfolio.router, prefix="/api/portfolio", tags=["portfolio"])
app.include_router(discipline.router, prefix="/api/discipline", tags=["discipline"])
app.include_router(research.router,   prefix="/api/research",   tags=["research"])
app.include_router(decision.router,   prefix="/api/decision",   tags=["decision"])
app.include_router(tasks.router,      prefix="/api/tasks",      tags=["tasks"])
app.include_router(profile.router,    prefix="/api/profile",    tags=["profile"])
app.include_router(allocation.router, prefix="/api/allocation", tags=["allocation"])
app.include_router(conversations_api.router, prefix="/api/conversations", tags=["conversations"])
app.include_router(broker_sync_api.router, prefix="/api/broker-sync", tags=["broker-sync"])
app.include_router(asset_analysis_api.router, prefix="/api/asset-analysis", tags=["asset-analysis"])
app.include_router(action_api.router, prefix="/api/action", tags=["action"])
app.include_router(knowledge_api.router, prefix="/api/knowledge", tags=["knowledge"])
app.include_router(philosophy_api.router, prefix="/api/philosophy", tags=["philosophy"])
app.include_router(execution_plan_api.router, prefix="/api/execution-plan", tags=["execution-plan"])
app.include_router(
    execution_batch_api.router,
    prefix="/api/execution-batches",
    tags=["execution-batches"],
)
app.include_router(consumption_api.router, prefix="/api/consumption", tags=["consumption"])
app.include_router(consumption_mcp_api.router, prefix="/api/internal/consumption", include_in_schema=False)
app.include_router(wealth_api.router, prefix="/api/wealth", tags=["wealth"])
from backend.api import report_download
app.include_router(report_download.router, prefix="/api/report-workflow", include_in_schema=False)

# Demo API
from backend.api import demo as demo_api
app.include_router(demo_api.router, prefix="/api/demo", tags=["demo"])


@app.get("/api/health")
def health():
    return {"status": "ok"}


# PUBLIC_DEMO_MODE: FastAPI 直接托管前端构建产物（单端口部署）
if PUBLIC_DEMO_MODE:
    import pathlib
    from starlette.responses import FileResponse
    from starlette.staticfiles import StaticFiles

    _FRONTEND_DIST = pathlib.Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if _FRONTEND_DIST.is_dir():
        # 静态资源（JS/CSS/图片等）
        app.mount("/assets", StaticFiles(directory=str(_FRONTEND_DIST / "assets")), name="static-assets")

        # SPA fallback: 非 /api 路径的 GET 请求返回 index.html
        @app.get("/{full_path:path}")
        async def _spa_fallback(full_path: str):
            # 尝试返回 dist 下的静态文件（favicon.ico 等根目录文件）
            file_path = _FRONTEND_DIST / full_path
            if full_path and file_path.is_file():
                return FileResponse(str(file_path))
            return FileResponse(str(_FRONTEND_DIST / "index.html"))
