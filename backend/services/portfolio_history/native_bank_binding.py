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
