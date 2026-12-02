"""
资产配置模块 — API 路由

/api/allocation 下的所有端点。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Dict, List, Optional

from app import state
from backend.api.portfolio_governance import router as portfolio_governance_router
from app.allocation.types import (
    AllocationResult,
    AllocationSnapshot,
    AssetTarget,
    DeviationSnapshot,
    DisciplineCheckResult,
)
from backend.services.allocation_scenarios import TransitionRejected, TransitionRequest
from backend.services.allocation_service import (
    read_frozen_transition,
    classify_asset,
    compute_increment_plan,
    compute_initial_plan,
    get_deviation,
    get_snapshot,
    get_targets,
    get_unclassified_holdings,
    run_discipline_check,
)

router = APIRouter()
router.include_router(portfolio_governance_router)


# ── 配置状态接口 ─────────────────────────────────────────

@router.get("/snapshot")
def api_snapshot(snapshot_id: str | None = None) -> dict:
    """获取当前五大类配置快照"""
    from backend.services.investment_policy.parser import PolicyError

    pid = state.portfolio_id
    try:
        snapshot = get_snapshot(pid, snapshot_id=snapshot_id) if snapshot_id else get_snapshot(pid)
    except PolicyError as exc:
        # Qualification failures are expected domain results. Keep detail a
        # string for existing Web clients; never manufacture an empty snapshot.
        code = str(exc)
        if code == 'POLICY_CONTEXT_UNAVAILABLE':
            raise HTTPException(503, detail=code) from None
        if code in {
            'POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED',
            'POLICY_BUCKET_CLASSIFICATION_UNVERIFIED',
            'POLICY_ASSET_WEIGHTS_NOT_CLOSED',
            'POLICY_VERSION_CONFLICT',
            'POLICY_SCOPE_MISMATCH',
        }:
            if hasattr(exc, 'qualification'):
                from fastapi.responses import JSONResponse
                return JSONResponse(status_code=409, content={'detail':code, 'qualification':exc.qualification})
            raise HTTPException(409, detail=code) from None
        raise  # Unknown defects retain a 500; do not disclose arbitrary text.
    return snapshot.model_dump()


@router.post("/simulate-transition")
def api_simulate_transition(request: TransitionRequest) -> dict:
    """Simulate against one current registered inventory or explicitly selected U1."""
    import os

    from app.asset_views import ERRORS
    from app.database import DB_PATH
    from backend.services.investment_policy.parser import PolicyError

    try:
        return read_frozen_transition(DB_PATH, state.portfolio_id, request,
                                      os.environ.get("WEALTHPILOT_SQLITE_CONTRACT"))
    except PolicyError as exc:
        code = str(exc)
        if code in {"POLICY_VERSION_CONFLICT", "POLICY_SCOPE_MISMATCH", "REGISTERED_INVENTORY_VIEW_UNAVAILABLE"}:
            raise HTTPException(409, detail=code) from None
        if code == "POLICY_CONTEXT_UNAVAILABLE" or code.startswith("CONCENTRATION_"):
            raise HTTPException(503, detail=code) from None
        raise
    except TransitionRejected as exc:
        raise HTTPException(409, detail=str(exc)) from None
    except ValueError as exc:
        if str(exc) in ERRORS:
            raise HTTPException(409, detail=str(exc)) from None
        raise


@router.get("/deviation")
def api_deviation() -> dict:
    """获取偏离度快照"""
    pid = state.portfolio_id
    deviation = get_deviation(pid)
    return deviation.model_dump()


@router.get("/targets")
def api_targets() -> list:
    """获取目标区间配置"""
    targets = get_targets()
    return [t.model_dump() for t in targets]


# ── 增量分配计算 ─────────────────────────────────────────

class IncrementPlanRequest(BaseModel):
    increment_amount: float
    user_requested_deriv: bool = False


@router.post("/increment-plan")
def api_increment_plan(req: IncrementPlanRequest) -> dict:
    """计算增量资金分配方案"""
    if req.increment_amount <= 0:
        raise HTTPException(400, "增量金额必须大于 0")

    pid = state.portfolio_id
    result = compute_increment_plan(
        portfolio_id=pid,
        increment_amount=req.increment_amount,
        user_requested_deriv=req.user_requested_deriv,
    )
    return result.model_dump()


class InitialPlanRequest(BaseModel):
    total_amount: float


@router.post("/initial-plan")
def api_initial_plan(req: InitialPlanRequest) -> dict:
    """计算初始配置方案（从零开始）"""
    if req.total_amount <= 0:
        raise HTTPException(400, "总金额必须大于 0")

    result = compute_initial_plan(total_amount=req.total_amount)
    return result.model_dump()


# ── 纪律校验 ─────────────────────────────────────────────

class DisciplineCheckRequest(BaseModel):
    proposed_allocation: Dict[str, float]


@router.post("/discipline-check")
def api_discipline_check(req: DisciplineCheckRequest) -> dict:
    """对拟议分配方案执行纪律校验"""
    pid = state.portfolio_id
    result = run_discipline_check(pid, req.proposed_allocation)
    return result.model_dump()


# ── 资产归类 ─────────────────────────────────────────────

class ClassifyAssetRequest(BaseModel):
    holding_id: int
    asset_class: str


@router.post("/classify-asset")
def api_classify_asset(req: ClassifyAssetRequest) -> dict:
    """手动归类资产"""
    success = classify_asset(req.holding_id, req.asset_class)
    if not success:
        raise HTTPException(404, "持仓不存在或分类无效")
    return {"success": True}


@router.get("/unclassified-holdings")
def api_unclassified_holdings() -> list:
    """获取未分类持仓列表"""
    pid = state.portfolio_id
    return get_unclassified_holdings(pid)


# ── AI 对话已迁移到投资决策后端（/api/decision/chat）──────
# AssetAllocation 意图现在由 decision_service.py 统一处理
