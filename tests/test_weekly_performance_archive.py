from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta
from hashlib import sha256
import json

import pytest

from backend.services.weekly_investment import performance_archive
from backend.services.weekly_investment.archive import Archive, Slot, WeeklyError
from backend.services.weekly_investment.maintenance import copy_archive
from backend.services.weekly_investment.performance_archive import publish_report, read_plan
from backend.services.weekly_investment.service import WeeklyInvestment
from backend.services.weekly_investment.report_workflow import ReportWorkflow
from backend.services.weekly_investment.weekly_context import weekly_context

START = date(2026, 12, 20)
NOW = datetime.fromisoformat("2026-12-27T00:45:00+08:00")
BODY = "# Synthetic weekly performance\n" + "合成正文\n" * 1200
META = dict(input_digest="a" * 64, quality="PARTIAL", sop_version="1.0",
            cutoff="2026-12-27T00:00:00+08:00", observed_at="2026-12-27T00:15:00+08:00",
            generated_at="2026-12-27T00:30:00+08:00")


@pytest.fixture
def private(tmp_path, monkeypatch):
    config = tmp_path.resolve() / "config"
    root = tmp_path.resolve() / "weekly"
    config.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    file = config / "weekly-investment.json"
    file.write_text(json.dumps(dict(root=str(root), portfolio_id=7, enable_writes=False)))
    file.chmod(0o600)
    monkeypatch.setattr(performance_archive, "_now", lambda: NOW)
    return config, root


def save_human(service, slot, body):
    preview = service.preview(slot, body)
    return service.commit(preview["preview_token"], preview["preview_fingerprint"],
                          confirmed=True, confirmation="synthetic approved")


def test_exact_plan_and_same_period_three_records(private):
    config, root = private
    assert read_plan(config, 7, START)["status"] == "MISSING"
    assert read_plan(config, 8, START)["status"] == "UNAVAILABLE"
    with closing(Archive(root, 7)) as archive:
        service = WeeklyInvestment(archive)
        save_human(service, Slot(2026, 51, "plan"), "# Old ISO record")
        assert read_plan(config, 7, START - timedelta(days=7))["status"] == "MISSING"
        actual = "# Synthetic\n| 统计周期（北京时间） | 2026-12-20 至 2026-12-26 |\n"
        plan = save_human(service, Slot(2026, 52, "plan"), actual)
        save_human(service, Slot(2026, 52, "review"), actual)
        read = read_plan(config, 7, START)
        assert (read["status"], read["markdown"], read["sha256"]) == ("OK", actual, plan["sha256"])
        with pytest.raises(WeeklyError, match="INVALID_RECORD_TYPE"):
            service.preview(Slot(2026, 52, "performance"), BODY)
        with pytest.raises(WeeklyError, match="INVALID_RECORD_TYPE"):
            service.commit("2026-W52-performance-v000001." + "x" * 43, "a" * 64,
                           confirmed=True, confirmation="synthetic")
        published = publish_report(config, 7, START, BODY, META)
        period = service.get(view="period", year=2026, week=52)
        assert [period[k]["period_match"] for k in ("plan", "review", "performance")] == ["MATCH"] * 3
        assert "confirmation_source" not in period["performance"]["metadata"]
        assert period["performance"]["metadata"]["quality"] == "PARTIAL"
        assert not period["execution_authorized"]
        # Even exact legacy matches cannot authorize a V2 plan or review.
        with closing(ReportWorkflow(root, 7)) as workflow:
            cutoff = START + timedelta(weeks=1)
            assert weekly_context(workflow, "plan", cutoff)["missing_dependencies"] == ["investment", "review"]
            assert weekly_context(workflow, "review", cutoff)["missing_dependencies"] == ["investment"]
        current = period["performance"]
        chunks = []
        while True:
            chunks.append(current["markdown"])
            if current["continuation"] is None:
                break
            assert current["continuation"]["record_type"] == "performance"
            current = service.get(**current["continuation"])
        assert sha256("".join(chunks).encode()).hexdigest() == published["sha256"]
        recent = service.get(view="recent_reviews", year=2026, week=53)
        assert [row["week"] for row in recent["performances"]] == [49, 50, 51, 52]
        assert [row["status"] for row in recent["performances"]] == ["MISSING"] * 3 + ["PARTIAL_BODY"]
        assert recent["reviews"][-1]["metadata"]["record_type"] == "review"


def test_performance_retries_concurrency_late_evidence_and_backup(private, tmp_path):
    config, root = private
    with ThreadPoolExecutor(max_workers=3) as callers:
        results = list(callers.map(lambda _: publish_report(config, 7, START, BODY, META), range(3)))
    assert [row["status"] for row in results].count("SAVED_AND_READ_BACK") == 1
    assert {row["version"] for row in results} == {1}
    revised = dict(META, input_digest="b" * 64, observed_at="2026-12-27T00:40:00+08:00",
                   generated_at="2026-12-27T00:42:00+08:00")
    second = publish_report(config, 7, START, BODY + "补证\n", revised)
    assert second["version"] == 2
    assert second["metadata"]["parent_sha256"] == results[0]["sha256"]
    assert publish_report(config, 7, START, BODY, META)["version"] == 1
    with pytest.raises(WeeklyError, match="PERFORMANCE_EVIDENCE_OUT_OF_ORDER"):
        publish_report(config, 7, START, BODY, dict(META, input_digest="c" * 64))
    backup, restored = tmp_path.resolve() / "backup", tmp_path.resolve() / "restored"
    for directory in (backup, restored):
        directory.mkdir(mode=0o700)
    assert copy_archive(root, backup, 7)["records"] == 2
    assert copy_archive(backup, restored, 7, restore=True)["records"] == 2
    with closing(Archive(restored, 7)) as archive:
        assert archive.read(Slot(2026, 52, "performance"), 1)[1] == BODY.encode()
        assert archive.read(Slot(2026, 52, "performance"), 2)[0] == second["metadata"]


@pytest.mark.parametrize("overrides", [
    {"cutoff": "2026-12-26T00:00:00+08:00"},
    {"observed_at": "2026-12-27T00:31:00+08:00"},
    {"generated_at": "2026-12-27T00:30:00"},
    {"input_digest": "unsupported"},
])
def test_reject_invalid_report_metadata(private, overrides):
    config, root = private
    with pytest.raises(WeeklyError, match="INVALID_PERFORMANCE_REPORT"):
        publish_report(config, 7, START, BODY, dict(META, **overrides))
    assert not list(root.iterdir())


def test_reject_delayed_first_import_but_allow_late_revision(private, monkeypatch):
    config, _ = private
    first = START - timedelta(days=7)
    old = dict(META, cutoff="2026-12-20T00:00:00+08:00",
               observed_at="2026-12-20T00:15:00+08:00", generated_at="2026-12-20T00:30:00+08:00")
    with pytest.raises(WeeklyError, match="PERFORMANCE_HISTORICAL_IMPORT_NOT_ALLOWED"):
        publish_report(config, 7, first, BODY, old)
    monkeypatch.setattr(performance_archive, "_now", lambda: NOW - timedelta(days=7))
    assert publish_report(config, 7, first, BODY, old)["version"] == 1
    monkeypatch.setattr(performance_archive, "_now", lambda: NOW)
    assert publish_report(config, 7, first, BODY + "晚到补证", dict(
        old, input_digest="d" * 64, observed_at=META["observed_at"], generated_at=META["generated_at"]))["version"] == 2


def test_four_previous_weeks_supply_eight_exact_body_reads(private, monkeypatch):
    config, root = private
    target = date(2027, 1, 10)
    with closing(Archive(root, 7)) as archive:
        service = WeeklyInvestment(archive)
        for weeks_ago in (4, 3, 2, 1):
            start = target - timedelta(weeks=weeks_ago)
            saturday = start + timedelta(days=6)
            iso = (start + timedelta(days=1)).isocalendar()
            body = f"# Synthetic\n| 统计周期（北京时间） | {start} 至 {saturday} |\n"
            save_human(service, Slot(iso.year, iso.week, "review"), body)
            cutoff = NOW.replace(hour=0, minute=0) + (start - START)
            generated = cutoff + timedelta(minutes=30)
            monkeypatch.setattr(performance_archive, "_now", lambda: generated)
            fields = dict(META, cutoff=cutoff.isoformat(), observed_at=cutoff.isoformat(),
                          generated_at=generated.isoformat())
            publish_report(config, 7, start, body, fields)

        recent = service.get(view="recent_reviews", year=2027, week=2)
        for group in ("reviews", "performances"):
            assert [row["expected_period"]["start_date"] for row in recent[group]] == [
                "2026-12-13", "2026-12-20", "2026-12-27", "2027-01-03"]
            assert all(row["status"] == "OK" and row["full_body"] and row["period_match"] == "MATCH"
                       and sha256(row["markdown"].encode()).hexdigest() == row["metadata"]["sha256"]
                       for row in recent[group])
