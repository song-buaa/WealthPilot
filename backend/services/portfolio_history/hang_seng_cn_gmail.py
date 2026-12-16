"""Verify Outlook relay evidence before publishing a bound Hang Seng balance."""
from base64 import urlsafe_b64decode
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from hashlib import sha256
import json
from pathlib import Path
import re

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.shared_sqlite import private_file, verify, writer_connection
from backend.services.consumption.gmail_auth import private_directory, write_private
from .hang_seng_cn import PREFIX, apply_sms
from .hang_seng_cn_sms import Template, parse_sms

SUBJECT = "恒生银行中国动账通知"
DAY_MS = 86400000
MID = re.compile(r"[A-Za-z0-9_-]{1,80}")


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool
    sender: str = Field(pattern=r"^[a-z0-9._+-]+@outlook\.com$", max_length=180)
    discover_after_ms: int = Field(ge=1000000000000, le=9999999999999)
    templates: list[Template] = Field(min_length=1, max_length=12)


def parse_relay(raw, source):
    if len(raw) > 128 * 1024:
        raise ValueError("HANG_SENG_MAIL_TOO_LARGE")
    message = BytesParser(policy=policy.default).parsebytes(raw)
    addresses = getattr(message["From"], "addresses", ())
    if (len(message.get_all("From", [])) != 1 or len(addresses) != 1
            or addresses[0].addr_spec.casefold() != source.sender
            or len(message.get_all("Subject", [])) != 1 or str(message["Subject"]) != SUBJECT):
        raise ValueError("HANG_SENG_MAIL_IDENTITY_UNVERIFIED")
    auth = str(message.get("Authentication-Results", "")).lower()
    if not (auth.startswith("mx.google.com;") and re.search(r"\bdmarc=pass\b", auth)
            and re.search(r"\bheader\.from=outlook\.com(?:\s|;|$)", auth)
            and re.search(r"\bspf=pass\b", auth)
            and re.search(rf"\bsmtp\.mailfrom={re.escape(source.sender)}(?:\s|;|$)", auth)):
        raise ValueError("HANG_SENG_MAIL_AUTH_UNVERIFIED")
    part = message.get_body(preferencelist=("plain",))
    if part is None:
        raise ValueError("HANG_SENG_MAIL_BODY_UNVERIFIED")
    body = part.get_content().strip()
    if not 1 <= len(body) <= 2048:
        raise ValueError("HANG_SENG_MAIL_BODY_UNVERIFIED")
    binding, fact = parse_sms(body, source.templates)
    return binding, fact, sha256(body.encode()).hexdigest()


def _discover(gmail, source, floor):
    options = dict(q=f'from:{source.sender} subject:"{SUBJECT}" after:{floor // 1000 - 1} -in:spam -in:trash',
                   maxResults=50)
    ids = {}
    pages = set()
    for _ in range(5):
        page = gmail.get("", **options)
        for row in page.get("messages", []):
            mid = row["id"]
            if not MID.fullmatch(mid):
                raise ValueError("HANG_SENG_MAIL_ID_INVALID")
            ids[mid] = None
        if not (token := page.get("nextPageToken")):
            return list(ids)
        if token in pages:
            break
        pages.add(token)
        options["pageToken"] = token
    raise ValueError("HANG_SENG_MAIL_DISCOVERY_INCOMPLETE")


def _ingest(gmail, engine, pid, source, folder, floor, now, mid):
    message_ref = sha256(mid.encode()).hexdigest()
    with Session(engine) as session:
        if session.execute(text(
            "SELECT 1 FROM manual_wealth_receipts WHERE portfolio_id=:pid AND preview_id LIKE :prefix "
            "AND json_extract(receipt_json, '$.gmail.message_ref')=:ref LIMIT 1"),
            dict(pid=pid, prefix=PREFIX + "%", ref=message_ref)).scalar():
            return "replayed"
    data = gmail.get("/" + mid, format="raw", fields="id,internalDate,labelIds,raw")
    if data["id"] != mid or {"SPAM", "TRASH"}.intersection(data.get("labelIds", [])):
        raise ValueError("HANG_SENG_MAIL_ID_INVALID")
    received = int(data["internalDate"])
    if received < floor:
        return "outside_window"
    if received > now:
        return "deferred"
    encoded = data["raw"]
    if len(encoded) > 180000:
        raise ValueError("HANG_SENG_MAIL_TOO_LARGE")
    raw = urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    binding, fact, sms_hash = parse_relay(raw, source)
    digest = sha256(raw).hexdigest()
    path = folder / (digest + ".eml")
    if not path.exists():
        write_private(path, raw)
    if sha256(private_file(path).read_bytes()).hexdigest() != digest:
        raise ValueError("HANG_SENG_MAIL_ARCHIVE_CONFLICT")
    with Session(engine) as session:
        result = apply_sms(session, binding, fact,
                           received_at=datetime.fromtimestamp(now / 1000, timezone.utc), message_sha256=sms_hash,
                           gmail=dict(message_ref=message_ref, archive_sha256=digest,
                                     received_at=datetime.fromtimestamp(received / 1000, timezone.utc)))
    return "replayed" if result["replayed"] else result["status"].lower()


def poll_hang_seng(gmail, archive, database, contract, source, now):
    if now < source.discover_after_ms:
        return {"state": "NOT_YET_ACTIVE"}
    pid = verify(database, contract)["portfolio_id"]
    if any(t.binding.portfolio_id != pid for t in source.templates):
        raise ValueError("HANG_SENG_MAIL_PORTFOLIO_UNVERIFIED")
    folder = private_directory(Path(archive) / "hang-seng-cn-evidence")
    path = folder / "poll-cursor.json"
    cursor = json.loads(private_file(path).read_bytes()) if path.exists() else {}
    if cursor and cursor["activation_ms"] != source.discover_after_ms:
        raise ValueError("HANG_SENG_MAIL_ACTIVATION_CHANGED")
    if now < cursor.get("retry_at_ms", 0):
        return {"state": "BACKOFF"}
    previous = cursor.get("checked_ms", source.discover_after_ms)
    floor = max(source.discover_after_ms, previous - 2 * DAY_MS)
    counts = dict(applied=0, recorded_late=0, replayed=0, deferred=0, outside_window=0, rejected=0)
    engine = create_engine("sqlite://", poolclass=NullPool, creator=lambda: writer_connection(database, contract))
    try:
        for mid in _discover(gmail, source, floor):
            try:
                counts[_ingest(gmail, engine, pid, source, folder, floor, now, mid)] += 1
            except Exception:
                counts["rejected"] += 1
    except Exception:
        counts["rejected"] += 1
    finally:
        engine.dispose()
    good = not (counts["rejected"] or counts["deferred"])
    failures = 0 if good else min(8, cursor.get("failures", 0) + 1)
    result = dict(state="OK" if good else "PARTIAL", **counts, checked_at_ms=now)
    write_private(path, json.dumps(dict(activation_ms=source.discover_after_ms,
                                        checked_ms=now if good else previous,
                                        retry_at_ms=now + (min(3600000, (2 ** failures) * 60000) if failures else 0),
                                        failures=failures, result=result)).encode())
    return result
