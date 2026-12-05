"""One user-authorized rent rule with effective-dated versions and monthly receipts."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
import logging
import re
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import Column, MetaData, String, Table, select

from app.consumption_schema import RENT_TABLE
from backend.services.consumption.classification import ClassificationResolver
from backend.services.consumption.classification.resolver import _compact
from backend.services.consumption.classification_design import PrimaryCategory
from backend.services.consumption.contracts import canonical_json
from backend.services.consumption.manual_events import (
    ManualConsumptionSpec, RECURRING_RENT_SOURCE, upsert_manual_consumption,
)
from backend.services.consumption.models import (
    Account, ConsumptionInterpretation, EconomicEvent, EventRawLink, ManualConsumptionEntry, RawTransaction,
    UserClassificationRule,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
RENT_REVIEW = "RECURRING_RENT_LINK_REVIEW"
RENT_LINK = "RECURRING_RENT_BANK_EVIDENCE"
RENT_AUDIT = Table(
    RENT_TABLE, MetaData(), Column("audit_key", String(100), primary_key=True),
    Column("kind", String(16), nullable=False), Column("payload", String, nullable=False),
)


@dataclass(frozen=True)
class RentVersion:
    effective_from: date
    account_id: str
    bank_rule_id: str
    amount: Decimal
    day: int
    local_time: time
    status: str
    skip_months: tuple[str, ...]

    def snapshot(self):
        return {
            "effective_from": self.effective_from.isoformat(), "account_id": self.account_id,
            "bank_rule_id": self.bank_rule_id, "amount": str(self.amount), "currency": "CNY",
            "day": self.day, "local_time": self.local_time.isoformat(timespec="minutes"), "status": self.status,
            "skip_months": list(self.skip_months), "primary_category": "HOUSING", "secondary_category": "RENT",
        }


def read_config(value):
    window = value.get("catchup_months", 12)
    if (set(value) - {"id", "versions", "catchup_months"}
            or not re.fullmatch(r"[a-z0-9-]{1,30}", value["id"])
            or type(window) is not int or not 1 <= window <= 24):
        raise ValueError("INVALID_RENT_RULE")
    revisions = []
    for item in value["versions"]:
        if set(item) - {"effective_from", "account_id", "bank_rule_id", "amount", "day", "local_time", "status", "skip_months"}:
            raise ValueError("INVALID_RENT_VERSION")
        amount = str(item["amount"])
        skips = tuple(sorted(set(item.get("skip_months", ()))))
        if (not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", amount) or Decimal(amount) <= 0
                or type(item["day"]) is not int or not 1 <= item["day"] <= 31
                or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", item["local_time"])
                or item["status"] not in {"ENABLED", "PAUSED", "STOPPED"}
                or any(not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month) for month in skips)
                or not all(isinstance(item[key], str) and 0 < len(item[key]) <= 36
                           for key in ("account_id", "bank_rule_id"))):
            raise ValueError("INVALID_RENT_VERSION")
        revisions.append(RentVersion(
            date.fromisoformat(item["effective_from"]), item["account_id"], item["bank_rule_id"],
            Decimal(amount).quantize(Decimal("0.01")), item["day"], time.fromisoformat(item["local_time"]),
            item["status"], skips,
        ))
    dates = [revision.effective_from for revision in revisions]
    if not dates or dates != sorted(set(dates)):
        raise ValueError("RENT_VERSION_ORDER_REQUIRED")
    return value["id"], tuple(revisions)


def _next(month):
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def _observed_rent(session, first, end):
    return session.scalars(select(EconomicEvent.id).join(
        ConsumptionInterpretation, ConsumptionInterpretation.event_id == EconomicEvent.id,
    ).where(
        EconomicEvent.is_active.is_(True), EconomicEvent.analytics_effective_date >= first,
        EconomicEvent.analytics_effective_date < end, ConsumptionInterpretation.is_active.is_(True),
        ConsumptionInterpretation.eligibility_status == "ELIGIBLE",
        ConsumptionInterpretation.primary_category == "HOUSING", ConsumptionInterpretation.secondary_category == "RENT",
    )).all()


def _bank_descriptor(raw):
    try:
        data = json.loads(raw.parser_provenance or "{}")
    except (TypeError, ValueError):
        data = {}
    return " ".join(x for x in (raw.raw_description, raw.raw_counterparty, data.get("source_transaction_type")) if x)


def _payee_marker(session, account_id, bank_rule_id):
    rule = session.get(UserClassificationRule, bank_rule_id)
    return _compact(rule.match_text) if rule and rule.account_id == account_id else ""


def _raw_candidates(session, account_id, first, amount, bank_rule_id):
    marker = _payee_marker(session, account_id, bank_rule_id)
    rows = session.scalars(select(RawTransaction).where(
        RawTransaction.is_active.is_(True), RawTransaction.account_id == account_id,
        RawTransaction.transaction_date >= first, RawTransaction.transaction_date < _next(first),
        RawTransaction.currency == "CNY", RawTransaction.amount < 0,
    )).all()
    return [row for row in rows if row.amount == -amount or (marker and marker in _compact(_bank_descriptor(row)))]


def run_rent(session, configuration, now, *, provisioned=False):
    """Caller owns a SQLite BEGIN IMMEDIATE transaction covering receipts and facts."""
    if now.tzinfo is None:
        raise ValueError("RENT_CLOCK_REQUIRES_TIMEZONE")
    now = now.astimezone(SHANGHAI)
    rule_id, versions = read_config(configuration)
    if not provisioned:
        RENT_AUDIT.create(session.connection(), checkfirst=True)
    journal = dict(session.execute(select(RENT_AUDIT.c.audit_key, RENT_AUDIT.c.payload)).all())
    if any(not key.startswith(f"{rule_id}/") for key in journal):
        raise ValueError("RENT_RULE_ID_CANNOT_CHANGE")
    prefix = f"{rule_id}/version/"
    versions_by_key = {prefix + version.effective_from.isoformat(): version.snapshot() for version in versions}
    if any(key.startswith(prefix) and versions_by_key.get(key) != json.loads(payload)["version"]
           for key, payload in journal.items()):
        raise ValueError("RENT_VERSION_HISTORY_CHANGED")
    prior_versions = sorted(key for key in journal if key.startswith(prefix))
    prior_runs = sorted(key for key in journal if key.startswith(f"{rule_id}/month/"))
    # A late configuration change must never rewrite an already evaluated month.
    for key, value in versions_by_key.items():
        if key not in journal:
            effective = date.fromisoformat(value["effective_from"])
            if prior_runs and effective <= datetime.fromisoformat(
                json.loads(journal[prior_runs[-1]])["scheduled_at"],
            ).date():
                raise ValueError("RENT_VERSION_RETROACTIVE")
            if prior_versions and key < prior_versions[-1]:
                raise ValueError("RENT_VERSION_HISTORY_CHANGED")
            session.execute(RENT_AUDIT.insert().values(
                audit_key=key, kind="VERSION",
                payload=canonical_json({"version": value, "recorded_at": now.isoformat()}),
            ))

    reports = []
    ordinal = now.year * 12 + now.month - configuration.get("catchup_months", 12)
    earliest = date(ordinal // 12, ordinal % 12 + 1, 1)
    first = max(versions[0].effective_from.replace(day=1), earliest)
    while first <= now.date():
        end = _next(first)
        month = first.strftime("%Y-%m")
        audit_key = f"{rule_id}/month/{month}"
        for version in reversed(versions):
            due = date(first.year, first.month, min(version.day, monthrange(first.year, first.month)[1]))
            if version.effective_from <= due:
                break
        else:
            first = end
            continue
        first = end
        scheduled = datetime.combine(due, version.local_time, SHANGHAI)
        if audit_key in journal or scheduled > now:
            continue
        account = session.get(Account, version.account_id)
        if account is None or account.account_type != "DEBIT_CARD" or account.status != "ACTIVE":
            raise ValueError("RENT_ACCOUNT_UNAVAILABLE")
        existing = _observed_rent(session, due.replace(day=1), end)
        event_id = None
        if version.status != "ENABLED" or month in version.skip_months:
            outcome = "SKIPPED_POLICY"
        elif len(existing) == 1:
            outcome, event_id = "EXISTS", existing[0]
        elif existing or _raw_candidates(session, version.account_id, due.replace(day=1), version.amount, version.bank_rule_id):
            outcome = "NEEDS_REVIEW"
        else:
            event_id = str(uuid5(NAMESPACE_URL, f"wealthpilot:rent:{rule_id}:{month}"))
            upsert_manual_consumption(session, ManualConsumptionSpec(
                id=event_id, occurred_on=due, amount=version.amount, description="房租",
                primary_category=PrimaryCategory.HOUSING, secondary_category="RENT",
                source=RECURRING_RENT_SOURCE, account_id=account.id,
                evidence={"rule_id": rule_id, "effective_from": version.effective_from.isoformat(),
                          "bank_rule_id": version.bank_rule_id, "scheduled_at": scheduled.isoformat(),
                          "executed_at": now.isoformat()},
            ))
            outcome = "CREATED"
        report = {"month": month, "event_id": event_id, "outcome": outcome, "scheduled_at": scheduled.isoformat(),
                  "executed_at": now.isoformat(), "effective_from": version.effective_from.isoformat()}
        session.execute(RENT_AUDIT.insert().values(audit_key=audit_key, kind="MONTH", payload=canonical_json(report)))
        reports.append(report)
    return reports


def correlate_rent_raw(session, raw):
    """Return a verified existing event or a review flag for plausible duplicate bank evidence."""
    if (raw.account.account_type != "DEBIT_CARD" or not raw.transaction_date or raw.currency != "CNY"
            or raw.amount >= 0):
        return None, False
    first = raw.transaction_date.replace(day=1)
    possible = [
        (entry, json.loads(entry.provenance))
        for entry in session.scalars(select(ManualConsumptionEntry).join(EconomicEvent).where(
            ManualConsumptionEntry.is_active.is_(True), EconomicEvent.is_active.is_(True),
            ManualConsumptionEntry.source == RECURRING_RENT_SOURCE,
            ManualConsumptionEntry.occurred_on >= first, ManualConsumptionEntry.occurred_on < _next(first),
            ManualConsumptionEntry.currency == raw.currency,
        ))
        if json.loads(entry.provenance).get("account_id") == raw.account_id
    ]
    if not possible:
        return None, False
    if len(possible) != 1:
        return None, True
    entry, provenance = possible[0]
    marker = _payee_marker(session, raw.account_id, provenance["bank_rule_id"])
    if raw.amount != -entry.amount and not (marker and marker in _compact(_bank_descriptor(raw))):
        return None, False
    candidates = _raw_candidates(session, raw.account_id, first, entry.amount, provenance["bank_rule_id"])
    if len(candidates) != 1 or raw.amount != -entry.amount:
        return None, True
    if session.scalar(select(EventRawLink.id).where(EventRawLink.event_id == entry.event_id, EventRawLink.is_active.is_(True))):
        return None, True
    rule = ClassificationResolver._matching_rule(session, raw.account_id, _bank_descriptor(raw), -raw.amount, raw.transaction_date)
    verified = (rule and rule.id == provenance["bank_rule_id"] and rule.account_id == raw.account_id
                and rule.match_text and rule.eligibility_action == "ELIGIBLE"
                and rule.primary_category == "HOUSING" and rule.secondary_category == "RENT")
    return (entry.event_id, False) if verified else (None, True)


def register_rent_scheduler(scheduler, runtime):
    from apscheduler.triggers.cron import CronTrigger

    config = runtime.fixed_rent
    if config is None or not runtime.write_enabled:
        return
    rule_id, versions = read_config(config)

    def execute():
        try:
            with runtime.session(write=True, recurring_rent=True) as session:
                return run_rent(session, config, datetime.now(timezone.utc), provisioned=runtime.contract is not None)
        except Exception:
            logging.getLogger(__name__).warning("Fixed rent execution failed; retry remains scheduled")
            raise RuntimeError("FIXED_RENT_EXECUTION_FAILED") from None

    slots = {(version.day, version.local_time) for version in versions if version.status == "ENABLED"}
    for day, local_time in sorted(slots):
        # Checking the final day as well covers optional day 29–31 configurations.
        trigger = CronTrigger(day=f"{day},last" if day > 28 else day,
                              hour=local_time.hour, minute=local_time.minute, timezone=SHANGHAI)
        scheduler.add_job(execute, trigger, id=f"fixed-rent-{rule_id}-{day}-{local_time:%H%M}",
                          replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(execute, "interval", hours=1, id=f"fixed-rent-{rule_id}-recovery",
                      next_run_time=datetime.now(timezone.utc), replace_existing=True, coalesce=True, max_instances=1)
