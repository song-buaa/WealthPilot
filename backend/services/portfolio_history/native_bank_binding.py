"""Receipt-only confirmation of an existing registered balance.

The caller must supply reviewed private account bindings. This module is not an
HTTP endpoint and does not accept new asset definitions.
"""
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json

from sqlalchemy import text

from app.models import WealthItem
from backend.services.manual_wealth import _available, _version
from backend.services.wealth_service import registered_bank_identity

PREFIX = "native-bank-baseline:"


def confirm_baseline(session, *, portfolio_id, item_id, expected_identity, expected_version,
                     amount, confirmed_at, confirmation_ref):
    """Keep the existing wealth row/history and record the approved boundary."""
    if confirmed_at.utcoffset() is None or not confirmation_ref or amount < 0:
        raise ValueError("NATIVE_BANK_BASELINE_INVALID")
    if session.in_transaction():
        raise ValueError("NATIVE_BANK_STORAGE_UNAVAILABLE")
    content = dict(portfolio_id=portfolio_id, item_id=item_id, identity=expected_identity,
                   amount=str(amount.quantize(Decimal("0.01"))), boundary=confirmed_at.isoformat(),
                   confirmation_ref=confirmation_ref)
    fingerprint = sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    key = PREFIX + fingerprint
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        if not _available(session):
            raise ValueError("NATIVE_BANK_STORAGE_UNAVAILABLE")
        item = session.get(WealthItem, item_id, populate_existing=True)
        if (item is None or item.portfolio_id != portfolio_id or item.currency != "CNY"
                or item.kind not in {"ASSET", "LIABILITY"} or item.already_investment_accounted
                or registered_bank_identity(item) != expected_identity):
            raise ValueError("NATIVE_BANK_IDENTITY_UNVERIFIED")
        args = dict(pid=portfolio_id, key=key)
        if saved := session.execute(text("SELECT receipt_json FROM manual_wealth_receipts "
                                         "WHERE portfolio_id=:pid AND preview_id=:key"), args).scalar():
            session.rollback()
            return {**json.loads(saved), "replayed": True}
        if _version(item) != expected_version or Decimal(str(item.current_value)).quantize(Decimal("0.01")) != amount:
            raise ValueError("NATIVE_BANK_BASELINE_VERSION_CONFLICT")
        record = dict(content, key=key, status="BASELINE_CONFIRMED", items=[],
                      previous_version=expected_version, kind=item.kind)
        session.execute(text("INSERT INTO manual_wealth_receipts "
                             "(portfolio_id,preview_id,fingerprint,committed_at,receipt_json) "
                             "VALUES (:pid,:key,:fp,:at,:raw)"),
                        dict(**args, fp=fingerprint, at=datetime.now(confirmed_at.tzinfo).isoformat(),
                             raw=json.dumps(record)))
        session.commit()
        return {**record, "replayed": False}
    except Exception:
        session.rollback()
        raise


EVENT_PREFIX = "native-bank-event:"


def record_fact(session, *, portfolio_id, baseline_ref, fact):
    """Append a normalized observation to the existing audit journal.

    Only an established confirmation and matching registered identity can
    receive facts. The original wealth record remains the confirmed amount;
    consumers must explicitly opt in to the separate reference projection.
    """
    if session.in_transaction() or fact.business_at.utcoffset() is None or fact.amount <= 0:
        raise ValueError("NATIVE_BANK_EVENT_INVALID")
    if not baseline_ref.startswith(PREFIX):
        raise ValueError("NATIVE_BANK_BASELINE_REQUIRED")
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        if not _available(session):
            raise ValueError("NATIVE_BANK_STORAGE_UNAVAILABLE")
        base_raw = session.execute(text("SELECT receipt_json FROM manual_wealth_receipts "
                                        "WHERE portfolio_id=:pid AND preview_id=:key"),
                                   dict(pid=portfolio_id, key=baseline_ref)).scalar()
        if not base_raw:
            raise ValueError("NATIVE_BANK_BASELINE_REQUIRED")
        base = json.loads(base_raw)
        item = session.get(WealthItem, base["item_id"], populate_existing=True)
        if (item is None or item.portfolio_id != portfolio_id
                or registered_bank_identity(item) != base["identity"]
                or _version(item) != base["previous_version"]
                or fact.account_ref != f"wealth:{item.id}"):
            raise ValueError("NATIVE_BANK_ACCOUNT_CHANGED")
        content = dict(baseline_ref=baseline_ref, item_id=item.id, account_ref=fact.account_ref,
                       source_ref=fact.source_ref, kind=fact.kind, amount=str(fact.amount),
                       business_at=fact.business_at.isoformat(), time_precision=fact.time_precision,
                       balance_after=None if fact.balance_after is None else str(fact.balance_after))
        fingerprint = sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        key = EVENT_PREFIX + sha256(json.dumps([baseline_ref, fact.source_ref]).encode()).hexdigest()
        args = dict(pid=portfolio_id, key=key)
        if saved := session.execute(text("SELECT fingerprint,receipt_json FROM manual_wealth_receipts "
                                         "WHERE portfolio_id=:pid AND preview_id=:key"), args).first():
            if saved[0] != fingerprint:
                raise ValueError("NATIVE_BANK_SOURCE_CONFLICT")
            session.rollback()
            return {**json.loads(saved[1]), "replayed": True}
        record = dict(content, key=key, status="OBSERVED", items=[])
        session.execute(text("INSERT INTO manual_wealth_receipts "
                             "(portfolio_id,preview_id,fingerprint,committed_at,receipt_json) "
                             "VALUES (:pid,:key,:fp,:at,:raw)"),
                        dict(**args, fp=fingerprint, at=datetime.now(fact.business_at.tzinfo).isoformat(),
                             raw=json.dumps(record)))
        session.commit()
        return {**record, "replayed": False}
    except Exception:
        session.rollback()
        raise


def read_reference(session, item, baseline_ref):
    """Internal reference read; the original booked value is untouched."""
    from .native_bank_notices import Notice, project_amount

    if not _available(session):
        return None
    base_raw = session.execute(text("SELECT receipt_json FROM manual_wealth_receipts "
                                    "WHERE portfolio_id=:pid AND preview_id=:key"),
                               dict(pid=item.portfolio_id, key=baseline_ref)).scalar()
    if base_raw is None:
        return None
    base = json.loads(base_raw)
    if (base["item_id"] != item.id or base["identity"] != registered_bank_identity(item)
            or base["previous_version"] != _version(item)):
        return {"quality": "BASELINE_CHANGED", "amount": None}
    events = []
    for (raw,) in session.execute(text("SELECT receipt_json FROM manual_wealth_receipts "
                                       "WHERE portfolio_id=:pid AND preview_id LIKE :prefix "
                                       "AND json_extract(receipt_json,'$.baseline_ref')=:key"),
                                  dict(pid=item.portfolio_id, prefix=EVENT_PREFIX+"%", key=baseline_ref)):
        row = json.loads(raw)
        events.append(Notice(row["kind"], Decimal(row["amount"]), datetime.fromisoformat(row["business_at"]),
                             row["source_ref"], row["account_ref"],
                             Decimal(row["balance_after"]) if row["balance_after"] is not None else None,
                             row["time_precision"]))
    projection = project_amount(Decimal(base["amount"]), datetime.fromisoformat(base["boundary"]),
                                events, liability=item.kind == "LIABILITY")
    return dict(projection, calculation_quality=projection["quality"], quality="REFERENCE_PARTIAL",
                confirmed_at=base["boundary"], observation_count=len(events))
