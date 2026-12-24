"""Compose S2's private scheduler from explicitly bound Owner services."""
from types import SimpleNamespace

from .s2_execution import FLOW
from .s2_owner_inputs import bind_entry_reader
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

    def restore(row):
        now = clock()
        if connection_ready(owner, now) is not True:
            raise ValueError("S2_HOST_CONNECTION_UNQUALIFIED")
        if row["state"] != "CLAIMED":
            return position_read(owner, row, now)
        if row["action"] not in FLOW:
            return venue.recover_claim(factory, owner, row["key"])
        if not callable(recover_cash):
            raise ValueError("S2_CASH_RECOVERY_UNAVAILABLE")
        return recover_cash(owner, row, now)

    def allowed(account_scope, intent, action, now):
        return connection_ready(account_scope, now) is True and qualify(account_scope, intent, action, now) is True

    def tick(*, status):
        now = clock()
        if connection_ready(owner, now) is not True:
            return status("S2_HOST_CONNECTION_UNQUALIFIED")
        return run_cycle(
            factory, owner, venue, clock=clock, enabled=entries_enabled(owner, now) is True,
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
