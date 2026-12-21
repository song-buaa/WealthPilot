"""Isolated R3/R4 consumption on real calendar boundaries, synthetic bodies only."""
from contextlib import closing
from datetime import date, timedelta, datetime

import pytest

from backend.services.weekly_investment.report_workflow import ReportWorkflow, ReportWorkflowError
from backend.services.weekly_investment.weekly_context import weekly_context
from tests.test_report_workflow import bind, synthetic_source

END = date(2026, 12, 20)


@pytest.fixture
def reports(tmp_path, monkeypatch):
    from backend.services.weekly_investment import report_workflow

    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 4, tzinfo=tz)

    monkeypatch.setattr(report_workflow, "datetime", FixtureClock)
    root = tmp_path.resolve() / "reports"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root, 1, 8 * 1024**2)) as workflow:
        workflow.source_reader = synthetic_source
        yield workflow


def preview(w, kind, end, evidence, parent=None):
    doc = dict(markdown="# 合成报告", metrics={"quality": "PARTIAL"}, charts=[],
               evidence=evidence, template_version="2.0")
    item = w.preview(kind, end, bind(w, kind, end, doc), expected_parent=parent)
    return kind, end, item["revision"], item["fingerprint"]


def archive(w, args):
    w.confirm(*args, confirmed=True, confirmation="Confirm isolated fixture")
    return w.publish_confirmed(*args)


def test_review_then_manual_plan(reports):
    w = reports
    initial = weekly_context(w, "review", END)
    assert initial["sop_version"] == initial["template_version"] == "2.0"
    assert "historical_reference" in initial["sop_markdown"]
    assert "投资绩效" in initial["template_markdown"]
    assert initial["missing_dependencies"] == ["investment"]
    draft = preview(w, "review", END, [])
    income = archive(w, preview(w, "investment", END, []))
    with pytest.raises(ReportWorkflowError, match="FORMAL_DEPENDENCY_REQUIRED"):
        archive(w, draft)
    deps = weekly_context(w, "review", END)["required_evidence"]
    assert deps[0]["fingerprint"] == income["fingerprint"]
    assert weekly_context(w, "plan", END)["missing_dependencies"] == ["review"]
    with pytest.raises(ReportWorkflowError, match="FORMAL_DEPENDENCY_REQUIRED"):
        preview(w, "plan", END, deps)
    review = archive(w, preview(w, "review", END, deps, draft[-1]))
    plan = weekly_context(w, "plan", END)
    assert "人工启动依据" in plan["template_markdown"]
    assert [s["period"]["week"] for s in plan["weeks"]] == [48, 49, 50, 51]
    assert plan["weeks"][-1]["review"]["fingerprint"] == review["fingerprint"]
    assert w.latest("plan", END) is None
    saved = archive(w, preview(w, "plan", END, plan["required_evidence"]))
    assert saved["period"]["week"] == 52
    following = weekly_context(w, "review", END + timedelta(weeks=1))
    assert following["weeks"][0]["plan"]["fingerprint"] == saved["fingerprint"]
    assert following["missing_dependencies"] == ["investment"]


def test_revision_and_new_year(reports):
    w = reports
    end = date(2027, 1, 3)
    first = archive(w, preview(w, "investment", end, []))
    old = archive(w, preview(w, "review", end, weekly_context(w, "review", end)["required_evidence"]))
    plan = preview(w, "plan", end, weekly_context(w, "plan", end)["required_evidence"])
    revision = preview(w, "investment", end, [], first["fingerprint"])
    assert weekly_context(w, "plan", end)["stale_dependencies"] == []
    archive(w, revision)
    with pytest.raises(ReportWorkflowError, match="FORMAL_DEPENDENCY_REQUIRED"):
        archive(w, plan)
    current = weekly_context(w, "plan", end)
    assert current["period"]["year"] == 2027 and current["period"]["week"] == 1
    assert [s["period"]["week"] for s in current["weeks"]] == [50, 51, 52, 53]
    assert current["stale_dependencies"] == ["review"]
    assert [r["kind"] for r in current["required_evidence"]] == ["investment"]
    archive(w, preview(w, "review", end, current["required_evidence"], old["fingerprint"]))
    updated = weekly_context(w, "plan", end)
    assert not updated["stale_dependencies"]
    assert [r["revision"] for r in updated["required_evidence"]] == [2, 2]
    archive(w, preview(w, "plan", end, updated["required_evidence"], plan[-1]))
