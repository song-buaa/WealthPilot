"""Bound HSBC HK notices. Gmail receipt is not the bank transaction clock."""
import base64
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import re

from .period_events import append_period_evidence, fingerprint
from .sources import MAX_REPORT, dumps, number

SENDER = "hsbc@notification.hsbc.com.hk"
MASK = r"[0-9]{3}-[0-9]{3}XXX-XXX"
CREDIT = "Fund transfer credit advice 轉賬存款通知書"
DEBIT = "Successful payment transfer/付款轉賬成功"


def _require(ok):
    if not ok:
        raise ValueError("HSBC_NOTICE_UNPROVEN")


class _Body(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _body(message):
    part = message.get_body(preferencelist=("html", "plain"))
    _require(part is not None)
    body = part.get_content()
    if part.get_content_type() == "text/html":
        parser = _Body()
        parser.feed(body)
        parser.close()
        body = " ".join(parser.parts)
    return " ".join(body.split())


def _one(pattern, body):
    values = set(re.findall(pattern, body))
    _require(len(values) == 1)
    return values.pop()


def _verify(message, recipient):
    for name in ("From", "To", "Subject"):
        _require(len(message.get_all(name, [])) == 1)
    for name, address in (("From", SENDER), ("To", recipient)):
        entries = message[name].addresses
        _require(len(entries) == 1 and entries[0].addr_spec.casefold() == address.casefold())
    # Only trust the first receiver result on a Gmail API original.
    auth = " ".join(str(message["Authentication-Results"]).split())
    _require(auth.startswith("mx.google.com;") and
             re.search(r"; dkim=pass [^;]*header\.i=@hsbc\.com\.hk(?: |;|$)", auth) and
             re.search(r"; dmarc=pass [^;]*header\.from=hsbc\.com\.hk(?: |;|$)", auth))


def hsbc_transfer_ref(account_mask, direction, bank_reference):
    return "hsbc:" + fingerprint([account_mask, direction, bank_reference])


def parse_notice(raw, message_id, internal_ms, *, account_mask, recipient):
    """Private adapter. Only event may enter the period evidence namespace."""
    _require(0 < len(raw) <= MAX_REPORT and re.fullmatch("[a-f0-9]{16}", message_id)
             and re.fullmatch("[0-9]{13}", str(internal_ms)) and re.fullmatch(MASK, account_mask))
    message = BytesParser(policy=policy.default).parsebytes(raw)
    _verify(message, recipient)
    subject = " ".join(str(message["Subject"]).split())
    incoming = subject.startswith(CREDIT)
    title = CREDIT if incoming else DEBIT
    match = re.fullmatch(re.escape(title) + r" Ref: *\[(DC[A-Z][0-9]{8})\]", subject)
    _require(match)
    body = _body(message)
    if incoming:
        _require("We've credited your account" in body)
        owner = _one(r"存款戶口號碼： (" + MASK + r")\(SAV\)", body)
        peer = _one(r"付款人： (.{1,120}?) Payer bank/payment service provider:", body)
        ref = _one(r"交易編號： ([A-Za-z0-9-]{5,80}) ", body)
    else:
        _require("We've debited your account" in body and "successfully been transferred" in body)
        owner = _one(r"(?:Debit account no\.:|付款戶口號碼：) (" + MASK + r") ", body)
        peer = _one(r"Payee name: (.{1,120}?) Payment amount:", body)
        ref = match[1]
    _require(owner == account_mask)
    day = date.fromisoformat(_one(r"(?:Payment date:|付款日期：) ([0-9]{4}-[0-9]{2}-[0-9]{2}) ", body))
    money = _one(r"(?:Payment amount:|付款金額：) ([A-Z]{3}[0-9,.]+) ", body)
    _require(re.fullmatch(r"HKD(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.[0-9]{2}", money))
    amount = Decimal(number(money[3:].replace(",", ""), positive=True))
    received = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=int(internal_ms))
    direction = "IN" if incoming else "OUT"
    key = hsbc_transfer_ref(account_mask, direction, ref)
    event = dict(kind="CASH_TRANSFER", direction=direction, economic_id=key,
                 source_event_id="gmail:" + fingerprint([recipient.casefold(), message_id]),
                 business_date=day.isoformat(), observed_at=received.isoformat(), currency="HKD",
                 native_amount=number(amount if incoming else -amount),
                 transfer_scope="UNKNOWN", transfer_ref=key)
    return dict(event=event, counterparty=peer, bank_reference=ref, notice_reference=match[1],
                source_sha256=sha256(raw).hexdigest())


def collect_hsbc(gmail, folder, *, message_ids, account_mask, recipient, floor_ms=None):
    """Fetch only explicitly selected notices using 4.8's authorized Gmail client."""
    from backend.services.consumption.gmail_auth import private_directory, write_private
    folder = private_directory(Path(folder))
    result = []
    for mid in dict.fromkeys(message_ids):
        _require(re.fullmatch("[a-f0-9]{16}", mid))
        from app.shared_sqlite import private_file
        pointer = folder / ("gmail-" + fingerprint([recipient.casefold(), mid]) + ".sha256")
        _require(not pointer.is_symlink())
        if pointer.exists():
            previous = private_file(pointer).read_text()
            _require(re.fullmatch("[0-9a-f]{64}", previous))
            saved = private_file(folder / (previous + ".json")).read_bytes()
            _require(sha256(saved).hexdigest() == previous)
            data = json.loads(saved)
        else:
            data = gmail.get("/" + mid, format="raw", fields="id,internalDate,raw")
        _require(data["id"] == mid)
        if floor_ms is not None:
            _require(int(data["internalDate"]) >= floor_ms)
        raw = base64.urlsafe_b64decode(data["raw"] + "===")
        parsed = parse_notice(raw, mid, data["internalDate"], account_mask=account_mask, recipient=recipient)
        doc = dumps(dict(id=mid, internalDate=str(data["internalDate"]), raw=data["raw"])).encode()
        digest = sha256(doc).hexdigest()
        path = folder / (digest + ".json")
        _require(not path.is_symlink())
        if not path.exists():
            write_private(path, doc)
        _require(path.read_bytes() == doc)
        if not pointer.exists():
            write_private(pointer, digest.encode())
        result.append(dict(**parsed, archive_sha256=digest))
    return result


def append_hsbc(session, portfolio_id, folder, archive_sha256, *, account_mask, recipient, commit=True):
    from app.shared_sqlite import private_file
    _require(re.fullmatch("[a-f0-9]{64}", archive_sha256))
    doc = private_file(Path(folder) / (archive_sha256 + ".json")).read_bytes()
    _require(sha256(doc).hexdigest() == archive_sha256)
    data = json.loads(doc)
    parsed = parse_notice(base64.urlsafe_b64decode(data["raw"] + "==="), data["id"],
                          data["internalDate"], account_mask=account_mask, recipient=recipient)
    event = parsed["event"]
    day = date.fromisoformat(event["business_date"])
    return append_period_evidence(session, portfolio_id, "HSBC_ONE", "wealth:7",
                                  channel="hsbc-gmail", source_sha256=archive_sha256,
                                  start=day, end=day + timedelta(days=1), events=[event],
                                  source_document=doc, commit=commit)


def _insert_only(action, table, field, database, source):
    import sqlite3
    if action == sqlite3.SQLITE_INSERT:
        if database == "main" and source is None and table in {"portfolio_history_events", "portfolio_history_imports"}:
            return sqlite3.SQLITE_OK
    elif action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
                    sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _discover(gmail, since_ms, *, incremental=False):
    # Seven-day overlap for missed schedules. Never scan earlier than private activation.
    floor = since_ms if incremental else max(
        since_ms, int(datetime.now(timezone.utc).timestamp() * 1000) - 7 * 86400000)
    query = (f'from:{SENDER} after:{floor // 1000} '
             '{subject:"Fund transfer credit advice" subject:"Successful payment transfer"}')
    ids, seen = [], set()
    options = {"q": query, "maxResults": 50}
    for _ in range(5 if incremental else 1):
        page = gmail.get("", **options)
        ids.extend(row["id"] for row in page.get("messages", []))
        token = page.get("nextPageToken")
        if not token:
            return ids
        _require(token not in seen)
        seen.add(token)
        options["pageToken"] = token
    _require(False)


def scheduled_hsbc(gmail, archive, database, contract, config, *, approved_only=False, incremental=False):
    """Independent investment session, no use of the consumption writer or its allowlist."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    from sqlalchemy.orm import Session
    from app.shared_sqlite import verify, writer_connection
    from app.b2_schema import verify as verify_history
    from backend.services.consumption.gmail_auth import private_directory, write_private

    pid = config["portfolio_id"]
    _require(config.get("enabled") is True and type(pid) is int and pid == verify(database, contract)["portfolio_id"])
    binding = dict(account_mask=config["account_mask"], recipient=config["recipient"])
    _require(re.fullmatch(MASK, binding["account_mask"]) and re.fullmatch(r"[^@\s]+@[^@\s]+", binding["recipient"]))
    ids = config.get("message_ids", [])
    _require(isinstance(ids, list) and len(ids) <= 2)
    if approved_only:
        _require(len(set(ids)) == 2)
    floor = None if approved_only else config.get("discover_after_ms")
    folder = private_directory(Path(archive) / "hsbc-evidence")
    rejected = accepted = 0
    if floor is not None:
        _require(type(floor) is int and len(str(floor)) == 13)
        if floor <= datetime.now(timezone.utc).timestamp() * 1000:
            try:
                ids = ids + _discover(gmail, floor, incremental=incremental)
            except Exception:
                rejected += 1
    engine = create_engine("sqlite://", poolclass=NullPool, creator=lambda: writer_connection(database, contract))
    try:
        for mid in dict.fromkeys(ids):
            try:
                lower = None if mid in config.get("message_ids", []) else floor
                receipt, = collect_hsbc(gmail, folder, message_ids=[mid], floor_ms=lower, **binding)
                with engine.connect() as cx, Session(bind=cx) as db:
                    conn = cx.connection.driver_connection
                    verify_history(conn)
                    conn.set_authorizer(_insert_only)
                    append_hsbc(db, pid, folder, receipt["archive_sha256"], **binding)
                accepted += 1
            except Exception:
                rejected += 1
    finally:
        engine.dispose()
    result = dict(state="PARTIAL" if rejected else "OK", verified=accepted, rejected=rejected)
    write_private(folder / "status.json", dumps(dict(result, checked_at=datetime.now(timezone.utc).isoformat())).encode())
    return result
