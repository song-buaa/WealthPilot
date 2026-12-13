"""Validate and append source-attested period events in the existing History tables."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import re

from sqlalchemy import text

from app.models import WealthItem
from .daily_state import BANK_ITEMS, BROKERS, OPENING_DAY, boundary
from .imports import owner_scope
from .models import HistoryImport, HistoryEvent, PERIOD_NAMESPACE
from .sources import MAX_EVENTS, MAX_REPORT, dumps, number

KINDS = frozenset({
    "EXTERNAL_CASH", "SCOPE_CHANGE", "CASH_TRANSFER", "SECURITY_TRANSFER", "EXECUTION",
    "DIVIDEND", "INTEREST", "FINANCING_INTEREST", "FEE", "TAX", "FX_CONVERSION",
    "FINANCING_PRINCIPAL", "CORPORATE_ACTION",
})
TRANSFERS = {"CASH_TRANSFER", "SECURITY_TRANSFER"}
PRINCIPAL_KINDS = {"EXTERNAL_CASH", "SCOPE_CHANGE", *TRANSFERS}
MAX_BOUNDARY_ESTIMATE_LOOKBACK = timedelta(hours=4)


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


def _event(raw, *, broker=None):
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
    if (kind not in KINDS or not (_valid_currency(currency) or broker == "binance" and currency == "USDT")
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


def valuation_owner_binding(portfolio_id, broker, account_id):
    return fingerprint(["period_boundary_valuation", portfolio_id, broker, account_id])


def boundary_valuation_proof(proof, source_sha256, owner_binding):
    """Normalize an owner's reviewed attestation of an existing boundary value."""
    required = {"business_date", "revision", "evidence_sha256", "source_sha256", "basis", "source_ref",
                "valuation_at", "observed_at", "finance_coverage", "settlement_coverage",
                "inventory_coverage", "continuity", "net_value_cny", "owner_binding"}
    if (not isinstance(proof, dict) or set(proof) != required
            or proof["source_sha256"] != source_sha256 or not _sha(source_sha256)
            or not _sha(proof["evidence_sha256"]) or not _identifier(proof["source_ref"])
            or type(proof["revision"]) is not int or proof["revision"] < 1
            or proof["basis"] not in {"AUTHORITATIVE_NET_VALUE", "RECONCILED_COMPONENTS"}
            or proof["inventory_coverage"] != "COMPLETE"
            or proof["finance_coverage"] not in {"COMPLETE", "NOT_APPLICABLE"}
            or proof["settlement_coverage"] not in {"COMPLETE", "NOT_APPLICABLE"}):
        raise ValueError("PERIOD_BOUNDARY_PROOF_INVALID")
    day = date.fromisoformat(proof["business_date"])
    if day == OPENING_DAY:
        raise ValueError("PERIOD_OPENING_PROOF_IMMUTABLE")
    if proof["owner_binding"] != owner_binding:
        raise ValueError("PERIOD_BOUNDARY_PROOF_OWNER_MISMATCH")
    cutoff = boundary(day)
    valued = datetime.fromisoformat(proof["valuation_at"])
    observed = datetime.fromisoformat(proof["observed_at"])
    if valued.utcoffset() is None or observed.utcoffset() is None or not (
            cutoff - MAX_BOUNDARY_ESTIMATE_LOOKBACK <= valued <= cutoff and valued <= observed):
        raise ValueError("PERIOD_BOUNDARY_PROOF_CLOCK_INVALID")
    exact = valued == cutoff and proof["basis"] == "AUTHORITATIVE_NET_VALUE"
    if proof["continuity"] not in ({"EXACT", "RECONCILED"} if exact else {"RECONCILED"}):
        raise ValueError("PERIOD_BOUNDARY_CONTINUITY_UNPROVEN")
    return {**proof, "valuation_at": valued.astimezone(timezone.utc).isoformat(),
            "observed_at": observed.astimezone(timezone.utc).isoformat(),
            "net_value_cny": number(proof["net_value_cny"]), "quality": "FACT" if exact else "ESTIMATE"}


def economic_revision(event):
    return fingerprint({k: v for k, v in event.items() if k not in
                        {"source_event_id", "supersedes_sha256", "observed_at", "published_at"}})


def append_period_evidence(session, portfolio_id, broker, account_id, *, channel, source_sha256,
                           start, end, events, source_document, coverage_proof=None, definition_document=None,
                           reviewed_boundary_document=None, commit=True):
    """Caller owns the import policy and authorization. Only verified adapters should call this."""
    if (not _identifier(channel) or not _sha(source_sha256) or not start < end
            or not isinstance(source_document, bytes) or not 0 < len(source_document) <= MAX_REPORT
            or hashlib.sha256(source_document).hexdigest() != source_sha256
            or len(events) > MAX_EVENTS):
        raise ValueError("PERIOD_EVIDENCE_INVALID")
    if (commit and session.in_transaction()) or (not commit and not session.in_nested_transaction()):
        raise ValueError("HISTORY_IMPORT_REQUIRES_NEW_TRANSACTION")
    if coverage_proof is not None:
        kinds = coverage_proof.get("complete_kinds")
        owners = coverage_proof.get("identity_account_refs")
        excluded = coverage_proof.get("not_applicable_kinds", [])
        instrument = coverage_proof.get("instrument_ref")
        if (set(coverage_proof) - {"complete_kinds", "definition_sha256", "identity_account_refs", "not_applicable_kinds",
                                  "instrument_ref"}
                or ("instrument_ref" in coverage_proof and
                    (not _identifier(instrument) or owners is not None or not kinds))
                or not isinstance(kinds, list) or not set(kinds) <= KINDS
                or not isinstance(excluded, list) or not set(excluded) <= PRINCIPAL_KINDS
                or not (kinds or excluded) or set(kinds) & set(excluded)
                or (owners is not None and (not isinstance(owners, list) or not owners or len(owners) > 100
                    or not all(_identifier(ref) for ref in owners) or len(set(owners)) != len(owners)))
                or not _sha(coverage_proof["definition_sha256"])
                or coverage_proof["definition_sha256"] == source_sha256
                or not isinstance(definition_document, bytes) or not 0 < len(definition_document) <= MAX_REPORT
                or hashlib.sha256(definition_document).hexdigest() != coverage_proof["definition_sha256"]):
            raise ValueError("PERIOD_COVERAGE_PROOF_INVALID")
        coverage_proof = {**coverage_proof, "complete_kinds": sorted(set(kinds))}
    boundary_proof = None
    if reviewed_boundary_document is not None:
        if (not isinstance(reviewed_boundary_document, bytes)
                or not 0 < len(reviewed_boundary_document) <= MAX_REPORT
                or hashlib.sha256(reviewed_boundary_document).hexdigest() == source_sha256):
            raise ValueError("PERIOD_BOUNDARY_PROOF_INVALID")
        binding = valuation_owner_binding(portfolio_id, broker, account_id)
        boundary_proof = boundary_valuation_proof(json.loads(reviewed_boundary_document), source_sha256, binding)
        if not start.isoformat() <= boundary_proof["business_date"] <= end.isoformat():
            raise ValueError("PERIOD_EVIDENCE_RANGE_INVALID")
    records = [_event(e, broker=broker) for e in events]
    if coverage_proof and (instrument := coverage_proof.get("instrument_ref")) and any(
        event.get("instrument_ref") != instrument for event in records
    ):
        raise ValueError("PERIOD_COVERAGE_PROOF_CONTRADICTS_EVENTS")
    if coverage_proof and set(coverage_proof.get("not_applicable_kinds", [])) & {e["kind"] for e in records}:
        raise ValueError("PERIOD_COVERAGE_PROOF_CONTRADICTS_EVENTS")
    if len({(e["kind"], e["economic_id"]) for e in records}) != len(records):
        raise ValueError("PERIOD_EVENT_DUPLICATE")
    if any(not start.isoformat() <= event["business_date"] < end.isoformat() for event in records):
        raise ValueError("PERIOD_EVIDENCE_RANGE_INVALID")
    source = PERIOD_NAMESPACE + channel
    signed = [source_sha256, start.isoformat(), end.isoformat(), coverage_proof,
              sorted(records, key=lambda e: (e["kind"], e["economic_id"]))]
    if boundary_proof is not None:
        signed.append(boundary_proof)
    digest = fingerprint(signed)
    if commit:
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
            if commit:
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
                                 "boundary_valuation": boundary_proof,
                                 "boundary_review_sha256": hashlib.sha256(reviewed_boundary_document).hexdigest()
                                 if reviewed_boundary_document else None,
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
        if commit:
            session.commit()
        return receipt_id
    except Exception:
        if commit:
            session.rollback()
        raise
