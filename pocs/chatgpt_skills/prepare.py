"""Thin opt-in bridge to a fixed protected loopback prepare endpoint. No DB writes."""
import json
import re
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from urllib.error import HTTPError
from backend.services.action.brokers.base import IBKR_TRADABILITY_HTTP_SECONDS


def _private(path):
    import os, stat
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 16384):
            raise ValueError("ANALYSIS_PREPARE_NOT_CONFIGURED")
        data = source.read(16385)
    if len(data) > 16384:
        raise ValueError("ANALYSIS_PREPARE_NOT_CONFIGURED")
    return data.decode("utf-8")


def private_token(path):
    token = _private(path).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("ANALYSIS_PREPARE_NOT_CONFIGURED")
    return token


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never forward the prepare token to another URL


class PrepareClient:
    def __init__(self, path):
        config = json.loads(_private(path))
        if set(config) != {"base_url", "token_file"}:
            raise ValueError("ANALYSIS_PREPARE_NOT_CONFIGURED")
        url = urlsplit(config["base_url"])
        if (url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or url.username or url.password
                or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError("ANALYSIS_PREPARE_NOT_CONFIGURED")
        self.base = config["base_url"].rstrip("/") + "/api/asset-analysis"
        self.token = private_token(config["token_file"])
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def _call(self, path, body=None, *, base=None, timeout=5, safe_errors=frozenset()):
        request = Request((base or self.base)+path, data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization":"Bearer "+self.token,"Content-Type":"application/json"})
        try:
            with self.opener.open(request, timeout=timeout) as response:
                data = response.read(4*1024*1024+1)
                if len(data) > 4*1024*1024:
                    raise ValueError("ANALYSIS_PREPARE_UNAVAILABLE")
                return json.loads(data)
        except HTTPError as exc:
            with exc:
                try:
                    detail = json.loads(exc.read(4096)).get("detail")
                except (ValueError, AttributeError, OSError):
                    detail = None
            if isinstance(detail, str) and detail in safe_errors:
                raise ValueError(detail) from None
            raise ValueError("ANALYSIS_PREPARE_UNAVAILABLE") from None
        except (OSError, ValueError):
            raise ValueError("ANALYSIS_PREPARE_UNAVAILABLE") from None

    def prepare(self, request_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
            raise ValueError("ANALYSIS_REQUEST_CONFLICT")
        result = self._call("/prepare", {"analysis_request_id":request_id})
        until = time.monotonic()+35
        while result["state"] == "preparing" and time.monotonic() < until:
            time.sleep(.5)
            result = self._call("/requests/"+request_id)
        return result

    def tradability(self, request):
        # Fixed sibling read-only endpoint, same no-redirect loopback token.
        from backend.services.instruments.tradability import TradabilityQuery
        body=TradabilityQuery.model_validate(request).model_dump()
        return self._call('/instrument-tradability',body,
            base=self.base.removesuffix('/asset-analysis')+'/action',
            timeout=IBKR_TRADABILITY_HTTP_SECONDS if body['broker']=='ibkr' else 5)


    def open_orders(self, request):
        from backend.services.action.open_orders import HTTP_SECONDS, OpenOrdersQuery

        body = OpenOrdersQuery.model_validate(request).model_dump(mode="json")
        return self._call("/open-orders", body, base=self.base.removesuffix("/asset-analysis") + "/action",
                          timeout=HTTP_SECONDS)


    def account_sync(self, action, body):
        # A timeout can hide an accepted Run. The caller must query the same request ID.
        safe = {"ACCOUNT_SYNC_NOT_CONFIGURED", "ACCOUNT_SYNC_SCOPE_MISMATCH", "ACCOUNT_SYNC_REQUEST_CONFLICT",
                "ACCOUNT_SYNC_APPROVAL_REQUIRED", "ACCOUNT_SYNC_APPROVAL_EXPIRED", "ACCOUNT_SYNC_APPROVAL_MISMATCH",
                "ACCOUNT_PORTFOLIO_AMBIGUOUS", "ACCOUNT_SYNC_RUN_NOT_FOUND", "ACCOUNT_SYNC_UNAVAILABLE"}
        base = self.base.removesuffix("/asset-analysis") + "/broker-sync/account-sync"
        return self._call(action, body, base=base, safe_errors=safe)
