"""S2 USD-M native boundary. No startup registration or credential loader."""
import logging
from hashlib import sha256
import hmac
import json
from urllib.parse import urlencode

from backend.services.broker_sync.binance.client import connect_usdm_transport
from ..s2_entry_recovery import ERRORS, REFUSED, NativeReadError, dispatch, reconcile, finish
from ..s2_execution import RECOVERY, TERMINAL, claim, ledger, observe_result
from ..s2_runtime import command
from ..spot_sizing import number

LOG = logging.getLogger("uvicorn.error.s2_wire")
ORDER = "/fapi/v1/order"
ALGO = "/fapi/v1/algoOrder"
ORDER_ACTIONS = {"ENTRY", "STOP", "TAKE", "EXIT", "CANCEL_ENTRY", "CANCEL_PROTECTION"}
CANCELLATIONS = {"CANCEL_ENTRY", "CANCEL_PROTECTION"}


class S2NativeExecution:
    def __init__(self, config, clock, *, transport=connect_usdm_transport):
        self.config = config
        self.clock = clock
        self.transport = transport
        self._next_proof = 0

    def _request(self, method, path, params, *, authorize=None, result_type=dict, _stage=None):
        if not self.config.https_connect_port:
            raise ValueError("S2_NO_APPROVED_EGRESS")
        # Do not spend the signed request lifetime on the independent
        # on-host proof. Never modify the original 2s evidence deadline.
        protected = method == "POST" and path == ALGO
        if protected:
            if _stage is not None:
                _stage[:] = ["LOCAL_PROOF"]
            started = self.clock()
            try:
                permitted = authorize is not None and authorize() is True
            except Exception:
                LOG.error("component=s2_wire code=PROTECTION_LOCAL_CHECK_FAILED")
                raise
            if not permitted:
                LOG.error("component=s2_wire code=PROTECTION_LOCAL_VETO")
                raise ValueError("S2_EXECUTION_REVOKED")
        stamp = self.clock()
        if protected and not 0 <= stamp - started <= 2000:
            LOG.error("component=s2_wire code=PROTECTION_PROOF_EXPIRED")
            raise ValueError("S2_EXECUTION_REVOKED")
        params = dict(params)
        headers = {"Accept": "application/json"}
        if path != "/fapi/v1/time":
            params.update(timestamp=stamp, recvWindow=2000)
            headers["X-MBX-APIKEY"] = self.config.api_key
        query = urlencode(params)
        if path != "/fapi/v1/time":
            query += "&signature=" + hmac.new(self.config.api_secret.encode(), query.encode(), sha256).hexdigest()
        if not protected and authorize is not None and not authorize():
            raise ValueError("S2_EXECUTION_REVOKED")
        try:
            if protected and _stage is not None:
                _stage[:] = ["TRANSPORT_UNKNOWN"]
            status, response_headers, payload = self.transport(self.config, method, path, query, headers)
            if method == "GET" and status in (418, 429):
                # A throttled read is not negative evidence, even with an empty body.
                delay = 0
                from email.utils import parsedate_to_datetime
                for key, value in (response_headers or {}).items():
                    if key.lower() == "retry-after":
                        try:
                            raw = str(value).strip()
                            delay = (int(raw)*1000 if raw.isascii() and raw.isdecimal() else
                                     int(parsedate_to_datetime(raw).timestamp()*1000)-self.clock())
                        except (TypeError, ValueError, OverflowError, AttributeError, OSError):
                            delay = 0
                raise NativeReadError("THROTTLED",cooldown=max(300_000,delay+1000))
            result = json.loads(payload)
        except NativeReadError:
            raise
        except (OSError, ValueError, TypeError):
            if method == "POST" and path == ALGO:
                LOG.error("component=s2_wire code=PROTECTION_RESPONSE_UNKNOWN")
            raise NativeReadError("TRANSPORT") from None
        if status != 200 and path == ALGO and method == "POST":
            # Native categories are diagnostic facts, never authority to
            # terminalize or retry an ambiguous protection request.
            code = result.get("code") if isinstance(result,dict) else None
            category = {-1021:"CLOCK", -2021:"TRIGGER", -1111:"PRECISION",
                        -4061:"MODE", -2015:"PERMISSION", -4130:"CONFLICT"}.get(code,"UNKNOWN") if type(code) is int else "UNKNOWN"
            if (_stage is not None and category != "UNKNOWN" and status in (400,401,403)
                    and "algoId" not in result and "clientAlgoId" not in result):
                _stage[:] = ["NATIVE_ERROR_"+category]
            LOG.error("component=s2_wire code=PROTECTION_SUBMISSION_%s",category)
        if (status == 400 and path == ALGO and method == "GET" and type(result) is dict
                and type(result.get("code")) is int and result["code"] == -2013
                and "algoId" not in result and "clientAlgoId" not in result):
            # An Algo miss must never enter the flat ENTRY release algorithm.
            raise NativeReadError("ALGO_ABSENT")
        if (status == 400 and path == ORDER and type(result) is dict
                and type(result.get("code")) is int):
            error = result["code"]
            if method == "GET" and error in ERRORS:
                raise NativeReadError(ERRORS[error])
            if method == "POST" and error in REFUSED and "orderId" not in result:
                raise NativeReadError("VALIDATION_" + str(-error))
        if status != 200 or not isinstance(result, result_type):
            reason = "THROTTLED" if status in (418,429) else "PERMISSION" if status in (401,403) else "BAD_RESPONSE"
            raise NativeReadError(reason)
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
        return order, self._trades(order)

    def protection_trades(self, factory, owner, key):
        """Bind a triggered protection to its exact native child order and fills."""
        with factory() as session:
            row = ledger(session, owner).get(key)
        self._scope(owner, row)
        if row["action"] not in {"STOP", "TAKE"}:
            raise ValueError("S2_PROTECTION_REQUIRED")
        protection = self.query(factory, owner, key)
        if protection.get("algoStatus") == "NEW":
            from ..s2_protection_review import check_parent
            check_parent(row,protection)
        symbol = row["intent"]["asset"] + "USDT"
        expected_type = "STOP_MARKET" if row["action"] == "STOP" else "TAKE_PROFIT_MARKET"
        if (protection.get("algoType") != "CONDITIONAL" or protection.get("orderType") != expected_type
                or number(protection["quantity"], positive=True) != number(row["intent"]["quantity"], positive=True)):
            raise ConnectionError("S2_PROTECTION_UNBOUND")
        child_id = str(protection.get("actualOrderId", ""))
        if not child_id:
            if protection.get("algoStatus") not in {"NEW", "CANCELED", "EXPIRED", "REJECTED"}:
                raise ConnectionError("S2_PROTECTION_CHILD_UNKNOWN")
            return protection, None, []
        if not child_id.isascii() or not child_id.isdecimal() or int(child_id) <= 0:
            raise ConnectionError("S2_PROTECTION_CHILD_UNKNOWN")
        child = self._request("GET", ORDER, {"symbol": symbol, "orderId": child_id})
        if (str(child.get("orderId")) != child_id or child.get("symbol") != symbol
                or child.get("side") != "BUY" or child.get("positionSide") != "SHORT"
                or number(child["executedQty"]) > number(protection["quantity"], positive=True)):
            raise ConnectionError("S2_PROTECTION_CHILD_UNBOUND")
        return protection, child, self._trades(child)

    def protection_review(self, factory, owner, stop):
        """Separate signed GETs after a client-id miss; no authority to mutate."""
        from ..s2_protection_review import exposure
        self._scope(owner,stop)
        def current():
            with factory() as db:
                return ledger(db,owner)
        at=self.clock()
        if at < self._next_proof:
            return None
        self._next_proof=at+60_000
        before=current()
        try:
            result=exposure(self,before,owner,stop)
        except NativeReadError as exc:
            self._next_proof=max(self._next_proof,self.clock()+exc.cooldown)
            raise
        if before != current():
            raise ValueError("S2_PROOF_CHANGED")
        return result

    def recover_claim(self, factory, owner, key):
        """Lost response recovery is GET only and never releases a reserved slot."""
        with factory() as session:
            row = ledger(session, owner).get(key)
        self._scope(owner, row)
        if row["state"] == "CLAIMED" and row["action"] == "ENTRY" and row.get("intent",{}).get("funding_mode") == "MANUAL_PREFUND":
            receipt = reconcile(self, factory, owner, row)
            if type(receipt) is str:
                return receipt
        else:
            receipt = self.query(factory, owner, key)
        if row["state"] == "CLAIMED":
            _, path, _ = command(row)
            if (row["action"] == "CANCEL_ENTRY" and receipt.get("status") not in TERMINAL
                    or row["action"] == "CANCEL_PROTECTION" and receipt.get("algoStatus") not in {"CANCELED", "FINISHED", "EXPIRED", "REJECTED"}):
                raise ConnectionError("S2_CANCEL_RESULT_UNKNOWN")
            native_id = self._match(row, receipt, path)
            if row["action"] in {"STOP","TAKE"} and (receipt.get("algoStatus") == "NEW"
                    or row["intent"].get("funding_mode") == "MANUAL_PREFUND"):
                from ..s2_protection_review import check_parent
                check_parent(row, receipt)
            observe_result(
                factory, owner, key, client_id=row["client_id"], state="ACCEPTED",
                native_ref=native_id, proof={"native_ref": native_id, "client_id": row["client_id"], "receipt": receipt},
            )
        return receipt

    def _trades(self, order):
        symbol = order["symbol"]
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
        return batch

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

        fenced = action == "ENTRY" and intent.get("funding_mode") == "MANUAL_PREFUND"
        stamp_after_proof = fenced or action in RECOVERY
        row = claim(factory, owner, intent, action, now=self.clock(), recheck=authorize,
                    _fenced=fenced, reservation_clock=self.clock if stamp_after_proof else None)
        if row is None:
            return "QUERY_ONLY"
        method, path, params = command(row)
        # A diagnostic is not a venue terminal state. Never discard an ambiguous claim.
        stage = ["LOCAL_BEFORE_WIRE"]
        def note():
            if action not in {"STOP","TAKE"}:
                return
            from ..s2_protection_case import record_wire
            record_wire(factory,owner,row,stage[0],self.clock())

        try:
            dispatch_time = []
            local_veto = False
            def handoff():
                nonlocal local_veto
                if not fenced:
                    return authorize()
                # Never invoke transport on an unqualified second check.
                permitted = dispatch(factory, owner, row, self.clock, authorize, dispatch_time)
                # False is returned only after durable EXPIRED_UNSENT.
                local_veto = permitted is False
                return permitted

            options = {"_stage":stage} if action in {"STOP","TAKE"} else {}
            receipt = self._request(method, path, params, authorize=handoff, **options)
            stage[:] = ["RECEIPT_UNVERIFIED"]
            native_id = self._match(row, receipt, path)
            if action in {"STOP","TAKE"}:
                from ..s2_protection_review import check_parent
                check_parent(row, receipt)
        except NativeReadError as err:
            note()
            if fenced and err.reason.startswith("VALIDATION_"):
                finish(factory, owner, row | dict(dispatch="IN_FLIGHT",dispatch_at=dispatch_time[0]),
                       "NATIVE_REJECTION", dict(reason=err.reason, at=self.clock()))
                return "S2_ENTRY_REJECTED"
            return "QUERY_ONLY_ALERT"
        except (ConnectionError, ValueError, TypeError, ArithmeticError, LookupError):
            if action in {"STOP","TAKE"}:
                note()
                LOG.error("component=s2_wire code=PROTECTION_RECEIPT_UNVERIFIED")
            return "S2_ENTRY_REJECTED" if local_veto else "QUERY_ONLY_ALERT"
        observe_result(
            factory, owner, row["key"], client_id=row["client_id"], state="ACCEPTED",
            native_ref=native_id, proof={"native_ref": native_id, "client_id": row["client_id"], "receipt": receipt},
        )
        if action in {"STOP","TAKE"}:
            # Acknowledgement is not protection. Re-read by the original
            # reference without a second dispatch, even on immediate fills.
            try:
                from ..s2_protection_review import check_parent
                parent = self.query(factory, owner, row["key"])
                check_parent(row, parent)
                if parent["algoStatus"]!="NEW":
                    return "S2_PROTECTION_RECONCILIATION_BLOCKED"
            except (OSError, ValueError, TypeError, ArithmeticError, LookupError):
                return "S2_PROTECTION_RECONCILIATION_BLOCKED"
        return "ACCEPTED_VERIFY"
