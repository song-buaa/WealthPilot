"""Read-only, as-of bank references for report valuation, never period cash flows."""
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json

from sqlalchemy import text

from backend.services.manual_wealth import BJT, _available, _version
from backend.services.wealth_service import registered_bank_identity
from .native_bank_binding import PREFIX, EVENT_PREFIX
from .native_bank_notices import Notice, project_amount
from .hsbc_statement_update import PREFIX as HSBC_PREFIX, snapshot_basis


def _clock(value):
    if not value:
        return None
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    return stamp if stamp.utcoffset() is not None else None


def _before(value, cutoff):
    stamp = _clock(value)
    return stamp is not None and stamp < cutoff


def _eligible(item, currency):
    return (item.kind == "ASSET" and item.item_type == "bank_cash" and item.currency == currency
            and item.included_in_net_worth and not item.already_investment_accounted)


def cmb_historical_reference(session, item, cutoff):
    """Replay only evidence available before a BJT boundary on the bound CMB anchor."""
    if not _clock(cutoff) or item.id != 6 or not _eligible(item, "CNY") or not _available(session):
        return None
    bases = session.execute(text(
        "SELECT receipt_json, committed_at FROM manual_wealth_receipts WHERE portfolio_id=:pid "
        "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.item_id')=:item ORDER BY rowid DESC"),
        dict(pid=item.portfolio_id, prefix=PREFIX+"%", item=item.id))
    for raw, committed in bases:
        base = json.loads(raw)
        if _before(committed, cutoff) and _before(base.get("boundary"), cutoff):
            break
    else:
        return None
    if (base.get("scope") != "CMB_COMBINED" or base.get("status") != "BASELINE_CONFIRMED"
            or base.get("identity") != registered_bank_identity(item)
            or base.get("previous_version") != _version(item)):
        return None
    events, withheld, consumed = [], [], set()
    for raw, recorded in session.execute(text(
            "SELECT receipt_json, committed_at FROM manual_wealth_receipts WHERE portfolio_id=:pid "
            "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.baseline_ref')=:key"),
            dict(pid=item.portfolio_id, prefix=EVENT_PREFIX+"%", key=base["key"])):
        row = json.loads(raw)
        if not _before(recorded, cutoff) or not _before(row.get("business_at"), cutoff):
            continue
        if (row.get("status") != "OBSERVED" or row.get("account_ref") != f"wealth:{item.id}"
                or row.get("item_id") != item.id or not _before(row.get("observed_at"), cutoff)):
            withheld.append(row["source_ref"])
            continue
        consumed.add(sha256(raw.encode()).hexdigest())
        events.append(Notice(row["kind"], Decimal(row["amount"]), _clock(row["business_at"]),
                             row["source_ref"], row["account_ref"],
                             Decimal(row["balance_after"]) if row["balance_after"] is not None else None,
                             row["time_precision"], _clock(row["observed_at"]), row.get("obligation_ref")))
    initial = Decimal(base["amount"])
    result = project_amount(initial, _clock(base["boundary"]), events, liability=False)
    return dict(result, calculation_quality=result["quality"], quality="REFERENCE_PARTIAL",
                scope="CMB_COMBINED", currency="CNY", baseline_amount=initial,
                confirmed_at=base["boundary"], committed_at=committed, audit_ref=base["key"],
                observation_count=len(events), withheld=sorted(withheld),
                observed_receipt_hashes=sorted(consumed),
                cutoff=cutoff.isoformat(), issues=["BANK_NOTICE_COVERAGE_UNVERIFIED"])


def hsbc_historical_provenance(session, item, snapshot, cutoff):
    """Verify the original recorded snapshot and receipt, even after maturity."""
    if (not _clock(cutoff) or item.id != 7 or not _eligible(item, "HKD")
            or snapshot.item_id != item.id or not _available(session)):
        return None
    day = cutoff.astimezone(BJT).date()
    created = snapshot.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=BJT)
    if snapshot.value_as_of >= day or created >= cutoff:
        return None
    receipt = session.execute(text(
        "SELECT receipt_json, committed_at FROM manual_wealth_receipts WHERE portfolio_id=:pid "
        "AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.snapshot_id')=:snapshot"),
        dict(pid=item.portfolio_id, prefix=HSBC_PREFIX+"%", snapshot=snapshot.id)).one_or_none()
    if receipt is None or not _before(receipt[1], cutoff):
        return None
    proof = json.loads(receipt[0])
    if proof.get("owner_identity") != registered_bank_identity(item):
        return None
    bank = snapshot_basis(session, item, snapshot.id)
    if not bank or date.fromisoformat(bank.get("balance_date", bank["statement_date"])) >= day:
        return None
    if bank.get("last_observed_at") and not _before(bank["last_observed_at"], cutoff):
        return None
    if bank.get("confirmed_at") and not _before(bank["confirmed_at"], cutoff):
        return None
    return dict(bank, quality="REFERENCE_PARTIAL", recorded_quality=bank["quality"],
                audit_ref=proof["key"], receipt_sha256=sha256(receipt[0].encode()).hexdigest(), committed_at=receipt[1], cutoff=cutoff.isoformat(),
                snapshot_id=snapshot.id, issues=sorted(set(bank["issues"]) | {"BANK_NOTICE_COVERAGE_UNVERIFIED"}))


def hsbc_historical_reference(session, item, snapshot, cutoff):
    """Return components eligible for historical currency valuation."""
    bank = hsbc_historical_provenance(session, item, snapshot, cutoff)
    if bank is None:
        return None
    day = cutoff.astimezone(BJT).date()
    components = bank.get("components", [])
    if not components or any(c.get("maturity_date") and date.fromisoformat(c["maturity_date"]) <= day
                             for c in components):
        return None
    for component in components:
        amount = Decimal(component["amount"])
        if not amount.is_finite() or amount < 0 or not component.get("currency"):
            return None
    return bank
