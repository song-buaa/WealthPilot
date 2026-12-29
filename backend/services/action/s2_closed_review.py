"""Read current gates on the existing observation clock. No venue object, key or journal writes."""
from sqlalchemy.exc import SQLAlchemyError

from . import s2_execution
from .s2_principal_only import cash_pending
from .s2_allocation import bind_dynamic_readers
from .s2_astar import HOUR
from .s2_owner_inputs import FUNDING_WINDOW_MS, bind_entry_reader
from .s2_runtime import m6_priority
from .s2_protection_read import protection_state
from .spot_sizing import number
from .s2_scheduler import report_state


def existing_risk(factory, owner, position_read, clock):
    """A claimed response is query-only, never infer protection from a flat-book projection."""
    with factory() as session, session.no_autoflush:
        rows = list(s2_execution.ledger(session, owner).values())
        if not any(r["state"] not in s2_execution.FINAL for r in rows):
            return "M6_PRIORITY" if cash_pending(session, owner, manual=True) else None
    # Hold no SQL transaction across the private read. Never release a slot in this projection.
    try:
        return protection_state(owner, rows, position_read, clock)
    except (OSError, LookupError, ValueError, ArithmeticError, AttributeError, TypeError, RuntimeError):
        return "S2_PROTECTION_RECONCILIATION_BLOCKED"


def review(factory, owner, readers, *, clock, decision, read_once=None, position_read=None, health=None):
    """Return a diagnostic code only. A missing upstream service is not a flat account."""
    def blocked(reason, event):
        report_state(event, health)
        return reason

    try:
        if (type(owner) is not list or len(owner) != 2 or type(owner[0]) is not int
                or owner[0] <= 0 or type(owner[1]) is not str or not owner[1].strip()):
            return blocked("OWNER_UNKNOWN", "S2_HOST_BINDING_UNAVAILABLE")
        pending = existing_risk(factory, owner, position_read, clock)
        if pending is not None:
            return report_state(pending, health)
        if not callable(read_once):
            return blocked("NATIVE_UNBOUND", "S2_HOST_BINDING_UNAVAILABLE")
        now = clock()
        if not decision + 180_000 <= now < decision + 240_000:
            return blocked("HOUR_EXPIRED", "S2_SOURCE_OR_LEDGER_UNAVAILABLE")
        scoped = owner.copy()
        bound = bind_dynamic_readers(factory, scoped, clock=clock, read_once=read_once)
        source_at = []

        def native_read(scope, authority):
            receipt = bound["native_read"](scope, authority)
            source_at.append(receipt["observed_at"])
            return receipt

        read = bind_entry_reader(owner.copy(), clock=clock, authority_read=readers.authority_read,
                                 native_read=native_read, allocation_read=bound["allocation_read"],
                                 signal_read=readers.signal_read)
        result = read(decision, now)
        done = clock()
        if (result is None or len(source_at) != 1 or not now <= done < decision + 240_000
                or not 0 <= done - source_at[0] <= FUNDING_WINDOW_MS or owner != scoped
                or decision != done // HOUR * HOUR):
            return blocked("INPUT_UNKNOWN", "S2_SOURCE_OR_LEDGER_UNAVAILABLE")
        _, book = result
        if (book["m6_pending"] is not False or m6_priority(done, book["m6_gap"], book["m6_pending"])):
            return report_state("M6_PRIORITY", health)
        if not number(book["eligible_cash"]):
            return blocked("NO_SETTLED_CASH", "S2_PREFUND_WALLET_UNQUALIFIED")
        # No position/recovery writer or signature is reachable even with a complete owner book.
        return "READ_ONLY_BOOK"
    except (OSError, LookupError, ValueError, ArithmeticError, AttributeError, TypeError, RuntimeError, SQLAlchemyError):
        return blocked("INPUT_UNKNOWN", "S2_SOURCE_OR_LEDGER_UNAVAILABLE")


def compose_source(factory, owner, readers, *, clock, history_client, coverage_read, current, quant_read=None):
    """Join trusted private services. No implicit account, network retry or permissive risk default."""
    from .s2_allocation import bind_risk_read
    from .s2_native_source import bind_read_once
    from .m6_capital import _opening

    if not callable(coverage_read) or not callable(current):
        raise ValueError("S2_PRIVATE_READERS_REQUIRED")
    with factory() as session, session.no_autoflush:
        opening = _opening(session, *owner)
        if not opening:
            raise ValueError("S2_PRIOR_OPENING_REQUIRED")
        opening_at = opening["event"]["effective_at"]
    risk_read = bind_risk_read(factory, owner.copy(), clock=clock, current=current)
    return bind_read_once(owner.copy(), clock=clock, authority_read=readers.authority_read,
                          opening_at=opening_at, history_client=history_client,
                          coverage_read=coverage_read, risk_read=risk_read, quant_read=quant_read)
