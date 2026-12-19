"""Bounded read-only Apple IMAP transport for Wise evidence collection."""
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from hashlib import sha256
import fcntl
import imaplib
import json
import os
from pathlib import Path
import re
import ssl

from app.shared_sqlite import private_file
from backend.services.consumption.gmail_auth import private_directory, write_private

HOST = "imap.mail.me.com"
PORT = 993
MAX_MESSAGE = 8 * 1024**2
MAX_BATCH = 40
ARCHIVE_LIMIT = 256 * 1024**2
VERSION = "icloud-wise-evidence.v1"
DOMAINS = ("wise.com", "transferwise.com")
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


class MailReadError(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _load_credentials(path):
    credentials = json.loads(private_file(path, 0o600).read_bytes())
    if not isinstance(credentials, dict) or set(credentials) != {"username", "password"}:
        raise MailReadError("CREDENTIAL_CONFIG_INVALID")
    username, password = credentials["username"], credentials["password"]
    if (not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9._+@-]{1,254}", username)
            or not isinstance(password, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,64}", password)):
        raise MailReadError("CREDENTIAL_CONFIG_INVALID")
    return username, password


def _numeric_response(client, name):
    _, data = client.response(name)
    if not data or not re.fullmatch(rb"[1-9][0-9]{0,9}", data[-1] or b""):
        raise MailReadError("MAILBOX_METADATA_INVALID")
    return int(data[-1])


def _checked(reply, code):
    status, data = reply
    if status != "OK" or not isinstance(data, list):
        raise MailReadError(code)
    return data


def _fetch(client, uid, fields):
    response = _checked(client.uid("FETCH", str(uid), fields), "FETCH_FAILED")
    records = [r for r in response if isinstance(r, tuple)]
    if len(records) != 1 or not re.search(rb"\bUID " + str(uid).encode() + rb"\b", records[0][0]):
        raise MailReadError("FETCH_IDENTITY_UNVERIFIED")
    return records[0]


def _sender(message):
    header = message["From"]
    addresses = getattr(header, "addresses", ())
    if len(addresses) != 1 or getattr(header, "defects", ()):
        return None
    address = addresses[0]
    domain = address.domain.lower()
    if not address.username or not any(domain == d or domain.endswith("." + d) for d in DOMAINS):
        return None
    return address.addr_spec


def _archive(originals, index, raw, owner, validity, uid, internal_date):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    sender = _sender(message)
    if not sender:
        raise MailReadError("BODY_SENDER_UNVERIFIED")
    digest = sha256(raw).hexdigest()
    path = originals / (digest + ".eml")
    if path.exists():
        if sha256(private_file(path, 0o600).read_bytes()).hexdigest() != digest:
            raise MailReadError("ARCHIVE_HASH_CONFLICT")
    else:
        if sum(p.stat().st_size for p in originals.glob("*.eml")) + len(raw) > ARCHIVE_LIMIT:
            raise MailReadError("ARCHIVE_CAPACITY")
        write_private(path, raw)
    attachments = []
    for part in message.walk():
        if part.get_filename() or part.get_content_disposition() == "attachment" or part.get_content_type() == "application/pdf":
            data = part.get_payload(decode=True)
            if isinstance(data, bytes):
                attachments.append({"type": part.get_content_type(), "bytes": len(data), "sha256": sha256(data).hexdigest()})
    # Transport receipts are evidence only; sender/domain and MIME do not prove
    # bank identity, transaction completion, or a cross-source economic key.
    receipt = dict(version=VERSION, mailbox_binding=owner, uidvalidity=validity, uid=uid,
                   mime_sha256=digest, message_id=str(message["Message-ID"] or ""),
                   sender=sender, subject=str(message["Subject"] or ""),
                   mail_date=str(message["Date"] or ""), imap_internal_date=internal_date,
                   attachments=attachments, mime_defects=len(message.defects))
    receipt_path = index / f"{owner}-{validity}-{uid}.json"
    encoded = _json(receipt)
    if receipt_path.exists():
        if private_file(receipt_path, 0o600).read_bytes() != encoded:
            raise MailReadError("UID_RECEIPT_CONFLICT")
    else:
        write_private(receipt_path, encoded)
    return len(attachments)


def _cursor(path, owner, validity):
    if not path.exists():
        return 0, False, True
    data = json.loads(private_file(path, 0o600).read_bytes())
    if (data.get("mailbox_binding") != owner or type(data.get("uid")) is not int
            or not 0 <= data["uid"] <= 4294967295):
        raise MailReadError("CHECKPOINT_INVALID_OR_WRONG_MAILBOX")
    reset = data.get("uidvalidity") != validity
    return (0 if reset else data["uid"]), reset, reset


def _scan(client, root, owner, now):
    _checked(client.select("INBOX", readonly=True), "INBOX_READONLY_FAILED")
    validity, next_uid = (_numeric_response(client, key) for key in ("UIDVALIDITY", "UIDNEXT"))
    checkpoint = root / "checkpoint.json"
    cursor, reset, initial = _cursor(checkpoint, owner, validity)
    upper = next_uid - 1
    if cursor > upper:
        raise MailReadError("UID_REGRESSION")
    result = dict(state="OK", archived=0, skipped_sender=0, attachments=0, uidvalidity_reset=reset,
                  catchup_pending=False)
    if upper == cursor:
        if reset or not checkpoint.exists():
            write_private(checkpoint, _json(dict(mailbox_binding=owner, uidvalidity=validity, uid=upper)))
        return result
    first = now.date() - timedelta(days=90)
    since = f"{first.day:02d}-{MONTHS[first.month-1]}-{first.year}"
    criteria = [f"UID {cursor + 1}:{upper}"]
    # Only a fresh generation uses the history window. Higher UIDs can be
    # assigned to late deliveries carrying an earlier date.
    if initial:
        criteria.append(f"SINCE {since}")
    criteria.append('OR FROM "wise.com" FROM "transferwise.com"')
    data = _checked(client.uid("SEARCH", None, "(" + " ".join(criteria) + ")"), "SEARCH_FAILED")
    if len(data) != 1 or not re.fullmatch(rb"(?:[0-9]+(?: [0-9]+)*)?", data[0] or b""):
        raise MailReadError("SEARCH_RESPONSE_INVALID")
    uids = sorted(set(map(int, (data[0] or b"").split())))
    if any(not cursor < uid <= upper for uid in uids):
        raise MailReadError("SEARCH_UID_OUTSIDE_WINDOW")
    originals, index = (private_directory(root / name) for name in ("originals", "receipts"))
    result["catchup_pending"] = len(uids) > MAX_BATCH
    scanned = cursor
    for uid in uids[:MAX_BATCH]:
        meta, header = _fetch(client, uid, "(UID INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM)])")
        size = re.search(rb"\bRFC822.SIZE (\d+)\b", meta)
        date = re.search(rb'\bINTERNALDATE "([^"]+)"', meta)
        if not size or not date:
            raise MailReadError("FETCH_METADATA_INVALID")
        if _sender(BytesParser(policy=policy.default).parsebytes(header)):
            length = int(size[1])
            if not 0 < length <= MAX_MESSAGE:
                raise MailReadError("MESSAGE_SIZE_UNSUPPORTED")
            _, raw = _fetch(client, uid, "(UID BODY.PEEK[])")
            if len(raw) != length:
                raise MailReadError("MESSAGE_SIZE_MISMATCH")
            result["attachments"] += _archive(originals, index, raw, owner, validity, uid, date[1].decode("ascii"))
            result["archived"] += 1
        else:
            result["skipped_sender"] += 1
        scanned = uid
        # Persist only after the original and receipt are durable.
        write_private(checkpoint, _json(dict(mailbox_binding=owner, uidvalidity=validity, uid=scanned)))
    if not result["catchup_pending"]:
        write_private(checkpoint, _json(dict(mailbox_binding=owner, uidvalidity=validity, uid=upper)))
    return result


def poll(root: Path, credentials: Path, *, now=None, connector=imaplib.IMAP4_SSL):
    root = private_directory(root)
    fd = os.open(root / "poll.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "BUSY"}
        now = now or datetime.now(timezone.utc)
        client = None
        try:
            username, password = _load_credentials(credentials)
            owner = sha256(username.lower().encode()).hexdigest()
            client = connector(HOST, PORT, ssl_context=ssl.create_default_context(), timeout=10)
            try:
                _checked(client.login(username, password), "AUTH_REQUIRED")
            except imaplib.IMAP4.abort:
                raise
            except imaplib.IMAP4.error:
                raise MailReadError("AUTH_REQUIRED") from None
            result = _scan(client, root, owner, now)
        except MailReadError as error:
            result = {"state": "FAILED", "reason": str(error)}
        except (imaplib.IMAP4.error, OSError):
            result = {"state": "FAILED", "reason": "IMAP_OR_IO_FAILED"}
        except (ValueError, TypeError, KeyError, AttributeError):
            result = {"state": "FAILED", "reason": "PRIVATE_CONFIG_OR_EVIDENCE_INVALID"}
        finally:
            if client is not None:
                with suppress(imaplib.IMAP4.error, OSError):
                    client.logout()
        result["checked_at"] = now.isoformat()
        write_private(root / "status.json", _json(result))
        return result
    finally:
        os.close(fd)
