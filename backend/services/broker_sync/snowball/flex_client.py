"""IBKR Flex v3 download. Never report transport exceptions or credential URLs."""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from http.client import HTTPException
import re
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, build_opener
import xml.etree.ElementTree as ET

from backend.services.portfolio_history.sources import MAX_REPORT


BASE = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/"
PENDING = {"1001", "1003", "1004", "1005", "1006", "1007", "1008", "1009", "1019", "1021"}
AUTH_ERRORS = {"1011", "1012", "1013", "1014", "1015", "1016", "1025"}

_PACING_LOCK = Lock()
_next_request = 0.0


def pace(deadline):
    """One configured Flex token per Backend. Cross-process throttles remain provider-owned."""
    global _next_request
    with _PACING_LOCK:
        now = monotonic()
        slot = max(now, _next_request)
        if slot >= deadline:
            raise FlexError("IBKR_FLEX_BUDGET_EXHAUSTED")
        _next_request = slot + 6.25
    if slot > now:
        sleep(slot - now)


class FlexError(ValueError):
    """Only fixed, safe reason codes may cross the download boundary."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass(frozen=True)
class FlexReport:
    body: bytes
    fetched_at: str


class FlexClient:
    def __init__(self, token, query_id):
        if not re.fullmatch(r"[0-9]{6,100}", token) or not re.fullmatch(r"[0-9]{1,20}", query_id):
            raise FlexError("IBKR_FLEX_CONFIG_INVALID")
        self._token = token
        self._query_id = query_id
        self._opener = build_opener(NoRedirect())

    def _get(self, stage, query, deadline, **dates):
        pace(deadline)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise FlexError("IBKR_FLEX_BUDGET_EXHAUSTED")
        query_string = urlencode(dict(t=self._token, q=query, v=3, **dates))
        try:
            with self._opener.open(BASE + stage + "?" + query_string, timeout=min(5, remaining)) as response:
                body = bytearray()
                while True:
                    if monotonic() >= deadline:
                        raise FlexError("IBKR_FLEX_BUDGET_EXHAUSTED")
                    chunk = response.read1(64 * 1024)
                    if monotonic() >= deadline:
                        raise FlexError("IBKR_FLEX_BUDGET_EXHAUSTED")
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > MAX_REPORT:
                        raise FlexError("IBKR_FLEX_RESPONSE_INVALID")
        except HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 429:
                return None, None, "1018"
            if code in (500, 502, 503, 504):
                raise FlexError("IBKR_FLEX_SERVER_FAILED") from None
            reason = "IBKR_FLEX_AUTH_REJECTED" if code in (401, 403) else "IBKR_FLEX_HTTP_FAILED"
            raise FlexError(reason) from None
        except (OSError, ValueError, HTTPException) as exc:
            if isinstance(exc, FlexError):
                raise
            raise FlexError("IBKR_FLEX_NETWORK_FAILED") from None
        root = parse_xml(body)
        return bytes(body), root, root.findtext("ErrorCode")

    def download(self, start: date, end: date, *, budget=35) -> FlexReport:
        if not 0 <= (end - start).days < 30:
            raise FlexError("IBKR_FLEX_RANGE_INVALID")
        deadline = monotonic() + budget
        dates = dict(fd=start.strftime("%Y%m%d"), td=end.strftime("%Y%m%d"))
        reference = None
        for attempt in range(5):
            if reference is None:
                body, root, error = self._get("SendRequest", self._query_id, deadline, **dates)
                if error is None and root.findtext("Status") == "Success":
                    reference = root.findtext("ReferenceCode")
                    if not re.fullmatch(r"[0-9]{1,40}", reference or ""):
                        raise FlexError("IBKR_FLEX_RESPONSE_INVALID")
                elif error != "1018":
                    raise FlexError(self._reason(error))
            else:
                body, root, error = self._get("GetStatement", reference, deadline)
                if error is None and root.tag == "FlexQueryResponse" and root.find("FlexStatements/FlexStatement") is not None:
                    return FlexReport(body, datetime.now(timezone.utc).isoformat())
                if error not in PENDING | {"1018"}:
                    raise FlexError(self._reason(error))
            delay = 12 if error == "1018" else 7
            if attempt == 4 or monotonic() + delay >= deadline:
                raise FlexError(self._reason(error or "1019"))
            sleep(delay)
        raise AssertionError("unreachable")

    @staticmethod
    def _reason(code):
        if code == "1012":
            return "IBKR_FLEX_TOKEN_EXPIRED"
        if code in AUTH_ERRORS:
            return "IBKR_FLEX_AUTH_REJECTED"
        if code == "1018":
            return "IBKR_FLEX_RATE_LIMITED"
        if code in PENDING:
            return "IBKR_FLEX_REPORT_PENDING"
        return "IBKR_FLEX_RESPONSE_INVALID" if code is None else "IBKR_FLEX_REQUEST_REJECTED"


def parse_xml(body):
    if not body or len(body) > MAX_REPORT or b"\0" in body:
        raise FlexError("IBKR_FLEX_RESPONSE_INVALID")
    try:
        source = body.decode("utf-8-sig")
        if re.search(r"<!DOCTYPE|<!ENTITY", source, re.I):
            raise FlexError("IBKR_FLEX_RESPONSE_INVALID")
        return ET.fromstring(source)
    except (UnicodeError, ET.ParseError):
        raise FlexError("IBKR_FLEX_RESPONSE_INVALID") from None
