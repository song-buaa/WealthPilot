"""
WealthPilot - 分析引擎
负责资产配置分析、偏离度计算、风险检测
只统计 segment=="投资" 的持仓，只统计 purpose=="投资杠杆" 的负债用于杠杆率计算。
"""

from dataclasses import dataclass, field
from typing import List, Dict, Optional
from app.models import Portfolio, Position, Liability, get_session
from app.config import DEVIATION_THRESHOLD, HIGH_SEVERITY_THRESHOLD
from app.discipline.config import get_rules
from app.fx_service import projected_valuation
from backend.services.instruments.classification import economic_asset_class_cn


@dataclass
class BalanceSheet:
    """个人资产负债表（仅投资账户口径）"""
    total_assets: float = 0.0
    total_liabilities: float = 0.0   # 仅投资杠杆类负债
    net_worth: float = 0.0
    leverage_ratio: float = 0.0      # 负债 / 总资产 (%)

    # 大类资产分布（五大类）
    equity_value: float = 0.0
    fixed_income_value: float = 0.0
    monetary_value: float = 0.0
    alternative_value: float = 0.0
    derivative_value: float = 0.0

    # 大类资产占比 (%)
    equity_pct: float = 0.0
    fixed_income_pct: float = 0.0
    monetary_pct: float = 0.0
    alternative_pct: float = 0.0
    derivative_pct: float = 0.0

    # 平台分布
    platform_distribution: Dict[str, float] = field(default_factory=dict)

    # 持仓集中度 (单一资产占比)
    concentration: Dict[str, float] = field(default_factory=dict)

    # 浮动盈亏
    total_profit_loss: Optional[float] = 0.0


@dataclass
class DeviationAlert:
    """策略偏离告警"""
    alert_type: str       # 策略偏离 / 纪律触发 / 风险暴露
    severity: str         # 高 / 中 / 低
    title: str
    description: str
    current_value: Optional[float]
    target_value: Optional[float]
    deviation: Optional[float]      # 偏离度 (百分点)


def analyze_portfolio(portfolio_id: int) -> Optional[BalanceSheet]:
    """对指定投资组合进行全面分析，只统计 segment=='投资' 的持仓"""
    session = get_session()
    try:
        portfolio = session.query(Portfolio).filter_by(id=portfolio_id).first()
        if not portfolio:
            return None

        # 只统计投资持仓
        positions = session.query(Position).filter_by(
            portfolio_id=portfolio_id, segment="投资"
        ).all()

        # 只统计投资杠杆类负债
        invest_liabilities = session.query(Liability).filter_by(
            portfolio_id=portfolio_id, purpose="投资杠杆"
        ).all()

        bs = BalanceSheet()

        # 计算各大类资产市值
        for pos in positions:
            if pos.broker == "binance" and pos.profit_loss_value is None:
                bs.total_profit_loss = None
            elif bs.total_profit_loss is not None:
                bs.total_profit_loss += (pos.profit_loss_value or 0)
            currency = pos.original_currency or pos.currency
            if pos.broker == "binance" and currency == "USDT":
                currency = "USD"
            value, _ = projected_valuation(pos.market_value_cny, pos.original_value, currency, pos.fx_rate_to_cny)
            if value is None:
                continue
            bs.total_assets += value

            ac = economic_asset_class_cn(pos)
            if ac == "权益":
                bs.equity_value += value
            elif ac == "固收":
                bs.fixed_income_value += value
            elif ac == "货币":
                bs.monetary_value += value
            elif ac == "另类":
                bs.alternative_value += value
            elif ac == "衍生":
                bs.derivative_value += value

            # 平台分布
            platform = pos.platform
            bs.platform_distribution[platform] = bs.platform_distribution.get(platform, 0) + value

            # 持仓集中度：用 id 作为 key 避免同名资产互相覆盖
            # 格式："{id}:{name}"，UI 层用 split(":")[1] 取显示名
            bs.concentration[f"{pos.id}:{pos.name}"] = value

        # 计算投资杠杆负债
        for liab in invest_liabilities:
            bs.total_liabilities += liab.amount

        # 计算净资产
        bs.net_worth = bs.total_assets - bs.total_liabilities

        # 计算占比
        if bs.total_assets > 0:
            bs.equity_pct = round(bs.equity_value / bs.total_assets * 100, 1)
            bs.fixed_income_pct = round(bs.fixed_income_value / bs.total_assets * 100, 1)
            bs.monetary_pct = round(bs.monetary_value / bs.total_assets * 100, 1)
            bs.alternative_pct = round(bs.alternative_value / bs.total_assets * 100, 1)
            bs.derivative_pct = round(bs.derivative_value / bs.total_assets * 100, 1)
            bs.leverage_ratio = round(bs.total_liabilities / bs.total_assets * 100, 1)

            # 集中度转为百分比
            for name in bs.concentration:
                bs.concentration[name] = round(bs.concentration[name] / bs.total_assets * 100, 1)

        return bs
    finally:
        session.close()


def check_deviations(portfolio_id: int, balance_sheet: BalanceSheet) -> List[DeviationAlert]:
    """检查策略偏离和风险暴露，生成告警列表"""
    from backend.services.investment_policy.runtime import current
    if current(portfolio_id).mode!='LEGACY':
        from backend.services.investment_policy.consumers import portfolio_alerts
        return portfolio_alerts(portfolio_id)
    session = get_session()
    alerts = []

    try:
        portfolio = session.query(Portfolio).filter_by(id=portfolio_id).first()
        if not portfolio or balance_sheet.total_assets == 0:
            return alerts

        # ── 1. 策略偏离检测（区间模式）──
        # min=0 且 max=100 视为"不设约束"，跳过检测
        def _check_range(label, current_pct, min_pct, max_pct):
            if min_pct == 0.0 and max_pct == 100.0:
                return  # 不设约束
            if current_pct < min_pct:
                dev = current_pct - min_pct  # 负值
                severity = "高" if abs(dev) > HIGH_SEVERITY_THRESHOLD else "中"
                alerts.append(DeviationAlert(
                    alert_type="策略偏离",
                    severity=severity,
                    title=f"{label}欠配",
                    description=f"当前{label}占比 {current_pct}%，低于目标下限 {min_pct}%，偏离 {dev:.1f} 个百分点。",
                    current_value=current_pct,
                    target_value=min_pct,
                    deviation=dev,
                ))
            elif current_pct > max_pct:
                dev = current_pct - max_pct  # 正值
                severity = "高" if dev > HIGH_SEVERITY_THRESHOLD else "中"
                alerts.append(DeviationAlert(
                    alert_type="策略偏离",
                    severity=severity,
                    title=f"{label}超配",
                    description=f"当前{label}占比 {current_pct}%，高于目标上限 {max_pct}%，偏离 {dev:+.1f} 个百分点。",
                    current_value=current_pct,
                    target_value=max_pct,
                    deviation=dev,
                ))

        _check_range("权益资产", balance_sheet.equity_pct,
                     portfolio.min_equity_pct, portfolio.max_equity_pct)
        _check_range("固收资产", balance_sheet.fixed_income_pct,
                     portfolio.min_fixed_income_pct, portfolio.max_fixed_income_pct)
        _check_range("货币资产", balance_sheet.monetary_pct,
                     portfolio.min_cash_pct, portfolio.max_cash_pct)
        _check_range("另类资产", balance_sheet.alternative_pct,
                     portfolio.min_alternative_pct, portfolio.max_alternative_pct)

        # ── 2. 纪律触发检测（按标的合并后判断，与投资纪律交易评估口径统一）──
        from app.utils.position_aggregator import aggregate_investment_positions
        _cfg_pos = get_rules()["single_asset_limits"]
        _max_pct     = _cfg_pos["max_position_pct"] * 100       # 40%
        _warning_pct = _cfg_pos["warning_position_pct"] * 100   # 30%
        agg_positions, _ = aggregate_investment_positions(portfolio_id)
        for agg in agg_positions:
            pct = round(agg.weight * 100, 1)
            display_name = agg.name
            if pct > _max_pct:
                alerts.append(DeviationAlert(
                    alert_type="纪律触发",
                    severity="高",
                    title=f"单一持仓超限: {display_name}",
                    description=f"{display_name} 占总资产 {pct}%，超过单一持仓上限 {_max_pct:.0f}%。建议减仓至上限以下。",
                    current_value=pct,
                    target_value=_max_pct,
                    deviation=pct - _max_pct,
                ))
            elif pct >= _warning_pct:
                alerts.append(DeviationAlert(
                    alert_type="纪律触发",
                    severity="中",
                    title=f"单一持仓警戒区: {display_name}",
                    description=f"{display_name} 占总资产 {pct}%，进入警戒区（{_warning_pct:.0f}%~{_max_pct:.0f}%）。禁止继续加仓。",
                    current_value=pct,
                    target_value=_warning_pct,
                    deviation=pct - _warning_pct,
                ))

        # ── 3. 风险暴露检测（杠杆倍数口径，与 KPI 卡片和投资纪律保持一致）──
        _lev_rules   = get_rules()["leverage_limits"]
        _lev_warning = _lev_rules.get("leverage_ratio_warning_max", 1.35)   # 警戒阈值（倍数）
        _lev_limit   = _lev_rules.get("leverage_ratio_acceptable_max", 1.20)  # 可接受上限
        net_worth    = max(balance_sheet.net_worth, 1.0)
        lev_mult     = round(balance_sheet.total_assets / net_worth, 2)     # 同 KPI 卡片

        if lev_mult > _lev_warning:
            alerts.append(DeviationAlert(
                alert_type="风险暴露",
                severity="高",
                title="杠杆倍数超限",
                description=f"当前杠杆倍数 {lev_mult:.2f}x，超过警戒阈值 {_lev_warning:.2f}x。建议降低负债或增加资产。",
                current_value=lev_mult,
                target_value=_lev_warning,
                deviation=round(lev_mult - _lev_warning, 2),
            ))
        elif lev_mult > _lev_limit:
            alerts.append(DeviationAlert(
                alert_type="风险暴露",
                severity="中",
                title="杠杆倍数偏高",
                description=f"当前杠杆倍数 {lev_mult:.2f}x，高于可接受上限 {_lev_limit:.2f}x，已进入警戒区间。",
                current_value=lev_mult,
                target_value=_lev_limit,
                deviation=round(lev_mult - _lev_limit, 2),
            ))

        # 按严重程度排序
        severity_order = {"高": 0, "中": 1, "低": 2}
        alerts.sort(key=lambda a: severity_order.get(a.severity, 3))

        return alerts
    finally:
        session.close()
