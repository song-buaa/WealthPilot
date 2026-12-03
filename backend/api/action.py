"""
投资行动模块 API 路由 — v3.2

端点清单：
- POST   /api/action/drafts                — 创建草稿
- GET    /api/action/drafts/{id}           — 查看草稿
- PATCH  /api/action/drafts/{id}           — 编辑草稿
- POST   /api/action/drafts/{id}/confirm   — 确认草稿
- DELETE /api/action/drafts/{id}           — 丢弃草稿
- GET    /api/action/strategies            — 标的策略列表
- GET    /api/action/strategies/{id}       — 策略详情
- POST   /api/action/strategies/{id}/pause   — 暂停策略
- POST   /api/action/strategies/{id}/resume  — 恢复策略
- POST   /api/action/strategies/{id}/discard — 作废策略
- POST   /api/action/strategies/{id}/check_risk  — 风控检查（M6）
- POST   /api/action/strategies/{id}/place_order — 确认下单（M6）
- GET    /api/action/orders                — 订单列表
- GET    /api/action/orders/{id}           — 订单详情
"""
import json
import logging
import threading
import time
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request, Header
from pocs.chatgpt_skills.contracts import TradeSyncQuery
from backend.services.action.open_orders import OpenOrdersQuery, OpenOrdersResult

from app.database import get_session
from backend.services.action.order_manager import OrderManager
from backend.services.action.brokers.factory import get_broker_adapter
from backend.services.action.risk_engine import (
    check_order_risk, validate_confirmation, CONFIRMATION_TEXT,
)
from backend.utils.datetime_utils import utc_iso
from pocs.chatgpt_skills.trade_link import LinkPreviewRequest, LinkOrder, draft_payload

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/instrument-tradability")
def instrument_tradability(body: dict, authorization: str | None = Header(default=None)):
    # Reuse the existing protected loopback bridge, not MCP database credentials.
    from backend.api.asset_analysis import _authorized
    from backend.services.instruments.tradability import TradabilityQuery, query
    from backend.services.action.ownership import portfolio_scope
    _authorized(authorization)
    from backend.services.action.brokers.base import IBKR_TRADABILITY_QUERY_SECONDS
    deadline = time.monotonic() + IBKR_TRADABILITY_QUERY_SECONDS
    result = None
    try:
        filters = TradabilityQuery.model_validate(body)
        with get_session() as db:
            pid = portfolio_scope(db)
            # Verify client scope before constructing or contacting an adapter.
            result = query(db, pid, filters.model_dump())
            result['issues'] = [v for v in result['issues'] if v != 'LIVE_ACCOUNT_QUERY_NOT_CONFIGURED']
            if result['account_ref'] is None:
                return result
            if filters.broker == 'tiger' and 'tiger' not in _BROKER_MODE:
                return result | {'issues': result['issues'] + ['TIGER_TRADING_ADAPTER_NOT_CONFIGURED']}
            adapter = _get_ibkr_adapter() if filters.broker == 'ibkr' else _get_adapter()
            return query(db, pid, filters.model_dump(), adapter=adapter,
                         deadline=deadline if filters.broker == 'ibkr' else None)
    except ValueError as exc:
        code = str(exc) if str(exc) == 'ACCOUNT_NOT_FOUND' else 'INVALID_TRADABILITY_QUERY'
        raise HTTPException(422, code) from None
    except Exception:
        # A transport or SDK failure is not a definitive account rejection.
        if result is None:raise HTTPException(503, 'TRADABILITY_UNAVAILABLE') from None
        return result | {'issues': result['issues'] + ['BROKER_QUERY_UNAVAILABLE']}


@router.post("/open-orders")
def open_orders(body: OpenOrdersQuery, authorization: str | None = Header(default=None)) -> OpenOrdersResult:
    from backend.api.asset_analysis import _authorized
    from backend.core.demo_mode import PUBLIC_DEMO_MODE
    from backend.services.action.open_orders import QUERY_SECONDS, query, unavailable

    _authorized(authorization)
    if PUBLIC_DEMO_MODE:
        return unavailable(body, "LIVE_BROKER_NOT_CONFIGURED")
    deadline = time.monotonic() + QUERY_SECONDS
    with get_session() as db:
        return query(db, body, _get_ibkr_adapter, deadline=deadline)


@router.get("/trade-and-sync-status")
def trade_and_sync_status(request: Request, order_id: str | None = None, batch_id: str | None = None,
                          symbol: str | None = None, limit: int = Query(default=10,ge=1,le=20)):
    from app.trade_status import query
    from backend.services.action.ownership import portfolio_scope
    from pydantic import ValidationError
    if set(request.query_params)-{'order_id','batch_id','symbol','limit'}:
        raise HTTPException(422,'INVALID_STATUS_QUERY')
    try:
        filters=TradeSyncQuery(order_id=order_id,batch_id=batch_id,symbol=symbol,limit=limit)
    except ValidationError:
        raise HTTPException(422,"INVALID_STATUS_QUERY") from None
    with get_session() as db:
        return query(db,portfolio_scope(db),**filters.model_dump())


import os as _action_os

_BROKER_MODE = _action_os.getenv("BROKER_MODE", "mock")


_cached_adapter = None  # IBKR adapter 单例（避免同 client_id 多连接冲突）
_cached_adapter_lock = threading.Lock()


def _get_adapter():
    """获取 BrokerAdapter 单例。IBKR 模式下复用同一连接。"""
    global _cached_adapter
    def _resolve_broker_name(bm: str) -> str:
        if "tiger" in bm:
            return "tiger"
        if "ibkr" in bm:
            return "ibkr"
        return "mock"

    bn = _resolve_broker_name(_BROKER_MODE)
    # mock 和 tiger 每次新建无副作用；IBKR 必须单例(client_id 唯一)
    mode = _BROKER_MODE.split(".")[-1] if "." in _BROKER_MODE else _BROKER_MODE
    if bn == "ibkr":
        with _cached_adapter_lock:
            if _cached_adapter is None:
                _cached_adapter = get_broker_adapter(broker_name=bn, mode=mode)
            return _cached_adapter
    return get_broker_adapter(broker_name=bn, mode=mode)


def _get_ibkr_adapter():
    """Reuse the original IBKR singleton even when ordinary orders use Tiger."""
    global _cached_adapter
    with _cached_adapter_lock:
        if _cached_adapter is None:
            _cached_adapter = get_broker_adapter(broker_name="ibkr", mode="readonly")
        return _cached_adapter


def _get_manager():
    """获取 OrderManager 实例（每次请求新建 session + 注入 broker_adapter）。"""
    session = get_session()
    adapter = _get_adapter()
    return OrderManager(session, broker_adapter=adapter), session


def _serialize_draft(draft) -> dict:
    return {
        "id": draft.id,
        "conversation_id": draft.conversation_id,
        "decision_summary": draft.decision_summary,
        "payload": json.loads(draft.payload) if draft.payload else None,
        "status": draft.status,
        "created_at": utc_iso(draft.created_at),
        "updated_at": utc_iso(draft.updated_at),
        "confirmed_at": utc_iso(draft.confirmed_at),
        "discarded_at": utc_iso(draft.discarded_at),
    }


def _serialize_strategy(s) -> dict:
    return {
        "id": s.id,
        "source_draft_id": s.source_draft_id,
        "parent_intent_id": getattr(s, "parent_intent_id", None),
        "plan_id": getattr(s, "plan_id", None),              # v3.11
        "tranche_sequence": getattr(s, "tranche_sequence", None),  # v3.11
        "batch_leg_id": getattr(s, "batch_leg_id", None),
        "symbol": s.symbol,
        "side": s.side,
        "target_quantity": s.target_quantity,
        "target_quantity_pct": float(s.target_quantity_pct) if s.target_quantity_pct else None,
        "cumulative_filled_quantity": s.cumulative_filled_quantity,
        "order_type": s.order_type,
        "trigger_price": float(s.trigger_price) if s.trigger_price else None,
        "limit_price": float(s.limit_price) if s.limit_price else None,
        "status": s.status,
        "decision_basis": s.decision_basis,
        "armed_at": utc_iso(getattr(s, "armed_at", None)),        # v3.11 M6
        "interval_blocked": getattr(s, "interval_blocked", None),  # v3.11 M6
        "created_at": utc_iso(s.created_at),
        "updated_at": utc_iso(s.updated_at),
    }


def _serialize_order(o) -> dict:
    return {
        "id": o.id,
        "strategy_id": o.strategy_id,
        "broker_name": o.broker_name,
        "broker_order_id": o.broker_order_id,
        "symbol": o.symbol,
        "side": o.side,
        "quantity": o.quantity,
        "filled_quantity": o.filled_quantity,
        "order_type": o.order_type,
        "limit_price": float(o.limit_price) if o.limit_price else None,
        "avg_filled_price": float(o.avg_filled_price) if o.avg_filled_price else None,
        "status": o.status,
        "created_at": utc_iso(o.created_at),
    }


# ═══════════════════════════════════════════════════════════════════
# ActionDraft 端点
# ═══════════════════════════════════════════════════════════════════

@router.get("/execution-context")
def execution_context():
    """Configuration facts, not an assertion that the broker is connected."""
    from backend.core.demo_mode import PUBLIC_DEMO_MODE
    mode = "mock" if PUBLIC_DEMO_MODE else _BROKER_MODE
    broker = "tiger" if "tiger" in mode else "ibkr" if "ibkr" in mode else "mock"
    if broker == "tiger":
        from backend.services.action.brokers.tiger import ENABLE_TIGER_LIVE_TRADING
        live = ENABLE_TIGER_LIVE_TRADING and mode.endswith(".live")
        readonly = False
    elif broker == "ibkr":
        from backend.services.action.brokers.ibkr import ENABLE_IBKR_LIVE_TRADING, IBKR_READ_ONLY_MODE
        live, readonly = ENABLE_IBKR_LIVE_TRADING, IBKR_READ_ONLY_MODE
    else:
        live, readonly = False, False
    return {"broker": broker, "mode": mode, "live_enabled": live, "read_only": readonly,
            "connection_verified": False,
            "label": "Mock 模拟交易" if broker == "mock" else
                     "只读：当前不可提交真实订单" if readonly else
                     "真实券商实盘配置（连接状态待券商确认）" if live else
                     "真实券商模拟盘配置（不是实盘）"}


@router.post("/trade-link/preview")
def preview_trade_link(body: LinkPreviewRequest):
    """Open an editable in-memory preview. No draft or order is persisted."""
    order = LinkOrder.model_validate(body.model_dump(exclude={"request_id"}))
    return {"request_id": str(body.request_id), "execution": execution_context(),
            "draft": {"id": "", "conversation_id": "", "status": "prefill",
                      "decision_summary": f"ChatGPT 明确指令：{order.symbol} {order.side}",
                      "payload": draft_payload(order), "created_at": None, "updated_at": None,
                      "confirmed_at": None, "discarded_at": None}}

@router.post("/drafts/generate")
def generate_draft(body: dict):
    """AI 生成行动清单草稿（调 ActionPlanner Skill）。"""
    from backend.services.action.action_planner import (
        plan_actions, ActionPlannerInput,
    )

    conversation_id = body.get("conversation_id", "")
    conversation_context = body.get("conversation_context", [])
    expressing_output = body.get("expressing_output", {})

    # 调 ActionPlanner Skill
    planner_input = ActionPlannerInput(
        conversation_id=conversation_id,
        conversation_context=conversation_context,
        expressing_output=expressing_output,
    )
    draft_result = plan_actions(planner_input)

    # 入库
    mgr, session = _get_manager()
    try:
        draft = mgr.create_draft(
            conversation_id=conversation_id,
            payload=draft_result.to_payload_dict(),
            decision_summary=draft_result.decision_summary,
        )
        session.commit()

        result = _serialize_draft(draft)
        result["risk_notes"] = draft_result.risk_notes
        result["missing_fields"] = draft_result.missing_fields
        return result
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


@router.post("/drafts")
def create_draft(body: dict):
    """手动创建行动清单草稿（未来扩展）。"""
    mgr, session = _get_manager()
    try:
        if body.get("prefill_request_id") is not None:
            # Repeated opening/clicking of one URL must reuse one original draft.
            # Only this Web handoff uses the reservation; legacy behavior is unchanged.
            from uuid import UUID
            from sqlalchemy import text
            from backend.services.action.models import ActionDraft
            request_id = str(UUID(body["prefill_request_id"]))
            payload = body.get("payload", {})
            rows = payload.get("symbol_strategies", [])
            if len(rows) != 1 or payload.get("allocation_intents") or payload.get("missing_fields"):
                raise ValueError("交易链接必须包含一条完整的单标的指令")
            fields = {k: v for k, v in rows[0].items() if k in LinkOrder.model_fields}
            order = LinkOrder.model_validate(fields)
            payload = draft_payload(order)
            session.execute(text("BEGIN IMMEDIATE"))
            existing = session.query(ActionDraft).filter_by(
                user_id="chatgpt-web-link", conversation_id=request_id).first()
            if existing is not None:
                return _serialize_draft(existing)
            draft = mgr.create_draft(request_id, payload, body.get("decision_summary", ""))
            draft.user_id = "chatgpt-web-link"
            session.commit()
            return _serialize_draft(draft)
        draft = mgr.create_draft(
            conversation_id=body.get("conversation_id", ""),
            payload=body.get("payload", {}),
            decision_summary=body.get("decision_summary", ""),
        )
        session.commit()
        return _serialize_draft(draft)
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


@router.get("/drafts/{draft_id}")
def get_draft(draft_id: str):
    """查看草稿。"""
    mgr, session = _get_manager()
    try:
        draft = mgr.get_draft(draft_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="草稿不存在")
        return _serialize_draft(draft)
    finally:
        session.close()


@router.patch("/drafts/{draft_id}")
def update_draft(draft_id: str, body: dict):
    """编辑草稿（仅 draft 状态可编辑）。"""
    mgr, session = _get_manager()
    try:
        draft = mgr.update_draft(draft_id, body)
        session.commit()
        return _serialize_draft(draft)
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


@router.post("/drafts/{draft_id}/confirm")
def confirm_draft(draft_id: str):
    """确认草稿 → 拆解为策略/配置意图。missing_fields 非空时返回 422。"""
    mgr, session = _get_manager()
    try:
        entities = mgr.confirm_draft(draft_id)
        session.commit()
        return {
            "draft_id": draft_id,
            "status": "confirmed",
            "created_entities": len(entities),
        }
    except ValueError as e:
        session.rollback()
        code = 422 if "缺失信息" in str(e) else 400
        raise HTTPException(status_code=code, detail=str(e))
    finally:
        session.close()


@router.delete("/drafts/{draft_id}")
def discard_draft(draft_id: str):
    """丢弃草稿。"""
    mgr, session = _get_manager()
    try:
        draft = mgr.discard_draft(draft_id)
        session.commit()
        return _serialize_draft(draft)
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


# ═══════════════════════════════════════════════════════════════════
# SymbolStrategy 端点
# ═══════════════════════════════════════════════════════════════════

@router.get("/strategies")
def list_strategies(
    status: Optional[str] = Query(None),
    parent_intent_id: Optional[str] = Query(None),
):
    """标的策略列表（支持 ?status= 和 ?parent_intent_id= 筛选）。"""
    mgr, session = _get_manager()
    try:
        strategies = mgr.list_strategies(status=status, parent_intent_id=parent_intent_id)
        # is_held: 查 positions 表判断用户是否持有该标的
        from app.models import Position
        held_symbols = set()
        positions = session.query(Position).filter(Position.market_value_cny > 0).all()
        for p in positions:
            held_symbols.add(p.name)
            if p.ticker:
                held_symbols.add(p.ticker)
        result = []
        for s in strategies:
            d = _serialize_strategy(s)
            d["is_held"] = s.symbol in held_symbols
            result.append(d)
        return {"items": result}
    finally:
        session.close()


@router.get("/strategies/{strategy_id}")
def get_strategy(strategy_id: str):
    """策略详情。"""
    mgr, session = _get_manager()
    try:
        s = mgr.get_strategy(strategy_id)
        if s is None:
            raise HTTPException(status_code=404, detail="策略不存在")
        return _serialize_strategy(s)
    finally:
        session.close()


@router.post("/strategies/{strategy_id}/pause")
def pause_strategy(strategy_id: str):
    """暂停策略。"""
    mgr, session = _get_manager()
    try:
        s = mgr.pause_strategy(strategy_id)
        session.commit()
        return _serialize_strategy(s)
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


@router.post("/strategies/{strategy_id}/resume")
def resume_strategy(strategy_id: str):
    """恢复策略。"""
    mgr, session = _get_manager()
    try:
        s = mgr.resume_strategy(strategy_id)
        session.commit()
        return _serialize_strategy(s)
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


@router.post("/strategies/{strategy_id}/discard")
def discard_strategy(strategy_id: str):
    """作废策略。"""
    mgr, session = _get_manager()
    try:
        s = mgr.discard_strategy(strategy_id)
        session.commit()
        return _serialize_strategy(s)
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


# ═══════════════════════════════════════════════════════════════════
# OrderRecord 端点
# ═══════════════════════════════════════════════════════════════════

@router.get("/orders")
def list_orders(
    strategy_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
):
    """订单列表（支持 ?strategy_id= 和 ?status= 筛选）。"""
    mgr, session = _get_manager()
    try:
        orders = mgr.list_orders(strategy_id=strategy_id, status=status)
        return {"items": [_serialize_order(o) for o in orders]}
    finally:
        session.close()


@router.post("/orders/{order_id}/cancel")
def cancel_order(order_id: str):
    """本地取消订单。"""
    mgr, session = _get_manager()
    try:
        existing = mgr.get_order(order_id)
        if existing is not None and existing.broker_name == "ibkr" and mgr.broker_adapter.broker_name != "ibkr":
            mgr.broker_adapter = _get_ibkr_adapter()
        o = mgr.cancel_order(order_id)
        session.commit()
        return _serialize_order(o)
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


@router.get("/orders/{order_id}")
def get_order(order_id: str, refresh: bool = False):
    """订单详情。"""
    mgr, session = _get_manager()
    try:
        o = mgr.get_order(order_id)
        if o is None:
            raise HTTPException(status_code=404, detail="订单不存在")
        if refresh:
            if o.broker_name == "ibkr" and mgr.broker_adapter.broker_name != "ibkr":
                mgr.broker_adapter = _get_ibkr_adapter()
            mgr.sync_order_status(order_id)
            session.commit()
        return _serialize_order(o)
    finally:
        session.close()


# ═══════════════════════════════════════════════════════════════════
# Timeline 聚合端点
# ═══════════════════════════════════════════════════════════════════

@router.get("/timeline")
def get_timeline(limit: int = Query(50, le=200)):
    """行动记录时间轴（audit_logs 聚合 + 追溯链路）。"""
    from backend.services.action.models import AuditLog, SymbolStrategy, ActionDraft
    mgr, session = _get_manager()
    try:
        # 1. 查 audit_logs（按时间倒序）
        logs = (
            session.query(AuditLog)
            .order_by(AuditLog.timestamp.desc())
            .limit(limit)
            .all()
        )

        # 2. 提取关联 ID 去重
        strategy_ids = set()
        draft_ids = set()
        order_ids = set()
        for log in logs:
            p = json.loads(log.payload) if log.payload else {}
            if p.get("strategy_id"):
                strategy_ids.add(p["strategy_id"])
            if p.get("draft_id"):
                draft_ids.add(p["draft_id"])
            if p.get("order_id"):
                order_ids.add(p["order_id"])

        # 3. 批量 IN 查询
        strategies_map = {}
        if strategy_ids:
            rows = session.query(SymbolStrategy).filter(
                SymbolStrategy.id.in_(strategy_ids)
            ).all()
            strategies_map = {s.id: s for s in rows}

        drafts_map = {}
        if draft_ids:
            rows = session.query(ActionDraft).filter(
                ActionDraft.id.in_(draft_ids)
            ).all()
            drafts_map = {d.id: d for d in rows}

        orders_map = {}
        if order_ids:
            from backend.services.action.models import OrderRecord
            rows = session.query(OrderRecord).filter(
                OrderRecord.id.in_(order_ids)
            ).all()
            orders_map = {o.id: o for o in rows}

        # 4. 组装时间轴
        items = []
        for log in logs:
            p = json.loads(log.payload) if log.payload else {}
            item = {
                "id": log.id,
                "event_type": log.event_type,
                "timestamp": utc_iso(log.timestamp),
                "payload": p,
            }

            # 追溯链路
            trace = {}
            sid = p.get("strategy_id")
            did = p.get("draft_id")
            oid = p.get("order_id")

            # 订单事件 → 从订单找策略
            if oid and oid in orders_map:
                o = orders_map[oid]
                trace["order"] = {
                    "id": o.id, "symbol": o.symbol, "side": o.side,
                    "quantity": o.quantity, "status": o.status,
                    "limit_price": float(o.limit_price) if o.limit_price else None,
                }
                if o.strategy_id and o.strategy_id not in strategies_map:
                    s = session.query(SymbolStrategy).filter_by(id=o.strategy_id).first()
                    if s:
                        strategies_map[s.id] = s
                sid = sid or o.strategy_id

            if sid and sid in strategies_map:
                s = strategies_map[sid]
                trace["strategy"] = {
                    "id": s.id, "symbol": s.symbol, "side": s.side,
                    "target_quantity": s.target_quantity,
                    "limit_price": float(s.limit_price) if s.limit_price else None,
                    "related_conversation_id": s.related_conversation_id,
                }
                did = did or s.source_draft_id

            if did and did in drafts_map:
                d = drafts_map[did]
                trace["draft"] = {
                    "id": d.id,
                    "decision_summary": (d.decision_summary or "")[:80],
                    "conversation_id": d.conversation_id,
                }

            item["trace"] = trace
            items.append(item)

        return {"items": items, "total": len(items)}
    finally:
        session.close()


# ═══════════════════════════════════════════════════════════════════
# ActionDraft 列表端点
# ═══════════════════════════════════════════════════════════════════

@router.get("/drafts")
def list_drafts(status: Optional[str] = Query(None)):
    """草稿列表（?status=draft 筛选待处理草稿）。"""
    mgr, session = _get_manager()
    try:
        drafts = mgr.list_drafts(status=status)
        return {"items": [_serialize_draft(d) for d in drafts]}
    finally:
        session.close()


# ═══════════════════════════════════════════════════════════════════
# AllocationIntent 端点
# ═══════════════════════════════════════════════════════════════════

def _serialize_intent(i, strategies_count: int = 0) -> dict:
    return {
        "id": i.id,
        "source_draft_id": i.source_draft_id,
        "title": i.title,
        "target_allocation": json.loads(i.target_allocation) if i.target_allocation else None,
        "current_allocation_snapshot": (
            json.loads(i.current_allocation_snapshot) if i.current_allocation_snapshot else None
        ),
        "status": i.status,
        "related_conversation_id": i.related_conversation_id,
        "decision_basis": i.decision_basis,
        "related_strategies_count": strategies_count,
        "created_at": utc_iso(i.created_at),
        "updated_at": utc_iso(i.updated_at),
        "completed_at": utc_iso(i.completed_at),
    }


@router.get("/intents")
def list_intents(status: Optional[str] = Query(None)):
    """配置意图列表（?status=active / completed / discarded）。"""
    mgr, session = _get_manager()
    try:
        intents = mgr.list_intents(status=status)
        return {"items": [
            _serialize_intent(i, mgr.count_strategies_for_intent(i.id))
            for i in intents
        ]}
    finally:
        session.close()


@router.get("/intents/{intent_id}")
def get_intent(intent_id: str):
    """配置意图详情。"""
    mgr, session = _get_manager()
    try:
        i = mgr.get_intent(intent_id)
        if i is None:
            raise HTTPException(status_code=404, detail="配置意图不存在")
        return _serialize_intent(i, mgr.count_strategies_for_intent(i.id))
    finally:
        session.close()


@router.patch("/intents/{intent_id}")
def update_intent(intent_id: str, body: dict):
    """编辑配置意图（title / target_allocation / decision_basis）。"""
    mgr, session = _get_manager()
    try:
        i = mgr.update_intent(intent_id, body)
        session.commit()
        return _serialize_intent(i, mgr.count_strategies_for_intent(i.id))
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


@router.post("/intents/{intent_id}/discard")
def discard_intent(intent_id: str):
    """作废配置意图。"""
    mgr, session = _get_manager()
    try:
        i = mgr.discard_intent(intent_id)
        session.commit()
        return _serialize_intent(i)
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        session.close()


# ═══════════════════════════════════════════════════════════════════
# M6: 风控检查 + 人工确认下单
# ═══════════════════════════════════════════════════════════════════


def _get_portfolio_total_value(session, portfolio_id: int = 1) -> Decimal:
    """获取投资组合总资产（CNY）。
    TODO: v3.x 升级多用户后，改为从 request.user.portfolio_id 获取
    """
    from app.utils.position_aggregator import aggregate_investment_positions
    _, total_assets = aggregate_investment_positions(pid=portfolio_id)
    return Decimal(str(total_assets))


def _get_position_value(session, symbol: str, portfolio_id: int | None = None) -> Optional[Decimal]:
    """获取指定标的的当前持仓市值（CNY）。"""
    from app.models import Position
    total = Decimal("0")
    query = session.query(Position).filter(Position.market_value_cny > 0)
    if portfolio_id is not None:
        query = query.filter(Position.portfolio_id == portfolio_id)
    positions = query.all()
    for p in positions:
        if p.ticker == symbol or p.name == symbol:
            total += Decimal(str(p.market_value_cny))
    return total


def _get_fx_rate_to_cny(symbol: str, session) -> Decimal:
    """推断标的交易币种并返回对 CNY 的汇率。
    通过查 positions 表的 currency 字段判断交易币种。
    """
    from app.models import Position
    from app.fx_service import FALLBACK_RATES
    positions = session.query(Position).filter(
        Position.ticker == symbol,
    ).all()
    if not positions:
        # 无法确定币种，按 USD 处理（美股为主）
        return Decimal(str(FALLBACK_RATES.get("USD", 7.0)))
    currency = getattr(positions[0], 'currency', 'CNY')
    if currency == 'CNY':
        return Decimal("1")
    return Decimal(str(FALLBACK_RATES.get(currency, 7.0)))


def _get_discipline_result(symbol: str, side: str) -> Optional[dict]:
    """调用纪律检查（简化版）。失败时返回 None（不阻断下单）。"""
    try:
        from backend.graph.tools import execute_check_discipline
        action_type = "BUY" if side.upper() == "BUY" else "SELL"
        result = execute_check_discipline(
            asset_name=symbol,
            portfolio_id=1,
            action_type=action_type,
        )
        return result.model_dump()
    except Exception as e:
        logger.warning(f"[M6] 纪律检查失败（不阻断下单）: {e}")
        return None


@router.post("/strategies/{strategy_id}/check_risk")
def check_risk(strategy_id: str, body: dict, request: Request):
    """风控检查：前端打开确认弹窗时调用。"""
    mgr, session = _get_manager()
    try:
        strategy = mgr.get_strategy(strategy_id)
        if strategy is None:
            raise HTTPException(status_code=404, detail="策略不存在")
        if strategy.batch_leg_id:
            raise HTTPException(
                status_code=409,
                detail=(
                    "ExecutionBatch 关联策略只能由批次状态机提交；"
                    "旧单腿下单入口已禁用"
                ),
            )

        quantity = body.get("quantity", strategy.target_quantity or 0)
        limit_price = Decimal(str(body.get("limit_price", strategy.limit_price or 0)))

        from backend.services.action.ownership import execution_owner
        from backend.services.action.risk_engine import portfolio_order_risk
        owner = execution_owner(session, mgr.broker_adapter)
        risk = portfolio_order_risk(session, portfolio_id=owner.portfolio_id,
            symbol=strategy.symbol, side=strategy.side, quantity=quantity, limit_price=limit_price)
        params = {"quantity": quantity, "limit_price": limit_price,
                  "time_in_force": body.get("time_in_force", "GTC")}
        review_id = mgr.create_order_review(strategy.id, params, risk_snapshot=risk)
        session.commit()
        return {**risk, "review_id": review_id, "time_in_force": params["time_in_force"],
                "portfolio_id": owner.portfolio_id, "broker": owner.broker,
                "account_masked": "***" + owner.account_id[-4:]}
    finally:
        session.close()


@router.post("/strategies/{strategy_id}/place_order")
def place_order(strategy_id: str, body: dict, request: Request):
    """
    人工确认下单（M6）。

    后端为风控最终裁判：
    1. 二次跑完整风控（不信任前端）
    2. 触发风控但 confirmation_text 不匹配 → 422
    3. 调 OrderManager.place_order
    4. 写增强审计日志
    """
    mgr, session = _get_manager()
    try:
        strategy = mgr.get_strategy(strategy_id)
        if strategy is None:
            raise HTTPException(status_code=404, detail="策略不存在")
        from backend.services.action.models import AuditLog
        if strategy.batch_leg_id:
            raise HTTPException(
                status_code=409,
                detail=(
                    "ExecutionBatch 关联策略只能由批次状态机提交；"
                    "旧单腿下单入口已禁用"
                ),
            )

        quantity = body.get("quantity", strategy.target_quantity or 0)
        limit_price_raw = body.get("limit_price", strategy.limit_price or 0)
        limit_price = Decimal(str(limit_price_raw))
        confirmation_text = body.get("confirmation_text", "")

        # 提取 IP + User-Agent
        ip_address = request.client.host if request.client else None
        user_agent = request.headers.get("user-agent", "")

        from backend.services.action.ownership import execution_owner
        from backend.services.action.risk_engine import portfolio_order_risk
        owner = execution_owner(session, mgr.broker_adapter)
        review = session.get(AuditLog, body.get("review_id"))
        if review is None or review.event_type != "order_reviewed":
            raise ValueError("ORDER_REVIEW_REQUIRED")
        risk_result = portfolio_order_risk(session, portfolio_id=owner.portfolio_id,
            symbol=strategy.symbol, side=strategy.side, quantity=quantity, limit_price=limit_price)
        # New warnings require a new review; stale financial evidence is never a PASS.
        prior = json.loads(review.payload)
        params = {"quantity": quantity, "limit_price": limit_price,
                  "time_in_force": body.get("time_in_force", "GTC"),
                  "review_id": body.get("review_id"), "confirmation_text": confirmation_text}
        if risk_result != prior["risk"]:
            # A completed identical claim can still be read without new authorization.
            if mgr.existing_submission(strategy_id, params, owner=owner) is None:
                raise ValueError("RISK_REVIEW_CHANGED")
        order = mgr.place_order(strategy_id, params)
        mgr._audit("order_placed_manual_confirm", {"order_id": order.id,
            "review_id": body.get("review_id"), "risk_acknowledged": bool(confirmation_text)},
            ip_address=ip_address, user_agent=user_agent)
        session.commit()
        return _serialize_order(order)

    except HTTPException:
        session.rollback()
        raise
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        session.rollback()
        logger.error(f"[M6] place_order 异常: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        session.close()
