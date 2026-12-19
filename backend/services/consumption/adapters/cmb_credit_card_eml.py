"""招商银行信用卡 HTML 邮件 → normalized raw-statement contract."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from email import policy
from email.parser import BytesParser
import re

from backend.services.consumption.adapters.common import (
    mask_identity,
    normalized_text,
    parse_month_day_with_statement_anchor,
    unavailable_fields,
)
from backend.services.consumption.contracts import (
    FieldAvailability,
    NormalizedRawTransaction,
    ParsedStatement,
    StatementMetadata,
    StatementBalance,
    source_file_hash,
)


PARSER_VERSION = "cmb-credit-card-eml-v1"
_MONTH_DAY = re.compile(r"^(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$")
_MONEY = re.compile(r"^¥\s*([+-]?\d[\d,]*\.\d{2})$")
_SETTLEMENT = re.compile(r"^[+-]?\d[\d,]*\.\d{2}$")
_CARD_TAIL = re.compile(r"^\d{4}$")
_SECTIONS = {
    "还款": "CREDIT_CARD_REPAYMENT",
    "退款": "REFUND",
    "消费": "CONSUMPTION",
    "分期": "INSTALLMENT",
}


def _message_html(source_bytes: bytes) -> str:
    message = BytesParser(policy=policy.default).parsebytes(source_bytes)
    html_parts: list[str] = []
    for part in message.walk():
        if part.is_multipart() or part.get_content_type() != "text/html":
            continue
        try:
            html_parts.append(part.get_content())
        except Exception:
            html_parts.append(
                (part.get_payload(decode=True) or b"").decode(
                    part.get_content_charset() or "utf-8", errors="replace"
                )
            )
    return "\n".join(html_parts)


def _message_lines(source_bytes: bytes) -> list[str]:
    html = _message_html(source_bytes)
    if not html:
        return []
    from bs4 import BeautifulSoup

    return [
        normalized_text(value)
        for value in BeautifulSoup(html, "html.parser").get_text("\n", strip=True).splitlines()
        if normalized_text(value)
    ]


def _statement_anchor(lines: list[str]) -> date | None:
    for value in lines:
        match = re.search(r"(20\d{2})/(\d{2})/(\d{2})-(20\d{2})/(\d{2})/(\d{2})", value)
        if match:
            return date(int(match.group(4)), int(match.group(5)), int(match.group(6)))
    return None


def _decimal(value: str) -> Decimal:
    match = _MONEY.fullmatch(value)
    if match:
        value = match.group(1)
    return Decimal(value.replace(",", "")).quantize(Decimal("0.01"))


def parse_cmb_credit_card_eml(
    source_bytes: bytes,
    source_metadata: dict[str, str] | None = None,
) -> ParsedStatement:
    """Parse the bank's sequential HTML-detail cells without semantic inference."""
    del source_metadata
    lines = _message_lines(source_bytes)
    anchor = _statement_anchor(lines)
    transactions: list[NormalizedRawTransaction] = []
    from bs4 import BeautifulSoup

    document = BeautifulSoup(_message_html(source_bytes), "html.parser")
    eligible = "个人消费卡账户" in lines and not any("招贷账户" in line for line in lines[:12])
    period = next((line for line in lines if re.fullmatch(r"20\d{2}/\d{2}/\d{2}-20\d{2}/\d{2}/\d{2}", line)), None)
    start = date.fromisoformat(period.split("-")[0].replace("/", "-")) if period else None
    due = next((date.fromisoformat(line.replace("/", "-")) for line in lines
                if re.fullmatch(r"20\d{2}/\d{2}/\d{2}", line)), None)
    dom_rows = []
    summary_rows = []
    for element in document.find_all("tr"):
        cells = element.find_all(["td", "th"], recursive=False)
        if not cells or any(cell.find("table") for cell in cells):
            continue
        data = [normalized_text(cell.get_text(" ", strip=True)) for cell in cells]
        if len(data) == 8 and any(_MONTH_DAY.fullmatch(cell) for cell in data[1:3]):
            dom_rows.append(data)
        if len(data) == 7 and not data[0] and all(_MONEY.fullmatch(cell) for cell in data[1:]):
            summary_rows.append(tuple(map(_decimal, data[1:])))
    section: str | None = None
    source_section: str | None = None
    index = 0
    while index < len(lines):
        value = lines[index]
        if value in _SECTIONS:
            section = _SECTIONS[value]
            source_section = value
            index += 1
            continue
        if section is None or not _MONTH_DAY.fullmatch(value):
            index += 1
            continue

        transaction_token = value
        next_index = index + 1
        posting_token: str | None = None
        if next_index < len(lines) and _MONTH_DAY.fullmatch(lines[next_index]):
            posting_token = lines[next_index]
            next_index += 1
        if next_index + 2 >= len(lines):
            index += 1
            continue
        description, amount_token, card_tail = lines[next_index:next_index + 3]
        if not description or not _MONEY.fullmatch(amount_token) or not _CARD_TAIL.fullmatch(card_tail):
            index += 1
            continue

        next_index += 3
        currency, region = "CNY", ""
        if next_index < len(lines) and re.fullmatch(r"[A-Z]{2,3}", lines[next_index]):
            token = lines[next_index]
            if token in {"CN", "HK", "MO", "TW"}:
                region = token
            else:
                currency = token
            next_index += 1
        amount = _decimal(amount_token)
        settlement_amount = amount
        if next_index < len(lines) and _SETTLEMENT.fullmatch(lines[next_index]):
            settlement_amount = _decimal(lines[next_index])
            next_index += 1
        transaction_date = parse_month_day_with_statement_anchor(
            f"{transaction_token[:2]}/{transaction_token[2:]}", anchor=anchor
        )
        posting_date = parse_month_day_with_statement_anchor(
            f"{posting_token[:2]}/{posting_token[2:]}", anchor=anchor
        ) if posting_token else None
        row_index = len(transactions) + 1
        actual_section = section
        if section == "INSTALLMENT":
            if "财政贴息" in description:
                actual_section = "INSTALLMENT_SUBSIDY"
            elif "利息" in description or "手续费" in description:
                actual_section = "FEE_INTEREST"
            elif "本金" in description:
                actual_section = "INSTALLMENT_PRINCIPAL"
        transactions.append(NormalizedRawTransaction(
            source_row_index=row_index,
            source_row_identity=f"html-sequence-row-{row_index}",
            transaction_date=transaction_date,
            transaction_date_availability=FieldAvailability.AVAILABLE if transaction_date else FieldAvailability.AMBIGUOUS,
            posting_date=posting_date,
            posting_date_availability=FieldAvailability.AVAILABLE if posting_date else FieldAvailability.SOURCE_UNAVAILABLE,
            amount=amount,
            currency=currency,
            raw_description=description,
            account_masked=mask_identity(card_tail),
            instrument_masked=mask_identity(card_tail),
            settlement_amount=settlement_amount,
            settlement_currency="CNY",
            parser_provenance={
                "adapter": "cmb_credit_card_eml",
                "source_row": str(row_index),
                "date_year_resolution": "statement_period_end_year_anchor",
                "statement_section": actual_section,
                "source_section": source_section,
                "source_region": region,
            },
            field_availability={
                **unavailable_fields("balance", "counterparty", "mcc"),
                "settlement_amount": FieldAvailability.AVAILABLE,
                "settlement_currency": FieldAvailability.AVAILABLE,
            },
        ))
        index = next_index

    identity = next((row.instrument_masked for row in transactions if row.instrument_masked), None)
    balances = ()
    if len(summary_rows) == 1:
        due_amount, previous, payment, charges, adjustment, interest = summary_rows[0]
        balances = (StatementBalance("CNY", previous, charges + interest, payment + adjustment, due_amount),)
    # The automatic path requires an independent DOM row count and an exact
    # monetary comparison with the ordered rows. Flat historical EML remains readable.
    verified = eligible and len(dom_rows) == len(transactions) and all(
        _MONEY.fullmatch(cells[4]) and _SETTLEMENT.fullmatch(cells[7])
        and _decimal(cells[4]) == row.amount and _decimal(cells[7]) == row.settlement_amount
        and _CARD_TAIL.fullmatch(cells[5]) and mask_identity(cells[5]) == row.instrument_masked
        and cells[3] == row.raw_description
        and (not cells[1] or _MONTH_DAY.fullmatch(cells[1]))
        and (not cells[2] or _MONTH_DAY.fullmatch(cells[2]))
        and cells[6] == row.parser_provenance["source_region"]
        for cells, row in zip(dom_rows, transactions)
    )
    if verified:
        def row_date(token):
            return parse_month_day_with_statement_anchor(f"{token[:2]}/{token[2:]}", anchor=anchor) if token else None

        transactions = [replace(
            row, transaction_date=row_date(cells[1]), posting_date=row_date(cells[2]),
            transaction_date_availability=FieldAvailability.AVAILABLE if cells[1] else FieldAvailability.SOURCE_UNAVAILABLE,
            posting_date_availability=FieldAvailability.AVAILABLE if cells[2] else FieldAvailability.SOURCE_UNAVAILABLE,
        ) for cells, row in zip(dom_rows, transactions)]
    return ParsedStatement(
        metadata=StatementMetadata(
            institution="CMB",
            statement_type="CREDIT_CARD",
            source_format="EML",
            parser_version=PARSER_VERSION,
            statement_date=anchor,
            statement_period_start=start,
            statement_period_end=anchor if start else None,
            payment_due_date=due,
            account_masked=identity,
            instrument_masked=identity,
            source_file_hash=source_file_hash(source_bytes),
            field_availability={
                "statement_date": FieldAvailability.AVAILABLE if anchor else FieldAvailability.SOURCE_UNAVAILABLE,
                "payment_due_date": FieldAvailability.AVAILABLE if due else FieldAvailability.SOURCE_UNAVAILABLE,
                "statement_period": FieldAvailability.AVAILABLE if start else FieldAvailability.SOURCE_UNAVAILABLE,
                "cmb_dom_reconciliation": FieldAvailability.AVAILABLE if verified else FieldAvailability.AMBIGUOUS,
                "account_masked": FieldAvailability.AVAILABLE if identity else FieldAvailability.SOURCE_UNAVAILABLE,
                "instrument_masked": FieldAvailability.AVAILABLE if identity else FieldAvailability.SOURCE_UNAVAILABLE,
            },
        ),
        transactions=tuple(transactions),
        balances=balances,
    )


def cmb_eml_errors(statement: ParsedStatement) -> tuple[str, ...]:
    meta = statement.metadata
    if (meta.field_availability.get("cmb_dom_reconciliation") != FieldAvailability.AVAILABLE
            or not (meta.statement_period_start and meta.statement_period_end and meta.payment_due_date)
            or not meta.statement_period_start <= meta.statement_period_end < meta.payment_due_date
            or not statement.transactions or len(statement.balances) != 1):
        return ("CMB_HTML_SOURCE_FACTS_UNVERIFIED",)
    positive = {"CONSUMPTION", "INSTALLMENT_PRINCIPAL", "FEE_INTEREST"}
    negative = {"REFUND", "CREDIT_CARD_REPAYMENT", "INSTALLMENT_SUBSIDY"}
    for row in statement.transactions:
        section = row.parser_provenance["statement_section"]
        if (row.currency != "CNY" or row.settlement_currency != "CNY" or not row.instrument_masked
                or row.amount != row.settlement_amount or not (row.transaction_date or row.posting_date)
                or (row.transaction_date and row.transaction_date > meta.statement_period_end)
                or (row.posting_date and row.posting_date > meta.statement_period_end)
                or not ((section in positive and row.amount > 0) or (section in negative and row.amount < 0))):
            return ("CMB_HTML_AMOUNT_OR_SECTION_UNVERIFIED",)
    summary, = statement.balances
    debits = sum(row.amount for row in statement.transactions if row.amount > 0)
    credits = -sum(row.amount for row in statement.transactions if row.amount < 0)
    if (debits != summary.charges or credits != summary.credits
            or summary.previous + debits - credits != summary.closing):
        return ("CMB_HTML_SUMMARY_MISMATCH",)
    return ()
