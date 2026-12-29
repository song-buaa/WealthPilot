"""Local decision evidence. The official deposit notice masks the native amount."""
import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from hashlib import sha256
import json
from pathlib import Path
import re

from .broker_reference import _read
from .daily_state import BJT
from .hsbc_evidence import _body
from .ibkr_hsbc import PAYEE
from .period_inputs import _account_aliases, _opaque
from .tiger_hsbc import _notices
from .weekly_returns import boundary

SENDER = "donotreply@clientam.com"
SUBJECT = "Deposit Activity Update"
MAX_LAG = timedelta(hours=4)


def _deposit_notice(body, native, recipient):
    doc = json.loads(body)
    if not re.fullmatch("[a-f0-9]{16}", doc["id"]):
        raise ValueError("IBKR_NOTICE_INVALID")
    raw = base64.b64decode(doc["raw"]+"="*(-len(doc["raw"]) % 4), altchars=b"-_", validate=True)
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    for name in ("To", "From", "Subject", "Date"):
        if len(mail.get_all(name, [])) != 1:
            raise ValueError("IBKR_NOTICE_AMBIGUOUS")
    for header, expected in (("To", recipient), ("From", SENDER)):
        address, = mail[header].addresses
        if address.addr_spec.casefold() != expected.casefold():
            raise ValueError("IBKR_NOTICE_BINDING")
    auth = " ".join(str(mail["Authentication-Results"]).split())
    if (not auth.startswith("mx.google.com;") or mail["Subject"] != SUBJECT
            or not re.search(r"; dkim=pass [^;]*header\.i=@clientam\.com(?: |;|$)", auth)
            or not re.search(r"; dmarc=pass [^;]*header\.from=clientam\.com(?: |;|$)", auth)):
        raise ValueError("IBKR_NOTICE_UNVERIFIED")
    observed = datetime.fromtimestamp(int(doc["internalDate"])/1000, timezone.utc)
    text = _body(mail)
    account = native[:1] + "****" + native[-4:]
    term = (f"HKD ******** Wire deposit for account {account}, processed on "
            f"{observed.astimezone(BJT).date()} for value date {observed.astimezone(BJT).date()} "
            f"was made available on {observed.astimezone(BJT).date()}.")
    if (len(native) < 6 or mail["Date"].datetime != observed or text.count(" Wire deposit ") != 1
            or term not in text):
        raise ValueError("IBKR_NOTICE_SCOPE_UNVERIFIED")
    return observed


def _receipt(session, folder, owner, period, bank):
    native, book = owner
    aliases = _account_aliases(session, book.portfolio_id)
    if (aliases.get(("IBKR", native)) != {book.account_ref}
            or any(key == "IBKR" and name != native and (name[:1], name[-4:]) == (native[:1], native[-4:])
                   for key, name in aliases)):
        raise ValueError("IBKR_ACCOUNT_AMBIGUOUS")
    cfg = json.loads(_read(folder / "consumption-gmail-sync.json"))
    folder = Path(cfg["archive"]) / "ibkr-deposit-evidence"
    if folder.is_symlink() or folder.resolve(strict=True) != folder or folder.stat().st_mode & 0o077:
        raise ValueError("IBKR_NOTICE_DIRECTORY_INVALID")
    found = []
    for path in folder.glob("*.json"):
        if not re.fullmatch("[a-f0-9]{64}", path.stem):
            raise ValueError("IBKR_NOTICE_PATH_INVALID")
        body = _read(path)
        if sha256(body).hexdigest() != path.stem:
            raise ValueError("IBKR_NOTICE_HASH_INVALID")
        when = datetime.fromtimestamp(int(json.loads(body)["internalDate"])/1000, timezone.utc)
        if boundary(period.start) <= when < boundary(period.end):
            found.append((_deposit_notice(body, native, cfg["hsbc_source"]["recipient"]), path.stem))
    (received, digest), = found
    if not timedelta() <= received-bank <= MAX_LAG:
        raise ValueError("IBKR_NOTICE_ORDER_UNVERIFIED")
    return received, digest


def deposit_leg(session, folder, owner, tiger_book, period, events, amount, rates):
    """Identify one debit, one dated confirmation and one independently reconciled HKD increase."""
    _, book = owner
    if not tiger_book or tiger_book.portfolio_id != book.portfolio_id or amount <= 0:
        raise ValueError("IBKR_ROUTE_OWNER_MISSING")
    notice, = [n for n in _notices(session, folder, tiger_book, period.start, period.end)
               if n["event"]["direction"] == "OUT" and PAYEE.fullmatch(n["counterparty"])]
    bank = notice["event"]
    leg, = [e for e in events if e.source_type == "HSBC_ONE" and e.transfer_ref
            and e.transfer_ref == bank["transfer_ref"]]
    if (leg.kind != "CASH_TRANSFER" or leg.quality != "FACT" or leg.direction != "OUT"
            or leg.transfer_scope != "UNKNOWN" or leg.included_in_event_ref or not leg.source_ref
            or leg.currency != "HKD" or bank["currency"] != "HKD"
            or leg.business_date != period.start or bank["business_date"] != period.start.isoformat()
            or leg.native_amount != -amount or Decimal(bank["native_amount"]) != -amount
            or sum(e.source_type == "HSBC_ONE" and e.currency == "HKD" and e.native_amount == -amount
                   for e in events) != 1):
        raise ValueError("IBKR_DEPOSIT_BANK_MISMATCH")
    sent = datetime.fromisoformat(bank["observed_at"])
    if not boundary(period.start) <= sent < boundary(period.end):
        raise ValueError("IBKR_DEPOSIT_NOTICE_OUTSIDE_WINDOW")
    received, digest = _receipt(session, folder, owner, period, sent)
    local = amount * rates(period.start, "HKD")
    if not local.is_finite() or local <= 0:
        raise ValueError("IBKR_FLOW_FX_UNAVAILABLE")
    return dict(kind="DEPOSIT", event_ref=_opaque("IBKR", book.account_ref, digest),
                counterparty_route="HSBC_ONE", bank_event_ref=leg.event_ref, bank_source_ref=leg.source_ref,
                business_date=period.start.isoformat(), observed_at=received.isoformat(), event_at=None,
                currency="HKD", amount=str(amount), amount_cny=str(local),
                qualification="REDACTED_AMOUNT_BOUND_BY_UNIQUE_BANK_AND_NATIVE_CASH_BRIDGE",
                evidence_refs=[digest, notice["archive_sha256"], leg.source_ref])
