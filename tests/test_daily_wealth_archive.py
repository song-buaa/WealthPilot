"""Daily archive only: synthetic frozen facts, no database or external service."""
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
import json

import pytest

from backend.services.daily_wealth import service as s
from tests.test_daily_wealth_render import view


@pytest.fixture
def archive(tmp_path):
    (tmp_path / "data").mkdir(mode=0o700)
    root = tmp_path / "data" / "daily-wealth"
    root.mkdir(mode=0o700)
    folder = tmp_path / "config"
    folder.mkdir(mode=0o700)
    gate = folder / s.GATE
    gate.write_text(json.dumps(dict(enabled=True, portfolio_id=7, first_business_date="2026-12-20",
                                   root=str(root), quota_bytes=64 * 1024**2)))
    gate.chmod(0o600)
    return folder, root


def source(day="2026-12-20"):
    result = view()
    result.update(portfolio_id=7, state="ready", captured_at=day + "T00:10:03+08:00",
                  internal={"private_input_path": "not-for-public-read"})
    return result


def test_archive_replay_preserves_frozen_input_and_public_readback(archive):
    folder, root = archive
    raw = source()
    with closing(s.open_archive(folder, 7)) as a:
        first = a.capture("2026-12-20", raw)
        frozen = deepcopy(first)
        raw["totals"]["net_worth"] = 999999
        assert a.capture("2026-12-20", raw) == frozen
        report = a.publish("2026-12-20")
        assert report["status"] == "ARCHIVED"
        assert report["summary"]["core_net_worth_cny_minor"] == -9999
        assert a.publish("2026-12-20") == report
    read = s.query(folder, 7, date="2026-12-20")
    assert read["markdown"] == report["markdown"]
    assert read["report_sha256"] == report["report_sha256"]
    assert "snapshot" not in read and "not-for-public-read" not in json.dumps(read)
    assert list(root.glob("*/v*/capture.json")) and len(list(root.glob("*/v*/record.json"))) == 1


def test_missing_pending_recovery_and_no_implicit_generation(archive):
    folder, _ = archive
    assert s.query(folder, 7, date="2026-12-20")["status"] == "MISSING"
    with closing(s.open_archive(folder, 7)) as a:
        a.capture("2026-12-20", source())
    assert s.query(folder, 7, date="2026-12-20")["status"] == "CAPTURED"
    with closing(s.open_archive(folder, 7)) as a:
        a.publish("2026-12-20")
    assert s.query(folder, 7, date="2026-12-20")["status"] == "ARCHIVED"
    assert s.query(folder, 7, date="2026-12-21")["status"] == "MISSING"


def test_history_pagination_and_scope_binding(archive):
    folder, _ = archive
    with closing(s.open_archive(folder, 7)) as a:
        for day in ("2026-12-20", "2026-12-22"):
            a.capture(day, source(day))
            a.publish(day)
    page = s.query(folder, 7, start_date="2026-12-20", end_date="2026-12-22", limit=2)
    assert len(page["items"]) == 1 and page["missing_dates"] == ["2026-12-21"]
    assert page["next_offset"] == 2
    assert s.query(folder, 7, start_date="2026-12-20", end_date="2026-12-22", offset=2)["items"][0]["business_date"] == "2026-12-22"
    with pytest.raises(s.ReportError, match="NOT_CONFIGURED"):
        s.query(folder, 99, date="2026-12-20")
    with pytest.raises(s.ReportError):
        s.query(folder, 7, date="2026-12-20", start_date="2026-12-20")


def test_missed_window_no_backfill_or_foreign_scope(archive):
    folder, _ = archive
    with closing(s.open_archive(folder, 7)) as a:
        bad = source()
        bad["captured_at"] = "2026-12-20T01:00:00+08:00"
        with pytest.raises(s.ReportError, match="WINDOW_MISSED"):
            a.capture("2026-12-20", bad)
        with pytest.raises(s.ReportError, match="WINDOW_MISSED"):
            a.capture("2026-12-19", source())
        bad = source()
        bad["portfolio_id"] = 99
        with pytest.raises(s.ReportError, match="WINDOW_MISSED"):
            a.capture("2026-12-20", bad)


def test_corrupt_report_and_input_are_not_silent_missing(archive):
    folder, root = archive
    with closing(s.open_archive(folder, 7)) as a:
        a.capture("2026-12-20", source())
        a.publish("2026-12-20")
    body = root / "2026-12-20/v000001/report.md"
    body.write_text("tampered")
    with pytest.raises(s.ReportError, match="CORRUPT"):
        s.query(folder, 7, date="2026-12-20")


def test_revision_requires_owner_evidence_and_original_stays_readable(archive):
    folder, _ = archive
    with closing(s.open_archive(folder, 7)) as a:
        a.capture("2026-12-20", source())
        original = a.publish("2026-12-20")
        corrected = source()
        with pytest.raises(s.ReportError, match="REVISION_EVIDENCE_REQUIRED"):
            a.capture("2026-12-20", corrected, revision=2)
        approval = dict(owner_ref="fixture:approved-original", reason="corrected-owner-freeze",
                        source_sha256=s.sha256(s.encoded(corrected)).hexdigest())
        a.capture("2026-12-20", corrected, revision=2, approval=approval)
        a.publish("2026-12-20", 2)
        assert a.read_record("2026-12-20", 1) == original
    assert s.query(folder, 7, date="2026-12-20")["revision"] == 2


def test_symlink_and_quota_fail_closed(archive, tmp_path):
    folder, root = archive
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (root / "2026-12-20").symlink_to(elsewhere, target_is_directory=True)
    with closing(s.open_archive(folder, 7)) as a:
        with pytest.raises(OSError):
            a.capture("2026-12-20", source())
        (root / "2026-12-20").unlink()
        a.quota = 1
        with pytest.raises(s.ReportError, match="CAPACITY"):
            a.capture("2026-12-21", source("2026-12-21"))


def test_interrupted_publication_recovers_same_capture_and_stopped_job_still_reads(archive, monkeypatch):
    folder, _ = archive
    from backend.services.daily_wealth import render
    original_build = render.build
    with closing(s.open_archive(folder, 7)) as a:
        first = a.capture("2026-12-20", source())
        def fail(*args):
            raise OSError("synthetic interruption")
        monkeypatch.setattr(render, "build", fail)
        with pytest.raises(OSError):
            a.publish("2026-12-20")
        assert a.read_record("2026-12-20")["status"] == "CAPTURED"
        monkeypatch.setattr(render, "build", original_build)
        result = a.publish("2026-12-20")
        assert result["snapshot_sha256"] == first["sha256"]
    gate = folder / s.GATE
    c = json.loads(gate.read_text())
    c["enabled"] = False
    gate.write_text(json.dumps(c))
    monkeypatch.setattr(s, "load_contract", lambda _: {"portfolio_id": 7})
    assert s.bind_capture("unused.db", folder / "contract.json") is None
    assert s.query(folder, 7, date="2026-12-20")["status"] == "ARCHIVED"


def test_live_disable_also_stops_recovery_and_capture(archive, monkeypatch):
    folder, _ = archive
    monkeypatch.setattr(s, "load_contract", lambda _: {"portfolio_id": 7})
    callback = s.bind_capture("unused.db", folder / "contract.json")
    with closing(s.open_archive(folder, 7)) as a:
        a.capture("2026-12-20", source())
    class Clock(s.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 20, 0, 20, tzinfo=s.BJT)
    monkeypatch.setattr(s, "datetime", Clock)
    gate = folder / s.GATE
    c = json.loads(gate.read_text())
    c["enabled"] = False
    gate.write_text(json.dumps(c))
    callback.recover()
    assert callback.needs_capture(s.day_value("2026-12-21")) is False
    assert s.query(folder, 7, date="2026-12-20")["status"] == "CAPTURED"
    c.update(enabled=True, first_business_date="2026-12-21")
    gate.write_text(json.dumps(c))
    callback.recover()
    assert s.query(folder, 7, date="2026-12-20")["status"] == "CAPTURED"
