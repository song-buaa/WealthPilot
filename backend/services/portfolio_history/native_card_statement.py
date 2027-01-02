"""Read-only ordinary CMB card comparison. No postings, category inference or rebasing."""
from collections import Counter, defaultdict
from datetime import datetime
import json
import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .native_bank_binding import EVENT_PREFIX, current_reference
from .native_bank_notices import project_amount
from app.models import WealthItem

LOCAL = ZoneInfo("Asia/Shanghai")


def compare_ordinary(statement, *, suffix, boundary, opening, notices, as_of):
    """The monthly total is a statement boundary, never an intraday clock."""
    from backend.services.consumption.adapters.cmb_credit_card_eml import cmb_eml_errors
    from backend.services.consumption.adapters.common import mask_identity

    meta = statement.metadata
    start, end = meta.statement_period_start, meta.statement_period_end
    masked = mask_identity(suffix)
    if (not masked or not suffix.isascii() or not suffix.isdigit() or len(suffix) != 4
            or boundary.utcoffset() is None or as_of.utcoffset() is None or boundary >= as_of
            or meta.institution != "CMB" or meta.statement_type != "CREDIT_CARD" or meta.source_format != "EML"
            or meta.account_masked != masked or meta.instrument_masked != masked or meta.statement_date != end
            or cmb_eml_errors(statement) or end >= as_of.astimezone(LOCAL).date()):
        raise ValueError("CARD_UNVERIFIED_STATEMENT")
    balance, = statement.balances
    if balance.currency != "CNY" or end <= boundary.astimezone(LOCAL).date():
        raise ValueError("CARD_PRIOR_OR_FOREIGN_STATEMENT")
    posted, observed, sections = Counter(), Counter(), Counter()
    # Settlement dates select the statement. A transaction date is a matching
    # hint only. Do not assume an older carried line was absent from the anchor.
    carry = 0
    posting_hints = Counter()
    for row in statement.transactions:
        section = row.parser_provenance["statement_section"]
        if (row.instrument_masked != masked or row.account_masked != masked
                or row.currency != "CNY" or row.settlement_currency != "CNY"
                or row.settlement_amount != row.amount or not row.posting_date
                or not start <= row.posting_date <= end):
            raise ValueError("CARD_LINE_UNBOUND")
        sections[section] += 1
        if not row.transaction_date or row.transaction_date <= boundary.astimezone(LOCAL).date():
            carry += 1
        if section in {"CREDIT_CARD_REPAYMENT", "CONSUMPTION"} and row.transaction_date:
            posted[(row.transaction_date, row.amount)] += 1
        elif section == "CREDIT_CARD_REPAYMENT" and not row.transaction_date:
            # Some statements only show the bank posting date for repayments.
            # Count the candidate separately, never upgrade it to a match.
            posting_hints[row.posting_date, row.amount] += 1

    events, identifiers = [], {}
    minutes = defaultdict(set)
    late = 0
    for event in notices:
        if event.source_ref in identifiers:
            if event != identifiers[event.source_ref]:
                raise ValueError("CARD_RECEIPT_CONFLICT")
            continue
        identifiers[event.source_ref] = event
        if (not event.source_ref or event.account_ref != notices[0].account_ref or not event.account_ref
                or event.kind not in {"CARD_PAYMENT", "CARD_CHARGE"} or not event.observed_at
                or event.observed_at.utcoffset() is None or event.business_at.utcoffset() is None
                or event.business_at > event.observed_at or event.time_precision != "MINUTE"
                or event.kind == "CARD_PAYMENT" and not event.obligation_ref):
            raise ValueError("CARD_UNVERIFIED_EVENT")
        if event.observed_at > as_of or event.business_at < boundary:
            continue
        events.append(event)
        minutes[event.business_at, event.kind, event.amount].add(event.source_ref)
        if event.business_at == boundary:
            continue
        day = event.business_at.astimezone(LOCAL).date()
        if day <= end < event.observed_at.astimezone(LOCAL).date():
            late += 1
        if start <= day <= end:
            observed[day, event.amount if event.kind == "CARD_CHARGE" else -event.amount] += 1

    duplicate_keys = {k for k in observed.keys() | posted.keys() if max(observed[k], posted[k]) > 1}
    unique = sum(k not in duplicate_keys for k in observed.keys() & posted.keys())
    hints = sum(min(posting_hints[k], observed[k]) for k in posting_hints if k not in posted)
    indistinct = sum(len(ids) > 1 for ids in minutes.values())
    before = [e for e in events if e.business_at.astimezone(LOCAL).date() <= end]
    cut = project_amount(opening, boundary, before, liability=True)
    uncertain = bool(cut["pending"] or indistinct)
    # Never write the computed comparison into the ledger or infer later payments.
    latest = max((e.business_at for e in before), default=None)
    return dict(quality="REVIEW_REQUIRED", period_end=end.isoformat(),
                sms_count=sum(observed.values()), statement_count=len(statement.transactions),
                matches=unique, posting_hints=hints, minute_conflicts=indistinct, ambiguous_groups=len(duplicate_keys),
                sms_coverage=f"{unique}/{sum(observed.values())}" if observed else "UNAVAILABLE",
                statement_coverage=f"{unique}/{len(statement.transactions)}",
                sms_unpaired=sum(observed.values()) - unique, statement_unpaired=len(statement.transactions)-unique,
                segments=dict(sections), pending=len(cut["pending"]), late_arrivals=late, prior_or_boundary=carry,
                projection_scope="PARTIAL_ANCHOR" if start <= boundary.astimezone(LOCAL).date() else "CYCLE",
                observed_through=latest.isoformat() if latest else None,
                calibration="MANUAL_REVIEW_ONLY",
                balance_comparison=("UNVERIFIED" if uncertain else
                                    "MATCH" if cut["amount"] == balance.closing else "DIFFERENCE"),
                difference_cny=None if uncertain else str(balance.closing-cut["amount"]),
                later_events=len(events)-len(before), auto_adjusted=False)


def read_cycle(session, rule, archive, now):
    """Only consume an accepted original and the exact Gmail import receipt."""
    from backend.services.consumption.models import Account, ImportBatch, PaymentInstrument
    from backend.services.portfolio_history.native_bank_notices import Notice

    item = session.get(WealthItem, int(rule.account_ref.removeprefix("wealth:")))
    if (not item or item.kind != "LIABILITY" or item.currency != "CNY" or item.portfolio_id != rule.portfolio_id or item.item_type != "credit_card"
            or rule.account_ref != f"wealth:{item.id}" or rule.bank_marker != "【招商银行】"):
        raise ValueError("CARD_BINDING_CONFLICT")
    ref = current_reference(session, item)
    if not rule.baseline_ref or not ref or ref.get("scope") != "CARD_OUTSTANDING" or ref["audit_ref"] != rule.baseline_ref:
        raise ValueError("CARD_REFERENCE_STALE")
    boundary = datetime.fromisoformat(ref["confirmed_at"])
    # A bounded query of this account only; other banks and portfolios cannot
    # select a cycle. Reuse the registered suffix in the existing ordinary rule.
    account = session.query(Account).filter_by(
        institution="CMB", account_type="CREDIT_CARD", masked_account_identifier="****" + rule.card,
        status="ACTIVE").one_or_none()
    if account is None:
        return dict(quality="ACCOUNT_UNBOUND", auto_adjusted=False)
    candidates = session.query(ImportBatch).filter_by(
        institution="CMB", statement_type="CREDIT_CARD", status="COMPLETED", account_id=account.id
    ).filter(ImportBatch.statement_period_end > boundary.astimezone(LOCAL).date()).all()
    if not candidates:
        return dict(quality="PENDING_NATURAL", auto_adjusted=False)
    # Never fall back past a newer unqualified cycle or silently pick a sibling.
    end = max(batch.statement_period_end for batch in candidates)
    batch, = (b for b in candidates if b.statement_period_end == end)
    if (account.base_currency != "CNY" or batch.source_format != "EML"
            or batch.coverage_status != "EXPLICIT" or batch.statement_period_availability != "AVAILABLE"):
        raise ValueError("CARD_STATEMENT_ACCOUNT_CONFLICT")
    _, = session.query(PaymentInstrument).filter_by(
        account_id=batch.account_id, masked_identifier="****"+rule.card, status="ACTIVE").all()
    if not re.fullmatch("[0-9a-f]{64}", batch.source_file_hash):
        raise ValueError("CARD_ORIGINAL_HASH_INVALID")
    from backend.services.consumption.gmail_collector import CMB
    from backend.services.consumption.gmail_ingest import RECEIPTS, _candidate
    path = archive / CMB.value / "originals" / (batch.source_file_hash+".eml")
    if path.parent.is_symlink() or path.parent.parent.is_symlink() or path.is_symlink():
        raise ValueError("CARD_UNSAFE_ARCHIVE")
    prepared, key, digest = _candidate(path, CMB)
    statement = prepared.parsed_statement
    if (statement.metadata.source_file_hash != batch.source_file_hash
            or statement.metadata.parser_version != batch.parser_version
            or statement.metadata.statement_period_end != end or batch.row_count != len(statement.transactions)
            or statement.metadata.statement_period_start != batch.statement_period_start
            or session.scalar(select(RECEIPTS.c.facts_hash).where(RECEIPTS.c.cycle_key == key)) != digest):
        raise ValueError("CARD_SOURCE_UNVERIFIED")
    events = []
    used_funding = set()
    for raw, in session.execute(text(
            "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid AND preview_id LIKE :prefix "
            "AND json_extract(receipt_json,'$.baseline_ref')=:ref"),
            dict(pid=rule.portfolio_id, prefix=EVENT_PREFIX+"%", ref=rule.baseline_ref)):
        leg = json.loads(raw)
        if (leg["account_ref"] != rule.account_ref or leg["item_id"] != item.id
                or leg["kind"] == "CARD_PAYMENT" and not leg.get("funding_ref")):
            raise ValueError("CARD_UNPAIRED_EVIDENCE")
        if leg["kind"] == "CARD_PAYMENT":
            funding = leg["funding_ref"]
            if funding in used_funding:
                raise ValueError("CARD_FUNDING_REUSED")
            used_funding.add(funding)
            cash = json.loads(session.execute(text(
                "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid AND preview_id=:ref"),
                dict(pid=rule.portfolio_id, ref=funding)).scalar_one())
            if (not funding.startswith(EVENT_PREFIX) or cash["key"] != funding or cash["kind"] != "EXTERNAL_OUT"
                    or not cash.get("posting_proof") or cash["account_ref"] == leg["account_ref"]
                    or Decimal(cash["amount"]) != Decimal(leg["amount"])
                    or any(cash[k] != leg[k] for k in ("source_ref","business_at","observed_at"))):
                raise ValueError("CARD_DEBIT_CONFLICT")
        events.append(Notice(leg["kind"], Decimal(leg["amount"]), datetime.fromisoformat(leg["business_at"]),
                             leg["source_ref"], leg["account_ref"], time_precision=leg["time_precision"],
                             observed_at=datetime.fromisoformat(leg["observed_at"]), obligation_ref=leg["obligation_ref"]))
    return compare_ordinary(statement, suffix=rule.card, boundary=boundary, opening=ref["baseline_amount"],
                            notices=events, as_of=now)


def review_status(engine, rules, archive, terms, now):
    cards = [r for r in rules if r.bank == "CMB_CARD"]
    try:
        if not cards:
            return {}
        rule, = cards
        if terms and terms.get("enabled") is True and terms["suffix"] == rule.card:
            raise ValueError("CARD_INSTALLMENT_OVERLAP")
        with Session(engine, autoflush=False) as session:
            result = read_cycle(session, rule, archive, now)
        # Only categorical status and counts enter the existing private health receipt.
        result.pop("difference_cny", None)
        return {"card_review": result}
    except Exception:
        # Optional evidence must not interrupt the original notification task.
        return {"card_review":dict(quality="UNVERIFIED", auto_adjusted=False)}
