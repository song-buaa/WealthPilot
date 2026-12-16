"""Private statement bridge. Business validation and commits belong to 4.1."""
import os
import re
import ssl
import time
from http.client import HTTPException as ResponseError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from fastapi import APIRouter, Header, HTTPException

from pocs.chatgpt_skills.hsbc_statement import STATEMENT_ERRORS, CommitStatement, PreviewStatement
from pocs.chatgpt_skills.prepare import NoRedirect

router = APIRouter(prefix="/hsbc-statement", include_in_schema=False)
MAX_PDF_BYTES = 4 * 1024 * 1024
DOWNLOAD_TIMEOUT = 10


def _file_host():
    # An operator must pin one exact host observed on the official attachment path.
    host = os.environ.get("WEALTHPILOT_HSBC_CHATGPT_FILE_HOST", "")
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+oaiusercontent\.com", host):
        raise HTTPException(503, "HSBC_STATEMENT_NOT_CONFIGURED")
    return host


def _read_pdf(file, host):
    url = file.download_url
    try:
        target = urlsplit(url)
    except ValueError:
        raise HTTPException(422, "HSBC_STATEMENT_INVALID_FILE") from None
    if (not url.isascii() or any(c.isspace() or ord(c) < 32 or c in "\\\x7f" for c in url)
            or target.scheme != "https" or target.netloc != host or target.fragment
            or not target.path.startswith("/") or file.mime_type not in ("", "application/pdf")):
        raise HTTPException(422, "HSBC_STATEMENT_INVALID_FILE")

    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=ssl.create_default_context()))
    try:
        request = Request(url, headers={"Accept": "application/pdf, application/octet-stream",
                                       "Accept-Encoding": "identity"})
        with opener.open(request, timeout=DOWNLOAD_TIMEOUT) as response:
            if response.status != 200:
                raise HTTPException(502, "HSBC_STATEMENT_DOWNLOAD_UNAVAILABLE")
            if (response.headers.get_content_type() not in ("application/pdf", "application/octet-stream")
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise HTTPException(422, "HSBC_STATEMENT_INVALID_FILE")
            length = response.headers.get("Content-Length")
            if length is not None and int(length) > MAX_PDF_BYTES:
                raise HTTPException(413, "HSBC_STATEMENT_FILE_TOO_LARGE")
            pdf = bytearray()
            while time.monotonic() < deadline:
                chunk = response.read1(min(65536, MAX_PDF_BYTES + 1 - len(pdf)))
                if len(pdf) + len(chunk) > MAX_PDF_BYTES:
                    raise HTTPException(413, "HSBC_STATEMENT_FILE_TOO_LARGE")
                if not chunk:
                    if (length is not None and len(pdf) != int(length)) or not pdf.startswith(b"%PDF-"):
                        raise HTTPException(422, "HSBC_STATEMENT_INVALID_FILE")
                    return bytes(pdf)
                pdf.extend(chunk)
    except (OSError, ValueError, ResponseError):
        raise HTTPException(502, "HSBC_STATEMENT_DOWNLOAD_UNAVAILABLE") from None
    raise HTTPException(502, "HSBC_STATEMENT_DOWNLOAD_UNAVAILABLE")


def _statement(operation, request, authorization, requested_portfolio):
    from app.database import get_session
    from backend.api.wealth import _manual_update_portfolio

    portfolio = _manual_update_portfolio(authorization, requested_portfolio)
    host = _file_host()
    try:
        from backend.services.portfolio_history import hsbc_statement_update
    except ImportError:
        raise HTTPException(503, "HSBC_STATEMENT_NOT_CONFIGURED") from None

    pdf = _read_pdf(request.file, host) if operation == "preview" else None
    try:
        with get_session() as session:
            if pdf is not None:
                return hsbc_statement_update.preview_statement(session, portfolio, pdf)
            return hsbc_statement_update.commit_statement(session, portfolio, request.preview_token,
                                                  request.fingerprint, request.confirmation)
    except (ValueError, LookupError) as exc:
        code = str(exc)
        if code in STATEMENT_ERRORS:
            raise HTTPException(503 if code == "HSBC_STATEMENT_STORAGE_UNAVAILABLE" else 409, code) from None
        raise HTTPException(503, "HSBC_STATEMENT_UNAVAILABLE") from None


@router.post("/preview")
def preview_statement(request: PreviewStatement, authorization: str | None = Header(default=None),
                      x_wealthpilot_portfolio: str | None = Header(default=None)):
    return _statement("preview", request, authorization, x_wealthpilot_portfolio)


@router.post("/commit")
def commit_statement(request: CommitStatement, authorization: str | None = Header(default=None),
                     x_wealthpilot_portfolio: str | None = Header(default=None)):
    return _statement("commit", request, authorization, x_wealthpilot_portfolio)
