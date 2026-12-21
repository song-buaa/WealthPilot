from contextlib import closing
from datetime import date, datetime
import pytest

from backend.services.weekly_investment.report_workflow import (
    ReportWorkflow, ReportWorkflowError, period, digest,
)

SUNDAY = date(2026, 12, 20)


def document(evidence=None, text="report"):
    return dict(markdown=text, metrics={"units": 42}, charts=[],
                evidence=evidence or [], template_version="2")


def synthetic_source(kind, cutoff):
    selected = period(kind, cutoff)
    boundary = dict(business_date=cutoff.isoformat(), status="PARTIAL", evidence_sha256="a" * 64)
    if kind == "wealth":
        return dict(status="READY", period=selected, document=dict(metrics={"quality": "PARTIAL"},
            evidence=[dict(kind="wealth_observation", business_date=cutoff.isoformat(),
                           source_status="CAPTURED", snapshot_sha256="a" * 64)]))
    interval = dict(start=selected["start"], end=selected["end_exclusive"])
    source = dict(period=selected, metrics={"report": dict(requested_period=interval,
        effective_period=interval, period_in_progress=False, closing_boundary=boundary,
        opening_boundary=None, portfolio={"net_investment_gain": {"status": "UNKNOWN", "value": None}})}, evidence=[dict(kind="investment_performance", digest="b" * 64)])
    return {**source, "input_digest": digest(source)}


def bind(service, kind, day, value):
    if kind in {"wealth", "investment"}:
        qualified = service.qualify_source(kind, day)
        return {**value, "evidence": qualified["required_evidence"],
                "metrics": qualified["required_metrics"]}
    return value


@pytest.fixture
def workflow(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root, 1, 8 * 1024**2)) as service:
        service.source_reader = synthetic_source
        yield service


def finish(service, kind, day, value):
    item = service.preview(kind, day, bind(service, kind, day, value))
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
    draft = workflow.preview("wealth", SUNDAY, bind(workflow, "wealth", SUNDAY, document()))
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
    revision = workflow.preview("investment", SUNDAY, bind(workflow, "investment", SUNDAY, document(text="new")),
                                expected_parent=investment["fingerprint"])
    args = "investment", SUNDAY, revision["revision"], revision["fingerprint"]
    workflow.confirm(*args, confirmed=True, confirmation="new approved")
    workflow.publish_confirmed(*args)
    refs = [dict(kind="investment", cutoff=SUNDAY.isoformat(), fingerprint=revision["fingerprint"]),
            dict(kind="review", cutoff=SUNDAY.isoformat(), fingerprint=review["fingerprint"])]
    with pytest.raises(ReportWorkflowError, match="FORMAL_DEPENDENCY_REQUIRED"):
        workflow.preview("plan", SUNDAY, document(refs))


def test_preview_retry_does_not_create_another_version(workflow):
    first = workflow.preview("wealth", SUNDAY, bind(workflow, "wealth", SUNDAY, document()))
    assert workflow.preview("wealth", SUNDAY, bind(workflow, "wealth", SUNDAY, document())) == first
    revised = workflow.preview("wealth", SUNDAY, bind(workflow, "wealth", SUNDAY, document(text="revised")),
                              expected_parent=first["fingerprint"])
    assert workflow.preview("wealth", SUNDAY, bind(workflow, "wealth", SUNDAY, document(text="revised")),
                            expected_parent=first["fingerprint"]) == revised


@pytest.mark.parametrize("kind", ["investment", "wealth"])
def test_source_gate_rejects_missing_forgery_stale_and_future(workflow, kind, monkeypatch):
    from copy import deepcopy
    from datetime import timedelta

    correct = bind(workflow, kind, SUNDAY, document())
    with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_BINDING_MISMATCH"):
        workflow.preview(kind, SUNDAY, document())
    for attr, value in (("portfolio_id", 8), ("cutoff", "2026-12-19"),
                        ("report_kind", "plan"), ("source_digest", "f"*64)):
        wrong = deepcopy(correct)
        wrong["evidence"][-1][attr] = value
        with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_BINDING_MISMATCH"):
            workflow.preview(kind, SUNDAY, wrong)
    wrong = deepcopy(correct)
    wrong["evidence"][0]["kind"] = "forged"
    with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_BINDING_MISMATCH"):
        workflow.preview(kind, SUNDAY, wrong)
    wrong = deepcopy(correct)
    wrong["metrics"]["source_quality"] = "COMPLETE"
    with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_METRICS_MISMATCH"):
        workflow.preview(kind, SUNDAY, wrong)
    wrong = deepcopy(correct)
    if kind == "investment":
        wrong["metrics"]["report"]["portfolio"]["net_investment_gain"] = {"status": "KNOWN", "value": 999}
    else:
        wrong["metrics"]["invented_net_worth"] = 999
    with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_METRICS_MISMATCH"):
        workflow.preview(kind, SUNDAY, wrong)
    future = date.today() + timedelta(days=3)
    with pytest.raises(ReportWorkflowError, match="REPORT_PERIOD_NOT_CLOSED"):
        workflow.preview(kind, future, correct)
    draft = workflow.preview(kind, SUNDAY, correct)
    before = deepcopy(synthetic_source(kind, SUNDAY))
    if kind == "wealth":
        before["document"]["evidence"][0]["snapshot_sha256"] = "c"*64
    else:
        before["metrics"]["report"]["closing_boundary"]["evidence_sha256"] = "c"*64
        before["input_digest"] = digest({key: val for key, val in before.items() if key != "input_digest"})
    monkeypatch.setattr(workflow, "source_reader", lambda *_: before)
    with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_BINDING_MISMATCH"):
        workflow.confirm(kind, SUNDAY, 1, draft["fingerprint"], confirmed=True, confirmation="yes")
    assert workflow.read(kind, SUNDAY, 1)["status"] == "REVIEWING"
    next_doc = bind(workflow, kind, SUNDAY, document(text="edited explanation"))
    newer = workflow.preview(kind, SUNDAY, next_doc, expected_parent=draft["fingerprint"])
    args = kind, SUNDAY, newer["revision"], newer["fingerprint"]
    workflow.confirm(*args, confirmed=True, confirmation="exact new version")
    monkeypatch.setattr(workflow, "source_reader", lambda *_: None)
    assert workflow.publish_confirmed(*args)["status"] == "ARCHIVED"
    assert workflow.confirm(*args, confirmed=True, confirmation="exact new version")["status"] == "ARCHIVED"
    assert workflow.publish_confirmed(*args)["revision"] == 2


@pytest.mark.parametrize("kind", ["wealth", "investment"])
def test_missing_closing_source(workflow, kind):
    missing = synthetic_source(kind, SUNDAY)
    if kind == "wealth":
        missing.update(status="MISSING", document=None)
    else:
        missing["metrics"]["report"]["closing_boundary"] = None
        missing["input_digest"] = digest({key: val for key, val in missing.items() if key != "input_digest"})
    workflow.source_reader = lambda *_: missing
    with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_MISSING"):
        workflow.preview(kind, SUNDAY, document())
    assert workflow.latest(kind, SUNDAY) is None
