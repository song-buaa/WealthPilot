"""Synthetic layout and archive regression; real Golden Master stays private."""
from copy import deepcopy
from datetime import date
from hashlib import sha256

import pytest

from backend.services.weekly_investment.daily_html import CURRENT_TEMPLATES, TEMPLATES, render
from backend.services.weekly_investment.report_workflow import ReportWorkflowError, digest
from tests.test_daily_report_html import DAY, document, workflow, _source


def investment_document(gain):
    def metric(value):
        return {"value": value, "status": "ESTIMATED" if value is not None else "UNKNOWN"}

    source = _source("investment", DAY)
    report = source["metrics"]["report"]
    report["portfolio"] = {"net_investment_gain": metric(gain), "modified_dietz": metric("0.02")}
    accounts = [
        {"source": "TIGER", "aligned_attribution": {
            "instruments": [
                {"instrument_ref": f"item{i}", "instrument_name": f"合成标的{i}",
                 "covered_contribution": str(v)}
                for i, v in enumerate([4, 3, 2, 1, -4, -3, -2, -1, 0])
            ]
        }}
    ]
    report["decision_reference"] = {
        "aligned_attribution": {
            "quality": "PARTIAL", "categories": {"EQUITY": "5", "CASH": "-2"},
            "covered_contribution": "3", "portfolio_unallocated_after_translation": "1",
            "account_to_portfolio_translation_difference": "-1",
            "portfolio_unexplained_difference": "0", "account_unallocated": {"TIGER": "1"},
        },
        "accounts": accounts,
        # Deliberately inconsistent alternate data must never become displayed attribution.
        "gross_category_contributions": {"UNCLASSIFIED": "999999"},
        "gross_price_contributions": [{"instrument_name": "错误归因", "gross_price_contribution": "999999"}],
    }
    return {"metrics": source["metrics"], "evidence": [], "charts": [],
            "markdown": "DO_NOT_DUMP <script>", "template_version": CURRENT_TEMPLATES["investment"]}


@pytest.mark.parametrize("gain,first", [("1", "合成标的0"), ("-1", "合成标的4"), ("0", "合成标的0")])
def test_aligned_rank_sign_and_safe_output(gain, first):
    doc = investment_document(gain)
    html = render("investment", date(2026, 12, 24), doc).decode()
    assert "2026年12月24日" in html and "2026年12月23日" not in html
    rank = html.split('<div class="instrument-initial">')[1].split('<div class="instrument-extra">')[0]
    assert rank.count('class="barrow"') == 6 and first in rank.split('class="barrow"')[1]
    expanded = html.split('<div class="instrument-extra">')[1].split('class="instrument-arrow"')[0]
    assert expanded.count('class="barrow"') == 9
    assert html.count('id="instrument-toggle"') == 1
    assert "错误归因" not in html and "999999" not in html and "DO_NOT_DUMP" not in html
    assert html.count("<section>") == 7


@pytest.mark.parametrize("status,expected", [("COMPLETE", "已确认当日无成交"), ("PARTIAL", "尚未查到已确认成交"),
                                              ("UNKNOWN", "尚未查到已确认成交")])
def test_no_execution_and_missing_attribution(status, expected):
    doc = investment_document(None)
    report = doc["metrics"]["report"]
    report["decision_reference"].pop("aligned_attribution")
    report["trade_activity"] = {"status": status, "executions": [], "coverage": [
        {"source": "TIGER", "status": "UNKNOWN", "known_execution_count": None},
        {"source": "HSBC_ONE", "status": "NOT_APPLICABLE", "known_execution_count": 0}]}
    html = render("investment", DAY, doc).decode()
    assert expected in html
    assert "缺少对齐端点归因证据" in html and "错误归因" not in html
    assert "0 笔" not in html
    assert "待核" in html


def test_mixed_currency_trade_and_unqualified_pnl():
    doc = investment_document("1")
    report = doc["metrics"]["report"]
    report["trade_activity"] = {"status": "PARTIAL", "executions": [
        {"source": "TIGER", "direction": "BUY", "instrument_name": "<long instrument>",
         "quantity": "0.00000001", "price": "123.456", "currency": "USD",
         "source_reported_quote_amount": "0.25", "quote_currency": "HKD",
         "buy_since_fill_pnl": {"status": "UNKNOWN", "amount": None}},
        {"source": "IBKR", "direction": "SELL", "instrument_name": "示例",
         "quantity": "2", "price": "3.14", "currency": "EUR",
         "gross_calculated_amount": "6.28", "realized_pnl": {"amount": "1", "currency": "EUR", "status": "FACT"}},
    ]}
    html = render("investment", DAY, doc).decode()
    assert "0.00000001" in html and "123.456 USD" in html and "0.25 HKD" in html
    assert "6.28 EUR" in html and "1.00 EUR" in html and "损益待核" in html
    assert "&lt;long instrument&gt;" in html and "<long instrument>" not in html


def test_wealth_gap_unknown_and_no_markdown_dump():
    source = _source("wealth", DAY)
    metrics = source["document"]["metrics"]
    metrics["html_presentation"]["charts"] = [
        {"title": "核心净资产观察趋势", "points": [
            {"date": "2026-12-18", "value": 100}, {"date": "2026-12-19", "value": None},
            {"date": "2026-12-20", "value": 100}]}]
    doc = {"metrics": metrics, "charts": [], "evidence": [], "markdown": "DO_NOT_DUMP",
           "template_version": CURRENT_TEMPLATES["wealth"]}
    html = render("wealth", DAY, doc).decode()
    assert "归档缺失" in html and "DO_NOT_DUMP" not in html and "&lt;unsafe&gt;" not in html
    assert html.count("<section>") == 8
    # Only horizontal axis lines; no bridge across the missing date.
    assert 'stroke="#2563eb" stroke-width="2"' not in html
    assert "普通信用卡欠款尚未登记，不能视为零" in html


@pytest.mark.parametrize("kind", ["wealth", "investment"])
def test_v1_and_v2_archive_exact_bytes_and_version_conflict(workflow, kind):
    old = document(workflow, kind)
    old_entry = workflow.preview(kind, DAY, old)
    new = deepcopy(old)
    new["template_version"] = CURRENT_TEMPLATES[kind]
    with pytest.raises(ReportWorkflowError, match="VERSION_CONFLICT"):
        workflow.preview(kind, DAY, new)
    current = workflow.preview(kind, DAY, new, expected_parent=old_entry["fingerprint"])
    assert workflow.read(kind, DAY, old_entry["revision"]) == old_entry
    assert old_entry["document"]["html_artifact"]["template_version"] == TEMPLATES[kind]
    artifact = current["document"]["html_artifact"]
    assert artifact["sha256"] == sha256(render(kind, DAY, new)).hexdigest()
    args = kind, DAY, current["revision"], current["fingerprint"]
    with pytest.raises(ReportWorkflowError, match="CONFIRMATION_REQUIRED"):
        workflow.publish_confirmed(*args)
    workflow.confirm(*args, confirmed=True, confirmation="isolated exact version")
    saved = workflow.publish_confirmed(*args)
    assert saved["document"]["html_artifact"] == artifact
    assert saved["fingerprint"] == current["fingerprint"]
    assert workflow.publish_confirmed(*args) == saved


def test_incomplete_endpoints_are_reference_subtotals_and_unknown_principal():
    doc = investment_document(None)
    report = doc['metrics']['report']
    d = report['decision_reference']
    d['accounts'] = [{'source':'TIGER','opening':{'value':'100'},'closing':{'value':'110'}},
                     {'source':'IBKR','opening':{'value':None},'closing':{'value':'300'},'reason':'缺覆盖本金'}]
    d['reference_asset_totals'] = {'opening':{'value':'100','covered_sources':1},'closing':{'value':'410','covered_sources':2}}
    d['decision_portfolio'] = {'covered_gain_subtotal':{'status':'PARTIAL','value':'10','included':[{'source':'TIGER'}]}}
    d['observed_activity'] = {'CMB_CHAOCHAOBAO':{'entries':[{'transfer_scope':'UNKNOWN','cny_amount':'12','applied_to_closing':True}]}}
    doc['metrics']['week_to_date'] = {'decision_reference':d}
    html = render('investment', DAY, doc).decode()
    assert '期初同范围参考资产' in html and '期末同范围参考资产' in html
    assert '期末全部已覆盖参考资产（2/6）' in html
    assert '共同估值范围 1/6' in html and '差额不等于收益' in html
    # The old fixture has only an opaque strict subtotal and no eligible detail.
    assert '账户条件净收益小计' in html and '金额覆盖 0/6' in html and '金额覆盖 1/6' not in html
    assert '资金归属待核' in html and '已反映于账户期末观察' in html
    assert '组合净收益 = 期末组合估值' not in html and '当日期间收益缺证：IBKR' in html


def test_matched_internal_legs_not_repeated_as_unknown_or_external():
    doc = investment_document(None)
    d = doc['metrics']['report']['decision_reference']
    d['decision_portfolio'] = {'conditional_six_source': {'matched_internal_transfers': [
        {'sources':['HSBC_ONE','TIGER'],'legs':['bank-leg','broker-leg'],'native_amounts':['12','-12'],'currency':'HKD'}],
        'external_flow_evidence':[{'source':'HSBC_ONE','event_ref':'bank-leg'}, {'source':'CMB_CHAOCHAOBAO','event_ref':'external'}]}}
    observed = {'event_ref':'unknown','transfer_scope':'UNKNOWN','cny_amount':'12','applied_to_closing':True}
    d['observed_activity'] = {'HSBC_ONE':{'entries':[{'event_ref':'bank-leg','transfer_scope':'UNKNOWN','cny_amount':'12'}]},
        'CMB_CHAOCHAOBAO':{'entries':[observed, observed, {'event_ref':'external','transfer_scope':'UNKNOWN','cny_amount':'3'}]}}
    html = render('investment', DAY, doc).decode()
    assert html.count('条件匹配内部调拨') == 1
    assert html.count('资金归属待核') == 1 and html.count('已反映于账户期末观察') == 1
    assert html.count('条件估算视作外部入金') == 1
    assert '汇丰银行动账' not in html


@pytest.mark.parametrize(
    "account_proxy,portfolio_proxy,formal,expected",
    [(True, False, False, True), (False, True, False, True), (True, True, False, True),
     (False, False, False, False), (True, True, True, False), (None, None, False, False)],
)
def test_ibkr_discloses_only_the_valuation_proxy_used(account_proxy, portfolio_proxy, formal, expected):
    doc = investment_document("3" if formal else None)
    report = doc["metrics"]["report"]
    decision = report["decision_reference"]
    proxy = "NEW_YORK_DAILY_NAV_PROXY"
    performance = {key: {"status": "ESTIMATED", "value": value} for key, value in (
        ("opening_value", "100"), ("closing_value", "103"), ("net_external_flow", "0"),
        ("net_investment_gain", "3"), ("modified_dietz", "0.03"),
    )}
    if formal:
        report["portfolio"] = performance
        report["sources"] = [{"source": "IBKR", "performance": performance}]
    decision["decision_portfolio"] = {"conditional_six_source": {
        "performance": performance,
        "account_inputs": [] if portfolio_proxy is None else [
            {"source": "IBKR", "assumptions": [proxy] if portfolio_proxy else []}
        ],
    }}
    decision["accounts"].append({
        "source": "IBKR", "aligned_attribution": {"quality": "UNKNOWN"},
        "conditional_estimate": None if account_proxy is None else {
            "performance": performance, "assumptions": [proxy] if account_proxy else [],
        },
    })
    html = render("investment", DAY, doc).decode()
    notice = "IBKR 采用纽约日结参考估值（非北京时间 00:00 的正式估值）。"
    assert html.count(notice) == int(expected)
    assert (notice in html.split("<section>")[-1]) is expected
    assert html.count("<section>") == 7


def test_cumulative_cash_approximation_is_not_a_rate_or_a_zero_combination():
    from backend.services.weekly_investment.account_summary import project
    d = {"accounts":[dict(source="CMB_CHAOCHAOBAO",bank_approximation=True)],
         "decision_portfolio":{"covered_gain_subtotal":{"included":[
         {"source":"CMB_CHAOCHAOBAO","qualification":"PO_APPROVED_ZERO_RETURN_APPROXIMATION"}]}}}
    row = project({"decision_reference":d},{})
    assert row.paired == row.amounts == 0 and row.subtotal is None


def test_original_scope_points_do_not_create_comparable_changes():
    from backend.services.daily_wealth.report_input import _observed_points
    from backend.services.weekly_investment.daily_html_v2 import trend

    def point(value, scope="a"):
        return dict(scope_version=1, scope_signature=scope, core_net_worth_cny_minor=value)

    day = date(2027, 1, 1)
    history = {f"2026-12-{i}": point(i * 100) for i in range(20, 32) if i != 21}
    before = deepcopy(history)
    points = _observed_points(day, history, point(0, "b"))
    assert history == before
    assert [p["value"] for p in points] == [2000, None, *range(2200, 3200, 100), 0]
    assert [p["date"] for p in points if p.get("break_before")] == [day.isoformat()]
    svg = trend(points)
    assert svg.count("<circle ") == 12 and svg.count('stroke="#2563eb"') == 9
    assert svg.count("stroke-dasharray") == 1
    history["2026-12-21"] = point(None)
    points = _observed_points(day, history, point(3000))
    assert points[1]["unverified"] and "待核" in trend(points)
    assert "stroke-dasharray" not in trend(points)


@pytest.mark.parametrize("scenario", ["ordinary", "annual", "partial"])
def test_wealth_fixed_body(scenario):
    import re
    from backend.services.daily_wealth.daily_sources import REFERENCE_LABELS
    from backend.services.weekly_investment.daily_html import WEALTH_SECTIONS

    day = date(2027, 1, 1) if scenario == "annual" else DAY
    doc = _source("wealth", day)["document"]
    doc["template_version"] = CURRENT_TEMPLATES["wealth"]
    metrics = doc["metrics"]
    props = metrics["html_presentation"]
    annual = scenario == "annual"
    metrics.update(endpoint_comparable=not annual, quality="COMPLETE" if scenario == "ordinary" else "PARTIAL")
    if annual:
        props.update(annual_revision=2, investment_anchor_revision=1,
                     reference_components=[dict(source=k, amount_cny_minor=100) for k in REFERENCE_LABELS],
                     reference_amount_cny_minor=600, liability_groups=[], denominator_issues=["TEST_GAP"],
                     boundary_items=[["合成", "测试", "2026-12-31", 100, None]] * 20,
                     bank_fx=[["USD", 1, None, None, None]])
    if scenario == "partial":
        props["issues"] = ["TEST_GAP"]
        metrics["closing"]["core_net_worth_cny_minor"] = None
    original = deepcopy(doc)
    html = render("wealth", day, doc).decode()
    assert original == doc
    main = re.sub(r"<details>.*?</details>", "", html, flags=re.S)
    assert len(WEALTH_SECTIONS) == main.count("<section>") == 8
    assert all(title in main for title in WEALTH_SECTIONS)
    first = main.split("</section>")[0]
    assert first.count('class="kpi"') == 4 and first.count('class="hero"') == 1
    assert "<table" not in first and main.count("<table") <= 7
    assert "TEST_GAP" not in main
    if annual:
        assert "六户条件估值" in main and "正式收益分母未知" in main
        assert html.count("冻结观察 ") >= 20 and "汇率日期" in html and "TEST_GAP" in html
    if scenario == "partial":
        assert "仍有数据质量限制" in main and "TEST_GAP" in html
