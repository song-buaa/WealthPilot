"""Private composition of existing recovery and manual pre-funding services.

This module never approves an account or creates a risk verdict. Missing
independent transaction receipts keep the execution schedule unbound.
"""
from types import SimpleNamespace
from contextvars import ContextVar

from .s2_astar import METHOD, MANUAL_PREFUND, MANUAL_PREFUND_CAP
from .s2_execution import ledger
from .s2_health_receipt import local_health
from .s2_owner_inputs import FUNDING_WINDOW_MS, _require_authority
from .s2_protection_read import project_position
from .s2_runtime import m6_priority
from .spot_sizing import fingerprint, number


_BOOTSTRAP_RETRY = ContextVar("s2_bootstrap_retry", default=None)


def restore_owned(factory, owner, row, snapshot, now):
    """Only a fully attributed native short may reach the existing exit planner."""
    with factory() as session, session.no_autoflush:
        rows = ledger(session, owner)
    if rows.get(row["key"]) != row:
        raise ValueError("S2_PLAN_CHANGED_DURING_READ")
    same = [r for r in rows.values() if r["intent"]["sample_id"] == row["intent"]["sample_id"]]
    position = project_position(owner, row, same, snapshot, now)
    position["revision"] = 1 + max(r["intent"]["sequence"] for r in same)
    step = number(snapshot["quantity_step"], positive=True)
    if number(position["position"]) % step:
        raise ValueError("S2_POSITION_STEP_UNVERIFIED")
    # A missing M6 reading prohibits entries, never suppresses existing protection.
    # No synthetic release, repayment or wallet operation is supplied.
    return dict(position=position, m6_gap=None, m6_pending=True, net_release="0",
                quantity_step=str(step))


def _with_entry_feed(private_check, obs):
    """Recheck only a new opening; never intercept a cancel, protection or exit."""
    def qualify(scope, intent, action, at):
        if private_check(scope, intent, action, at) is not True:
            return False
        if action == "ENTRY":
            try:
                obs.require_entry_market(intent["asset"], obs.milliseconds())
            except (OSError, LookupError, ValueError, TypeError, ArithmeticError, RuntimeError):
                return False
        return True
    return qualify


def private_services(factory, owner, readers, *, clock, batch_read, position_read, release):
    """Recheck independent host facts at claim and immediately before transport."""
    from .s2_allocation import bind_dynamic_readers

    bound = owner.copy()
    if not all(callable(f) for f in (batch_read, position_read, release.connected, release.approved, release.contract_step,
            release.entry_gate, release.funding_receipt, release.owner_guard, readers.authority_read,
            readers.signal_read, clock)):
        raise ValueError("S2_TRUSTED_LOCAL_INPUT_REQUIRED")

    def connected(scope, at):
        return (type(scope) is list and scope == bound and type(scope[0]) is int and type(at) is int
                and release.connected(bound.copy(), at) is True)

    def can_enter(scope, at):
        from .s2_private_evidence import ManualEvidence
        if getattr(release, "recovery_only", False) is not False:
            # Recovery has no trade capability. Only the next normal cycle
            # may reacquire startup eligibility after a proven flat journal.
            if not isinstance(release, ManualEvidence) or not release.resume_flat(scope, at):
                return False
        try:
            auth = readers.authority_read(scope.copy(), at)
            _require_authority(bound, auth, at)
            return (scope == bound and auth.get("funding_mode") == MANUAL_PREFUND
                    and number(auth["cap_usdt"], positive=True) <= MANUAL_PREFUND_CAP
                    and release.entry_gate(bound.copy(), auth["authorization_ref"], at) is True)
        except (OSError, LookupError, ArithmeticError, TypeError, ValueError, RuntimeError, AttributeError):
            return False

    def restore(scope, row, at):
        if scope != bound or row["owner"] != bound or row["intent"].get("funding_mode") != MANUAL_PREFUND:
            raise ValueError("S2_SCOPE_MISMATCH")
        from concurrent.futures import ThreadPoolExecutor
        # Public grid and attributed observations are independent read-only inputs.
        with ThreadPoolExecutor(max_workers=1) as pool:
            rule = pool.submit(release.contract_step, scope.copy(), row["intent"]["asset"], at)
            snap = position_read(scope.copy(), row["key"])
            lot = rule.result()
        if (lot["owner"] != bound or lot["asset"] != row["intent"]["asset"]
                or lot["method"] != METHOD or lot["complete"] is not True
                or type(lot["observed_at"]) is not int or not 0 <= clock()-lot["observed_at"] <= 2000):
            raise ValueError("S2_PROTECTION_LOT_UNKNOWN")
        snap = snap | {"quantity_step": lot["step"]}
        if clock() < at:
            raise ValueError("S2_CLOCK_REGRESSION")
        return restore_owned(factory, scope, row, snap, clock())

    def qualify(scope, intent, action, at):
        if (scope != bound or intent["owner"] != bound or intent["method"] != METHOD
                or intent.get("funding_mode") != MANUAL_PREFUND
                or action not in {"ENTRY","CANCEL_ENTRY","CANCEL_PROTECTION","STOP","TAKE","EXIT"}):
            return False
        try:
            if action == "ENTRY":
                from .quant_ops import accepts
                if not accepts(scope[0], "astar_entry", intent=intent, at=at) or not can_enter(scope, at):
                    return False
                doc = readers.authority_read(scope.copy(), at)
                if "shared_release" in intent:
                    from .s2_shared_entry import check_entry
                    check_entry(scope, at, intent)
                if (doc["authorization_ref"] != intent["authority"]
                        or ("shared_release" not in intent and number(intent["liquid_cap"], positive=True)
                            > number(doc["cap_usdt"], positive=True))
                        or not intent["ready"] <= at < min(intent["ready"]+60_000, intent["expiry"])):
                    return False
            # The scope owner must independently verify the same durable claim,
            # protection leg or remaining short on each call. No cached "ready".
            proof = release.owner_guard(scope.copy(), fingerprint(intent), action, at)
            end = clock()
            if (proof["owner"] != bound or type(proof["owner"][0]) is not int
                    or proof["method"] != METHOD or proof["action"] != action
                    or proof["intent_digest"] != fingerprint(intent) or proof["complete"] is not True
                    or proof["exclusive"] is not True or proof["unknown"] is not False
                    or proof["authority"] != intent["authority"] or proof["passed"] is not True
                    or type(proof["observed_at"]) is not int or not at <= end
                    or not 0 <= end - proof["observed_at"] <= (FUNDING_WINDOW_MS if action == "ENTRY" else 2000)
                    or not connected(scope, end)):
                return False
            if action == "ENTRY":
                return (accepts(scope[0], "astar_entry", intent=intent, at=end)
                        and can_enter(scope,end) and end < min(intent["ready"]+60_000,intent["expiry"])
                        and readers.authority_read(scope.copy(), end) == doc
                        and proof["funds_digest"] == intent["funds_digest"]
                        and proof["wallet_digest"] == intent["wallet_digest"]
                        and proof["m6_pending"] is False and not m6_priority(end,proof["m6_gap"],False))
            return proof["recovery_only"] is True
        except (OSError, LookupError, ArithmeticError, TypeError, ValueError, AttributeError, RuntimeError):
            return False

    return dict(clock=clock, connection_ready=connected, entries_enabled=can_enter,
                authority_read=readers.authority_read, signal_read=readers.signal_read,
                position_read=restore, qualify=qualify, health=local_health,
                wallet=SimpleNamespace(observe=release.funding_receipt),
                **bind_dynamic_readers(factory, bound, clock=clock, read_once=batch_read))


def install_private_host(app, factory, portfolio_id, *, enabled=False):
    """Called before the original registry. Only original Owner readers are composed."""
    import os
    from . import s2_observation as obs
    from .s2_scheduler import report_state
    from sqlalchemy.exc import SQLAlchemyError

    if enabled is not True:
        return False
    if getattr(app.state, "s2_private_runtime", None) is not None:
        return False
    owner = [portfolio_id, os.environ.get("BINANCE_UID", "").strip()]
    try:
        from .s2_host import bind_observation, bind_quant_runtime
        from .s2_private_evidence import ManualEvidence
        from .s2_native_protection import bind_position_reader
        from .s2_closed_review import compose_source
        from .s2_readiness import region_original
        from .s2_coverage import OwnerCoverage
        from .s2_allocation import flat_current

        def read_once():
            from backend.services.broker_sync.binance.client import BinanceReadonlyClient, configuration
            return compose_source(factory, owner, trusted, clock=obs.milliseconds,
                                  history_client=BinanceReadonlyClient(configuration(), attempts=1, timeout=FUNDING_WINDOW_MS / 1000),
                                  coverage_read=OwnerCoverage(factory,owner,region_read=region_original),
                                  current=flat_current)()

        bind_observation(app, portfolio_id, factory=factory)
        trusted = app.state.s2_observation_readers
        exposure = bind_position_reader(factory, clock=obs.milliseconds, servicing=True)
        release = ManualEvidence(factory, owner.copy(), clock=obs.milliseconds,
                                 readers=trusted,
                                 snapshot=read_once, positions=exposure)
        services = private_services(factory, owner, trusted, clock=obs.milliseconds,
                                    batch_read=release.batch, position_read=exposure, release=release)
        services["qualify"] = _with_entry_feed(services["qualify"], obs)
        now = obs.milliseconds()
        # An old confirmation cannot qualify the live host under a new
        # policy. Bind only the GET-only journal consumer, never a venue
        # writer, when the prior opening and its own cancel are the sole risk.
        from .s2_runtime import read_authority
        from .s2_execution import FINAL
        with factory() as db:
            active = [r for r in ledger(db,owner).values() if r["state"] not in FINAL]
        if (len(active) == 2 and {r["action"] for r in active} == {"ENTRY","CANCEL_ENTRY"}
                and read_authority(*owner, now) is None):
            from .s2_cancel_receipt import pinned_only
            reader = pinned_only(factory, owner.copy(), obs.milliseconds)
            if reader is not None:
                app.state.s2_private_runtime = reader
                return True
        if not services["connection_ready"](owner, now):
            raise ValueError("S2_STARTUP_OWNER_UNQUALIFIED")
        # No mutable app.state release object, no independent writer switch.
        # Discard this snapshot before any later scheduled natural decision.
        if release.has_own_risk(now):
            attempt = _BOOTSTRAP_RETRY.get()
            if attempt is not None and attempt.retry:
                raise ValueError("S2_RECHECK_REQUIRES_FLAT_HOST")
        else:
            if not release.approved(owner.copy(), METHOD, now):
                raise ValueError("S2_STARTUP_CASE_UNQUALIFIED")
            try:
                release.check_startup()
            except ValueError as error:
                # Only flat, already-approved snapshots ever reach here. An
                # unavailable cut cannot bind the runtime or reserve a signal.
                pending = _BOOTSTRAP_RETRY.get()
                if pending is not None and error.args == ("S2_NATIVE_SOURCE_UNVERIFIED",):
                    pending.retry_scope = (owner.copy(), fingerprint(trusted.authority_read(owner.copy(), now)))
                raise
        from .s2_heartbeat import Heartbeat
        from .s2_bound_wallet import bind_wallet
        services["wallet"] = bind_wallet(release, services["wallet"])
        services["recover_cash"] = lambda owner, row, _at: services["wallet"].reconcile(owner, row)
        services["health"] = Heartbeat(factory, owner.copy(), obs.milliseconds)
        return bind_quant_runtime(app, factory, owner.copy(), enabled=enabled, **services)
    except (AttributeError, LookupError, TypeError, OSError, ValueError, RuntimeError, ArithmeticError, SQLAlchemyError):
        report_state("S2_HOST_BINDING_UNAVAILABLE", local_health)
        return False


def register_private_service(app, scheduler, factory, portfolio_id):
    """Retry only a flat startup read. No parallel scheduler or missed-hour replay."""
    import os
    from .s2_observation import register_observation, milliseconds
    from .s2_scheduler import register_host_scheduler
    if os.environ.get("WEALTHPILOT_S2_SCHEDULER_ENABLED") != "1":
        return False

    def register(*, retry=False):
        attempt = SimpleNamespace(retry=retry, retry_scope=None)
        handle = _BOOTSTRAP_RETRY.set(attempt)
        try:
            installed = install_private_host(app, factory, portfolio_id, enabled=True)
        finally:
            _BOOTSTRAP_RETRY.reset(handle)
        if installed:
            register_observation(scheduler, inspect=None)
        runtime = getattr(app.state, "s2_private_runtime", None)
        return register_host_scheduler(scheduler, runtime), attempt.retry_scope

    ok, pending = register()
    if ok or not pending:
        return ok
    owner, mandate = pending

    def recheck():
        # No change to the original switch, case, identity, policy or risk path.
        # Even after success, only a *subsequent* natural job can use fresh data.
        if getattr(app.state, "s2_private_runtime", None) is not None:
            scheduler.remove_job("s2_private_startup_read")
            return
        try:
            identity_ok = (os.environ.get("WEALTHPILOT_S2_SCHEDULER_ENABLED") == "1"
                           and os.environ.get("BINANCE_UID", "").strip() == owner[1]
                           and fingerprint(app.state.s2_observation_readers.authority_read(
                               owner.copy(), milliseconds())) == mandate)
        except (OSError, LookupError, ValueError, TypeError, AttributeError, RuntimeError, ArithmeticError):
            identity_ok = False
        if not identity_ok or register(retry=True) != (False, pending):
            scheduler.remove_job("s2_private_startup_read")

    scheduler.add_job(recheck, "cron", minute="7,22,37,52", second=40, timezone="UTC",
                      id="s2_private_startup_read", max_instances=1, coalesce=True,
                      misfire_grace_time=3, replace_existing=True)
    return False
