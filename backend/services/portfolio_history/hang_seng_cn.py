"""Apply already verified Hang Seng China bank facts to the existing wealth record."""
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from app.fx_service import configured_daily_path, fx_date_is_current, fx_service, use_daily_valuation
from app.models import WealthItem, WealthItemSnapshot
from backend.services.manual_wealth import BJT, _available
from backend.services.wealth_service import registered_bank_identity

PREFIX = "hang-seng-cn-sms:"
STATEMENT_PREFIX = "hang-seng-cn-statement:"
Amount = Annotated[Decimal, Field(max_digits=16, decimal_places=2)]


class SMSFact(BaseModel):
    """Produced by the bank-specific parser, never accepted directly from a client."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    account_suffix: str = Field(pattern=r"^[0-9]{4,5}$")
    currency: Literal["CNY", "HKD", "USD"]
    event_at: datetime
    amount: Amount
    balance_after: Amount = Field(ge=0)

    @model_validator(mode="after")
    def validate_fact(self):
        if self.event_at.utcoffset() is None or self.amount == 0:
            raise ValueError("HANG_SENG_SMS_CLOCK_OR_MOVEMENT_UNVERIFIED")
        return self


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    portfolio_id: int = Field(gt=0)
    item_id: int = Field(gt=0)
    account_suffix: str = Field(pattern=r"^[0-9]{4,5}$")
    currency: Literal["CNY", "HKD", "USD"]
    item_identity: str = Field(pattern=r"^[a-f0-9]{64}$")
    not_before: str = Field(min_length=20, max_length=40)


def _fail(code):
    raise ValueError("HANG_SENG_" + code)


def _signed_clock(value):
    if value.utcoffset() is None:
        _fail("CLOCK_UNVERIFIED")
    return value.astimezone(BJT)


def _id(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _value(currency, amount, day):
    if currency == "CNY":
        return amount, Decimal(1), day.isoformat()
    if not configured_daily_path():
        _fail("FX_UNAVAILABLE")
    with use_daily_valuation():
        rate = fx_service.get_quote(currency, "CNY")
    if not rate.rate or rate.rate <= 0 or not fx_date_is_current(rate.rate_date, day):
        _fail("FX_UNAVAILABLE")
    exact = Decimal(str(rate.rate))
    return (amount * exact).quantize(Decimal("0.01")), exact, rate.rate_date


def _load_bound_item(session, binding):
    item = session.get(WealthItem, binding.item_id, populate_existing=True)
    if (item is None or item.portfolio_id != binding.portfolio_id or item.kind != "ASSET"
            or item.item_type != "bank_cash" or item.currency != binding.currency
            or item.already_investment_accounted or registered_bank_identity(item) != binding.item_identity):
        _fail("ACCOUNT_BINDING_UNVERIFIED")
    return item


def _status(record, replayed=False):
    return dict(status=record["status"], audit_ref=record["key"], balance_updated=bool(record["snapshot_id"]),
                replayed=replayed)


def managed(session, item):
    """Keep confirmed phone automation from racing with the generic Web/MCP paths."""
    if item.item_type != "bank_cash" or not _available(session):
        return False
    if last_statement(session, item):
        return True
    return bool(session.execute(text("SELECT 1 FROM manual_wealth_receipts WHERE portfolio_id=:pid "
                                     "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.item_id')=:item "
                                     "LIMIT 1"),
                                {"pid": item.portfolio_id, "prefix": PREFIX + "%", "item": item.id}).scalar())


def last_statement(session, item):
    if item.item_type != "bank_cash" or not _available(session):
        return None
    record = session.execute(text(
        "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
        "AND preview_id LIKE :prefix AND EXISTS "
        "(SELECT 1 FROM json_each(receipt_json,'$.item_ids') WHERE value=:item) "
        "ORDER BY json_extract(receipt_json,'$.statement.statement_date') DESC LIMIT 1"),
        {"pid": item.portfolio_id, "prefix": STATEMENT_PREFIX + "%", "item": item.id}).scalar()
    return json.loads(record) if record else None


def last_applied(session, item):
    if item.item_type != "bank_cash" or not _available(session):
        return None
    result = session.execute(text("SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
                                  "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.item_id')=:item "
                                  "AND json_extract(receipt_json,'$.status')='APPLIED' "
                                  "ORDER BY json_extract(receipt_json,'$.bank_event_at') DESC LIMIT 1"),
                             {"pid": item.portfolio_id, "prefix": PREFIX + "%", "item": item.id}).scalar()
    return json.loads(result) if result else None


def apply_sms(session, binding, fact, *, received_at, message_sha256, gmail=None):
    """Idempotently archive the transaction observation and maintain its last-good balance.

    A delayed notice remains factual evidence. It cannot replace a later bank
    observation or a more recent manually confirmed balance.
    """
    when, now = _signed_clock(fact.event_at), _signed_clock(received_at)
    observed = _signed_clock(gmail["received_at"]) if gmail else now
    lower = _signed_clock(datetime.fromisoformat(binding.not_before))
    if fact.account_suffix != binding.account_suffix or fact.currency != binding.currency:
        _fail("SMS_ACCOUNT_UNVERIFIED")
    if when > observed + timedelta(minutes=5) or observed > now + timedelta(minutes=5) or when < lower:
        _fail("SMS_CLOCK_OUT_OF_SCOPE")
    digest = _id([binding.item_identity, binding.currency, when.isoformat(),
                  str(fact.amount.quantize(Decimal("0.01"))), str(fact.balance_after.quantize(Decimal("0.01")))])
    key = PREFIX + digest
    if session.in_transaction():
        _fail("STORAGE_UNAVAILABLE")
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        if not _available(session):
            _fail("STORAGE_UNAVAILABLE")
        item = _load_bound_item(session, binding)
        args = {"pid": binding.portfolio_id, "key": key, "prefix": PREFIX + "%", "item": item.id}
        previous = session.execute(text("SELECT receipt_json FROM manual_wealth_receipts "
                                        "WHERE portfolio_id=:pid AND preview_id=:key"), args).scalar()
        if previous:
            session.rollback()
            return _status(json.loads(previous), replayed=True)
        max_event = session.execute(text("SELECT max(json_extract(receipt_json,'$.bank_event_at')) "
                                         "FROM manual_wealth_receipts WHERE portfolio_id=:pid "
                                         "AND preview_id LIKE :prefix "
                                         "AND json_extract(receipt_json,'$.item_id')=:item "
                                         "AND json_extract(receipt_json,'$.status')='APPLIED'"), args).scalar()
        last = datetime.fromisoformat(max_event) if max_event else None
        if last is not None and when == last:
            _fail("SMS_SAME_TIME_CONFLICT")
        record = dict(key=key, item_id=item.id, items=[], bank_event_at=when.isoformat(),
                      recorded_at=now.isoformat(), currency=fact.currency, signed_amount=str(fact.amount),
                      reported_post_balance=str(fact.balance_after), message_sha256=message_sha256,
                      scope="HANG_SENG_CN_BANK_NOTICE", principal_classification="UNKNOWN",
                      status="RECORDED_LATE", snapshot_id=None)
        statement = last_statement(session, item)
        statement_date = statement["statement"]["statement_date"] if statement else ""
        if gmail:
            record["gmail"] = dict(message_ref=gmail["message_ref"], received_at=observed.isoformat(),
                                   archive_sha256=gmail["archive_sha256"])
        if (when.date().isoformat() > statement_date and when.date() >= item.value_as_of
                and (last is None or when > last)):
            cny, rate, fx_date = _value(fact.currency, fact.balance_after, now.date())
            stamp = now.replace(tzinfo=None)
            item.current_value = float(cny)
            item.original_value = float(fact.balance_after)
            item.fx_rate_to_cny, item.fx_rate_date = float(rate), fx_date
            item.value_as_of, item.last_verified_at, item.updated_at = when.date(), stamp, stamp
            snap = WealthItemSnapshot(item_id=item.id, value=float(cny), value_as_of=when.date(), created_at=stamp)
            session.add(snap)
            session.flush()
            record.update(status="APPLIED", snapshot_id=snap.id, applied_cny=str(cny))
        session.execute(text("INSERT INTO manual_wealth_receipts "
                             "(portfolio_id,preview_id,fingerprint,committed_at,receipt_json) "
                             "VALUES (:pid,:key,:fp,:at,:data)"), dict(pid=binding.portfolio_id, key=key, fp=digest,
                                                                      at=now.isoformat(), data=json.dumps(record)))
        session.commit()
        return _status(record)
    except Exception:
        session.rollback()
        raise
