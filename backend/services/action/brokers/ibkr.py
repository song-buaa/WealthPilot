"""
WealthPilot v3.10 IBKRBrokerAdapter — Interactive Brokers BrokerAdapter 实现。

将 ib_async 2.x 封装为 v3.2 BrokerAdapter 接口契约。
OrderManager 通过依赖注入使用本适配器，不感知 IB 细节。

M1: 骨架 + Gateway 连接 + 四闸门 + orderRef + 基础状态映射
M2: Inactive 二义性分流 + permId 收口 + orderRef 幂等反查
     + 异常透传契约补全 + not_found 重试

事件循环隔离方案:
    ib_async 基于 asyncio，与 FastAPI 主事件循环共存会冲突。
    本 adapter 在独立后台线程中创建独立事件循环，所有 IB 调用
    通过 run_coroutine_threadsafe 发到该循环执行。对外接口是同步的，
    与 tiger adapter 一致。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
import os
import threading
import time
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import Optional

from backend.services.action.brokers.base import (
    BrokerAdapter,
    OrderRequest,
    OrderStatusUpdate,
    IBKR_TRADABILITY_QUERY_SECONDS,
)

from backend.services.action.brokers import ibkr_diagnostics as diagnostic

logger = logging.getLogger(__name__)

# ── 安全配置 ─────────────────────────────────────────────────
ENABLE_IBKR_LIVE_TRADING = (
    os.getenv("ENABLE_IBKR_LIVE_TRADING", "false").lower() == "true"
)
IBKR_READ_ONLY_MODE = (
    os.getenv("IBKR_READ_ONLY_MODE", "true").lower() == "true"
)

# 账户前缀校验（闸门 1）
# Paper: "DU" 前缀（实测 DUQ629797）
# Live: 默认 "U"（个人实盘）。FA 子账户 "F"、机构 "I" 等需用户确认后扩展。
# 待用户用真实 live 账户号确认后可调整此元组。
IBKR_PAPER_PREFIX = "DU"
IBKR_LIVE_ACCOUNT_PREFIXES = tuple(
    os.getenv("IBKR_LIVE_ACCOUNT_PREFIXES", "U").split(",")
)

# ── 业务常量 ─────────────────────────────────────────────────
SUPPORTED_MARKETS = {"US", "HK"}
MARKET_TO_EXCHANGE = {"US": "SMART", "HK": "SEHK"}
MARKET_TO_CURRENCY = {"US": "USD", "HK": "HKD"}

# IB OrderStatus → v3.2 状态字符串
# Inactive 不在此表，走 _map_inactive 二义性分流（同 tiger 的 _map_expired）
IB_TO_V32_STATUS = {
    "ApiPending": "submitted_to_broker",
    "PendingSubmit": "submitted_to_broker",
    "PreSubmitted": "broker_pending",
    "Submitted": "broker_pending",
    "PendingCancel": "broker_pending",  # 不提前判 cancelled
    "Filled": "filled",
    "Cancelled": "cancelled",
    "ApiCancelled": "cancelled",
}

# ── Inactive 二义性: 拒单类 errorCode ──────────────────────
# 纪律: 此表只收录真实观测到的拒单码（探针/真实回报证据）。
#        新增任何码前必须有实测证据，不得照文档或印象添加。
# 来源: M2.5 开市探针实测（docs/v3.10/m2_5_probe_open_result.md）
# 排除: 202 是正常撤单确认，明确不在此表中。
REJECTED_ERROR_CODES = {
    200,  # No security definition found — 无效合约（探针 2a: 直接 Cancelled）
    201,  # Order rejected — 保证金不足等（探针 2b: 进 Inactive，errorCode 经 error callback 异步到达）
}

# 拒单类关键词（errorCode=0 时 fallback 看 message）
REJECTED_KEYWORDS = ["rejected", "insufficient", "buying power", "margin",
                     "not available", "not permissioned", "invalid"]

# permId 回填等待配置
PERM_ID_WAIT_SECONDS = 2.0
PERM_ID_POLL_INTERVAL = 0.1
BROKER_ACK_WAIT_SECONDS = 3.0
BROKER_ACK_POLL_INTERVAL = 0.1
BROKER_ACK_PENDING_STATUSES = {"", "ApiPending", "PendingSubmit"}

# not_found 重试配置
NOT_FOUND_MAX_RETRIES = 2
NOT_FOUND_RETRY_DELAYS = [1, 2]  # 指数退避秒数


# ── 自定义异常 ────────────────────────────────────────────────

class IBKRAccountIdentityError(RuntimeError):
    """Managed accounts contradict the configured IBKR owner."""


def _validate_account_prefix(account_id: str, context: str = "") -> None:
    """闸门 1 正向校验：账户类型必须与连接意图一致。

    - paper (ENABLE=false): 必须 DU 开头
    - live  (ENABLE=true):  必须匹配 IBKR_LIVE_ACCOUNT_PREFIXES（默认 U），且不能 DU 开头
    - live read-only (READ_ONLY=true, ENABLE=false): 可连接已验证的 live 前缀；
      下单与撤单会被本地硬拒绝
    - 空/None 一律拒绝

    Raises:
        AssertionError（沿用原有异常类型，OrderManager 不特殊处理）
    """
    if not account_id or not account_id.strip():
        raise AssertionError(
            f"[闸门1 {context}] 账户为空，拒绝连接。"
        )

    masked = f"***{account_id[-4:]}" if len(account_id) > 4 else account_id

    is_live_account = any(
        account_id.startswith(prefix) for prefix in IBKR_LIVE_ACCOUNT_PREFIXES
    )
    if IBKR_READ_ONLY_MODE and not ENABLE_IBKR_LIVE_TRADING and is_live_account:
        return

    if ENABLE_IBKR_LIVE_TRADING:
        # live 模式：必须匹配 live 前缀，且不能是 paper (DU)
        if account_id.startswith(IBKR_PAPER_PREFIX):
            raise AssertionError(
                f"[闸门1 {context}] 实盘模式(ENABLE_IBKR_LIVE_TRADING=true)，"
                f"但账户 {masked} 以 {IBKR_PAPER_PREFIX} 开头（Paper 账户）。"
                f"请配置实盘账户或关闭实盘开关。"
            )
        if not is_live_account:
            raise AssertionError(
                f"[闸门1 {context}] 实盘模式(ENABLE_IBKR_LIVE_TRADING=true)，"
                f"但账户 {masked} 前缀不在允许列表 {IBKR_LIVE_ACCOUNT_PREFIXES} 中。"
                f"如为 FA/机构账户，请设 IBKR_LIVE_ACCOUNT_PREFIXES 环境变量。"
            )
    else:
        # paper 模式：必须 DU 开头
        if not account_id.startswith(IBKR_PAPER_PREFIX):
            raise AssertionError(
                f"[闸门1 {context}] Paper 模式(ENABLE_IBKR_LIVE_TRADING=false)，"
                f"但账户 {masked} 不以 {IBKR_PAPER_PREFIX} 开头。"
                f"模拟盘账号以 DU 开头。"
            )


def _is_live_read_only_account(account_id: str) -> bool:
    """只读验收允许 Live 连接，但绝不允许交易 mutation。"""
    return (
        IBKR_READ_ONLY_MODE
        and any(account_id.startswith(prefix) for prefix in IBKR_LIVE_ACCOUNT_PREFIXES)
    )


class OrphanOrderError(ConnectionError):
    """订单在 IB 端 not_found，本地可能有脏数据。

    继承自 ConnectionError，使 OrderManager 既有的
    ``except (ConnectionError, TimeoutError)`` 能兜住此异常。
    """


class IBKRBrokerAdapter(BrokerAdapter):
    """Interactive Brokers BrokerAdapter 实现。"""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 4002,
        client_id: int = 1,
        account_id: str = "",
        timeout: float = 10.0,
    ):
        self._host = host
        self._port = port
        self._client_id = client_id
        self._account_id = account_id  # 可能为空，连接后从 managedAccounts() 取
        self._timeout = timeout
        self._account_verified = False  # 闸门 1 延迟到连接后校验

        # ── 闸门 1 预检: 构造时若已知 account_id → 正向校验前缀
        if account_id:
            _validate_account_prefix(account_id, "构造时预检")

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ib = None
        self._connected = False
        self._connection_guard = threading.Lock()
        self._connection_task: asyncio.Task | None = None
        self._execution_read_lock: asyncio.Lock | None = None
        self._closing = False
        self._shutdown_complete = threading.Event()
        self._active_calls: set[asyncio.Task] = set()

        # M2.5: error callback 抓取的 errorCode 映射
        # key: orderId (int), value: {"errorCode": int, "errorString": str}
        # 线程安全: errorEvent 在 ib_async 的事件循环线程中触发，
        # _map_inactive 在调用线程中读取。dict 的单次赋值在 CPython 下是原子的，
        # 且写入发生在读取之前（error callback 先于 status 查询），无需额外锁。
        self._error_codes: dict[int, dict] = {}
        self._open_order_evidence: dict[int, list[dict]] = {}
        self._submitted_order_ids: set[int] = set()
        self._open_order_sync_lock: asyncio.Lock | None = None
        self._cash_snapshot_lock: asyncio.Lock | None = None

    def _run_on_loop(self, operation, *, timeout: float | None = None,
                     _during_shutdown: bool = False):
        """Run on the original loop; admission is atomic with shutdown.

        Only enqueue while holding the lifecycle lock. All waits and SDK I/O
        happen after releasing it. Shutdown owns cancellation of admitted calls.
        """
        call_timeout = timeout if timeout is not None else self._timeout

        async def invoke():
            task = asyncio.current_task()
            if not _during_shutdown:
                self._active_calls.add(task)
            try:
                if self._closing and not _during_shutdown:
                    raise ConnectionError("IBKR_ADAPTER_SHUTDOWN")
                result = operation()
                if inspect.isawaitable(result):
                    return await asyncio.wait_for(result, timeout=call_timeout)
                return result
            finally:
                self._active_calls.discard(task)

        with self._connection_guard:
            if self._closing and not _during_shutdown:
                raise ConnectionError("IBKR_ADAPTER_SHUTDOWN")
            if self._loop is None or not self._loop.is_running():
                raise ConnectionError("IBKR event loop 未运行")
            future = asyncio.run_coroutine_threadsafe(invoke(), self._loop)
        try:
            return future.result(timeout=call_timeout + 1)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise TimeoutError(f"IBKR 调用超时（{call_timeout}s）") from exc

    def _ensure_connected(self, *, deadline: float | None = None) -> None:
        """确保 IB 连接已建立。首次调用时启动后台线程。"""
        # ib_async clientId=0 binds manual orders during connect, even readonly.
        if type(self._client_id) is not int or self._client_id <= 0:
            raise ConnectionError("RECOVERY_REQUIRES_VERIFIED_NONZERO_CLIENT_ID")
        with self._connection_guard:
            if self._closing:
                raise ConnectionError("IBKR_ADAPTER_SHUTDOWN")
            if (self._connected and self._account_verified and self._ib
                    and self._ib.isConnected()):
                diagnostic.mark("API_READY", connected=True, api_ready=True, account_bound=True)
                return
            if deadline is not None and deadline <= time.monotonic():
                raise TimeoutError("IBKR tradability deadline expired")
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                ready = threading.Event()
                self._loop.call_soon(ready.set)
                self._thread = threading.Thread(target=self._loop.run_forever,
                    daemon=True, name="ibkr-event-loop")
                self._thread.start()
                if not ready.wait(timeout=1):
                    raise ConnectionError("IBKR event loop startup unavailable")
        budget = self._timeout + 5
        if deadline is not None:
            budget = min(budget, max(0, deadline - time.monotonic()))
        if budget <= 0:
            raise TimeoutError("IBKR tradability deadline expired")
        diagnostic.mark("CONNECT_BEGIN", connected=False, account_bound=False)
        try:
            self._run_on_loop(self._connect_single_flight, timeout=budget)
            diagnostic.mark("API_READY", connected=True, api_ready=True, account_bound=True)
        except Exception as e:
            if isinstance(e, ConnectionRefusedError):
                diagnostic.mark("CONNECT_REFUSED")
            elif isinstance(e, TimeoutError):
                observation = diagnostic.active.get()
                diagnostic.mark("SDK_STARTUP_TIMEOUT" if observation and observation.api_ready else "CONNECT_TIMEOUT")
            raise ConnectionError(
                f"IB Gateway 连接失败 ({self._host}:{self._port}): {e}"
            ) from e

    async def _connect_single_flight(self):
        # This second admission check also rejects a waiter queued before close.
        with self._connection_guard:
            if self._closing:
                raise ConnectionError("IBKR_ADAPTER_SHUTDOWN")
            if (self._connected and self._account_verified and self._ib
                    and self._ib.isConnected()):
                return
            if self._connection_task is None or self._connection_task.done():
                self._connection_task = asyncio.create_task(self._initialize_connection())
                self._connection_task.add_done_callback(
                    lambda task: task.exception() if not task.cancelled() else None)
            task = self._connection_task
        await asyncio.shield(task)

    async def _initialize_connection(self):
        from ib_async import IB
        if self._closing:
            raise ConnectionError("IBKR_ADAPTER_SHUTDOWN")
        self._connected = self._account_verified = False
        if self._ib is not None:
            self._ib.disconnect()  # retire only the disconnected previous socket
        candidate = IB()
        try:
            with diagnostic.observe_events(candidate, handshake=True):
                await asyncio.wait_for(candidate.connectAsync(host=self._host,
                    port=self._port, clientId=self._client_id, timeout=self._timeout,
                    readonly=IBKR_READ_ONLY_MODE), timeout=self._timeout + 5)
            diagnostic.mark("MANAGED_ACCOUNT_UNVERIFIED", connected=bool(candidate.isConnected()), api_ready=True, account_bound=False)
            self._resolve_and_verify_account(list(candidate.managedAccounts()),
                                             _disconnect_on_failure=False)
            if not candidate.isConnected():
                raise ConnectionError("IBKR candidate disconnected before publication")
            self._ib = candidate  # publish only after original account validation
            self._open_order_sync_lock = self._cash_snapshot_lock = None
            self._install_open_order_evidence_hook()
            self._install_contract_details_guard()
            candidate.errorEvent += self._on_ib_error
            def disconnected():
                if self._ib is candidate:
                    self._connected = self._account_verified = False
            candidate.disconnectedEvent += disconnected
            self._connected = True
            diagnostic.mark("API_READY", connected=True, api_ready=True, account_bound=True)
        except BaseException:
            candidate.disconnect()  # SDK cleanup, including cancellation/timeout
            if self._ib is candidate:
                self._ib = None
            self._connected = self._account_verified = False
            diagnostic.mark(connected=False, account_bound=False)
            raise

        logger.info(
            "[IBKR] 连接成功 %s:%d client=%d account=%s",
            self._host, self._port, self._client_id, self._account_id,
        )

    def _resolve_and_verify_account(self, accounts: list[str] | None = None,
                                    *, _disconnect_on_failure=True) -> None:
        """从 managedAccounts() 解析真实账户并做 paper-only 断言。

        探针发现: placeOrder 后 order.account 是空字符串，
        唯一可靠的账户来源是 ib.managedAccounts() → list[str]。

        逻辑:
        1. 取 managedAccounts()，空列表 → 报错
        2. 如果 config 指定了 account_id → 在列表中找匹配项，找不到 → 报错
        3. 如果 config 没指定 → 取第一个
        4. paper-only 断言: 非 DU 开头 + 实盘未开启 → 拒绝
        """
        if accounts is None:
            accounts = self._run_on_loop(
                lambda: list(self._ib.managedAccounts()),
            )
        if not accounts:
            raise RuntimeError(
                "IB Gateway 未返回任何账户 (managedAccounts 为空)。"
                "请检查 TWS/Gateway 是否已登录。"
            )

        if self._account_id:
            # config 指定了账户 → 必须在 managedAccounts 中
            if self._account_id not in accounts:
                raise IBKRAccountIdentityError(
                    f"IBKR_ACCOUNT={self._account_id} 不在 Gateway 的"
                    f"managedAccounts 中: {accounts}"
                )
        else:
            # config 未指定 → 取第一个
            self._account_id = accounts[0]
            logger.info("[IBKR] 从 managedAccounts 自动获取账户: %s", self._account_id)

        # ── 闸门 1 真校验 ──
        try:
            _validate_account_prefix(self._account_id, "连接后校验")
        except AssertionError:
            if _disconnect_on_failure:
                self._run_on_loop(lambda: self._ib.disconnect())
            self._connected = False
            self._account_verified = False
            raise

        self._account_verified = True

    # ── BrokerAdapter ABC ─────────────────────────────────────

    @property
    def broker_name(self) -> str:
        return "ibkr"

    def authenticate(self, credentials: dict) -> bool:
        try:
            self._ensure_connected()
            accounts = self._run_on_loop(lambda: list(self._ib.managedAccounts()))
            return self._account_id in accounts
        except (ConnectionError, TimeoutError):
            raise
        except Exception as e:
            logger.error("[IBKR] authenticate 失败: %s", e)
            return False

    @staticmethod
    def _build_live_limit_order(request: OrderRequest):
        """Build the real submission order; never reuse the WhatIf builder."""
        from ib_async import LimitOrder

        order = LimitOrder(
            action=request.side.upper(),
            totalQuantity=int(request.quantity),
            lmtPrice=float(request.limit_price),
            tif=request.time_in_force,
        )
        order.whatIf = False
        order.transmit = True
        order.outsideRth = False
        order.orderRef = request.local_order_id
        return order

    @staticmethod
    def _build_what_if_limit_order(*, quantity: int, limit_price: Decimal):
        """Build an IBKR preview request using the protocol-required flags.

        IBKR requires ``transmit=True`` for a WhatIf request.  ``whatIf=True``
        is the authority that keeps the request non-executable; this order is
        only passed to ``whatIfOrderAsync`` and never to ``placeOrder``.
        """
        from ib_async import LimitOrder

        order = LimitOrder(
            action="BUY",
            totalQuantity=int(quantity),
            lmtPrice=float(limit_price),
            tif="DAY",
        )
        order.whatIf = True
        order.transmit = True
        order.outsideRth = False
        return order

    def place_order(self, request: OrderRequest) -> OrderStatusUpdate:
        """提交订单到 IB。

        异常透传约定(同 tiger):
        - ConnectionError / TimeoutError 不 catch，由上层 OrderManager 处理。
        - 业务拒单在此方法内返回 rejected。
        """
        if request.time_in_force not in {"DAY", "GTC"}:
            raise ValueError("UNSUPPORTED_TIF")
        if request.broker_account_id and request.broker_account_id != self._account_id:
            raise ValueError("BROKER_ACCOUNT_MISMATCH")
        self._ensure_connected()
        if _is_live_read_only_account(self._account_id):
            return self._rejected(
                request,
                reason="IBKR_READ_ONLY_MODE=true：真实账户只读模式禁止下单",
                action="place_order_blocked_read_only",
            )

        # ── 闸门 3: order_type 白名单 ─────────────────────────
        order_type = request.order_type.upper()
        if order_type == "CONDITIONAL_LIMIT":
            return self._rejected(
                request,
                reason="IBKR v3.10 暂不支持条件限价单，请使用普通限价单",
                action="place_order_rejected_conditional",
            )
        if order_type != "LIMIT":
            return self._rejected(
                request,
                reason=f"IBKR v3.10 仅支持 LIMIT 单，收到 {request.order_type}",
                action="place_order_rejected_order_type",
            )

        # ── 闸门 2: market 白名单 ─────────────────────────────
        resolved = request.resolved_contract or None
        market, pure_symbol = self._parse_symbol(request.symbol)
        if resolved:
            listing_exchange = resolved.get(
                "listing_exchange", resolved.get("exchange"),
            )
            execution_exchange = resolved.get(
                "execution_exchange", resolved.get("exchange"),
            )
            route_contract = resolved.get("smart_qualification") or {}
            if (
                not resolved.get("con_id")
                or listing_exchange != "LSEETF"
                or execution_exchange != "SMART"
                or resolved.get("currency") != "USD"
                or resolved.get("sec_type") != "STK"
                or route_contract.get("con_id") != resolved.get("con_id")
                or route_contract.get("currency") != resolved.get("currency")
                or route_contract.get("exchange") != "SMART"
            ):
                return self._rejected(
                    request,
                    reason=(
                        "v3.15 resolved Contract 未通过 "
                        "LSEETF listing/SMART routing/USD/STK 校验"
                    ),
                    action="place_order_blocked_contract_identity",
                )
            market = "LSE"
        elif market not in SUPPORTED_MARKETS:
            return self._rejected(
                request,
                reason=(
                    f"IBKR v3.10 不支持市场 {market}(symbol={request.symbol})。"
                    f"A 股交易请使用国金 QMT。"
                ),
                action="place_order_blocked_unsupported_market",
            )

        send_started = False
        submitted_trade = None
        try:
            async def submit_on_loop() -> dict:
                nonlocal send_started, submitted_trade
                from ib_async import Contract, Stock

                if resolved:
                    route_contract = resolved["smart_qualification"]
                    contract = Contract(
                        conId=int(route_contract["con_id"]),
                        symbol=route_contract["symbol"],
                        localSymbol=route_contract.get("local_symbol", ""),
                        secType=route_contract["sec_type"],
                        exchange=route_contract["exchange"],
                        primaryExchange=route_contract.get("primary_exchange", ""),
                        currency=route_contract["currency"],
                        tradingClass=route_contract.get("trading_class", ""),
                    )
                else:
                    exchange = MARKET_TO_EXCHANGE[market]
                    currency = MARKET_TO_CURRENCY[market]
                    contract = Stock(
                        symbol=pure_symbol, exchange=exchange, currency=currency,
                    )
                order = self._build_live_limit_order(request)
                # Use the same explicit account authority as WhatIf.  Relying
                # on an empty account field is ambiguous for FA/multi-account
                # sessions and prevents exact preview/live parity evidence.
                order.account = self._account_id
                if request.dispatch_deadline is not None and time.time() >= request.dispatch_deadline:
                    raise TimeoutError("DISPATCH_DEADLINE_EXPIRED")
                # Once the SDK mutation is entered, any exception may follow an
                # accepted order. Local serialization/ack failures are not rejects.
                send_started = True
                trade = self._ib.placeOrder(contract, order)
                submitted_trade = trade
                self._submitted_order_ids.add(int(trade.order.orderId or 0))

                perm_deadline = time.monotonic() + PERM_ID_WAIT_SECONDS
                while time.monotonic() < perm_deadline:
                    if trade.order.permId or trade.orderStatus.permId:
                        break
                    await asyncio.sleep(PERM_ID_POLL_INTERVAL)

                # ``placeOrder`` returning a Trade object (or even a permId)
                # is not broker acceptance.  Wait briefly for a working or
                # terminal callback.  If the status never leaves the local
                # pending states, fail closed as UNKNOWN so callers cannot
                # advance the next leg or retry blindly.
                ack_deadline = time.monotonic() + BROKER_ACK_WAIT_SECONDS
                while time.monotonic() < ack_deadline:
                    if trade.orderStatus.status not in BROKER_ACK_PENDING_STATUSES:
                        break
                    await asyncio.sleep(BROKER_ACK_POLL_INTERVAL)
                snapshot = self._snapshot_trade(trade)
                snapshot["broker_ack_timeout"] = (
                    snapshot["ib_status"] in BROKER_ACK_PENDING_STATUSES
                )
                return snapshot

            snapshot = self._run_on_loop(
                submit_on_loop,
                timeout=(
                    self._timeout + PERM_ID_WAIT_SECONDS
                    + BROKER_ACK_WAIT_SECONDS
                ),
            )
        except Exception as e:
            if send_started:
                raw = {"broker": "ibkr", "action": "place_order_result_unknown",
                       "order_ref": request.local_order_id,
                       "dispatch_error_type": type(e).__name__}
                broker_id = None
                if submitted_trade is not None:
                    # Capture identity only; do not call the failed snapshot or
                    # fabricate a reject/fill from incomplete local evidence.
                    order = submitted_trade.order
                    raw.update(order_id=order.orderId, perm_id=order.permId,
                               observed_account_id=order.account,
                               con_id=getattr(submitted_trade.contract, "conId", None))
                    broker_id = str(order.permId or order.orderId) if (order.permId or order.orderId) else None
                return OrderStatusUpdate(broker_id, request.local_order_id, "unknown", raw_response=raw)
            if isinstance(e, (ConnectionError, TimeoutError)):
                raise
            logger.warning("[IBKR] placeOrder 异常: %s", e)
            return self._rejected(
                request,
                reason=str(e),
                action="place_order_api_error",
            )

        broker_order_id = self._snapshot_broker_order_id(snapshot)
        raw = self._build_raw_from_snapshot("place_order", snapshot)
        mapped_status, mapped_extras = self._map_snapshot_status(snapshot)
        if snapshot.get("broker_ack_timeout"):
            mapped_status = "unknown"
            mapped_extras.update({
                "broker_ack_timeout": True,
                "broker_ack_note": (
                    "placeOrder returned without a broker working/terminal callback"
                ),
            })
        raw.update(mapped_extras)
        raw.update({
            "symbol": request.symbol,
            "market": market,
            "currency": resolved["currency"] if resolved else MARKET_TO_CURRENCY[market],
            "limit_price": float(request.limit_price),
            "quantity": request.quantity,
            "side": request.side,
            "order_type": "LIMIT",
            "order_ref": request.local_order_id,
        })

        return OrderStatusUpdate(
            broker_order_id=broker_order_id,
            local_order_id=request.local_order_id,
            status=mapped_status,
            filled_quantity=snapshot["filled_quantity"],
            avg_filled_price=(
                Decimal(str(snapshot["avg_filled_price"]))
                if snapshot["avg_filled_price"] else None
            ),
            timestamp=int(time.time() * 1000),
            raw_response=raw,
        )

    # ── v3.15 Case 1 read-only evidence capabilities ─────────────

    @staticmethod
    def _finite_number(value) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _contract_snapshot(detail, selected_exchange: str = "LSEETF") -> dict:
        contract = detail.contract
        isin = None
        for item in getattr(detail, "secIdList", []) or []:
            if str(getattr(item, "tag", "")).upper() == "ISIN":
                isin = getattr(item, "value", None)
                break
        exchanges = str(getattr(detail, "validExchanges", "") or "").split(",")
        rule_ids = str(getattr(detail, "marketRuleIds", "") or "").split(",")
        market_rule_id = None
        if selected_exchange in exchanges:
            index = exchanges.index(selected_exchange)
            if index < len(rule_ids) and rule_ids[index]:
                market_rule_id = int(rule_ids[index])
        return {
            "con_id": int(contract.conId or 0),
            "symbol": contract.symbol or "",
            "local_symbol": contract.localSymbol or "",
            "sec_type": contract.secType or "",
            "stock_type": getattr(detail, "stockType", "") or "",
            "exchange": contract.exchange or "",
            "primary_exchange": contract.primaryExchange or "",
            "currency": contract.currency or "",
            "trading_class": contract.tradingClass or "",
            "long_name": getattr(detail, "longName", "") or "",
            "isin": isin,
            "min_tick": float(getattr(detail, "minTick", 0) or 0),
            "market_rule_id": market_rule_id,
            "valid_exchanges": exchanges,
            "trading_hours": getattr(detail, "tradingHours", "") or "",
            "liquid_hours": getattr(detail, "liquidHours", "") or "",
            "time_zone_id": getattr(detail, "timeZoneId", "") or "",
        }

    @staticmethod
    def _ib_contract_from_snapshot(snapshot: dict):
        from ib_async import Contract
        execution = snapshot.get("smart_qualification") or snapshot
        return Contract(
            conId=int(execution["con_id"]),
            symbol=execution["symbol"],
            localSymbol=execution.get("local_symbol", ""),
            secType=execution.get("sec_type", "STK"),
            exchange=execution.get(
                "exchange", snapshot.get("execution_exchange", "LSEETF"),
            ),
            primaryExchange=execution.get("primary_exchange", ""),
            currency=execution.get("currency", "USD"),
            tradingClass=execution.get("trading_class", ""),
        )

    def resolve_lse_usd_etf(self, alias: str) -> dict:
        """Resolve alias via symbol/localSymbol and return one qualified value object."""
        self._ensure_connected()

        async def resolve_on_loop():
            from ib_async import Contract
            candidates = await self._ib.reqMatchingSymbolsAsync(alias)
            details_by_con_id = {}
            for description in candidates:
                candidate = description.contract
                if alias.upper() not in {
                    str(candidate.symbol or "").upper(),
                    str(candidate.localSymbol or "").upper(),
                }:
                    continue
                for detail in await self._ib.reqContractDetailsAsync(candidate):
                    snap = self._contract_snapshot(detail)
                    if (
                        snap["currency"] == "USD"
                        and snap["stock_type"] == "ETF"
                        and "LSEETF" in snap["valid_exchanges"]
                        and alias.upper() in {
                            snap["symbol"].upper(), snap["local_symbol"].upper(),
                        }
                    ):
                        details_by_con_id[snap["con_id"]] = (detail, snap)
            # Some LSE ETF aliases are only an IBKR localSymbol (CBU0 is
            # symbol=CSBGU0, localSymbol=CBU0).  This is a generic localSymbol
            # query, not a ticker-specific rewrite.
            if not details_by_con_id:
                local_query = Contract(
                    secType="STK", localSymbol=alias,
                    exchange="LSEETF", currency="USD",
                )
                for detail in await self._ib.reqContractDetailsAsync(local_query):
                    snap = self._contract_snapshot(detail)
                    if (
                        snap["currency"] == "USD"
                        and snap["stock_type"] == "ETF"
                        and snap["exchange"] == "LSEETF"
                        and snap["local_symbol"].upper() == alias.upper()
                    ):
                        details_by_con_id[snap["con_id"]] = (detail, snap)
            if len(details_by_con_id) != 1:
                return {
                    "candidate_count": len(details_by_con_id),
                    "candidates": [item[1] for item in details_by_con_id.values()],
                }
            detail, broad_snapshot = next(iter(details_by_con_id.values()))
            direct_contract = Contract(
                conId=broad_snapshot["con_id"],
                symbol=broad_snapshot["symbol"],
                localSymbol=broad_snapshot["local_symbol"],
                secType=broad_snapshot["sec_type"],
                exchange="LSEETF",
                currency="USD",
                tradingClass=broad_snapshot["trading_class"],
            )
            direct_details = await self._ib.reqContractDetailsAsync(direct_contract)
            direct = next((
                item for item in direct_details
                if int(item.contract.conId or 0) == broad_snapshot["con_id"]
                and item.contract.exchange == "LSEETF"
            ), None)
            snapshot = self._contract_snapshot(direct or detail)
            snapshot["exchange"] = "LSEETF"
            snapshot["market_rule_id"] = broad_snapshot.get("market_rule_id")
            if not snapshot.get("isin"):
                snapshot["isin"] = broad_snapshot.get("isin")
            qualified = await self._ib.qualifyContractsAsync(direct_contract)
            if len(qualified) != 1 or int(qualified[0].conId or 0) != snapshot["con_id"]:
                return {"candidate_count": 0, "candidates": []}
            rule_id = snapshot.get("market_rule_id")
            rules = await self._ib.reqMarketRuleAsync(rule_id) if rule_id else []
            snapshot["market_rule"] = [
                {
                    "low_edge": float(rule.lowEdge),
                    "increment": float(rule.increment),
                }
                for rule in rules
            ]
            return {"candidate_count": 1, "candidates": [snapshot], **snapshot}

        result = self._run_on_loop(resolve_on_loop, timeout=self._timeout + 15)
        if result.get("candidate_count") != 1:
            raise ValueError(
                f"{alias}: LSEETF/USD/ETF qualified candidate count="
                f"{result.get('candidate_count', 0)}"
            )
        return result

    def instrument_details(self, identity: dict, *, deadline: float | None = None) -> dict:
        """Contract catalog only; no WhatIf, order binding, mutation or takeover."""
        deadline = deadline if deadline is not None else time.monotonic() + IBKR_TRADABILITY_QUERY_SECONDS
        self._ensure_connected(deadline=deadline)
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError("IBKR tradability deadline expired")
        connection = self._ib
        async def read():
            from ib_async import Contract
            symbol = identity.get('symbol')
            market = symbol.split(':')[1] if symbol else None
            exchange = 'LSEETF' if market in {'LSE','LSEETF','UK'} else 'SMART'
            if identity.get('con_id'):
                contract = Contract(conId=identity['con_id'], exchange=exchange)
            elif identity.get('isin'):
                contract = Contract(secIdType='ISIN', secId=identity['isin'], exchange=exchange)
            else:
                contract = Contract(symbol=symbol.split(':')[0], secType='STK', exchange=exchange,
                                    currency='HKD' if market=='HK' else 'USD')
            if self._ib is not connection or not connection.isConnected():
                raise ConnectionError("IBKR metadata session changed")
            # There is no wire cancellation for this read. Retire only its
            # exact SDK registration; late replies are guarded on this wrapper.
            pending = connection.reqContractDetailsAsync(contract)
            try:
                details = await pending
            finally:
                if asyncio.isfuture(pending) and pending.cancelled():
                    wrapper = connection.wrapper
                    for req_id, future in list(wrapper._futures.items()):
                        if future is pending:
                            wrapper._endReq(req_id)
                            break
            if len(details) != 1:return {}
            detail=details[0];snapshot=self._contract_snapshot(detail, exchange)
            return dict(instrument=snapshot,source='IBKR_REQ_CONTRACT_DETAILS',
                market='LSEETF' if exchange=='LSEETF' else 'HK' if snapshot['primary_exchange']=='SEHK' else 'US' if snapshot['primary_exchange'] in {'NYSE','NASDAQ','ARCA','AMEX','ISLAND','BATS'} else None,
                order_types=[v for v in str(getattr(detail,'orderTypes','') or '').split(',') if v] or None,
                trading_hours={k:snapshot.get(k) for k in ('trading_hours','liquid_hours','time_zone_id')},
                minimum_quantity=self._finite_number(getattr(detail,'minSize',None)))
        return self._run_on_loop(read, timeout=budget)

    def qualify_execution_route(
        self, resolved: dict, *, exchange: str = "SMART",
    ) -> dict:
        """Qualify execution routing without changing the verified listing.

        ``resolve_lse_usd_etf`` remains the source of instrument identity and
        LSE market-rule metadata.  This method only proves that IBKR can route
        the exact same conId/currency/listing through SMART.  It returns a
        detached value object so no IB runtime object crosses threads.
        """
        self._ensure_connected()
        if exchange != "SMART":
            raise ValueError("Case 1 默认执行路由仅允许 SMART")

        async def qualify_on_loop():
            from ib_async import Contract

            contract = Contract(
                conId=int(resolved["con_id"]),
                symbol=resolved["symbol"],
                localSymbol=resolved.get("local_symbol", ""),
                secType=resolved.get("sec_type", "STK"),
                exchange=exchange,
                primaryExchange=resolved.get("primary_exchange", ""),
                currency=resolved.get("currency", "USD"),
                tradingClass=resolved.get("trading_class", ""),
            )
            qualified = await self._ib.qualifyContractsAsync(contract)
            if len(qualified) != 1:
                raise ValueError(
                    f"SMART qualification candidate count={len(qualified)}"
                )
            item = qualified[0]
            evidence = {
                "con_id": int(item.conId or 0),
                "symbol": item.symbol or "",
                "local_symbol": item.localSymbol or "",
                "sec_type": item.secType or "",
                "exchange": item.exchange or "",
                "primary_exchange": item.primaryExchange or "",
                "currency": item.currency or "",
                "trading_class": item.tradingClass or "",
            }
            required = {
                "con_id": int(resolved["con_id"]),
                "symbol": resolved["symbol"],
                "sec_type": resolved.get("sec_type", "STK"),
                "currency": resolved.get("currency", "USD"),
            }
            mismatches = {
                key: {"expected": expected, "actual": evidence.get(key)}
                for key, expected in required.items()
                if evidence.get(key) != expected
            }
            # SMART may normalize an LSE local ticker (CBU3) to IBKR's
            # aggregate symbol (CSBGU3).  Both are already bound to the exact
            # same conId; any third value remains ambiguous and fails closed.
            allowed_local_symbols = {
                resolved.get("local_symbol", ""), resolved["symbol"],
            }
            if evidence["local_symbol"] not in allowed_local_symbols:
                mismatches["local_symbol"] = {
                    "expected_one_of": sorted(allowed_local_symbols),
                    "actual": evidence["local_symbol"],
                }
            if evidence["exchange"] != exchange:
                mismatches["exchange"] = {
                    "expected": exchange, "actual": evidence["exchange"],
                }
            expected_primary = resolved.get("primary_exchange", "")
            if expected_primary and evidence["primary_exchange"] != expected_primary:
                mismatches["primary_exchange"] = {
                    "expected": expected_primary,
                    "actual": evidence["primary_exchange"],
                }
            if mismatches:
                raise ValueError(
                    f"SMART qualification identity mismatch: {mismatches}"
                )
            return evidence

        evidence = self._run_on_loop(
            qualify_on_loop, timeout=self._timeout + 10,
        )
        return {
            **resolved,
            "listing_exchange": resolved.get(
                "listing_exchange", resolved.get("exchange", ""),
            ),
            "execution_exchange": exchange,
            "exchange": exchange,
            "smart_qualification": evidence,
        }

    def get_executable_quote(self, resolved: dict) -> dict:
        self._ensure_connected()

        async def quote_on_loop():
            contract = self._ib_contract_from_snapshot(resolved)
            tickers = await self._ib.reqTickersAsync(contract)
            if len(tickers) != 1:
                return {"quote_quality": "MISSING"}
            ticker = tickers[0]
            market_data_type = int(getattr(ticker, "marketDataType", 0) or 0)
            quality = {
                1: "LIVE", 2: "FROZEN", 3: "DELAYED", 4: "FROZEN",
            }.get(market_data_type, "MISSING")
            bid = self._finite_number(getattr(ticker, "bid", None))
            ask = self._finite_number(getattr(ticker, "ask", None))
            last = self._finite_number(getattr(ticker, "last", None))
            if bid is None and ask is None and last is None:
                quality = "MISSING"
            quote_time = getattr(ticker, "time", None) or datetime.now(timezone.utc)
            if quote_time.tzinfo is None:
                quote_time = quote_time.replace(tzinfo=timezone.utc)
            return {
                "bid": bid,
                "ask": ask,
                "last": last,
                "market_data_type": market_data_type,
                "quote_quality": quality,
                "quote_timestamp": quote_time.astimezone(timezone.utc).isoformat(),
                "source": "IBKR",
            }

        return self._run_on_loop(quote_on_loop, timeout=self._timeout + 5)

    def get_cash_snapshot(self, currency: str = "USD") -> dict:
        self._ensure_connected()

        async def cash_on_loop():
            values = await self._fresh_account_values()
            balances = self._native_cash_balances(values)
            native = next((item for item in balances if item["currency"] == currency), None)
            if native is None:
                raise ConnectionError("IBKR_NATIVE_CASH_UNAVAILABLE:" + currency)
            result = {
                "currency": currency,
                "account_masked": f"***{self._account_id[-4:]}",
                "as_of": datetime.now(timezone.utc).isoformat(),
                "CashBalance": native["amount"],
                "cash_source": "IBKR_PER_CURRENCY_LEDGER",
            }
            for item in values:
                if item.currency != currency:
                    continue
                if item.tag in {"AvailableFunds", "BuyingPower", "TotalCashValue"}:
                    value = self._finite_number(item.value)
                    if value is not None:
                        # These are account/base-currency aggregates, even when
                        # their currency label equals USD. Never spend them.
                        result["account_base_" + item.tag] = value
                elif item.tag == "$LEDGER-SettledCash":
                    value = self._finite_number(item.value)
                    if value is None:
                        raise ConnectionError("IBKR_NATIVE_SETTLED_CASH_INVALID")
                    result["SettledCash"] = value
            return result

        return self._run_on_loop(cash_on_loop, timeout=self._timeout + 5)

    async def _fresh_account_values(self):
        # SDK shares the accountValues completion future. Serialize refreshes
        # and await accountDownloadEnd instead of relabelling an old cache "now".
        if self._cash_snapshot_lock is None:
            self._cash_snapshot_lock = asyncio.Lock()
        async with self._cash_snapshot_lock:
            diagnostic.mark("ACCOUNT_SUBSCRIBE", download_complete=False)
            try:
                # Re-subscribing an active legacy account stream does not emit
                # a new accountDownloadEnd on Gateway. Restart only this client
                # subscription to obtain a completed fresh account download.
                self._ib.client.reqAccountUpdates(False, self._account_id)
                for key in list(self._ib.wrapper.accountValues):
                    if key[0] == self._account_id:
                        del self._ib.wrapper.accountValues[key]
                with diagnostic.observe_events(self._ib):
                    await asyncio.wait_for(
                        self._ib.reqAccountUpdatesAsync(self._account_id), self._timeout)
                values = [item for item in self._ib.accountValues(account=self._account_id)
                          if item.account == self._account_id and not getattr(item, "modelCode", "")]
                diagnostic.mark(download_complete=True, download_rows=len(values))
                return values
            except BaseException as exc:
                if isinstance(exc, TimeoutError):
                    diagnostic.mark("ACCOUNT_DOWNLOAD_TIMEOUT")
                self._connected = False
                self._ib.disconnect()  # Isolate incomplete/late account callbacks.
                diagnostic.mark(connected=False)
                raise

    def _native_cash_balances(self, values):
        balances = {}
        for item in values:
            if item.tag not in {"CashBalance", "$LEDGER-CashBalance"}:
                continue
            currency = str(item.currency).upper()
            if not currency or currency == "BASE":
                continue
            value = self._finite_number(item.value)
            if value is None:
                diagnostic.mark("NATIVE_CASH_INVALID")
                raise ConnectionError("IBKR_NATIVE_CASH_INVALID:" + currency)
            if currency in balances and balances[currency] != value:
                diagnostic.mark("NATIVE_CASH_CONFLICT")
                raise ConnectionError("IBKR_NATIVE_CASH_CONFLICT:" + currency)
            balances[currency] = value
        if not balances:
            diagnostic.mark("NATIVE_CASH_MISSING")
            raise ConnectionError("IBKR_NATIVE_CASH_UNAVAILABLE")
        return [{"currency": key, "amount": value} for key, value in sorted(balances.items())]

    def list_open_order_details(self) -> list[dict]:
        """Fresh account-wide facts, without binding or taking over orders.

        reqOpenOrders can be rejected by a read-only Gateway (321), and only
        covers one client. Cash reservation needs all clients' active orders.
        Await the completed snapshot, never substitute the openTrades cache.
        """
        def project(trade):
            return {
                **self._snapshot_trade(trade),
                "side": str(trade.order.action or "").upper(),
                "remaining_quantity": int(trade.orderStatus.remaining or 0),
                "limit_price": self._finite_number(trade.order.lmtPrice),
            }

        return self._account_open_order_snapshot(project)

    def list_active_order_facts(self, *, deadline):
        """Detach only fields needed by advisory reads, preserving fractional quantities."""
        def project(trade):
            order, status, contract = trade.order, trade.orderStatus, trade.contract
            return dict(
                perm_id=order.permId or status.permId, side=order.action, order_type=order.orderType,
                quantity=order.totalQuantity, filled_quantity=status.filled,
                remaining_quantity=status.remaining, limit_price=order.lmtPrice,
                average_fill_price=status.avgFillPrice, time_in_force=order.tif, status=status.status,
                con_id=contract.conId, ticker=contract.symbol, sec_type=contract.secType,
                primary_exchange=contract.primaryExchange, exchange=contract.exchange,
                currency=contract.currency, is_whatif=order.whatIf,
            )

        return self._account_open_order_snapshot(project, deadline=deadline)

    def _account_open_order_snapshot(self, project, *, deadline=None):
        if deadline is None:
            self._ensure_connected()
        else:
            self._ensure_connected(deadline=deadline)
        timeout = None if deadline is None else deadline - time.monotonic()
        if timeout is not None and timeout <= 0:
            raise TimeoutError("IBKR_OPEN_ORDERS_TIMEOUT")

        async def read_on_loop():
            return [project(trade) for trade in await self._read_open_trades(all_clients=True)]

        return self._run_on_loop(read_on_loop, timeout=timeout) if timeout is not None else self._run_on_loop(read_on_loop)

    async def _read_open_trades(self, *, all_clients: bool):
        # ib_async shares the unnumbered "openOrders" future for both request
        # types. Serialize them on the adapter loop to prevent overwriting it.
        if getattr(self, "_open_order_sync_lock", None) is None:
            self._open_order_sync_lock = asyncio.Lock()
        async with self._open_order_sync_lock:
            if not self._connected:
                raise ConnectionError("IBKR open-order session unavailable; reconnect required")
            account_snapshot = all_clients or IBKR_READ_ONLY_MODE
            try:
                if account_snapshot:
                    trades = await self._ib.reqAllOpenOrdersAsync()
                else:
                    trades = await self._ib.reqOpenOrdersAsync()
            except BaseException:
                # These callbacks have no request ID. After an incomplete
                # snapshot, a late openOrderEnd must not complete a new query.
                # Close only this API socket; a later call reconnects normally.
                self._connected = False
                self._ib.disconnect()
                raise
            if not account_snapshot:
                return trades  # Preserve the writable client's original scope.
            selected = []
            for trade in trades:
                account = str(trade.order.account or "")
                if not account:
                    raise ConnectionError("IBKR open-order account missing; cash authority unavailable")
                if account != self._account_id:
                    continue
                # Legacy OrderPoller scans only its own client's orders. The
                # ExecutionBatch cash check deliberately includes every client.
                if not all_clients and int(trade.order.clientId) != self._client_id:
                    continue
                selected.append(trade)
            return selected

    def list_execution_details(self, *, strict_owner=False) -> list[dict]:
        """Return detached execution evidence for read-only reconciliation."""
        try:
            self._ensure_connected()
        except ConnectionError as exc:
            if strict_owner and isinstance(exc.__cause__, IBKRAccountIdentityError):
                raise ValueError("HISTORY_OWNER_UNPROVEN") from None
            raise

        async def read_on_loop():
            from ib_async import ExecutionFilter

            if self._execution_read_lock is None:
                self._execution_read_lock = asyncio.Lock()
            async with self._execution_read_lock:
                connection = self._ib
                decoder = getattr(connection.client, "decoder", None) if getattr(connection, "client", None) else None
                interpret = getattr(decoder, "interpret", None)
                native = {}
                request_id = None
                rejected = False

                def on_error(req_id, code, _message, _contract):
                    nonlocal rejected
                    if req_id == request_id and code not in {2104, 2106, 2158}:
                        rejected = True

                def capture(fields):
                    # ib_async 2.1 execution message includes the unnormalized
                    # time. Keep only frames from this request and account.
                    if (request_id is not None and len(fields) > 20
                            and fields[:2] == ["11", str(request_id)] and fields[16] == self._account_id):
                        native[fields[14]] = (fields[15], fields[19], fields[20])
                    return interpret(fields)

                if strict_owner and interpret is not None:
                    decoder.interpret = capture
                if strict_owner:
                    connection.errorEvent += on_error
                try:
                    pending = connection.reqExecutionsAsync(ExecutionFilter(acctCode=self._account_id))
                    if strict_owner and interpret is not None:
                        request_id = next((key for key, value in connection.wrapper._futures.items()
                                           if value is pending), None)
                    try:
                        fills = await asyncio.wait_for(pending, self._timeout)
                    except Exception:
                        if rejected:
                            raise ConnectionError("IBKR_EXECUTION_QUERY_REJECTED") from None
                        raise
                    if rejected:
                        raise ConnectionError("IBKR_EXECUTION_QUERY_REJECTED")
                finally:
                    if strict_owner:
                        connection.errorEvent -= on_error
                    if strict_owner and interpret is not None:
                        decoder.interpret = interpret
                if strict_owner and any(str(fill.execution.acctNumber or "") != self._account_id for fill in fills):
                    raise ValueError("HISTORY_OWNER_UNPROVEN")
            results = []
            for fill in fills:
                execution, contract = fill.execution, fill.contract
                if str(execution.acctNumber or "") != self._account_id:
                    continue
                exec_id = str(execution.execId or "")
                raw_time, raw_shares, raw_price = native.get(exec_id, (None, None, None))
                fee, currency = None, None
                reports = [fill.commissionReport]
                if strict_owner:
                    # The SDK updates wrapper.fills even when a repeat
                    # reqExecutions response returns a different Fill instance.
                    cached = connection.wrapper.fills.get(exec_id)
                    if cached is not None and cached.execution.acctNumber == self._account_id:
                        reports.append(cached.commissionReport)
                for report in reports:
                    if report.execId == exec_id and report.currency:
                        value = self._finite_number(report.commission)
                        if value is not None and abs(value) <= 1e20:
                            fee, currency = value, report.currency
                            break
                results.append({
                    "order_id": int(execution.orderId or 0),
                    "perm_id": int(execution.permId or 0),
                    "order_ref": str(execution.orderRef or ""),
                    "exec_id": exec_id,
                    "observed_account_id": str(execution.acctNumber),
                    "currency": str(contract.currency or ""),
                    "cum_quantity": self._finite_number(execution.cumQty),
                    "pending_price_revision": getattr(execution, "pendingPriceRevision", False) is True,
                    "avg_price": self._finite_number(execution.avgPrice),
                    "client_id": int(execution.clientId or 0),
                    "commission": fee,
                    "commission_currency": currency,
                    "con_id": int(contract.conId or 0),
                    "sec_type": str(getattr(contract, "secType", "") or ""),
                    "multiplier": str(getattr(contract, "multiplier", "") or "1"),
                    "symbol": contract.localSymbol or contract.symbol or "",
                    "side": str(execution.side or "").upper(),
                    "shares": self._finite_number(execution.shares) or 0,
                    "price": self._finite_number(execution.price),
                    "timestamp": str(execution.time or ""),
                })
                if strict_owner:
                    results[-1].update({
                        "native_time": raw_time,
                        "native_shares": raw_shares,
                        "native_price": raw_price,
                        "execution_venue": str(getattr(execution, "exchange", "") or "") or None,
                        "primary_exchange": str(getattr(contract, "primaryExchange", "") or "") or None,
                        "native_symbol": str(getattr(contract, "symbol", "") or "") or None,
                    })
            return results

        return self._run_on_loop(read_on_loop, timeout=self._timeout + 5)

    def what_if_limit_order(
        self, resolved: dict, *, quantity: int, limit_price: Decimal,
    ) -> dict:
        """Run IBKR WhatIf only; never transmit an order."""
        self._ensure_connected()

        async def what_if_on_loop():
            contract = self._ib_contract_from_snapshot(resolved)
            order = self._build_what_if_limit_order(
                quantity=quantity,
                limit_price=limit_price,
            )
            order.account = self._account_id
            pending = self._ib.whatIfOrderAsync(contract, order)

            def reject_preview(req_id, code, _message, _contract):
                # ib_async 2.1 treats 321 as a warning, leaving the WhatIf
                # future pending. Fail only this exact request, without
                # touching trades, other previews or successful OrderState.
                if (code == 321 and asyncio.isfuture(pending)
                        and self._ib.wrapper._futures.get(req_id) is pending):
                    self._ib.wrapper._endReq(
                        req_id, ConnectionError("IBKR_WHATIF_VALIDATION_REJECTED_321"),
                        success=False,
                    )

            self._ib.errorEvent += reject_preview
            try:
                state = await pending
            finally:
                self._ib.errorEvent -= reject_preview

            def state_number(name: str) -> float | None:
                value = self._finite_number(getattr(state, name, None))
                # IBKR uses DBL_MAX as an unset sentinel for some OrderState
                # values, most commonly the commission range.
                if value is not None and abs(value) >= 1e300:
                    return None
                return value

            commission = state_number("commission")
            min_commission = state_number("minCommission")
            max_commission = state_number("maxCommission")
            commission_reserve = (
                commission if commission is not None else max_commission
            )

            return {
                "status": "PASS",
                "con_id": int(resolved["con_id"]),
                "listing_exchange": resolved.get(
                    "listing_exchange", resolved.get("exchange"),
                ),
                "execution_exchange": resolved.get(
                    "execution_exchange", resolved.get("exchange"),
                ),
                "commission": commission,
                "min_commission": min_commission,
                "max_commission": max_commission,
                "commission_reserve": commission_reserve,
                "commission_basis": (
                    "EXACT" if commission is not None
                    else "MAX_COMMISSION" if max_commission is not None
                    else "MISSING"
                ),
                # Currency is part of the broker fact.  Never infer USD when
                # IBKR omits it; the cash ledger must fail closed instead.
                "commission_currency": state.commissionCurrency or None,
                "initial_margin_before": state_number("initMarginBefore"),
                "initial_margin_change": state_number("initMarginChange"),
                "initial_margin_after": state_number("initMarginAfter"),
                "maintenance_margin_before": state_number("maintMarginBefore"),
                "maintenance_margin_change": state_number("maintMarginChange"),
                "maintenance_margin_after": state_number("maintMarginAfter"),
                "equity_with_loan_before": state_number("equityWithLoanBefore"),
                "equity_with_loan_change": state_number("equityWithLoanChange"),
                "equity_with_loan_after": state_number("equityWithLoanAfter"),
                "warning_text": state.warningText or "",
                "transmit": True,
                "what_if": True,
            }

        try:
            return self._run_on_loop(what_if_on_loop, timeout=self._timeout + 10)
        except Exception as exc:
            raise ConnectionError(f"IBKR WhatIf 查询失败: {exc}") from exc

    def is_market_open(self, resolved: dict, *, now: datetime | None = None) -> bool:
        """Evaluate current exchange liquid-hours snapshot without an order call."""
        raw = str(resolved.get("liquid_hours") or "")
        if not raw:
            return False
        timezone_name = str(resolved.get("time_zone_id") or "Europe/London")
        timezone_name = {
            "GB-Eire": "Europe/London",
            "GMT": "Europe/London",
        }.get(timezone_name, timezone_name)
        try:
            local_now = (now or datetime.now(timezone.utc)).astimezone(
                ZoneInfo(timezone_name)
            )
        except Exception:
            return False
        for segment in raw.split(";"):
            if not segment or "CLOSED" in segment.upper() or "-" not in segment:
                continue
            left, right = segment.split("-", 1)
            try:
                start = datetime.strptime(left, "%Y%m%d:%H%M").replace(
                    tzinfo=local_now.tzinfo
                )
                end = datetime.strptime(right, "%Y%m%d:%H%M").replace(
                    tzinfo=local_now.tzinfo
                )
            except ValueError:
                continue
            if start <= local_now <= end:
                return True
        return False

    def cancel_order_by_ref(self, order_ref, *, broker_order_id):
        return self.cancel_order(broker_order_id, local_order_id=order_ref)

    def cancel_order(self, broker_order_id: str, *, local_order_id="") -> bool:
        """Only cancel a fresh account/ref match belonging to this API client.

        Numeric orderIds are session/client scoped. They alone never authorize
        cancellation after reconnect; do not bind another client's manual order.
        """
        if _is_live_read_only_account(self._account_id):
            return False
        if not local_order_id:
            raise ValueError("CANCEL_REQUIRES_DURABLE_ORDER_REF")
        self._ensure_connected()
        async def cancel_on_loop():
            trades = await self._read_open_trades(all_clients=True)
            selected = [trade for trade in trades if trade.order.orderRef == local_order_id]
            if len(selected) != 1:
                return False
            trade = selected[0]
            observed_id = trade.order.permId or trade.order.orderId
            if str(broker_order_id) != str(observed_id):
                return False
            if int(trade.order.clientId) != self._client_id:
                raise ConnectionError("CANCEL_REQUIRES_ORIGINAL_API_CLIENT")
            if trade.orderStatus.status in {"Filled", "Cancelled", "ApiCancelled"}:
                return False
            self._ib.cancelOrder(trade.order)
            return True
        return self._run_on_loop(cancel_on_loop)

    def get_order_status(self, broker_order_id: str) -> OrderStatusUpdate:
        """查询订单最新状态。

        not_found 走指数退避重试，耗尽抛 OrphanOrderError。
        """
        self._ensure_connected()

        snapshot = self._find_trade_with_retry(broker_order_id)
        return self._status_update_from_snapshot(
            snapshot,
            action="get_order_status",
            broker_order_id=broker_order_id,
        )

    def list_open_orders(self) -> list[OrderStatusUpdate]:
        self._ensure_connected()
        try:
            async def fetch_open_order_snapshots():
                return [
                    self._snapshot_trade(trade)
                    for trade in await self._read_open_trades(all_clients=False)
                ]

            snapshots = self._run_on_loop(fetch_open_order_snapshots)
        except (ConnectionError, TimeoutError):
            raise
        except Exception as exc:
            raise ConnectionError(f"IBKR 查询已有订单失败: {exc}") from exc

        return [
            self._status_update_from_snapshot(snapshot, action="list_open_orders")
            for snapshot in snapshots
        ]

    def get_positions(self) -> list[dict]:
        self._ensure_connected()
        diagnostic.mark("POSITION_READ")
        try:
            async def fetch_position_snapshots():
                snapshots = []
                for item in list(self._ib.portfolio(account=self._account_id)):
                    contract = item.contract
                    details = await self._ib.reqContractDetailsAsync(contract)
                    detail = details[0] if details else None
                    qualified = detail.contract if detail else contract
                    security_ids = {
                        str(item.tag): str(item.value)
                        for item in (getattr(detail, "secIdList", None) or [])
                    }
                    snapshots.append({
                        "symbol": qualified.symbol,
                        "local_symbol": qualified.localSymbol,
                        "sec_type": qualified.secType,
                        "stock_type": getattr(detail, "stockType", "") if detail else "",
                        "exchange": qualified.exchange,
                        "primary_exchange": qualified.primaryExchange,
                        "currency": qualified.currency,
                        "con_id": qualified.conId,
                        "isin": security_ids.get("ISIN"),
                        "long_name": detail.longName if detail else qualified.localSymbol,
                        "category": detail.category if detail else "",
                        "subcategory": detail.subcategory if detail else "",
                        "industry": detail.industry if detail else "",
                        "quantity": float(item.position or 0),
                        "average_cost": float(item.averageCost or 0),
                        "current_price": float(item.marketPrice or 0),
                        "market_value": float(item.marketValue or 0),
                        "unrealized_pnl": float(item.unrealizedPNL or 0),
                        "realized_pnl": float(item.realizedPNL or 0),
                    })
                return snapshots

            async def observed_positions():
                with diagnostic.observe_events(self._ib):
                    return await fetch_position_snapshots()

            return self._run_on_loop(observed_positions)
        except (ConnectionError, TimeoutError):
            raise
        except Exception as exc:
            raise ConnectionError(f"IBKR 查询持仓失败: {exc}") from exc

    def get_account_info(self) -> dict:
        self._ensure_connected()
        try:
            async def fetch_account_info():
                values = await self._fresh_account_values()
                if any(item.tag == "accountReady" and str(item.value).lower() == "false"
                       for item in values):
                    diagnostic.mark("ACCOUNT_NOT_READY")
                    raise ConnectionError("IBKR_ACCOUNT_NOT_READY")
                info = {"broker": "ibkr", "account_id": self._account_id}
                for item in values:
                    if item.tag in ("TotalCashValue", "NetLiquidation", "BuyingPower"):
                        info[item.tag] = float(item.value)
                # Dashboard 现金以逐币种 CashBalance 为真值；BASE 是折算汇总，
                # 与各原币行同时使用会重复计算。
                info["cash_balances"] = self._native_cash_balances(values)
                # accountDownloadEnd proves completion of this read, not the
                # effective source time of each cached CashBalance fact.
                info["account_queried_at"] = datetime.now(timezone.utc).isoformat()
                # Preserve a single unambiguous account-level NetLiquidation in
                # its supplied currency; the legacy scalar above is unchanged.
                nav_rows = [item for item in values if item.tag == "NetLiquidation"]
                native = [(item.currency, self._finite_number(item.value)) for item in nav_rows
                          if isinstance(item.currency, str) and len(item.currency) == 3
                          and item.currency.isascii() and item.currency.isalpha() and item.currency.isupper()]
                if native and len(set(native)) == 1 and native[0][1] is not None:
                    currency, amount = native[0]
                    if all(item.currency in {currency, "BASE"} and self._finite_number(item.value) == amount
                           for item in nav_rows):
                        info["native_net_liquidation"] = {
                            "amount": str(Decimal(str(amount))), "currency": currency, "scope": "ACCOUNT",
                            "source": "IBKR_ACCOUNT_DOWNLOAD_NET_LIQUIDATION", "account_bound": True,
                            "observed_at": info["account_queried_at"], "effective_at": None,
                        }
                # Retain only named broker observations, without interpreting
                # AvailableFunds or accrued/settled balances as new principal.
                from collections import defaultdict
                values_by_tag = defaultdict(set)
                native_tags = {"AvailableFunds", "SettledCash", "AccruedCash", "AccruedDividend"}
                for row in values:
                    if (row.tag in native_tags and isinstance(row.currency, str)
                            and row.currency.isascii() and row.currency.isalpha()
                            and row.currency.isupper() and len(row.currency) in {3, 4}):
                        amount = self._finite_number(row.value)
                        if amount is not None:
                            values_by_tag[(row.tag, row.currency)].add(str(amount))
                info["native_account_observations"] = [
                    {"tag": tag, "currency": currency, "amount": next(iter(amounts)),
                     "observed_at": info["account_queried_at"], "effective_at": None}
                    for (tag, currency), amounts in sorted(values_by_tag.items()) if len(amounts) == 1]
                info["cash_as_of"] = None
                info["account_snapshot_complete"] = True  # awaited accountDownloadEnd above
                return info

            return self._run_on_loop(fetch_account_info)
        except (ConnectionError, TimeoutError):
            raise
        except Exception as exc:
            raise ConnectionError(f"IBKR 查询账户摘要失败: {exc}") from exc

    def shutdown(self) -> None:
        # Never block the very loop that must perform cancellation/cleanup.
        if threading.current_thread() is self._thread:
            raise RuntimeError("IBKR_SHUTDOWN_REQUIRES_EXTERNAL_THREAD")
        with self._connection_guard:
            already_closing = self._closing
            self._closing = True  # terminal: this instance can never reopen
            loop, thread = self._loop, self._thread
        if already_closing:
            if not self._shutdown_complete.wait(timeout=self._timeout + 7):
                raise ConnectionError("IBKR_SHUTDOWN_NOT_COMPLETE")
            return

        async def close():
            tasks = set(self._active_calls)
            if self._connection_task is not None and not self._connection_task.done():
                tasks.add(self._connection_task)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if self._ib is not None:
                self._ib.disconnect()
            self._connected = self._account_verified = False

        # No lifecycle lock across cancellation waits or SDK disconnect. If
        # cleanup fails, retain ownership/references and fail closed, not success.
        if loop and loop.is_running():
            self._run_on_loop(close, timeout=self._timeout + 1, _during_shutdown=True)
            loop.call_soon_threadsafe(loop.stop)
            if thread:
                thread.join(timeout=5)
                if thread.is_alive():
                    raise ConnectionError("IBKR_SHUTDOWN_NOT_COMPLETE")
        if loop and not loop.is_closed():
            loop.close()
        with self._connection_guard:
            self._ib = None
            self._connected = self._account_verified = False
            self._loop = self._thread = self._connection_task = None
            self._active_calls.clear()
            self._open_order_sync_lock = self._cash_snapshot_lock = None
            self._shutdown_complete.set()
        logger.info("[IBKR] shutdown 完成")

    # ── orderRef 幂等反查（PRD §3.6.1）──────────────────────

    def recover_order(self, order_ref: str, *, perm_id=None):
        return self.find_order_by_ref(order_ref, known_perm_id=perm_id)

    def find_order_by_ref(self, order_ref: str, *, known_perm_id=None) -> Optional[OrderStatusUpdate]:
        """Fresh account-scoped Open/Executions/Completed recovery, never resend.

        Each positive source is usable even if another query is unavailable.
        Empty snapshots have bounded broker retention and do not prove absence.
        """
        snapshots, executions, sources = [], [], {}
        try:
            snapshots.extend(self.list_open_order_details())
            sources["open"] = "COMPLETE"
        except Exception:
            sources["open"] = "UNAVAILABLE"
        try:
            executions = self.list_execution_details()
            sources["executions"] = "COMPLETE_BROKER_WINDOW"
        except Exception:
            sources["executions"] = "UNAVAILABLE"
        try:
            self._ensure_connected()
            async def completed():
                if getattr(self, "_completed_sync_lock", None) is None:
                    self._completed_sync_lock = asyncio.Lock()
                async with self._completed_sync_lock:
                    try:
                        trades = await asyncio.wait_for(self._ib.reqCompletedOrdersAsync(apiOnly=False), self._timeout)
                        result = []
                        for trade in trades:
                            if str(trade.order.account or "") != self._account_id:
                                continue
                            snapshot = self._snapshot_trade(trade)
                            # ib_async Completed creates OrderStatus.filled=0. Use
                            # actual filledQuantity, not the Filled status label.
                            qty = self._finite_number(getattr(trade.order, "filledQuantity", None))
                            if qty is not None and qty >= 0 and qty.is_integer() and qty <= snapshot["order_snapshot"]["total_quantity"]:
                                snapshot["filled_quantity"] = int(qty)
                            result.append(snapshot)
                        return result
                    except BaseException:
                        self._connected = False
                        self._ib.disconnect()  # isolate late unnumbered completedOrdersEnd
                        raise
            snapshots.extend(self._run_on_loop(completed, timeout=self._timeout + 1))
            sources["completed"] = "COMPLETE_BROKER_WINDOW"
        except Exception:
            sources["completed"] = "UNAVAILABLE"
        def matches(item):
            return item.get("order_ref") == order_ref or (known_perm_id and int(item.get("perm_id") or 0) == int(known_perm_id))
        selected = [item for item in snapshots if matches(item)
                    and item.get("observed_account_id") == self._account_id]
        fills = [item for item in executions if matches(item)
                 and item.get("observed_account_id") == self._account_id]
        identities = {(item.get("perm_id"), item.get("con_id")) for item in selected + fills if item.get("perm_id")}
        if len(identities) > 1:
            return OrderStatusUpdate(None, order_ref, "unknown", raw_response={
                "recovery_sources": sources, "execution_correction": True, "reason": "AMBIGUOUS_IDENTITY"})
        candidates = [self._status_update_from_snapshot(item, action="fresh_recovery", local_order_id=order_ref)
                      for item in selected]
        if fills:
            fill = max(fills, key=lambda item: item.get("cum_quantity") or 0)
            qty = fill.get("cum_quantity")
            if qty is not None and qty >= 0 and qty.is_integer():
                candidates.append(OrderStatusUpdate(
                    str(fill["perm_id"] or fill["order_id"]), order_ref, "partially_filled",
                    filled_quantity=int(qty), avg_filled_price=Decimal(str(fill["avg_price"])) if fill.get("avg_price") else None,
                    raw_response={**fill, "source": "fresh_executions"}))
        if not candidates:
            return None
        priority = {"filled": 6, "cancelled": 5, "rejected": 5, "expired": 5,
                    "partially_filled": 4, "broker_pending": 3, "submitted_to_broker": 2, "unknown": 1}
        result = max(candidates, key=lambda item: (item.filled_quantity if item.filled_quantity is not None else -1, priority.get(item.status, 0)))
        matching_fills = [item for item in fills if item.get("cum_quantity") == result.filled_quantity]
        if matching_fills:
            fill = matching_fills[-1]
            price = Decimal(str(fill["avg_price"])) if fill.get("avg_price") else None
            if price and result.avg_filled_price is None:
                result.avg_filled_price = price
            elif price and result.avg_filled_price.quantize(Decimal("0.0001")) != price.quantize(Decimal("0.0001")):
                result.raw_response["execution_correction"] = True
            result.raw_response["execution_evidence"] = [item for item in fills
                if item.get("cum_quantity") is not None and 0 < item["cum_quantity"] <= result.filled_quantity]
        if any(item.get("pending_price_revision") for item in fills):
            result.raw_response["execution_correction"] = True
        result.raw_response.update(recovery_sources=sources, observed_at=datetime.now(timezone.utc).isoformat())
        return result

    # ── 内部: error callback 处理（M2.5）─────────────────────

    def _install_contract_details_guard(self) -> None:
        """ib_async 2.1 indexes _results directly for STK/bond details.

        A timed-out read is locally retired via the SDK's _endReq. Ignore only
        replies without a live results container, with no growing tombstone set;
        valid requests still use the original callback and reqId. No order hook.
        """
        wrapper = self._ib.wrapper
        if getattr(wrapper, "_wealthpilot_contract_guard", False):
            return
        for name in ("contractDetails", "bondContractDetails"):
            original = getattr(wrapper, name)
            def guarded(req_id, details, _original=original):
                if req_id in wrapper._results:
                    return _original(req_id, details)
            setattr(wrapper, name, guarded)
        wrapper._wealthpilot_contract_guard = True

    def _install_open_order_evidence_hook(self) -> None:
        """Capture ``openOrder`` OrderState before ib_async discards it.

        ``ib_async`` emits ``openOrderEvent`` with only the Trade object, so
        ``OrderState.warningText`` and completed fields are otherwise lost.
        The wrapper remains authoritative; this hook only snapshots plain
        Python evidence before delegating to the original callback.
        """
        wrapper = self._ib.wrapper
        if getattr(wrapper, "_wealthpilot_open_order_hook", False):
            return
        original = wrapper.openOrder

        def capture(order_id, contract, order, order_state):
            account = str(getattr(order, "account", "") or "")
            evidence = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": str(getattr(order_state, "status", "") or ""),
                "warning_text": str(
                    getattr(order_state, "warningText", "") or ""
                ),
                "completed_time": str(
                    getattr(order_state, "completedTime", "") or ""
                ),
                "completed_status": str(
                    getattr(order_state, "completedStatus", "") or ""
                ),
                "account_masked": (
                    f"***{account[-4:]}" if len(account) > 4 else account
                ),
            }
            self._open_order_evidence.setdefault(int(order_id), []).append(evidence)
            return original(order_id, contract, order, order_state)

        wrapper.openOrder = capture
        wrapper._wealthpilot_open_order_hook = True

    def _on_ib_error(self, reqId: int, errorCode: int, errorString: str, contract) -> None:
        """Persist every callback tied to an order submitted by this adapter.

        探针实测发现: errorCode 201（保证金不足）不在 trade.log 里
        （trade.log 显示 errorCode=0），而是通过此 callback 异步到达。
        Cancellation reason、validation warning 和 advanced reject 也必须保留，
        因此不再只记录 200/201。
        """
        if reqId > 0 and reqId in self._submitted_order_ids:
            advanced_reject = ""
            for trade in list(self._ib.trades()):
                if int(getattr(trade.order, "orderId", 0) or 0) == reqId:
                    advanced_reject = str(
                        getattr(trade, "advancedError", "") or ""
                    )
                    break
            prior = self._error_codes.get(reqId, {})
            history = list(prior.get("history", []))
            event = {
                "errorCode": errorCode,
                "errorString": errorString,
                "advancedOrderRejectJson": advanced_reject,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            history.append(event)
            self._error_codes[reqId] = {**event, "history": history}
            logger.warning(
                "[IBKR] error callback: orderId=%d errorCode=%d msg=%s",
                reqId, errorCode, errorString[:200],
            )

    # ── 内部: 状态映射 ───────────────────────────────────────

    def _map_status(self, trade) -> tuple[str, dict]:
        """IB status → (v3.2 状态, raw_response 额外字段)。

        Inactive 走 _map_inactive 做二义性分类（同 tiger 的 _map_expired）。
        """
        ib_status = trade.orderStatus.status
        if ib_status == "Inactive":
            return self._map_inactive(trade)
        return IB_TO_V32_STATUS.get(ib_status, "unknown"), {}

    def _map_inactive(self, trade) -> tuple[str, dict]:
        """Inactive 二义性分流（同 tiger _map_expired 思路）。

        IBKR 的 Inactive ∈ DoneStates，但语义模糊:
        - 下单被拒 → errorCode + message
        - 盘前临时 inactive → 无 error
        - 其他不明情况

        errorCode 双来源合并（M2.5 探针校准）:
        - 来源 1: trade.log 中的 TradeLogEntry.errorCode（大部分 error 走这里）
        - 来源 2: error callback 抓取的 _error_codes[orderId]（201 等异步 error 走这里）
        探针实测: 201 保证金不足时 trade.log errorCode=0，但 error callback 带 201。
        两个来源取并集，任一命中拒单码即判 rejected。

        分流逻辑:
        1. errorCode（来源 1 或 2）命中 REJECTED_ERROR_CODES → rejected
        2. message 命中 REJECTED_KEYWORDS → rejected
        3. 无 error + whyHeld 非空 → broker_pending（临时）
        4. 都不是 → unknown（待人工确认）
        """
        # 来源 1: trade.log
        log_error_code = 0
        log_error_message = ""
        for entry in reversed(trade.log):
            ec = getattr(entry, "errorCode", 0)
            msg = getattr(entry, "message", "")
            if ec != 0:
                log_error_code = ec
                log_error_message = msg
                break
            if msg and not log_error_message:
                log_error_message = msg

        # 来源 2: error callback 映射
        cb_info = self._error_codes.get(trade.order.orderId, {})
        cb_error_code = cb_info.get("errorCode", 0)
        cb_error_message = cb_info.get("errorString", "")

        # 合并: 取非零的那个（如果两个都非零，优先 callback 的，因为它更权威）
        error_code = cb_error_code if cb_error_code != 0 else log_error_code
        error_message = cb_error_message if cb_error_code != 0 else log_error_message

        extras = {
            "inactive_error_code": error_code,
            "inactive_error_message": error_message,
            "inactive_log_error_code": log_error_code,
            "inactive_cb_error_code": cb_error_code,
        }

        # 分支 1: 命中拒单类 errorCode（任一来源）
        if error_code in REJECTED_ERROR_CODES:
            extras["inactive_resolved_as"] = "rejected"
            return "rejected", extras
        # 也查另一个来源（防两个 code 不同但都应判拒单的边缘情况）
        if log_error_code in REJECTED_ERROR_CODES or cb_error_code in REJECTED_ERROR_CODES:
            extras["inactive_resolved_as"] = "rejected"
            return "rejected", extras

        # 分支 2: message 命中拒单关键词 → unknown（降级，不判 rejected）
        # 纪律: rejected 是终态，只有 REJECTED_ERROR_CODES 数字码有权判定。
        # keyword 匹配作为信号保留在 raw_response 里，交人工确认。
        combined_msg = (error_message or "") + " " + (cb_error_message or "")
        if combined_msg.strip():
            msg_lower = combined_msg.lower()
            matched_kw = [kw for kw in REJECTED_KEYWORDS if kw in msg_lower]
            if matched_kw:
                extras["inactive_resolved_as"] = "unknown"
                extras["keyword_matched"] = matched_kw
                extras["keyword_note"] = "message 含拒单关键词但无实测 errorCode，降级为 unknown 待人工确认"
                return "unknown", extras

        # 分支 3: 无 error + whyHeld 非空 → 临时 inactive
        why_held = getattr(trade.orderStatus, "whyHeld", "")
        if error_code == 0 and not error_message and why_held:
            extras["inactive_resolved_as"] = "broker_pending"
            extras["why_held"] = why_held
            return "broker_pending", extras

        # 分支 4: 都不是 → unknown
        extras["inactive_resolved_as"] = "unknown"
        return "unknown", extras

    # ── 内部: 订单查找 ───────────────────────────────────────

    def _read_trade_snapshots(self) -> list[dict]:
        """在 IB loop 内将 session trade 缓存转为普通 Python 快照。"""
        try:
            return self._run_on_loop(
                lambda: [self._snapshot_trade(trade) for trade in self._ib.trades()]
            )
        except (ConnectionError, TimeoutError):
            raise
        except Exception as exc:
            raise ConnectionError(f"IBKR 查询订单缓存失败: {exc}") from exc

    def _find_trade(self, broker_order_id: str) -> Optional[dict]:
        """按 permId（主键）在 snapshots 中查订单，不把 Trade 跨线程返回。

        M2: broker_order_id 是 permId（由 place_order 时等待回填后写入）。
        兼容: 如果是纯数字且 permId 匹配不到，回退查 orderId。
        """
        try:
            perm_id_int = int(broker_order_id)
        except (ValueError, TypeError):
            return None

        snapshots = self._read_trade_snapshots()
        # 优先按 permId 查
        for snapshot in snapshots:
            if snapshot["perm_id"] == perm_id_int:
                return snapshot

        # 兼容回退: 按 orderId 查（M1 存的旧数据可能是 orderId）
        for snapshot in snapshots:
            if snapshot["order_id"] == perm_id_int:
                return snapshot

        return None

    def _find_trade_with_retry(self, broker_order_id: str):
        """带指数退避重试的订单查找。

        耗尽重试后抛 OrphanOrderError（继承 ConnectionError）。
        """
        for attempt in range(NOT_FOUND_MAX_RETRIES + 1):
            snapshot = self._find_trade(broker_order_id)
            if snapshot is not None:
                return snapshot

            if attempt < NOT_FOUND_MAX_RETRIES:
                wait = NOT_FOUND_RETRY_DELAYS[attempt]
                logger.warning(
                    "[IBKR] 订单 %s not_found, retry %d/%d after %ds",
                    broker_order_id, attempt + 1, NOT_FOUND_MAX_RETRIES, wait,
                )
                time.sleep(wait)
                continue

            raise OrphanOrderError(
                f"IB 端订单 {broker_order_id} not_found，"
                f"重试 {NOT_FOUND_MAX_RETRIES} 次后仍失败，可能为本地脏数据"
            )

    def _snapshot_trade(self, trade) -> dict:
        """从 IB Trade 提取跨线程安全的、无 runtime 引用的值对象。"""
        contract = getattr(trade, "contract", None)
        order = trade.order
        status = trade.orderStatus
        order_id = int(order.orderId or 0)
        account = str(getattr(order, "account", "") or "")
        return {
            "order_id": order_id,
            "perm_id": int(order.permId or status.permId or 0),
            "order_ref": order.orderRef or "",
            "observed_account_id": account,
            "ib_status": status.status or "",
            "filled_quantity": self._finite_number(status.filled),
            "avg_filled_price": float(status.avgFillPrice or 0),
            "why_held": status.whyHeld or "",
            "con_id": getattr(contract, "conId", None) if contract else None,
            "contract_symbol": getattr(contract, "symbol", None) if contract else None,
            "contract_exchange": getattr(contract, "exchange", None) if contract else None,
            "contract_currency": getattr(contract, "currency", None) if contract else None,
            "advanced_order_reject_json": str(
                getattr(trade, "advancedError", "") or ""
            ),
            "open_order_callbacks": list(
                self._open_order_evidence.get(order_id, [])
            ),
            "order_snapshot": {
                "action": str(getattr(order, "action", "") or ""),
                "order_type": str(getattr(order, "orderType", "") or ""),
                "total_quantity": int(getattr(order, "totalQuantity", 0) or 0),
                "limit_price": self._finite_number(getattr(order, "lmtPrice", None)),
                "tif": str(getattr(order, "tif", "") or ""),
                "outside_rth": bool(getattr(order, "outsideRth", False)),
                "transmit": bool(getattr(order, "transmit", False)),
                "what_if": bool(getattr(order, "whatIf", False)),
                "account_masked": (
                    f"***{account[-4:]}" if len(account) > 4 else account
                ),
                "client_id": int(getattr(order, "clientId", 0) or 0),
            },
            "log": [
                {
                    "timestamp": (
                        getattr(entry, "time", None).isoformat()
                        if getattr(entry, "time", None) else None
                    ),
                    "status": str(getattr(entry, "status", "") or ""),
                    "error_code": int(getattr(entry, "errorCode", 0) or 0),
                    "message": str(getattr(entry, "message", "") or ""),
                }
                for entry in (trade.log or [])
            ],
        }

    def _map_snapshot_status(self, snapshot: dict) -> tuple[str, dict]:
        ib_status = snapshot["ib_status"]
        if ib_status != "Inactive":
            return IB_TO_V32_STATUS.get(ib_status, "unknown"), {}

        log_error_code = 0
        log_error_message = ""
        for entry in reversed(snapshot["log"]):
            if entry["error_code"]:
                log_error_code = entry["error_code"]
                log_error_message = entry["message"]
                break
            if entry["message"] and not log_error_message:
                log_error_message = entry["message"]

        cb_info = self._error_codes.get(snapshot["order_id"], {})
        cb_error_code = cb_info.get("errorCode", 0)
        cb_error_message = cb_info.get("errorString", "")
        error_code = cb_error_code or log_error_code
        error_message = cb_error_message if cb_error_code else log_error_message
        extras = {
            "inactive_error_code": error_code,
            "inactive_error_message": error_message,
            "inactive_log_error_code": log_error_code,
            "inactive_cb_error_code": cb_error_code,
        }
        if error_code in REJECTED_ERROR_CODES or (
            log_error_code in REJECTED_ERROR_CODES
            or cb_error_code in REJECTED_ERROR_CODES
        ):
            extras["inactive_resolved_as"] = "rejected"
            return "rejected", extras

        combined_msg = f"{error_message or ''} {cb_error_message or ''}".lower()
        matched_kw = [kw for kw in REJECTED_KEYWORDS if kw in combined_msg]
        if matched_kw:
            extras.update({
                "inactive_resolved_as": "unknown",
                "keyword_matched": matched_kw,
                "keyword_note": "message 含拒单关键词但无实测 errorCode，降级为 unknown 待人工确认",
            })
            return "unknown", extras
        if error_code == 0 and not error_message and snapshot["why_held"]:
            extras.update({
                "inactive_resolved_as": "broker_pending",
                "why_held": snapshot["why_held"],
            })
            return "broker_pending", extras
        extras["inactive_resolved_as"] = "unknown"
        return "unknown", extras

    @staticmethod
    def _snapshot_broker_order_id(snapshot: dict) -> str:
        return str(snapshot["perm_id"] or snapshot["order_id"])

    def _build_raw_from_snapshot(self, action: str, snapshot: dict) -> dict:
        mapped, _ = self._map_snapshot_status(snapshot)
        raw = {
            "broker": "ibkr",
            "account_id": self._account_id,
            "observed_account_id": snapshot.get("observed_account_id"),
            "client_id": self._client_id,
            "action": action,
            "outside_rth": False,
            "order_id": snapshot["order_id"],
            "perm_id": snapshot["perm_id"],
            "broker_order_id": self._snapshot_broker_order_id(snapshot),
            "ib_status": snapshot["ib_status"],
            "order_ref": snapshot["order_ref"],
            "mapped_status": mapped,
            "con_id": snapshot["con_id"],
            "contract_symbol": snapshot["contract_symbol"],
            "contract_exchange": snapshot["contract_exchange"],
            "contract_currency": snapshot["contract_currency"],
        }
        if snapshot.get("log"):
            raw["broker_log"] = snapshot["log"]
        if snapshot.get("order_snapshot"):
            raw["broker_order_snapshot"] = snapshot["order_snapshot"]
        if snapshot.get("open_order_callbacks"):
            raw["open_order_callbacks"] = snapshot["open_order_callbacks"]
            raw["open_order_callback"] = snapshot["open_order_callbacks"][-1]
            warning = next((
                item.get("warning_text", "")
                for item in reversed(snapshot["open_order_callbacks"])
                if item.get("warning_text")
            ), "")
            if warning:
                raw["warning_text"] = warning
        if snapshot.get("advanced_order_reject_json"):
            raw["advanced_order_reject_json"] = snapshot[
                "advanced_order_reject_json"
            ]
        callback_error = self._error_codes.get(snapshot["order_id"])
        if callback_error:
            raw["broker_error_code"] = callback_error.get("errorCode")
            raw["broker_error_message"] = callback_error.get("errorString", "")
            raw["broker_error_timestamp"] = callback_error.get("timestamp")
            raw["broker_error_history"] = callback_error.get("history", [])
            if callback_error.get("advancedOrderRejectJson"):
                raw["advanced_order_reject_json"] = callback_error[
                    "advancedOrderRejectJson"
                ]

        terminal_reason = None
        terminal_source = None
        if raw.get("advanced_order_reject_json"):
            terminal_reason = raw["advanced_order_reject_json"]
            terminal_source = "advanced_order_reject_json"
        elif raw.get("broker_error_message"):
            terminal_reason = raw["broker_error_message"]
            terminal_source = "error_callback"
        else:
            for entry in reversed(snapshot.get("log", [])):
                if entry.get("message"):
                    terminal_reason = entry["message"]
                    terminal_source = "trade_log"
                    break
        if (
            not terminal_reason
            and snapshot["ib_status"] in {"Cancelled", "ApiCancelled"}
        ):
            terminal_reason = "UNKNOWN_BROKER_CANCEL"
            terminal_source = "fallback"
        if terminal_reason:
            raw["terminal_reason"] = terminal_reason
            raw["terminal_reason_source"] = terminal_source
        return raw

    def _status_update_from_snapshot(
        self,
        snapshot: dict,
        *,
        action: str,
        broker_order_id: str | None = None,
        local_order_id: str = "",
    ) -> OrderStatusUpdate:
        mapped, extras = self._map_snapshot_status(snapshot)
        raw = self._build_raw_from_snapshot(action, snapshot)
        raw.update(extras)
        raw["observed_account_id"] = snapshot.get("observed_account_id")
        return OrderStatusUpdate(
            broker_order_id=broker_order_id or self._snapshot_broker_order_id(snapshot),
            local_order_id=local_order_id,
            status=mapped,
            filled_quantity=snapshot["filled_quantity"],
            avg_filled_price=(
                Decimal(str(snapshot["avg_filled_price"]))
                if snapshot["avg_filled_price"]
                else None
            ),
            timestamp=int(time.time() * 1000),
            raw_response=raw,
        )

    # ── 内部: permId 工具 ────────────────────────────────────

    @staticmethod
    def _wait_for_perm_id(trade, timeout: float = PERM_ID_WAIT_SECONDS) -> int:
        """等待 Gateway 回填 permId。

        permId 获取时机: placeOrder 返回的 Trade 对象的 order.permId 可能
        仍为 0（Gateway 异步回填）。通过短暂轮询 trade.order.permId 和
        trade.orderStatus.permId 等待回填。

        Returns:
            permId (>0) 或 0（超时未回填，fallback 用 orderId）
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            # permId 可能出现在 order 或 orderStatus 上
            perm = trade.order.permId or trade.orderStatus.permId
            if perm and perm > 0:
                return perm
            time.sleep(PERM_ID_POLL_INTERVAL)
        logger.warning(
            "[IBKR] permId 回填超时 (orderId=%s)，fallback 用 orderId",
            trade.order.orderId,
        )
        return 0

    @staticmethod
    def _get_broker_order_id(trade) -> str:
        """从 Trade 对象获取 broker_order_id（优先 permId）。"""
        perm = trade.order.permId or trade.orderStatus.permId
        if perm and perm > 0:
            return str(perm)
        return str(trade.order.orderId)

    # ── 内部: 通用工具 ───────────────────────────────────────

    @staticmethod
    def _parse_symbol(symbol: str) -> tuple[str, str]:
        """解析 symbol -> (market, pure_symbol)。与 tiger.py 一致。"""
        if ":" in symbol:
            ticker, market = symbol.split(":", 1)
            return market.upper(), ticker
        if "." in symbol:
            market, pure = symbol.split(".", 1)
            return market.upper(), pure
        if symbol.isdigit():
            if len(symbol) in (4, 5):
                return "HK", symbol
            if len(symbol) == 6:
                return "CN", symbol
        return "US", symbol

    def _rejected(
        self,
        request: OrderRequest,
        reason: str,
        action: str,
    ) -> OrderStatusUpdate:
        return OrderStatusUpdate(
            broker_order_id=None,
            local_order_id=request.local_order_id,
            status="rejected",
            filled_quantity=0,
            avg_filled_price=None,
            timestamp=int(time.time() * 1000),
            raw_response=self._build_raw(
                action=action,
                extra={"reason": reason, "symbol": request.symbol},
            ),
        )

    def _build_raw(
        self,
        action: str,
        trade=None,
        extra: dict | None = None,
    ) -> dict:
        """构造 raw_response（对齐 tiger _build_raw + 多 ID 字段）。"""
        r: dict = {
            "broker": "ibkr",
            "account_id": self._account_id,
            "client_id": self._client_id,
            "action": action,
            "outside_rth": False,
        }
        if trade is not None:
            r["order_id"] = trade.order.orderId
            r["perm_id"] = trade.order.permId
            r["broker_order_id"] = self._get_broker_order_id(trade)
            r["ib_status"] = trade.orderStatus.status
            r["order_ref"] = trade.order.orderRef
            mapped, _ = self._map_status(trade)
            r["mapped_status"] = mapped
            # 合约基本信息
            if trade.contract:
                r["con_id"] = getattr(trade.contract, "conId", None)
                r["contract_symbol"] = getattr(trade.contract, "symbol", None)
                r["contract_exchange"] = getattr(trade.contract, "exchange", None)
                r["contract_currency"] = getattr(trade.contract, "currency", None)
        if extra:
            r.update(extra)
        return r
