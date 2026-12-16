"""Reconcile one HSBC One statement and its subsequent account notices.

Pure projection for the existing wealth:7 registration. It does not publish
balances, authorize a transfer, or qualify a portfolio return.
"""
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Annotated, Literal
import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

Money = Annotated[Decimal, Field(max_digits=18, decimal_places=2)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
ComponentRef = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,48}$")]
Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Entry(Input):
    date: date
    amount: Money
    balance: Money
    bank_ref: str | None = Field(None, min_length=1, max_length=96)


class Component(Input):
    ref: ComponentRef
    kind: Literal["SAVINGS", "TIME_DEPOSIT"]
    currency: Currency
    opening: Money | None = None
    closing: Money = Field(ge=0)
    rows: list[Entry] = Field(default_factory=list, max_length=1000)
    annual_rate_percent: Annotated[Decimal, Field(ge=0, le=100, max_digits=8, decimal_places=5)] | None = None
    maturity_date: date | None = None

    @model_validator(mode="after")
    def reconcile(self):
        if self.kind == "TIME_DEPOSIT":
            if self.rows or self.opening is not None or self.maturity_date is None:
                raise ValueError("TIME_DEPOSIT_REQUIRES_PRINCIPAL_AND_MATURITY")
            return self
        if self.annual_rate_percent is not None or self.maturity_date is not None:
            raise ValueError("SAVINGS_TERMS_INVALID")
        if self.opening is None:
            raise ValueError("SAVINGS_OPENING_REQUIRED")
        balance = self.opening
        previous = None
        ids = set()
        for row in self.rows:
            if previous and row.date < previous or row.bank_ref and row.bank_ref in ids:
                raise ValueError("STATEMENT_SEQUENCE_OR_IDENTITY_INVALID")
            if row.bank_ref:
                ids.add(row.bank_ref)
            balance += row.amount
            if balance != row.balance:
                raise ValueError("STATEMENT_RUNNING_BALANCE_MISMATCH")
            previous = row.date
        if balance != self.closing:
            raise ValueError("STATEMENT_CLOSING_BALANCE_MISMATCH")
        return self


class Statement(Input):
    period_start: date
    statement_date: date
    components: list[Component] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def check_scope(self):
        if self.period_start > self.statement_date:
            raise ValueError("STATEMENT_PERIOD_INVALID")
        if len({c.ref for c in self.components}) != len(self.components):
            raise ValueError("STATEMENT_COMPONENT_IDENTITY_AMBIGUOUS")
        for c in self.components:
            if any(not self.period_start <= r.date <= self.statement_date for r in c.rows):
                raise ValueError("STATEMENT_ROW_OUT_OF_RANGE")
            if c.maturity_date is not None and c.maturity_date <= self.statement_date:
                raise ValueError("STATEMENT_DEPOSIT_MATURITY_INVALID")
        return self


class Notice(Input):
    """Use only after the source reader verifies the bank and maps its account."""
    event_ref: Sha256
    statement_ref: ComponentRef
    business_date: date
    observed_at: datetime
    currency: Currency
    amount: Money
    balance_after: Money | None = Field(None, ge=0)
    bank_ref: str | None = Field(None, min_length=1, max_length=96)

    @model_validator(mode="after")
    def check_clock(self):
        if self.observed_at.utcoffset() is None or not self.amount:
            raise ValueError("NOTICE_EVIDENCE_INVALID")
        return self


def poll_health_path(database):
    """Shared read-only consumer status. Contains no account, email or OAuth data."""
    path = Path(database)
    if not path.is_absolute() or path.parent.name != "data":
        raise ValueError("HSBC_POLL_DATABASE_BINDING_UNVERIFIED")
    return path.parent.parent / "run" / "hsbc-poll-health.json"


def reconcile_notices(statement, notices, *, as_of, maximum_baseline_age_days=45):
    """Retain historical closing facts and overlap. Only replay dates after the statement."""
    if as_of < statement.statement_date:
        raise ValueError("STATEMENT_AFTER_OBSERVATION")
    balances = {c.ref: c.closing for c in statement.components}
    components = {c.ref: c for c in statement.components}
    raw = {}
    issues = set()
    maturities = {}
    for c in statement.components:
        if c.maturity_date is not None and c.maturity_date <= as_of:
            issues.add("TIME_DEPOSIT_MATURITY_UNVERIFIED")
            maturities[c.currency] = min(maturities.get(c.currency, c.maturity_date), c.maturity_date)
    for n in notices:
        raw.setdefault(n.event_ref, []).append(n)
    applied, candidates = [], []
    overlap = Counter()
    if (as_of - statement.statement_date).days > maximum_baseline_age_days:
        issues.add("STATEMENT_CALIBRATION_STALE")
    for group in raw.values():
        n = group[0]
        if any(x != n for x in group[1:]):
            issues.add("NOTICE_IDENTITY_CONFLICT")
            continue
        c = components.get(n.statement_ref)
        if c is None or c.currency != n.currency or c.kind != "SAVINGS":
            issues.add("NOTICE_COMPONENT_UNVERIFIED")
        elif n.business_date > as_of:
            issues.add("NOTICE_DATE_IN_FUTURE")
        elif n.business_date > statement.statement_date:
            if n.currency in maturities and n.business_date >= maturities[n.currency]:
                issues.add("NOTICE_AFTER_UNVERIFIED_MATURITY")
            else:
                candidates.append(n)
        elif n.business_date >= statement.period_start:
            exact = [r for r in c.rows if n.bank_ref and r.bank_ref == n.bank_ref
                     and r.date == n.business_date and r.amount == n.amount]
            similar = [r for r in c.rows if r.date == n.business_date and r.amount == n.amount]
            overlap["matched_bank_reference" if len(exact) == 1 else
                    "same_date_amount_only" if len(similar) == 1 else "unmatched_or_ambiguous"] += 1
    # Date-only notices cannot establish intraday order. Apply each component's
    # signed daily net once, then verify the resulting savings balance.
    days = {}
    for notice in candidates:
        days.setdefault((notice.business_date, notice.statement_ref), []).append(notice)
    held = set()
    transfer_counts = Counter((n.statement_ref, n.bank_ref) for n in candidates if n.bank_ref)
    with localcontext() as ctx:
        ctx.prec = 38
        for (_, ref), group in sorted(days.items()):
            if ref in held:
                continue
            if any(n.bank_ref and transfer_counts[ref, n.bank_ref] > 1 for n in group):
                issues.add("NOTICE_BANK_REFERENCE_CONFLICT")
                held.add(ref)
                continue
            direct = [n.balance_after for n in group if n.balance_after is not None]
            if direct and len(group) > 1:
                issues.add("NOTICE_BALANCE_ORDER_UNVERIFIED")
                held.add(ref)
                continue
            inferred = balances[ref] + sum((n.amount for n in group), Decimal(0))
            if direct and direct[0] != inferred:
                issues.add("NOTICE_BALANCE_RECONCILIATION_GAP")
            value = direct[0] if direct else inferred
            if value < 0:
                issues.add("NOTICE_NEGATIVE_SAVINGS_UNVERIFIED")
                held.add(ref)
                continue
            balances[ref] = value
            applied.extend(sorted(n.event_ref for n in group))
    latest = max((n.observed_at for n in candidates if n.event_ref in applied), default=None)
    return dict(statement_date=statement.statement_date, balances=balances,
                quality="GAP_OR_STALE" if issues else "REFERENCE" if applied or as_of > statement.statement_date else "STATEMENT_AT_DATE",
                issues=sorted(issues), overlap=dict(overlap), applied=applied, last_observed_at=latest)
