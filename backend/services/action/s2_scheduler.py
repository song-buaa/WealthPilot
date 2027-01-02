"""Default-off scheduling on the existing Action runtime.

Host-owned callbacks bind the 4.1 facts, 4.3 authorization, 4.5 shared capital
and existing 4.0 health channel. A schedule is not authorization.
"""
import logging

from .s2_entry_recovery import NativeReadError

from .s2_astar import HOUR, MANUAL_PREFUND
from .s2_execution import FINAL, FLOW, ledger, observe_result
from .s2_owner_inputs import FUNDING_WINDOW_MS
from .s2_runtime import funding_step, m6_priority, prepare_batch, service_tick
from .spot_sizing import fingerprint, number

logger = logging.getLogger(__name__)


def service_existing(factory, owner, plan, venue, facts, *, now, entries_enabled,
                     qualify, wallet=None, status=None, protection_only=False):
    """Advance one claim using fresh facts. Never restart the strategy from a fill."""
    gap = facts["m6_gap"]
    intent = plan["intent"]
    manual = intent.get("funding_mode") == MANUAL_PREFUND
    priority = manual and m6_priority(now, gap, facts.get("m6_pending"))
    if manual and (gap is None or facts.get("m6_pending") is not False) and status is not None:
        status("S2_PREFUND_M6_GAP_UNKNOWN")
    pause = entries_enabled is not True or gap is None or priority
    step = service_tick(
        intent, facts["position"], now=now, paused=pause, m6_gap="0" if manual or gap is None else gap, managed=True,
        step=facts["quantity_step"], net_release=facts["net_release"],
    )
    action = step["action"]
    if step.get("protection_failure") and status is not None:
        status("EMERGENCY_CLOSE_ALERT")
    # An uncertain wallet leg must not prevent protection of a verified short.
    if protection_only and action not in {"PROTECT_STOP_FIRST", "PROTECT_TAKE", "EMERGENCY_CLOSE_ALERT"}:
        if action in {"PROTECTED", "WORKING"}:
            return action
        return "S2_PROTECTION_RECONCILIATION_BLOCKED"
    if action == "ENTRY":
        return "QUERY_ONLY_ALERT"
    if action == "PREFUND_RETAINED":
        proof = facts.get("order_reconciliation")
        if (not isinstance(proof, dict) or proof.get("at") != facts["position"]["at"] or proof.get("sample_id") != intent["sample_id"]
                or proof.get("entry_state") != facts["position"]["entry_state"]):
            return "S2_PREFUND_CLOSE_EVIDENCE_REQUIRED"
        try:
            observe_result(factory, owner, plan["key"], client_id=plan["client_id"],
                           state="RECONCILED", native_ref=plan["native_ref"], proof=proof)
        except (ValueError, KeyError):
            return "S2_PREFUND_CLOSE_EVIDENCE_REQUIRED"
        return action
    if action == "UM_TO_SPOT":
        if wallet is None:
            return "NATIVE_WALLET_RECONCILIATION_REQUIRED"
        action, amount = wallet_plan(owner, intent, wallet.observe(owner, intent), now=now, returning=True)
        if action != "UM_TO_SPOT":
            return action
        if qualify(owner, intent, action, now) is not True:
            return "S2_RETURN_AUTHORITY_REQUIRED"
        return wallet.execute_once(owner, intent, action, amount)
    position = facts["position"]
    revision = position["revision"]
    if action in {"CANCEL_ENTRY", "CANCEL_OWN_SIBLING"}:
        target = step["cancel_id"]
        with factory() as db:
            matches = [
                row for row in ledger(db, owner).values()
                if row["client_id"] == target and row["state"] == "ACCEPTED"
                and row["intent"]["sample_id"] == intent["sample_id"]
            ]
        if len(matches) != 1:
            return "QUERY_ONLY_ALERT"
        cancel = "CANCEL_ENTRY" if action == "CANCEL_ENTRY" else "CANCEL_PROTECTION"
        return venue.execute_once(
            factory, owner, intent | {"cancel_of": matches[0], "sequence": revision}, cancel, qualify=qualify,
        )
    if action == "RESIZE_OWN_PROTECTION":
        return "S2_PROTECTION_RESIZE_ALERT"
    if "operation" in step:
        payload = intent | {
            "sequence": step["sequence"], "quantity": step["params"]["quantity"],
            "remaining_short": position["position"],
        }
        return venue.execute_once(factory, owner, payload, step["operation"], qualify=qualify)
    return action


def run_cycle(factory, owner, venue, *, clock, enabled, input_at, restore, qualify, status, wallet=None):
    """Use durable claims before considering a new, live hourly signal."""
    now = clock()
    with factory() as db:
        existing = tuple(ledger(db, owner).values())
    from .s2_cancel_receipt import pair, reconcile
    canceled = pair(existing, owner)
    if canceled:
        # Both legs were acknowledged. Query only; never execute another
        # cancellation, restore a signal or use this tick to admit an entry.
        try:
            reconcile(venue, factory, owner, canceled)
        except NativeReadError as exc:
            return status("S2_LOOKUP_" + exc.reason)
        except (OSError, LookupError, ArithmeticError, ValueError, TypeError, RuntimeError, AttributeError):
            return status("QUERY_ONLY_ALERT")
        return status("ZERO_FILL")
    # A native ACK is not a credit. Never restore it through a position reader.
    pending = [r for r in existing if r["action"] in FLOW and r["state"] not in FINAL]
    if pending and all(r["state"] in FINAL or r["action"] in FLOW for r in existing):
        if len(pending) != 1 or not callable(getattr(wallet, "reconcile", None)):
            return status("QUERY_ONLY_ALERT")
        return status(wallet.reconcile(owner, pending[0]))
    unresolved = [row for row in existing if row["state"] == "CLAIMED"]
    missing = []
    for row in unresolved:
        try:
            restore(row)
        except NativeReadError as exc:
            status("S2_LOOKUP_" + exc.reason)
            if row["action"]=="STOP" and exc.reason=="ALGO_ABSENT":
                missing.append(row)
        except (OSError, ValueError, TypeError, ArithmeticError, KeyError):
            status("QUERY_ONLY_ALERT")
    cash_samples = {row["intent"]["sample_id"] for row in unresolved if row["action"] in FLOW}
    pending_orders = [row for row in unresolved if row["action"] not in FLOW]
    order_samples = {row["intent"]["sample_id"] for row in pending_orders}
    blocked_protection = set()
    if pending_orders:
        with factory() as db:
            after_query = ledger(db, owner)
        blocked_protection = {
            row["intent"]["sample_id"] for row in pending_orders
            if after_query[row["key"]]["state"] == "CLAIMED"
        }
    occupied = [row for row in existing if row["action"] == "ENTRY" and row["state"] not in FINAL]
    new_risk_blocked = False
    for row in occupied:
        sample = row["intent"]["sample_id"]
        # Exchange order effects may have changed the position or its protection.
        if sample in order_samples:
            if sample in blocked_protection and row["state"] != "CLAIMED":
                status("S2_PROTECTION_RECONCILIATION_BLOCKED")
            continue
        try:
            facts = restore(row)
            if (callable(getattr(status, "confirmed_position", None))
                    and number(facts["position"]["position"]) > 0):
                status.confirmed_position(row["intent"]["asset"])
            state = service_existing(
                factory, owner, row, venue, facts, now=clock(), entries_enabled=enabled,
                qualify=qualify, wallet=wallet, status=status, protection_only=sample in cash_samples,
            )
        except (OSError, ValueError, TypeError, ArithmeticError, KeyError) as exc:
            state = "QUERY_ONLY_ALERT"
            # Only the protection reader's terminal-history request can enter
            # this second read. Never turn a timeout into a release or a retry.
            if (str(exc)=="S2_RESTORE_PROTECTION_TRIGGERED" and "shared_release" in row["intent"]
                    and callable(getattr(wallet,"reconcile_flat",None))):
                try:
                    wallet.reconcile_flat(owner,row)
                    state = "RECONCILE_BEFORE_NEW_RISK"
                except (OSError, ValueError, TypeError, ArithmeticError, LookupError, RuntimeError):
                    status("S2_PROTECTION_RECONCILIATION_BLOCKED")
        if state == "PROTECTED" and callable(getattr(status, "covered", None)):
            status.covered(row["intent"]["asset"])
        if (state in {"QUERY_ONLY_ALERT","RECONCILE_ALERT"}
                and any(r["action"] in {"STOP","TAKE"} and r["intent"]["sample_id"] == sample
                        and r["state"] not in FINAL for r in existing)):
            status("S2_PROTECTION_RECONCILIATION_BLOCKED")
        status(state)
        new_risk_blocked |= state not in {"PROTECTED", "WORKING"}
    # Service other owned positions before supplementary account reads.
    for row in missing:
        if (callable(getattr(venue,"protection_review",None))
                and callable(getattr(status,"exposure_receipt",None))):
            try:
                cut = venue.protection_review(factory, owner, row)
                if cut is not None:
                    status.exposure_receipt(row["key"],cut)
            except NativeReadError as error:
                status("S2_LOOKUP_"+error.reason)
            except (OSError, ArithmeticError, ValueError, TypeError, LookupError, RuntimeError):
                status("QUERY_ONLY_ALERT")
    if unresolved or new_risk_blocked or pending:
        return status("RECONCILE_BEFORE_NEW_RISK")
    # Recovery, cancellation and protection above always precede the operational overlay.
    from .quant_ops import accepts
    if enabled is not True or not accepts(owner[0], "astar_entry"):
        return status("PAUSED_RECOVERY_ONLY")
    decision = now // HOUR * HOUR
    if not decision + 180_000 <= now < decision + 240_000:
        return status("OUTSIDE_ENTRY_WINDOW")
    batch = input_at(decision, now)
    if batch is None:
        return status("S2_SOURCE_OR_LEDGER_UNAVAILABLE")
    plans, book = batch
    plans = list(plans)
    if any(plan.decision != decision for plan in plans):
        return status("S2_CLOCK_MISMATCH")
    advance = getattr(type(wallet), "advance", None)
    if callable(advance) and not occupied:
        result = wallet.advance(owner, decision, plans, book)
        if result is not None:
            return status(result)
    state, preview = prepare_batch(factory, owner, plans, now=clock(), **book)
    if book["authority"].get("funding_mode") == MANUAL_PREFUND and state in {"M6_PRIORITY", "PREVIEW_ONLY"}:
        gap = book["m6_gap"]
        if gap is None or book["m6_pending"] is not False:
            status("S2_PREFUND_M6_GAP_UNKNOWN")
        elif not number(gap):
            status("S2_PREFUND_M6_PRIORITY_CLEAR")
        elif state == "M6_PRIORITY" and not occupied and not book["occupied"]:
            idle = number((book.get("owner_evidence") or {}).get("m6_idle_returnable", "0"))
            amount = min(number(gap), idle)
            if amount:
                status(("S2_PREFUND_M6_MANUAL_REVIEW", format(amount, "f")))
    if state != "PREVIEW_ONLY":
        return status(state)
    for intent in preview:
        if intent["reason"] != "PLANNED":
            continue
        if wallet is None:
            return status("S2_WALLET_OWNER_UNAVAILABLE")
        received = wallet.observe(owner, intent)
        action, amount = wallet_plan(owner, intent, received, now=clock())
        if action != "FUNDS_READY":
            if (intent.get("funding_mode") != MANUAL_PREFUND and action in {"REDEEM", "SPOT_TO_UM"}
                    and qualify(owner, intent, action, clock()) is True):
                payload = intent | {"wallet_digest": fingerprint(received)}
                return status(wallet.execute_once(owner, payload, action, amount))
            return status(action)
        intent.update(quantity=intent["qty"], remaining_short="0",
                      wallet_digest=fingerprint(received))
        if qualify(owner, intent, "ENTRY", clock()) is not True:
            return status("S2_FUNDING_OR_EXECUTION_UNQUALIFIED")
        return status(venue.execute_once(factory, owner, intent, "ENTRY", qualify=qualify))
    return status("NO_QUALIFIED_ENTRY")


def wallet_plan(owner, intent, receipt, *, now, returning=False):
    """Plan one leg at a time. Do not net an estimated or pending credit."""
    if (receipt is None or receipt["owner"] != owner or receipt["authority"] != intent["authority"]
            or receipt["sample_id"] != intent["sample_id"] or receipt["asset"] != "USDT"
            or not 0 <= now - receipt["observed"] <= FUNDING_WINDOW_MS or receipt["settled"] is not True
            or receipt["m6_gap"] is None or receipt["m6_pending"] is not False
            or receipt["inflight"] is not False):
        return "S2_WALLET_UNQUALIFIED", "0"
    if intent.get("funding_mode") == MANUAL_PREFUND:
        if returning:
            return ("PREFUND_RETAINED" if receipt.get("flat_reconciled") is True else "WAIT_RECONCILIATION"), "0"
        if (receipt.get("funding_mode") != MANUAL_PREFUND or m6_priority(now, receipt["m6_gap"], receipt["m6_pending"])
                or not intent["ready"] <= now < min(receipt["authority_expires"], intent["expiry"], intent["ready"] + 60_000)
                or number(receipt["owned_free_um"]) < number(intent["reserve"], positive=True)):
            return "S2_PREFUND_WALLET_UNQUALIFIED", "0"
        return "FUNDS_READY", "0"
    if returning:
        # A different qualified strategy's free UM balance is not returnable.
        if receipt["flat_reconciled"] is not True:
            return "WAIT_RECONCILIATION", "0"
        amount = min(number(receipt["owned_free_um"]), number(receipt["transfer_cap"]))
        if number(receipt["m6_gap"]):
            amount = min(amount, number(receipt["m6_gap"]))
        if not amount or amount % number(".00000001"):
            return "S2_RETURN_NOT_EXECUTABLE", "0"
        return "UM_TO_SPOT", format(amount, "f")
    return funding_step(
        intent, um_available=receipt["owned_free_um"], spot_available=receipt["owned_free_spot"],
        owner_redeemable=receipt["owned_earn"], quota=receipt["redeem_quota"], cap=receipt["transfer_cap"],
        wallet_fresh=True, m6_block=bool(number(receipt["m6_gap"])), guard=True,
        expires=receipt["authority_expires"], now=now,
    )


def report_state(state, health=None):
    """Project the stable event to the existing 4.0 consumer without order data."""
    details = {}
    if isinstance(state, tuple) and state[0] == "S2_PREFUND_M6_MANUAL_REVIEW":
        state, amount = state
        details["returnable_usdt"] = amount
    alerts = {
        "PAUSED_RECOVERY_ONLY": ("PAUSED", "INFO"),
        "HALT_AND_ALERT": ("FACTS_UNQUALIFIED", "ERROR"),
        "QUERY_ONLY_ALERT": ("RESULT_UNKNOWN", "ERROR"),
        "RECONCILE_BEFORE_NEW_RISK": ("RECONCILIATION_REQUIRED", "WARNING"),
        "S2_PROTECTION_RECONCILIATION_BLOCKED": ("PROTECTION_RECONCILIATION_BLOCKED", "ERROR"),
        "M6_PRIORITY": ("M6_PRIORITY", "WARNING"),
        "S2_PREFUND_M6_MANUAL_REVIEW": ("PREFUND_M6_MANUAL_REVIEW", "WARNING"),
        "S2_PREFUND_M6_GAP_UNKNOWN": ("PREFUND_M6_GAP_UNKNOWN", "WARNING"),
        "S2_PREFUND_CLOSE_EVIDENCE_REQUIRED": ("PREFUND_CLOSE_EVIDENCE_REQUIRED", "WARNING"),
        "S2_PREFUND_WALLET_UNQUALIFIED": ("PREFUND_WALLET_UNQUALIFIED", "WARNING"),
        "S2_PROTECTION_RESIZE_ALERT": ("PROTECTION_RESIZE_REQUIRED", "ERROR"),
        "S2_RUNTIME_BLOCKED_RECONCILIATION_REQUIRED": ("RUNTIME_FAILURE", "ERROR"),
        "EMERGENCY_CLOSE_ALERT": ("PROTECTION_FAILURE", "ERROR"),
        "S2_HOST_CONNECTION_UNQUALIFIED": ("CONNECTION_UNQUALIFIED", "ERROR"),
        "S2_CURRENT_CASE_REQUIRED": ("ENTRY_GATE_BLOCKED", "ERROR"),
        "S2_HOST_BINDING_UNAVAILABLE": ("HOST_BINDING_UNAVAILABLE", "ERROR"),
        "S2_SOURCE_OR_LEDGER_UNAVAILABLE": ("QUALIFIED_INPUT_UNAVAILABLE", "WARNING"),
    }
    if isinstance(state, str) and state.startswith("S2_LOOKUP_"):
        from .s2_entry_recovery import QUERY_CODES
        if state[10:] in QUERY_CODES:
            alerts[state] = ("LOOKUP_"+state[10:], "ERROR")
    if state == "S2_ENTRY_REJECTED":
        alerts[state] = ("ENTRY_REJECTED","ERROR")
    if state in alerts:
        code, severity = alerts[state]
        logger.log(getattr(logging, severity), "component=s2_usdm code=%s", code)
        if health is None:
            # Local observation only. Host registration still requires an explicit receiver.
            from .s2_health_receipt import local_health
            health = local_health
        try:
            health({"component": "s2_usdm", "code": code, "severity": severity, **details})
        except (OSError, ValueError, RuntimeError):
            logger.error("S2_HEALTH_DELIVERY_FAILED code=%s", code)
    return state


def register_scheduler(scheduler, tick, *, enabled=False, health=None):
    """Register only with an explicitly bound private runtime; nothing is auto-loaded."""
    if enabled is not True:
        return False

    notified = False

    def status(state):
        nonlocal notified
        if state == "S2_PREFUND_M6_PRIORITY_CLEAR":
            notified = False
        elif isinstance(state, tuple) and state[0] == "S2_PREFUND_M6_MANUAL_REVIEW":
            if notified:
                return state[0]

            def accepted(event):
                nonlocal notified
                health(event)
                notified = True

            return report_state(state, accepted if health is not None else None)
        return report_state(state, health)

    if callable(getattr(health,"confirmed_position",None)):
        status.confirmed_position = health.confirmed_position

    if callable(getattr(health,"covered",None)):
        status.covered = health.covered
    if callable(getattr(health,"exposure_receipt",None)):
        status.exposure_receipt = health.exposure_receipt

    def guarded_tick():
        from .s2_owner_notice import CHANNEL
        handle = CHANNEL.set(getattr(health,"fill_notes",None))
        try:
            result = tick(status=status)
        except (OSError, ValueError, TypeError, ArithmeticError, KeyError):
            result = status("S2_RUNTIME_BLOCKED_RECONCILIATION_REQUIRED")
        finally:
            CHANNEL.reset(handle)
        if callable(getattr(health, "completed", None)):
            try:
                health.completed(result)
            except Exception:
                logger.error("S2_HEALTH_SNAPSHOT_UNAVAILABLE")

    scheduler.add_job(
        guarded_tick, "cron", id="s2_usdm_qualification", second="5,20,35,50", timezone="UTC",
        max_instances=1, coalesce=True, misfire_grace_time=2, replace_existing=True,
    )
    return True


def register_host_scheduler(scheduler, runtime):
    """Require both private execution and an existing alert consumer at host startup."""
    tick = getattr(runtime, "tick", None)
    health = getattr(runtime, "health", None)
    if not callable(tick) or not callable(health):
        report_state("S2_HOST_BINDING_UNAVAILABLE")
        return False
    return register_scheduler(scheduler, tick, enabled=True, health=health)
