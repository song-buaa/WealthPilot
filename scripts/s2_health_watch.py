"""Independent watchdog. Default is strictly read-only. Optional private owner delivery.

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
        first, observed_since = data.get("first_due"), data.get("first_observation")
        if (data.get("scan_pending") is True and type(observed_since) is int
                and 0 < observed_since <= cycle and type(first) is int
                and first == ((observed_since-180_000+HOUR-1)//HOUR)*HOUR and due < first
                and not {"SCAN_MISSING","SCAN_INCOMPLETE"}.intersection(data.get("active_faults",()))):
            faults.add("STARTUP_UNVERIFIED")
        else:
            faults.add("SCAN_MISSING")
    elif (type(window) is not int or type(completed) is not int or window % HOUR
          or not window + 180_000 <= completed < window + 240_000 or completed > cycle):
        faults.add("SCAN_INVALID")
    elif window < due:
        faults.add("SCAN_MISSING")
    # User-controlled or damaged strings never become probe output.
    active = data.get("active_faults", [])
    if type(active) is not list or any(type(code) is not str for code in active):
        faults.add("HEARTBEAT_INVALID")
    else:
        faults.update(set(active).intersection({
            "ENTRY_UNRESOLVED", "PROTECTION_UNKNOWN", "STREAM_UNQUALIFIED",
            "SCAN_INCOMPLETE", "SCAN_MISSING", "RUNTIME_FAILURE", "CONNECTION_UNQUALIFIED",
        }))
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


def main(args=()):
    if args:
        return owner_watch(args)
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


def owner_watch(args):
    from backend.services.action.s2_telegram import notify, enroll, paper_unhealthy
    # Do not import the application, credentials or provider clients in the probe.
    root = Path.home()/"Library/Application Support/WealthPilotProd/config"
    now = lambda: time.time_ns()//1_000_000
    try:
        if list(args)==["--pair"]:
            enroll(root)
            return 0
        if list(args)!=["--notify"]:
            raise ValueError("unsupported")
        codes=probe(root/"s2-health.json",now)
        if paper_unhealthy(now()):
            codes.append("PAPER_FAULT")
        state=notify(root,now(),codes)
        print(json.dumps({"source":"s2_watch","at":now(),"faults":codes,"delivery":state}))
        return 0 if state in {"API_ACCEPTED_OWNER_UNCONFIRMED","NO_CHANGE","COLLECTING"} else 1
    except Exception:
        print("S2_PRIVATE_WATCH_REFUSED")
        return 2


if __name__ == "__main__":
    import sys
    raise SystemExit(main(sys.argv[1:]))
