"""Deterministic daily presentation of frozen original-owner results.

No database, source refresh, forecast or return calculation belongs here.
Money is encoded as integer CNY cents; registration/observation is not proof of
an exact midnight balance. Missing qualifications remain unknown.
"""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import json
import re

from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS

SCHEMA = "wealthpilot.daily-wealth-report.v1"
TEMPLATE = "1.0"
SCOPE = "wealth-original-core-and-excluded-pension.v1"
UNKNOWN = "UNKNOWN（无已核验依据）"
PENSION_TYPES = {"basic_pension", "enterprise_annuity", "personal_pension", "pension_insurance"}
LABELS = {"bank_cash": "活期存款", "time_deposit": "定期存款", "housing_fund": "住房公积金",
          "basic_pension": "基本养老保险权益", "enterprise_annuity": "企业年金",
          "personal_pension": "个人养老金", "pension_insurance": "养老保险",
          "other_asset": "其他资产", "credit_card": "信用卡", "consumer_loan": "信用贷",
          "mortgage": "房贷", "other_liability": "其他负债"}


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def minor(value):
    value = _number(value)
    return int((value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if value is not None else None


def _safe(value):
    text = str(value) if value is not None else "—"
    # Account-length digit sequences must not leak through product/account names.
    text = re.sub(r"(?<!\d)(?:\d[ -]?){7,}\d(?!\d)", "[已遮盖]", text)
    return text.replace("|", "\\|").replace("\n", " ").replace("\r", " ").replace("`", "'")


def _money(value):
    if value is None:
        return "UNKNOWN"
    number = Decimal(value) / 100
    return ("-" if number < 0 else "") + f"¥{abs(number):,.2f}"


def _percent(numerator, denominator):
    if numerator is None or denominator is None or denominator <= 0:
        return "UNKNOWN"
    return f"{Decimal(numerator) / denominator * 100:.2f}%"


def _table(columns, rows):
    return "\n".join(["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |",
                      *("| " + " | ".join(_safe(v) for v in row) + " |" for row in rows)])


def _native(row):
    amount = _number(row.get("original_value"))
    currency = row.get("original_currency") or row.get("currency")
    if amount is None or not currency or currency == "MULTI":
        return "分量见下表" if currency == "MULTI" else "UNKNOWN"
    return f"{currency} {amount:,.2f}"


def _quality(row):
    issues = row.get("quality_issues", row.get("issues", [])) or []
    state = row.get("balance_quality") or row.get("freshness") or row.get("quality")
    return "；".join([str(state)] if state else []) + ("；" if state and issues else "") + "、".join(issues)


def _signature(manual):
    # Scope changes are not a like-for-like monetary change. Values and clocks
    # intentionally do not participate; names are not classification evidence.
    shape = [{k: r.get(k) for k in ("id", "kind", "item_type", "category", "included_in_net_worth",
                                  "already_investment_accounted")} for r in manual]
    raw = json.dumps(sorted(shape, key=lambda r: str(r["id"])), sort_keys=True, separators=(",", ":"))
    return sha256((SCOPE + raw).encode()).hexdigest()


def _history(history):
    by_date = {}
    for record in history:
        row = record.get("summary", record)
        day = row.get("business_date")
        if day:
            by_date[day] = row
    return by_date


def _sparkline(trend):
    """One glyph per archived consecutive point, never interpolate a missing day."""
    if len(trend) < 2 or any(not r["comparable"] or r["core_net_worth_cny_minor"] is None for r in trend):
        return "趋势图：基线不足或存在缺口，暂不连线。"
    days = [date.fromisoformat(r["business_date"]) for r in trend]
    if any(right - left != timedelta(days=1) for left, right in zip(days, days[1:])):
        return "趋势图：归档日期存在缺口，暂不连线。"
    values = [r["core_net_worth_cny_minor"] for r in trend]
    low, high = min(values), max(values)
    glyphs = "▁▂▃▄▅▆▇█"
    chart = "".join(glyphs[(value - low) * 7 // (high - low)] if high != low else "▄" for value in values)
    return f"趋势图（每点一个已归档自然日）：{chart}　{days[0]} → {days[-1]}"


def liability_label(row):
    label = LABELS.get(row.get("item_type"), "其他负债")
    if row.get("item_type") == "consumer_loan" and (row.get("bank_balance") or {}).get("scope") == "LOAN_ESTIMATE":
        return label + "（估算本金）"
    return label


def bank_rates(manual):
    rows = []
    for item in manual:
        if item.get("item_type") != "bank_cash":
            continue
        for component in (item.get("bank_balance") or {}).get("components", []):
            quote = component.get("fx") or {}
            rows.append([component.get("currency"), component.get("amount"), quote.get("rate"),
                         quote.get("rate_date"), quote.get("fetched_at")])
    return rows


def boundary_rows(manual, scope):
    facts = {r["source_ref"]: r for r in scope.get("boundary_items", [])}
    rows = []
    for item in manual:
        fact = facts.get(f"wealth:{item.get('id')}", {})
        estimate = minor(fact.get("boundary_cny_amount")) if fact.get("boundary_quality") == "ESTIMATE" else None
        is_debt = str(item.get("kind")).lower() == "liability"
        label = liability_label(item) if is_debt else LABELS.get(item.get("item_type"), "登记资产")
        if item.get("item_type") == "pension_insurance":
            label += "（累计实缴保费，非现金价值）"
        if item.get("item_type") == "basic_pension":
            label += "（历史登记）"
        when = fact.get("effective_at") or item.get("value_as_of")
        rows.append([_safe(item.get("name")), label, when, minor(item.get("current_value")), estimate])
    return rows


def liability_groups(debts, total):
    """Use owner classifications and compare the registered lines to the same frozen total."""
    groups = {}
    for row in debts:
        groups.setdefault(liability_label(row), []).append(minor(row.get("current_value")))
    rows = [[label, len(values), sum(values) if None not in values else None]
            for label, values in groups.items()]
    matched = (bool(rows) and total is not None and all(row[2] is not None for row in rows)
               and sum(row[2] for row in rows) == total)
    rows.append(["登记合计" if matched else "合计待核", len(debts), total if matched else None])
    return rows


def build(view, business_date, history=()):
    """Return eight chapters from one frozen view and verified archived summaries."""
    day = date.fromisoformat(business_date)
    if day.isoformat() != business_date:
        raise ValueError("DAILY_WEALTH_DATE_INVALID")
    views = view.get("views", {})
    wealth = views.get("wealth_summary", {})
    overview = views.get("get_wealth_overview", {})
    totals = view.get("totals", {})
    manual = views.get("get_manual_wealth_items", {}).get("items", [])
    investment = views.get("get_investment_details", {})
    retirement = views.get("get_retirement_overview", {})
    issues = set(view.get("data_quality", {}).get("issues", []))
    issues.update(overview.get("issues", []))
    issues.update(retirement.get("issues", []))
    bank_quality = wealth.get("hsbc_wealth_quality", {})
    if bank_quality:
        issues.update(bank_quality.get("issues", []))
        if bank_quality.get("quality") != "STATEMENT_AT_DATE":
            issues.add("HSBC_REFERENCE_BALANCE")
    if not retirement:
        issues.add("RETIREMENT_PROJECTION_UNAVAILABLE")
    values = {}
    for output, source in (("core_assets_cny_minor", "total_assets"),
                           ("liabilities_cny_minor", "total_liabilities"),
                           ("core_net_worth_cny_minor", "net_worth")):
        value = minor(wealth.get(source, totals.get(source)))
        observed = overview.get(source + "_minor")
        if overview.get("status") == "unavailable" or (source + "_minor" in overview and observed is None):
            value = None
            issues.add("CORE_VALUATION_UNAVAILABLE")
        elif observed is not None and observed != value:
            value = None
            issues.add("CORE_OWNER_RESULTS_INCONSISTENT")
        values[output] = value
    if all(v is not None for v in values.values()) and values["core_assets_cny_minor"] - values["liabilities_cny_minor"] != values["core_net_worth_cny_minor"]:
        issues.add("CORE_TOTALS_UNRECONCILED")
        values = {k: None for k in values}
    pension = minor(wealth.get("pension_benefit", totals.get("pension_benefit_value")))
    core = values["core_net_worth_cny_minor"]
    housing_rows = [r for r in manual if r.get("kind", "").lower() == "asset" and r.get("item_type") == "housing_fund"
                    and r.get("included_in_net_worth") is True]
    housing_values = [minor(r.get("current_value")) for r in housing_rows]
    housing = sum(housing_values) if housing_values and all(v is not None for v in housing_values) else None
    summary = dict(schema_version=SCHEMA, template_version=TEMPLATE, business_date=business_date,
                   captured_at=view.get("captured_at"), scope_version=SCOPE, scope_signature=_signature(manual),
                   **values, pension_benefit_cny_minor=pension,
                   extended_net_worth_cny_minor=core + pension if core is not None and pension is not None else None,
                   housing_assets_cny_minor=housing, ordinary_investable_cny_minor=None)
    scope = view.get("annual_report_scope")
    if scope is not None:
        if scope.get("revision") != 1:
            issues.add("ANNUAL_REPORT_BINDING_UNVERIFIED")
        if (scope.get("revision") == 1 and scope.get("qualified") is True
                and scope.get("denominator") == REGISTERED_LIQUID_ASSETS):
            summary["ordinary_investable_cny_minor"] = scope.get("amount_cny_minor")
        if summary["ordinary_investable_cny_minor"] is None:
            issues.add("ANNUAL_INVESTABLE_DENOMINATOR_UNVERIFIED")
    prior_rows = _history(history)
    previous = prior_rows.get((day - timedelta(days=1)).isoformat())
    comparable = previous and previous.get("scope_version") == SCOPE and previous.get("scope_signature") == summary["scope_signature"]
    prior_core = previous.get("core_net_worth_cny_minor") if comparable else None
    delta = core - prior_core if core is not None and prior_core is not None else None
    summary["daily_net_worth_change_cny_minor"] = delta
    if previous and not comparable:
        issues.add("HISTORICAL_SCOPE_NOT_COMPARABLE")
    trend = [r for d, r in sorted(prior_rows.items()) if d < business_date]
    trend = [dict(business_date=r["business_date"], captured_at=r.get("captured_at"),
                  core_net_worth_cny_minor=r.get("core_net_worth_cny_minor"),
                  comparable=r.get("scope_version") == SCOPE and r.get("scope_signature") == summary["scope_signature"])
             for r in trend[-30:]]
    trend.append(dict(business_date=business_date, captured_at=summary["captured_at"], core_net_worth_cny_minor=core, comparable=True))
    quality = "PARTIAL" if issues or any(v is None for v in values.values()) or not retirement or retirement.get("coverage") != "complete" else "COMPLETE"
    summary["quality"] = quality
    chapters = []
    overview_rows = [("核心总资产", _money(values["core_assets_cny_minor"])), ("总负债", _money(values["liabilities_cny_minor"])),
                     ("核心净资产", _money(core)), ("负债率", _percent(values["liabilities_cny_minor"], values["core_assets_cny_minor"])),
                     ("较上一自然日净资产变化", _money(delta))]
    chapters.append("## 一、资产负债总览\n\n" + _table(["指标", "冻结观察值"], overview_rows)
                    + "\n\n金额以人民币计；PARTIAL 是当前已登记范围的观察，不表示账户覆盖完整。缺失上日或口径不可比时，变化为 UNKNOWN。")
    asset_rows = []
    for r in investment.get("items", []):
        asset_rows.append((r.get("name"), "投资持仓 / " + str(r.get("asset_class") or r.get("economic_asset_class") or "UNKNOWN"),
                           _native(r), _money(minor(r.get("market_value_cny"))), r.get("source"), r.get("data_updated_date"),
                           "Portfolio 未经财富调整的原值；不可逐行加总为核心资产；" + (_quality(r) or "UNKNOWN")))
    adjustments = {r.get("wealth_item_id"): r for r in wealth.get("investment", {}).get("adjustments", [])}
    for r in manual:
        if r.get("kind", "").lower() != "asset":
            continue
        included = r.get("effective_included_in_net_worth", r.get("included_in_net_worth"))
        counted = "计入核心" if included is True else "仅展示"
        if r.get("already_investment_accounted"):
            treatment = adjustments.get(r.get("id"), {}).get("treatment")
            counted = {"reclassified": "金额级重分类（从普通投资移出，不新增总资产）",
                       "excluded": "金额级已排除核心（从普通投资扣除，仅展示）"}.get(
                           treatment, "金额级投资关联（核心处理资格未核）")
            counted += "；未映射到具体证券，不重复加总"
        asset_rows.append((r.get("name"), LABELS.get(r.get("item_type"), r.get("item_type")), _native(r),
                           _money(minor(r.get("current_value"))), r.get("source_type"), r.get("value_as_of"), counted + "；" + _quality(r)))
        for component in (r.get("bank_balance") or {}).get("components", []):
            asset_rows.append(("↳ " + str(component.get("ref")), component.get("kind"),
                               f"{component.get('currency')} {component.get('amount')}", _money(minor(component.get("cny_amount"))),
                               "银行参考分量（已包含于上行）", r.get("value_as_of"), "不可重复加总"))
    chapters.append("## 二、全部资产明细\n\n" + (_table(["名称", "分类", "原币", "人民币", "来源", "数据日期", "纳入/质量"], asset_rows)
                    if asset_rows else UNKNOWN) + "\n\n投资明细为 Portfolio 原值，养老金关联扣除以 WealthService 为准；不能把表中所有行再次加总成核心资产。")
    debts = [r for r in manual if r.get("kind", "").lower() == "liability"]
    debt_rows = [(r.get("name"), liability_label(r) if scope is not None else LABELS.get(r.get("item_type"), r.get("item_type")),
                  _native(r), _money(minor(r.get("current_value"))),
                  _percent(minor(r.get("current_value")), values["liabilities_cny_minor"]), r.get("value_as_of"), _quality(r) or "UNKNOWN") for r in debts]
    chapters.append("## 三、负债明细、结构与成本\n\n" + (_table(["名称", "分类", "原币", "人民币", "负债占比", "数据日期", "质量"], debt_rows)
                    if debt_rows else "无已登记负债明细；不据此证明负债为零。")
                    + "\n\n年化利率及利息成本：" + UNKNOWN + "。当前财富记录未提供已确认利率合同，不从名称或备注推断。"
                    + "\n\n负债变化：" + _money(values["liabilities_cny_minor"] - previous["liabilities_cny_minor"]
                    if comparable and values["liabilities_cny_minor"] is not None and previous.get("liabilities_cny_minor") is not None else None)
                    + "；余额下降不自动认定为已还款。")
    if scope is not None:
        chapters[-1] += "\n\n" + _table(["登记类别", "笔数", "登记余额（人民币）"],
            [(label, count, _money(value)) for label, count, value in liability_groups(debts, values["liabilities_cny_minor"])])
        chapters[-1] += "\n\n登记观察值不等于日界确证。还款提醒及额度占用不重复计入。"
    retirement_rows = []
    for pillar in retirement.get("pillars", []):
        for r in pillar.get("items", []):
            retirement_rows.append((f"第{pillar.get('pillar')}支柱", r.get("name"), r.get("asset_type"),
                                    _money(r.get("registered_amount_cny_minor")), r.get("amount_semantics"),
                                    r.get("value_as_of"), r.get("deduplication"), _quality(r) or "UNKNOWN"))
    chapters.append("## 四、三支柱养老登记与权益\n\n" + (_table(["支柱", "名称", "类型", "登记人民币", "金额语义", "数据日期", "去重", "质量"], retirement_rows)
                    if retirement_rows else UNKNOWN)
                    + f"\n\n原养老登记合计：{_money(retirement.get('registered_amount_cny_minor'))}；覆盖：{_safe(retirement.get('coverage', 'unknown'))}。"
                    + "登记金额可能混合余额、累计保费及未明确归属权益，不等同可支配金额或退休收入。住房公积金不列入养老支柱。")
    unassigned = retirement.get("unassigned_retirement_positions", [])
    if unassigned:
        chapters[-1] += "\n\n未分配支柱持仓（重叠未核，不再相加）：\n\n" + _table(["名称", "观察人民币", "质量"], [
            (r.get("name"), _money(r.get("observed_amount_cny_minor")), _quality(r) or "UNKNOWN") for r in unassigned])
    chapters.append("## 五、综合财富与独立口径\n\n" + _table(["口径", "金额/资格"], [
        ("核心净资产", _money(core)), ("独立、未计核心的养老保障权益", _money(pension)),
        ("含上述养老权益的扩展净资产参考", _money(summary["extended_net_worth_cny_minor"])),
        ("住房公积金（核心内子集，不另加）", _money(housing)), ("普通可投资资产", _money(summary["ordinary_investable_cny_minor"]))])
        + "\n\n扩展参考仅复用 WealthService 的 pension_benefit，不能直接叠加三支柱登记总额。核心资产、住房用途受限资产及可投资分母保留各自资格。"
        + ("年度同次冻结按登记流动资产口径投影，排除住房公积金及独立养老。"
           if scope is not None else "本版日报尚未接入普通可投资分母的同冻结专业投影，统一显示 UNKNOWN，不以核心资产或投资余额替代。"))
    if scope is not None:
        chapters[-1] += "\n\n" + _table(["登记项目", "类别", "数据日期", "冻结观察（人民币）", "日界估计（人民币）"], [
            (name, label, when, _money(value), _money(estimate))
            for name, label, when, value, estimate in boundary_rows(manual, scope)])
        chapters[-1] += "\n\n核心净资产及扩展参考为观察值。日界估计仅作核验，不回填缺失值。"
        if scope.get("revision"):
            chapters[-1] += f" 年度首版 U1 · 修订 {scope['revision']}。"
        if rates := bank_rates(manual):
            chapters[-1] += "\n\n" + _table(["原币", "金额", "兑人民币参考汇率", "汇率日期", "取价时间"], [
                (currency, value, rate or UNKNOWN, str(day or "UNKNOWN").replace("-", "/"),
                 str(fetched or "UNKNOWN").replace("-", "/", 2)) for currency, value, rate, day, fetched in rates])
        if summary["ordinary_investable_cny_minor"] is None:
            chapters[-1] += "\n\n" + _safe(scope.get("gap", "普通可投资资产缺同冻结合格投影")) + "，不能用总资产扣减倒推。"
    trend_rows = [(r["business_date"], _money(r["core_net_worth_cny_minor"]), "同口径" if r["comparable"] else "口径不可比") for r in trend]
    comparisons = []
    for lag in (7, 30):
        baseline = prior_rows.get((day - timedelta(days=lag)).isoformat())
        allowed = baseline and baseline.get("scope_version") == SCOPE and baseline.get("scope_signature") == summary["scope_signature"]
        value = baseline.get("core_net_worth_cny_minor") if allowed else None
        comparisons.append(f"{lag}日变化：{_money(core - value if core is not None and value is not None else None)}")
    chapters.append("## 六、历史趋势\n\n" + _table(["业务日", "核心净资产", "可比性"], trend_rows)
                    + "\n\n" + _sparkline(trend) + "\n\n" + "；".join(comparisons)
                    + "。仅使用已验证归档，不使用实时数值重建缺失日期。")
    chapters.append("## 七、已确认目标与降杠杆进度\n\n目标金额、截止日期及确认版本：" + UNKNOWN
                    + "。本次冻结未包含可验证的正式财务目标，不能从投资偏好或历史对话生成目标。"
                    + "\n\n当前负债及负债率见第一章；目标达成比例、剩余缺口及预计完成日期均为 UNKNOWN。")
    chapters.append("## 八、有证变化与每日总结\n\n"
                    + (f"相邻日同口径核心净资产变化 {_money(delta)}。" if delta is not None else "尚无相邻日同口径完整基线，净资产变化 UNKNOWN。")
                    + "余额及估值变化仅构成观察差异；有证资金流、投资收益和原因按原专业 Owner 合同，当前未冻结相关证明时均为 UNKNOWN。"
                    + "不使用持仓盈亏差分或 residual 填补原因。\n\n"
                    + f"报告质量：{quality}。重大缺口/限制：" + ("、".join(_safe(i) for i in sorted(issues)) if issues else "未发现新增已知错误；覆盖仍按原来源声明。"))
    header = (f"# WealthPilot 每日资产负债报告\n\n业务日 {business_date} · 00:00 北京时间为业务日界\n\n"
              f"实际捕获 {_safe(view.get('captured_at'))} · 模板 {TEMPLATE} · {quality}\n\n"
              "本报告为原 00:10 作业实际冻结观察，不能冒称精确零点事实。金额日期、来源时点和实际捕获时间分别保留。\n\n")
    return dict(schema_version=SCHEMA, template_version=TEMPLATE, markdown=header + "\n\n".join(chapters) + "\n",
                summary=summary, trend=trend, quality=quality, issues=sorted(issues))
