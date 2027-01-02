"""R2 draft inputs from immutable daily observations; no publication or refresh."""
from contextlib import closing
from copy import deepcopy
from datetime import date, datetime, timedelta

from backend.services.weekly_investment.report_workflow import period, digest
from . import render, service, daily_sources


TEMPLATE = "wealth-period-2.0"
AMOUNTS = {
    "core_assets_cny_minor": "核心总资产",
    "liabilities_cny_minor": "总负债",
    "core_net_worth_cny_minor": "核心净资产",
    "investment_assets_cny_minor": "财富口径投资资产",
    "cash_deposits_cny_minor": "现金及存款",
    "housing_assets_cny_minor": "住房公积金（核心内子集）",
    "pension_benefit_cny_minor": "独立养老保障权益",
    "extended_net_worth_cny_minor": "扩展净资产参考",
    "ordinary_investable_cny_minor": "普通可投资资产",
}


def _scope(summary, rows):
    """Prove the original signature before projecting any narrower comparison."""
    if (summary.get("scope_version") != render.SCOPE or not isinstance(rows, list)
            or any(row.get("id") is None for row in rows)
            or len({str(row["id"]) for row in rows}) != len(rows)
            or render._signature(rows) != summary.get("scope_signature")):
        return {}
    return _project_scope(rows)


def _project_scope(rows):
    def independent(row):
        return (row.get("kind") == "asset" and row.get("category") == "retirement_long_term"
                and row.get("item_type") in render.PENSION_TYPES
                and row.get("included_in_net_worth") is False
                and row.get("already_investment_accounted") is False
                and row.get("effective_included_in_net_worth") is False)

    return dict(core_scope=render._signature([row for row in rows if not independent(row)]),
                reviewed_scope=render._signature(rows))


def _comparison_scope(summary, rows, overlay):
    shape = _scope(summary, rows)
    additions = [item.pop("scope_row") for item in overlay.get("reviewed_pensions", ())]
    if shape and additions:
        effective = [*rows, *additions]
        if len({str(item["id"]) for item in effective}) != len(effective):
            raise service.ReportError("DAILY_WEALTH_INVALID_OBSERVATION")
        revised = _project_scope(effective)
        if revised["core_scope"] != shape["core_scope"]:
            raise service.ReportError("DAILY_WEALTH_INVALID_OBSERVATION")
        shape = revised
    return shape


def _observe(archive, day, *, html=False, database=None, contract=None):
    key = day.isoformat()
    record = archive.read_record(key)
    if record is None:
        return None
    capture = archive.read_capture(key, record["revision"])
    view = capture["view"]
    observed = datetime.fromisoformat(view["captured_at"])
    if (view.get("portfolio_id") != archive.portfolio_id or view.get("state") != "ready"
            or observed.utcoffset() is None or not service.pending_window(day, observed)):
        raise service.ReportError("DAILY_WEALTH_INVALID_OBSERVATION")
    overlay = {}
    if day == service.ANNUAL_BOUNDARY_DAY and database and contract and view.get("annual_report_scope") is not None:
        from .opening_reference import bound_scope
        overlay = bound_scope(database, contract, archive.portfolio_id, day, view)
        view = {**view, "annual_report_scope": {**view["annual_report_scope"], **overlay}}
    result = record if record["status"] == "ARCHIVED" else render.build(capture["view"], key, capture["history"])
    supplemental = None
    if html and database and contract and day == date(2027, 1, 2):
        from . import bank_review
        if capture["sha256"] == bank_review.FROZEN:
            view = deepcopy(view)
            rows = view["views"]["get_manual_wealth_items"]["items"]
            updates, events, proof = bank_review.correction(
                database, contract, archive.portfolio_id, capture, {r["id"]: r for r in rows})
            bank_review.apply_closing(view, updates)
            result = render.build(view, key, capture["history"])
            supplemental = events, proof
    summary = dict(result["summary"])
    wealth = view.get("views", {}).get("wealth_summary", {})
    # Use the already adjusted WealthService category values, never raw holding sums.
    categories = wealth.get("asset_breakdown", [])
    for category, field in (("investment", "investment_assets_cny_minor"),
                            ("cash_deposits", "cash_deposits_cny_minor")):
        matches = [row for row in categories if row.get("category") == category]
        summary[field] = (render.minor(matches[0].get("value")) if len(matches) == 1
                          and summary.get("core_assets_cny_minor") is not None else None)
    reference = dict(kind="wealth_observation", business_date=key, revision=record["revision"],
                     captured_at=view["captured_at"], snapshot_sha256=capture["sha256"],
                     source_status=record["status"], quality=result["quality"])
    if record["status"] == "ARCHIVED":
        reference.update(record_id=record["record_id"], report_sha256=record["report_sha256"])
    observation = dict(summary=summary, reference=reference, markdown=result["markdown"], issues=result["issues"])
    views = view.get("views", {})
    manual = views.get("get_manual_wealth_items", {}).get("items", [])
    if overlay or day != service.ANNUAL_BOUNDARY_DAY:
        summary.update(_comparison_scope(summary, manual, overlay))
    if html:
        # Compare only anchor clocks; never expose account keys or derive a flow from a reset.
        observation["anchors"] = {r["id"]: (r.get("bank_balance") or {}).get("confirmed_at") for r in manual
                                  if r.get("item_type") == "bank_cash" and r.get("id") is not None}
        retirement = views.get("get_retirement_overview", {})
        investment = views.get("get_investment_details", {})
        pension = [{"label": f"第{pillar.get('pillar')}支柱", "value": pillar.get("registered_amount_cny_minor"),
                    "items": [{"label": item.get("name"), "value": item.get("registered_amount_cny_minor"),
                               "semantics": item.get("amount_semantics")} for item in pillar.get("items", [])]}
                   for pillar in retirement.get("pillars", [])]
        history = {k: dict(v) for k, v in render._history(capture["history"]).items()}
        if day > service.ANNUAL_BOUNDARY_DAY:
            _bind_history(archive, day, history, summary)
        trend = _observed_points(day, history, summary)
        observation["html_presentation"] = {
            "pension": pension,
            "pension_registered": retirement.get("registered_amount_cny_minor"),
            "manual_assets": [{"label": row.get("name"), "value": render.minor(row.get("current_value")),
                               "bank_components": [{key: component.get(key) for key in ("kind", "currency", "amount", "cny_amount")}
                                   for component in (row.get("bank_balance") or {}).get("components", [])]}
                              for row in manual if row.get("kind", "").lower() == "asset"
                              and row.get("item_type") in ("bank_cash", "time_deposit", "housing_fund")],
            "markdown": result["markdown"],
            "issues": result["issues"],
            "charts": [
                dict(kind="bar", title="核心资产结构", unit="CNY_MINOR", points=[
                    dict(label=row.get("label") or row.get("category"), value=render.minor(row.get("value")))
                    for row in categories]),
                dict(kind="bar", title="主要投资持仓参考", unit="CNY_MINOR", points=[
                    dict(label=row.get("name"), value=render.minor(row.get("market_value_cny")))
                    for row in investment.get("items", [])]),
                dict(kind="line", title="核心净资产观察趋势", unit="CNY_MINOR", points=trend),
                dict(kind="bar", title="负债结构", unit="CNY_MINOR", points=[
                    dict(label=row.get("name"), value=render.minor(row.get("current_value")))
                    for row in manual if row.get("kind", "").lower() == "liability"]),
                dict(kind="bar", title="养老三支柱登记", unit="CNY_MINOR", points=[
                    dict(label=f"第{row.get('pillar')}支柱", value=row.get("registered_amount_cny_minor"))
                    for row in retirement.get("pillars", [])]),
            ],
        }
        if view.get("annual_report_scope") is not None:
            presentation = observation["html_presentation"]
            scope = view["annual_report_scope"]
            presentation["boundary_items"] = render.boundary_rows(manual, scope)
            presentation["denominator_gap"] = scope.get("gap")
            presentation["annual_revision"] = scope.get("revision")
            presentation["denominator_issues"] = scope.get("issues", [])
            if (scope.get("revision") in {1, 2}
                    and scope.get("denominator") == render.REGISTERED_LIQUID_ASSETS):
                for field in ("investment_anchor_revision", "reference_amount_cny_minor", "reference_basis", "reference_components",
                              "reference_limitations", "reference_wealth_gap_cny_minor"):
                    if field in scope:
                        presentation[field] = scope[field]
            presentation["bank_fx"] = render.bank_rates(manual)
            presentation["liability_groups"] = render.liability_groups(
                [row for row in manual if row.get("kind", "").lower() == "liability"],
                summary.get("liabilities_cny_minor"))
    if supplemental:
        observation["bank_supplement"] = supplemental
    if overlay:
        from .opening_reference import apply_review
        apply_review(observation, overlay)
    return observation


def _bind_history(archive, day, history, summary):
    # History contains summaries, not item classifications. Resolve only
    # mismatched adjacent cuts and require the exact archived report identity.
    for key in sorted(history):
        row = history[key]
        if not max(service.ANNUAL_BOUNDARY_DAY, day - timedelta(days=30)).isoformat() <= key < day.isoformat():
            continue
        following = summary if key == (day - timedelta(days=1)).isoformat() else history.get(
            (date.fromisoformat(key) + timedelta(days=1)).isoformat())
        if following and not _comparable(row, following):
            _bind_frozen_row(archive, row)
            if following is not summary:
                _bind_frozen_row(archive, following)


def _bind_frozen_row(archive, row):
    if "core_scope" in row:
        return
    key = row["business_date"]
    original = archive.read_record(key)
    if (original and original["status"] == "ARCHIVED"
            and row.get("report_sha256") == original["report_sha256"]
            and row.get("scope_signature") == original["summary"].get("scope_signature")):
        rows = original["snapshot"]["views"]["get_manual_wealth_items"]["items"]
        row.update(_scope(row, rows))


def _observed_points(day, history, summary):
    """HTML shows original frozen observations. Period deltas still require comparable endpoints."""
    points = []
    previous = None
    first = min(history, default=day.isoformat())
    for offset in range(30, -1, -1):
        past = (day - timedelta(days=offset)).isoformat()
        record = summary if offset == 0 else history.get(past)
        if offset and past < first and record is None:
            continue
        value = record.get("core_net_worth_cny_minor") if record else None
        point = dict(date=past, value=value)
        if record is not None and value is None:
            point["unverified"] = True
        if previous and value is not None and not _comparable(previous, record):
            point["break_before"] = True
        points.append(point)
        previous = record if value is not None else None
    return points


def _comparable(left, right, *, field="core_scope"):
    if not (left and right and left.get("scope_version") and left.get("scope_signature")
            and left["scope_version"] == right.get("scope_version") and right.get("scope_signature")):
        return False
    if left.get(field) and right.get(field):
        return left[field] == right[field]
    return left["scope_signature"] == right["scope_signature"]


def read_report_input(folder, portfolio_id, cutoff: date, *, html=False, database=None, contract=None):
    """Return a deterministic candidate document; Sunday replaces the daily report.

    A weekly period has seven closing observations and a distinct opening
    boundary. Missing observations are explicit nulls; no current-state fallback.
    """
    selected = period("wealth", cutoff)
    if html and selected["frequency"] != "daily":
        raise ValueError("REPORT_HTML_TEMPLATE_INVALID")
    start = date.fromisoformat(selected["start"])
    days = [start + timedelta(days=i) for i in range((cutoff - start).days + 1)]
    observations = {}
    with closing(service.open_archive(folder, portfolio_id)) as archive:
        for day in days:
            options = {"html": True} if html else {}
            if database and contract and (day == service.ANNUAL_BOUNDARY_DAY or (html and day == cutoff)):
                options.update(database=database, contract=contract)
            observations[day] = _observe(archive, day, **options)
    closing_observation = observations[cutoff]
    missing = [day.isoformat() for day in days if observations[day] is None]
    evidence = [observations[day]["reference"] for day in days if observations[day] is not None]
    if closing_observation is None:
        return dict(status="MISSING", period=selected, document=None,
                    missing_dates=missing, evidence=evidence)
    end = closing_observation["summary"]
    opening = observations[start]["summary"] if observations[start] else None
    crosses = start < service.ANNUAL_BOUNDARY_DAY <= cutoff
    comparable = not crosses and _comparable(opening, end)
    full_scope = _comparable(opening, end, field="reviewed_scope")
    changes = {}
    adjustment = not full_scope or any(ref.get("late_pension_cny_minor") for ref in evidence
                                       if ref["business_date"] != start.isoformat())
    for key in AMOUNTS:
        before = opening.get(key) if opening else None
        after = end.get(key)
        amended = adjustment and key in {"pension_benefit_cny_minor", "extended_net_worth_cny_minor"}
        changes[key] = after - before if comparable and not amended and before is not None and after is not None else None
    points = []
    for day in days[1:]:
        obs = observations[day]
        summary = obs["summary"] if obs else None
        same_scope = not (day < service.ANNUAL_BOUNDARY_DAY <= cutoff) and _comparable(summary, end)
        points.append(dict(date=day.isoformat(), captured_at=summary.get("captured_at") if summary else None,
                           value=(summary.get("core_net_worth_cny_minor") if same_scope else None),
                           comparable=same_scope, quality=obs["reference"]["quality"] if obs else "MISSING"))
    quality = "PARTIAL" if (missing or not comparable or any(end.get(key) is None for key in AMOUNTS) or any(
        obs["reference"]["quality"] != "COMPLETE" or not _comparable(obs["summary"], end)
        for obs in observations.values() if obs)) else "COMPLETE"
    metrics = dict(unit="CNY_MINOR", quality=quality, missing_dates=missing, endpoint_comparable=comparable,
                   closing={key: end.get(key) for key in AMOUNTS}, changes=changes,
                   income_cny_minor=None, expense_cny_minor=None, repayment_cny_minor=None,
                   investment_return_cny_minor=None)
    charts = [dict(kind="line", title="核心净资产观察趋势", unit="CNY_MINOR", connect_gaps=False,
                   points=points)]
    if closing_observation["reference"].get("annual_revision"):
        metrics["annual_wealth_revision"] = closing_observation["reference"]["annual_revision"]
        metrics["annual_anchor_basis"] = "BOUND_SOURCE_ESTIMATE"
    if html:
        presentation = closing_observation["html_presentation"]
        metrics["html_presentation"] = presentation
        if database and contract:
            opening_metrics = {key: opening.get(key) if opening else None for key in AMOUNTS}
            metrics["opening"] = opening_metrics
            metrics["attribution"] = daily_sources.read_period(
                database, contract, portfolio_id, folder, start, cutoff)
            if "bank_supplement" in closing_observation:
                from .bank_review import reconcile
                events, proof = closing_observation["bank_supplement"]
                reconcile(metrics["attribution"], events)
                evidence.append(proof)
            metrics["investment_return_cny_minor"] = metrics["attribution"].get("formal_gain")
            if observations[start]:
                left, right = observations[start]["anchors"], closing_observation["anchors"]
                metrics["attribution"]["anchor_changes"] = sum(
                    bool(right[k] and left[k] != right[k]) for k in left.keys() & right.keys())
            evidence.append(dict(kind="wealth_period_attribution", start=start.isoformat(),
                                 end_exclusive=cutoff.isoformat(), sha256=digest(metrics["attribution"])))
            metrics["quality"] = quality = "PARTIAL"  # observed events are never full cash coverage
    weekly = selected["frequency"] == "weekly"
    title = "财富周报" if weekly else "财富日报"
    lines = [f"# {title} V2.0", "", f"统计周期（北京时间）：{selected['start']} 00:00 至 {selected['end_exclusive']} 00:00（末端不含）",
             f"期末实际捕获：{closing_observation['reference']['captured_at']}；质量：{quality}。", "",
             "底层观察为原00:10冻结，不代表市场收盘或精确零点余额。以下为待确认报告草稿。", "",
             "## 期末财富与期间变化", "", "| 指标 | 期末观察 | 期间观察差 |", "| --- | --- | --- |"]
    lines.extend(f"| {label} | {render._money(end.get(key))} | {render._money(changes[key])} |"
                 for key, label in AMOUNTS.items())
    notice = ("同口径观察差不能推算收支、还款或收益。详见同期可核事实。" if "attribution" in metrics else
              "期间差为同口径端点观察差，不等同收益、还款或资金流。收入、支出、偿债额、投资收益及原因：UNKNOWN（无同周期已核证据）。")
    lines.extend(["", notice,
                  "", "## 期间趋势与覆盖", "", "| 截止日 | 核心净资产 | 质量 |", "| --- | --- | --- |"])
    lines.extend(f"| {point['date']} | {render._money(point['value'])} | {point['quality']} |" for point in points)
    lines.extend(["", "缺失边界：" + ("、".join(missing) or "无") + "。缺失或不可比点不连线。",
                  "期初、期末范围" + ("可比。" if comparable else "不可比或缺失，期间变化保留 UNKNOWN。"),
                  "", "## 期末原冻结明细与资格", "", "以下为期末单日原系统证据；其中相邻日/7日/30日观察差保留原语义，不是本报告期间归因。", "",
                  "本节仅转录首版观察，期后补登采用上方经审核的年度修订金额。" if closing_observation["reference"].get("late_pension_cny_minor") else "",
                  closing_observation["markdown"]])
    if closing_observation["reference"].get("late_pension_cny_minor"):
        lines.extend(["", "## 年度补登", "", "第一支柱个人账户按有证补登。补登金额 " +
                      render._money(closing_observation["reference"]["late_pension_cny_minor"])
                      + "，不计当日收入，不动原核心及投资锚。"])
    if metrics.get("attribution"):
        lines.extend(["", "## 同期可核事实", "", *daily_sources.attribution_lines(metrics["attribution"])])
    document = dict(markdown="\n".join(lines), metrics=metrics, charts=charts, evidence=evidence,
                    template_version=TEMPLATE)
    return dict(status="READY", period=selected, document=document)
