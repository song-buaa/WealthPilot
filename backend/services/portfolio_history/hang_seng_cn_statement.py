"""Hang Seng China Chinese combined statements for explicitly bound cash accounts."""
from datetime import datetime
from decimal import Decimal
from io import BytesIO
import re

from .hsbc_balance import Statement

_DATE = r"\d{2}/\d{2}/\d{4}"
_ACCOUNT = r"[0-9]{3}-[0-9]{5,9}-[0-9]{3}"
_MONEY = re.compile(r"(?<![\d.])[0-9][\d,]*\.\d{2}(?![\d.])")
_CURRENCY = {"人民币": "CNY", "美元": "USD", "港币": "HKD", "港元": "HKD"}
_SECTION = re.compile(r"^\s*(?:结单结算|结单储蓄|现汇结单储蓄)[帐账]户[ \t]+(" + _ACCOUNT + r")\s*$", re.M)


def _day(value):
    return datetime.strptime(value, "%d/%m/%Y").date()


def _decimal(value):
    return Decimal(value.replace(",", ""))


def _component(detail, ref, currency, declared):
    opening = ending = current_day = first_day = None
    rows = []
    balance = Decimal(0)
    for line in detail.splitlines():
        raw = re.match(r"^\s*(" + _DATE + r")\s+", line)
        if raw:
            current_day = _day(raw[1])
        nums = [(n.start(), _decimal(n[0])) for n in _MONEY.finditer(line) if n.start() >= 125]
        if re.match(r"^\s*本期结余", line):
            if len(nums) != 1 or nums[0][0] < 196 or ending is not None:
                raise ValueError("HANG_SENG_STATEMENT_CLOSE_UNVERIFIED")
            ending = nums[0][1]
            break
        if not nums:
            continue
        if "承上结余" in line:
            if len(nums) != 1 or nums[0][0] < 196 or opening is not None or not current_day:
                raise ValueError("HANG_SENG_STATEMENT_OPEN_UNVERIFIED")
            opening = balance = nums[0][1]
            first_day = current_day
            continue
        credits = [v for pos, v in nums if pos < 158]
        debits = [v for pos, v in nums if 158 <= pos < 196]
        printed = [v for pos, v in nums if pos >= 196]
        if not current_day or opening is None or len(credits + debits) != 1 or len(printed) > 1:
            raise ValueError("HANG_SENG_STATEMENT_ROW_UNVERIFIED")
        delta = sum(credits, Decimal(0)) - sum(debits, Decimal(0))
        balance += delta
        if printed and printed[0] != balance:
            raise ValueError("HANG_SENG_STATEMENT_RUNNING_BALANCE_MISMATCH")
        rows.append(dict(date=current_day, amount=delta, balance=balance))
    if opening is None or ending is None or ending != balance or ending != declared:
        raise ValueError("HANG_SENG_STATEMENT_CLOSING_MISMATCH")
    return first_day, dict(ref=ref, kind="SAVINGS", currency=currency, opening=opening,
                           closing=ending, rows=rows)


def parse_hang_seng_statement(pdf_bytes, bindings):
    """Each private binding is (full account, ISO currency) mapped to an opaque component."""
    from pypdf import PdfReader

    if not pdf_bytes.startswith(b"%PDF-") or len(pdf_bytes) > 4 * 1024 * 1024:
        raise ValueError("HANG_SENG_STATEMENT_INVALID_FILE")
    reader = PdfReader(BytesIO(pdf_bytes), strict=True)
    if (reader.is_encrypted and not reader.decrypt("")) or not 1 <= len(reader.pages) <= 12:
        raise ValueError("HANG_SENG_STATEMENT_FILE_UNSUPPORTED")
    doc = "\n".join(page.extract_text(extraction_mode="layout", layout_mode_strip_rotated=True)
                    for page in reader.pages)
    days = set(re.findall(r"结单日期[ \t]+(" + _DATE + r")", doc))
    if len(days) != 1 or not bindings or len(set(bindings.values())) != len(bindings):
        raise ValueError("HANG_SENG_STATEMENT_SCOPE_UNVERIFIED")
    ending = _day(next(iter(days)))
    matches = list(_SECTION.finditer(doc))
    if not matches:
        raise ValueError("HANG_SENG_STATEMENT_TEMPLATE_UNVERIFIED")
    totals = {}
    for m in re.finditer(r"^\s*(人民币|美元|港币|港元)[ \t]+(" + _ACCOUNT +
                         r")[ \t]+([\d,]+\.\d{2})[ \t]+[\d,]+\.\d{2}\s*$", doc[:matches[0].start()], re.M):
        key = (m[2], _CURRENCY[m[1]])
        if key in totals:
            raise ValueError("HANG_SENG_STATEMENT_ACCOUNT_AMBIGUOUS")
        totals[key] = _decimal(m[3])
    result, starts = [], []
    for account, currency in sorted(bindings):
        indices = [i for i, m in enumerate(matches) if m[1] == account]
        if (account, currency) not in totals or len(indices) != 1:
            raise ValueError("HANG_SENG_STATEMENT_ACCOUNT_UNVERIFIED")
        i = indices[0]
        section = doc[matches[i].end():matches[i+1].start() if i+1 < len(matches) else len(doc)]
        names = [v for label, v in _CURRENCY.items() if re.search(r"^\s*" + label + r"\s*$", section, re.M)]
        if names != [currency]:
            raise ValueError("HANG_SENG_STATEMENT_CURRENCY_UNVERIFIED")
        start, item = _component(section, bindings[account, currency], currency, totals[account, currency])
        starts.append(start)
        result.append(item)
    return Statement(period_start=min(starts), statement_date=ending, components=result)
