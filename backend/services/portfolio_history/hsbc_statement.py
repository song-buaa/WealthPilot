"""Strict adapter for the English HSBC One statement with running cash balances."""
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
import re

from backend.services.portfolio_history.hsbc_balance import Statement

_NUMBER = re.compile(r"(?<![\d.])\d[\d,]*\.\d{2}(?![\d.])")
_DATE = re.compile(r"^\s{0,10}(?:(USD|HKD)\s+)?(\d{1,2} [A-Z][a-z]{2})(?![a-z])")
_ACCOUNT = re.compile(r"\b\d{3}-\d{6}-\d{3}\b")


def _amount(raw):
    return Decimal(raw.replace(",", ""))


def _one(pattern, text):
    matches = re.findall(pattern, text, re.M)
    if len(matches) != 1:
        raise ValueError("HSBC_STATEMENT_FIELD_UNVERIFIED")
    return matches[0]


def _day(short, ending):
    day = datetime.strptime(short + f" {ending.year}", "%d %b %Y").date()
    return day.replace(year=ending.year - 1) if day > ending else day


def parse_one_statement(pdf_bytes, matches_account):
    """Match the original bank account with the server's private mask binding."""
    # The PDF parser belongs to the Backend preview environment. Read-only
    # workers import the statement projection without downloading or parsing PDFs.
    from pypdf import PdfReader

    if not 0 < len(pdf_bytes) <= 5 * 1024 * 1024 or not pdf_bytes.startswith(b"%PDF-"):
        raise ValueError("HSBC_STATEMENT_INVALID_FILE")
    pdf = PdfReader(BytesIO(pdf_bytes), strict=True)
    if (pdf.is_encrypted and not pdf.decrypt("")) or not 1 <= len(pdf.pages) <= 12:
        raise ValueError("HSBC_STATEMENT_UNSUPPORTED_PDF")
    text = "\n".join(p.extract_text(extraction_mode="layout") for p in pdf.pages)
    if len(text) > 500_000 or not re.search(r"HSBC One", text, re.I):
        raise ValueError("HSBC_STATEMENT_UNSUPPORTED_TEMPLATE")
    dates = set(re.findall(r"^\s*(\d{1,2} [A-Z][a-z]+ 20\d{2})\s*$", text, re.M))
    if len(dates) != 1:
        raise ValueError("HSBC_STATEMENT_DATE_UNVERIFIED")
    ending = datetime.strptime(next(iter(dates)), "%d %B %Y").date()
    summary, sep, detail = text.partition("\nHKD Savings\n")
    if not sep:
        summary, sep, detail = re.split(r"(^\s*HKD Savings\s*$)", text, maxsplit=1, flags=re.M) if re.search(
            r"^\s*HKD Savings\s*$", text, re.M) else ("", "", "")
    cash_line = _one(r"^\s*(HKD Savings[ \t]+\d{3}-\d{6}-\d{3}[^\n]+)$", summary)
    account = _ACCOUNT.search(cash_line)[0]
    if not matches_account(account):
        raise ValueError("HSBC_STATEMENT_ACCOUNT_MISMATCH")
    equivalents = {}
    closing = {}
    equivalents["HKD"], closing["HKD"] = (_amount(m) for m in _NUMBER.findall(cash_line)[::-1])
    foreign = _one(r"^\s*([^\n]*\bUSD\b[^\n]*\d\.\d{6}[^\n]*)$", summary)
    ids = _ACCOUNT.findall(foreign)
    if ids and ids != [account]:
        raise ValueError("HSBC_STATEMENT_FOREIGN_ACCOUNT_UNVERIFIED")
    native, equivalent = [_amount(x) for x in _NUMBER.findall(foreign)]
    closing["USD"], equivalents["USD"] = native, equivalent
    declared = _amount(_one(r"^\s*Net Position[ \t]+([\d,]+\.\d{2})\s*$", summary))
    td_line = _one(r"^\s*(Time Deposit[ \t]+HKD[^\n]+)$", summary)
    td, td_equiv = [_amount(x) for x in _NUMBER.findall(td_line)]
    if td != td_equiv or declared != sum(equivalents.values()) + td:
        raise ValueError("HSBC_STATEMENT_TOTAL_UNRECONCILED")
    cash = detail.split("Time Deposits", 1)[0]
    components = []
    currency = "HKD"
    txn_date = None
    opening = {}
    rows = {"HKD": [], "USD": []}
    balances = {}
    first = None
    for raw in cash.splitlines():
        if raw.strip() == "Foreign Currency Savings":
            currency, txn_date = "USD", None
        match = _DATE.match(raw)
        if match:
            if match[1] and match[1] != currency:
                raise ValueError("HSBC_STATEMENT_UNSUPPORTED_CURRENCY")
            txn_date = _day(match[2], ending)
        if txn_date is None:
            continue
        nums = [(m.start(), _amount(m[0])) for m in _NUMBER.finditer(raw) if m.start() >= 110]
        if not nums:
            continue
        if "B/F BALANCE" in raw:
            if len(nums) != 1 or nums[0][0] < 180 or currency in opening:
                raise ValueError("HSBC_STATEMENT_OPENING_UNVERIFIED")
            opening[currency] = balances[currency] = nums[0][1]
            first = min(first or txn_date, txn_date)
            continue
        credits = [a for i, a in nums if 110 <= i < 142]
        debits = [a for i, a in nums if 142 <= i < 178]
        printed = [a for i, a in nums if i >= 178]
        if len(credits + debits) != 1 or len(printed) > 1 or currency not in balances:
            raise ValueError("HSBC_STATEMENT_ROW_UNVERIFIED")
        delta = sum(credits) - sum(debits)
        balances[currency] += delta
        if printed and printed[0] != balances[currency]:
            raise ValueError("HSBC_STATEMENT_RUNNING_BALANCE_MISMATCH")
        rows[currency].append(dict(date=txn_date, amount=delta, balance=balances[currency]))
    for currency in ("HKD", "USD"):
        components.append(dict(ref="savings-" + currency.lower(), kind="SAVINGS", currency=currency,
                               opening=opening[currency], closing=closing[currency], rows=rows[currency]))
    maturity = _one(r"^\s*(\d{1,2} [A-Z][a-z]{2} 20\d{2})[ \t]+[\d,]+\.\d{2}\s*$", detail.split("Time Deposits", 1)[1])
    rate = _amount(_one(r"^\s*\d{4}[ \t]+HKD[ \t]+[^\n]*?\s(\d+\.\d{6})%[ \t]+[^\n]*$", detail.split("Time Deposits", 1)[1])) if re.search(
        r"^\s*\d{4}[ \t]+HKD[ \t]+[^\n]*?\s(\d+\.\d{6})%[ \t]+[^\n]*$", detail.split("Time Deposits", 1)[1], re.M) else None
    components.append(dict(ref="term-hkd", kind="TIME_DEPOSIT", currency="HKD", closing=td,
                           maturity_date=datetime.strptime(maturity, "%d %b %Y").date(), annual_rate_percent=rate))
    return Statement(period_start=first, statement_date=ending, components=components)
