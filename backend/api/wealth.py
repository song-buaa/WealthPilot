"""HTTP boundary for Wealth Overview v0.1."""
from __future__ import annotations

import os
import secrets
from datetime import date
from typing import Literal

from fastapi import APIRouter, File, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from app import state as _state
from backend.api.hsbc_statement import router as hsbc_statement_router
from backend.api.hang_seng_cn import router as hang_seng_cn_router
from backend.api.guojin_manual import router as guojin_manual_router
from backend.services import wealth_service as svc
from pocs.chatgpt_skills.manual_wealth import ERRORS, CommitManualWealthUpdate, PreviewManualWealthUpdate

router = APIRouter()
router.include_router(hsbc_statement_router)
router.include_router(hang_seng_cn_router)
router.include_router(guojin_manual_router)


def _pid() -> int:
    return _state.portfolio_id


class WealthItemWrite(BaseModel):
    kind: Literal["asset", "liability"]
    name: str = Field(min_length=1, max_length=200)
    item_type: str
    current_value: float = Field(ge=0)
    currency: str = Field(default="CNY", min_length=3, max_length=10)
    original_value: float | None = Field(default=None, ge=0)
    value_as_of: date | None = None
    included_in_net_worth: bool | None = None
    already_investment_accounted: bool = False
    source_type: Literal["MANUAL", "PDF", "SCREENSHOT"] = "MANUAL"
    notes: str | None = Field(default=None, max_length=2000)


class WealthItemPatch(BaseModel):
    kind: Literal["asset", "liability"] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=200)
    item_type: str | None = None
    current_value: float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=10)
    original_value: float | None = Field(default=None, ge=0)
    value_as_of: date | None = None
    included_in_net_worth: bool | None = None
    already_investment_accounted: bool | None = None
    source_type: Literal["MANUAL", "PDF", "SCREENSHOT"] | None = None
    notes: str | None = Field(default=None, max_length=2000)


@router.get("/summary")
def get_summary(days: int | None = Query(default=None, ge=1, le=7300), snapshot_id: str | None = None):
    if snapshot_id:
        from backend.api.asset_analysis import fixed_projection
        return fixed_projection(snapshot_id,"wealth_summary")
    from app.fx_service import use_daily_valuation
    with use_daily_valuation():
        return svc.get_summary(_pid(), trend_days=days)


@router.get("/items")
def get_items(kind: Literal["asset", "liability"] | None = Query(default=None)):
    from app.fx_service import use_daily_valuation
    with use_daily_valuation():
        items = svc.list_items(_pid(), kind)
    return {"items": items, "total": len(items)}


@router.post("/items", status_code=201)
def create_item(payload: WealthItemWrite):
    try:
        return svc.create_item(_pid(), payload.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/items/{item_id}")
def update_item(item_id: int, payload: WealthItemPatch):
    try:
        return svc.update_item(_pid(), item_id, payload.model_dump(exclude_unset=True))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/items/{item_id}", status_code=204)
def delete_item(item_id: int):
    try:
        svc.delete_item(_pid(), item_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/import/preview")
async def preview_import(file: UploadFile = File(...)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=422, detail="上传文件为空")
    # Preview deliberately does not persist the original file or a wealth fact.
    return svc.preview_import(file.filename or "未命名文件", content, file.content_type)


def _manual_update_portfolio(authorization, requested_portfolio):
    from backend.core.demo_mode import PUBLIC_DEMO_MODE
    from pocs.chatgpt_skills.prepare import private_token

    if PUBLIC_DEMO_MODE:
        raise HTTPException(503, "MANUAL_WEALTH_NOT_CONFIGURED")
    try:
        token = private_token(os.environ["WEALTHPILOT_MANUAL_WEALTH_TOKEN_FILE"])
    except (KeyError, OSError, ValueError):
        raise HTTPException(503, "MANUAL_WEALTH_NOT_CONFIGURED") from None
    prepare_token_path = os.environ.get("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE")
    if prepare_token_path:
        try:
            prepare_token = private_token(prepare_token_path)
        except (OSError, ValueError):
            raise HTTPException(503, "MANUAL_WEALTH_NOT_CONFIGURED") from None
        if secrets.compare_digest(prepare_token, token):
            raise HTTPException(503, "MANUAL_WEALTH_NOT_CONFIGURED")
    if (not authorization or not authorization.isascii()
            or not secrets.compare_digest(authorization, "Bearer " + token)):
        raise HTTPException(403, "MANUAL_WEALTH_FORBIDDEN")
    portfolio_id = _pid()
    if not portfolio_id or requested_portfolio != str(portfolio_id):
        raise HTTPException(403, "MANUAL_WEALTH_SCOPE_MISMATCH")
    return portfolio_id


def _manual_update(operation, request, authorization, requested_portfolio):
    from app.database import get_session
    portfolio_id = _manual_update_portfolio(authorization, requested_portfolio)
    try:
        from backend.services import manual_wealth
    except ImportError:
        raise HTTPException(503, "MANUAL_WEALTH_NOT_CONFIGURED") from None

    try:
        with get_session() as session:
            if operation == "preview":
                return manual_wealth.preview(session, portfolio_id, request.model_dump(mode="json")["updates"])
            return manual_wealth.commit(session, portfolio_id, request.preview_token,
                                        request.fingerprint, request.confirmation)
    except (ValueError, LookupError) as exc:
        code = str(exc)
        if code in ERRORS:
            status = 503 if code == "MANUAL_WEALTH_STORAGE_UNAVAILABLE" else 409
            raise HTTPException(status, code) from None
        raise HTTPException(503, "MANUAL_WEALTH_UNAVAILABLE") from None


@router.post("/manual-update/preview", include_in_schema=False)
def preview_manual_update(request: PreviewManualWealthUpdate,
                          authorization: str | None = Header(default=None),
                          x_wealthpilot_portfolio: str | None = Header(default=None)):
    return _manual_update("preview", request, authorization, x_wealthpilot_portfolio)


@router.post("/manual-update/commit", include_in_schema=False)
def commit_manual_update(request: CommitManualWealthUpdate,
                         authorization: str | None = Header(default=None),
                         x_wealthpilot_portfolio: str | None = Header(default=None)):
    return _manual_update("commit", request, authorization, x_wealthpilot_portfolio)
