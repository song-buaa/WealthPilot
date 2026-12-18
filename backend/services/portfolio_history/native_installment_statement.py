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
    auth = str(message.get("Authentication-Results", "")).lower()
    if not (auth.startswith("mx.google.com;") and re.search(r"\bdmarc=pass\b", auth)
            and re.search(r"\bdkim=pass\b", auth)
            and re.search(r"\bheader\.from=cmbchina\.com(?:\s|;|$)", auth)):
        raise ValueError("INSTALLMENT_MAIL_AUTH_UNVERIFIED")
    part = message.get_body(preferencelist=("html",))
    if part is None:
        raise ValueError("INSTALLMENT_MAIL_BODY_UNVERIFIED")
    return parse_statement(part.get_content(), suffix=suffix)
