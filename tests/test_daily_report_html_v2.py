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
