from contextlib import closing
from datetime import date

import pytest

from backend.services.daily_wealth import report_input, service
from tests.test_daily_wealth_archive import archive, source


def capture(folder, day, *, publish=True, scope_changed=False):
    facts = source(day)
    if scope_changed:
        facts["views"]["get_manual_wealth_items"]["items"][0]["id"] = 99
    with closing(service.open_archive(folder, 7)) as store:
        store.capture(day, facts)
        if publish:
            store.publish(day)


def test_daily_captured_only_is_readable_without_publication(archive):
    folder, root = archive
    capture(folder, "2026-12-20")
    capture(folder, "2026-12-21", publish=False)
    before = {p: p.read_bytes() for p in root.rglob("*.json")}
    result = report_input.read_report_input(folder, 7, date(2026, 12, 21))
    assert result["status"] == "READY"
    assert result["period"]["frequency"] == "daily"
    document = result["document"]
    assert document["metrics"]["changes"]["core_net_worth_cny_minor"] == 0
    assert document["metrics"]["investment_return_cny_minor"] is None
    assert document["evidence"][-1]["source_status"] == "CAPTURED"
    assert document["charts"][0]["points"][0]["value"] == -9999
    assert "-¥99.99" in document["markdown"]
    assert "not-for-public-read" not in str(document)
    assert before == {p: p.read_bytes() for p in root.rglob("*.json")}
    assert service.query(folder, 7, date="2026-12-21")["status"] == "CAPTURED"


def test_sunday_seven_closing_points_and_missing_opening(archive):
    folder, _ = archive
    for day in ("2026-12-22", "2026-12-27"):
        capture(folder, day)
    result = report_input.read_report_input(folder, 7, date(2026, 12, 27))
    assert result["period"]["start"] == "2026-12-20"
    assert result["period"]["frequency"] == "weekly"
    doc = result["document"]
    assert doc["metrics"]["quality"] == "PARTIAL"
    assert doc["metrics"]["changes"]["core_net_worth_cny_minor"] is None
    points = doc["charts"][0]["points"]
    assert len(points) == 7 and points[0]["date"] == "2026-12-21"
    assert points[0]["value"] is None and points[-1]["value"] == -9999
    assert doc["charts"][0]["connect_gaps"] is False
    assert "2026-12-21" in doc["metrics"]["missing_dates"]


def test_missing_cutoff_and_scope_change_do_not_reuse_prior(archive):
    folder, _ = archive
    capture(folder, "2026-12-20")
    assert report_input.read_report_input(folder, 7, date(2026, 12, 21))["document"] is None
    capture(folder, "2026-12-21", scope_changed=True)
    doc = report_input.read_report_input(folder, 7, date(2026, 12, 21))["document"]
    assert doc["metrics"]["endpoint_comparable"] is False
    assert doc["metrics"]["changes"]["core_net_worth_cny_minor"] is None


def test_corrupt_source_fails_closed(archive):
    folder, root = archive
    capture(folder, "2026-12-21")
    (root / "2026-12-21/v000001/report.md").write_text("tampered")
    with pytest.raises(service.ReportError, match="CORRUPT"):
        report_input.read_report_input(folder, 7, date(2026, 12, 21))



def test_actual_frozen_input_gate_partial_and_missing(archive, tmp_path):
    from backend.services.weekly_investment.report_workflow import ReportWorkflow, ReportWorkflowError

    folder, _ = archive
    capture(folder, "2026-12-20", publish=False)
    root = tmp_path / "report-workflow"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root, 7)) as workflow:
        workflow.source_reader = lambda kind, cutoff: report_input.read_report_input(folder, 7, cutoff)
        end = date(2026, 12, 20)
        qualified = workflow.qualify_source("wealth", end)
        assert qualified["binding"]["quality"] == "PARTIAL"
        doc = report_input.read_report_input(folder, 7, end)["document"]
        doc["evidence"] = qualified["required_evidence"]
        doc["metrics"] = qualified["required_metrics"]
        draft = workflow.preview("wealth", end, doc)
        args = "wealth", end, draft["revision"], draft["fingerprint"]
        assert workflow.confirm(*args, confirmed=True, confirmation="Isolated fixture")["status"] == "CONFIRMED"
        assert workflow.publish_confirmed(*args)["status"] == "ARCHIVED"
        with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_MISSING"):
            workflow.preview("wealth", date(2026, 12, 21), doc)
        assert workflow.latest("wealth", date(2026, 12, 21)) is None
        assert service.query(folder, 7, date="2026-12-20")["status"] == "CAPTURED"
