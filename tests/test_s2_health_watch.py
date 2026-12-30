import json

import pytest

from scripts.s2_health_watch import HOUR, probe


T = 500_000 * HOUR


def check(tmp_path, *, now=T + 240_000, **changes):
    beat = dict(schema_version=1, observed_at=now, last_cycle_completed_at=now - 1000,
                last_scan_window=T, last_scan_completed_at=T + 190_000, delivery_state="IDLE")
    path = tmp_path / "beat"
    path.write_text(json.dumps(beat | changes))
    path.chmod(0o600)
    return probe(path, lambda: now, lambda _: None)


def test_fresh_writer_cannot_hide_stopped_cycle(tmp_path):
    assert check(tmp_path) == []
    assert check(tmp_path, last_cycle_completed_at=T + 210_000) == ["SCHEDULER_STALE"]
    assert check(tmp_path, last_cycle_completed_at=True) == ["CLOCK_INVALID"]
    assert check(tmp_path, observed_at=T + 240_001) == ["CLOCK_INVALID"]


def test_missing_scan_and_no_signal_are_different(tmp_path):
    last = dict(last_scan_window=T - HOUR, last_scan_completed_at=T - HOUR + 185_000)
    assert check(tmp_path, now=T + 239_999, **last) == []
    assert check(tmp_path, **last) == ["SCAN_MISSING"]
    assert check(tmp_path, last_scan_completed_at=T + 240_000) == ["SCAN_INVALID"]
    assert check(tmp_path, last_scan_window=None, last_scan_completed_at=None) == ["SCAN_MISSING"]


@pytest.mark.parametrize("state", ["LOCAL_LOG", "QUEUED", "FAILED", None, "private"])
def test_log_is_not_delivery(tmp_path, state):
    assert check(tmp_path, delivery_state=state) == ["DELIVERY_UNVERIFIED"]


def test_independent_missing_signal_redaction(tmp_path):
    def failed(_):
        raise ValueError("private")

    path = tmp_path / "beat"
    for item in (None, "null", "{", "x"*8193):
        if item is not None:
            path.write_text(item)
            path.chmod(0o600)
        assert probe(path, lambda: T, failed) == ["HEARTBEAT_UNAVAILABLE", "STREAM_UNQUALIFIED"]
    check(tmp_path)
    path.chmod(0o644)
    assert probe(path, lambda: T, failed) == ["HEARTBEAT_UNAVAILABLE", "STREAM_UNQUALIFIED"]


def test_main_no_default_contract(monkeypatch, capsys):
    from scripts.s2_health_watch import main

    monkeypatch.delenv("WEALTHPILOT_SQLITE_CONTRACT", raising=False)
    assert main() == 1
    assert json.loads(capsys.readouterr().out)["faults"] == ["CONTRACT_UNAVAILABLE"]
