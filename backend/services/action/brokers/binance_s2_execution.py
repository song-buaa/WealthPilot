"""S2 USD-M native boundary. No startup registration or credential loader."""
from hashlib import sha256
import hmac
import json
from urllib.parse import urlencode

from backend.services.broker_sync.binance.client import connect_usdm_transport
from ..s2_execution import claim, ledger, observe_result
from ..s2_runtime import command
from ..spot_sizing import number

ORDER = "/fapi/v1/order"
ALGO = "/fapi/v1/algoOrder"
ORDER_ACTIONS = {"ENTRY", "STOP", "TAKE", "EXIT", "CANCEL_ENTRY", "CANCEL_PROTECTION"}
CANCELLATIONS = {"CANCEL_ENTRY", "CANCEL_PROTECTION"}


class S2NativeExecution:
    def __init__(self, config, clock, *, transport=connect_usdm_transport):
        self.config = config
        self.clock = clock
        self.transport = transport

    def _request(self, method, path, params, *, authorize=None, result_type=dict):
        if not self.config.https_connect_port:
            raise ValueError("S2_NO_APPROVED_EGRESS")
        stamp = self.clock()
        params = dict(params)
        headers = {"Accept": "application/json"}
        if path != "/fapi/v1/time":
            params.update(timestamp=stamp, recvWindow=2000)
            headers["X-MBX-APIKEY"] = self.config.api_key
        query = urlencode(params)
        if path != "/fapi/v1/time":
            query += "&signature=" + hmac.new(self.config.api_secret.encode(), query.encode(), sha256).hexdigest()
        if authorize is not None and not authorize():
            raise ValueError("S2_EXECUTION_REVOKED")
        try:
            status, _, payload = self.transport(self.config, method, path, query, headers)
            result = json.loads(payload)
        except (OSError, ValueError, TypeError):
            raise ConnectionError("S2_NATIVE_RESULT_UNKNOWN") from None
        if status != 200 or not isinstance(result, result_type):
            raise ConnectionError("S2_NATIVE_RESULT_UNKNOWN")
        return result

    def query(self, factory, owner, key):
        """Read a durable owner-bound reference. Missing order is still unknown."""
        with factory() as session:
            row = ledger(session, owner).get(key)
        self._scope(owner, row)
        _, path, params = command(row)
        if row["action"] in CANCELLATIONS:
            query = params
        elif path == ALGO:
            query = {"clientAlgoId": row["client_id"]}
        else:
            query = {"symbol": params["symbol"], "origClientOrderId": row["client_id"]}
        receipt = self._request("GET", path, query)
        self._match(row, receipt, path)
        return receipt

    def entry_trades(self, factory, owner, key):
        """Exact fills for an owned regular order. Saturated or lagged reads stay unknown."""
        with factory() as session:
            row = ledger(session, owner).get(key)
        self._scope(owner, row)
        if row["action"] not in {"ENTRY", "EXIT"}:
            raise ValueError("S2_REGULAR_ORDER_REQUIRED")
        order = self.query(factory, owner, key)
        symbol = row["intent"]["asset"] + "USDT"
        batch = self._request("GET", "/fapi/v1/userTrades", {
            "symbol": symbol, "orderId": order["orderId"], "limit": 1000,
        }, result_type=list)
        identities = set()
        total = number("0")
        if len(batch) >= 1000:
            raise ConnectionError("S2_TRADE_HISTORY_INCOMPLETE")
        for fill in batch:
            if (type(fill.get("id")) is not int or fill["id"] in identities
                    or fill.get("orderId") != order["orderId"] or fill.get("symbol") != symbol
                    or fill.get("positionSide") != "SHORT" or fill.get("side") != order["side"]
                    or fill.get("commissionAsset") != "USDT"):
                raise ConnectionError("S2_TRADE_HISTORY_UNBOUND")
            identities.add(fill["id"])
            total += number(fill["qty"], positive=True)
            number(fill["commission"])
        if total != number(order["executedQty"]):
            raise ConnectionError("S2_TRADE_HISTORY_INCOMPLETE")
        return order, batch

    def _scope(self, owner, row):
        if not row or row["owner"] != owner or owner[1] != self.config.account_id or row["action"] not in ORDER_ACTIONS:
            raise ValueError("S2_NATIVE_SCOPE_REQUIRED")

    @staticmethod
    def _match(row, receipt, path):
        intent = row["intent"]
        origin = intent.get("cancel_of") if row["action"] in CANCELLATIONS else row
        cid_field, id_field = ("clientAlgoId", "algoId") if path == ALGO else ("clientOrderId", "orderId")
        native_id = str(receipt.get(id_field, ""))
        side = "SELL" if origin["action"] == "ENTRY" else "BUY"
        if (receipt.get(cid_field) != origin["client_id"]
                or receipt.get("symbol") != intent["asset"] + "USDT"
                or receipt.get("positionSide") != "SHORT" or receipt.get("side") != side
                or not native_id.isascii() or not native_id.isdecimal() or int(native_id) <= 0
                or (origin.get("native_ref") is not None and origin["native_ref"] != native_id)):
            raise ConnectionError("S2_NATIVE_RESULT_UNBOUND")
        return native_id

    def execute_once(self, factory, owner, intent, action, *, qualify):
        """Issue one signed request after durable reservation and a fresh independent gate.

        The owner supplies the live qualification, including fresh account scope,
        protection and risk. There is deliberately no default qualification.
        """
        self._scope(owner, {"owner": intent["owner"], "action": action})
        server = self._request("GET", "/fapi/v1/time", {}).get("serverTime")
        if type(server) is not int or abs(server - self.clock()) > 1000:
            return "CLOCK_UNQUALIFIED"
        def authorize():
            now = self.clock()
            return (action != "ENTRY" or intent["ready"] <= now < min(intent["expiry"], intent["ready"] + 60_000)) and qualify(
                owner, intent, action, now,
            ) is True

        row = claim(factory, owner, intent, action, now=self.clock(), recheck=authorize)
        if row is None:
            return "QUERY_ONLY"
        method, path, params = command(row)
        try:
            receipt = self._request(method, path, params, authorize=authorize)
            native_id = self._match(row, receipt, path)
        except (ConnectionError, ValueError):
            return "QUERY_ONLY_ALERT"
        observe_result(
            factory, owner, row["key"], client_id=row["client_id"], state="ACCEPTED",
            native_ref=native_id, proof={"native_ref": native_id, "client_id": row["client_id"], "receipt": receipt},
        )
        return "ACCEPTED_VERIFY"
