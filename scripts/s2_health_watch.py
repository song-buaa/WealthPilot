"""One read-only check for a process outside the S2 scheduler. No trading or transport.

The scheduler owns incident IDs, delivery retries and acknowledgements. A missing
snapshot means unknown execution state, never recovery. Exit zero is probe-only.
"""
import json
import os
import time
from pathlib import Path

from datetime import datetime, timezone, timedelta

from app.shared_sqlite import private_file
from backend.services.action.s2_observation import HOUR, check_stream


def _read(path):
    with private_file(path, 0o600).open("rb") as source:
        raw = source.read(8193)
    if len(raw) > 8192:
        raise ValueError("oversize heartbeat")
    data = json.loads(raw)
    if type(data) is not dict:
        raise ValueError("missing heartbeat")
    return data


def _check_cycle(data, now):
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        return {"HEARTBEAT_INVALID"}
    observed = data["observed_at"]
    cycle = data["last_cycle_completed_at"]
    if not all(type(t) is int and 0 < t <= now for t in (observed, cycle)) or cycle > observed:
        return {"CLOCK_INVALID"}
    faults = set()
    if now - cycle >= 30_000:
        faults.add("SCHEDULER_STALE")
    # The producer freezes at +2..3 min. The dispatcher consumes at +3..4 min.
    # Give a running scan the whole original window, including across midnight.
    due = (now - 240_000) // HOUR * HOUR
    window, completed = data["last_scan_window"], data["last_scan_completed_at"]
    if window is None and completed is None:
        faults.add("SCAN_MISSING")
    elif (type(window) is not int or type(completed) is not int or window % HOUR
          or not window + 180_000 <= completed < window + 240_000 or completed > cycle):
        faults.add("SCAN_INVALID")
    elif window < due:
        faults.add("SCAN_MISSING")
    if data.get("delivery_state") not in ("IDLE", "DELIVERED"):
        faults.add("DELIVERY_UNVERIFIED")
    return faults


def probe(path, clock, market=check_stream):
    """Output only fixed codes. Never forward input fields, logs or exception text."""
    faults = set()
    try:
        data = _read(path)
        faults.update(_check_cycle(data, clock()))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, RecursionError):
        faults.add("HEARTBEAT_UNAVAILABLE")
    try:
        market(clock())
    except (OSError, ValueError, TypeError, ArithmeticError, KeyError, RuntimeError, RecursionError):
        faults.add("STREAM_UNQUALIFIED")
    return sorted(faults)


def main():
    now = time.time_ns() // 1_000_000
    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if contract and Path(contract).is_absolute():
        codes = probe(Path(contract).parent / "s2-health.json",
                      lambda: time.time_ns() // 1_000_000)
    else:
        codes = ["CONTRACT_UNAVAILABLE"]
    stamp = datetime.fromtimestamp(now / 1000, timezone(timedelta(hours=8)))
    print(json.dumps({"component": "s2_watch", "checked_bjt": stamp.isoformat(timespec="seconds"),
                      "faults": codes}))
    return 1 if codes else 0


if __name__ == "__main__":
    raise SystemExit(main())
