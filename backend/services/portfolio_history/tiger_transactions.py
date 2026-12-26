"""Read-only Tiger execution evidence. SEC cash entries are never fills."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re

from .broker_reference import _instant
from .daily_state import BJT
from .period_estimates import owner_digest
from .period_inputs import _opaque
from .sources import dumps, number
from .tiger_cash_bridge import _receipt


def _path(folder, owner, day):
    return Path(folder) / f"tiger-transactions-{owner}-{day.isoformat()}.json"


def _window(day):
    start = datetime.combine(day, datetime.min.time(), BJT)
    return int(start.timestamp()) * 1000, int((start + timedelta(days=1)).timestamp()) * 1000 - 1


def _executions(data, account, ref, day, digest):
    """Original execution id, milliseconds and US stock contract are required."""
    start, end = _window(day)
    queried, fetched = (datetime.fromisoformat(data[k]) for k in ("issued_at", "fetched_at"))
    rows = data["rows"]
    if (queried.utcoffset() is None or fetched.utcoffset() is None or fetched < queried
            or queried < datetime.combine(day + timedelta(days=1), datetime.min.time(), BJT)
            or (data["start_ms"], data["end_ms"]) != (start, end) or data["sec_type"] != "STK"
            or data["limit"] != 100 or not isinstance(rows, list) or not 0 < len(rows) < data["limit"]):
        raise ValueError("TIGER_TRANSACTION_SCOPE")
    seen = set()
    for row in rows:
        contract, key = row["contract"], row["id"]
        symbol = contract["symbol"]
        if (str(row["account"]) != str(account) or type(key) is not int or key <= 0 or key in seen
                or row["action"] not in ("BUY", "SELL")
                or type(row["filled_quantity_scale"]) is not int or row["filled_quantity_scale"] != 0
                or contract["currency"] != "USD" or contract["market"] != "US" or contract["sec_type"] != "STK"
                or contract.get("multiplier") not in (None, 1, "1")
                or not re.fullmatch("[A-Z][A-Z0-9.]{0,14}", symbol)
                or data["symbol"] not in (None, symbol)):
            raise ValueError("TIGER_EXECUTION_BINDING")
        seen.add(key)
        stamp = _instant(row["transaction_time"], milliseconds=True)
        units, price, gross = [number(row[k], positive=True) for k in ("filled_quantity", "filled_price", "filled_amount")]
        if (stamp.astimezone(BJT).date() != day or stamp > fetched
                or Decimal(units) * Decimal(price) != Decimal(gross)):
            raise ValueError("TIGER_EXECUTION_CONFLICT")
        event = dict(source_type="TIGER", account_ref=ref, direction=row["action"],
                     source_event_id=_opaque("TIGER", ref, str(key)),
                     event_ref=_opaque("TIGER", ref, "EXECUTION", str(key)),
                     instrument_ref=symbol + ":US", symbol=symbol + ":US", currency="USD",
                     quantity=units, price=price, multiplier="1", event_at=stamp.isoformat(),
                     business_date=day.isoformat(), date_precision="INSTANT", source_ref=digest,
                     evidence_refs=[digest])
        item = dict(broker="tiger", external_id=str(key), source_channel="tiger_transactions",
                    source_time_raw=str(row["transaction_time"]), source_timezone="UTC",
                    source_local_date=stamp.astimezone(BJT).date().isoformat(), quote_quantity=gross,
                    evidence_sources=[dict(source_sha256=digest)])
        yield event, item


def read_executions(folder, pid, aliases, start, end):
    """Narrow broker receipts can add verified fills, never period completeness."""
    if not folder or not 0 < (end-start).days <= 366:
        return []
    rows = []
    for (source, account), refs in aliases.items():
        if source != "TIGER" or len(refs) != 1:
            continue
        ref, = refs
        if sum(ref in group for (src, _), group in aliases.items() if src == source) != 1:
            continue
        owner = owner_digest(pid, source, account, ref)
        for offset in range((end-start).days):
            day = start + timedelta(days=offset)
            path = _path(folder, owner, day)
            if not path.exists():
                continue
            try:
                data, digest = _receipt(path, owner)
                rows.extend(list(_executions(data, account, ref, day, digest)))
            except (ValueError, OSError, ArithmeticError, TypeError, AttributeError, KeyError, RuntimeError):
                continue
    return rows


def archive_fills(folder, book, account, provider, ledger, day):
    """One bounded original account read only on a trade signal, never on report access."""
    if not any(row["type"] == "交易" and row["currency"] == "USD" for row in ledger):
        return
    path = _path(folder, book.owner_digest, day)
    if path.exists():
        return
    start, end = _window(day)
    issued = datetime.now(timezone.utc)
    if issued.astimezone(BJT).date() <= day:
        return
    response = provider.get_transactions(account=account, sec_type="STK", start_time=start,
                                         end_time=end, limit=100)
    if not response or len(response) >= 100:
        return
    rows = []
    for fill in response:
        record = {k: getattr(fill, k) for k in ("id", "account", "action", "filled_quantity",
                  "filled_quantity_scale", "filled_price", "filled_amount", "transaction_time")}
        record["contract"] = {k: getattr(fill.contract, k) for k in
                              ("symbol", "market", "sec_type", "currency", "multiplier")}
        rows.append(record)
    data = dict(owner=book.owner_digest, start_ms=start, end_ms=end, symbol=None, sec_type="STK",
                issued_at=issued.isoformat(), fetched_at=datetime.now(timezone.utc).isoformat(),
                limit=100, rows=rows)
    payload = dumps(data)
    digest = sha256(payload.encode()).hexdigest()
    list(_executions(data, account, book.account_ref, day, digest))
    from .estimate_archive import _replace
    _replace(path, dumps(dict(payload=payload, sha256=digest)))
