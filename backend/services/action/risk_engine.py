"""
WealthPilot v3.2 M6 风控引擎。

v3.2 实现 3 条规则：
1. 单笔金额占比 > 5% → warning
2. 集中度 > 40%（卖出跳过）→ warning
3. 纪律违反（复用 check_discipline_rules 简化版）→ warning

设计原则：
- 纯函数，不访问 DB（调用方传入所需数据）
- 返回结构化结果，前端展示 + 后端二次校验共用
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Optional

logger = logging.getLogger(__name__)

CONFIRMATION_TEXT = "我已知晓风险并坚持下单"

# v3.2 风控阈值
SINGLE_ORDER_PCT_THRESHOLD = Decimal("0.05")   # 5%
CONCENTRATION_PCT_THRESHOLD = Decimal("0.40")   # 40%


@dataclass
class RiskWarning:
    rule: str          # "single_order_pct" / "concentration" / "discipline"
    severity: str      # "warning"
    message: str       # 用户可读文案
    detail: dict       # 具体数据


@dataclass
class RiskCheckResult:
    passed: bool = True                           # 全部通过 = True
    warnings: list[RiskWarning] = field(default_factory=list)

    @property
    def requires_confirmation(self) -> bool:
        return len(self.warnings) > 0


def check_order_risk(
    symbol: str,
    side: str,
    quantity: int,
    limit_price: Decimal,
    portfolio_total_value: Decimal,
    current_position_value: Optional[Decimal] = None,
    discipline_result: Optional[dict] = None,
    fx_rate_to_cny: Decimal = Decimal("1"),
) -> RiskCheckResult:
    """
    对一笔待提交订单执行风控检查。

    Args:
        symbol: 标的代码
        side: BUY / SELL
        quantity: 下单数量
        limit_price: 限价（交易币种）
        portfolio_total_value: 组合总资产（CNY）
        current_position_value: 该标的当前持仓市值（CNY），用于集中度计算
        discipline_result: check_discipline_rules 的返回结果 dict（可选）
        fx_rate_to_cny: 交易币种对 CNY 汇率（如 USD→CNY = 6.9）
    """
    result = RiskCheckResult()
    from backend.services.investment_policy.runtime import current, diagnose
    policy_mode = current().mode
    if policy_mode != 'LEGACY':
        policy_result = diagnose(issuer_symbol=symbol)
        result.warnings.append(RiskWarning('policy', 'warning',
            '政策专项复核及全组合数据资格需核验；不是自动减仓或交易授权', policy_result))

    quantified = portfolio_total_value > 0 and fx_rate_to_cny is not None and fx_rate_to_cny > 0
    if not quantified:
        result.warnings.append(RiskWarning("data_quality", "warning",
            "组合估值或可信汇率缺失，无法量化金额及集中度风险", {}))

    if quantified:
        # 将订单金额转为 CNY，与 portfolio_total_value 同口径比较
        order_value = Decimal(str(quantity)) * limit_price * fx_rate_to_cny

        # 规则 1: 单笔金额占比
        order_pct = order_value / portfolio_total_value
        if order_pct > SINGLE_ORDER_PCT_THRESHOLD:
            pct_display = f"{float(order_pct) * 100:.1f}"
            result.warnings.append(RiskWarning(
                rule="single_order_pct",
                severity="warning",
                message=f"单笔金额占总资产 {pct_display}%，超过 5% 警戒线",
                detail={
                    "current_pct": float(order_pct),
                    "threshold": float(SINGLE_ORDER_PCT_THRESHOLD),
                    "order_value": float(order_value),
                    "total_value": float(portfolio_total_value),
                },
            ))

        # 规则 2: 集中度（卖出降低集中度，不触发警告）
        if side.upper() == "SELL":
            pass  # 卖出降低集中度，跳过此检查
        elif current_position_value is not None and policy_mode == 'LEGACY':
            post_position_value = current_position_value + order_value
            concentration = post_position_value / portfolio_total_value
            if concentration > CONCENTRATION_PCT_THRESHOLD:
                pct_display = f"{float(concentration) * 100:.1f}"
                result.warnings.append(RiskWarning(
                    rule="concentration",
                    severity="warning",
                    message=f"操作后单标的持仓占总资产 {pct_display}%，超过 40% 上限",
                    detail={
                        "post_pct": float(concentration),
                        "threshold": float(CONCENTRATION_PCT_THRESHOLD),
                        "current_value": float(current_position_value),
                        "order_value": float(order_value),
                    },
                ))

    # 规则 3: 纪律违反（复用 check_discipline_rules）
    if discipline_result is not None and policy_mode == 'LEGACY':
        violation = discipline_result.get("violation", False)
        if violation:
            warning_msg = discipline_result.get("warning", "")
            rule_details = discipline_result.get("rule_details", [])
            result.warnings.append(RiskWarning(
                rule="discipline",
                severity="warning",
                message=f"纪律违反：{warning_msg}" if warning_msg else "纪律检查发现违反项",
                detail={
                    "violation": True,
                    "warning": warning_msg,
                    "rule_details": rule_details,
                    "current_weight": discipline_result.get("current_weight", 0),
                    "max_position": discipline_result.get("max_position", 0),
                },
            ))

    result.passed = len(result.warnings) == 0
    return result


def validate_confirmation(risk_result: RiskCheckResult, confirmation_text: str) -> bool:
    """验证用户是否正确输入了风险确认文字。"""
    if not risk_result.requires_confirmation:
        return True  # 无风控警告，无需确认
    return confirmation_text == CONFIRMATION_TEXT


def _cached_fx_rate_to_cny(currency):
    """Read existing FX evidence without requesting a provider."""
    from app.fx_service import FXQuote, configured_daily_path, fx_service
    if configured_daily_path() is not None:
        quote = fx_service.get_quote(currency, "CNY")
        return _positive_rate(quote.rate)
    key = (currency, "CNY", "latest")
    with fx_service._lock:
        cached = fx_service._cache.get(key)
        if isinstance(cached, FXQuote):
            cached = cached.to_dict()
        if isinstance(cached, Mapping):
            if (cached.get("quality") not in {"current", "legacy"}
                    or fx_service._clock() >= fx_service._expires.get(key, 0)):
                return None
            value, rate_date = cached.get("rate"), cached.get("rate_date")
        elif isinstance(cached, tuple) and len(cached) == 2:
            value, rate_date = cached
        else:
            return None
        if not isinstance(rate_date, str) or not rate_date or rate_date in {"fallback", "latest", "stale"}:
            return None
        return _positive_rate(value)


def _positive_rate(value):
    try:
        rate = Decimal(str(value))
        return rate if rate.is_finite() and rate > 0 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def portfolio_order_risk(session, *, portfolio_id, symbol, side, quantity, limit_price, currency=None):
    """Shared ordinary/Batch risk inputs, scoped to the same Portfolio.

    Missing/ambiguous FX, valuation or discipline is an explicit warning. This
    function does not weaken hard quote/contract/cash/WhatIf execution gates.
    """
    from app.models import Position
    rows = session.query(Position).filter_by(portfolio_id=portfolio_id, segment="投资").all()
    positive = [p for p in rows if p.market_value_cny is not None and p.market_value_cny > 0]
    matching = [p for p in rows if p.symbol == symbol or (":" not in symbol and p.ticker == symbol)]
    currencies = {str(p.currency).upper() for p in matching if p.currency}
    currency = currency or (next(iter(currencies)) if len(currencies) == 1 else None)
    if not currency and ":" in symbol:
        currency = {"US": "USD", "HK": "HKD", "SH": "CNY", "SZ": "CNY", "LSE": "USD"}.get(symbol.rsplit(":", 1)[1])
    from app.fx_service import configured_daily_path, fx_service

    rate = None
    fx_reference = None
    if currency == "CNY":
        rate = Decimal("1")
    elif currency:
        # Only an already available FX observation counts. Do not call providers
        # or package a hardcoded fallback as a quantified PASS.
        if configured_daily_path() is not None:
            quote = fx_service.get_quote(currency, "CNY")
            rate = _positive_rate(quote.rate)
            fx_reference = {**quote.to_dict(), "issues": list(quote.issues), "currency": currency}
        else:
            rate = _cached_fx_rate_to_cny(currency)
    total = sum((Decimal(str(p.market_value_cny)) for p in positive), Decimal("0"))
    position = sum((Decimal(str(p.market_value_cny or 0)) for p in matching), Decimal("0"))
    discipline = None
    try:
        # Reuse the original rule engine with already loaded Portfolio facts.
        # data_loader.load would also fetch research/market/LLM context and is
        # deliberately not part of an explicit order risk review.
        from backend.services.investment_policy.runtime import current
        if current().mode != 'LEGACY':
            raise ValueError('LEGACY_POLICY_RULE_PROJECTION_DISABLED')
        from dataclasses import asdict
        from decision_engine.data_loader import LoadedData, InvestmentRules, PositionInfo
        from decision_engine.rule_engine import check
        from decision_engine.types import IntentResult
        from app.discipline.config import get_rules
        from app.utils.position_aggregator import aggregate
        raw = [{"name": p.name, "ticker": p.ticker or "", "symbol": p.symbol or "",
                "currency": p.currency, "platform": p.platform or "", "asset_class": p.asset_class,
                "market_value_cny": p.market_value_cny or 0, "profit_loss_rate": p.profit_loss_rate or 0,
                "profit_loss_value": p.profit_loss_value or 0, "cost_price": p.cost_price or 0,
                "current_price": p.current_price or 0, "quantity": p.quantity or 0, "is_leverage_etf": False}
               for p in rows]
        positions, total_value = aggregate(raw)
        target = next((p for p in positions if p.symbol == symbol), None)
        config = get_rules()
        rules = InvestmentRules(config["single_asset_limits"]["max_position_pct"],
            config["asset_allocation_ranges"]["equity_max"], config["liquidity_limits"]["min_cash_pct"],
            config["leverage_limits"]["leverage_ratio_warning_max"])
        data = LoadedData(profile=None, positions=[PositionInfo.from_aggregated(p) for p in positions],
            target_position=PositionInfo.from_aggregated(target) if target else None, rules=rules, total_assets=total_value)
        intent = IntentResult(symbol, "买入判断" if side.upper() == "BUY" else "卖出判断", "未知", None, 1.0)
        discipline = asdict(check(data, intent))
    except Exception:
        pass
    result = check_order_risk(symbol, side, quantity, limit_price, total, position,
                              discipline, rate)
    if discipline is None:
        result.warnings.append(RiskWarning("data_quality", "warning", "纪律数据无法核实", {}))
    result.passed = not result.warnings
    return {"passed": result.passed, "requires_confirmation": result.requires_confirmation,
            "warnings": [vars(w) for w in result.warnings], "portfolio_total_value": float(total),
            **({"fx_reference": fx_reference} if fx_reference else {}),
            "confirmation_text_required": CONFIRMATION_TEXT if result.requires_confirmation else None}


def qualified_spot_budget(policy_session, *, policy_ref, allocated_btc_value_cny,
                          allocated_cash_cny, other_pending_buy_cny, allocated_budget_cny):
    """M6 candidate consumes the existing authoritative PolicyAssets.

    Strategy budget and actual BTC weight stay separate. The remaining risk
    budget after other assets and pending orders is conservative; this function
    cannot confer a trade or Earn authorization.
    """
    from backend.services.investment_policy.runtime import assets_qualified
    from backend.services.investment_policy.contracts import parse_snapshot

    policy_session.ensure_current()
    context = policy_session.consumer("m6_execution_candidate")
    result = RiskCheckResult()
    ref = context.get("policy_reference") or {}
    assets = policy_session.assets
    if (context.get("mode") != "POLICY_ACTIVE" or ref.get("bundle_sha256") != policy_ref
            or not assets_qualified(policy_session, complete=True)
            or assets.btc_weight is None or not assets.btc_weight.complete
            or not assets.btc_weight.identity_verified or not assets.btc_weight.fresh
            or not assets.btc_weight.denominator_qualified or assets.btc_weight.value is None):
        result.passed = False
        result.warnings.append(RiskWarning("data_quality", "warning", "BTC完整政策分母或实际敞口未认证", {}))
        return result, None
    snapshot = parse_snapshot(context["snapshot"])
    values = (allocated_btc_value_cny, allocated_cash_cny, other_pending_buy_cny, allocated_budget_cny)
    if any(not isinstance(v, Decimal) or not v.is_finite() or v < 0 for v in values):
        result.passed = False
        return result, None
    denominator = assets.denominator_cny
    cash = assets.bucket_weights.get("cash")
    if (cash is None or cash.value is None or not cash.complete or not cash.fresh
            or not cash.identity_verified or not cash.denominator_qualified
            or (cash.value - allocated_cash_cny / denominator if getattr(snapshot,"independent_spot_strategy",None) is not None
                else cash.value) > snapshot.allocation.temporary_cash_max
            or allocated_cash_cny > cash.value * denominator):
        result.passed = False
        result.warnings.append(RiskWarning("cash", "warning", "临时现金预算未认证或超限", {}))
        return result, None
    actual = assets.btc_weight.value * denominator
    neutral = snapshot.allocation.neutral["btc"] * denominator
    if allocated_btc_value_cny > actual:
        result.passed = False
        return result, None
    other = actual - allocated_btc_value_cny + other_pending_buy_cny
    room = max(Decimal(0), min(allocated_budget_cny, neutral - other))
    if allocated_btc_value_cny + allocated_cash_cny > allocated_budget_cny:
        result.passed = False
        result.warnings.append(RiskWarning("allocation", "warning", "M6分配资产超出独立授权预算", {}))
        return result, None
    # Actual policy warnings remain human-review requirements. No automatic sale.
    for rule in snapshot.rules:
        if rule.metric == "btc_weight":
            hit = assets.btc_weight.value > rule.threshold if rule.operator == "gt" else assets.btc_weight.value >= rule.threshold
            if hit:
                result.passed = False
                result.warnings.append(RiskWarning("policy", "warning", "BTC达到原政策复核条件", {"rule": rule.rule_id}))
    return result, room
