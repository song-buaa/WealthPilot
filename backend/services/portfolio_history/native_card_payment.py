"""Reconcile CMB debit receipts with bound obligations, within the existing journal."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from sqlalchemy import text

from app.shared_sqlite import private_file
from app.models import WealthItem
from backend.services.wealth_service import registered_bank_identity
from .native_bank_binding import PREFIX, EVENT_PREFIX, record_fact
from .native_bank_notices import cmb_payment
from .native_installment_statement import parse_mail


def _latest(db, pid, ref):
    raw = db.execute(text(
        "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
        "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.item_id')=:item "
        "ORDER BY rowid DESC LIMIT 1"),
        dict(pid=pid, prefix=PREFIX + "%", item=int(ref.split(":")[1]))).scalar()
    return json.loads(raw) if raw else {}


def _principal(db, base, cash, settings, folder):
    """An actual matching debit plus exactly one authenticated amortization schedule."""
    if base.get("scope") != "LOAN_ESTIMATE" or not folder:
        raise ValueError("BILL_ANCHOR_REQUIRED")
    rows = db.execute(text(
        "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
        "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.baseline_ref')=:base "
        "AND json_extract(receipt_json,'$.obligation_ref')='installment-bill' "
        "AND json_extract(receipt_json,'$.kind')='DUE'"),
        dict(pid=settings["portfolio_id"], prefix=EVENT_PREFIX + "%", base=base["key"])).scalars().all()
    if len(rows) != 1:
        raise ValueError("BILL_NOT_UNIQUE")
    due = json.loads(rows[0])
    digest = due["source_ref"]
    if not isinstance(digest, str) or len(digest) != 64 or set(digest) - set("0123456789abcdef"):
        raise ValueError("BILL_SOURCE_INVALID")
    original = private_file(Path(folder) / (digest + ".eml"))
    if original.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("BILL_SIZE_INVALID")
    raw = original.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError("BILL_HASH_CHANGED")
    bill = parse_mail(raw, sender=settings["sender"], suffix=settings["suffix"])
    date = cash.business_at.date()
    if (bill["due_amount"] != cash.amount or cash.amount != Decimal(due["amount"])
            or bill["due_date"] != date or date != datetime.fromisoformat(due["business_at"]).date()
            or datetime.fromisoformat(due["observed_at"]) >= cash.business_at
            or bill["estimated_remaining_principal"] != Decimal(base["amount"])):
        raise ValueError("BILL_NOT_MATCHED")
    principal = sum(row.principal for row in bill["installments"])
    if not 0 < principal <= cash.amount:
        raise ValueError("BILL_COMPONENT_UNPROVEN")
    return principal, digest


def apply_card_payment(db, rules, payer, debit, body, cash_receipt, *, installment, folder):
    match = cmb_payment(body, payer.card)
    if not match:
        return
    pid = payer.portfolio_id
    targets = [r for r in rules if r.bank == "CMB_CARD" and r.card == match[5] and r.portfolio_id == pid
               and r.baseline_ref and r.bank_marker == "【招商银行】"]
    loan = (installment and installment.get("enabled") is True and installment["portfolio_id"] == pid
            and installment["suffix"] == match[5])
    if not targets and not loan:
        return "pending"
    if len(targets) + int(bool(loan)) != 1:
        raise ValueError("CMB_PAYMENT_AMBIGUOUS")
    if loan:
        ref = f"wealth:{installment['item_id']}"
    else:
        ref = targets[0].account_ref
    # No long read transaction across polling or provider access.
    try:
        base = _latest(db, pid, ref)
        if not base or debit.business_at <= datetime.fromisoformat(base["boundary"]):
            return "outside"
        if loan:
            item = db.get(WealthItem, installment["item_id"])
            if (item is None or item.portfolio_id != pid
                    or registered_bank_identity(item) != installment["item_identity"]):
                raise ValueError("BILL_IDENTITY_CHANGED")
            principal, bill = _principal(db, base, debit, installment, folder)
            kind = "REPAYMENT_PRINCIPAL"
        else:
            if base["key"] != targets[0].baseline_ref or base["scope"] != "CARD_OUTSTANDING":
                raise ValueError("CREDIT_ANCHOR_CHANGED")
            principal, bill, kind = debit.amount, None, "CARD_PAYMENT"
    finally:
        db.rollback()
    leg = replace(debit, account_ref=ref, kind=kind, amount=principal, balance_after=None,
                  obligation_ref=bill or sha256(ref.encode()).hexdigest())
    saved = record_fact(db, portfolio_id=pid, baseline_ref=base["key"],
                        fact=leg, funding_ref=cash_receipt["key"])
    return "linked_replay" if saved["replayed"] else "linked"
