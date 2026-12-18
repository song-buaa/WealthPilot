"""Protected loopback bridge for manual Guojin account observations."""
import os

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from pocs.chatgpt_skills.guojin_manual import ERRORS, PreviewGuojinManualUpdate
from pocs.chatgpt_skills.manual_wealth import CommitManualWealthUpdate

router = APIRouter(prefix="/guojin-manual", include_in_schema=False)
MAX_BODY = 256 * 1024


async def _payload(request, model):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "GUOJIN_MANUAL_INVALID_INPUT")
        body.extend(chunk)
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "GUOJIN_MANUAL_INVALID_INPUT") from None


def _dispatch(operation, payload, portfolio_id):
    from app.database import get_session

    try:
        from backend.services.broker_sync.guojin import manual_management
    except ImportError:
        raise HTTPException(503, "GUOJIN_MANUAL_NOT_CONFIGURED") from None
    try:
        with get_session() as session:
            if operation == "preview":
                return manual_management.preview(session, portfolio_id,
                                                 payload.request.model_dump(mode="json", exclude_unset=True))
            return manual_management.commit(session, portfolio_id, payload.preview_token,
                                            payload.fingerprint, payload.confirmation)
    except (ValueError, LookupError) as exc:
        code = str(exc)
        if code in ERRORS:
            raise HTTPException(409, code) from None
        raise HTTPException(503, "GUOJIN_MANUAL_UNAVAILABLE") from None
    except (OSError, SQLAlchemyError):
        raise HTTPException(503, "GUOJIN_MANUAL_UNAVAILABLE") from None


async def _bridge(operation, request, model, authorization, requested_portfolio):
    from backend.api.wealth import _manual_update_portfolio

    if os.environ.get("WEALTHPILOT_GUOJIN_MANUAL_UPDATE_ENABLED") != "1":
        raise HTTPException(503, "GUOJIN_MANUAL_NOT_CONFIGURED")
    portfolio_id = await run_in_threadpool(_manual_update_portfolio, authorization, requested_portfolio)
    payload = await _payload(request, model)
    return await run_in_threadpool(_dispatch, operation, payload, portfolio_id)


@router.post("/preview")
async def preview(request: Request, authorization: str | None = Header(default=None),
                  x_wealthpilot_portfolio: str | None = Header(default=None)):
    return await _bridge("preview", request, PreviewGuojinManualUpdate, authorization, x_wealthpilot_portfolio)


@router.post("/commit")
async def commit(request: Request, authorization: str | None = Header(default=None),
                 x_wealthpilot_portfolio: str | None = Header(default=None)):
    return await _bridge("commit", request, CommitManualWealthUpdate, authorization, x_wealthpilot_portfolio)
