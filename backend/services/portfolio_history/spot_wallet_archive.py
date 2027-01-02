"""Bound private Spot movement observations, independent of formal PeriodInputs."""
from datetime import date, datetime, timedelta, timezone
import base64
from hashlib import sha256
import json
import os
import tempfile
from pathlib import Path

from backend.services.broker_sync.binance.client import SPOT_TRANSFER_TYPES
from .broker_reference import _read
from .daily_state import boundary
from .sources import dumps
from .period_estimates import owner_digest


def _routes():
    yield "deposit", "/sapi/v1/capital/deposit/hisrec", False
    yield "withdraw", "/sapi/v1/capital/withdraw/history", False
    for kind in sorted(SPOT_TRANSFER_TYPES):
        yield kind, "/sapi/v1/asset/transfer", True


def _path(folder, book, end):
    return Path(folder) / f"binance-spot-wallet-{book.owner_digest}-{end.isoformat()}.json"


def _rows(pages, transfer):
    """Verify terminal evidence from the exact returned pages, including total-only zero."""
    output = []
    if not 1 <= len(pages) <= 20:
        raise ValueError("SPOT_WALLET_PAGE_LIMIT")
    total = pages[0].get("total") if transfer and isinstance(pages[0], dict) else None
    for index, page in enumerate(pages):
        if transfer:
            if not isinstance(page, dict) or type(total) is not int or total < 0 or page.get("total") != total:
                raise ValueError("SPOT_WALLET_TOTAL_INVALID")
            rows = page.get("rows", [] if total == 0 else None)
            size = 100
        else:
            rows, size = page, 1000
        if not isinstance(rows, list) or len(rows) > size or any(not isinstance(r, dict) for r in rows):
            raise ValueError("SPOT_WALLET_PAGE_INVALID")
        output.extend(rows)
        terminal = len(output) == total if transfer else len(rows) < size
        if terminal != (index == len(pages)-1) or (not terminal and len(rows) != size):
            raise ValueError("SPOT_WALLET_TERMINAL_UNVERIFIED")
    return output


def collect(client, start, end):
    return collect_interval(client, int(boundary(start).timestamp())*1000,
                            int(boundary(end).timestamp())*1000)


def collect_interval(client, lower, end_exclusive, *, executor=None):
    """The same bounded, terminal-page verified routes for an exact UTC interval."""
    upper = end_exclusive - 1
    if type(lower) is not int or type(end_exclusive) is not int or not 0 < lower <= upper < lower+30*86400000:
        raise ValueError("SPOT_WALLET_WINDOW_INVALID")

    def route(label, path, transfer):
        pages = []
        count = 0
        for page in range(1, 21):
            params = dict(startTime=lower, endTime=upper)
            params.update(dict(type=label, current=page, size=100) if transfer else
                          dict(offset=(page-1)*1000, limit=1000))
            response = client.get(path, params)
            pages.append(response)
            if transfer:
                count += len(response.get("rows", []))
                if count == response.get("total"):
                    break
            elif len(response) < 1000:
                break
        _rows(pages, transfer)
        return pages

    if executor is None:
        return {label: route(label, path, transfer) for label, path, transfer in _routes()}
    # Only independent routes overlap. Preserve native pagination, terminal
    # evidence, route order and the same exclusive cutoff for every page.
    jobs = {label: executor.submit(route, label, path, transfer) for label, path, transfer in _routes()}
    try:
        return {label: job.result() for label, job in jobs.items()}
    finally:
        for job in jobs.values():
            job.cancel()


def archive(folder, book, client, *, end):
    """Called only from the bound successful cron entry; keep one immutable page set per day."""
    path = _path(folder, book, end)
    if path.exists():
        return
    start = end - timedelta(days=29)
    original = client.transport
    receipts = []
    def capture(route, query, headers):
        status, response_headers, body = original(route, query, headers)
        if route != "/api/v3/time":
            receipts.append(dict(path=route, status=status, sha256=sha256(body).hexdigest(),
                                 body_b64=base64.b64encode(body).decode()))
        return status, response_headers, body
    client.transport = capture
    try:
        pages = collect(client, start, end)
    finally:
        client.transport = original
    _publish(path, book, start, end, pages, receipts, datetime.now(timezone.utc))


def _verified_receipts(pages, receipts):
    expected = [(route, page) for label, route, _ in _routes() for page in pages[label]]
    if len(expected) != len(receipts):
        raise ValueError("SPOT_WALLET_RECEIPT_COUNT")
    for (route, page), receipt in zip(expected, receipts):
        raw = base64.b64decode(receipt["body_b64"], validate=True)
        if (receipt["path"] != route or receipt["status"] != 200
                or sha256(raw).hexdigest() != receipt["sha256"] or json.loads(raw) != page):
            raise ValueError("SPOT_WALLET_RECEIPT_MISMATCH")


def _publish(path, book, start, end, pages, receipts, fetched_at, snapshot=None):
    _verified_receipts(pages, receipts)
    payload = dumps(dict(owner=book.owner_digest, account_ref=book.account_ref, portfolio_id=book.portfolio_id,
                         start=start.isoformat(), end=end.isoformat(), pages=pages, receipts=receipts,
                         snapshot=snapshot, fetched_at=fetched_at.isoformat()))
    # Atomic no-overwrite publication prevents two writers from replacing evidence.
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            stream.write(dumps(dict(payload=payload, sha256=sha256(payload.encode()).hexdigest())))
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def import_observed_wallet(folder, book, native_account, bundle):
    """Explicit approved evidence-only ingestion; no database or provider calls."""
    if (book.source != "BINANCE_SPOT" or book.owner_digest != owner_digest(book.portfolio_id, book.source, native_account, book.account_ref)
            or bundle["owner_uid_sha256"] != sha256(native_account.encode()).hexdigest()):
        raise ValueError("SPOT_WALLET_OWNER_MISMATCH")
    start, end = date.fromisoformat(bundle["start"]), date.fromisoformat(bundle["end"])
    if not 0 < (end-start).days <= 29:
        raise ValueError("SPOT_WALLET_WINDOW_INVALID")
    snapshots = [r for r in bundle["receipts"] if r["label"] == "snapshot"]
    if len(snapshots) > 1:
        raise ValueError("SPOT_WALLET_SNAPSHOT_MISMATCH")
    snapshot = snapshots[0] if snapshots else None
    if snapshot:
        raw = base64.b64decode(snapshot["body_b64"], validate=True)
        if (snapshot["path"] != "/sapi/v1/accountSnapshot" or snapshot["status"] != 200
                or sha256(raw).hexdigest() != snapshot["sha256"] or json.loads(raw).get("code") != 200):
            raise ValueError("SPOT_WALLET_SNAPSHOT_MISMATCH")
    receipts = [r for r in bundle["receipts"] if r["label"] != "snapshot"]
    pages = {label: [] for label, _, _ in _routes()}
    for receipt in receipts:
        pages[receipt["label"]].append(json.loads(base64.b64decode(receipt["body_b64"], validate=True)))
    for label, _, transfer in _routes():
        _rows(pages[label], transfer)
    observed = [datetime.fromisoformat(r["observed_at"]) for r in receipts]
    if any(t < boundary(end) for t in observed):
        raise ValueError("SPOT_WALLET_OBSERVATION_UNVERIFIED")
    _verified_receipts(pages, receipts)
    path = _path(folder, book, end)
    if path.exists():
        outer = json.loads(_read(path)); existing = json.loads(outer["payload"])
        if (sha256(outer["payload"].encode()).hexdigest() != outer["sha256"]
                or existing["owner"] != book.owner_digest or existing["pages"] != pages
                or existing["start"] != start.isoformat() or existing["end"] != end.isoformat()
                or [r["sha256"] for r in existing["receipts"]] != [r["sha256"] for r in receipts]
                or existing.get("snapshot") != snapshot):
            raise ValueError("SPOT_WALLET_ARCHIVE_CONFLICT")
        return False
    _publish(path, book, start, end, pages, receipts, max(observed), snapshot)
    return True


def read_wallet_window(folder, book, start, end, *, exact_close=False):
    """Return a single spanning verified page set and its explicit limited route scope."""
    if book.source != "BINANCE_SPOT" or end <= start:
        return None
    # A sealed activity packet binds a specific closing page. A later rolling
    # page can span the same dates but cannot satisfy that commitment.
    if exact_close:
        paths = [_path(folder, book, end)]
    else:
        paths = sorted(Path(folder).glob(f"binance-spot-wallet-{book.owner_digest}-*.json"), reverse=True)
    for path in paths:
        outer = json.loads(_read(path))
        payload = outer['payload']
        digest = sha256(payload.encode()).hexdigest()
        if digest != outer['sha256']:
            raise ValueError("SPOT_WALLET_HASH_MISMATCH")
        data = json.loads(payload)
        if (data['owner'] != book.owner_digest or data['account_ref'] != book.account_ref
                or data['portfolio_id'] != book.portfolio_id):
            raise ValueError("SPOT_WALLET_OWNER_MISMATCH")
        if exact_close and data["end"] != end.isoformat():
            raise ValueError("SPOT_WALLET_WINDOW_INVALID")
        if not data['start'] <= start.isoformat() < end.isoformat() <= data['end']:
            continue
        if datetime.fromisoformat(data['fetched_at']) < boundary(end):
            raise ValueError("SPOT_WALLET_OBSERVATION_UNVERIFIED")
        if set(data['pages']) != {label for label, _, _ in _routes()}:
            raise ValueError("SPOT_WALLET_ROUTES_INCOMPLETE")
        _verified_receipts(data["pages"], data["receipts"])
        return dict(start=data['start'], end=data['end'], fetched_at=data['fetched_at'], evidence_sha256=digest,
                    rows={label: _rows(data['pages'][label], transfer) for label, _, transfer in _routes()},
                    scope="SPOT_ALLOWED_ROUTES_ONLY", coverage="REFERENCE_PARTIAL",
                    snapshot_sha256=(data.get("snapshot") or {}).get("sha256"))
    return None


def _activity_index(window):
    """Index only qualified, time-bound routes. Never coalesce conflicting versions."""
    entries = {}
    lo, hi = (int(boundary(date.fromisoformat(window[key])).timestamp())*1000 for key in ("start", "end"))
    for route, rows in window["rows"].items():
        if rows and route not in {"deposit", "MAIN_UMFUTURE", "UMFUTURE_MAIN"}:
            raise ValueError("SPOT_ACTIVITY_ROUTE_UNVERIFIED")
        for row in rows:
            if route == "deposit":
                ident, clock = row["id"], row["insertTime"]
                if (not isinstance(ident, str) or not ident or type(row.get("completeTime")) is not int
                        or not clock <= row["completeTime"] < hi):
                    raise ValueError("SPOT_ACTIVITY_DEPOSIT_PENDING")
            else:
                ident, clock = row["tranId"], row["timestamp"]
                if type(ident) is not int or ident <= 0 or row.get("type") != route:
                    raise ValueError("SPOT_ACTIVITY_DIRECTION")
            if type(clock) is not int or not lo <= clock < hi or (route, ident) in entries:
                raise ValueError("SPOT_ACTIVITY_CLOCK_OR_DUPLICATE")
            entries[route, ident] = (clock, row)
    return entries


def _join_pages(head, tail):
    """Reuse pinned pages only when the entire overlap agrees, including the empty case."""
    if not head["start"] < tail["start"] <= head["end"] < tail["end"]:
        return None
    if head["end"] == tail["start"] and not any(tail["rows"].values()):
        rows = head["rows"]
    else:
        if any(w.get("scope") != "SPOT_ALLOWED_ROUTES_ONLY" or not w.get("fetched_at")
               for w in (head, tail)):
            return None
        prior, later = _activity_index(head), _activity_index(tail)
        low = int(boundary(date.fromisoformat(tail["start"])).timestamp())*1000
        high = int(boundary(date.fromisoformat(head["end"])).timestamp())*1000
        if ({k:v for k,v in prior.items() if v[0] >= low} != {k:v for k,v in later.items() if v[0] < high}
                or any(prior[k] != later[k] for k in prior.keys() & later.keys())):
            raise ValueError("SPOT_ROLLING_ACTIVITY_CONFLICT")
        rows = {key: [] for key in head["rows"]}
        for (key, _), (_, row) in (prior | later).items():
            rows[key].append(row)
    refs = [head["evidence_sha256"], tail["evidence_sha256"]]
    return dict(start=head["start"], end=tail["end"], rows=rows,
                evidence_sha256=sha256(dumps(refs).encode()).hexdigest(), segment_refs=refs,
                scope="SPOT_ALLOWED_ROUTES_ONLY", coverage="REFERENCE_PARTIAL")


def read_reference_window(folder, book, start, end):
    """Use the bound rolling originals, never extrapolate a terminal page."""
    complete = read_wallet_window(folder, book, start, end)
    if complete or not folder or end <= start + timedelta(days=1):
        return complete
    right = read_wallet_window(folder, book, end-timedelta(days=1), end)
    if not right or not right.get("start") or right["end"] != end.isoformat():
        return None
    split = date.fromisoformat(right["start"])
    if not start < split < end:
        return None
    left = read_wallet_window(folder, book, start, split)
    if left and left["end"] == right["start"]:
        if any(right["rows"].values()):
            return None  # adjacent active segments use the existing per-segment funding check
    return _join_pages(left, right) if left else None


def spot_account_funding(window, start, end):
    """Account-only deposit reference; fail closed on unqualified withdrawals/transfers.

    A quantity bridge is still required before using these facts for an account
    return, and the portfolio transfer scope remains unknown.
    """
    from backend.services.broker_sync.binance.period_history import normalize_spot_deposits
    if (window is None or not window['start'] <= start.isoformat() < end.isoformat() <= window['end']
            or any(rows for label, rows in window['rows'].items() if label != 'deposit')):
        return None
    facts, issues = normalize_spot_deposits(json.dumps(window['rows']['deposit']), start, end,
                                             usdt_cny_by_day={})
    if any(i not in {'BINANCE_DEPOSIT_SCOPE_REQUIRES_RECONCILIATION', 'BINANCE_DEPOSIT_FX_UNPROVEN'} for i in issues):
        return None
    # Do not infer zero when a non-Spot/ambiguous deposit was discarded.
    lower, upper = int(boundary(start).timestamp())*1000, int(boundary(end).timestamp())*1000
    if any(r.get('walletType') != 0 or r.get('transferType') != 0 or r.get('status') != 1
           or type(r.get('completeTime')) is not int for r in window['rows']['deposit']):
        return None
    if len(facts) != sum(lower <= r['completeTime'] < upper for r in window['rows']['deposit']):
        return None
    return dict(facts=facts, evidence_sha256=window['evidence_sha256'],
                scope='SPOT_ACCOUNT_ONLY', portfolio_transfer_scope='UNKNOWN',
                quality='REFERENCE_PARTIAL')
