"""Existing private scheduler -> redacted, durable health snapshot; no account transport."""
import json
import logging
import os
import tempfile
from pathlib import Path
from uuid import uuid4

from app.shared_sqlite import private_file
from . import s2_observation as obs
from .s2_health_receipt import local_health, _project

MINUTE = 60_000
LOG = logging.getLogger("uvicorn.error.s2_health")
BLOCKED = "ENTRY_UNRESOLVED"
DANGER = "PROTECTION_UNKNOWN"


def write_file(path, data):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".s2-heart-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as dest:
            json.dump(data, dest, separators=(",", ":"), allow_nan=False)
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _family(code):
    if code.startswith("PROTECTION"):
        return DANGER
    if code.startswith("LOOKUP_") or code in ("RESULT_UNKNOWN", "RECONCILIATION_REQUIRED"):
        return BLOCKED
    return code


def transition(data, faults, at, *, clear=()):
    """One stable event per incident, one recovery, no synthetic catch-up burst."""
    incidents = data.setdefault("incidents", {})
    queue = data.setdefault("outbox", [])
    for code in sorted(set(faults) | set(clear).intersection(incidents)):
        stage = "OPEN"
        if code not in faults:
            incident = incidents.pop(code)
            stage = "RECOVERED"
        elif code not in incidents:
            incident = incidents[code] = dict(ref=uuid4().hex, since=faults[code], due=at+5*MINUTE)
        else:
            incident = incidents[code]
            incident["since"] = min(incident["since"], faults[code])
            if at < incident["due"]:
                continue
            stage = "ESCALATED" if not incident.get("escalated") else "SUMMARY"
            incident.update(escalated=True, due=at+30*MINUTE)
        # One pending summary per incident. Failed delivery never discards the original.
        if stage == "SUMMARY" and any(e["ref"] == incident["ref"] and e["stage"] == stage for e in queue):
            continue
        queue.append(dict(ref=incident["ref"], stage=stage, code=code, since=incident["since"], at=at,
                          event_id=uuid4().hex, attempt=0, next_at=at))


def message(event, data):
    from datetime import datetime, timezone, timedelta
    stamp = datetime.fromtimestamp(event["at"]/1000, timezone(timedelta(hours=8)))
    return (f"北京时间{stamp:%Y-%m-%d %H:%M:%S} Astar 双顶做空策略 "
            f"{event['stage']} {event['code']} 持续{(event['at']-event['since'])//1000}秒 "
            f"范围 {data['affected']}；开仓 {data['admission']}；仓位及保护 {data['risk']}。"
            "请核对异常，勿补单。" if event["stage"] != "RECOVERED" else
            f"北京时间{stamp:%Y-%m-%d %H:%M:%S} Astar 双顶做空策略 {event['code']} 已解除，"
            f"持续{(event['at']-event['since'])//1000}秒。当前开仓 {data['admission']}，请核对其他限制。")


def deliver(data, at, receiver=None, fallback=None):
    """An operator-approved sink must return a correlated durable receipt, not a status code."""
    queue = data["outbox"]
    for e in list(queue)[:5]:
        if at < e["next_at"] or any(p["ref"] == e["ref"] for p in queue[:queue.index(e)]):
            continue
        e["attempt"] += 1
        for name, send in (("primary", receiver), ("backup", fallback)):
            if not callable(send):
                continue
            try:
                ack = send(e["event_id"], message(e, data))
                if (type(ack) is dict and ack.get("event_id") == e["event_id"]
                        and ack.get("accepted") is True and ack.get("receipt")):
                    data["last_ack"] = dict(id=e["event_id"], at=at, route=name)
                    queue.remove(e)
                    break
            except Exception:
                continue
        else:
            e["next_at"] = at + min(300_000, 15_000 * 2**min(5,e["attempt"]-1))
            LOG.error("S2_DELIVERY_UNVERIFIED event=%s code=%s stage=%s",e["event_id"],e["code"],e["stage"])


def _entry_outcomes(data, book, at):
    """One durable result per asset and decision. Never export client IDs or amounts."""
    from .s2_astar import POOL
    window = data.get("last_scan_window")
    if type(window) is not int or not window <= at < window + obs.HOUR:
        return
    if data.get("entry_window") != window:
        data.update(entry_window=window, entry_results={})
    for row in book.values():
        if row["action"] != "ENTRY" or row["intent"].get("ready") != window + 180_000:
            continue
        asset = row["intent"]["asset"]
        if asset not in POOL or asset in data["entry_results"]:
            continue
        state = row["state"]
        if state == "EXPIRED_UNSENT" and row.get("dispatch") == "RESERVED":
            cause = row.get("disposition", {}).get("cause")
            if cause not in {"LOCAL_VETO", "WINDOW_CLOSED", "NEVER_DISPATCHED"}:
                continue
            result = cause
        elif state in {"NATIVE_REJECTION", "ZERO_FILL"}:
            result = state
        else:
            continue
        data["entry_results"][asset] = result
        data.setdefault("outbox", []).append(dict(
            ref=uuid4().hex, stage="OPEN", code="ENTRY_RESULT_"+asset, outcome=result,
            event_id=uuid4().hex, since=row["claimed_at"], at=at, attempt=0, next_at=at))


class Heartbeat:
    """Side-effect free on construction; no inference from free-form exception messages."""
    def __init__(self, factory, owner, clock, *, root=None, market=None, scan=None, receiver=None, fallback=None):
        self.factory, self.owner, self.clock = factory, owner, clock
        self.root = root
        self.market = market or (lambda at: obs.check_stream(at, read_clock=self.clock))
        self.scan = scan
        self.receiver, self.fallback = receiver, fallback
        self.codes = set()
        self.seen_fill = set()
        self.protection_checks = {}
        self.fill_notes = {}
        self.protected = set()

    def covered(self, asset):
        self.protected.add(asset)

    def exposure_receipt(self, key, result):
        # One cycle only. Receipts never feed the trading gate or release capital.
        self.protection_checks[key] = result

    def confirmed_position(self, asset):
        from .s2_astar import POOL
        if asset in POOL:
            self.seen_fill.add(asset)

    def __call__(self,event):
        code, _ = _project(event)
        self.codes.add(code)
        local_health(event)

    def completed(self, result):
        from .s2_execution import ledger, FINAL
        at = self.clock()
        path = self.root or Path(os.environ["WEALTHPILOT_SQLITE_CONTRACT"]).parent
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ValueError("S2_HEALTH_ROOT")
        pulse = path / "s2-health.json"
        journal = path / "s2-incidents.json"
        if journal.exists() or journal.is_symlink():
            data = json.loads(private_file(journal, 0o600).read_bytes())
            if data["schema_version"] != 1 or data["observed_at"] > at:
                raise ValueError("S2_INVALID_HEARTBEAT_CLOCK")
            # #370 had no start marker. Its existing alert remains open until a
            # qualified window, even across repeated restarts or late installation.
            if "first_due" not in data and data["last_scan_window"] is None:
                started = data["observed_at"]
                data.update(first_observation=started,
                            first_due=((started-180_000+obs.HOUR-1)//obs.HOUR)*obs.HOUR)
        else:
            # The first complete observation must start after this writer exists.
            first = ((at-180_000+obs.HOUR-1)//obs.HOUR)*obs.HOUR
            data = dict(schema_version=1, last_scan_window=None, last_scan_completed_at=None,
                        first_due=first, first_observation=at)
        # Consume only correlated durable API acceptances from the independent watcher.
        if data.get("outbox"):
            try:
                receipts = json.loads(private_file(path/"s2-watch-acks.json",0o600).read_bytes())
                for event in list(data["outbox"]):
                    receipt = receipts.get(event["event_id"])
                    if (type(receipt) is dict and receipt.get("handled") is True
                            and receipt.get("event_id")==event["event_id"] and type(receipt.get("at")) is int
                            and event["at"]<=receipt["at"]<=at):
                        data["outbox"].remove(event)
                        continue
                    if (type(receipt) is dict and receipt.get("accepted") is True
                            and receipt.get("event_id") == event["event_id"]
                            and type(receipt.get("at")) is int and event["at"] <= receipt["at"] <= at
                            and type(receipt.get("receipt")) is int and receipt["receipt"]>0):
                        data["last_ack"]=dict(id=event["event_id"], at=receipt["at"], route="telegram_api")
                        data["outbox"].remove(event)
            except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                pass
        codes, self.codes = self.codes, set()
        faults = {_family(c):at for c in codes if c not in {"PAUSED","PREFUND_M6_MANUAL_REVIEW"}}
        with self.factory() as db:
            book = ledger(db,self.owner)
            active = [r for r in book.values() if r["state"] not in FINAL]
            from .s2_owner_notice import digest_date, business_summary
            day = digest_date(at)
            if day and day!=data.get("business_day"):
                try:
                    data["business"] = business_summary(db,self.owner,at)
                    data["business_day"] = day
                except Exception:
                    # No dependency on a sibling's readiness for risk or strategy execution.
                    data["business"] = {}
        from .s2_astar import POOL
        # An accepted order is not a fill. Record only confirmed position facts.
        positions = set(data.get("live_positions", [])) & POOL
        for asset in sorted(POOL):
            event = "SHORT_OPEN_"+asset
            entries = [r for r in book.values() if r["action"]=="ENTRY" and r["intent"]["asset"]==asset]
            if asset in self.seen_fill and asset not in positions:
                transition(data, {event:at}, at)
                positions.add(asset)
            elif (asset in positions and entries and all(r["state"] in FINAL for r in entries)
                  and any(r["state"] in {"RECONCILED","R07_RISK_ONLY","R07_EXTERNAL_ONLY"} for r in entries)):
                transition(data, {}, at, clear={event})
                positions.discard(asset)
        observations, self.protection_checks = self.protection_checks, {}
        # Promote an external exit to a notification fact, never to local
        # settlement. Do not infer that a missing claim is terminal.
        states = {"EXPOSED":"UNGUARDED", "EXTERNAL_FLAT":"FLAT_HELD", "EXTERNAL_PAIR":DANGER}
        notes = {}
        for item in active:
            if item["action"] != "STOP" or item["state"] != "CLAIMED":
                continue
            asset = item["intent"]["asset"]
            if asset not in POOL:
                continue
            readings = data.get("protection_observations")
            recent = readings.get(asset) if isinstance(readings,dict) else None
            if type(recent) is not dict:
                recent = {}
            if item["key"] in observations:
                recent = dict(at=at, value=observations[item["key"]], claimed=item["claimed_at"])
            if (recent.get("value") in states and recent.get("claimed")==item["claimed_at"]
                    and type(recent.get("at")) is int and 0 <= at-recent["at"] < 90_000):
                notes[asset] = recent
                faults[states[recent["value"]]] = recent["at"]
        for asset, reading in notes.items():
            if reading["value"] == "EXTERNAL_FLAT" and asset in positions:
                transition(data, {}, at, clear={"SHORT_OPEN_"+asset})
                positions.discard(asset)
        data["protection_observations"]=notes
        self.seen_fill.clear()
        # A local slot release is never a native rejection or a strategy stop.
        verified_exit = [r for r in book.values() if r["action"]=="STOP"
                         and r["state"] in {"R07_RISK_ONLY","R07_EXTERNAL_ONLY"}]
        if verified_exit:
            review = max((r["review"] for r in verified_exit),key=lambda v:v["recorded_at"])
            data["external_exit_review"] = dict(at=review["recorded_at"], original_dispatch="UNKNOWN",
                                                native_terminal="UNKNOWN", local_risk="RETIRED")
        data["live_positions"] = sorted(positions)
        # Persist only cumulative facts returned by already-qualified native GETs.
        notes = data.setdefault("fill_notes",{})
        for key, detail in self.fill_notes.items():
            if key not in notes or detail["qty"]!=notes[key]["qty"]:
                notes[key]=detail | {"at":detail.get("native_at") or at}
        self.fill_notes.clear()
        data["fill_notes"] = dict(list(notes.items())[-64:])
        data["watch_facts"] = {}
        data["retired_scopes"] = {r["intent"]["asset"]:r["key"] for r in book.values()
                                   if r["state"] in {"R07_RISK_ONLY","R07_EXTERNAL_ONLY"} and r["action"]=="ENTRY"}
        data["retired_assets"] = sorted({r["intent"]["asset"] for r in book.values()
                                         if r["state"] in {"R07_RISK_ONLY","R07_EXTERNAL_ONLY"}})
        for leg in active:
            if leg["action"]=="ENTRY":
                name = leg["intent"]["asset"]
                data["watch_facts"][name]=dict(scope=leg["key"],protected=name in self.protected)
        self.protected.clear()
        for leg in active:
            if leg["action"]=="STOP" and leg["state"]=="CLAIMED":
                data["watch_facts"].get(leg["intent"]["asset"],{})["stop_at"]=leg["claimed_at"]
        data["late_conflict"]=any(r["state"] in {"R05_LATE_EVIDENCE","R07_LATE_EVIDENCE"} for r in active)
        if data["late_conflict"]:
            faults[DANGER]=at
        unresolved = [r for r in active if r["state"] == "CLAIMED"]
        # Preserve the original UNKNOWN and budget lock. A protection request
        # cannot be described as an unfilled entry, even after a restart.
        data["uncertain_entries"]=any(r["action"]=="ENTRY" for r in unresolved)
        data["manual_review"]= "PREFUND_M6_MANUAL_REVIEW" in codes
        data["scope_changed"]=bool(set(data["retired_assets"]) & set(data["watch_facts"]))
        data["pending_stops"]=sorted({r["intent"]["asset"] for r in unresolved
                                      if r["action"]=="STOP" and r["intent"]["asset"] in POOL})
        if unresolved:
            faults[BLOCKED] = min(r["claimed_at"] for r in unresolved)
            if any(r["action"] != "ENTRY" for r in unresolved):
                faults[DANGER] = faults[BLOCKED]
        if result == "PAUSED_RECOVERY_ONLY":
            faults["PAUSED"] = at
        if result in {"M6_PRIORITY","M6_BLOCKED","RISK_PAUSE","QUERY_ONLY_ALERT",
                      "S2_CLOCK_MISMATCH","S2_WALLET_OWNER_UNAVAILABLE","S2_FUNDING_OR_EXECUTION_UNQUALIFIED",
                      "S2_SOURCE_OR_LEDGER_UNAVAILABLE", "S2_CURRENT_CASE_REQUIRED"}:
            faults["ENTRY_GATE_BLOCKED"] = at
        window = at // obs.HOUR * obs.HOUR
        healthy = False
        data["market_exclusions"] = None
        try:
            exclusions = self.market(at)
            data["market_exclusions"] = exclusions if isinstance(exclusions,dict) else {}
            if (positions | {row["intent"]["asset"] for row in active}) & data["market_exclusions"].keys():
                raise ValueError("S2_OCCUPIED_FEED_LOST")
            healthy = True
        except (ValueError, OSError, LookupError, TypeError, ArithmeticError, RuntimeError):
            faults["STREAM_UNQUALIFIED"] = at
        if window + 180_000 <= at < window+240_000 and data["last_scan_window"] != window:
            try:
                # Observe only. Never pass an observation to the execution path.
                started = self.clock()
                if not at <= started < window+240_000:
                    raise ValueError("S2_INCOMPLETE_SCAN")
                if self.scan is None:
                    plans, blocked = obs._hour_evidence(window, started, self.clock)
                    data["last_scan_excluded"] = sorted(p.asset for p in plans if p.asset in blocked)
                else:
                    plans = self.scan(window, started)
                end = self.clock()
                if plans is None or not started <= end < window + 240_000:
                    raise ValueError("S2_INCOMPLETE_SCAN")
                data.update(last_scan_window=window,last_scan_completed_at=end,
                            scan_failure=None,scan="CANDIDATE" if plans else "NO_SETUP", candidates=len(plans))
            except (OSError, LookupError, TypeError, ValueError, ArithmeticError, RuntimeError) as exc:
                code = exc.args[0] if type(exc) is ValueError and len(exc.args)==1 and type(exc.args[0]) is str else ""
                issue = ("NO_RECEIPT" if isinstance(exc,FileNotFoundError) else
                         "STREAM_AT_READ" if code in {"S2_OBSERVER_FAULT","S2_OBSERVER_NOT_WARM"} else
                         "CLOCK" if code in {"S2_INCOMPLETE_SCAN","S2_OBSERVER_INCOMPLETE"} else
                         "RECEIPT" if code.startswith("S2_SIGNAL_") else "UNVERIFIED")
                previous = data.get("scan_failure")
                if type(previous) is not dict or previous.get("window") != window or previous.get("reason") != issue:
                    LOG.warning("component=s2_health decision=%d code=SCAN_%s",window,issue)
                data["scan_failure"]=dict(window=window,at=at,reason=issue)
                faults["SCAN_INCOMPLETE"] = at
        due = (at-240_000)//obs.HOUR*obs.HOUR
        pending = (data["last_scan_window"] is None and "first_observation" in data
                   and due < data["first_due"] and not any(
                       c in data.get("incidents",{}) or c in faults for c in ("SCAN_INCOMPLETE","SCAN_MISSING")))
        data["scan_pending"] = pending
        if not pending and (data["last_scan_window"] is None or data["last_scan_window"] < due):
            faults["SCAN_MISSING"] = due+240_000
        clear = {k for k in data.get("incidents", {}) if not k.startswith("SHORT_OPEN_")}
        if "RUNTIME_FAILURE" in faults or "CONNECTION_UNQUALIFIED" in faults:
            clear &= {"STREAM_UNQUALIFIED","SCAN_MISSING","SCAN_INCOMPLETE"}
        if pending:
            clear.discard("SCAN_MISSING")
        if active:
            clear.discard(BLOCKED)
            if result not in {"OUTSIDE_ENTRY_WINDOW","NO_QUALIFIED_ENTRY"}:
                clear.discard(DANGER)
        if data["last_scan_window"] != window:
            clear.discard("SCAN_INCOMPLETE")
        assets = sorted({r["intent"]["asset"] for r in active})
        at = self.clock()
        data.update(observed_at=at, last_cycle_completed_at=at, stream_ready=healthy,
                    affected=",".join(assets) if assets and set(assets)<=set(POOL) else "全池",
                    admission="阻断" if faults or not healthy else "首窗待核" if pending else "待下轮准入",
                    risk="有未决，保护待核" if unresolved else "按原保护流程核查" if active else "本地无活动请求，交易所另核",
                    codes=sorted(codes))
        _entry_outcomes(data, book, at)
        transition(data, faults, at, clear=clear)
        write_file(journal,data)
        deliver(data,at,self.receiver,self.fallback)
        data["delivery_state"]="UNVERIFIED" if data["outbox"] else "DELIVERED" if data.get("last_ack") else "IDLE"
        write_file(journal,data)
        write_file(pulse,{k:v for k,v in data.items() if k not in {"outbox","incidents","fill_notes","watch_facts","business","retired_scopes"}} |
                   {"active_faults":sorted(data["incidents"]), "pending_notifications":len(data["outbox"])})
