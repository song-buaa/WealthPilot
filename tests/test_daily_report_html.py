from contextlib import closing
from datetime import date
from base64 import b64decode
from copy import deepcopy
from hashlib import sha256

import pytest

from backend.services.weekly_investment.daily_html import TEMPLATES, render
from backend.services.weekly_investment.report_workflow import ReportWorkflow, ReportWorkflowError, digest
from tests.test_report_workflow import synthetic_source

DAY = date(2026, 12, 21)


def _source(kind, day):
    source = synthetic_source(kind, day)
    if kind == "wealth":
        source["document"]["metrics"].update(closing={"core_net_worth_cny_minor": 123456},
            changes={"core_net_worth_cny_minor": None}, html_presentation={
                "markdown": "# 冻结\n## 一\n<unsafe>\n## 二\n| 名称 | 金额 |\n|---|---|\n| 资产 | 12.34 |",
                "charts": [{"kind": "line", "title": "净资产趋势", "unit": "CNY_MINOR",
                    "points": [{"date": "1", "value": 1200}, {"date": "2", "value": None},
                               {"date": "3", "value": 1300}]}]})
    else:
        report = source["metrics"]["report"]
        report["portfolio"]["net_investment_gain"] = {"status": "KNOWN", "value": "-12.34"}
        report["portfolio"]["modified_dietz"] = {"status": "KNOWN", "value": "-0.01"}
        report["decision_reference"] = {"gross_price_contributions": [
            {"source": "TIGER", "instrument_name": f"测试标的{i}", "gross_price_contribution": str(value)}
            for i, value in enumerate([1, 2, 3, 4, -1, -2, -3, -4])]}
        report["trade_activity"] = {"status": "PARTIAL", "executions": [
            {"source": "TIGER", "direction": "SELL", "instrument_name": "实例",
             "quantity": "2", "price": "8.01", "source_reported_quote_amount": "16.02",
             "quote_currency": "USD", "amount_basis": "BROKER_REPORTED_QUOTE",
             "realized_pnl": {"amount": "1.02", "currency": "USD", "status": "KNOWN"}}]}
        source["input_digest"] = digest({key: val for key, val in source.items() if key != "input_digest"})
    return source


@pytest.fixture
def workflow(tmp_path):
    folder = tmp_path / "reports"
    folder.mkdir(mode=0o700)
    with closing(ReportWorkflow(folder, 1, 8 * 1024**2)) as service:
        service.source_reader = synthetic_source
        service.source_reader_html = _source
        yield service


def document(service, kind):
    q = service.qualify_source(kind, DAY, html=True)
    return {"markdown": "# Narrative\n## 说明\n<script>alert(1)</script>", "charts": [],
            "metrics": q["required_metrics"], "evidence": q["required_evidence"],
            "template_version": TEMPLATES[kind]}


@pytest.mark.parametrize("kind", ["wealth", "investment"])
def test_html_bytes_confirmation_and_isolation(workflow, kind):
    doc = document(workflow, kind)
    before = deepcopy(doc)
    result = workflow.preview(kind, DAY, doc)
    assert doc == before
    artifact = result["document"]["html_artifact"]
    raw = b64decode(artifact["base64"])
    assert sha256(raw).hexdigest() == artifact["sha256"]
    assert raw == render(kind, DAY, doc) == render(kind, DAY, doc)
    assert b"<script>" not in raw and b"script-src" not in raw
    assert raw.count(b"<section>") == (8 if kind == "wealth" else 7)
    if kind == "wealth":
        assert b"&lt;unsafe&gt;" in raw and b"<line" not in raw
    else:
        assert b"USD" in raw and b"16.02" in raw and b"-1.00%" in raw
        assert raw.count(b"<summary") == 1
    assert workflow.preview(kind, DAY, doc) == result
    args = kind, DAY, result["revision"], result["fingerprint"]
    with pytest.raises(ReportWorkflowError, match="CONFIRMATION_REQUIRED"):
        workflow.publish_confirmed(*args)
    workflow.confirm(*args, confirmed=True, confirmation="approved exact report")
    archived = workflow.publish_confirmed(*args)
    assert archived["document"]["html_artifact"] == artifact
    assert workflow.publish_confirmed(*args) == archived
    with closing(ReportWorkflow(workflow.root, 2)) as other:
        with pytest.raises(ReportWorkflowError, match="CORRUPT_REPORT"):
            other.read(kind, DAY, result["revision"])


def test_changed_source_and_corrupt_html(workflow):
    doc = document(workflow, "wealth")
    rev = workflow.preview("wealth", DAY, doc)
    before = workflow.source_reader_html
    def modified(kind, day):
        source = before(kind, day)
        source["document"]["metrics"]["closing"]["core_net_worth_cny_minor"] = 999
        return source
    workflow.source_reader_html = modified
    with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_BINDING_MISMATCH"):
        workflow.confirm("wealth", DAY, 1, rev["fingerprint"], confirmed=True, confirmation="yes")
    workflow.source_reader_html = before
    with workflow._files("wealth", DAY, 1) as files:
        raw = workflow._read(files, "draft.json")
        raw["document"]["html_artifact"]["base64"] = "dGFtcGVyZWQ="
        raw["fingerprint"] = digest({k: v for k, v in raw.items() if k != "fingerprint"})
        # Even a recomputed outer fingerprint cannot conceal an artifact hash mismatch.
        with pytest.raises(ValueError, match="CORRUPT_REPORT_HTML"):
            from backend.services.weekly_investment.daily_html import verify_artifact
            verify_artifact("wealth", DAY, raw["document"])


def test_legacy_and_weekly_are_unchanged(workflow):
    q = workflow.qualify_source("wealth", DAY)
    doc = dict(markdown="original", metrics=q["required_metrics"], charts=[], evidence=q["required_evidence"], template_version="2")
    item = workflow.preview("wealth", DAY, doc)
    assert item["document"] == doc
    with pytest.raises(ReportWorkflowError, match="REPORT_HTML_TEMPLATE_INVALID"):
        workflow.preview("wealth", date(2026, 12, 20), document(workflow, "wealth"))


def test_daily_investment_late_window_rebind_requires_distinct_review(workflow):
    kind = "investment"
    old = workflow.preview(kind, DAY, document(workflow, kind))
    fresh = _source(kind, DAY)
    fresh["metrics"]["week_to_date"] = {"coverage": "PARTIAL"}
    fresh["evidence"].append(dict(kind="investment_performance", window="week_to_date", digest="f" * 64))
    fresh["input_digest"] = digest({key: val for key, val in fresh.items() if key != "input_digest"})
    workflow.source_reader_html = lambda *_: fresh
    q = workflow.qualify_source(kind, DAY, html=True)
    check = workflow.investment_draft_check(DAY, q)
    assert check == dict(revision=1, fingerprint=old["fingerprint"], status="NEW_PREVIEW_REQUIRED",
                         reason="REPORT_SOURCE_BINDING_MISMATCH", changed_metric_windows=["week_to_date"])
    with pytest.raises(ReportWorkflowError, match=check["reason"]):
        workflow.confirm(kind, DAY, 1, old["fingerprint"], confirmed=True, confirmation="Only version one")
    assert workflow.latest(kind, DAY) == old
    assert workflow.latest(kind, DAY, formal_only=True) is None
    revised = workflow.preview(kind, DAY, document(workflow, kind), expected_parent=old["fingerprint"])
    assert revised["parent"] == old["fingerprint"] and revised["status"] == "REVIEWING"
    assert workflow.read(kind, DAY, 1) == old
    assert workflow.investment_draft_check(DAY, q)["status"] == "SOURCE_MATCH"
    with pytest.raises(ReportWorkflowError, match="CONFIRMATION_REQUIRED"):
        workflow.publish_confirmed(kind, DAY, revised["revision"], revised["fingerprint"])
    # Even a positive preflight is not an authorization or a reusable proof.
    fresh["evidence"][-1]["digest"] = "a" * 64
    fresh["input_digest"] = digest({key: val for key, val in fresh.items() if key != "input_digest"})
    again = workflow.investment_draft_check(DAY, workflow.qualify_source(kind, DAY, html=True))
    assert again["reason"] == "REPORT_SOURCE_BINDING_MISMATCH" and not again["changed_metric_windows"]
    with pytest.raises(ReportWorkflowError, match=again["reason"]):
        workflow.confirm(kind, DAY, 2, revised["fingerprint"], confirmed=True, confirmation="Changed again")
    assert workflow.latest(kind, DAY, formal_only=True) is None
