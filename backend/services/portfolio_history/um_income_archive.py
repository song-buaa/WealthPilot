"""Owner-bound USD-M activity under the existing registered-wallet archive.

The account ledger is the accounting source. Fills corroborate, never add to,
settled amounts. This module has no order, ledger-write or balance-write API.
"""
import base64
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

from backend.services.broker_sync.binance.client import UM_INCOME, UM_TRADES, verify_spot_identity
from backend.services.broker_sync.binance.flexible_evidence import _check_body
from .broker_reference import _read
from .daily_state import _instant, boundary
from .period_estimates import owner_digest
from .sources import dumps

IDENTITY = "/api/v3/account"
MAX_SYMBOLS = 12


def require(ok):
    if not ok:
        raise ValueError("BINANCE_UM_HISTORY_UNVERIFIED")


def _path(folder, book, end):
    return Path(folder) / f"binance-um-income-{book.owner_digest}-{end.isoformat()}.json"


def _symbols(rows):
    require(isinstance(rows, list) and len(rows) < 1000 and all(type(r) is dict for r in rows))
    symbols = sorted({x["symbol"] for x in rows if x["incomeType"] in ("REALIZED_PNL", "COMMISSION")})
    from backend.services.broker_sync.binance.client import valid_um_symbol
    require(len(symbols) <= MAX_SYMBOLS and all(valid_um_symbol(s) for s in symbols))
    return symbols


def collect(client, book, end):
    """Closed observations only. Fail on a full page instead of truncating."""
    require(client.owner_verified and book.source == "BINANCE_SPOT" and book.owner_digest ==
            owner_digest(book.portfolio_id, book.source, client.config.account_id, book.account_ref))
    lower = int(boundary(end - timedelta(days=6)).timestamp()) * 1000
    upper = int(boundary(end).timestamp()) * 1000 - 1
    require(upper < client.exchange_time_ms())
    query = dict(startTime=lower, endTime=upper, limit=1000)
    pages = []
    send = client.transport

    def fetch(route, params):
        def observe(path, signed_query, headers):
            status, response_headers, body = send(path, signed_query, headers)
            if path == route and status == 200:
                pages.append(dict(path=path, params=params, status=status,
                                  observed_at=datetime.now(timezone.utc).isoformat(),
                                  sha256=sha256(body).hexdigest(),
                                  body_b64=base64.b64encode(body).decode("ascii")))
            return status, response_headers, body

        client.transport = observe
        try:
            count = len(pages)
            result = client.get(route, params)
            require(len(pages) == count + 1 and _check_body(pages[-1], route) == result)
            return result
        finally:
            client.transport = send

    # Same signed client throughout. Never persist credentials, signature or request headers.
    verify_spot_identity(fetch(IDENTITY, {"omitZeroBalances": "false"}), client.config.account_id)
    income = fetch(UM_INCOME, query)
    for symbol in _symbols(income):
        trades = fetch(UM_TRADES, dict(query, symbol=symbol))
        require(isinstance(trades, list) and len(trades) < 1000)
    return dict(schema="binance.um.v1", owner=book.owner_digest, end=end.isoformat(), pages=pages)


def verify(doc, book, native, end):
    require(book.source == "BINANCE_SPOT" and doc["schema"] == "binance.um.v1"
            and doc["end"] == end.isoformat() and doc["owner"] == book.owner_digest
            == owner_digest(book.portfolio_id, book.source, native, book.account_ref))
    identity, income, *fills = doc["pages"]
    verify_spot_identity(_check_body(identity, IDENTITY), native)
    lower = int(boundary(end - timedelta(days=6)).timestamp()) * 1000
    upper = int(boundary(end).timestamp()) * 1000 - 1
    query = dict(startTime=lower, endTime=upper, limit=1000)
    require(identity["params"] == {"omitZeroBalances": "false"} and income["params"] == query)
    times = [_instant(p["observed_at"]) for p in doc["pages"]]
    require(all(times) and boundary(end) <= times[0] <= times[-1] <= datetime.now(timezone.utc)
            and times == sorted(times) and times[-1]-times[0] < timedelta(minutes=5))
    events = _check_body(income, UM_INCOME)
    trades = []
    for symbol, page in zip(_symbols(events), fills, strict=True):
        require(page["params"] == dict(query, symbol=symbol))
        rows = _check_body(page, UM_TRADES)
        require(isinstance(rows, list) and len(rows) < 1000 and all(isinstance(r, dict) and r["symbol"] == symbol for r in rows))
        trades.extend(rows)
    require(all(type(x["time"]) is int and lower <= x["time"] <= upper for x in events + trades))
    return events, trades


def publish(folder, book, native, end, packet):
    verify(packet, book, native, end)
    path = _path(folder, book, end)
    payload = dumps(packet)
    digest = sha256(payload.encode()).hexdigest()
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            stream.write(dumps(dict(payload=payload, sha256=digest)))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            require(load(folder, book, native, end)[2] == digest)
            return False
    finally:
        Path(tmp).unlink(missing_ok=True)
    return True


def load(folder, book, native, end):
    outer = json.loads(_read(_path(folder, book, end)))
    require(sha256(outer["payload"].encode()).hexdigest() == outer["sha256"])
    events, fills = verify(json.loads(outer["payload"]), book, native, end)
    return events, fills, outer["sha256"]


def needed(session, folder, account, end):
    """Same read-only closing gate. No additional job or unrelated owner."""
    from sqlalchemy import text
    native, book = account
    if getattr(book, "source", None) != "BINANCE_SPOT" or _path(folder, book, end).exists():
        return False
    return bool(session.execute(text(
        "SELECT 1 FROM position_snapshot_runs WHERE broker='binance' AND account_id=:uid "
        "AND portfolio_id=:pid AND status='success' AND sync_source='api' "
        "AND finished_at>=:lower AND finished_at<:upper AND "
        "CASE WHEN json_valid(context_json) THEN json_type(context_json,'$.um_observation') END='object' LIMIT 1"),
        dict(uid=native, pid=book.portfolio_id,
             lower=boundary(end-timedelta(days=2)).astimezone(timezone.utc).replace(tzinfo=None),
             upper=boundary(end).astimezone(timezone.utc).replace(tzinfo=None))).first())
