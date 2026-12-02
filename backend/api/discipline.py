"""
Discipline API 路由 — 投资纪律
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import state as _state
from backend.services import discipline_service as svc

router = APIRouter()


@router.get('/policy-context')
def get_policy_context(view: str = 'portfolio', symbol: str | None = None):
    from backend.services.investment_policy.runtime import context, current
    try:
        if view == "risk" and current(_pid()).registered_assets:
            from app.database import DB_PATH
            from backend.services.allocation_service import read_risk_context

            return read_risk_context(DB_PATH, _pid(), consumer="web", symbol=symbol)
        return context(_pid(), consumer='web', view=view, symbol=symbol)
    except ValueError:
        raise HTTPException(409, detail='POLICY_CONTEXT_UNAVAILABLE') from None


def _pid() -> int:
    return _state.portfolio_id


def _editable():
    from backend.services.investment_policy.runtime import assert_editable
    try:
        assert_editable(_pid())
    except ValueError:
        raise HTTPException(409,detail='POLICY_BUNDLE_READ_ONLY_USE_CONTROLLED_RELEASE') from None


# ── 请求体模型 ────────────────────────────────────────────────────────────────

class EvaluateRequest(BaseModel):
    text: str


class UpdateRulesRequest(BaseModel):
    rules: dict


# ── 交易评估 ──────────────────────────────────────────────────────────────────

@router.post("/evaluate")
def evaluate_trade(req: EvaluateRequest):
    """
    自然语言交易意图 → 投资纪律评估。
    示例入参：{"text": "我想加仓理想汽车 2 万元"}
    """
    if not req.text.strip():
        raise HTTPException(status_code=422, detail="text 不能为空")
    return svc.evaluate_trade(req.text, _pid())


# ── 规则配置 ──────────────────────────────────────────────────────────────────

@router.get("/rules")
def get_rules():
    """获取当前生效的投资纪律规则配置"""
    return svc.get_rules_config()


@router.put("/rules")
def update_rules(req: UpdateRulesRequest):
    """更新规则配置（持久化到 data/rules_config.json）"""
    _editable()
    return svc.update_rules_config(req.rules)


@router.delete("/rules")
def reset_rules():
    """重置为内置默认规则（删除 data/rules_config.json）"""
    _editable()
    return svc.reset_rules()


# ── 手册管理 ──────────────────────────────────────────────────────────────────

@router.get("/handbook")
def get_handbook():
    """
    获取当前手册内容。
    仅返回现任正式政策的已签发原文。
    """
    from backend.services.investment_policy.parser import PolicyError
    try:
        return svc.get_handbook()
    except PolicyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/handbook")
@router.put("/handbook")
@router.delete("/handbook")
def reject_direct_handbook_edit():
    raise HTTPException(status_code=409, detail="POLICY_BUNDLE_READ_ONLY_USE_CONTROLLED_RELEASE")
