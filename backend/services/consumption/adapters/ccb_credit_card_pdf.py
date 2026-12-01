"""Deterministic parser for the direct CCB supplemental PDF statement."""
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
import re

from pypdf import PdfReader

from backend.services.consumption.adapters.ccb_credit_card_eml import _table_transactions
from backend.services.consumption.adapters.common import mask_identity, normalized_text, parse_full_date
from backend.services.consumption.contracts import FieldAvailability, ParsedStatement, StatementBalance, StatementMetadata, source_file_hash

_DATE = r"20\d{2}[-/]\d{2}[-/]\d{2}"
_AMOUNT = r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)\.\d{2}"
_CURRENCY = r"[A-Z]{3}|\d{3}"
_ROW = re.compile(
    rf"^({_DATE})\s+({_DATE})\s+(\d{{4}}(?:/\d{{4}})?)\s+(.+?)\s+({_CURRENCY})\s+"
    rf"({_AMOUNT})\s+({_CURRENCY})\s+({_AMOUNT})$"
)
_BALANCE = re.compile(rf"^[^()]+\(([A-Z]{{3}})\)\s+" + r"\s+".join([f"({_AMOUNT})"] * 4) + "$")


def parse_ccb_credit_card_pdf(content: bytes, *, page_text=None) -> ParsedStatement:
    if not content.startswith(b"%PDF-"):
        raise ValueError("INVALID_CCB_PDF_SIGNATURE")
    pages = page_text if page_text is not None else (page.extract_text() for page in PdfReader(BytesIO(content)).pages)
    text = "\n".join(pages)
    statement = re.search(rf"Statement Date\s+({_DATE})", text)
    cycle = re.search(rf"Statement Cycle\s+({_DATE})\s*-\s*({_DATE})", text)
    due = re.search(rf"Payment Due Date\s+({_DATE})", text)
    if not (statement and cycle and due):
        raise ValueError("CCB_PDF_MISSING_LABELED_DATES")
    balances = []
    rows = []
    for line_number, raw in enumerate(text.splitlines(), 1):
        line = normalized_text(raw)
        if balance := _BALANCE.fullmatch(line):
            code, *amounts = balance.groups()
            balances.append(StatementBalance(code, *(Decimal(value.replace(",", "")) for value in amounts)))
        if re.match(rf"^{_DATE}\s+{_DATE}\b", line):
            row = _ROW.fullmatch(line)
            if not row:
                raise ValueError("CCB_PDF_UNPARSED_DETAIL_ROW")
            rows.append((line_number, list(row.groups())))
    if not rows or not balances or len({b.currency for b in balances}) != len(balances):
        raise ValueError("CCB_PDF_INCOMPLETE_TABLES")
    tails = {cells[2] for _, cells in rows}
    balance_card = re.search(r"^\s*\d{8}\*{4}(\d{4})\s+", text, flags=re.M)
    account = mask_identity(balance_card[1]) if balance_card else (
        mask_identity(next(iter(tails))) if len(tails) == 1 else None
    )
    parsed = _table_transactions([["Detail"], *(cells for _, cells in rows)], 1, account)
    if len(parsed) != len(rows):
        raise ValueError("CCB_PDF_DETAIL_LOSS")
    transactions = tuple(replace(row, source_row_identity=f"pdf-line-{number}",
                                 parser_provenance={**row.parser_provenance, "adapter": "ccb_credit_card_pdf",
                                                    "source_row": str(number),
                                                    **({"source_card_tails": cells[2]} if "/" in cells[2] else {})})
                         for (number, cells), row in zip(rows, parsed, strict=True))
    start, end = map(parse_full_date, cycle.groups())
    return ParsedStatement(StatementMetadata(
        "CCB", "CREDIT_CARD", "PDF", "ccb-credit-card-pdf-v1",
        statement_date=parse_full_date(statement[1]), payment_due_date=parse_full_date(due[1]),
        statement_period_start=start, statement_period_end=end, account_masked=account, instrument_masked=account,
        source_file_hash=source_file_hash(content),
        field_availability={
            "statement_date": FieldAvailability.AVAILABLE, "statement_period": FieldAvailability.AVAILABLE,
            "payment_due_date": FieldAvailability.AVAILABLE,
            "account_masked": FieldAvailability.AVAILABLE if account else FieldAvailability.SOURCE_UNAVAILABLE,
            "instrument_masked": FieldAvailability.AVAILABLE if account else FieldAvailability.SOURCE_UNAVAILABLE,
        },
    ), transactions, tuple(balances))
