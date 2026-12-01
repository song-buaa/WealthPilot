"""
Philosophy API — 投资理念文档端点。

参照 discipline.py 的手册管理 API 设计。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from backend.services import philosophy_service as svc
from backend.services.investment_policy.parser import PolicyError

router = APIRouter()


@router.get("")
def get_philosophy():
    """获取投资理念文档内容。"""
    try:
        return svc.get_philosophy()
    except PolicyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("")
@router.delete("")
def reject_direct_edit():
    raise HTTPException(status_code=409, detail="POLICY_BUNDLE_READ_ONLY_USE_CONTROLLED_RELEASE")
