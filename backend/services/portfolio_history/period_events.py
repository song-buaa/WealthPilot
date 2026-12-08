"""Validate and append source-attested period events in the existing History tables."""
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import re

from sqlalchemy import text

from app.models import WealthItem
from .daily_state import BANK_ITEMS, BROKERS, boundary
from .imports import owner_scope
from .models import HistoryImport, HistoryEvent, PERIOD_NAMESPACE
from .sources import MAX_EVENTS, MAX_REPORT, dumps, number

KINDS = frozenset({
    "EXTERNAL_CASH", "SCOPE_CHANGE", "CASH_TRANSFER", "SECURITY_TRANSFER", "EXECUTION",
    "DIVIDEND", "INTEREST", "FINANCING_INTEREST", "FEE", "TAX", "FX_CONVERSION",
    "FINANCING_PRINCIPAL", "CORPORATE_ACTION",
})
TRANSFERS = {"CASH_TRANSFER", "SECURITY_TRANSFER"}


def fingerprint(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", value)


def _sha(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)


def _valid_currency(value):
    return isinstance(value, str) and re.fullmatch("[A-Z]{3}", value)


def _bank_owner(session, portfolio_id, broker, account_id):
    refs = {f"wealth:{i}" for i in BANK_ITEMS[broker]}
    if account_id not in refs:
        raise ValueError("PERIOD_EVENT_OWNER_UNPROVEN")
    item = session.get(WealthItem, int(account_id.split(":")[1]))
    if (item is None or item.portfolio_id != portfolio_id or item.item_type != "bank_cash"
            or item.kind != "ASSET" or item.already_investment_accounted):
        raise ValueError("PERIOD_EVENT_OWNER_UNPROVEN")


def _event(raw):
    # A typed adapter must supply the stable economic id. A matching amount,
    # ticker or date on its own cannot establish cross-source identity.
    allowed = {"economic_id", "source_event_id", "kind", "business_date", "event_at", "currency",
               "native_amount", "direction", "instrument_ref", "quantity", "price", "commission",
               "commission_currency", "taxes", "fx_ref", "legs", "transfer_ref", "transfer_scope",
               "supersedes_sha256", "effective_at", "published_at", "observed_at", "included_in_economic_id"}
    if set(raw) - allowed or not _identifier(raw.get("economic_id")) or not _identifier(raw.get("source_event_id")):
        raise ValueError("PERIOD_EVENT_IDENTITY_INVALID")
    event = dict(raw)
    if event.get("included_in_economic_id") and (
        not _identifier(event["included_in_economic_id"]) or event["included_in_economic_id"] == event["economic_id"]
    ):
        raise ValueError("PERIOD_EVENT_INCLUSION_INVALID")
    kind, currency = event.get("kind"), event.get("currency")
    if (kind not in KINDS or not _valid_currency(currency)
            or event.get("direction") not in {"IN", "OUT", "BUY", "SELL", "CHANGE"}):
        raise ValueError("PERIOD_EVENT_SHAPE_INVALID")
    day = date.fromisoformat(event["business_date"])
    for field in ("event_at", "effective_at", "published_at", "observed_at"):
        if event.get(field):
            clock = datetime.fromisoformat(event[field])
            if clock.utcoffset() is None:
                raise ValueError("PERIOD_EVENT_CLOCK_UNPROVEN")
            event[field] = clock.astimezone(timezone.utc).isoformat()
            if field == "event_at" and not boundary(day) <= clock < boundary(date.fromordinal(day.toordinal() + 1)):
                raise ValueError("PERIOD_EVENT_CLOCK_UNPROVEN")
    for field in ("native_amount", "quantity", "price", "commission", "taxes"):
        if event.get(field) is not None:
            event[field] = number(event[field], positive=field in {"quantity", "price"})
    if event.get("commission_currency") is not None and not _valid_currency(event["commission_currency"]):
        raise ValueError("PERIOD_EVENT_SHAPE_INVALID")
    direction = event["direction"]
    if event.get("native_amount") is not None and direction in {"IN", "OUT"}:
        value = Decimal(event["native_amount"])
        if (value < 0 and direction == "IN") or (value > 0 and direction == "OUT"):
            raise ValueError("PERIOD_EVENT_DIRECTION_CONFLICT")
    if kind in TRANSFERS:
        if not _identifier(event.get("transfer_ref")) or event.get("transfer_scope") not in {"INTERNAL", "EXTERNAL", "UNKNOWN"}:
            raise ValueError("PERIOD_EVENT_TRANSFER_UNPROVEN")
        if kind == "SECURITY_TRANSFER" and not (event.get("instrument_ref") and event.get("quantity")):
            raise ValueError("PERIOD_EVENT_TRANSFER_UNPROVEN")
    elif kind == "FX_CONVERSION":
        legs = event.get("legs") or []
        if len(legs) != 2 or any(set(leg) != {"currency", "amount"} or not _valid_currency(leg["currency"]) for leg in legs):
            raise ValueError("PERIOD_EVENT_FX_LEGS_INVALID")
        normalized = sorted([{"currency": leg["currency"], "amount": number(leg["amount"])} for leg in legs],
                            key=lambda leg: leg["currency"])
        if normalized[0]["currency"] == normalized[1]["currency"] or Decimal(normalized[0]["amount"]) * Decimal(normalized[1]["amount"]) >= 0:
            raise ValueError("PERIOD_EVENT_FX_LEGS_INVALID")
        event["legs"] = normalized
    if event.get("fx_ref") is not None:
        fx = event["fx_ref"]
        if (set(fx) != {"pair", "source", "rate_date", "rate"} or fx["pair"] != currency + "/CNY"
                or not _identifier(fx["source"]) or date.fromisoformat(fx["rate_date"]) != day):
            raise ValueError("PERIOD_EVENT_FX_INVALID")
        event["fx_ref"] = {**fx, "rate": number(fx["rate"], positive=True)}
    return event


def economic_revision(event):
    return fingerprint({k: v for k, v in event.items() if k not in
                        {"source_event_id", "supersedes_sha256", "observed_at", "published_at"}})


def append_period_evidence(session, portfolio_id, broker, account_id, *, channel, source_sha256,
                           start, end, events, source_document, coverage_proof=None, definition_document=None):
    """Caller owns the import policy and authorization. Only verified adapters should call this."""
    if (not _identifier(channel) or not _sha(source_sha256) or not start < end
            or not isinstance(source_document, bytes) or not 0 < len(source_document) <= MAX_REPORT
            or hashlib.sha256(source_document).hexdigest() != source_sha256
            or len(events) > MAX_EVENTS):
        raise ValueError("PERIOD_EVIDENCE_INVALID")
    if session.in_transaction():
        raise ValueError("HISTORY_IMPORT_REQUIRES_NEW_TRANSACTION")
    if coverage_proof is not None:
        kinds = coverage_proof.get("complete_kinds")
        owners = coverage_proof.get("identity_account_refs")
        if (set(coverage_proof) - {"complete_kinds", "definition_sha256", "identity_account_refs"}
                or not isinstance(kinds, list) or not kinds or not set(kinds) <= KINDS
                or (owners is not None and (not isinstance(owners, list) or not owners or len(owners) > 100
                    or not all(_identifier(ref) for ref in owners) or len(set(owners)) != len(owners)))
                or not _sha(coverage_proof["definition_sha256"])
                or coverage_proof["definition_sha256"] == source_sha256
                or not isinstance(definition_document, bytes) or not 0 < len(definition_document) <= MAX_REPORT
                or hashlib.sha256(definition_document).hexdigest() != coverage_proof["definition_sha256"]):
            raise ValueError("PERIOD_COVERAGE_PROOF_INVALID")
        coverage_proof = {**coverage_proof, "complete_kinds": sorted(set(kinds))}
    records = [_event(e) for e in events]
    if len({(e["kind"], e["economic_id"]) for e in records}) != len(records):
        raise ValueError("PERIOD_EVENT_DUPLICATE")
    if any(not start.isoformat() <= event["business_date"] < end.isoformat() for event in records):
        raise ValueError("PERIOD_EVIDENCE_RANGE_INVALID")
    source = PERIOD_NAMESPACE + channel
    digest = fingerprint([source_sha256, start.isoformat(), end.isoformat(), coverage_proof, sorted(records, key=lambda e: (e['kind'], e['economic_id']))])
    session.execute(text("BEGIN IMMEDIATE"))
    try:
        if broker in BANK_ITEMS:
            _bank_owner(session, portfolio_id, broker, account_id)
        elif broker in BROKERS and broker != "snowball":
            owner_scope(session, portfolio_id, broker, account_id)
        else:
            raise ValueError("PERIOD_EVENT_OWNER_UNPROVEN")
        receipt_id = fingerprint([portfolio_id, broker, account_id, source, digest])
        if session.get(HistoryImport, receipt_id) is not None:
            session.rollback()
            return receipt_id
        previous = session.query(HistoryEvent).filter(
            HistoryEvent.portfolio_id == portfolio_id, HistoryEvent.broker == broker,
            HistoryEvent.account_id == account_id,
            HistoryEvent.instrument_key.in_({PERIOD_NAMESPACE + e["economic_id"] for e in records}),
            HistoryEvent.kind.in_({PERIOD_NAMESPACE + e["kind"] for e in records}),
        ).order_by(HistoryEvent.id.desc()).all()
        latest = {}
        for row in previous:
            latest.setdefault((row.kind, row.instrument_key), json.loads(row.payload_json))
        session.add(HistoryImport(id=receipt_id, portfolio_id=portfolio_id, broker=broker, account_id=account_id,
            source=source, digest=digest, imported_at=datetime.now(timezone.utc).isoformat(),
            coverage_start=boundary(start).isoformat(), coverage_end=boundary(end).isoformat(),
            evidence_json=dumps({"source_sha256": source_sha256, "schema": PERIOD_NAMESPACE,
                                 "coverage_proof": coverage_proof,
                                 "events": [{"kind": e["kind"], "economic_id": e["economic_id"],
                                             "source_event_id": e["source_event_id"],
                                             "revision": economic_revision(e)} for e in records]})))
        session.flush()
        for event in records:
            kind = PERIOD_NAMESPACE + event["kind"]
            identity = PERIOD_NAMESPACE + event["economic_id"]
            old = latest.get((kind, identity))
            revision = economic_revision(event)
            if old and economic_revision(old) == revision:
                continue  # cross-source evidence is retained in the immutable receipt
            if (economic_revision(old) if old else None) != event.get("supersedes_sha256"):
                raise ValueError("PERIOD_EVENT_REVISION_CONFLICT")
            session.add(HistoryEvent(portfolio_id=portfolio_id, broker=broker, account_id=account_id,
                kind=kind, instrument_key=identity, symbol=PERIOD_NAMESPACE, currency=event["currency"],
                executed_at=event.get("event_at") or event["business_date"], import_id=receipt_id,
                external_id=fingerprint([identity, revision, receipt_id]), payload_json=dumps(event)))
        session.commit()
        return receipt_id
    except Exception:
        session.rollback()
        raise
