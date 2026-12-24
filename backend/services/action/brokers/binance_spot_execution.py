"""Narrow candidate transport for M6 BTCUSDT. No registered runtime entry."""
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import hmac
import json
import re
import time
from urllib.parse import urlencode
from backend.services.broker_sync.binance.client import (
    Configuration, connect_port, connect_spot_transport, verify_spot_identity,
)
from backend.core.env import normalized_optional_env
from .base import BrokerAdapter


def quant_configuration():
    """Read the existing private BTC/M6 configuration without acquiring execution authority."""
    # Account owner is independently bound by the existing readonly contract.
    uid = normalized_optional_env("BINANCE_UID")
    key = normalized_optional_env("BINANCE_QUANT_API_KEY")
    secret = normalized_optional_env("BINANCE_QUANT_API_SECRET")
    # Reuse the already-provisioned owner-only quant credential file; never
    # fall back to the ordinary account-reading key or duplicate secrets in env.
    if key is None and secret is None:
        from pathlib import Path
        import os
        from app.shared_sqlite import private_file
        contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
        if contract:
            path = Path(contract).parent / "binance-quant-credentials.json"
            if path.exists() or path.is_symlink():
                credentials = json.loads(private_file(path,0o600).read_bytes())
                if (not isinstance(credentials,dict) or set(credentials) != {"BINANCE_QUANT_API_KEY","BINANCE_QUANT_API_SECRET"}
                        or any(not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9]{16,256}",value) for value in credentials.values())):
                    raise ValueError("BINANCE_QUANT_CONFIG_REQUIRED")
                key,secret=credentials["BINANCE_QUANT_API_KEY"],credentials["BINANCE_QUANT_API_SECRET"]
    port = connect_port()
    if not uid or not key or not secret or port is None:
        raise ValueError("BINANCE_QUANT_CONFIG_REQUIRED")
    return Configuration(uid, key, secret, port)


@dataclass(frozen=True)
class SpotClaim:
    account: str
    client_id: str
    side: str
    quantity: str
    price: str
    deadline_ms: int
    policy_ref: str
    approval_digest: str
    reserve_usdt: str = "0"
    fee_rate: str = "0"
    sell_price_ceiling: str | None = None


class BinanceSpotExecution(BrokerAdapter):
    """A transport capability with an explicit, durable claim validator.

    The private runtime factory requires separate enablement. No retries of
    writes, generic write routes, or fallback credentials.
    """
    broker_name = "binance"

    def __init__(self, config: Configuration, *, transport, validate_claim, clock=time.time):
        self._account_id = config.account_id
        self._config = config
        self._transport = transport
        self._validate_claim = validate_claim
        self._clock = clock

    @classmethod
    def from_runtime(cls, *, validate_claim, runtime_authorized=False):
        if runtime_authorized is not True or normalized_optional_env("ENABLE_BINANCE_QUANT_SPOT_TRADING") != "true":
            raise ValueError("BINANCE_SPOT_DISABLED")
        config = quant_configuration()
        return cls(config, transport=lambda method, path, query, headers:
                   connect_spot_transport(config, method, path, query, headers),
                   validate_claim=validate_claim)

    def _send(self, method, path, params, signed=True, deadline_ms=None, before_transport=None, *, earn_transfer=None):
        allowed = {("GET", "/api/v3/time"), ("GET", "/api/v3/exchangeInfo"),
                   ("GET", "/api/v3/account"), ("GET", "/sapi/v1/account/apiRestrictions"),
                   ("GET", "/api/v3/order"), ("GET", "/api/v3/myTrades"),
                   ("POST", "/api/v3/order"), ("DELETE", "/api/v3/order")}
        if earn_transfer is not None:
            if (method != "POST" or earn_transfer.account != self._account_id
                    or path != earn_transfer.route() or params != earn_transfer.parameters()
                    or signed is not True or deadline_ms != earn_transfer.deadline_ms):
                raise ValueError("SPOT_ROUTE_UNQUALIFIED")
        elif (method, path) not in allowed or signed is not (path not in {"/api/v3/time", "/api/v3/exchangeInfo"}):
            raise ValueError("SPOT_ROUTE_UNQUALIFIED")
        headers = {"Accept": "application/json"}
        params = dict(params)
        if signed:
            server = self._send("GET", "/api/v3/time", {}, signed=False)
            stamp = server.get("serverTime")
            if type(stamp) is not int or abs(stamp - int(self._clock()*1000)) > 5000:
                raise ValueError("BINANCE_CLOCK_UNQUALIFIED")
            params.update(timestamp=stamp, recvWindow=5000)
            headers["X-MBX-APIKEY"] = self._config.api_key
        query = urlencode(sorted(params.items()))
        if signed:
            query += "&signature=" + hmac.new(self._config.api_secret.encode(), query.encode(), sha256).hexdigest()
        if deadline_ms is not None and int(self._clock()*1000) >= deadline_ms:
            raise ValueError("SPOT_WINDOW_EXPIRED")
        if before_transport is not None:
            before_transport()
        if deadline_ms is not None and int(self._clock()*1000) >= deadline_ms:
            raise ValueError("SPOT_WINDOW_EXPIRED")
        try:
            status, _, raw = self._transport(method, path, query, headers)
            if status != 200:
                raise ConnectionError("BINANCE_RESULT_UNKNOWN")
            return json.loads(raw)
        except (OSError, ValueError, TypeError):
            raise ConnectionError("BINANCE_RESULT_UNKNOWN") from None

    def _identity(self):
        account = self._send("GET", "/api/v3/account", {})
        verify_spot_identity(account, self._account_id)
        restrictions = self._send("GET", "/sapi/v1/account/apiRestrictions", {})
        if account.get("canTrade") is not True or restrictions.get("enableSpotAndMarginTrading") is not True:
            raise ValueError("BINANCE_SPOT_PERMISSION_UNKNOWN")
        return account

    def transfer_earn_cash(self, factory, transfer, *, qualify, opening=None, verify_wallet=None):
        """Use the dedicated owner credential and the append-only Earn claim."""
        from ..m6_earn import Transfer, dispatch_once

        if not isinstance(transfer, Transfer) or transfer.account != self._account_id:
            raise ValueError("M6_EARN_TRANSFER_UNQUALIFIED")
        self._identity()
        if verify_wallet is not None and verify_wallet() is not True:
            raise ValueError("M6_EARN_WALLET_CHANGED")
        return dispatch_once(
            factory, transfer, qualify=qualify,
            send=lambda method, path, params: self._send(
                method, path, params, deadline_ms=transfer.deadline_ms, earn_transfer=transfer,
                before_transport=lambda: self._require_active_earn_authority(qualify, transfer),
            ),
            clock=lambda: int(self._clock() * 1000), opening=opening,
        )

    @staticmethod
    def _require_active_earn_authority(qualify, transfer):
        if qualify(transfer) is not True:
            raise ValueError("M6_EARN_TRANSFER_UNQUALIFIED")

    def _check(self, claim, action, order_id=None, cancel_client_id=None):
        if (claim.account != self._account_id or not re.fullmatch(r"s8-[0-9a-f]{28}", claim.client_id)
                or claim.side not in {"BUY", "SELL"}
                or not self._validate_claim(claim, action, order_id, cancel_client_id)):
            raise ValueError("SPOT_CLAIM_UNQUALIFIED")
        if action in {"submit", "send"} and int(self._clock()*1000) >= claim.deadline_ms:
            raise ValueError("SPOT_WINDOW_EXPIRED")

    def authenticate(self, credentials):
        if credentials:
            raise ValueError("USE_APPROVED_QUANT_CONFIGURATION")
        self._identity()
        return True

    def place_order(self, request):
        if not isinstance(request, SpotClaim):
            raise ValueError("EXACT_SPOT_CLAIM_REQUIRED")
        return self.place(request)

    def cancel_order(self, broker_order_id, *, order_id=None, cancel_client_id=None):
        if not isinstance(broker_order_id, SpotClaim):
            raise ValueError("EXACT_SPOT_CLAIM_REQUIRED")
        return self.cancel(broker_order_id, order_id=order_id, cancel_client_id=cancel_client_id)

    def get_order_status(self, broker_order_id, *, order_id=None):
        if not isinstance(broker_order_id, SpotClaim):
            raise ValueError("EXACT_SPOT_CLAIM_REQUIRED")
        return self.query(broker_order_id, order_id=order_id)

    def get_account_info(self):
        return self._identity()

    def list_open_orders(self):
        raise ValueError("USE_EXISTING_ACCOUNT_READER")

    def get_positions(self):
        raise ValueError("USE_EXISTING_ACCOUNT_READER")

    def _qualification(self, claim, account):
        from ..spot_sizing import number
        quantity = number(claim.quantity, positive=True)
        price = number(claim.price, positive=True)
        fee = number(claim.fee_rate)
        if fee >= 1:
            raise ValueError("SPOT_FEE_BOUND_INVALID")
        info = self._send("GET", "/api/v3/exchangeInfo", {"symbol": "BTCUSDT"}, signed=False)
        symbols = info.get("symbols", [])
        if (len(symbols) != 1 or symbols[0].get("symbol") != "BTCUSDT"
                or symbols[0].get("status") != "TRADING" or symbols[0].get("isSpotTradingAllowed") is not True
                or "LIMIT" not in symbols[0].get("orderTypes", [])):
            raise ValueError("SPOT_PRODUCT_UNQUALIFIED")
        filters = {row["filterType"]: row for row in symbols[0]["filters"]}
        for value, kind, low, high, increment in (
            (quantity, "LOT_SIZE", "minQty", "maxQty", "stepSize"),
            (price, "PRICE_FILTER", "minPrice", "maxPrice", "tickSize"),
        ):
            rule = filters[kind]
            lower, upper, step = (number(rule[key]) for key in (low, high, increment))
            if (lower and value < lower) or (upper and value > upper) or (step and value % step):
                raise ValueError("SPOT_EXCHANGE_FILTER_REJECTED")
        notional = quantity * price
        if not any(name in filters for name in ("NOTIONAL", "MIN_NOTIONAL")):
            raise ValueError("SPOT_NOTIONAL_UNKNOWN")
        for name in ("NOTIONAL", "MIN_NOTIONAL"):
            if name in filters:
                rule = filters[name]
                if notional < number(rule["minNotional"]) or (
                    "maxNotional" in rule and notional > number(rule["maxNotional"])
                ):
                    raise ValueError("SPOT_NOTIONAL_REJECTED")
        balances = {row["asset"]: number(row["free"]) for row in account.get("balances", [])}
        if claim.side == "BUY":
            required = notional * (1 + fee)
            if required > number(claim.reserve_usdt) or required > balances.get("USDT", Decimal(0)):
                raise ValueError("SPOT_FREE_CASH_INSUFFICIENT")
        else:
            if claim.sell_price_ceiling is None:
                raise ValueError("SPOT_SELL_CASH_CEILING_REQUIRED")
            ceiling = number(claim.sell_price_ceiling, positive=True)
            exchange_max = number(filters["PRICE_FILTER"]["maxPrice"])
            if not exchange_max or exchange_max > ceiling:
                raise ValueError("SPOT_SELL_CASH_CEILING_CHANGED")
            if quantity * (1 + fee) > balances.get("BTC", Decimal(0)):
                raise ValueError("SPOT_FREE_BTC_INSUFFICIENT")

    def place(self, claim):
        self._check(claim, "submit")
        account = self._identity()
        self._qualification(claim, account)
        self._check(claim, "submit")
        return self._send("POST", "/api/v3/order", {
            "symbol": "BTCUSDT", "side": claim.side, "type": "LIMIT", "timeInForce": "GTC",
            "quantity": claim.quantity, "price": claim.price, "newClientOrderId": claim.client_id,
            "newOrderRespType": "RESULT",
        }, deadline_ms=claim.deadline_ms, before_transport=lambda: self._check(claim, "send"))

    @staticmethod
    def _order_parameters(claim, order_id):
        if order_id is None:
            return {"symbol": "BTCUSDT", "origClientOrderId": claim.client_id}
        if not re.fullmatch(r"[1-9][0-9]*", str(order_id)):
            raise ValueError("SPOT_ORDER_ID_INVALID")
        return {"symbol": "BTCUSDT", "orderId": str(order_id)}

    def query(self, claim, *, order_id=None):
        self._check(claim, "query", order_id)
        self._identity()
        return self._send("GET", "/api/v3/order", self._order_parameters(claim, order_id))

    def trades(self, claim, order_id):
        self._check(claim, "query", order_id)
        self._identity()
        if order_id is None:
            raise ValueError("SPOT_ORDER_ID_REQUIRED")
        return self._trades_for_order(order_id)

    def _trades_for_order(self, order_id):
        if not re.fullmatch(r"[1-9][0-9]*", str(order_id)):
            raise ValueError("SPOT_ORDER_ID_INVALID")
        params = {"symbol": "BTCUSDT", "orderId": str(order_id)}
        rows = []
        # Without fromId Binance returns the most recent page, not the first page.
        params["fromId"] = 0
        # Binance supports orderId + fromId. Never treat a saturated page as complete.
        for _ in range(100):
            page = self._send("GET", "/api/v3/myTrades", dict(params, limit=1000))
            if not isinstance(page, list) or len(page) > 1000:
                raise ValueError("SPOT_FILL_PAGE_INVALID")
            ids = [int(row["id"]) for row in page]
            if ids != sorted(set(ids)) or (ids and params.get("fromId", 0) > ids[0]):
                raise ValueError("SPOT_FILL_PAGE_INVALID")
            rows.extend(page)
            if len(page) < 1000:
                return rows
            params["fromId"] = ids[-1] + 1
        raise ValueError("SPOT_FILL_COVERAGE_UNKNOWN")

    def cancel(self, claim, *, order_id=None, cancel_client_id=None):
        self._check(claim, "cancel", order_id, cancel_client_id)
        self._identity()
        self._check(claim, "cancel", order_id, cancel_client_id)
        if order_id is None or not re.fullmatch(r"s8c-[0-9a-f]{28}", cancel_client_id or ""):
            raise ValueError("SPOT_CANCEL_IDENTITY_REQUIRED")
        return self._send("DELETE", "/api/v3/order", dict(
            self._order_parameters(claim, order_id), newClientOrderId=cancel_client_id),
            before_transport=lambda: self._check(claim, "cancel_send", order_id, cancel_client_id))
