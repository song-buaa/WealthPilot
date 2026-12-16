"""Owner-bound statement preview, confirmed baseline and current wealth projection."""
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
from threading import Lock
import time

from sqlalchemy import func, text
from sqlalchemy.exc import SQLAlchemyError

from app.fx_service import configured_daily_path, fx_service, fx_date_is_current, use_daily_valuation
from app.models import WealthItem, WealthItemSnapshot
from app.shared_sqlite import private_file
from backend.services.manual_wealth import BJT, _available, _version
from backend.services.wealth_service import registered_bank_identity
from .hsbc_balance import Notice, Statement, reconcile_notices
from .hsbc_statement import parse_one_statement
from .models import HistoryEvent, HistoryImport, PERIOD_NAMESPACE

PREFIX = "hsbc-statement:"
ITEM = 7
_pending = {}
_lock = Lock()


def _fail(reason):
    raise ValueError("HSBC_STATEMENT_" + reason)


def _digest(raw):
    return sha256(raw).hexdigest()


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _latest(session, pid, key=None):
    if not _available(session):
        return None
    if key is None:
        result = session.execute(text(
            "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
            "AND preview_id LIKE :prefix ORDER BY preview_id DESC LIMIT 1"),
            {"pid": pid, "prefix": PREFIX + "%"}).scalar()
    else:
        result = session.execute(text(
            "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid AND preview_id=:key"),
            {"pid": pid, "key": key}).scalar()
    return json.loads(result) if result else None


def snapshot_basis(session, item, snapshot_id):
    """Resolve the receipt for this immutable snapshot, never the latest baseline."""
    if item.id != ITEM or not _available(session):
        return None
    result = session.execute(text(
        "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid AND preview_id LIKE :prefix "
        "AND json_extract(receipt_json, '$.snapshot_id')=:snapshot"),
        {"pid": item.portfolio_id, "prefix": PREFIX + "%", "snapshot": snapshot_id}).scalar_one_or_none()
    if result:
        proof = json.loads(result)
        return proof["projection"]
    return None


def is_managed(session, item):
    return item.id == ITEM and _latest(session, item.portfolio_id) is not None


def _binding(session, pid):
    from backend.services.consumption.gmail_sync import CONFIG_ENV
    item = session.get(WealthItem, ITEM)
    if (item is None or item.portfolio_id != pid or item.kind != "ASSET" or item.currency != "HKD"
            or item.item_type != "bank_cash" or item.already_investment_accounted):
        _fail("INELIGIBLE")
    try:
        config = json.loads(private_file(Path(os.environ[CONFIG_ENV])).read_bytes())
        account = config["hsbc_source"]
        scope_file = private_file(Path(os.environ["WEALTHPILOT_INVESTABLE_EVIDENCE_FILE"]))
        scope = json.loads(scope_file.read_bytes())
        if (account["enabled"] is not True or account["portfolio_id"] != pid
                or scope["portfolio_id"] != pid
                or scope["registered_bank_identities"]["wealth:7"] != registered_bank_identity(item)):
            _fail("IDENTITY_UNVERIFIED")
    except (KeyError, OSError, TypeError, ValueError):
        _fail("IDENTITY_UNVERIFIED")
    return item, account["account_mask"]


def _bank_notices(session, pid, statement):
    refs = [c.ref for c in statement.components if c.currency == "HKD" and c.kind == "SAVINGS"]
    if len(refs) != 1:
        _fail("HKD_SAVINGS_SCOPE_UNVERIFIED")
    rows = session.query(HistoryEvent).join(HistoryImport, HistoryEvent.import_id == HistoryImport.id).filter(
        HistoryEvent.portfolio_id == pid, HistoryEvent.broker == "HSBC_ONE", HistoryEvent.account_id == "wealth:7",
        HistoryImport.portfolio_id == pid, HistoryImport.broker == "HSBC_ONE", HistoryImport.account_id == "wealth:7",
        HistoryImport.source == PERIOD_NAMESPACE + "hsbc-gmail",
        func.json_extract(HistoryEvent.payload_json, "$.business_date") >= statement.period_start.isoformat()
    ).limit(1001).all()
    if len(rows) > 1000:
        _fail("NOTICE_SCAN_LIMIT")
    for row in rows:
        event = json.loads(row.payload_json)
        if event["business_date"] < statement.period_start.isoformat():
            continue
        if event["kind"] == "CASH_TRANSFER" and event["currency"] == "HKD":
            yield Notice(event_ref=_digest(event["economic_id"].encode()), statement_ref=refs[0],
                         business_date=event["business_date"], observed_at=event["observed_at"],
                         currency="HKD", amount=event["native_amount"])


def _valued(statement, balances, today):
    if configured_daily_path() is None:
        _fail("FX_UNAVAILABLE")
    amounts = []
    with use_daily_valuation():
        for row in statement.components:
            quote = fx_service.get_quote(row.currency, "CNY")
            if (quote.rate is None or quote.rate <= 0 or not fx_date_is_current(quote.rate_date, today)):
                _fail("FX_UNAVAILABLE")
            value = (balances[row.ref] * Decimal(str(quote.rate))).quantize(Decimal("0.01"))
            amounts.append(dict(ref=row.ref, currency=row.currency, kind=row.kind, amount=balances[row.ref],
                                cny_amount=value, fx=quote.to_dict(), maturity_date=row.maturity_date,
                                annual_rate_percent=row.annual_rate_percent))
    return amounts, sum((a["cny_amount"] for a in amounts), Decimal(0))


def _projection(session, pid, statement, today, *, through=None):
    as_of = through or today
    notices = [n for n in _bank_notices(session, pid, statement) if n.business_date <= as_of]
    state = reconcile_notices(statement, notices, as_of=as_of)
    amounts, total = _valued(statement, state.pop("balances"), today)
    return dict(state, components=amounts, cny_total=total)


def _poll_issue():
    try:
        cfg_path = Path(os.environ["WEALTHPILOT_CONSUMPTION_SYNC_CONFIG"])
        cfg = json.loads(private_file(cfg_path).read_bytes())
        p = Path(cfg["archive"]) / "hsbc-evidence" / "poll-cursor.json"
        cursor = json.loads(private_file(p).read_bytes())
        source = cfg["hsbc_source"]
        if cursor["activation_ms"] != source["discover_after_ms"]:
            return "HSBC_NOTICE_POLL_UNVERIFIED"
        if cursor["failures"]:
            return "HSBC_NOTICE_POLL_FAILED"
        if int(time.time() * 1000) - cursor["checked_ms"] > 3 * source["poll_minutes"] * 60000:
            return "HSBC_NOTICE_POLL_STALE"
    except (KeyError, ValueError, TypeError, OSError):
        return "HSBC_NOTICE_POLL_UNVERIFIED"
    return None


def current_balance(session, item):
    if item.id != ITEM:
        return None
    base = _latest(session, item.portfolio_id)
    if base is None:
        return None
    if base["owner_identity"] != registered_bank_identity(item) or item.already_investment_accounted:
        return None
    try:
        if not configured_daily_path():
            _fail("FX_UNAVAILABLE")
        result = _projection(session, item.portfolio_id, Statement.model_validate(base["statement"]),
                             datetime.now(BJT).date())
        if issue := _poll_issue():
            if result["quality"] != "STATEMENT_AT_DATE":
                result["quality"] = "GAP_OR_STALE"
            result["issues"].append(issue)
        return json.loads(_json(result))
    except (ValueError, SQLAlchemyError):
        # Scope, valuation or input failures preserve the last transaction's published total.
        return dict(base["projection"], quality="GAP_OR_STALE",
                    issues=["HSBC_BALANCE_LAST_GOOD"])


def _confirm(fingerprint):
    return "确认校准汇丰结单 " + fingerprint[:12]


def preview_statement(session, portfolio_id, pdf_bytes):
    if not _available(session):
        _fail("STORAGE_UNAVAILABLE")
    item, mask = _binding(session, portfolio_id)
    try:
        statement = parse_one_statement(pdf_bytes, lambda account: account[:7] + "XXX-XXX" == mask)
    except Exception:
        _fail("PDF_UNVERIFIED")
    now = datetime.now(BJT)
    prior = _latest(session, portfolio_id)
    if prior and statement.statement_date.isoformat() < prior["statement"]["statement_date"]:
        _fail("OLDER_THAN_CURRENT_BASELINE")
    projection = _projection(session, portfolio_id, statement, now.date())
    previous_at_statement = None
    if prior:
        previous_at_statement = _projection(session, portfolio_id,
                                            Statement.model_validate(prior["statement"]), now.date(),
                                            through=statement.statement_date)
    token = secrets.token_hex(32)
    frozen = _json(dict(portfolio_id=portfolio_id, asset_ref="wealth:7", statement=statement.model_dump(mode="json"),
                        raw_sha256=_digest(pdf_bytes), key=PREFIX + statement.statement_date.isoformat(),
                        previous_balance=current_balance(session, item), legacy_cny=item.current_value,
                        previous_at_statement=previous_at_statement,
                        expected_version=_version(item), owner_identity=registered_bank_identity(item),
                        prior_fingerprint=prior["fingerprint"] if prior else None, projection=projection,
                        expires_at=(now + timedelta(minutes=15)).isoformat()))
    key = _digest(token.encode())
    fingerprint = _digest((key + frozen).encode())
    with _lock:
        tick = time.monotonic()
        for expired in [k for k, (ttl, _, _) in _pending.items() if ttl <= tick]:
            del _pending[expired]
        if len(_pending) >= 16:
            _fail("STORAGE_UNAVAILABLE")
        _pending[key] = tick + 900, frozen, pdf_bytes
    public = json.loads(frozen)
    public.pop("owner_identity")
    # Only return redacted summaries. Raw rows remain server-owned.
    public["statement"] = dict(
        period_start=statement.period_start.isoformat(), statement_date=statement.statement_date.isoformat(),
        components=[dict(ref=c.ref, currency=c.currency, kind=c.kind, opening=str(c.opening) if c.opening is not None else None,
                         closing=str(c.closing), movement_count=len(c.rows)) for c in statement.components],
        transaction_coverage="STATEMENT_BALANCES_RECONCILED_EVENT_CLASSIFICATION_PENDING")
    if previous_at_statement:
        old = {r["ref"]: r["amount"] for r in previous_at_statement["components"]}
        public["statement_balance_diff"] = [
            dict(ref=c.ref, currency=c.currency, delta=str(c.closing - old[c.ref]) if c.ref in old else None)
            for c in statement.components]
    return dict(public, preview_token=token, fingerprint=fingerprint, required_confirmation=_confirm(fingerprint))


def commit_statement(session, portfolio_id, preview_token, fingerprint, confirmation):
    if not all(isinstance(x, str) and re.fullmatch("[a-f0-9]{64}", x) for x in (preview_token, fingerprint)):
        _fail("INVALID_INPUT")
    if confirmation != _confirm(fingerprint):
        _fail("CONFIRMATION_REQUIRED")
    token_key = _digest(preview_token.encode())
    with _lock:
        expires, frozen, raw = _pending.get(token_key, (0, None, None))
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        prior = _latest(session, portfolio_id)
        saved = session.execute(text(
            "SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:pid "
            "AND preview_id LIKE :prefix AND fingerprint=:fp"),
            {"pid": portfolio_id, "prefix": PREFIX + "%", "fp": fingerprint}).scalar()
        if saved:
            record = json.loads(saved)
            if record["token_sha256"] != token_key:
                _fail("CONTENT_CHANGED")
            session.rollback()
            return dict(status="COMMITTED", audit_ref=record["key"], projection=record["projection"], replayed=True)
        if frozen is None or time.monotonic() >= expires:
            _fail("PREVIEW_EXPIRED")
        record = json.loads(frozen)
        if record["portfolio_id"] != portfolio_id or _digest((token_key + frozen).encode()) != fingerprint:
            _fail("CONTENT_CHANGED")
        item, _ = _binding(session, portfolio_id)
        if (_version(item) != record["expected_version"]
                or (prior["fingerprint"] if prior else None) != record["prior_fingerprint"]):
            _fail("VERSION_CONFLICT")
        existing = _latest(session, portfolio_id, record["key"])
        if existing:
            if existing["raw_sha256"] != record["raw_sha256"]:
                _fail("STATEMENT_DATE_CONFLICT")
            session.rollback()
            return dict(status="COMMITTED", audit_ref=existing["key"], projection=existing["projection"], replayed=True)
        now = datetime.now(BJT)
        statement = Statement.model_validate(record["statement"])
        state = _projection(session, portfolio_id, statement, now.date())
        if _json(state) != _json(record["projection"]):
            _fail("VERSION_CONFLICT")
        # Existing bank evidence private archive. No PDF leaves this host.
        from backend.services.consumption.gmail_auth import private_directory, write_private
        from backend.services.consumption.gmail_sync import CONFIG_ENV
        config = json.loads(private_file(Path(os.environ[CONFIG_ENV])).read_bytes())
        dest = private_directory(Path(config["archive"]) / "hsbc-evidence") / (record["raw_sha256"] + ".pdf")
        if not dest.exists():
            write_private(dest, raw)
        if _digest(private_file(dest).read_bytes()) != record["raw_sha256"]:
            _fail("ARCHIVE_MISMATCH")
        record.update(fingerprint=fingerprint, token_sha256=token_key, items=[], committed_at=now.isoformat())
        snapshot = WealthItemSnapshot(item_id=ITEM, value=float(state["cny_total"]), value_as_of=now.date(),
                                      created_at=now.replace(tzinfo=None))
        session.add(snapshot)
        session.flush()
        record["snapshot_id"] = snapshot.id
        session.execute(text("INSERT INTO manual_wealth_receipts "
                             "(portfolio_id,preview_id,fingerprint,committed_at,receipt_json) "
                             "VALUES (:pid,:key,:fp,:at,:body)"),
                        dict(pid=portfolio_id, key=record["key"], fp=fingerprint, at=now.isoformat(), body=_json(record)))
        session.commit()
    except Exception:
        session.rollback()
        raise
    with _lock:
        _pending.pop(token_key, None)
    return dict(status="COMMITTED", audit_ref=record["key"], projection=record["projection"], replayed=False)
