"""Decision-only selection from the *same* midnight capture. Never revise a B-1."""

from contextlib import closing
from datetime import timedelta

from ..daily_wealth.service import open_archive, ReportError
from .daily_state import _instant, boundary, pending_window, project, OPENING_DAY, ANNUAL_BOUNDARY_DAY


def _single(record, source):
    group, = [g for g in record["payload"]["sources"] if g["source"] == source]
    account, = group["accounts"]
    return account


def _eligible(old, candidate, account, day, source):
    previous, current = _single(old, source), _single(candidate, source)
    if previous["account_ref"] != account or current["account_ref"] != account:
        return "OWNER_CONFLICT"
    if current.get("source_ref") == previous.get("source_ref"):
        return "ALREADY_SELECTED"
    if not current["source_ref"] or not current["source_ref"].startswith("position-sync-run:") or not (
            current["source_ref"].split(":")[-1].isdecimal()):
        return "INVALID_PUBLICATION_REF"
    if current["source"] != previous["source"] or current["last_attempt_status"] != "success":
        return "PUBLICATION_UNVERIFIED"
    clock = _instant(current.get("account_synced_at"))
    retained = _instant(previous.get("account_synced_at"))
    cutoff = boundary(day)
    if not clock or not retained or clock <= retained:
        return "STALE_OR_CONFLICT"
    captured = _instant(candidate["payload"]["captured_at_utc"])
    native = _instant(current.get("observed_at"))
    if (not captured or not native or native > clock or clock >= captured
            or native < cutoff - timedelta(hours=12)):
        return "COMMIT_NOT_VISIBLE"
    if source == "IBKR" and clock >= cutoff:
        # The separately bound midnight observer validates its signed marker,
        # NAV and actual observation clock. Never relax the frozen-run gate.
        return "DEDICATED_MIDNIGHT_GATE"
    if clock >= cutoff or clock < cutoff - timedelta(hours=12):
        return "OUTSIDE_SOURCE_WINDOW"
    if current["source_coverage"] != "COMPLETE" and not (
            source == "BINANCE_SPOT" and current["source"] == "binance_spot_account"
            and current["source_coverage"] == "PARTIAL" and previous["source_coverage"] != "COMPLETE"):
        return "INVENTORY_INCOMPLETE"
    if not current["components"] or current["reason"] != "BOUNDARY_COVERAGE_UNVERIFIED":
        return "UNQUALIFIED_OBSERVATION"
    return "NEWER_OBSERVATION"


def select(folder, pid, day, retained, owners):
    """Select per source; consumers must still bind native run, inventory and activity."""
    selected = {}
    reasons = {}
    if not retained or day <= OPENING_DAY or day == ANNUAL_BOUNDARY_DAY:
        return selected, reasons
    try:
        with closing(open_archive(folder, pid)) as archive:
            capture = archive.read_capture(day.isoformat(), 1)
        if not capture:
            return selected, {"capture": "UNAVAILABLE"}
        view = capture["view"]
        captured = _instant(view["captured_at"])
        if (view["portfolio_id"] != pid or view["state"] != "ready" or not captured
                or not pending_window(day, captured)
                or captured < _instant(retained["payload"]["captured_at_utc"])):
            return selected, {"capture": "CLOCK_OR_SCOPE"}
        candidate = dict(payload=project(day, view), evidence_sha256=capture["sha256"])
    except (ReportError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return selected, {"capture": "UNVERIFIED"}
    for source in ("IBKR", "TIGER", "BINANCE_SPOT"):
        if source not in owners:
            continue
        try:
            reason = _eligible(retained, candidate, owners[source][1].account_ref, day, source)
            if reason == "NEWER_OBSERVATION":
                selected[source] = candidate
            reasons[source] = reason
        except (ValueError, KeyError, TypeError, AttributeError):
            reasons[source] = "AMBIGUOUS_OR_MISSING"
    return selected, reasons
