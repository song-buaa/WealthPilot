"""Dedicated, independently authenticated Hang Seng China SMS receive endpoint."""
from collections import deque
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import os
import secrets
from threading import Lock
import time

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.shared_sqlite import private_file
from backend.services.manual_wealth import BJT
from pocs.chatgpt_skills.prepare import private_token

router = APIRouter(prefix="/hang-seng-cn", include_in_schema=False)
MAX_BODY = 8192
_source_key = "WEALTHPILOT_HANG_SENG_CN_SOURCE_FILE"
_lock = Lock()
_attempts = deque()


class Incoming(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message: str = Field(min_length=1, max_length=2048)


def _auth(authorization):
    from backend.core.demo_mode import PUBLIC_DEMO_MODE
    from backend.services.portfolio_history.hang_seng_cn_sms import Source

    if PUBLIC_DEMO_MODE or _source_key not in os.environ:
        raise HTTPException(503, "HANG_SENG_INGRESS_DISABLED")
    try:
        path = private_file(Path(os.environ[_source_key]))
        if path.stat().st_size > 16384:
            raise ValueError("source configuration limit")
        config = Source.model_validate_json(path.read_bytes())
        token = private_token(config.token_file)
        for key in ("WEALTHPILOT_MANUAL_WEALTH_TOKEN_FILE", "WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE"):
            if os.environ.get(key) and secrets.compare_digest(private_token(os.environ[key]), token):
                raise ValueError("must use a dedicated credential")
    except (ValueError, OSError):
        raise HTTPException(503, "HANG_SENG_INGRESS_DISABLED") from None
    if not authorization or not authorization.isascii() or not secrets.compare_digest(authorization, "Bearer " + token):
        raise HTTPException(403, "HANG_SENG_INGRESS_FORBIDDEN")
    with _lock:
        now = time.monotonic()
        while _attempts and now - _attempts[0] >= 60:
            _attempts.popleft()
        if len(_attempts) >= 30:
            raise HTTPException(429, "HANG_SENG_INGRESS_RATE_LIMIT", headers={"Retry-After": "60"})
        _attempts.append(now)
    return config


def _accept(config, incoming, received_at):
    from app.database import get_session
    from backend.services.portfolio_history.hang_seng_cn import apply_sms
    from backend.services.portfolio_history.hang_seng_cn_sms import parse_sms

    try:
        binding, fact = parse_sms(incoming.message, config.templates)
        with get_session() as session:
            return apply_sms(session, binding, fact, received_at=received_at,
                             message_sha256=sha256(incoming.message.encode()).hexdigest())
    except ValueError as exc:
        code = str(exc)
        if code in {
            "HANG_SENG_SMS_FIELDS_UNVERIFIED", "HANG_SENG_SMS_TEMPLATE_UNVERIFIED",
            "HANG_SENG_ACCOUNT_BINDING_UNVERIFIED", "HANG_SENG_SMS_ACCOUNT_UNVERIFIED",
            "HANG_SENG_SMS_CLOCK_OUT_OF_SCOPE", "HANG_SENG_SMS_SAME_TIME_CONFLICT",
            "HANG_SENG_STORAGE_UNAVAILABLE", "HANG_SENG_FX_UNAVAILABLE",
        }:
            raise HTTPException(422, code) from None
        raise HTTPException(503, "HANG_SENG_INGRESS_UNAVAILABLE") from None
    except Exception:
        raise HTTPException(503, "HANG_SENG_INGRESS_UNAVAILABLE") from None


@router.post("/sms")
async def ingest_sms(request: Request, authorization: str | None = Header(default=None)):
    received_at = datetime.now(BJT)
    config = await run_in_threadpool(_auth, authorization)
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
        raise HTTPException(415, "HANG_SENG_JSON_REQUIRED")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "HANG_SENG_BODY_TOO_LARGE")
        data.extend(chunk)
    try:
        incoming = Incoming.model_validate_json(data)
    except ValidationError:
        # Never echo original SMS text or header values in validation errors.
        raise HTTPException(422, "HANG_SENG_INGRESS_INVALID_INPUT") from None
    return await run_in_threadpool(_accept, config, incoming, received_at)


async def _statement_payload(request, model):
    from backend.api.hsbc_statement import MAX_PREVIEW_BODY

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_PREVIEW_BODY:
            raise HTTPException(413, "HSBC_STATEMENT_FILE_TOO_LARGE")
        body.extend(chunk)
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "HANG_SENG_STATEMENT_INVALID_INPUT") from None


def _statement(operation, payload, portfolio):
    from app.database import get_session
    from backend.api.hsbc_statement import _file_host, _official_https_host, _read_pdf
    from backend.services.portfolio_history import hang_seng_cn_statement_update as update
    from pocs.chatgpt_skills.hang_seng_cn_statement import ERRORS

    try:
        update._config(portfolio)
        pdf = None
        if operation == "preview":
            host = _file_host()
            candidate = _official_https_host(payload.file)
            if candidate != host:
                return {"status": "ATTACHMENT_HOST_NOT_PINNED", "host": candidate}
            pdf = _read_pdf(payload.file, host)
        with get_session() as session:
            if pdf is not None:
                return update.preview_statement(session, portfolio, pdf)
            return update.commit_statement(session, portfolio, payload.preview_token,
                                           payload.fingerprint, payload.confirmation)
    except (ValueError, LookupError) as exc:
        if str(exc) in ERRORS:
            raise HTTPException(409, str(exc)) from None
        raise HTTPException(503, "HANG_SENG_STATEMENT_UNAVAILABLE") from None
    except (OSError, SQLAlchemyError):
        raise HTTPException(503, "HANG_SENG_STATEMENT_UNAVAILABLE") from None


@router.post("/statement/preview")
async def preview_statement(request: Request, authorization: str | None = Header(default=None),
                            x_wealthpilot_portfolio: str | None = Header(default=None)):
    from backend.api.wealth import _manual_update_portfolio
    from pocs.chatgpt_skills.hsbc_statement import PreviewStatement

    pid = await run_in_threadpool(_manual_update_portfolio, authorization, x_wealthpilot_portfolio)
    payload = await _statement_payload(request, PreviewStatement)
    return await run_in_threadpool(_statement, "preview", payload, pid)


@router.post("/statement/commit")
async def commit_statement(request: Request, authorization: str | None = Header(default=None),
                           x_wealthpilot_portfolio: str | None = Header(default=None)):
    from backend.api.wealth import _manual_update_portfolio
    from pocs.chatgpt_skills.hsbc_statement import CommitStatement

    pid = await run_in_threadpool(_manual_update_portfolio, authorization, x_wealthpilot_portfolio)
    payload = await _statement_payload(request, CommitStatement)
    return await run_in_threadpool(_statement, "commit", payload, pid)
