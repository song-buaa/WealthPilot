"""Cross-format facts and conservative admission for CCB originals."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from backend.services.consumption.adapters.common import normalized_text
from backend.services.consumption.normalization.rules import classify_source


class QualityStatus(StrEnum):
    PASS = "PASS"
    PASS_WITH_WARNING = "PASS_WITH_WARNING"
    NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass(frozen=True)
class QualityAssessment:
    status: QualityStatus
    reasons: tuple[str, ...] = ()
    difference: Decimal | None = None
    source_row_identity: str | None = None


def ccb_facts(statement):
    meta = statement.metadata
    # Preserve multiplicity, both dates, card tail, both signed amounts and
    # the source description. No fuzzy merchant or prefix-only matching.
    rows = sorted((
        str(row.transaction_date), str(row.posting_date), row.instrument_masked or "",
        str(row.amount), row.currency, str(row.settlement_amount), row.settlement_currency or "",
        "".join(normalized_text(row.raw_description).split()).casefold(),
    ) for row in statement.transactions)
    summary = sorted((b.currency, str(b.previous), str(b.charges), str(b.credits), str(b.closing))
                     for b in statement.balances)
    return (str(meta.statement_date), str(meta.statement_period_start), str(meta.statement_period_end),
            str(meta.payment_due_date), tuple(summary), tuple(rows))


def reconciliation_errors(statement):
    meta = statement.metadata
    totals = defaultdict(lambda: [Decimal(0), Decimal(0)])
    errors = []
    if not (
        meta.statement_date and meta.statement_period_start and meta.statement_period_end
        and meta.payment_due_date and meta.account_masked
        and meta.statement_period_start <= meta.statement_period_end == meta.statement_date <= meta.payment_due_date
    ):
        errors.append("CCB_INCOMPLETE_STATEMENT_IDENTITY")
    if not statement.transactions or len({row.source_row_identity for row in statement.transactions}) != len(statement.transactions):
        errors.append("CCB_DETAIL_IDENTITY_UNPROVEN")
    for row in statement.transactions:
        if (
            row.settlement_amount is None or not row.settlement_currency or not row.instrument_masked
            or not row.transaction_date or not row.posting_date
            or row.currency == "XXX" or not row.amount.is_finite() or not row.settlement_amount.is_finite()
            or row.amount * row.settlement_amount < 0
        ):
            return (*errors, "CCB_INCOMPLETE_DETAIL_FACTS")
        if meta.statement_period_end and row.posting_date > meta.statement_period_end:
            errors.append("CCB_POSTING_AFTER_CYCLE")
        if row.settlement_amount >= 0:
            totals[row.settlement_currency][0] += row.settlement_amount
        else:
            totals[row.settlement_currency][1] -= row.settlement_amount
    if not statement.balances or len({s.currency for s in statement.balances}) != len(statement.balances):
        return (*errors, "CCB_SUMMARY_UNAVAILABLE")
    if set(totals) - {item.currency for item in statement.balances}:
        errors.append("CCB_MISSING_SETTLEMENT_CURRENCY_SUMMARY")
    for item in statement.balances:
        if item.previous + item.charges - item.credits != item.closing:
            errors.append(f"CCB_SUMMARY_EQUATION_{item.currency}")
        if totals[item.currency] != [item.charges, item.credits]:
            errors.append(f"CCB_DETAIL_SUMMARY_DIFFERENCE_{item.currency}")
    return tuple(dict.fromkeys(errors))


def assess_ccb(statement, witness=None) -> QualityAssessment:
    """Admit a credit discrepancy only with an exact cross-format witness."""
    errors = reconciliation_errors(statement)
    if not errors:
        return QualityAssessment(QualityStatus.PASS)
    review = QualityAssessment(QualityStatus.NEEDS_REVIEW, errors)
    if (
        errors != ("CCB_DETAIL_SUMMARY_DIFFERENCE_CNY",)
        or witness is None
        or witness.metadata.source_format == statement.metadata.source_format
        or witness.metadata.source_file_hash == statement.metadata.source_file_hash
        or witness.metadata.account_masked != statement.metadata.account_masked
        or reconciliation_errors(witness) != errors
        or ccb_facts(statement) != ccb_facts(witness)
    ):
        return review

    summary = next(balance for balance in statement.balances if balance.currency == "CNY")
    rows = [row for row in statement.transactions if row.settlement_currency == "CNY"]
    charges = sum(row.settlement_amount for row in rows if row.settlement_amount > 0)
    credits = -sum(row.settlement_amount for row in rows if row.settlement_amount < 0)
    difference = credits - summary.credits
    if charges != summary.charges or difference <= 0:
        return review
    matching_rows = [row for row in rows if row.settlement_amount == -difference]
    if len(matching_rows) != 1:
        return review
    row = matching_rows[0]
    if row.currency != "CNY" or row.amount != -difference:
        return review
    description = "".join(normalized_text(row.raw_description).split()).casefold()
    event_type = classify_source(
        raw_description=row.raw_description, account_type="CREDIT_CARD", source_amount=row.amount,
        source_section=row.parser_provenance.get("statement_section"),
    ).event_type
    if event_type == "CREDIT_CARD_REPAYMENT" and any(
        marker in description for marker in ("按卡转账还款", "信用卡还款", "信用卡自动还款")
    ):
        reason = "CCB_REPAYMENT_SUMMARY_DIFFERENCE"
    elif event_type == "REBATE" and description in {"ccbcxmuse1pctrebate", "ccbvisaapplepaycashback"}:
        reason = "CCB_REBATE_SUMMARY_DIFFERENCE"
    else:
        return review
    return QualityAssessment(QualityStatus.PASS_WITH_WARNING, (reason,), difference, row.source_row_identity)
