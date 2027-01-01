"""Read the same period from the spending and investment owners, without a sync.

These disclosures cannot prove cash-flow coverage or explain a residual.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path

from backend.services.weekly_investment.daily_html import ACCOUNTS
from backend.services.weekly_investment.account_summary import CENT
from .render import minor, _money

REFERENCE_LABELS = {**ACCOUNTS, "BINANCE_SPOT": "币安（登记钱包）", "CMB_CHAOCHAOBAO": "招商银行朝朝宝", "HSBC_ONE": "汇丰 One"}


# Source-specific observations; never added together or posted to net worth.
FLOW_LABELS = {
    "income": "收入",
    "expense": "已核净消费",
    "debt": "贷款偿还（账单记录）",
    "card": "信用卡还款",
    "service": "手续费及利息",
}


def _observations(rows):
    """The active projection already links refunds and deduplicates statement legs."""
    totals = defaultdict(Decimal)
    counts = defaultdict(int)
    kinds = {"INCOME": "income", "CREDIT_CARD_REPAYMENT": "card",
             "DEBT_REPAYMENT": "debt", "FEE_INTEREST": "service"}
    for event, interpretation in rows:
        if event.event_type == "CONSUMPTION" and interpretation.eligibility_status == "ELIGIBLE":
            value, key = event.base_net_amount, "expense"
        elif event.event_type in kinds and event.currency == "CNY":
            # Never sum an FX-unknown original or an unclassified deposit.
            value, key = event.original_amount, kinds[event.event_type]
        else:
            continue
        if value is None or value < 0:
            continue
        totals[key] += value
        counts[key] += 1
    return {k: dict(amount=minor(total), count=counts[k]) for k, total in totals.items()}


def _observed_flows(session, start, cutoff):
    from sqlalchemy import or_
    from backend.services.consumption.analytics import ConsumptionAnalyticsQueryAdapter
    from backend.services.consumption.models import Account, EconomicEvent

    # The consumer store is personal, not keyed by investment portfolio.
    # Use only the sole, contract-bound private owner and verified accounts.
    active = tuple(key for key, in session.query(Account.id).filter_by(
        status="ACTIVE", ownership_status="CONFIRMED_OWNED"))
    if not active:
        return {}
    pairs = ConsumptionAnalyticsQueryAdapter(session).active_events(
        active, start, cutoff - timedelta(days=1), include_unassigned=False)
    if not pairs:
        return {}
    # Count only the paying leg; a credit to the card account is not a second payment.
    settled = {key for key, in session.query(EconomicEvent.id).filter(
        or_((EconomicEvent.event_type == "INCOME") & (EconomicEvent.economic_direction == "INFLOW"),
            (EconomicEvent.event_type != "INCOME") & (EconomicEvent.economic_direction == "OUTFLOW")),
        EconomicEvent.id.in_([event.event_id for event, _ in pairs]),
        EconomicEvent.resolution_status == "RESOLVED", EconomicEvent.is_active.is_(True))}
    return _observations((row, label) for row, label in pairs if row.event_id in settled)


def _bank_notices(reference, start, cutoff):
    # The bank owner has already selected the closing anchor and collapsed
    # duplicate receipts. Never visit all anchors or add these legs to spending.
    seen = {}
    for account in reference.get("accounts", ()):
        if account.get("source") != "CMB_CHAOCHAOBAO":
            continue
        facts = account.get("bank_funding_reference") or {}
        if (facts.get("source") != account["source"] or "CMB_SOURCE_IDENTITY_CONFLICT" in facts.get("reasons", ())
                or len(account.get("account_refs", [])) != 1):
            return {}
        for flow in facts.get("observed_flows", ()):
            ref = flow.get("event_ref")
            value = flow.get("cny_amount")
            if (not ref or ref not in facts.get("evidence_refs", ()) or flow.get("currency") != "CNY"
                    or not start <= flow.get("business_date", "") < cutoff or value is None):
                return {}
            key = flow["business_date"], Decimal(str(value))
            if not key[1].is_finite() or (ref in seen and seen[ref] != key):
                return {}
            seen[ref] = key
    result = {}
    for sign, leg in ((1, "in"), (-1, "out")):
        items = [amount * sign for day, amount in seen.values() if sign * amount > 0]
        if items:
            result[leg] = dict(count=len(items), amount=minor(sum(items)))
    return result


def _gains(session, pid, folder, start, cutoff):
    from backend.services.portfolio_history.report_input import _performance
    from backend.services.weekly_investment.account_summary import project

    window = _performance(session, pid, folder, start, cutoff, datetime.now(timezone.utc), detailed=True)
    expected = {"start": start.isoformat(), "end": cutoff.isoformat()}
    opening = window.get("opening_boundary") or {}
    bound = window.get("closing_boundary") or {}
    if (window.get("requested_period") != expected or window.get("effective_period") != expected
            or window.get("period_in_progress") is not False or window.get("portfolio_currency") != "CNY"
            or not opening.get("evidence_sha256") or opening.get("business_date") != expected["start"]
            or not bound.get("evidence_sha256") or bound.get("business_date") != expected["end"]):
        return {}
    accounts = project(window, expected)
    metric = (window.get("portfolio") or {}).get("net_investment_gain") or {}
    facts = window.get("decision_reference") or {}
    return dict(bank_notices=_bank_notices(facts, expected["start"], expected["end"]),
                formal_gain=minor(metric.get("value")) if metric.get("status") == "KNOWN" else None,
                conditional_gain=minor(accounts.subtotal.quantize(CENT)) if accounts.subtotal is not None else None,
                covered=accounts.amounts, paired=accounts.paired, period_digest=window.get("evidence_digest"),
                opening_sha256=opening["evidence_sha256"], boundary_sha256=bound["evidence_sha256"],
                cash_approximation=any(getattr(item, "cash_approximation", False) for item in accounts.lines),
                reference_digest=facts.get("evidence_digest"))


def read_period(database, contract, pid, folder, start, cutoff):
    """No live quotes, no order APIs, no write transaction or external request."""
    from app.models import Portfolio
    from app.shared_sqlite import load_contract
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot, ReadError
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import Session

    result = dict(coverage="PARTIAL", observations={}, start=start.isoformat(), end=cutoff.isoformat())
    if load_contract(contract)["portfolio_id"] != pid or Path(contract).parent != Path(folder):
        raise ReadError("PORTFOLIO_NOT_FOUND")
    with readonly_snapshot(database, contract) as connection:
        with Session(bind=connection, autoflush=False, join_transaction_mode="rollback_only") as session:
            if session.get(Portfolio, pid) is None:
                raise ReadError("PORTFOLIO_NOT_FOUND")
            try:
                result.update(_gains(session, pid, folder, start, cutoff))
            except (ValueError, KeyError, ArithmeticError, SQLAlchemyError, OSError):
                result["performance_gap"] = "INVESTMENT_WINDOW_UNVERIFIED"
            try:
                if session.query(Portfolio.id).limit(2).all() == [(pid,)]:
                    result["observations"] = _observed_flows(session, start, cutoff)
            except (ValueError, SQLAlchemyError, ArithmeticError):
                result["cashflow_gap"] = "EVENT_PROJECTION_UNAVAILABLE"
    return result


def attribution_lines(data):
    observations = data["observations"]
    lines = ["账单仅列已确认归属账户的有效事件小计。期间总收支、完整偿债额与未覆盖项保留 UNKNOWN。"]
    if data.get("anchor_changes"):
        lines.append(f"本期 {data['anchor_changes']} 户银行更新了确认余额。校准差排除在收支、净入金和收益之外。")
    for code, title in (("in", "入账"), ("out", "扣款")):
        row = (data.get("bank_notices") or {}).get(code)
        if row:
            lines.append(f"招行通知{title} {_money(row['amount'])}（{row['count']} 笔）。"
                         "同一通知按确认锚去重。对手方和用途待核，单列核对，不并入下列小计。")
    for code, title in FLOW_LABELS.items():
        row = observations.get(code)
        lines.append(f"{title}：{_money(row['amount'])}（{row['count']} 笔）" if row else f"{title}：UNKNOWN")
    if data.get("conditional_gain") is not None:
        lines.append(f"账户条件净收益小计：{_money(data['conditional_gain'])}，金额覆盖 {data['covered']}/6，"
                     f"金额与收益率双覆盖 {data['paired']}/6。")
    if data.get("cash_approximation"):
        lines.append("招行日常现金管理按零收益近似。余额校准未计入本金或净收益。")
    lines += [f"正式组合投资收益：{_money(data.get('formal_gain'))}。",
              "自有账户划转和余额校准不列收支。信用卡还款与已核贷款偿还单列，不再算消费；"
              "尚未拆分的本息和费用不相加。账户条件收益只供核对，不能抵减家庭支出，净资产差不用于反推收入。"]
    return lines
