"""Existing manual assets only. Backend owns pending previews and SQLite commits."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
from threading import Lock
import time
import unicodedata
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.fx_service import configured_daily_path, fx_date_is_current
from app.models import Position, WealthItem, WealthItemSnapshot
from app.shared_sqlite import private_file
from backend.services import wealth_service as wealth

BJT = ZoneInfo("Asia/Shanghai")
SOURCES = {"MANUAL", "PDF", "SCREENSHOT"}
ERRORS = {"MANUAL_WEALTH_" + reason for reason in (
    "INVALID_INPUT", "VERSION_CONFLICT", "INELIGIBLE", "FX_UNAVAILABLE",
    "PREVIEW_EXPIRED", "CONTENT_CHANGED", "CONFIRMATION_REQUIRED", "STORAGE_UNAVAILABLE",
)}
_pending = {}
_lock = Lock()


def _fail(reason):
    raise ValueError("MANUAL_WEALTH_" + reason)


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"), default=str)


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _version(item):
    return _hash(_json({c.name: getattr(item, c.name) for c in WealthItem.__table__.columns}))


def _name(value):
    return "".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def _owner(pid):
    try:
        path = private_file(Path(os.environ["WEALTHPILOT_INVESTABLE_EVIDENCE_FILE"]))
        if path.stat().st_size <= 262144:
            data = json.loads(path.read_text())
            if (data["portfolio_id"] == pid and data["schema_version"] == "wealthpilot.owner-scope.v1"
                    and all(isinstance(data.get(k), dict) for k in (
                        "registered_bank_identities", "pension_links", "dispositions"))):
                return data
    except (ValueError, KeyError, TypeError, OSError, RuntimeError):
        pass
    return None


def _reason(item, ref, names, investments, owner):
    if item.kind != "ASSET":
        return "NOT_ASSET"
    if item.sync_mode != "MANUAL" or item.source_type not in SOURCES:
        return "NOT_MANUAL"
    name = _name(item.name)
    if not name or names[name] != 1:
        return "AMBIGUOUS_IDENTITY"
    if item.already_investment_accounted or name in investments:
        return "INVESTMENT_LINK"
    if (item.item_type not in wealth.ASSET_TYPES or item.item_type == "other_asset"
            or item.category != wealth.ASSET_TYPES[item.item_type][0]
            or item.original_value is None or not re.fullmatch("[A-Z]{3}", item.currency)):
        return "UNVERIFIED_ASSET"
    if not owner:
        return "OWNER_UNVERIFIED"
    disposition = owner["dispositions"].get(ref, {})
    if (ref in owner["pension_links"] or not isinstance(disposition, dict)
            or disposition.get("reason") in ("DUPLICATE", "UNKNOWN")
            or disposition.get("state") == "UNKNOWN"):
        return "INVESTMENT_LINK"
    if item.item_type == "personal_pension" and disposition.get("reason") != "PENSION":
        return "INVESTMENT_LINK"
    if item.item_type in ("bank_cash", "time_deposit"):
        if owner["registered_bank_identities"].get(ref) != wealth.registered_bank_identity(item):
            return "BANK_IDENTITY_UNVERIFIED"
    return None


def _inventory(session, pid):
    items = session.query(WealthItem).filter_by(portfolio_id=pid).populate_existing().all()
    names = Counter(_name(i.name) for i in items)
    positions = session.query(Position.name, Position.ticker, Position.symbol).filter_by(portfolio_id=pid)
    investments = {_name(v) for row in positions for v in row if v}
    owner = _owner(pid)
    result = {}
    for item in items:
        ref = f"wealth:{item.id}"
        reason = _reason(item, ref, names, investments, owner)
        if item.id == 7:
            from backend.services.portfolio_history.hsbc_statement_update import is_managed
            if is_managed(session, item):
                reason = "HSBC_STATEMENT_MANAGED"
        if not reason and item.item_type == "bank_cash":
            from backend.services.portfolio_history.hang_seng_cn import managed
            if managed(session, item):
                reason = "HANG_SENG_SMS_MANAGED"
        if not reason and item.item_type == "pension_insurance":
            from backend.services.portfolio_history.native_bank_binding import premium_managed
            if premium_managed(session, item):
                reason = "PENSION_PREMIUM_MANAGED"
        result[ref] = item, reason
    return result


def _available(session):
    return session.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='manual_wealth_receipts'")).scalar() == 1


def enrich_items(session, portfolio_id, items):
    """Live reader only. Never refresh a frozen view or infer audit from an older version."""
    inventory = _inventory(session, portfolio_id)
    available = _available(session)
    latest = {}
    if available:
        rows = session.execute(text("SELECT receipt_json FROM manual_wealth_receipts "
                                    "WHERE portfolio_id=:pid ORDER BY rowid DESC"), {"pid": portfolio_id})
        for raw, in rows:
            receipt = json.loads(raw)
            for r in receipt["items"]:
                latest.setdefault(r["asset_ref"], (r, receipt["audit_ref"]))
    for row in items:
        ref = f'wealth:{row["id"]}'
        item, reason = inventory[ref]
        version = _version(item)
        last, audit = latest.get(ref, ({}, None))
        matches = last.get("new_version") == version
        reason = reason or (None if available else "MIGRATION_REQUIRED")
        row.update(asset_ref=ref, record_version=version, update_eligible=not reason,
                   update_block_reason=reason, last_update_source=last["update_source"] if matches else None,
                   audit_ref=audit if matches else None)


def _check(inventory, update):
    item, reason = inventory.get(update["asset_ref"], (None, "NOT_FOUND"))
    if reason or item.currency != update["currency"]:
        _fail("INELIGIBLE")
    if _version(item) != update["record_version"]:
        _fail("VERSION_CONFLICT")
    return item


def _change(item, update, today):
    try:
        as_of = date.fromisoformat(update["value_as_of"])
    except ValueError:
        _fail("INVALID_INPUT")
    if (as_of.isoformat() != update["value_as_of"] or not item.value_as_of <= as_of <= today
            or update["update_source"] not in SOURCES
            or not re.fullmatch(r"(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,2})?", update["original_value"])):
        _fail("INVALID_INPUT")
    amount = Decimal(update["original_value"])
    if item.currency != "CNY" and configured_daily_path() is None:
        _fail("FX_UNAVAILABLE")
    try:
        cny, rate, day = wealth._base_currency_value(float(amount), item.currency)
    except Exception:
        _fail("FX_UNAVAILABLE")
    if (not math.isfinite(cny) or not math.isfinite(rate) or rate <= 0
            or (item.currency != "CNY" and not fx_date_is_current(day, today))):
        _fail("FX_UNAVAILABLE")
    return dict(update, name=item.name, item_type=item.item_type, category=item.category,
                included_in_net_worth=item.included_in_net_worth, source_type=item.source_type,
                previous_amount_basis="UNKNOWN" if item.item_type == "pension_insurance" else "REGISTERED_VALUE",
                amount_basis="CUMULATIVE_PREMIUM_PAID" if item.item_type == "pension_insurance" else "REGISTERED_VALUE",
                previous_value_as_of=item.value_as_of.isoformat(), previous_original_value=str(item.original_value),
                previous_cny=item.current_value, previous_fx_rate=item.fx_rate_to_cny,
                previous_fx_date=item.fx_rate_date, change_original=str(amount - Decimal(str(item.original_value))),
                current_value=cny, change_cny=round(cny - item.current_value, 2),
                fx_rate_to_cny=rate, fx_rate_date=day)


def _confirmation(fingerprint, items=()):
    premium = any(r["item_type"] == "pension_insurance" for r in items)
    return "确认更新 " + fingerprint[:12] + (" 养老险按累计实缴保费" if premium else "")


def preview(session, portfolio_id, updates):
    if not _available(session):
        _fail("STORAGE_UNAVAILABLE")
    if not isinstance(updates, list) or not 1 <= len(updates) <= 50:
        _fail("INVALID_INPUT")
    fields = {"asset_ref", "record_version", "currency", "original_value", "value_as_of", "update_source"}
    inventory = _inventory(session, portfolio_id)
    changes = []
    seen = set()
    for update in updates:
        if (not isinstance(update, dict) or set(update) != fields
                or not all(isinstance(x, str) for x in update.values()) or update["asset_ref"] in seen):
            _fail("INVALID_INPUT")
        seen.add(update["asset_ref"])
        changes.append(_change(_check(inventory, update), update, datetime.now(BJT).date()))
    token = secrets.token_hex(32)
    key = _hash(token)
    now = datetime.now(BJT)
    frozen = _json(dict(portfolio_id=portfolio_id, preview_id=key, items=changes,
                        created_at=now.isoformat(), expires_at=(now + timedelta(minutes=15)).isoformat(),
                        limitations=["BALANCE_ONLY", "NO_RETURN_OR_FLOW_INFERENCE", "STORED_CNY_COMPARISON",
                                     "EXISTING_INCLUSION_AND_RETIREMENT_RULES_APPLY"]))
    fingerprint = _hash(frozen)
    with _lock:
        tick = time.monotonic()
        for stale in [k for k, (expiry, _) in _pending.items() if expiry <= tick]:
            del _pending[stale]
        if len(_pending) >= 256:
            _fail("STORAGE_UNAVAILABLE")
        _pending[key] = tick + 900, frozen
    return dict(json.loads(frozen), preview_token=token, fingerprint=fingerprint,
                required_confirmation=_confirmation(fingerprint, changes))


def _apply(session, pid, key, fingerprint, confirmation):
    prior = session.execute(text("SELECT fingerprint, receipt_json FROM manual_wealth_receipts "
                                 "WHERE portfolio_id=:pid AND preview_id=:key"), dict(pid=pid, key=key)).first()
    if prior:
        if prior[0] != fingerprint:
            _fail("CONTENT_CHANGED")
        saved = json.loads(prior[1])
        if saved["confirmation_sha256"] != _hash(confirmation):
            _fail("CONFIRMATION_REQUIRED")
        return dict(saved, replayed=True)
    with _lock:
        expiry, frozen = _pending.get(key, (0, None))
    if frozen is None or time.monotonic() >= expiry:
        _fail("PREVIEW_EXPIRED")
    batch = json.loads(frozen)
    if batch["portfolio_id"] != pid or _hash(frozen) != fingerprint:
        _fail("CONTENT_CHANGED")
    if confirmation != _confirmation(fingerprint, batch["items"]):
        _fail("CONFIRMATION_REQUIRED")
    inventory = _inventory(session, pid)
    pairs = [(_check(inventory, r), r) for r in batch["items"]]
    verified = datetime.now(BJT)
    if verified >= datetime.fromisoformat(batch["expires_at"]):
        _fail("PREVIEW_EXPIRED")
    stamp = datetime.now(BJT).replace(tzinfo=None)
    for item, r in pairs:
        if item.currency != "CNY" and not fx_date_is_current(r["fx_rate_date"], verified.date()):
            _fail("FX_UNAVAILABLE")
        item.original_value = float(r["original_value"])
        item.current_value = r["current_value"]
        item.fx_rate_to_cny = r["fx_rate_to_cny"]
        item.fx_rate_date = r["fx_rate_date"]
        item.value_as_of = date.fromisoformat(r["value_as_of"])
        item.last_verified_at = verified.replace(tzinfo=None)
        item.updated_at = stamp
        snapshot = WealthItemSnapshot(item_id=item.id, value=item.current_value,
                                      value_as_of=item.value_as_of, created_at=stamp)
        session.add(snapshot)
        session.flush()
        session.refresh(item)
        if (item.fx_rate_to_cny != r["fx_rate_to_cny"] or item.fx_rate_date != r["fx_rate_date"]
                or item.current_value != r["current_value"] or item.original_value != float(r["original_value"])
                or item.value_as_of.isoformat() != r["value_as_of"]):
            _fail("STORAGE_UNAVAILABLE")
        r.update(snapshot_id=snapshot.id, new_version=_version(item))
    committed = datetime.now(BJT).isoformat()
    receipt = dict(batch, audit_ref="manual-wealth:" + key, fingerprint=fingerprint,
                   confirmation_sha256=_hash(confirmation), confirmation_basis="CLIENT_RELAYED_TEXT",
                   confirmation_received_at=verified.isoformat(), committed_at=committed, status="COMMITTED")
    session.execute(text("INSERT INTO manual_wealth_receipts "
                         "(portfolio_id,preview_id,fingerprint,committed_at,receipt_json) "
                         "VALUES (:pid,:key,:fp,:at,:data)"),
                    dict(pid=pid, key=key, fp=fingerprint, at=committed, data=_json(receipt)))
    return dict(receipt, replayed=False)


def commit(session, portfolio_id, preview_token, fingerprint, confirmation):
    if not all(isinstance(x, str) and re.fullmatch("[a-f0-9]{64}", x) for x in (preview_token, fingerprint)):
        _fail("INVALID_INPUT")
    if not isinstance(confirmation, str) or not confirmation:
        _fail("CONFIRMATION_REQUIRED")
    key = _hash(preview_token)
    if session.in_transaction():
        _fail("STORAGE_UNAVAILABLE")
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        receipt = _apply(session, portfolio_id, key, fingerprint, confirmation)
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        _fail("STORAGE_UNAVAILABLE")
    except Exception:
        session.rollback()
        raise
    with _lock:
        _pending.pop(key, None)
    return receipt
