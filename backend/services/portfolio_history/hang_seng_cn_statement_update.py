"""Confirmed Hang Seng statement calibration using the existing wealth receipts."""
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import secrets
import time
from threading import Lock

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.models import WealthItemSnapshot
from app.shared_sqlite import private_file
from backend.services.consumption.gmail_auth import private_directory, write_private
from backend.services.manual_wealth import BJT, _available, _version
from .hang_seng_cn import PREFIX as SMS_PREFIX, STATEMENT_PREFIX as PREFIX, Binding, _load_bound_item, _value, last_applied, last_statement
from .hang_seng_cn_statement import parse_hang_seng_statement
from .hsbc_balance import Statement
from .hsbc_statement_update import _digest, _json

CONFIG_ENV = "WEALTHPILOT_HANG_SENG_CN_STATEMENT_FILE"
_lock = Lock()
_pending = {}


class Account(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    account: str = Field(pattern=r"^[0-9]{3}-[0-9]{5,9}-[0-9]{3}$")
    binding: Binding


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    archive: str
    accounts: list[Account] = Field(min_length=1, max_length=12)


def _fail(code):
    raise ValueError("HANG_SENG_STATEMENT_" + code)


def _config(pid):
    try:
        path = private_file(Path(os.environ[CONFIG_ENV]))
        if path.stat().st_size > 16384:
            _fail("NOT_CONFIGURED")
        conf = Config.model_validate_json(path.read_bytes())
        if (any(a.binding.portfolio_id != pid for a in conf.accounts)
                or len({a.binding.item_id for a in conf.accounts}) != len(conf.accounts)
                or len({(a.account, a.binding.currency) for a in conf.accounts}) != len(conf.accounts)
                or any(not a.account.replace("-", "").endswith(a.binding.account_suffix) for a in conf.accounts)):
            _fail("NOT_CONFIGURED")
        return conf
    except (OSError, KeyError, ValueError):
        _fail("NOT_CONFIGURED")


def _confirmation(fingerprint):
    return "确认校准恒生中国结单 " + fingerprint[:12]


def _receipt(session, pid, column, value):
    condition = {"key": "preview_id=:value", "fingerprint": "fingerprint=:value"}[column]
    result = session.execute(text(
        "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
        "AND preview_id LIKE :prefix AND " + condition),
        {"pid": pid, "prefix": PREFIX + "%", "value": value}).scalar_one_or_none()
    return json.loads(result) if result else None


def _overlap(session, item, component, start, end):
    records = session.execute(text(
        "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
        "AND preview_id LIKE :prefix AND json_extract(receipt_json, '$.item_id')=:item "
        "AND substr(json_extract(receipt_json, '$.bank_event_at'),1,10) BETWEEN :start AND :end LIMIT 1001"),
        dict(pid=item.portfolio_id, prefix=SMS_PREFIX + "%", item=item.id,
             start=start.isoformat(), end=end.isoformat())).scalars().all()
    if len(records) > 1000:
        _fail("NOTICE_SCAN_LIMIT")
    rows = Counter((row.date.isoformat(), row.amount, row.balance) for row in component.rows)
    notices = [json.loads(row) for row in records]
    facts = Counter((n["bank_event_at"][:10], Decimal(n["signed_amount"]), Decimal(n["reported_post_balance"]))
                    for n in notices)
    matched = set()
    for notice in notices:
        key = (notice["bank_event_at"][:10], Decimal(notice["signed_amount"]),
               Decimal(notice["reported_post_balance"]))
        if rows[key] == facts[key] == 1:
            matched.add(notice["key"])
    return matched, len(records) - len(matched)


def _build(session, conf, statement, now):
    components = {c.ref: c for c in statement.components}
    if set(components) != {f"wealth-{a.binding.item_id}" for a in conf.accounts}:
        _fail("ACCOUNT_UNVERIFIED")
    rows = []
    for a in conf.accounts:
        item = _load_bound_item(session, a.binding)
        ref = f"wealth:{item.id}"
        component = components[f"wealth-{item.id}"]
        if component.currency != a.binding.currency:
            _fail("ACCOUNT_UNVERIFIED")
        prior = last_statement(session, item)
        if prior and prior["statement"]["statement_date"] > statement.statement_date.isoformat():
            _fail("OLDER_THAN_CURRENT_BALANCE")
        last = last_applied(session, item)
        matched, unmatched = _overlap(session, item, component, statement.period_start, statement.statement_date)
        if (last and last["bank_event_at"][:10] == statement.statement_date.isoformat()
                and last["key"] not in matched
                and Decimal(last["reported_post_balance"]) != component.closing):
            _fail("SAME_DAY_BALANCE_UNVERIFIED")
        later = last if last and datetime.fromisoformat(last["bank_event_at"]).date() > statement.statement_date else None
        if item.value_as_of > statement.statement_date and (
                not later or datetime.fromisoformat(later["bank_event_at"]).date() != item.value_as_of
                or Decimal(str(item.original_value)) != Decimal(later["reported_post_balance"])):
            _fail("OLDER_THAN_CURRENT_BALANCE")
        amount = Decimal(later["reported_post_balance"]) if later else component.closing
        # A later bank-reported balance supersedes all earlier SMS deltas.
        cny, rate, fx_date = _value(component.currency, amount, now.date())
        rows.append(dict(asset_ref=ref, label=item.name, currency=component.currency,
                         previous_amount=str(item.original_value), statement_balance=str(component.closing),
                         amount=str(amount), cny=str(cny), fx_rate=str(rate), fx_date=fx_date,
                         date=item.value_as_of.isoformat() if later else statement.statement_date.isoformat(),
                         quality="BANK_NOTICE_BALANCE" if later else "BANK_STATEMENT_BALANCE",
                         latest_notice_ref=later["key"] if later else None,
                         movement_count=len(component.rows), matched_notices=len(matched),
                         unmatched_notices=unmatched, version=_version(item)))
    return rows


def preview_statement(session, pid, pdf, *, now=None):
    if not _available(session):
        _fail("STORAGE_UNAVAILABLE")
    now = now or datetime.now(BJT)
    config = _config(pid)
    try:
        statement = parse_hang_seng_statement(
            pdf, {(a.account, a.binding.currency): f"wealth-{a.binding.item_id}" for a in config.accounts})
    except Exception:
        _fail("PDF_UNVERIFIED")
    if statement.statement_date > now.date():
        _fail("DATE_UNVERIFIED")
    rows = _build(session, config, statement, now)
    key = PREFIX + _digest(_json(sorted(row["asset_ref"] for row in rows)).encode()) + ":" + statement.statement_date.isoformat()
    token = secrets.token_hex(32)
    token_key = _digest(token.encode())
    record = dict(portfolio_id=pid, key=key, raw_sha256=_digest(pdf), rows=rows,
                  owner_digest=_digest(_json([a.model_dump() for a in config.accounts]).encode()),
                  statement=statement.model_dump(mode="json"), expires_at=(now + timedelta(minutes=15)).isoformat())
    frozen = _json(record)
    fp = _digest((token_key + frozen).encode())
    with _lock:
        tick = time.monotonic()
        for expired in [k for k, value in _pending.items() if value[0] <= tick]:
            del _pending[expired]
        if len(_pending) >= 16:
            _fail("STORAGE_UNAVAILABLE")
        _pending[token_key] = tick + 900, frozen, pdf
    return dict(status="PREVIEW", raw_sha256=record["raw_sha256"], statement_date=statement.statement_date.isoformat(),
                period_start=statement.period_start.isoformat(),
                balances=[{k: v for k, v in row.items() if k != "version"} for row in rows],
                transaction_coverage="STATEMENT_RECONCILED_CLASSIFICATION_UNKNOWN", preview_token=token,
                fingerprint=fp, expires_at=record["expires_at"], required_confirmation=_confirmation(fp))


def _result(record, replayed):
    return dict(status="COMMITTED", audit_ref=record["key"], replayed=replayed,
                raw_sha256=record["raw_sha256"],
                balances=[{k: v for k, v in row.items() if k != "version"} for row in record["rows"]])


def commit_statement(session, pid, token, fp, confirmation, *, now=None):
    if not all(re.fullmatch(r"[a-f0-9]{64}", value) for value in (token, fp)):
        _fail("INVALID_INPUT")
    if confirmation != _confirmation(fp):
        _fail("CONFIRMATION_REQUIRED")
    now = now or datetime.now(BJT)
    token_key = _digest(token.encode())
    with _lock:
        expiry, frozen, pdf = _pending.get(token_key, (0, None, None))
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        if not _available(session):
            _fail("STORAGE_UNAVAILABLE")
        if saved := _receipt(session, pid, "fingerprint", fp):
            if saved["token_sha256"] != token_key:
                _fail("CONTENT_CHANGED")
            session.rollback()
            return _result(saved, True)
        if frozen is None or time.monotonic() >= expiry:
            _fail("PREVIEW_EXPIRED")
        record = json.loads(frozen)
        if record["portfolio_id"] != pid or _digest((token_key + frozen).encode()) != fp:
            _fail("CONTENT_CHANGED")
        configuration = _config(pid)
        if record["owner_digest"] != _digest(_json([a.model_dump() for a in configuration.accounts]).encode()):
            _fail("CONTENT_CHANGED")
        statement = Statement.model_validate(record["statement"])
        if existing := _receipt(session, pid, "key", record["key"]):
            if existing["raw_sha256"] != record["raw_sha256"]:
                _fail("DATE_CONFLICT")
            session.rollback()
            # Keep the original immutable write receipt on repeated uploads.
            return _result(existing, True)
        if _build(session, configuration, statement, now) != record["rows"]:
            _fail("VERSION_CONFLICT")
        dest = private_directory(Path(configuration.archive)) / (record["raw_sha256"] + ".pdf")
        if not dest.exists():
            write_private(dest, pdf)
        if _digest(private_file(dest).read_bytes()) != record["raw_sha256"]:
            _fail("ARCHIVE_MISMATCH")
        stamp = now.replace(tzinfo=None)
        for account, row in zip(configuration.accounts, record["rows"], strict=True):
            item = _load_bound_item(session, account.binding)
            if row["latest_notice_ref"] is not None:
                continue
            item.original_value, item.current_value = float(row["amount"]), float(row["cny"])
            item.fx_rate_to_cny, item.fx_rate_date = float(row["fx_rate"]), row["fx_date"]
            item.value_as_of, item.last_verified_at, item.updated_at = statement.statement_date, stamp, stamp
            session.add(WealthItemSnapshot(item_id=item.id, value=item.current_value,
                                          value_as_of=item.value_as_of, created_at=stamp))
        record.update(token_sha256=token_key, items=[], item_ids=[a.binding.item_id for a in configuration.accounts])
        session.execute(text("INSERT INTO manual_wealth_receipts "
                             "(portfolio_id,preview_id,fingerprint,committed_at,receipt_json) "
                             "VALUES (:pid,:key,:fp,:at,:data)"),
                        dict(pid=pid, key=record["key"], fp=fp, at=now.isoformat(), data=_json(record)))
        session.commit()
    except Exception:
        session.rollback()
        raise
    with _lock:
        _pending.pop(token_key, None)
    return _result(record, False)
