"""A single missing post-observation SEC page, never a new holdings observation."""
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import tempfile

from .broker_reference import NEW_YORK, _instant, _ledger_day
from .daily_state import BJT, enabled
from .sources import dumps
from .tiger_cash_bridge import _coverage, _validate_page
from .weekly_returns import DAY, boundary


def _scope(session, connection, folder, pid, cutoff):
    from .boundary_selection import select
    from .decision_snapshot import broker_observation
    from .period_inputs import _account_aliases, _boundary_rows
    from .weekly_returns import bound_books

    owner = bound_books(session, pid, folder).get("TIGER")
    if not owner:
        return None
    native, book = owner
    aliases = _account_aliases(session, pid)
    if any(refs != {book.account_ref} or key != native for (broker, key), refs in aliases.items()
           if broker == "TIGER" and book.account_ref in refs):
        return None
    limits = []
    for record, day in zip(_boundary_rows(connection, pid, cutoff-DAY, cutoff), (cutoff-DAY, cutoff)):
        if not record:
            return None
        selected, _ = select(folder, pid, day, record, {"TIGER": owner})
        observation = broker_observation(session, pid, "TIGER", owner, selected.get("TIGER", record), day)
        if not observation:
            return None
        at = datetime.fromisoformat(observation.observed_at)
        if at.tzinfo is not None:
            at = at.astimezone(timezone.utc)
        else:
            at = at.replace(tzinfo=timezone.utc)
        if not boundary(day)-DAY/2 <= at < boundary(day):
            return None
        limits.append(at)
    return native, book, *limits


def _publish(path, receipt):
    # Do not reuse the ordinary current-session filename. Its original page
    # is independent evidence and must never be advanced by moving a clock.
    payload = dumps(receipt)
    secured = dumps(dict(payload=payload, sha256=sha256(payload.encode()).hexdigest()))
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            stream.write(secured)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _supplement(folder, native, book, opening, closing, cutoff, provider, *, clock):
    """One terminal SEC page for the same signed account, or no new evidence."""
    first = min(opening.astimezone(z).date() for z in (BJT, NEW_YORK))
    last = max(closing.astimezone(z).date() for z in (BJT, NEW_YORK))
    if (last != cutoff-DAY or not boundary(cutoff-DAY)-DAY/2 <= opening < boundary(cutoff-DAY)
            or not boundary(last)+DAY/2 <= closing < boundary(cutoff)):
        return "INVALID_WINDOW"
    owner = book.owner_digest
    required = {first+offset*DAY for offset in range((last-first).days+1)}
    covered, known, _ = _coverage(folder, owner, native, required, closing)
    if covered == required:
        return "ALREADY_COVERED"
    if required-covered != {last}:
        return "NO_BOUND_PRIOR_ACTIVITY"
    if not known:
        # A quiet opening day can hide the last positive anchor. Search only
        # the existing account's original 14-day SEC limit. The wider set
        # validates overlap; it never widens the return interval.
        required = {last - offset*DAY for offset in range(14)}
        covered, known, _ = _coverage(folder, owner, native, required, closing)
    if not known:
        return "NO_BOUND_PRIOR_ACTIVITY"
    path = Path(folder) / f"tiger-sec-close-{owner}-{cutoff.isoformat()}.json"
    if path.exists() or path.is_symlink():
        return "CLOSE_CONFLICT"
    # The SDK returns no pagination metadata on an empty frame. Include a
    # previously signed transaction in the same bounded request; never infer
    # zero activity merely from an empty response.
    anchor = max(_ledger_day(r["business_date"]) for r, _ in known.values())
    required = {day for day in required if day >= anchor}
    if required - covered != {last}:
        return "NO_BOUND_PRIOR_ACTIVITY"
    issued = clock()
    if not boundary(cutoff) <= issued < boundary(cutoff)+DAY/4:
        return "OUTSIDE_ACTIVE_SCOPE"
    client = provider()
    frame = client.get_fund_details(seg_types=["SEC"], account=native, start=0, limit=100,
                                    start_date=anchor.isoformat(), end_date=last.isoformat())
    fetched = clock()
    rows = frame.astype(object).where(frame.notna(), None).to_dict(orient="records")
    _validate_page(rows, anchor, last)
    if (not issued <= fetched < boundary(cutoff)+DAY/4
            or any(_instant(r["updated_at"], milliseconds=True) > fetched for r in rows)):
        return "INVALID_SOURCE_CLOCK"
    data = dict(owner=owner, start=anchor.isoformat(), end=last.isoformat(), issued_at=issued.isoformat(),
                fetched_at=fetched.isoformat(), rows=rows)
    complete, _, _ = _coverage(folder, owner, native, required, closing, candidate=(path, data))
    if complete != required:
        return "INCOMPLETE"
    _publish(path, data)
    return "CLOSED"


def close_tiger(database, contract, folder, pid, cutoff):
    """Only the existing scheduled decision job may close a recently ended window."""
    from backend.services.action.ownership import portfolio_scope
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot
    from services.broker_sync.tiger.sync_service import TigerSyncService
    from sqlalchemy.orm import Session

    if (Path(contract).resolve().parent != Path(folder).resolve(strict=True)
            or datetime.now(BJT).date() != cutoff or not enabled(database, contract)):
        return "OUTSIDE_ACTIVE_SCOPE"
    # Same Tiger gate as the existing cron. Unlike Spot this source has
    # no separate wallet opt-in. Binding + service account + two successful
    # pre-cutoff observations are required before any SDK call.
    with readonly_snapshot(database, contract) as conn, Session(
            bind=conn, autoflush=False, join_transaction_mode="rollback_only") as session:
        if portfolio_scope(session) != pid:
            return "OWNER_CONFLICT"
        scope = _scope(session, conn, folder, pid, cutoff)
    if not scope:
        return "UNBOUND"
    native, book, opening, closing = scope
    service = TigerSyncService()
    if not native or service.account_id != native:
        return "OWNER_CONFLICT"
    return _supplement(folder, native, book, opening, closing, cutoff,
                       service._ensure_trade_client, clock=lambda: datetime.now(timezone.utc))
