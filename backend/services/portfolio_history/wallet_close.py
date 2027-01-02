"""Bounded acquisition of *activity*, not a replacement after-midnight balance."""

from datetime import datetime
import os

from .daily_state import BJT, enabled
from .weekly_returns import DAY
from .spot_wallet_archive import archive, read_wallet_window


def close_wallet(database, contract, folder, pid, cutoff):
    """A normal 22:00 sweep can close only the preceding Beijing day.

    Use the existing credential, enrollment, terminal paging and no-overwrite
    evidence publisher once the window is closed. No holdings publication.
    """
    from backend.services.action.ownership import portfolio_scope
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot
    from services.broker_sync.binance.client import configuration, BinanceReadonlyClient, verify_spot_identity
    from sqlalchemy.orm import Session
    from .weekly_returns import bound_books
    from .um_income_archive import needed, collect, publish

    if datetime.now(BJT).date() != cutoff or not enabled(database, contract):
        return "OUTSIDE_ACTIVE_SCOPE"
    with readonly_snapshot(database, contract) as conn, Session(
            bind=conn, autoflush=False, join_transaction_mode="rollback_only") as session:
        if portfolio_scope(session) != pid or "binance" not in {
                name.strip() for name in os.getenv("WEALTHPILOT_ENABLED_SYNC_BROKERS", "").split(",")}:
            return "DISABLED"
        account = bound_books(session, pid, folder).get("BINANCE_SPOT")
        ledger_missing = bool(account and needed(session, folder, account, cutoff))
    if not account:
        return "UNBOUND"
    native, book = account
    covered = read_wallet_window(folder, book, cutoff - DAY, cutoff)
    if covered and not ledger_missing:
        return "ALREADY_COVERED"
    config = configuration()
    if config.account_id != native:
        return "OWNER_CONFLICT"
    client = BinanceReadonlyClient(config, attempts=1)
    client.server_time()
    verify_spot_identity(client.get("/api/v3/account", {"omitZeroBalances": "false"}), native)
    if not covered:
        archive(folder, book, client, end=cutoff)
    if ledger_missing:
        publish(folder, book, native, cutoff, collect(client, book, cutoff))
    return "CLOSED" if read_wallet_window(folder, book, cutoff - DAY, cutoff) else "NO_TERMINAL_EVIDENCE"
