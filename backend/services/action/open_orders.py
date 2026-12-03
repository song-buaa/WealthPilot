"""Account-bound activity snapshots for advisory reads without order persistence."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import re
from threading import Lock
import time
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.services.action.ownership import portfolio_scope, stored_account_ref
from backend.utils.symbol import normalize_symbol

Broker = Literal["ibkr", "tiger", "binance", "guojin"]
BROKERS = ("ibkr", "tiger", "binance", "guojin")
SYMBOL_PATTERN = r"^(?:[A-Z0-9][A-Z0-9.-]{0,29}:(?:US|HK|LSE|UK|LSEETF)|BTC:CRYPTO|BTCUSDT:SPOT)$"
DIGITAL = "BTCUSDT:SPOT"
MAX_ORDERS = 100
QUERY_SECONDS = 8.0
HTTP_SECONDS = 11.0
ACTIVE = {
    "ibkr": {"ApiPending", "PendingSubmit", "PreSubmitted", "Submitted", "PendingCancel"},
    "tiger": {"PENDING_NEW", "NEW", "HELD", "PARTIALLY_FILLED", "PENDING_CANCEL"},
    "binance": {"NEW", "PENDING_NEW", "PARTIALLY_FILLED", "PENDING_CANCEL"},
}
TERMINAL = {"Filled", "Cancelled", "ApiCancelled", "FILLED", "CANCELED", "CANCELLED",
            "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
EXCHANGE_MARKET = dict.fromkeys(("NYSE", "NASDAQ", "ARCA", "AMEX", "ISLAND", "BATS", "NYSEARCA",
                                 "NASDAQ.NMS", "NASDAQ.NGM", "NASDAQ.NCM", "IEX", "MEMX"), "US")
EXCHANGE_MARKET.update(SEHK="HK", LSE="LSE", LSEETF="LSE")
SOURCE = {"ibkr": "IBKR_ALL_OPEN_ORDERS", "tiger": "TIGER_OPEN_ORDERS", "binance": "BINANCE_SPOT_OPEN_ORDERS"}
_source_locks = {broker: Lock() for broker in SOURCE}


class OpenOrdersQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    broker: Literal["all", "ibkr", "tiger", "binance", "guojin"] = "all"
    symbol: str | None = Field(default=None, pattern=SYMBOL_PATTERN)


class OpenOrder(BaseModel):
    order_ref: str | None
    symbol: str | None
    broker_symbol: str | None
    con_id: int | None
    side: Literal["BUY", "SELL"] | None
    order_type: str | None
    quantity: Decimal | None
    filled_quantity: Decimal | None
    remaining_quantity: Decimal | None
    limit_price: Decimal | None
    currency: str | None
    average_fill_price: Decimal | None
    time_in_force: str | None
    status: str | None


class AccountOpenOrders(BaseModel):
    broker: Broker
    status: Literal["OK", "PARTIAL", "UNAVAILABLE", "NOT_CONNECTED", "OUT_OF_SCOPE"] = "UNAVAILABLE"
    coverage: Literal["COMPLETE", "PARTIAL", "UNKNOWN"] = "UNKNOWN"
    scope: Literal["AUTHORIZED_ACCOUNT", "BTCUSDT_SPOT", "NOT_CONNECTED"]
    account_ref: str | None = None
    queried_at: datetime | None = None
    source: str | None = None
    orders: list[OpenOrder] | None = None
    issues: list[str] = Field(default_factory=list)


class OpenOrdersResult(BaseModel):
    schema_version: Literal["wealthpilot.open-orders.v1"] = "wealthpilot.open-orders.v1"
    status: Literal["OK", "PARTIAL", "UNAVAILABLE"]
    brokers: list[AccountOpenOrders]


def _account(broker, **fields):
    scope = {"binance": "BTCUSDT_SPOT", "guojin": "NOT_CONNECTED"}.get(broker, "AUTHORIZED_ACCOUNT")
    return AccountOpenOrders(broker=broker, scope=scope, source=SOURCE.get(broker), **fields)


def _response(brokers):
    states = {row.status for row in brokers} - {"NOT_CONNECTED", "OUT_OF_SCOPE"}
    if states == {"OK"}:
        status = "OK"
    elif states & {"OK", "PARTIAL"}:
        status = "PARTIAL"
    else:
        status = "UNAVAILABLE"
    return OpenOrdersResult(status=status, brokers=brokers)


def _selected(request):
    return BROKERS if request.broker == "all" else (request.broker,)


def unavailable(request, issue):
    return _response([
        _account(broker, status="NOT_CONNECTED") if broker == "guojin" else _account(broker, issues=[issue])
        for broker in _selected(request)
    ])


def _decimal(value, *, positive=False):
    if value is None or isinstance(value, bool) or len(str(value)) > 80:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    if not result.is_finite() or result < 0 or result >= Decimal("1e19") or (positive and not result):
        return None
    return result


def _label(value, pattern=r"[A-Za-z0-9 _-]{1,24}"):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _symbol(ticker, market):
    return normalize_symbol(ticker, {"UK": "LSE", "LSEETF": "LSE"}.get(market, market))


def _ibkr_ticker(value):
    return _label(str(value or "").strip().upper().replace(" ", "."), r"[A-Z0-9][A-Z0-9.-]{0,29}")


def _ibkr_symbol(row):
    ticker = _ibkr_ticker(row["ticker"])
    if row["sec_type"] not in {"STK", "ETF"} or not ticker:
        return None
    primary = EXCHANGE_MARKET.get(row["primary_exchange"])
    route = EXCHANGE_MARKET.get(row["exchange"])
    if primary and route and primary != route:
        return None
    market = primary or route
    if market:
        return _symbol(ticker, market)
    from backend.services.execution_batch.trusted_instruments import TRUSTED_INSTRUMENTS

    for instrument in TRUSTED_INSTRUMENTS.values():
        if (row["con_id"] == instrument.con_id and row["currency"] == instrument.currency
                and ticker in {instrument.symbol, instrument.local_symbol}):
            return _symbol(instrument.user_alias, "LSE")
    return None


def _order(broker, order_namespace, row):
    ident = row["native_id"]
    ref = None
    if (type(ident) is int and ident > 0) or (isinstance(ident, str) and re.fullmatch(r"[1-9][0-9]{0,24}", ident)):
        ref = "order_" + sha256(repr((broker, order_namespace, str(ident))).encode()).hexdigest()[:24]
    quantity = _decimal(row["quantity"], positive=True)
    filled = _decimal(row["filled_quantity"])
    remaining = _decimal(row["remaining_quantity"])
    if quantity is not None and filled is not None and remaining is not None and filled + remaining != quantity:
        remaining = None
    con_id = row.get("con_id")
    return OpenOrder(
        order_ref=ref, symbol=row["symbol"], broker_symbol=_label(row["ticker"], r"[A-Z0-9][A-Z0-9. -]{0,29}"),
        con_id=con_id if type(con_id) is int and con_id > 0 else None, side=row["side"] if row["side"] in {"BUY", "SELL"} else None,
        order_type=_label(row["order_type"]), currency=_label(row["currency"], r"[A-Z]{3,4}"),
        quantity=quantity, filled_quantity=filled, remaining_quantity=remaining,
        limit_price=_decimal(row["limit_price"], positive=True) if row["order_type"] not in {"MARKET", "MKT"} else None,
        average_fill_price=_decimal(row["average_fill_price"], positive=True) if filled else None,
        time_in_force=_label(row["time_in_force"]), status=_label(row["status"]),
    )


def _ibkr_catalog_symbol(row, instrument):
    ticker = _ibkr_ticker(row["ticker"])
    primary = instrument.get("primary_exchange")
    if (not ticker or type(instrument.get("con_id")) is not int or instrument["con_id"] != row["con_id"]
            or ticker not in {_ibkr_ticker(instrument.get("symbol")), _ibkr_ticker(instrument.get("local_symbol"))}
            or instrument.get("sec_type") != row["sec_type"]
            or not row["currency"] or instrument.get("currency") != row["currency"]
            or not isinstance(primary, str) or primary not in EXCHANGE_MARKET):
        return None
    return _ibkr_symbol({**row, "primary_exchange": primary})


def _ibkr_rows(adapter, deadline):
    rows = adapter.list_active_order_facts(deadline=deadline)
    # The adapter's future wait can extend 1s beyond its SDK deadline.
    # Reserve that time plus projection time so a failed lookup won't hide the snapshot.
    catalog_deadline = deadline - 1.25
    catalog = {}
    result = []
    for row in rows:
        if row["is_whatif"]:
            continue
        symbol = _ibkr_symbol(row)
        con_id = row["con_id"]
        if (symbol is None and not row["primary_exchange"] and row["status"] not in TERMINAL
                and row["sec_type"] in {"STK", "ETF"} and _ibkr_ticker(row["ticker"])
                and row["currency"] and type(con_id) is int and con_id > 0):
            if con_id not in catalog and time.monotonic() < catalog_deadline:
                try:
                    details = adapter.instrument_details({"con_id": con_id}, deadline=catalog_deadline)
                    instrument = details.get("instrument")
                    catalog[con_id] = instrument if isinstance(instrument, dict) else {}
                except Exception:
                    catalog[con_id] = {}
            if con_id in catalog:
                symbol = _ibkr_catalog_symbol(row, catalog[con_id])
        result.append(dict(row, symbol=symbol, native_id=row["perm_id"]))
    return result, False


def _sdk_field(obj, name):
    value = getattr(obj, name, None)
    return getattr(value, "name", value)


def _tiger_rows(service, account):
    orders = service.list_active_orders(limit=MAX_ORDERS)
    if not isinstance(orders, list):
        raise ValueError("BROKER_RESPONSE_INVALID")
    result = []
    for row in orders:
        if str(getattr(row, "account", "")) != account:
            raise ValueError("ACCOUNT_SCOPE_UNVERIFIED")
        contract = getattr(row, "contract", None)
        ticker = getattr(contract, "symbol", None)
        market = _sdk_field(contract, "market")
        sec_type = _sdk_field(contract, "sec_type")
        symbol = (_symbol(ticker, market) if _label(ticker, r"[A-Z0-9][A-Z0-9.-]{0,29}")
                  and market in {"US", "HK", "LSE"} and sec_type in {"STK", "ETF"} else None)
        result.append(dict(
            native_id=getattr(row, "id", None), symbol=symbol, ticker=ticker,
            side=_sdk_field(row, "action"), order_type=_sdk_field(row, "order_type"),
            quantity=getattr(row, "quantity", None), filled_quantity=getattr(row, "filled", None),
            remaining_quantity=getattr(row, "remaining", None), limit_price=getattr(row, "limit_price", None),
            currency=_sdk_field(contract, "currency"), average_fill_price=getattr(row, "avg_fill_price", None),
            time_in_force=_sdk_field(row, "time_in_force"), status=_sdk_field(row, "status"),
        ))
    return result, len(orders) >= MAX_ORDERS


def _binance_rows(client, account):
    from backend.services.broker_sync.binance.client import verify_spot_identity

    verify_spot_identity(client.get("/api/v3/account", {"omitZeroBalances": "true"}), account)
    orders = client.get("/api/v3/openOrders", {"symbol": "BTCUSDT"})
    if not isinstance(orders, list) or any(not isinstance(row, dict) or row.get("symbol") != "BTCUSDT" for row in orders):
        raise ValueError("BROKER_RESPONSE_INVALID")
    result = []
    for row in orders:
        quantity = _decimal(row.get("origQty"), positive=True)
        filled = _decimal(row.get("executedQty"))
        quote = _decimal(row.get("cummulativeQuoteQty"))
        result.append(dict(
            native_id=row.get("orderId"), symbol=DIGITAL, ticker="BTCUSDT",
            side=row.get("side"), order_type=row.get("type"), quantity=quantity, filled_quantity=filled,
            remaining_quantity=quantity - filled if quantity is not None and filled is not None else None,
            limit_price=row.get("price"), currency="USDT",
            average_fill_price=quote / filled if filled and quote is not None else None,
            time_in_force=row.get("timeInForce"), status=row.get("status"),
        ))
    return result, False


def _source(broker, ibkr_factory):
    if broker == "ibkr":
        adapter = ibkr_factory()
        if adapter.broker_name != "ibkr":
            raise ValueError("ACCOUNT_SCOPE_UNVERIFIED")
        return adapter._account_id, lambda deadline: _ibkr_rows(adapter, deadline)
    if broker == "tiger":
        from backend.services.broker_sync.tiger.sync_service import TigerSyncService
        service = TigerSyncService()
        return service.account_id, lambda _deadline: _tiger_rows(service, service.account_id)
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient, configuration
    config = configuration()
    client = BinanceReadonlyClient(config, timeout=2, attempts=1)
    return config.account_id, lambda _deadline: _binance_rows(client, config.account_id)


def _failure(error):
    if isinstance(error, PermissionError) or str(error) == "BINANCE_PERMISSION_DENIED":
        return "BROKER_QUERY_PERMISSION_DENIED"
    if isinstance(error, TimeoutError) or isinstance(error.__cause__, TimeoutError):
        return "BROKER_QUERY_TIMEOUT"
    if str(error) in {"BINANCE_UID_MISSING", "BINANCE_UID_MISMATCH", "BINANCE_ACCOUNT_TYPE_NOT_SPOT",
                      "ACCOUNT_SCOPE_UNVERIFIED"}:
        return "ACCOUNT_SCOPE_UNVERIFIED"
    if str(error) == "BINANCE_RATE_LIMITED":
        return "BROKER_QUERY_RATE_LIMITED"
    return "BROKER_QUERY_UNAVAILABLE"


def _project(broker, ref, order_namespace, fetch, wanted, deadline):
    try:
        if time.monotonic() >= deadline:
            raise TimeoutError
        rows, possibly_truncated = fetch(deadline)
        queried_at = datetime.now(timezone.utc)
        issues, orders = set(), []
        if possibly_truncated:
            issues.add("ORDER_LIMIT_REACHED")
        for row in rows:
            if row["status"] in TERMINAL:
                continue
            item = _order(broker, order_namespace, row)
            if wanted and item.symbol != wanted:
                if item.symbol is None:
                    issues.add("SYMBOL_FILTER_COVERAGE_UNVERIFIED")
                continue
            if (any(getattr(item, field) is None for field in (
                    "order_ref", "symbol", "side", "order_type", "quantity", "filled_quantity",
                    "remaining_quantity", "currency", "time_in_force"))
                    or item.status not in ACTIVE[broker]
                    or ("LIM" in (item.order_type or "") or item.order_type in {"LMT", "LOC"})
                    and item.limit_price is None):
                issues.add("ORDER_FACTS_PARTIAL")
            orders.append(item)
        counts = Counter(item.order_ref for item in orders if item.order_ref is not None)
        for item in orders:
            if item.order_ref is not None and counts[item.order_ref] > 1:
                item.order_ref = None
                issues.add("ORDER_IDENTITY_AMBIGUOUS")
        if len(orders) > MAX_ORDERS:
            issues.add("ORDER_LIMIT_REACHED")
        return _account(broker, account_ref=ref, queried_at=queried_at, orders=orders[:MAX_ORDERS],
                        issues=sorted(issues), status="PARTIAL" if issues else "OK",
                        coverage="PARTIAL" if issues else "COMPLETE")
    except Exception as error:
        return _account(broker, account_ref=ref, queried_at=datetime.now(timezone.utc), issues=[_failure(error)])
    finally:
        _source_locks[broker].release()


def query(db, request, ibkr_factory, *, deadline):
    from app.models import Position
    from backend.services.portfolio_history.imports import owner_scope

    try:
        pid = portfolio_scope(db)
    except ValueError:
        return unavailable(request, "ACCOUNT_SCOPE_UNVERIFIED")
    wanted = request.symbol
    if wanted in {DIGITAL, "BTC:CRYPTO"}:
        wanted = DIGITAL
    elif wanted:
        wanted = _symbol(*wanted.split(":"))
    results, sources = {}, {}
    for broker in _selected(request):
        if broker == "guojin":
            results[broker] = _account(broker, status="NOT_CONNECTED")
            continue
        if wanted and ((broker == "binance") != (wanted == DIGITAL)):
            results[broker] = _account(broker, status="OUT_OF_SCOPE")
            continue
        try:
            account, fetch = _source(broker, ibkr_factory)
        except Exception:
            results[broker] = _account(broker, issues=["BROKER_NOT_CONFIGURED"])
            continue
        try:
            owner_scope(db, pid, broker, account)
        except ValueError:
            results[broker] = _account(broker, issues=["ACCOUNT_SCOPE_UNVERIFIED"])
            continue
        stored_broker = "snowball" if broker == "ibkr" else broker
        position = db.query(Position).filter_by(portfolio_id=pid, broker=stored_broker,
                                               broker_account_id=account, sync_source="api").order_by(Position.id).first()
        ref = stored_account_ref(pid, position or SimpleNamespace(
            broker=stored_broker, broker_account_id=account, platform=broker,
        ))
        sources[broker] = ref, (pid, account), fetch

    db.rollback()  # Release the original SQLite read transaction before external calls.
    if sources:
        executor = ThreadPoolExecutor(max_workers=len(sources))
        try:
            tasks = {}
            for broker, (ref, order_namespace, fetch) in sources.items():
                if _source_locks[broker].acquire(blocking=False):
                    try:
                        task = executor.submit(_project, broker, ref, order_namespace, fetch, wanted, deadline)
                    except RuntimeError:
                        _source_locks[broker].release()
                        results[broker] = _account(broker, account_ref=ref, issues=["BROKER_QUERY_UNAVAILABLE"])
                    else:
                        tasks[task] = (broker, ref)
                else:
                    results[broker] = _account(broker, account_ref=ref, issues=["BROKER_QUERY_BUSY"])
            done, pending = wait(tasks, timeout=max(0, deadline - time.monotonic()))
            for task in done:
                broker, _ = tasks[task]
                results[broker] = task.result()
            for task in pending:
                broker, ref = tasks[task]
                # The in-flight read owns the provider lock until it returns.
                results[broker] = _account(broker, account_ref=ref, queried_at=datetime.now(timezone.utc),
                                           issues=["BROKER_QUERY_TIMEOUT"])
        finally:
            executor.shutdown(wait=False)
    return _response([results[broker] for broker in _selected(request)])
