"""Compose S2's private scheduler from explicitly bound Owner services."""
from types import SimpleNamespace

from .s2_execution import FLOW
from .s2_owner_inputs import FUNDING_WINDOW_MS, bind_entry_reader
from .s2_scheduler import run_cycle


def assemble_runtime(factory, owner, venue, *, clock, connection_ready, entries_enabled,
                     authority_read, native_read, allocation_read, signal_read, position_read,
                     qualify, health, wallet=None, recover_cash=None):
    """Return the private runtime accepted by the backend lifespan.

    The host supplies an independently qualified connection, its current Owner
    readers and the existing notification consumer. No credentials are loaded
    here. Execution authority is rechecked through the native adapter.
    """
    if (type(owner) is not list or len(owner) != 2 or type(owner[0]) is not int
            or owner[0] <= 0 or not isinstance(owner[1], str) or not owner[1]
            or getattr(getattr(venue, "config", None), "account_id", None) != owner[1]
            or not all(callable(fn) for fn in (
                factory, clock, connection_ready, entries_enabled, authority_read, native_read,
                allocation_read, signal_read, position_read, qualify, health,
                getattr(venue, "recover_claim", None), getattr(venue, "execute_once", None),
            ))):
        raise ValueError("S2_HOST_BINDING_UNAVAILABLE")
    owner = owner.copy()
    input_at = bind_entry_reader(
        owner, clock=clock, authority_read=authority_read, native_read=native_read,
        allocation_read=allocation_read, signal_read=signal_read,
    )

    from . import s2_incident as incident
    from .s2_astar import MANUAL_PREFUND
    from .s2_owner_inputs import _require_authority
    from .s2_execution import ledger

    def still_bound(row):
        at = clock()
        auth = authority_read(owner.copy(), at)
        _require_authority(owner, auth, at)
        return (connection_ready(owner, clock()) is True and auth["funding_mode"] == MANUAL_PREFUND
                and auth["authorization_ref"] == row["intent"]["authority"])

    def restore(row):
        now = clock()
        if connection_ready(owner, now) is not True:
            raise ValueError("S2_HOST_CONNECTION_UNQUALIFIED")
        if row["state"] != "CLAIMED":
            return position_read(owner, row, now)
        if incident.target(row):
            with factory() as db:
                ready = incident.due(db, row, now)
            if ready:
                from .s2_entry_recovery import record, NativeReadError
                try:
                    incident.retire(venue, factory, owner, row, lambda: still_bound(row))
                except (OSError, ValueError, TypeError, ArithmeticError, LookupError, AttributeError, RuntimeError) as err:
                    record(factory, row, clock(), getattr(err, "reason", "EVIDENCE_INCOMPLETE"),
                           cooldown=getattr(err, "cooldown", 0))
                    raise NativeReadError("EVIDENCE_INCOMPLETE") from None
                return incident.RESULT
        if row["action"] not in FLOW:
            return venue.recover_claim(factory, owner, row["key"])
        if not callable(recover_cash):
            raise ValueError("S2_CASH_RECOVERY_UNAVAILABLE")
        return recover_cash(owner, row, now)

    def allowed(account_scope, intent, action, now):
        return connection_ready(account_scope, now) is True and qualify(account_scope, intent, action, now) is True

    next_check = 0
    monitor_ok = False

    from .s2_protection_case import watcher
    check_pair = watcher()

    def tick(*, status):
        nonlocal next_check, monitor_ok
        now = clock()
        if connection_ready(owner, now) is not True:
            return status("S2_HOST_CONNECTION_UNQUALIFIED")
        enabled = entries_enabled(owner, now) is True  # Fresh startup must precede the next natural window.
        with factory() as db:
            watched = tuple(ledger(db, owner).values())
        if any(r["state"] == incident.CONFLICT for r in watched):
            status("QUERY_ONLY_ALERT")
            enabled = False
        resolved = [r for r in watched if r["state"] == incident.RESULT]
        if resolved and now >= next_check:
            try:
                for item in resolved:
                    incident.monitor(venue, factory, owner, item)
                monitor_ok = True
                next_check = clock() + 300_000
            except (OSError, ValueError, TypeError, LookupError, ArithmeticError) as exc:
                status("S2_LOOKUP_" + getattr(exc, "reason", "EVIDENCE_INCOMPLETE"))
                monitor_ok = False
                next_check = clock() + max(300_000, getattr(exc,"cooldown",0))
        if resolved and not monitor_ok:
            enabled = False
            status("QUERY_ONLY_ALERT")
        if not check_pair(venue, factory, owner, {item["key"]:item for item in watched}, still_bound):
            enabled = False
            status("S2_PROTECTION_RECONCILIATION_BLOCKED")
        return run_cycle(
            factory, owner, venue, clock=clock, enabled=enabled,
            input_at=input_at, restore=restore, qualify=allowed, status=status, wallet=wallet,
        )

    return SimpleNamespace(tick=tick, health=health)


def bind_quant_runtime(app, factory, owner, *, clock, enabled=False, **owner_services):
    """Bind once before the existing lifespan. Disabled startup reads nothing."""
    if enabled is not True:
        return False
    if getattr(app.state, "s2_private_runtime", None) is not None:
        raise ValueError("S2_HOST_ALREADY_BOUND")

    from .brokers.binance_spot_execution import quant_configuration
    from .brokers.binance_s2_execution import S2NativeExecution

    venue = S2NativeExecution(quant_configuration(), clock)
    runtime = assemble_runtime(factory, owner, venue, clock=clock, **owner_services)
    app.state.s2_private_runtime = runtime
    return True


def bind_observation(app, portfolio_id, *, factory=None):
    """Bind real read-only inputs without a journal, scheduler tick or credential loader."""
    import os
    from . import s2_observation as obs
    from .s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS, MANUAL_PREFUND_CAP
    from .spot_sizing import number
    from .s2_owner_inputs import _require_authority
    from .s2_runtime import read_authority
    from .s2_scheduler import report_state

    def authority_read(owner, now):
        expected = [portfolio_id, os.environ.get("BINANCE_UID", "").strip()]
        if (type(portfolio_id) is not int or portfolio_id <= 0 or not expected[1]
                or type(owner) is not list or len(owner) != 2
                or type(owner[0]) is not int or owner != expected):
            raise ValueError("S2_OWNER_REQUIRED")
        doc = read_authority(*owner, now)
        _require_authority(owner, doc, now)
        if (doc.get("funding_mode") != MANUAL_PREFUND or doc.get("source") != MANUAL_PREFUND_SOURCE
                or doc.get("operations") != list(ORDER_OPERATIONS)
                or number(doc["cap_usdt"], positive=True) > MANUAL_PREFUND_CAP):
            raise ValueError("S2_MANUAL_PREFUND_REQUIRED")
        return doc

    if factory is not None:
        from .s2_native_protection import bind_position_reader
        # Lazy: no configuration or GET until the trusted ledger has an owned open entry.
        fallback = bind_position_reader(factory, clock=obs.milliseconds)

    def inspect_hour():
        at = obs.milliseconds()
        decision = at // obs.HOUR * obs.HOUR
        verdict = obs.inspect_hour()
        owner = [portfolio_id, os.environ.get("BINANCE_UID", "").strip()]
        position = None
        if factory is not None:
            from .s2_closed_review import existing_risk
            from sqlalchemy.exc import SQLAlchemyError
            position = getattr(app.state, "s2_position_snapshot_read", fallback)
            try:
                risk = existing_risk(factory, owner, position, obs.milliseconds)
            except (OSError, ValueError, TypeError, LookupError, ArithmeticError, AttributeError,
                    SQLAlchemyError, RuntimeError):
                risk = "S2_PROTECTION_RECONCILIATION_BLOCKED"
            if risk is not None:
                report_state(risk)
        if verdict == "SOURCE_UNKNOWN":
            return report_state("S2_SOURCE_OR_LEDGER_UNAVAILABLE")
        try:
            plans = obs.read_current_hour(decision, at)
        except (OSError, ValueError, KeyError, ArithmeticError, TypeError, AttributeError):
            return report_state("S2_HOST_CONNECTION_UNQUALIFIED")
        try:
            authority_read(owner, obs.milliseconds())
            mandate = "CASE_READ_ONLY"
        except (OSError, ValueError, TypeError, ArithmeticError, KeyError, AttributeError, RuntimeError):
            mandate = "CASE_UNQUALIFIED"
        obs.LOG.info("component=s2_observe decision=%d code=READER_BOUND candidates=%d authority=%s execution=OFF",
                     decision, len(plans), mandate)
        # An observation-only host has intentionally no execution tick.
        if factory is not None and risk is None:
            from .s2_closed_review import review, compose_source

            def snapshot():
                # Lazy host services, only reachable after the mandate and pending-claim checks.
                from .s2_allocation import flat_current
                from .s2_coverage import OwnerCoverage
                from backend.services.broker_sync.binance.client import BinanceReadonlyClient, configuration

                coverage = OwnerCoverage(factory, owner.copy(), region_read=region)
                history = BinanceReadonlyClient(configuration(), attempts=1, timeout=FUNDING_WINDOW_MS / 1000)
                return compose_source(factory, owner, app.state.s2_observation_readers,
                                      clock=obs.milliseconds, history_client=history,
                                      coverage_read=coverage, current=flat_current)()

            from .s2_readiness import region_original, preflight
            region = region_original
            gates = preflight(factory, owner, obs.milliseconds())
            obs.LOG.info("component=s2_observe decision=%d local=%s execution=OFF", decision, gates)
            code = review(factory, owner, app.state.s2_observation_readers,
                          clock=obs.milliseconds, decision=decision,
                          read_once=snapshot if gates == "LOCAL_ONLY" and mandate == "CASE_READ_ONLY" else None,
                          position_read=position)
            obs.LOG.info("component=s2_observe decision=%d code=%s execution=OFF", decision, code)
        return mandate

    app.state.s2_observation_readers = SimpleNamespace(
        signal_read=obs.read_current_hour, authority_read=authority_read,
    )
    return inspect_hour
