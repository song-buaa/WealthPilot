from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256

import pytest

from backend.services.weekly_investment.archive import Archive, Slot, WeeklyError
from backend.services.weekly_investment import maintenance
from backend.services.weekly_investment.service import WeeklyInvestment


@pytest.fixture
def store(tmp_path):
    root = tmp_path.resolve() / "archive"
    root.mkdir(mode=0o700)
    with closing(Archive(root, 7)) as archive:
        yield WeeklyInvestment(archive)


def finalise(store, preview, confirmation="Approve this exact fixture"):
    return store.commit(preview["preview_token"], preview["preview_fingerprint"],
                        confirmed=True, confirmation=confirmation)


def add(store, slot, body="# Test only\r\n内容\r\n", reason=None):
    return finalise(store, store.preview(slot, body, reason))


def test_confirmation_restart_immutability_and_readback(store):
    slot = Slot(2026, 50, "review")
    body = "# 测试\r\n\r\n私人档案测试，不是真实报告\r\n"
    before = store.preview(slot, body)
    assert before["markdown"] == body
    assert list(store.archive.root.iterdir()) == []
    assert store.get(view="record", year=2026, week=50, record_type="review")["status"] == "MISSING"
    with pytest.raises(WeeklyError, match="EXPLICIT_CONFIRMATION_REQUIRED"):
        store.commit(before["preview_token"], before["preview_fingerprint"])
    with pytest.raises(WeeklyError, match="PREVIEW_FINGERPRINT_MISMATCH"):
        store.commit(before["preview_token"], "a" * 64, confirmed=True, confirmation="yes")
    with pytest.raises(WeeklyError, match="PREVIEW_EXPIRED_OR_UNKNOWN"):
        finalise(WeeklyInvestment(store.archive), before)
    first = finalise(store, before)
    assert first["status"] == "SAVED_AND_READ_BACK"
    assert first["sha256"] == sha256(body.encode()).hexdigest()
    assert first == finalise(WeeklyInvestment(store.archive), before)
    with pytest.raises(WeeklyError, match="CONFIRMATION_MISMATCH"):
        finalise(store, before, "different declaration")
    with pytest.raises(WeeklyError, match="REVISION_REASON_REQUIRED"):
        store.preview(slot, "# Updated")
    second = add(store, slot, "# Updated", "Correct fixture")
    assert second["version"] == 2 and second["parent_sha256"] == first["sha256"]
    assert store.archive.read(slot, 1)[1] == body.encode()


def test_window_continuation_and_corruption(store):
    body = "# 版本一\n" + "☃" * 10000
    add(store, Slot(2026, 53, "review"), body)
    add(store, Slot(2026, 49, "review"))
    add(store, Slot(2026, 51, "review"))
    add(store, Slot(2026, 53, "plan"))
    window = store.get(view="recent_reviews", year=2027, week=1)
    assert [(r["week"], r["status"]) for r in window["reviews"]] == [
        (50, "MISSING"), (51, "OK"), (52, "MISSING"), (53, "PARTIAL_BODY")]
    assert window["full_reports_returned"] == 1 and window["reports_available"] == 2
    assert window["previous_plan"]["week"] == 53
    assert "投资绩效" in window["templates"]["review"]
    assert "ACTIVE Policy" in window["sop_markdown"]
    row = window["reviews"][-1]
    add(store, Slot(2026, 53, "review"), "# Newer", "revision")
    replay = row["markdown"]
    while row["continuation"]:
        row = store.get(**row["continuation"])
        replay += row["markdown"]
    assert replay == body and row["metadata"]["version"] == 1
    latest = store.archive.root / "2026/W53/review/v000002/report.md"
    latest.write_text("# Inconsistent")
    assert store.get(view="recent_reviews", year=2027, week=1)["reviews"][-1]["status"] == "CORRUPT"


def test_sunday_periods_keep_iso_slots_and_distinguish_legacy_reports(store):
    slot = Slot(2026, 50, "review")
    legacy = "# Historical review\n| 复盘周期 | 2026-12-07 至 2026-12-13 |\n"
    saved = add(store, slot, legacy)
    wrong_dates = "# Other period\n| 统计周期（北京时间） | 2026-12-07 至 2026-12-13 |\n"
    wrong_slot = Slot(2026, 51, "review")
    with pytest.raises(WeeklyError, match="WEEKLY_REPORT_PERIOD_MISMATCH"):
        store.preview(wrong_slot, wrong_dates)
    # A previous release may already have saved such a body. Seed a synthetic
    # immutable version at the archive boundary to test historical readability.
    metadata = add(store, Slot(2026, 49, "review"))
    persisted = store.archive.read(Slot(2026, 49, "review"), 1)[0]
    body = wrong_dates.encode()
    record = dict(persisted, week=wrong_slot.week, record_id=wrong_slot.record_id(1),
                  sha256=sha256(body).hexdigest(), bytes=len(body))
    with store.archive.files.locked():
        store.archive.publish(wrong_slot, metadata["version"], record, body)
    current = "# Current review\r\n| 统计周期（北京时间） | 2026-12-20 至 2026-12-26 |\r\n"
    add(store, Slot(2026, 52, "review"), current)

    result = store.get(view="recent_reviews", year=2027, week=1)
    assert result["sop_version"] == result["template_version"] == "1.1"
    assert result["target_period"] == {"start_date": "2027-01-03", "end_date_inclusive": "2027-01-09"}
    assert [(r["week"], r["expected_period"]["start_date"], r.get("period_match")) for r in result["reviews"]] == [
        (50, "2026-12-06", "UNVERIFIED"), (51, "2026-12-13", "MISMATCH"),
        (52, "2026-12-20", "MATCH"), (53, "2026-12-27", None),
    ]
    assert result["reviews"][-1]["status"] == "MISSING"
    assert result["reviews"][0]["markdown"] == legacy
    archived = store.get(view="record", year=2026, week=50, record_type="review", version=1)
    assert archived["metadata"]["sha256"] == saved["sha256"]
    assert archived["metadata"]["record_id"] == "2026-W50-review-v000001"
    assert archived["expected_period"] == {"start_date": "2026-12-06", "end_date_inclusive": "2026-12-12"}


def test_iso_scope_history_paging_and_pending_files(store):
    slot = Slot(2026, 51, "plan")
    add(store, slot, "# Original plan")
    add(store, slot, "# Corrected plan", "revision")
    newer = store.archive.root / "2026/W51/plan/.stage-incomplete"
    newer.mkdir(mode=0o700)
    assert store.archive.read(slot)[0]["version"] == 2
    first = store.get(view="list", year=2026, week=51, record_type="plan", limit=1)
    second = store.get(view="list", year=2026, week=51, record_type="plan", limit=1, after=first["next_after"])
    assert [first["records"][0]["metadata"]["version"], second["records"][0]["metadata"]["version"]] == [2, 1]
    assert second["next_after"] is None
    with pytest.raises(WeeklyError, match="INVALID_ISO_WEEK"):
        store.get(view="recent_reviews", year=2025, week=53)
    with pytest.raises(WeeklyError, match="INVALID_QUERY_FIELDS"):
        store.get(view="record", year=2026, week=51, record_type="plan", limit=1)
    with pytest.raises(WeeklyError, match="BOUND_CONTINUATION_REQUIRED"):
        store.get(view="record", year=2026, week=51, record_type="plan", offset=1)
    with pytest.raises(WeeklyError, match="CONTINUATION_MISMATCH"):
        store.get(view="record", year=2026, week=51, record_type="plan", version=1,
                  offset=1, expected_sha256="0" * 64)


def test_concurrent_writers_and_expiry(store):
    slot = Slot(2026, 51, "plan")
    competing = WeeklyInvestment(store.archive)
    proposals = [(service, service.preview(slot, body))
                 for service, body in ((store, "# First"), (competing, "# Second"))]

    def run(proposal):
        try:
            return finalise(*proposal)["status"]
        except WeeklyError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, proposals)) == ["SAVED_AND_READ_BACK", "VERSION_CONFLICT"]
    assert store.archive.versions(slot) == [1]
    clock = [0]
    timed = WeeklyInvestment(store.archive, clock=lambda: clock[0])
    expired = timed.preview(slot, "# Revision", "reason")
    clock[0] = 900
    with pytest.raises(WeeklyError, match="PREVIEW_EXPIRED_OR_UNKNOWN"):
        finalise(timed, expired)


def test_privacy_capacity_and_isolated_restore(store, tmp_path):
    src = store.archive.root
    root = tmp_path.resolve()
    slot = Slot(2026, 51, "plan")
    add(store, slot, "# Original")
    add(store, slot, "# Revision", "reason")
    backup, restored = root / "backup", root / "restored"
    backup.mkdir(mode=0o700)
    restored.mkdir(mode=0o700)
    manifest = maintenance.copy_archive(src, backup, 7)
    assert manifest == maintenance.copy_archive(backup, restored, 7, restore=True)
    with closing(Archive(restored, 7)) as archive:
        assert [archive.read(slot, n) for n in (1, 2)] == [store.archive.read(slot, n) for n in (1, 2)]
    with closing(Archive(restored, 8)) as archive:
        assert WeeklyInvestment(archive).get(view="record", year=2026, week=51, record_type="plan")["status"] == "CORRUPT"
    unsafe = src / "2026/W52"
    unsafe.symlink_to(src / "2026/W51")
    assert store.get(view="record", year=2026, week=52, record_type="plan")["status"] == "UNAVAILABLE"
    small = root / "small"
    small.mkdir(mode=0o700)
    with closing(Archive(small, 7, quota=100)) as archive:
        with pytest.raises(WeeklyError, match="ARCHIVE_CAPACITY"):
            add(WeeklyInvestment(archive), slot)
        assert archive.versions(slot) == []


def test_single_import_checks_exact_bytes_without_private_fixture(store, tmp_path, monkeypatch):
    path = tmp_path.resolve() / maintenance.W50_NAME
    body = ("# Synthetic fixture\r\n".encode() + b"x" * 20983)[:20983]
    path.write_bytes(body)
    path.chmod(0o600)
    with pytest.raises(WeeklyError, match="W50_APPROVED_BYTES_REQUIRED"):
        maintenance.onboard_w50(store.archive, path)
    monkeypatch.setattr(maintenance, "W50_SHA", sha256(body).hexdigest())
    receipt = maintenance.onboard_w50(store.archive, path)
    assert receipt == maintenance.onboard_w50(store.archive, path)
    assert receipt["confirmed_on"] == "2026-12-12" and receipt["historical_policy_version"] == 8
    assert store.archive.read(Slot(2026, 50, "review"), 1)[1] == body
