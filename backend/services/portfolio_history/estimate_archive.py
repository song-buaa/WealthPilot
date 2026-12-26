"""Append verified observations after a normal successful sync, never on an MCP read."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import tempfile

from .broker_reference import NEW_YORK, SALE_FEES, SYMBOL, _instant, _ledger_day, _read
from .period_estimates import owner_digest, Daily, Evidence, load, location
from .period_performance_contracts import BrokerReference
from .sources import dumps, number


def publish(folder, book):
    """Replace one private reference atomically. Validate before touching the previous copy."""
    payload = Evidence.model_validate_json(book.model_dump_json()).model_dump_json()
    data = dumps({"payload": payload, "sha256": sha256(payload.encode()).hexdigest()})
    _replace(location(folder, book.source), data)


def _replace(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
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


def refresh(session, source, account, provider, *, archived_reference_only=False):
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
            try:
                analytics = provider.get_analytics_asset(account=account, start_date=start.isoformat(),
                                                         end_date=end.isoformat(), seg_type="SEC", currency="USD")
                updated = tiger_days(book, analytics, start, end)
                if updated != book:
                    publish(folder, updated)
            except Exception:
                logging.getLogger(__name__).warning("OPTIONAL_ESTIMATE_REFRESH_FAILED TIGER")
            # Late NAV does not invalidate a separate complete ledger page, or vice versa.
            try:
                _archive_tiger_ledger(folder, book, account, provider, end)
            except Exception:
                logging.getLogger(__name__).warning("TIGER_PRIOR_LEDGER_UNAVAILABLE")
            # The BJT evening observation is still on the current NY business
            # day. A prior-day ledger cannot establish its cash movements.
            try:
                _archive_tiger_current_observation(folder, book, account, provider, end + timedelta(days=1))
            except Exception:
                logging.getLogger(__name__).warning("TIGER_CURRENT_CASH_OBSERVATION_UNAVAILABLE")
            from .tiger_hsbc import refresh as refresh_tiger_hsbc
            refresh_tiger_hsbc(session, folder, book, account, provider, end)
            return
        elif source == "BINANCE_SPOT":
            from .daily_state import BJT
            from .spot_wallet_archive import archive
            archive(folder, book, provider, end=datetime.now(BJT).date())
            return
        elif source == "IBKR":
            if archived_reference_only and provider is None:
                # The configured Flex source is independent of the Gateway.
                # Preserve failed holdings status; only the existing private
                # reference book may consume a verified archive in this path.
                from services.broker_sync.snowball.performance_history import PerformanceHistory, PERFORMANCE_BUDGET_SECONDS
                session.rollback()  # release the owner lookup before I/O
                provider = PerformanceHistory(account)
                provider.fetch(budget=PERFORMANCE_BUDGET_SECONDS)
            if (not provider or not provider.report or not (provider.receipt.get("committed")
                    or archived_reference_only and provider.receipt.get("status") == "archived")):
                return
            updated = flex_days(book, provider.report.body, account)
        else:
            return
        if updated != book:
            publish(folder, updated)
    except Exception:
        # The holdings transaction is already committed. Never retry it over a reference failure.
        logging.getLogger(__name__).warning("OPTIONAL_ESTIMATE_REFRESH_FAILED %s", source)


def _ledger_path(folder, digest, day):
    return Path(folder) / f"tiger-sec-{digest}-{day.isoformat()}.json"


def _check_page(rows, end):
    # An empty SDK DataFrame has no pagination evidence. Never certify zero activity.
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("TIGER_PAGE_UNVERIFIED")
    seen = set()
    for r in rows:
        key = r["id"]
        if (not isinstance(key, str) or not key.strip() or key in seen
                or r["seg_type"] != "SEC" or r["page"] != 1 or r["page_count"] != 1
                or r["item_count"] != len(rows)
                or not end - timedelta(days=13) <= _ledger_day(r["business_date"]) <= end):
            raise ValueError("TIGER_LEDGER_UNVERIFIED")
        seen.add(key)


def _archive_tiger_ledger(folder, book, account, provider, end):
    path = _ledger_path(folder, book.owner_digest, end)
    if path.exists():
        return
    frame = provider.get_fund_details(seg_types=["SEC"], account=account, start=0, limit=100,
                                      start_date=(end - timedelta(days=13)).isoformat(),
                                      end_date=end.isoformat())
    rows = frame.astype(object).where(frame.notna(), None).to_dict(orient="records")
    _check_page(rows, end)
    if any(str(r[k]) != str(account) for r in rows for k in ("account", "account_id") if k in r):
        raise ValueError("TIGER_LEDGER_ACCOUNT")
    payload = dumps(dict(owner=book.owner_digest, end=end.isoformat(), rows=rows,
                         fetched_at=datetime.now(timezone.utc).isoformat()))
    _replace(path, dumps(dict(payload=payload, sha256=sha256(payload.encode()).hexdigest())))



def _archive_tiger_current_observation(folder, book, account, provider, day):
    """A bounded current-date SEC page after the normal holdings sync.

    This is a booking-clock observation, not a closed NY day. The independent
    cash bridge checks its fetch time against the specific ending Run.
    """
    from tigeropen.common.consts import SegmentType
    from .tiger_cash_bridge import _receipt
    # An empty single-day SDK frame carries no page metadata. Reuse a known
    # activity day as an anchor in the SAME request so a complete non-empty page
    # can also establish a quiet subsequent day. Keep prior receipts immutable.
    first = day
    yesterday = day - timedelta(days=1)
    prior = _ledger_path(folder, book.owner_digest, yesterday)
    legacy = Path(folder) / f"tiger-sec-window-{book.owner_digest}-{day.isoformat()}-{day.isoformat()}.json"
    if prior.exists() and not legacy.exists():
        anchor, _ = _receipt(prior, book.owner_digest)
        if anchor["end"] != yesterday.isoformat():
            raise ValueError("TIGER_CURRENT_LEDGER_SCOPE")
        _check_page(anchor["rows"], yesterday)
        if any(str(r[k]) != str(account) for r in anchor["rows"] for k in ("account", "account_id") if k in r):
            raise ValueError("TIGER_CURRENT_LEDGER_SCOPE")
        latest = max(_ledger_day(row["business_date"]) for row in anchor["rows"])
        if latest >= day - timedelta(days=13):
            first = latest
    path = Path(folder) / f"tiger-sec-window-{book.owner_digest}-{first.isoformat()}-{day.isoformat()}.json"
    if path.exists():
        data, _ = _receipt(path, book.owner_digest)
        if data["start"] != first.isoformat() or data["end"] != day.isoformat():
            raise ValueError("TIGER_CURRENT_LEDGER_SCOPE")
        rows = data["rows"]
    else:
        frame = provider.get_fund_details(seg_types=["SEC"], account=account, start=0, limit=100,
                                          start_date=first.isoformat(), end_date=day.isoformat())
        rows = frame.astype(object).where(frame.notna(), None).to_dict(orient="records")
    _check_page(rows, day)
    if (any(not first <= _ledger_day(r["business_date"]) <= day for r in rows)
            or any(str(r[k]) != str(account) for r in rows for k in ("account", "account_id") if k in r)):
        raise ValueError("TIGER_CURRENT_LEDGER_SCOPE")
    if not path.exists():
        payload = dumps(dict(owner=book.owner_digest, start=first.isoformat(), end=day.isoformat(),
                             rows=rows, fetched_at=datetime.now(timezone.utc).isoformat()))
        _replace(path, dumps(dict(payload=payload, sha256=sha256(payload.encode()).hexdigest())))
    # Unlike transfer pairing, account cash reconciliation needs completed
    # funding even before a counterparty bank notification has arrived.
    funding_path = Path(folder) / f"tiger-funding-{book.owner_digest}-{day.isoformat()}.json"
    current_transfer = any(r["type"] in {"入金", "出金"} and _ledger_day(r["business_date"]) == day for r in rows)
    if current_transfer and not funding_path.exists():
        frame = provider.get_funding_history(seg_type=SegmentType.SEC)
        funding = frame.astype(object).where(frame.notna(), None).to_dict(orient="records")
        payload = dumps(dict(owner=book.owner_digest, day=day.isoformat(), rows=funding))
        _replace(funding_path, dumps(dict(payload=payload, sha256=sha256(payload.encode()).hexdigest())))
    # Request original executions only if the existing SEC read signals trades.
    # Limit the window to completed BJT days, retaining late bookings on the
    # next natural run. Report readers never call the provider.
    from .daily_state import BJT
    from .tiger_transactions import archive_fills
    last_closed = datetime.now(BJT).date() - timedelta(days=1)
    completed = [r for r in rows if r["type"] == "交易" and r.get("currency") == "USD"]
    days = {_instant(r["updated_at"], milliseconds=True).astimezone(BJT).date() for r in completed}
    if last_closed in days:
        archive_fills(folder, book, account, provider, completed, last_closed)


def _sale_rows(rows, digest, owner, start, end):
    for sale in rows:
        day = _ledger_day(sale["business_date"])
        match = SYMBOL.fullmatch(sale["desc"] or "")
        if (not start <= day < end or not match or sale["type"] != "交易"
                or sale["currency"] != "USD" or not sale.get("contract_name")):
            continue
        gross = Decimal(number(sale["amount"], positive=True))
        # Ledger update is a grouping key only, never the execution clock.
        batch = [r for r in rows if all(r.get(k) == sale.get(k) for k in
                 ("business_date", "contract_name", "desc", "updated_at", "currency"))]
        fees = None
        if sale.get("updated_at") and sorted(r["type"] for r in batch) == sorted(SALE_FEES | {"交易"}):
            charges = [-Decimal(number(r["amount"])) for r in batch if r["type"] in SALE_FEES]
            if min(charges) >= 0 and sum(charges) < gross:
                fees = sum(charges)
        yield dict(symbol=match[1], business_date=day.isoformat(), gross_usd=gross, fee_usd=fees,
                   source_sha256=digest, event_ref=sha256(dumps([owner, sale["id"]]).encode()).hexdigest())


def read_tiger_sales(folder, portfolio_id, account_ref, aliases, start, end, *, require_full_page=False):
    """Known USD sale credits only, [start, end). Absence is not evidence of zero."""
    if not account_ref or not 0 < (end - start).days <= 366:
        return ()
    owners = [native for (src, native), refs in aliases.items()
              if src == "TIGER" and refs == {account_ref}]
    if len(owners) != 1:
        return ()
    owner = owner_digest(portfolio_id, "TIGER", owners[0], account_ref)
    found, conflicts = {}, set()
    spanning = []
    # Each dated observation can attest to the preceding 13 days as well.
    for offset in range((end - start).days + 13):
        day = start + timedelta(days=offset)
        try:
            data = json.loads(_read(_ledger_path(folder, owner, day)))
            digest = sha256(data["payload"].encode()).hexdigest()
            if digest != data["sha256"]:
                continue
            raw = json.loads(data["payload"])
            if raw["owner"] != owner or raw["end"] != day.isoformat():
                continue
            rows = raw["rows"]
            _check_page(rows, day)
            sales = tuple(_sale_rows(rows, digest, owner, start, end))
        except (OSError, KeyError, ValueError, AttributeError, TypeError, ArithmeticError, OverflowError):
            continue
        if require_full_page and day >= end - timedelta(days=1) and day - timedelta(days=13) <= start:
            spanning.append({s["event_ref"]: s for s in sales})
        for sale in sales:
            key = sale["event_ref"]
            prior = found.setdefault(key, sale)
            if any(prior[k] != sale[k] for k in ("symbol", "business_date", "gross_usd")):
                conflicts.add(key)
            elif prior["fee_usd"] is None:
                found[key] = sale
            elif sale["fee_usd"] not in (None, prior["fee_usd"]):
                conflicts.add(key)
    if require_full_page:
        # Require one complete window attesting to all observed IDs. Never splice
        # partial pages or let a conflicting credit understate total proceeds.
        if conflicts or not spanning or spanning[-1].keys() != found.keys():
            return ()
        # Cite the first identical full observation to avoid clock-only revisions.
        for page in spanning:
            if page.keys() == found.keys():
                return tuple(page[k] for k in sorted(page))
        return ()
    return tuple(found[k] for k in sorted(found.keys() - conflicts))
