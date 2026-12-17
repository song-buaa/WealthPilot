"""Private Chat attachment bridge for Hang Seng China statements."""
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

router = APIRouter(prefix="/hang-seng-cn", include_in_schema=False)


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
