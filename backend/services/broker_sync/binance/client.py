"""Official GET-only Binance Spot transport. Authentication never enters logs."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import hmac
import http.client
import json
import re
import ssl
import time
from urllib import error, parse, request

from backend.core.env import normalized_optional_env
from . import valid_asset_code


@dataclass(frozen=True)
class Configuration:
    account_id: str
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    https_connect_port: int | None = None


CONNECT_PORT_ENV = "BINANCE_HTTPS_CONNECT_PORT"


def connect_port():
    port = normalized_optional_env(CONNECT_PORT_ENV)
    if port is not None and (not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535):
        raise ValueError("BINANCE_CONNECT_PROXY_INVALID")
    return int(port) if port is not None else None


def configuration():
    """Consume the existing startup-loaded environment; never open .env here."""
    values = [normalized_optional_env(name) for name in
              ("BINANCE_UID", "BINANCE_API_KEY", "BINANCE_API_SECRET")]
    if not all(values):
        raise ValueError("BINANCE_NOT_CONFIGURED")
    uid, key, secret = values
    if (not re.fullmatch(r"[1-9][0-9]{0,29}", uid)
            or not all(re.fullmatch(r"[A-Za-z0-9]{16,256}", v) for v in (key, secret))):
        raise ValueError("BINANCE_CONFIGURATION_INVALID")
    return Configuration(uid, key, secret, connect_port())


def verify_spot_identity(response, account_id):
    if not isinstance(response, dict):
        raise ValueError("BINANCE_ACCOUNT_RESPONSE_INVALID")
    if response.get("uid") is None:
        raise ValueError("BINANCE_UID_MISSING")
    if str(response["uid"]) != account_id:
        raise ValueError("BINANCE_UID_MISMATCH")
    if response.get("accountType") != "SPOT":
        raise ValueError("BINANCE_ACCOUNT_TYPE_NOT_SPOT")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# History lookups use these exact GET routes. None is called by a sync job.
HISTORY_PARAMS = {
    "/sapi/v1/account/apiRestrictions": set(),
    "/sapi/v1/accountSnapshot": {"type", "startTime", "endTime", "limit"},
    "/sapi/v1/capital/deposit/hisrec": {"startTime", "endTime", "offset", "limit"},
    "/sapi/v1/capital/withdraw/history": {"startTime", "endTime", "offset", "limit"},
    "/sapi/v1/asset/transfer": {"type", "startTime", "endTime", "current", "size"},
}
HELD_CREDIT_PATH = "/sapi/v1/asset/assetDividend"
EARN_PREFIX = "/sapi/v1/simple-earn/flexible/"
EARN_PARAMS = {
    EARN_PREFIX + "personalLeftQuota": {"productId"},
    EARN_PREFIX + "list": {"asset", "current", "size"},
    EARN_PREFIX + "position": {"asset", "current", "size"},
    EARN_PREFIX + "history/rewardsRecord": {"asset", "type", "startTime", "endTime", "current", "size"},
    EARN_PREFIX + "history/subscriptionRecord": {"asset", "startTime", "endTime", "current", "size"},
    EARN_PREFIX + "history/redemptionRecord": {"asset", "startTime", "endTime", "current", "size"},
}


def receipt_candidate(code):
    """Route hint only. Never infer a product, amount or value from this name."""
    if (valid_asset_code(code) and code.startswith("LD") and len(code) > 2
            and not code[2:].startswith("LD")):
        return code[2:]
    return None


def _valid_earn_parameters(path, params, held=()):
    if path == EARN_PREFIX + "personalLeftQuota":
        product = params.get("productId")
        return set(params) == {"productId"} and isinstance(product, str) and bool(re.fullmatch(r"USDT[A-Za-z0-9_-]{1,60}", product))
    if set(params) != EARN_PARAMS[path] or (params["asset"] not in ("USDT", "BTC")
                                           and params["asset"] not in held):
        return False
    if any(type(params[k]) is not int for k in ("current", "size")) or not 1 <= params["current"] <= 20 or not 1 <= params["size"] <= 100:
        return False
    if "type" in params and params["type"] not in {"ALL", "REALTIME", "BONUS", "REWARDS"}:
        return False
    if "startTime" not in params:
        return True
    return (type(params["startTime"]) is int and type(params["endTime"]) is int
            and 0 < params["startTime"] <= params["endTime"] < params["startTime"] + 30 * 86400000)


SPOT_TRANSFER_TYPES = frozenset({
    "MAIN_FUNDING", "FUNDING_MAIN", "MAIN_MARGIN", "MARGIN_MAIN",
    "MAIN_UMFUTURE", "UMFUTURE_MAIN", "MAIN_CMFUTURE", "CMFUTURE_MAIN",
    "MAIN_OPTION", "OPTION_MAIN",
})


def _valid_history_parameters(path, params):
    if not HISTORY_PARAMS[path]:
        return not params
    if set(params) != HISTORY_PARAMS[path]:
        return False
    for key in set(params) - {"type"}:
        if type(params[key]) is not int:
            return False
    if not 0 < params["startTime"] <= params["endTime"] < params["startTime"] + 30 * 86400000:
        return False
    if path == "/sapi/v1/accountSnapshot":
        return params["type"] == "SPOT" and 7 <= params["limit"] <= 30
    if path == "/sapi/v1/asset/transfer":
        kind = params["type"]
        return isinstance(kind, str) and kind in SPOT_TRANSFER_TYPES and 1 <= params["current"] <= 20 and 1 <= params["size"] <= 100
    return 0 <= params["offset"] <= 20000 and 1 <= params["limit"] <= 1000


def connect_spot_transport(config, method, path, query, headers, timeout=6):
    return _connect_transport(config, "api.binance.com", method, path, query, headers, timeout)


def connect_usdm_transport(config, method, path, query, headers, timeout=6):
    return _connect_transport(config, "fapi.binance.com", method, path, query, headers, timeout)


def _connect_transport(config, host, method, path, query, headers, timeout):
    # CONNECT sends only the destination to the local proxy. HTTPSConnection
    # verifies the official endpoint before sending the signed request.
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_default_certs()
    conn = http.client.HTTPSConnection(
        "127.0.0.1", config.https_connect_port, timeout=timeout, context=tls,
    )
    conn.set_tunnel(host, 443)
    try:
        conn.request(method, path + ("?" + query if query else ""), headers=headers)
        with conn.getresponse() as response:
            limit = 65536 if response.status >= 300 else 4 * 1024 * 1024
            return response.status, dict(response.getheaders()), response.read(limit)
    except (OSError, http.client.HTTPException):
        raise ConnectionError("BINANCE_CONNECTION_UNAVAILABLE") from None
    finally:
        conn.close()


CONVERT_HISTORY = "/sapi/v1/convert/tradeFlow"
WALLET_DETAILS = "/sapi/v1/asset/wallet/balance"
UM_ACCOUNT = "/fapi/v3/account"
UM_INCOME = "/fapi/v1/income"
UM_TRADES = "/fapi/v1/userTrades"


def valid_um_symbol(symbol):
    return isinstance(symbol, str) and re.fullmatch(r"[A-Z0-9]{1,22}USDT", symbol) is not None


def _um_window(path, params):
    if path not in (UM_INCOME, UM_TRADES):
        return True
    expected = {"startTime", "endTime", "limit"}
    if path == UM_TRADES:
        expected.add("symbol")
        if not valid_um_symbol(params.get("symbol")):
            return False
    return (set(params) == expected and params["limit"] == 1000
            and all(type(params[k]) is int for k in ("startTime", "endTime", "limit"))
            and 0 < params["startTime"] <= params["endTime"] < params["startTime"] + 7 * 86400000)


class BinanceReadonlyClient:
    HOST = "https://api.binance.com"
    PUBLIC = {"/api/v3/time", "/api/v3/ticker/price", "/api/v3/aggTrades", "/api/v3/ticker/24hr", "/api/v3/klines", "/api/v3/ticker/bookTicker", "/api/v3/exchangeInfo"}
    SIGNED = {"/api/v3/account", "/api/v3/account/commission", "/api/v3/myTrades", "/api/v3/openOrders"} | HISTORY_PARAMS.keys() | EARN_PARAMS.keys() | {HELD_CREDIT_PATH, WALLET_DETAILS, UM_ACCOUNT, UM_INCOME, UM_TRADES, CONVERT_HISTORY}

    def __init__(self, config, *, transport=None, clock=time.time, sleep=time.sleep, timeout=6, attempts=2):
        self.config = config
        self.transport = transport or self._send
        self.clock, self.sleep = clock, sleep
        self.timeout, self.attempts = timeout, attempts
        self.owner_verified = False
        self.offset_ms = None
        self.retry_after = None
        self.held_flexible_candidates = frozenset()
        self.verified_flexible_underlyings = set()
        self._listed_flexible_ids = {}
        self._held_positions = {}
        self._linked_payouts = {}

    @classmethod
    def public_market_data(cls, *, timeout=2):
        return cls(Configuration("", "", "", connect_port()), timeout=timeout, attempts=1)

    def _send(self, path, query, headers):
        if path in (UM_ACCOUNT, UM_INCOME, UM_TRADES):
            if not self.config.https_connect_port:
                raise ValueError("BINANCE_CONNECTION_UNAVAILABLE")
            return connect_usdm_transport(self.config, "GET", path, query, headers, timeout=self.timeout)
        if self.config.https_connect_port is not None:
            return self._send_via_connect(path, query, headers)
        # urllib's non-debug transport does not log authenticated request URLs.
        opener = request.build_opener(request.ProxyHandler({}), NoRedirect())
        req = request.Request(self.HOST + path + ("?" + query if query else ""),
                              headers=headers, method="GET")
        try:
            with opener.open(req, timeout=self.timeout) as response:
                return response.status, dict(response.headers), response.read(4 * 1024 * 1024)
        except error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read(65536)
        except (OSError, error.URLError):
            raise ConnectionError("BINANCE_CONNECTION_UNAVAILABLE") from None

    def _send_via_connect(self, path, query, headers):
        return connect_spot_transport(self.config, "GET", path, query, headers, self.timeout)

    def server_time(self):
        value = self.get("/api/v3/time")
        stamp = value.get("serverTime") if isinstance(value, dict) else None
        if type(stamp) is not int or stamp <= 0:
            raise ValueError("BINANCE_RESPONSE_INVALID")
        self.offset_ms = stamp - int(self.clock() * 1000)
        if abs(self.offset_ms) > 300000:
            raise ValueError("BINANCE_CLOCK_SKEW")
        return stamp

    def exchange_time_ms(self):
        if self.offset_ms is None:
            raise ValueError("BINANCE_CLOCK_SKEW")
        return int(self.clock() * 1000) + self.offset_ms

    def _bind_held_payout(self, params, data):
        """A second signed Spot-linked subscription proves scope for a native credit read."""
        asset = params["asset"]
        primary = self._held_positions.get(asset)
        if (not primary or self._listed_flexible_ids.get(asset) != primary
                or not isinstance(data, dict) or params.get("current") != 1):
            return
        self._linked_payouts.pop(asset, None)
        if type(data.get("total")) is not int or not isinstance(data.get("rows"), list):
            return
        from .earn import successful_spot_subscription
        if (not 0 < len(data["rows"]) == data["total"] <= params["size"]
                or not 0 <= self.exchange_time_ms()-params["endTime"] <= 300000):
            return
        starts, auto = [], []
        end = params["endTime"]
        for row in data["rows"]:
            if not successful_spot_subscription(row, asset) or not params["startTime"] <= row["time"] <= end:
                continue
            if row["productId"] != primary:
                starts.append(row["time"])
            elif row.get("type") == "AUTO" and end-86400000 < row["time"]:
                auto.append(row["time"])
        if not starts:
            return
        earliest = end - 7*86400000 + 1
        if auto and min(starts) < max(auto):
            # An older, separate signed Spot subscription can remain pertinent
            # only while a fresh AUTO for this verified holding is still seen.
            # The credit GET remains a one-use, same-asset, seven-day maximum.
            self._linked_payouts[asset] = (max(min(starts), earliest), end)
        elif any(stamp >= earliest for stamp in starts):
            self._linked_payouts[asset] = (min(stamp for stamp in starts if stamp >= earliest), end)

    def _authorize_held_payout(self, params, allowed):
        if (set(params) != allowed or not valid_asset_code(params["asset"])
                or type(params["limit"]) is not int or params["limit"] != 500
                or type(params["startTime"]) is not int or type(params["endTime"]) is not int
                or not 0 < params["startTime"] <= params["endTime"] < params["startTime"]+7*86400000
                or params["asset"] not in self.held_flexible_candidates
                or params["asset"] not in self._linked_payouts):
            raise ValueError("BINANCE_PARAMETER_REJECTED")
        start, end = self._linked_payouts[params["asset"]]
        if (params["endTime"] != end or params["startTime"] != start
                or not 0 <= self.exchange_time_ms()-end <= 300000):
            raise ValueError("BINANCE_PARAMETER_REJECTED")
        del self._linked_payouts[params["asset"]]

    def get(self, path, parameters=None):
        if path == "/api/v3/account":
            self.owner_verified = False
            self.held_flexible_candidates = frozenset()
            self.verified_flexible_underlyings.clear()
            self._listed_flexible_ids.clear()
            self._held_positions.clear()
            self._linked_payouts.clear()
        if path not in self.PUBLIC | self.SIGNED or (path == "/sapi/v1/asset/transfer" and not parameters):
            raise ValueError("BINANCE_READONLY_ENDPOINT_REQUIRED")
        params = dict(parameters or {})
        allowed = {
            "/api/v3/time": set(), "/api/v3/account": {"omitZeroBalances"},
            "/api/v3/account/commission": {"symbol"},
            "/api/v3/myTrades": {"symbol", "fromId", "limit"},
            "/api/v3/openOrders": {"symbol"},
            "/api/v3/ticker/price": {"symbol"}, "/api/v3/aggTrades": {"symbol", "limit"},
            "/api/v3/ticker/24hr": {"symbol"}, "/api/v3/ticker/bookTicker": {"symbol"},
            "/api/v3/exchangeInfo": {"symbol"},
            "/api/v3/klines": {"symbol", "interval", "limit", "startTime", "endTime"},
            WALLET_DETAILS: {"needBalanceDetail"}, UM_ACCOUNT: set(),
            UM_INCOME: {"startTime", "endTime", "limit"},
            UM_TRADES: {"startTime", "endTime", "limit", "symbol"},
            CONVERT_HISTORY: {"startTime", "endTime", "limit"},
            HELD_CREDIT_PATH: {"asset", "startTime", "endTime", "limit"},
            **HISTORY_PARAMS,
            **EARN_PARAMS,
        }[path]
        if path in (UM_INCOME, UM_TRADES) and (
                not self.owner_verified or not _um_window(path, params)
                or params["endTime"] >= self.exchange_time_ms()):
            raise ValueError("BINANCE_PARAMETER_REJECTED")
        if path == CONVERT_HISTORY and not (
                self.owner_verified and set(params) == allowed
                and all(type(v) is int for v in params.values()) and params["limit"] == 1000
                and 0 < params["startTime"] <= params["endTime"] < params["startTime"] + 30*86400000
                and params["endTime"] < self.exchange_time_ms()):
            raise ValueError("BINANCE_PARAMETER_REJECTED")
        if path in {WALLET_DETAILS, UM_ACCOUNT} and (
                not self.owner_verified or params != ({"needBalanceDetail":"true"} if path == WALLET_DETAILS else {})):
            raise ValueError("BINANCE_PARAMETER_REJECTED")
        if path == HELD_CREDIT_PATH:
            self._authorize_held_payout(params, allowed)
        if (set(params) - allowed or (path in HISTORY_PARAMS and not _valid_history_parameters(path, params))
                or (path in EARN_PARAMS and not _valid_earn_parameters(path, params, self.held_flexible_candidates))):
            raise ValueError("BINANCE_PARAMETER_REJECTED")
        if path in {"/api/v3/openOrders","/api/v3/account/commission"} and params.get("symbol") != "BTCUSDT":
            raise ValueError("BINANCE_SYMBOL_UNSUPPORTED")
        if "symbol" in params and path != UM_TRADES:
            symbol = params["symbol"]
            allowed_symbol = isinstance(symbol, str) and (
                (symbol.endswith("USDT") and valid_asset_code(symbol[:-4])) if path == "/api/v3/aggTrades"
                else symbol in {"BTCUSDT", "USDCUSDT"} or
                (path == "/api/v3/klines" and symbol.endswith("USDT")
                 and symbol[:-4] in self.verified_flexible_underlyings))
            if not allowed_symbol or path == "/api/v3/myTrades" and symbol != "BTCUSDT":
                raise ValueError("BINANCE_SYMBOL_UNSUPPORTED")
        if path in {"/api/v3/ticker/24hr", "/api/v3/ticker/bookTicker", "/api/v3/exchangeInfo"} and params.get("symbol") != "BTCUSDT":
            raise ValueError("BINANCE_SYMBOL_UNSUPPORTED")
        monthly = (path == "/api/v3/klines" and params.get("interval") == "1M"
                   and set(params) == {"symbol", "interval", "limit", "endTime"}
                   and params.get("limit") == 10 and type(params.get("limit")) is int)
        flexible_close = (path == "/api/v3/klines" and isinstance(params.get("symbol"), str)
                          and params["symbol"].endswith("USDT")
                          and params["symbol"][:-4] in self.verified_flexible_underlyings
                          and set(params) == allowed and params["interval"] == "1m" and params["limit"] == 1
                          and type(params["endTime"]) is int and type(params["startTime"]) is int
                          and params["endTime"] == params["startTime"]+59999
                          and (params["endTime"]+1+28800000) % 86400000 == 0
                          and params["endTime"] < self.exchange_time_ms())
        if path == "/api/v3/klines" and (
            (params.get("symbol") != "BTCUSDT" and not flexible_close)
            or (params.get("interval") != "1m" and not monthly)
            or type(params.get("limit")) is not int or not 1 <= params["limit"] <= 500
            or any(type(params[k]) is not int or params[k] <= 0 for k in ("startTime", "endTime") if k in params)
        ):
            raise ValueError("BINANCE_PARAMETER_REJECTED")
        signed = path in self.SIGNED
        if signed and not self.config.api_key:
            raise ValueError("BINANCE_READONLY_ENDPOINT_REQUIRED")
        if signed and self.offset_ms is None:
            self.server_time()
        for attempt in range(self.attempts):
            values = dict(params)
            headers = {"Accept": "application/json"}
            if signed:
                values.update(timestamp=self.exchange_time_ms(), recvWindow=5000)
                headers["X-MBX-APIKEY"] = self.config.api_key
            query = parse.urlencode(sorted(values.items()))
            if signed:
                digest = hmac.new(self.config.api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
                query += "&signature=" + digest
            try:
                status, response_headers, body = self.transport(path, query, headers)
            except (OSError, ConnectionError):
                if attempt + 1 < self.attempts:
                    self.sleep(.25)
                    continue
                raise ValueError("BINANCE_CONNECTION_UNAVAILABLE") from None
            if status in {418, 429}:
                retry = response_headers.get("Retry-After", response_headers.get("retry-after"))
                try:
                    self.retry_after = max(0, int(retry))
                except (ValueError, TypeError):
                    try:
                        self.retry_after = max(0, int(parsedate_to_datetime(retry).timestamp() - self.clock()))
                    except (ValueError, TypeError, AttributeError):
                        self.retry_after = None
                # Never spend a lease sleeping through a remote rate-limit window.
                raise ValueError("BINANCE_RATE_LIMITED")
            if status >= 500 and attempt + 1 < self.attempts:
                self.sleep(.25)
                continue
            try:
                data = json.loads(body)
            except (ValueError, TypeError):
                raise ValueError("BINANCE_RESPONSE_INVALID") from None
            code = data.get("code") if isinstance(data, dict) else None
            if code == -1021 and signed and attempt + 1 < self.attempts:
                self.server_time()
                continue
            if code == -1021:
                raise ValueError("BINANCE_CLOCK_SKEW")
            if code == -1022:
                raise ValueError("BINANCE_SIGNATURE_INVALID")
            if status in {401, 403, 451} or code in {-2014, -2015}:
                raise ValueError("BINANCE_PERMISSION_DENIED")
            wrapped_snapshot = path == "/sapi/v1/accountSnapshot" and code == 200
            if status != 200 or (code is not None and not wrapped_snapshot):
                raise ValueError("BINANCE_SOURCE_UNAVAILABLE")
            if path == "/api/v3/account":
                # The GET capability for an additional native asset is bound to
                # THIS signed account response, never a caller-supplied symbol.
                verify_spot_identity(data, self.config.account_id)
                from .earn import receipt_assets
                self.held_flexible_candidates = receipt_assets(data)
                self.owner_verified = True
            if path in {EARN_PREFIX+"position", EARN_PREFIX+"list"} and params["asset"] in self.held_flexible_candidates:
                asset = params["asset"]
                self._linked_payouts.pop(asset, None)
                self._held_positions.pop(asset, None)
                if path.endswith("/list"):
                    self._listed_flexible_ids.pop(asset, None)
                if (isinstance(data, dict) and type(data.get("total")) is int
                        and data["total"] == 1 and params["current"] == 1
                        and isinstance(data.get("rows"), list) and len(data["rows"]) == 1
                        and isinstance(data["rows"][0], dict) and data["rows"][0].get("asset") == asset
                        and isinstance(data["rows"][0].get("productId"), str) and data["rows"][0]["productId"]):
                    row = data["rows"][0]
                    if path.endswith("/list") and row.get("canRedeem") is True:
                        self._listed_flexible_ids[asset] = row["productId"]
                    elif path.endswith("/position"):
                        self.verified_flexible_underlyings.add(asset)
                        from .earn import can_trace_payout
                        if can_trace_payout(row):
                            self._held_positions[asset] = row["productId"]
            if path == EARN_PREFIX+"history/subscriptionRecord":
                self._bind_held_payout(params, data)
            return data
        raise ValueError("BINANCE_SOURCE_UNAVAILABLE")
