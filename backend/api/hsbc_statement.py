"""Private statement bridge. Business validation and commits belong to 4.1."""
import os
import re
import ssl
import time
from http.client import HTTPException as ResponseError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from fastapi import APIRouter, Header, HTTPException, Request as APIRequest
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from pocs.chatgpt_skills.hsbc_statement import STATEMENT_ERRORS, CommitStatement, HSBCPreviewRequest
from pocs.chatgpt_skills.prepare import NoRedirect

router = APIRouter(prefix="/hsbc-statement", include_in_schema=False)
MAX_PDF_BYTES = 4 * 1024 * 1024
DOWNLOAD_TIMEOUT = 10
MAX_PREVIEW_BODY = 65536
PDF_MEDIA_TYPES = {"application/pdf", "application/octet-stream"}
OFFICIAL_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+oaiusercontent\.com")


def _file_host():
    # An operator must pin one exact host observed on the official attachment path.
    host = os.environ.get("WEALTHPILOT_HSBC_CHATGPT_FILE_HOST", "")
    if len(host) > 253 or not OFFICIAL_HOST.fullmatch(host):
        raise HTTPException(503, "HSBC_STATEMENT_NOT_CONFIGURED")
    return host


def _host_observation_enabled():
    return os.environ.get("WEALTHPILOT_HSBC_CHATGPT_HOST_OBSERVE") == "1"


def _official_https_host(file):
    url = file.download_url
    try:
        target = urlsplit(url)
    except ValueError:
        raise HTTPException(422, "HSBC_STATEMENT_INVALID_ATTACHMENT_URL") from None
    if (not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 or c == chr(92) for c in url)
            or target.scheme != "https" or len(target.netloc) > 253 or not OFFICIAL_HOST.fullmatch(target.netloc)
            or target.fragment or not target.path.startswith("/")):
        raise HTTPException(422, "HSBC_STATEMENT_INVALID_ATTACHMENT_URL")
    if file.mime_type not in ("", "application/pdf"):
        raise HTTPException(422, "HSBC_STATEMENT_ATTACHMENT_MIME_UNSUPPORTED")
    return target.netloc


def _read_pdf(file, host):
    if _official_https_host(file) != host:
        raise HTTPException(422, "HSBC_STATEMENT_ATTACHMENT_HOST_MISMATCH")
    url = file.download_url

    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=ssl.create_default_context()))
    try:
        request = Request(url, headers={"Accept": "application/pdf, application/octet-stream",
                                       "Accept-Encoding": "identity"})
        with opener.open(request, timeout=DOWNLOAD_TIMEOUT) as response:
            if response.status != 200:
                raise HTTPException(502, "HSBC_STATEMENT_DOWNLOAD_UNAVAILABLE")
            if response.headers.get_content_type() not in PDF_MEDIA_TYPES:
                raise HTTPException(422, "HSBC_STATEMENT_RESPONSE_MIME_UNSUPPORTED")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise HTTPException(422, "HSBC_STATEMENT_RESPONSE_ENCODING_UNSUPPORTED")
            length = response.headers.get("Content-Length")
            if length is not None and int(length) > MAX_PDF_BYTES:
                raise HTTPException(413, "HSBC_STATEMENT_FILE_TOO_LARGE")
            pdf = bytearray()
            while time.monotonic() < deadline:
                chunk = response.read1(min(65536, MAX_PDF_BYTES + 1 - len(pdf)))
                if len(pdf) + len(chunk) > MAX_PDF_BYTES:
                    raise HTTPException(413, "HSBC_STATEMENT_FILE_TOO_LARGE")
                if not chunk:
                    if length is not None and len(pdf) != int(length):
                        raise HTTPException(422, "HSBC_STATEMENT_RESPONSE_LENGTH_MISMATCH")
                    if not pdf.startswith(b"%PDF-"):
                        raise HTTPException(422, "HSBC_STATEMENT_PDF_SIGNATURE_MISMATCH")
                    return bytes(pdf)
                pdf.extend(chunk)
    except (OSError, ValueError, ResponseError):
        raise HTTPException(502, "HSBC_STATEMENT_DOWNLOAD_UNAVAILABLE") from None
    raise HTTPException(502, "HSBC_STATEMENT_DOWNLOAD_UNAVAILABLE")


def _statement(operation, request, portfolio):
    calibration = getattr(request, "calibration", None) if operation == "preview" else None
    manual_commit = operation == "commit" and request.confirmation.startswith("确认汇丰余额校准 ")
    if _host_observation_enabled() and calibration is None and not manual_commit:
        if operation != "preview":
            raise HTTPException(503, "HSBC_STATEMENT_NOT_CONFIGURED")
        return {"status": "HOST_OBSERVED", "host": _official_https_host(request.file)}

    from app.database import get_session

    host = _file_host() if calibration is None and not manual_commit else None
    if operation == "preview" and calibration is None:
        candidate = _official_https_host(request.file)
        if candidate != host:
            # Only an authenticated caller receives this validated hostname.
            # A different host is never fetched or automatically trusted.
            return {"status": "ATTACHMENT_HOST_NOT_PINNED", "host": candidate}
    try:
        from backend.services.portfolio_history import hsbc_statement_update
    except ImportError:
        raise HTTPException(503, "HSBC_STATEMENT_NOT_CONFIGURED") from None

    pdf = _read_pdf(request.file, host) if operation == "preview" and calibration is None else None
    try:
        with get_session() as session:
            if calibration is not None:
                return hsbc_statement_update.preview_calibration(session, portfolio, calibration)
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
async def preview_statement(request: APIRequest, authorization: str | None = Header(default=None),
                            x_wealthpilot_portfolio: str | None = Header(default=None)):
    from backend.api.wealth import _manual_update_portfolio

    portfolio = await run_in_threadpool(_manual_update_portfolio, authorization, x_wealthpilot_portfolio)
    # A validation response must not reflect the signed URL or another attachment field.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_PREVIEW_BODY:
            raise HTTPException(413, "HSBC_STATEMENT_FILE_TOO_LARGE")
        body.extend(chunk)
    try:
        payload = HSBCPreviewRequest.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "HSBC_STATEMENT_INVALID_INPUT") from None
    return await run_in_threadpool(_statement, "preview", payload, portfolio)


@router.post("/commit")
def commit_statement(request: CommitStatement, authorization: str | None = Header(default=None),
                     x_wealthpilot_portfolio: str | None = Header(default=None)):
    from backend.api.wealth import _manual_update_portfolio

    portfolio = _manual_update_portfolio(authorization, x_wealthpilot_portfolio)
    return _statement("commit", request, portfolio)
