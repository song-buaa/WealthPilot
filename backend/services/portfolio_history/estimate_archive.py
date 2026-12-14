"""Append verified observations after a normal successful sync, never on an MCP read."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import logging
import os
from pathlib import Path
import tempfile

from .broker_reference import NEW_YORK, _instant
from .period_estimates import owner_digest, Daily, Evidence, load, location
from .period_performance_contracts import BrokerReference
from .sources import dumps, number


def publish(folder, book):
    """Replace one private reference atomically. Validate before touching the previous copy."""
    payload = Evidence.model_validate_json(book.model_dump_json()).model_dump_json()
    data = dumps({"payload": payload, "sha256": sha256(payload.encode()).hexdigest()})
    fd, temp = tempfile.mkstemp(dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, location(folder, book.source))
    finally:
        Path(temp).unlink(missing_ok=True)


def merge_days(book, rows, native=None):
    days = {r.day: r for r in book.daily}
    for row in rows:
        prev = days.setdefault(row.day, row)
        if (prev.nav, prev.flow) != (row.nav, row.flow):
            raise ValueError("DAILY_VALUE_CONFLICT")
    refs = list(book.native)
    if native is not None:
        refs = [r for r in refs if (r.start_date, r.end_date_inclusive) !=
                (native.start_date, native.end_date_inclusive)]
        refs.append(native)
    return book.model_copy(update={"daily": tuple(days[d] for d in sorted(days)), "native": tuple(refs)})


def tiger_days(book, analytics, start, end):
    sha = sha256(dumps(analytics).encode()).hexdigest()
    rows = []
    for item in analytics["history"]:
        day = _instant(item["date"], milliseconds=True).astimezone(NEW_YORK).date()
        if day != start + timedelta(days=len(rows)):
            raise ValueError("TIGER_DAILY_GAP")
        incoming, outgoing = (Decimal(number(item[k])) for k in ("deposit", "withdrawal"))
        if incoming < 0 or outgoing > 0:
            raise ValueError("TIGER_FLOW_SIGN")
        rows.append(Daily(day=day, nav=number(item["asset"]), flow=incoming + outgoing, sha=sha))
    if not rows or rows[-1].day != end:
        raise ValueError("TIGER_END_MISSING")
    summary = analytics["summary"]
    native = BrokerReference(source="TIGER", account_ref=book.account_ref, currency="USD",
                             start_date=start, end_date_inclusive=end, report_timezone="America/New_York",
                             source_sha256=(sha,), **{k: number(summary[k]) for k in
                                                      ("pnl", "pnl_percentage", "annualized_return")})
    return merge_days(book, rows, native)


def flex_days(book, data, account):
    from services.broker_sync.snowball.flex_client import parse_xml
    rows = []
    digest = sha256(data).hexdigest()
    for statement in parse_xml(data).findall("FlexStatements/FlexStatement"):
        if statement.get("accountId") != account:
            raise ValueError("FLEX_ACCOUNT_MISMATCH")
        change, = statement.findall("ChangeInNAV")
        day = date.fromisoformat(change.attrib["toDate"])
        if (change.get("currency") != "USD" or change.get("fromDate") != change.get("toDate")
                or statement.get("toDate") != change.get("toDate")
                or statement.findall("Transfers/*") or statement.findall("TradeTransfers/*")):
            raise ValueError("FLEX_DAY_UNVERIFIED")
        rows.append(Daily(day=day, nav=number(change.attrib["endingValue"]),
                          flow=number(change.attrib["depositsWithdrawals"]), sha=digest))
    return merge_days(book, rows)


def refresh(session, source, account, provider):
    """Optional side effect only for an enrolled, bound, scheduled production run."""
    try:
        db = os.getenv("WEALTHPILOT_DB_PATH")
        pid = session.info.get("portfolio_id")
        if not pid or not db:
            return
        from app import database
        engine = session.get_bind()
        # The production shared SQLite creator uses sqlite:// without a URL path.
        bound = engine.url.database or (database.DB_PATH if engine is database._engine else None)
        if not bound or Path(db).resolve() != Path(bound).resolve():
            return
        folder = Path(db).resolve().parents[1] / "config"
        if not location(folder, source).is_file():
            return
        from .period_inputs import _account_aliases
        book = load(folder, source)
        refs = _account_aliases(session, pid).get((source, account))
        if (book.source != source or book.portfolio_id != pid
                or refs != {book.account_ref}
                or book.owner_digest != owner_digest(pid, source, account, book.account_ref)):
            return
        if source == "TIGER":
            end = datetime.now(NEW_YORK).date() - timedelta(days=1)
            start = end.replace(day=1) - timedelta(days=1)
            analytics = provider.get_analytics_asset(account=account, start_date=start.isoformat(),
                                                     end_date=end.isoformat(), seg_type="SEC", currency="USD")
            updated = tiger_days(book, analytics, start, end)
        elif source == "IBKR" and provider and provider.receipt.get("committed") and provider.report:
            updated = flex_days(book, provider.report.body, account)
        else:
            return
        if updated != book:
            publish(folder, updated)
    except Exception:
        # The holdings transaction is already committed. Never retry it over a reference failure.
        logging.getLogger(__name__).warning("OPTIONAL_ESTIMATE_REFRESH_FAILED %s", source)
