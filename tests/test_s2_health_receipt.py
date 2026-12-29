"""No external transport. Exercise the existing scheduler's health callback only."""
import pytest

from backend.services.action.s2_health_receipt import isolated_health
from backend.services.action.s2_scheduler import report_state


def test_protection_receiver_redacts_and_deduplicates():
    inbox = []

    def receive(event):
        inbox.append(event)
        return True

    health = isolated_health(receive)
    for state in ("S2_PROTECTION_RECONCILIATION_BLOCKED", "S2_PROTECTION_RECONCILIATION_BLOCKED",
                  "EMERGENCY_CLOSE_ALERT", ("S2_PREFUND_M6_MANUAL_REVIEW", "synthetic-private")):
        assert report_state(state, health) == (state[0] if isinstance(state, tuple) else state)
    assert [row["code"] for row in inbox] == [
        "PROTECTION_RECONCILIATION_BLOCKED", "PROTECTION_FAILURE", "PREFUND_M6_MANUAL_REVIEW"]
    assert len({row["event_ref"] for row in inbox}) == 3
    for row in inbox:
        assert set(row) == {"component", "code", "severity", "diagnostic", "event_ref"}
        assert row["diagnostic"] == "ISOLATED_NOT_REAL_FAULT"
        assert "synthetic-private" not in str(row)


@pytest.mark.parametrize("change", [{"code": "UNKNOWN"}, {"severity": "INFO"},
                                    {"component": "other"}, {"code": "PROTECTION_FAILURE\nprivate"}])
def test_unrecognized_or_mismatched_event_rejected(change):
    with pytest.raises(ValueError, match="S2_INVALID_HEALTH_EVENT"):
        isolated_health(lambda _: pytest.fail("invalid event delivered"))(
            dict(component="s2_usdm", code="PROTECTION_FAILURE", severity="ERROR") | change)


def test_failed_receipt_is_not_acknowledged_or_logged_as_delivered(caplog):
    calls = []

    def receive(event):
        calls.append(event)
        if len(calls) == 1:
            raise TypeError("private exception detail")
        return len(calls) == 3

    health = isolated_health(receive)
    for _ in range(4):
        assert report_state("EMERGENCY_CLOSE_ALERT", health) == "EMERGENCY_CLOSE_ALERT"
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    assert caplog.text.count("S2_HEALTH_DELIVERY_FAILED code=PROTECTION_FAILURE") == 2
    assert "private exception detail" not in caplog.text


def test_local_health_projects_only_stable_fields_and_unique_references(monkeypatch):
    from unittest.mock import Mock
    from backend.services.action import s2_health_receipt as receipts

    sink = Mock()
    monkeypatch.setattr(receipts.logging.getLogger("uvicorn.error.s2_health"), "log", sink.log)
    for code in ("PROTECTION_FAILURE", "PROTECTION_RECONCILIATION_BLOCKED"):
        receipts.local_health(dict(component="s2_usdm", code=code, severity="ERROR",
                                   returnable_usdt="private", order="private"))
    assert len(sink.log.call_args_list) == 2
    assert len({call.args[-1] for call in sink.log.call_args_list}) == 2
    assert "private" not in str(sink.log.call_args_list)
    with pytest.raises(ValueError, match="S2_INVALID_HEALTH_EVENT"):
        receipts.local_health(dict(component="s2_usdm", code="PROTECTION_FAILURE", severity="INFO"))
    assert sink.log.call_count == 2
