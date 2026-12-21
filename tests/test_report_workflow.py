from contextlib import closing
from datetime import date
import pytest

from backend.services.weekly_investment.report_workflow import (
    ReportWorkflow, ReportWorkflowError, period,
)

SUNDAY = date(2026, 12, 20)


def document(evidence=None, text="report"):
    return dict(markdown=text, metrics={"units": 42}, charts=[],
                evidence=evidence or [], template_version="2")


@pytest.fixture
def workflow(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root, 1, 8 * 1024**2)) as service:
        yield service


def finish(service, kind, day, value):
    item = service.preview(kind, day, value)
    args = kind, day, item["revision"], item["fingerprint"]
    service.confirm(*args, confirmed=True, confirmation="Approved exact report")
    return service.publish_confirmed(*args)


def test_periods():
    assert period("investment", SUNDAY) == dict(start="2026-12-13",
        end_exclusive="2026-12-20", timezone="Asia/Shanghai", frequency="weekly",
        year=2026, week=51)
    assert period("wealth", date(2027, 1, 1))["start"] == "2026-12-31"
    assert period("plan", SUNDAY)["start"] == "2026-12-20"
    with pytest.raises(ReportWorkflowError, match="WEEKLY_BOUNDARY_REQUIRED"):
        period("review", date(2026, 12, 21))


def test_confirmation_and_retry(workflow, monkeypatch):
    draft = workflow.preview("wealth", SUNDAY, document())
    args = "wealth", SUNDAY, 1, draft["fingerprint"]
    assert draft["status"] == "REVIEWING"
    assert workflow.latest("wealth", SUNDAY, formal_only=True) is None
    with pytest.raises(ReportWorkflowError, match="CONFIRMATION_REQUIRED"):
        workflow.publish_confirmed(*args)
    with pytest.raises(ReportWorkflowError, match="EXPLICIT_CONFIRMATION_REQUIRED"):
        workflow.confirm(*args, confirmed=False, confirmation="no")
    assert workflow.confirm(*args, confirmed=True, confirmation="yes")["status"] == "CONFIRMED"
    with monkeypatch.context() as m:
        def fail(*args):
            raise OSError("disk")
        m.setattr(workflow, "_write", fail)
        with pytest.raises(OSError):
            workflow.publish_confirmed(*args)
    assert workflow.read("wealth", SUNDAY, 1)["status"] == "CONFIRMED"
    archived = workflow.publish_confirmed(*args)
    assert archived["status"] == "ARCHIVED"
    assert archived["document"] == draft["document"]
    assert workflow.publish_confirmed(*args) == archived
    with pytest.raises(ReportWorkflowError, match="CONFIRMATION_MISMATCH"):
        workflow.confirm(*args, confirmed=True, confirmation="different")


def test_version_and_dependencies(workflow):
    draft = workflow.preview("review", SUNDAY, document())
    with pytest.raises(ReportWorkflowError, match="FORMAL_DEPENDENCY_REQUIRED"):
        workflow.confirm("review", SUNDAY, 1, draft["fingerprint"], confirmed=True, confirmation="yes")
    with pytest.raises(ReportWorkflowError, match="FORMAL_DEPENDENCY_REQUIRED"):
        workflow.preview("plan", SUNDAY, document())
    investment = finish(workflow, "investment", SUNDAY, document())
    ref = dict(kind="investment", cutoff=SUNDAY.isoformat(), fingerprint=investment["fingerprint"])
    updated = workflow.preview("review", SUNDAY, document([ref], "revised"), expected_parent=draft["fingerprint"])
    with pytest.raises(ReportWorkflowError, match="VERSION_CONFLICT"):
        workflow.confirm("review", SUNDAY, 1, draft["fingerprint"], confirmed=True, confirmation="yes")
    workflow.confirm("review", SUNDAY, 2, updated["fingerprint"], confirmed=True, confirmation="yes")
    review = workflow.publish_confirmed("review", SUNDAY, 2, updated["fingerprint"])
    second = dict(kind="review", cutoff=SUNDAY.isoformat(), fingerprint=review["fingerprint"])
    assert workflow.preview("plan", SUNDAY, document([ref, second]))["status"] == "REVIEWING"
    assert workflow.read("review", SUNDAY, 1)["status"] == "REVIEWING"


def test_plan_rejects_review_of_superseded_investment(workflow):
    investment = finish(workflow, "investment", SUNDAY, document())
    old = dict(kind="investment", cutoff=SUNDAY.isoformat(), fingerprint=investment["fingerprint"])
    review = finish(workflow, "review", SUNDAY, document([old]))
    revision = workflow.preview("investment", SUNDAY, document(text="new"),
                                expected_parent=investment["fingerprint"])
    args = "investment", SUNDAY, revision["revision"], revision["fingerprint"]
    workflow.confirm(*args, confirmed=True, confirmation="new approved")
    workflow.publish_confirmed(*args)
    refs = [dict(kind="investment", cutoff=SUNDAY.isoformat(), fingerprint=revision["fingerprint"]),
            dict(kind="review", cutoff=SUNDAY.isoformat(), fingerprint=review["fingerprint"])]
    with pytest.raises(ReportWorkflowError, match="FORMAL_DEPENDENCY_REQUIRED"):
        workflow.preview("plan", SUNDAY, document(refs))


def test_preview_retry_does_not_create_another_version(workflow):
    first = workflow.preview("wealth", SUNDAY, document())
    assert workflow.preview("wealth", SUNDAY, document()) == first
    revised = workflow.preview("wealth", SUNDAY, document(text="revised"),
                              expected_parent=first["fingerprint"])
    assert workflow.preview("wealth", SUNDAY, document(text="revised"),
                            expected_parent=first["fingerprint"]) == revised
