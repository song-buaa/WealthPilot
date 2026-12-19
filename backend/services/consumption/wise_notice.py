"""Verified Wise templates as observations, without ledger write authority."""
from dataclasses import dataclass
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from html.parser import HTMLParser
import re

VERSION = "wise-mail-observation.v1"
MONEY = r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,12})(?:\.[0-9]{1,2})?)\s+([A-Z]{3})"
TRANSFER_ID = r"汇款编号[：:]\s*#([0-9]{4,24})"


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "style", "script"}:
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


@dataclass(frozen=True)
class Observation:
    template: str
    currency: str
    credited_amount: Decimal
    transfer_id: str | None = None
    stated_amount: Decimal | None = None
    fee_amount: Decimal | None = None
    # Notification date and IMAP INTERNALDATE are held by the source receipt.
    # None of the verified templates states a bank-effective clock.
    quality: str = "OBSERVATION_ONLY"

    def business_key(self, *, verified_account_ref):
        """Candidate identity for manual reconciliation across mail channels."""
        if not self.transfer_id or not verified_account_ref:
            return None
        return sha256(f"wise:transfer:{verified_account_ref}:{self.transfer_id}".encode()).hexdigest()


def _number(value):
    return Decimal(value.replace(",", ""))


def parse_observation(raw: bytes):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if message.defects:
        return None
    sender = message["From"]
    addresses = getattr(sender, "addresses", ())
    if len(addresses) != 1 or getattr(sender, "defects", ()) or addresses[0].addr_spec.lower() not in {
        "noreply@wise.com", "no-reply@wise.com",
    }:
        return None
    part = message.get_body(preferencelist=("html",))
    if part is None or part.defects:
        return None
    parser = _VisibleText()
    parser.feed(part.get_content(errors="replace"))
    parser.close()
    body = " ".join(parser.parts)
    subject = str(message["Subject"] or "").strip()
    if subject == "Money added to your account":
        result = re.search(rf"You added {MONEY} to your account\.\s+And it’s ready to be used\.", body)
        if result:
            return Observation("TOP_UP_EN", result[2], _number(result[1]))
    if subject == "资金已充入您的账户":
        result = re.search(rf"您已向您的账户充入 {MONEY}。\s+现在您可以使用这笔金额进行交易。", body)
        if result:
            return Observation("TOP_UP_ZH", result[2], _number(result[1]))
    if subject.startswith("已收到来自 ") and subject.endswith(" 的汇款"):
        result = re.search(rf"已收到的金额[：:]\s*{MONEY}", body)
        identity = re.search(TRANSFER_ID, body)
        if result and identity and "款项已存入您的账户，可供您随时使用。" in body:
            return Observation("CREDIT_RECEIVED_ZH", result[2], _number(result[1]), identity[1])
    if title_id := re.fullmatch(r"汇款已发送\(#([0-9]{4,24})\)", subject):
        credited = re.search(rf"{MONEY} 现已存入您的账户。", body)
        stated = re.search(rf"(?<!\w)金额[：:]\s*{MONEY}", body)
        fee = re.search(rf"Wise 手续费[：:]\s*{MONEY}", body)
        identity = re.search(TRANSFER_ID, body)
        if (credited and stated and fee and identity and title_id[1] == identity[1]
                and credited[2] == stated[2] == fee[2]):
            return Observation("TRANSFER_DELIVERY_CREDIT_ZH", credited[2], _number(credited[1]), identity[1],
                               _number(stated[1]), _number(fee[1]))
    return None
