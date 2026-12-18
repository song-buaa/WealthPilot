"""Read the independent e招贷 statement without treating it as consumption."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
import re
import unicodedata


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ignored = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignored += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.ignored = max(0, self.ignored - 1)

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


@dataclass(frozen=True)
class Installment:
    transaction_date: str
    posted_date: str
    current_period: int
    total_periods: int
    principal: Decimal
    interest: Decimal

    @property
    def estimated_remaining_principal(self):
        return self.principal * (self.total_periods - self.current_period + 1)


def parse_statement(html, *, suffix):
    """Require the independent lender statement, paired entries and total tie-out."""
    if len(html) > 1024 * 1024 or not re.fullmatch(r"\d{4}", suffix):
        raise ValueError("INSTALLMENT_STATEMENT_UNVERIFIED")
    parser = _Text()
    parser.feed(html)
    body = " ".join(unicodedata.normalize("NFKC", " ".join(parser.parts)).split())
    if not re.search(r"E招贷账户\s*\d{1,2}月账单", body, re.I):
        raise ValueError("INSTALLMENT_STATEMENT_UNVERIFIED")
    header = re.search(r"(\d{4}/\d{2}/\d{2})\s*-\s*(\d{4}/\d{2}/\d{2})\s+¥\s*([\d,]+\.\d{2})\s+¥\s*[\d,]+\.\d{2}\s+(\d{4}/\d{2}/\d{2})", body)
    if not header:
        raise ValueError("INSTALLMENT_STATEMENT_HEADER_UNVERIFIED")
    rows = {}
    for m in re.finditer(r"(\d{4})\s+(\d{4})\s+e招贷\s+(本金|分期利息)\s+第(\d+)/(\d+)期\s+¥\s*([\d,]+\.\d{2})\s+(\d{4})", body, re.I):
        trans, posted, kind, current, total, amount, card = m.groups()
        if card != suffix or not 1 <= int(current) <= int(total) <= 120:
            raise ValueError("INSTALLMENT_ACCOUNT_OR_PERIOD_UNVERIFIED")
        key = (trans, posted, int(current), int(total))
        row = rows.setdefault(key, {})
        if kind in row:
            raise ValueError("INSTALLMENT_DUPLICATE_ROW")
        row[kind] = Decimal(amount.replace(",", ""))
    if not rows or any(set(r) != {"本金", "分期利息"} for r in rows.values()):
        raise ValueError("INSTALLMENT_COMPONENT_UNVERIFIED")
    installments = [Installment(*k, v["本金"], v["分期利息"]) for k, v in sorted(rows.items())]
    due = Decimal(header[3].replace(",", ""))
    if due != sum((r.principal + r.interest for r in installments), Decimal(0)):
        raise ValueError("INSTALLMENT_TOTAL_UNVERIFIED")
    return dict(period_start=date.fromisoformat(header[1].replace("/", "-")),
                period_end=date.fromisoformat(header[2].replace("/", "-")),
                due_date=date.fromisoformat(header[4].replace("/", "-")), due_amount=due,
                estimated_remaining_principal=sum((r.estimated_remaining_principal for r in installments), Decimal(0)),
                quality="ESTIMATE", installments=installments)


def parse_mail(raw, *, sender, suffix):
    from email import policy
    from email.parser import BytesParser

    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("INSTALLMENT_MAIL_LIMIT")
    message = BytesParser(policy=policy.default).parsebytes(raw)
    addresses = getattr(message["From"], "addresses", ())
    if (len(message.get_all("From", [])) != 1 or len(addresses) != 1
            or addresses[0].addr_spec.casefold() != sender.casefold()
            or len(message.get_all("Subject", [])) != 1
            or unicodedata.normalize("NFKC", str(message["Subject"])).casefold() != "招商银行信用卡e招贷账单"):
        raise ValueError("INSTALLMENT_MAIL_IDENTITY_UNVERIFIED")
    auth = str(message.get("Authentication-Results", "")).strip().lower()
    if not (auth.startswith("mx.google.com;") and re.search(r"\bdmarc=pass\b", auth)
            and re.search(r"\bdkim=pass\b", auth)
            and re.search(r"\bheader\.from=cmbchina\.com(?:\s|;|$)", auth)):
        raise ValueError("INSTALLMENT_MAIL_AUTH_UNVERIFIED")
    part = message.get_body(preferencelist=("html",))
    if part is None:
        raise ValueError("INSTALLMENT_MAIL_BODY_UNVERIFIED")
    return parse_statement(part.get_content(), suffix=suffix)


def poll_installment_archive(gmail, engine, folder, config, *, now):
    """Poll independent e招贷 statements; retain verified original and update estimate only."""
    from base64 import urlsafe_b64decode
    from datetime import datetime, timedelta, timezone
    from hashlib import sha256
    import json
    from pathlib import Path
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from app.models import WealthItem
    from app.shared_sqlite import private_file
    from backend.services.consumption.gmail_auth import private_directory, write_private
    from backend.services.manual_wealth import _version
    from backend.services.wealth_service import registered_bank_identity
    from .native_bank_binding import PREFIX, confirm_baseline, record_fact
    from .native_bank_notices import Notice

    pid, item_id = config["portfolio_id"], config["item_id"]
    sender, suffix = config["sender"], config["suffix"]
    if item_id != 14 or not re.fullmatch(r"[a-z0-9._+-]+@message\.cmbchina\.com", sender):
        raise ValueError("INSTALLMENT_SOURCE_UNVERIFIED")
    folder = private_directory(Path(folder))
    status_path = folder / "status.json"
    status = json.loads(private_file(status_path).read_bytes()) if status_path.exists() else {}
    if status and now - datetime.fromisoformat(status["checked_at"]) < timedelta(hours=12):
        return {"state": "RECENTLY_CHECKED"}
    response = gmail.get("", q=f'from:{sender} subject:"ｅ招贷账单" newer_than:60d -in:spam -in:trash', maxResults=20)
    if response.get("nextPageToken"):
        raise ValueError("INSTALLMENT_MAIL_SCAN_INCOMPLETE")
    reports = []
    for row in response.get("messages", []):
        mid = row["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", mid):
            raise ValueError("INSTALLMENT_MAIL_ID_UNVERIFIED")
        data = gmail.get("/" + mid, format="raw", fields="id,internalDate,labelIds,raw")
        if data["id"] != mid or {"SPAM", "TRASH"}.intersection(data.get("labelIds", [])):
            raise ValueError("INSTALLMENT_MAIL_ID_UNVERIFIED")
        encoded = data["raw"]
        if len(encoded) > 2800000:
            raise ValueError("INSTALLMENT_MAIL_LIMIT")
        raw = urlsafe_b64decode(encoded + "="*(-len(encoded)%4))
        bill = parse_mail(raw, sender=sender, suffix=suffix)
        received = datetime.fromtimestamp(int(data["internalDate"]) / 1000, timezone.utc).astimezone(now.tzinfo)
        if received > now or bill["period_end"] > received.date():
            raise ValueError("INSTALLMENT_MAIL_CLOCK_UNVERIFIED")
        reports.append((bill["period_end"], received, sha256(raw).hexdigest(), raw, bill))
    if not reports:
        write_private(status_path, json.dumps(dict(state="OK", checked_at=now.isoformat(), found=0)).encode())
        return {"state": "OK", "found": 0}
    latest = max(r[0] for r in reports)
    candidates = [r for r in reports if r[0] == latest]
    if len({r[2] for r in candidates}) != 1:
        raise ValueError("INSTALLMENT_STATEMENT_CONFLICT")
    _, received, digest, raw, bill = candidates[0]
    with Session(engine) as session:
        item = session.get(WealthItem, item_id)
        if item is None or item.portfolio_id != pid or registered_bank_identity(item) != config["item_identity"]:
            raise ValueError("INSTALLMENT_ACCOUNT_UNVERIFIED")
        base_raw = session.execute(text(
            "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
            "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.item_id')=:item "
            "ORDER BY rowid DESC LIMIT 1"), dict(pid=pid, prefix=PREFIX+"%", item=item_id)).scalar()
        if base_raw is None:
            raise ValueError("INSTALLMENT_BASELINE_REQUIRED")
        base = json.loads(base_raw)
        version = _version(item)
    if base.get("scope") != "LOAN_ESTIMATE" or base.get("previous_version") != version:
        raise ValueError("INSTALLMENT_BASELINE_CHANGED")
    previous_end = date.fromisoformat(config["initial_period_end"])
    if base["confirmation_ref"].startswith("GMAIL_INSTALLMENT:"):
        previous_end = date.fromisoformat(base["confirmation_ref"].split(":")[1])
    if latest < previous_end:
        write_private(status_path, json.dumps(dict(state="OLDER_STATEMENT", checked_at=now.isoformat())).encode())
        return {"state": "OLDER_STATEMENT"}
    archive = folder / (digest+".eml")
    if not archive.exists():
        write_private(archive, raw)
    if sha256(private_file(archive).read_bytes()).hexdigest() != digest:
        raise ValueError("INSTALLMENT_ARCHIVE_CONFLICT")
    if latest > previous_end:
        with Session(engine) as session:
            base = confirm_baseline(session, portfolio_id=pid, item_id=item_id,
                                    expected_identity=config["item_identity"], expected_version=version,
                                    amount=bill["estimated_remaining_principal"], confirmed_at=received,
                                    confirmation_ref=f"GMAIL_INSTALLMENT:{latest.isoformat()}:{digest}", scope="LOAN_ESTIMATE")
    elif Decimal(base["amount"]) != bill["estimated_remaining_principal"]:
        raise ValueError("INSTALLMENT_ESTIMATE_DISAGREES")
    due_at = datetime.combine(bill["due_date"], datetime.min.time(), tzinfo=now.tzinfo)
    with Session(engine) as session:
        record_fact(session, portfolio_id=pid, baseline_ref=base["key"],
                    fact=Notice("DUE", bill["due_amount"], due_at, digest, f"wealth:{item_id}",
                                time_precision="DATE", observed_at=received, obligation_ref="installment-bill"))
    write_private(status_path, json.dumps(dict(state="OK", checked_at=now.isoformat(),
                                               period_end=latest.isoformat())).encode())
    return {"state": "OK", "found": 1}
