"""Portfolio History's internal, read-only production input for period analysis."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import re

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from backend.services.action.ownership import stored_account_ref
from app import asset_views
from app.models import Position
from services.broker_sync.models import PositionSnapshotRun
from . import daily_state as daily
from .period_close import project_closes
from .imports import owner_scope
from .models import HistoryEvent, HistoryImport, PERIOD_NAMESPACE
from .period_events import KINDS, PRINCIPAL_KINDS, TRANSFERS, boundary_valuation_proof, economic_revision, valuation_owner_binding
from .sources import MAX_EVENTS, dumps, event_bounds, number, window_membership
from .tiger_hsbc import CHANNEL, ISSUE, PREFIX
from . import ibkr_hsbc

SCHEMA = "wealthpilot.period-inputs.v1"
SECURITY_KINDS = {"EXECUTION", "DIVIDEND", "INCOME_TAX", "INTEREST", "FEE"}


def _connection(session: Session, portfolio_id):
    if type(portfolio_id) is not int or portfolio_id < 1 or session.new or session.dirty or session.deleted:
        raise ValueError("PERIOD_INPUTS_READ_SCOPE_INVALID")
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        raise ValueError("PERIOD_INPUTS_REQUIRES_READ_TRANSACTION")
    return connection


def _boundary_rows(connection, portfolio_id, start, end):
    rows = connection.execute(text(f"""SELECT business_date, revision, status, evidence_sha256,
        payload_json, revision_reason FROM {daily.TABLE} AS state
        WHERE portfolio_id=:pid AND business_date IN (:start,:end) AND revision=(
            SELECT MAX(revision) FROM {daily.TABLE} AS other
            WHERE other.portfolio_id=state.portfolio_id AND other.business_date=state.business_date)"""),
        {"pid": portfolio_id, "start": start.isoformat(), "end": end.isoformat()})
    result = {}
    for day, revision, status, digest, encoded, reason in rows:
        payload = json.loads(encoded)
        if (daily._digest(payload) != digest or payload.get("status") != status or
                payload.get("business_date") != day or
                daily._instant(payload.get("boundary_at_utc")) != daily.boundary(date.fromisoformat(day))):
            raise ValueError("DAILY_STATE_RECORD_INVALID")
        daily.verify_annual_binding(connection, portfolio_id, revision, payload)
        result[day] = dict(revision=revision, status=status, evidence_sha256=digest,
                           payload=payload, revision_reason=reason)
    return result.get(start.isoformat()), result.get(end.isoformat())


def latest_business_date(session, portfolio_id, start, through):
    connection = _connection(session, portfolio_id)
    if type(start) is not date or type(through) is not date or through < start:
        raise ValueError("PERIOD_INPUTS_RANGE_INVALID")
    # Reflecting table metadata issues a PRAGMA blocked by the product reader's authorizer.
    exists = connection.execute(text(
        "SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = :name"
    ), {"name": daily.TABLE}).scalar()
    if exists is None:
        return None
    day = connection.execute(text(f"""SELECT MAX(business_date) FROM {daily.TABLE}
        WHERE portfolio_id=:pid AND business_date>=:start AND business_date<=:through"""),
        {"pid": portfolio_id, "start": start.isoformat(), "through": through.isoformat()}).scalar()
    return date.fromisoformat(day) if day else None


def _bounded(query):
    rows = query.limit(MAX_EVENTS + 1).all()
    if len(rows) > MAX_EVENTS:
        raise ValueError("PERIOD_INPUTS_LIMIT")
    return rows


def _clock(raw):
    bounds = event_bounds(raw)
    if bounds is None:
        return None, None
    lower, upper = bounds
    on = lower.astimezone(daily.BJT).date()
    if lower == upper:
        return on.isoformat(), lower.isoformat()
    if (upper.astimezone(daily.BJT) - timedelta(microseconds=1)).date() == on:
        return on.isoformat(), None
    return None, None


def _money(amount, currency, fx):
    if amount is None:
        return None
    if currency == "CNY":
        return amount
    if fx and fx.get("pair") == f"{currency}/CNY" and fx.get("source") and fx.get("rate_date"):
        return number(Decimal(amount) * Decimal(number(fx["rate"], positive=True)))
    return None


def _opaque(*parts):
    return hashlib.sha256(dumps(parts).encode()).hexdigest()


def _canonical_symbol(symbol):
    # B2 assigns these suffixes using explicit listing evidence or a verified
    # instrument mapping. Provider-only listings never become bare-ticker joins.
    return symbol if re.fullmatch(r"[A-Z0-9._-]+:(US|HK|LSE|SH|SZ|CRYPTO)", symbol or "") else None


def _project(row, raw, account, source, *, uncertain):
    business_date, event_at = _clock(raw)
    execution = row.kind == "EXECUTION"
    if execution:
        gross = Decimal(raw["price"]) * Decimal(raw["quantity"]) * Decimal(raw["multiplier"])
        amount = number(-gross if raw["side"] == "BUY" else gross)
    else:
        amount = number(raw["amount"])
    fx = raw.get("fx")
    issues = []
    if uncertain or business_date is None:
        issues.append("EVENT_BUSINESS_DAY_UNPROVEN")
    cny = _money(amount, row.currency, fx) if not issues else None
    if cny is None:
        issues.append("EVENT_CNY_AMOUNT_UNAVAILABLE")
    instrument_ref = _canonical_symbol(row.symbol) if raw.get("symbol") == row.symbol else None
    if instrument_ref is None:
        issues.append("EVENT_CANONICAL_INSTRUMENT_UNPROVEN")
    return {
        "event_ref": _opaque(source, account, row.kind, row.external_id),
        "source_type": source, "source_event_id": _opaque(source, account, row.external_id),
        "source_ref": row.import_id, "revision": _opaque(raw),
        "evidence_ref": row.import_id, "evidence_refs": raw.get("evidence_import_ids", [row.import_id]),
        "account_ref": account, "kind": "TAX" if row.kind == "INCOME_TAX" else row.kind,
        "business_date": business_date, "event_at": event_at,
        "date_precision": "INSTANT" if event_at else "DATE",
        "direction": raw.get("side") if execution else "IN" if Decimal(amount) >= 0 else "OUT",
        "instrument_ref": instrument_ref, "native_instrument_ref": row.instrument_key,
        "symbol": row.symbol, "quantity": raw.get("quantity"), "price": raw.get("price"),
        "multiplier": raw.get("multiplier"), "commission": raw.get("commission"),
        "commission_currency": raw.get("commission_currency"), "taxes": raw.get("taxes"),
        "currency": row.currency, "native_amount": amount, "cny_amount": cny, "fx_ref": fx,
        "category": None, "transfer_ref": None, "transfer_scope": None,
        "quality": "UNKNOWN" if business_date is None or uncertain else "FACT",
        "issues": issues,
    }


def _spot_opening_run(session, portfolio_id, record, account):
    # #100 is the byte-pinned, PO-approved partial opening observation.
    # Bound Spot assets can be valued independently of other Binance wallets
    # and of the unproven six-source historical roster.
    ref = account.get("source_ref") or ""
    if (record["payload"]["reference"].get("u1_payload_sha256") != daily.OPENING_HASH
            or not re.fullmatch(r"position-sync-run:[0-9]{1,18}", ref)
            or account.get("source_coverage") != "COMPLETE"
            or account.get("source") != "binance_spot_account"):
        return None
    run = session.query(PositionSnapshotRun).filter_by(
        id=int(ref.split(":")[-1]), portfolio_id=portfolio_id, broker="binance", status="success").one_or_none()
    if run is None:
        return None
    meta = json.loads(run.context_json or "{}")
    components = account["components"]
    if (meta.get("source") != account["source"] or meta.get("complete") is not True
            or meta.get("source_completeness") != "SPOT_RESPONSE_ONLY" or meta.get("coverage") != ["SPOT_ONLY"]
            or not {"MARGIN", "FUTURES"} <= set(meta.get("outside_scope", []))
            or meta.get("unvalued_assets") != [] or not meta.get("balance_inventory")
            or (meta.get("published_positions") or {}).get("count") != len(components)
            or any(c.get("kind") not in {"CASH", "SECURITY"} or c.get("source_ref") != ref
                   or c.get("quantity") is None or Decimal(number(c["quantity"])) < 0 for c in components)):
        return None
    inventory = {}
    for v in meta["balance_inventory"]:
        qty, free, locked = (Decimal(number(v[k])) for k in ("quantity", "free", "locked"))
        if v["asset"] in inventory or min(qty, free, locked) < 0 or qty != free + locked:
            return None
        inventory[v["asset"]] = qty

    encoded = session.execute(text(
        "SELECT payload_json FROM wealth_snapshots WHERE id=100 AND portfolio_id=:pid "
        "AND analysis_request_id IS NOT NULL"), {"pid": portfolio_id}).scalar()
    if not encoded or hashlib.sha256(encoded.encode()).hexdigest() != daily.OPENING_HASH:
        return None
    opening = asset_views.decode(encoded)
    if opening.get("snapshot_id") != daily.OPENING_REF or opening.get("portfolio_id") != portfolio_id:
        return None
    raw_rows = opening["data_quality"].get("investable_security_inputs") or opening["data_quality"].get("security_inputs") or []
    positions = {}
    for raw in raw_rows:
        if raw.get("broker") != "binance" or raw.get("account_ref") != account["account_ref"]:
            continue
        key = f'position:{raw["id"]}'
        if key in positions:
            return None
        positions[key] = raw

    mapped = {}
    for component in components:
        raw = positions.get(component["component_ref"])
        if not raw:
            return None
        ticker = raw.get("ticker")
        symbol = raw.get("security_symbol") or raw.get("symbol")
        currency = raw.get("original_currency") or raw.get("currency")
        security_type = raw.get("broker_security_type")
        if security_type in {"CRYPTO_SPOT", "STABLECOIN"} and ticker and symbol == f"{ticker}:CRYPTO":
            asset = ticker
        elif security_type == "CASH" and currency and ticker == f"CASH-{currency}":
            asset = currency
        else:
            return None
        if (asset not in inventory or asset in mapped or currency != component["currency"]
                or inventory[asset] != Decimal(component["quantity"])):
            return None
        mapped[asset] = inventory[asset]
    return ref if all(asset in mapped for asset, qty in inventory.items() if qty) else None


def _qualify_boundary(record, identities, *, session=None, portfolio_id=None, reviewed=None):
    payload = record["payload"]
    # The reader verifies that a wealth-only revision preserved the investment facts.
    prices = {(x["quote"]["account_ref"], x["component_ref"]): x
              for x in record.get("close_projections", ())}
    anchor = payload["reference"].get("investment_anchor_sha256")
    proof_revision = int(payload["reference"].get("investment_anchor_revision", "1")) if anchor else record["revision"]
    proof_digest = anchor or record["evidence_sha256"]
    sources = []
    for group in payload["sources"]:
        accounts = []
        for account in group["accounts"]:
            refs, seen, values, qualities = set(), set(), [], set()
            issues = set()
            for item in account["components"]:
                ref = item["component_ref"]
                if ref in seen:
                    issues.add("BOUNDARY_COMPONENT_DUPLICATE")
                seen.add(ref)
                if item.get("source_ref"):
                    refs.add(item["source_ref"])
            for item in account["components"]:
                included_in = item.get("included_in_component_ref")
                if included_in:
                    if included_in == item["component_ref"] or included_in not in seen:
                        issues.add("BOUNDARY_COMPONENT_REFERENCE_UNPROVEN")
                    elif not any(other["component_ref"] == included_in and not other.get("included_in_component_ref")
                                 and other.get("cny_value") is not None for other in account["components"]):
                        issues.add("BOUNDARY_COMPONENT_REFERENCE_UNPROVEN")
                    continue
                price = prices.get((account["account_ref"], item["component_ref"]))
                if price:
                    refs.add(price["quote"]["source_sha256"])
                value = price or item
                amount, quality = value.get("cny_value"), value.get("quality")
                if amount is None or quality not in {"FACT", "ESTIMATE"}:
                    issues.add("BOUNDARY_VALUE_UNVERIFIED")
                    continue
                values.append(Decimal(number(amount)))
                qualities.add(quality)
            spot_run = (_spot_opening_run(session, portfolio_id, record, account)
                        if session is not None and group["source"] == "BINANCE_SPOT" else None)
            if spot_run:
                refs.update((spot_run, daily.OPENING_REF))
                qualities.add("ESTIMATE")
            if not spot_run and account["coverage"] != "COMPLETE":
                issues.add("BOUNDARY_INVENTORY_COVERAGE_UNPROVEN")
            if not spot_run and account.get("financing_coverage") not in {"COMPLETE", "NOT_APPLICABLE"}:
                issues.add("BOUNDARY_FINANCING_COVERAGE_UNPROVEN")
            if not spot_run and account.get("settlement_coverage") not in {"COMPLETE", "NOT_APPLICABLE"}:
                issues.add("BOUNDARY_SETTLEMENT_COVERAGE_UNPROVEN")
            if not values and account.get("source_inventory_empty_confirmed") is not True:
                issues.add("BOUNDARY_EMPTY_INVENTORY_UNPROVEN")
            if account.get("source_ref"):
                refs.add(account["source_ref"])
            if not refs:
                issues.add("BOUNDARY_SOURCE_UNPROVEN")
            key = (group["source"], account["account_ref"], payload["business_date"],
                   proof_revision, proof_digest)
            supplied = (reviewed or {}).get(key, [])
            if supplied:
                refs.update(ref for _, ref in supplied)
                refs.update(proof["source_ref"] for proof, _ in supplied)
                signatures = {(proof["net_value_cny"], proof["quality"]) for proof, _ in supplied}
                if len(signatures) == 1:
                    amount, quality = signatures.pop()
                    accounts.append({"account_ref": account["account_ref"], "net_value_cny": amount,
                                     "quality": quality, "evidence_refs": sorted(refs),
                                     "reasons": ["INDEPENDENT_BOUNDARY_VALUATION_REVIEWED"]})
                    continue
                issues.add("BOUNDARY_VALUATION_EVIDENCE_CONFLICT")
            accounts.append({"account_ref": account["account_ref"],
                             "net_value_cny": None if issues else number(sum(values, Decimal(0))),
                             "quality": "UNKNOWN" if issues else "ESTIMATE" if "ESTIMATE" in qualities else "FACT",
                             "evidence_refs": sorted(refs),
                             "reasons": sorted(issues | ({"PO_APPROVED_SPOT_OPENING_ESTIMATE"} if spot_run and not issues else set()))})
        group_refs = {a["account_ref"] for a in accounts}
        identity = identities[group["source"]]
        identity_qualified = identity["coverage"] == "COMPLETE" and group_refs == identity["refs"]
        sources.append({"source": group["source"],
                        "identity_coverage": "COMPLETE" if identity_qualified else "PARTIAL" if accounts else "UNKNOWN",
                        "accounts": accounts})
    return {"business_date": payload["business_date"], "revision": record["revision"],
            "evidence_sha256": record["evidence_sha256"], "sources": sources}


def _endpoint_accounts(*boundaries):
    scope = {source: set() for source in daily.SOURCES}
    for record in filter(None, boundaries):
        for group in record["payload"]["sources"]:
            scope[group["source"]].update(account["account_ref"] for account in group["accounts"])
    return scope


def _account_aliases(session, portfolio_id, *boundaries):
    pinned = {}
    for record in filter(None, boundaries):
        for group in record["payload"]["sources"]:
            for account in group["accounts"]:
                run_ref = account.get("source_ref") or ""
                prefix, _, value = run_ref.rpartition(":")
                if prefix == "position-sync-run" and value.isascii() and value.isdecimal() and len(value) <= 18:
                    pinned.setdefault(int(value), set()).add((group["source"], account["account_ref"]))
    aliases = {}
    if pinned:
        runs = _bounded(session.query(PositionSnapshotRun).filter(
            PositionSnapshotRun.portfolio_id == portfolio_id, PositionSnapshotRun.id.in_(pinned),
            PositionSnapshotRun.status == "success"))
        for run in runs:
            source = daily.BROKERS.get(run.broker)
            for group, ref in pinned[run.id]:
                if group == source:
                    aliases.setdefault((source, run.account_id), set()).add(ref)
    frozen = set(aliases)
    rows = _bounded(session.query(Position.broker, Position.broker_account_id, Position.platform)
                    .filter(Position.portfolio_id == portfolio_id, Position.broker.in_(daily.BROKERS))
                    .distinct())
    for row in rows:
        if row.broker_account_id:
            key = (daily.BROKERS[row.broker], row.broker_account_id)
            if key not in frozen:
                aliases.setdefault(key, set()).add(stored_account_ref(portfolio_id, row))
    return aliases


def _period_projection(row, raw, account, source):
    return {**raw, "event_ref": _opaque(source, account, raw["kind"], raw["economic_id"]),
            "source_event_id": _opaque(source, account, raw["source_event_id"]),
            "source_type": source, "source_ref": row.import_id, "evidence_ref": row.import_id,
            "revision": economic_revision(raw), "account_ref": account,
            "date_precision": "INSTANT" if raw.get("event_at") else "DATE",
            "cny_amount": _money(raw.get("native_amount"), raw["currency"], raw.get("fx_ref")),
            "quality": "FACT", "issues": []}


def _fx_projection(raw, receipt, account):
    day, when = _clock(raw)
    base, quote = raw["pair"].split(".")
    base_amount = Decimal(raw["quantity"]) * (1 if raw["side"] == "BUY" else -1)
    quote_amount = -base_amount * Decimal(raw["price"])
    return {
        "event_ref": _opaque("IBKR", account, "FX_CONVERSION", raw["external_id"]),
        "source_event_id": _opaque("IBKR", account, raw["external_id"]), "source_type": "IBKR",
        "source_ref": receipt.id, "evidence_ref": receipt.id, "revision": _opaque(raw),
        "account_ref": account, "kind": "FX_CONVERSION", "business_date": day,
        "event_at": when, "date_precision": "INSTANT", "direction": raw["side"],
        "currency": quote, "native_amount": number(quote_amount), "cny_amount": None,
        "legs": [{"currency": base, "amount": number(base_amount)},
                 {"currency": quote, "amount": number(quote_amount)}],
        "quantity": raw["quantity"], "price": raw["price"],
        "commission": raw.get("commission"), "commission_currency": raw.get("commission_currency"),
        "quality": "FACT", "issues": [],
    }


def _link_embedded_events(facts):
    legs = {(event["account_ref"], event["economic_id"]): event for event in facts if
            event["kind"] in TRANSFERS and event.get("economic_id")}
    for event in facts:
        if not event.get("included_in_economic_id"):
            continue
        parent = legs.get((event["account_ref"], event["included_in_economic_id"]))
        if (event["kind"] != "SCOPE_CHANGE" or not parent or parent.get("included_in_economic_id")
                or parent.get("transfer_scope") == "UNKNOWN" or parent["direction"] != event["direction"]):
            event.update(quality="UNKNOWN", cny_amount=None)
            event["issues"].append("EMBEDDED_EVENT_LINK_UNPROVEN")
        else:
            event["included_in_event_ref"] = parent["event_ref"]


def _transfer_amounts_agree(legs):
    same_currency = legs[0]["currency"] == legs[1]["currency"]
    field = "native_amount" if same_currency else "cny_amount"
    if not same_currency:
        for leg in legs:
            if leg["currency"] == "CNY":
                if leg.get("native_amount") != leg.get("cny_amount"):
                    return False
                continue
            fx = leg.get("fx_ref")
            if (not isinstance(fx, dict) or fx.get("pair") != leg["currency"] + "/CNY"
                    or fx.get("rate_date") != leg["business_date"] or not fx.get("source")
                    or leg.get("native_amount") is None
                    or _money(leg["native_amount"], leg["currency"], fx) != leg.get("cny_amount")):
                return False
    if any(leg.get(field) is None for leg in legs):
        return False
    amounts = {leg["direction"]: Decimal(leg[field]) for leg in legs}
    return amounts["OUT"] < 0 < amounts["IN"] and amounts["OUT"] + amounts["IN"] == 0


def _associate_hsbc_transfers(facts):
    """Only source-attested shared bank references can link these existing cash facts."""
    groups = {}
    for item in facts:
        ref = item.get("transfer_ref")
        if ref and re.fullmatch(r"hsbc:[0-9a-f]{64}", ref):
            groups.setdefault(ref, []).append(item)
    for legs in groups.values():
        if len(legs) != 2:
            continue
        bank = next((e for e in legs if e["source_type"] == "HSBC_ONE"), None)
        if bank is None or bank["kind"] != "CASH_TRANSFER" or bank.get("transfer_scope") != "UNKNOWN":
            continue
        other = next(e for e in legs if e is not bank)
        route = (bank["direction"], other["source_type"], other["direction"])
        if (route not in {("IN", "TIGER", "OUT"), ("OUT", "IBKR", "IN")}
                or other["kind"] != "EXTERNAL_CASH"
                or bank["account_ref"] == other["account_ref"]
                or any(e["quality"] != "FACT" or not e["business_date"] for e in legs)
                or bank["currency"] != other["currency"]
                or not _transfer_amounts_agree(legs)):
            continue
        outgoing, incoming = (bank, other) if bank["direction"] == "OUT" else (other, bank)
        if incoming["business_date"] < outgoing["business_date"]:
            continue
        for item in legs:
            item.update(kind="CASH_TRANSFER", transfer_scope="INTERNAL")


def _associate_conditional_tiger_hsbc(facts):
    banks, brokers = {}, {}
    for event in facts:
        reference = event.get("transfer_ref") or ""
        if (event["source_type"] == "HSBC_ONE" and event["kind"] == "CASH_TRANSFER"
                and event["direction"] == "IN" and event.get("transfer_scope") == "UNKNOWN"
                and re.fullmatch(r"hsbc:[0-9a-f]{64}", reference)):
            banks.setdefault(reference.split(":", 1)[1], []).append(event)
        if ISSUE in event["issues"]:
            brokers.setdefault(reference.removeprefix(PREFIX), []).append(event)
    for key, legs in brokers.items():
        if len(legs) != 1 or len(banks.get(key, ())) != 1:
            continue
        broker, bank = legs[0], banks[key][0]
        if (bank["business_date"] != broker["business_date"] or bank["account_ref"] == broker["account_ref"]
                or bank["quality"] != broker["quality"] or bank["quality"] != "FACT"
                or bank["currency"] != "HKD" or broker["currency"] != "HKD"
                or not _transfer_amounts_agree((broker, bank))):
            continue
        # A later same-day bank candidate invalidates an earlier unique match.
        if sum(other["business_date"] == bank["business_date"] and other["currency"] == "HKD"
               and other["native_amount"] == bank["native_amount"]
               for alternatives in banks.values() for other in alternatives) != 1:
            continue
        bank["transfer_ref"] = broker["transfer_ref"]
        bank["issues"].append(ISSUE)
        bank["transfer_scope"] = broker["transfer_scope"] = "INTERNAL"


def _associate_conditional_hsbc_ibkr(candidates, facts):
    markers = [e for e in candidates if ibkr_hsbc.ISSUE in e["issues"]]
    banks = [e for e in candidates if e["source_type"] == "HSBC_ONE" and e["kind"] == "CASH_TRANSFER"
             and e["direction"] == "OUT" and e["quality"] == "FACT"
             and (e.get("transfer_ref") or "").startswith("hsbc:")]
    originals = {}
    for event in facts:
        if event["source_type"] == "IBKR" and event["kind"] in {"EXTERNAL_CASH", "CASH_TRANSFER"}:
            if ibkr_hsbc.ISSUE not in event["issues"]:
                originals.setdefault((event["account_ref"], event.get("economic_id")), []).append(event)
    suppressed = set()
    for marker in markers:
        key = (marker["account_ref"], marker.get("economic_id"))
        normal = originals.get(key, ())
        fields = ("business_date", "event_at", "direction", "currency", "native_amount")
        if any(any(e.get(field) != marker.get(field) for field in fields) for e in normal):
            continue
        bank, *ambiguous = [e for e in banks if e["transfer_ref"].split(":", 1)[1]
                            == marker["transfer_ref"].removeprefix(ibkr_hsbc.PREFIX)] or [None]
        if bank is None or ambiguous or bank["transfer_scope"] != "UNKNOWN":
            continue
        if (any(e is not marker and (e["transfer_ref"] == marker["transfer_ref"]
                                     or (e["account_ref"], e.get("economic_id")) == key) for e in markers)
                or sum(e["account_ref"] == bank["account_ref"] and e["business_date"] == bank["business_date"]
                       and e["currency"] == bank["currency"] and e["native_amount"] == bank["native_amount"]
                       for e in banks) != 1
                or any(e["kind"] != "EXTERNAL_CASH" or e.get("transfer_ref") for e in normal)
                or marker["business_date"] != bank["business_date"] or not _transfer_amounts_agree((bank, marker))):
            continue
        bank["transfer_ref"] = marker["transfer_ref"]
        bank["issues"].append(ibkr_hsbc.ISSUE)
        bank["transfer_scope"] = marker["transfer_scope"] = "INTERNAL"
        suppressed.update(e["event_ref"] for e in normal)
    return suppressed


def _matched_transfers(facts, start, end):
    groups = {}
    for entry in facts:
        if entry["kind"] in TRANSFERS and entry.get("transfer_scope") == "INTERNAL":
            groups.setdefault((entry["kind"], entry["transfer_ref"]), []).append(entry)
    for legs in groups.values():
        if (len(legs) == 2 and len({r["account_ref"] for r in legs}) == 2
                and {r["direction"] for r in legs} == {"IN", "OUT"}
                and all(r["quality"] == "FACT" for r in legs)
                and _transfer_amounts_agree(legs)
                and (legs[0]["kind"] == "CASH_TRANSFER"
                     or (legs[0]["instrument_ref"], legs[0]["quantity"]) ==
                        (legs[1]["instrument_ref"], legs[1]["quantity"]))):
            for leg, other in (legs, legs[::-1]):
                leg["matched_transfer_leg_ref"] = other["event_ref"]
                leg["counterparty_account_ref"] = other["account_ref"]
                if not start <= other["business_date"] < end:
                    leg["issues"].append("TRANSFER_COUNTERLEG_OUTSIDE_PERIOD")
            continue
        for leg in legs:
            leg.update(transfer_scope="UNKNOWN", quality="UNKNOWN", cny_amount=None)
            leg["issues"].append("TRANSFER_MATCH_UNPROVEN")


def _coverage(ref, receipts, events, start_utc, end_utc):
    def complete(kind):
        cursor = start_utc
        for report in sorted(receipts, key=lambda row: row["start_at"]):
            if (kind in report["complete_kinds"] or kind in report.get("not_applicable_kinds", [])) and report["start_at"] <= cursor:
                cursor = max(cursor, report["end_at"])
        return cursor >= end_utc

    known = [event for event in events if event["account_ref"] == ref]
    results = {}
    for field, kinds in (("principal_coverage", PRINCIPAL_KINDS), ("attribution_coverage", KINDS - PRINCIPAL_KINDS)):
        relevant = [event for event in known if event["kind"] in kinds]
        conflicts = any(
            event["kind"] in receipt.get("not_applicable_kinds", [])
            and (not event["business_date"] or receipt["start_at"] <=
                 daily.boundary(date.fromisoformat(event["business_date"])).isoformat() < receipt["end_at"])
            for event in relevant for receipt in receipts
        )
        if not conflicts and all(complete(kind) for kind in kinds) and all(
                event["quality"] == "FACT" and not any(issue.startswith("EVENT_CANONICAL_INSTRUMENT_")
                                                        for issue in event["issues"]) for event in relevant):
            results[field] = "COMPLETE"
        else:
            results[field] = "PARTIAL" if relevant or any(kinds & set(row["complete_kinds"]) for row in receipts) else "UNKNOWN"
    return results


def read_period_inputs(session, portfolio_id, start, end, *, security_closes=()):
    """Read exact BJT [start,end) in the caller's already pinned read transaction."""
    if type(start) is not date or type(end) is not date or not 0 < (end - start).days <= 3660:
        raise ValueError("PERIOD_INPUTS_RANGE_INVALID")
    connection = _connection(session, portfolio_id)
    tables = set(inspect(connection).get_table_names())
    start_utc, end_utc = daily.boundary(start).isoformat(), daily.boundary(end).isoformat()
    opening, closing = _boundary_rows(connection, portfolio_id, start, end) if daily.TABLE in tables else (None, None)
    quotes = tuple(security_closes)
    opening = project_closes(opening, portfolio_id, quotes)
    closing = project_closes(closing, portfolio_id, quotes)
    scopes = _endpoint_accounts(opening, closing)
    facts, transfer_candidates = [], []
    reasons = {source: {"FLOW_COVERAGE_UNPROVEN"} for source in daily.SOURCES}
    activity = {source: set() for source in daily.SOURCES}
    intervals = {source: [] for source in daily.SOURCES}
    reviewed = {}
    earn_gaps = {}
    earn_rewards = []
    if {"portfolio_history_events", "portfolio_history_imports", "positions"} <= tables:
        aliases = _account_aliases(session, portfolio_id, opening, closing)
        from types import SimpleNamespace
        from backend.services.broker_sync.binance.earn import period_scope_issue, period_rewards
        for (source, native), refs in aliases.items():
            if source != 'BINANCE_SPOT' or len(refs) != 1 or 'position_snapshot_runs' not in tables:
                continue
            ref, = refs
            if ref not in scopes[source]:
                continue
            owner = (native, SimpleNamespace(account_ref=ref))
            issue = period_scope_issue(session, portfolio_id, owner,
                                       opening, closing, daily.boundary(start), daily.boundary(end))
            if issue:
                earn_gaps[ref] = issue
                reasons[source].add(issue)
            for reward in period_rewards(session, portfolio_id, owner, closing, daily.boundary(start), daily.boundary(end)):
                earn_rewards.append((ref, reward))
        owners = {}

        def account_scope(broker, native):
            source = daily.BROKERS.get(broker, broker)
            if source not in scopes:
                return None, None
            if broker in daily.BANK_ITEMS:
                if native in scopes[source]:
                    return source, native
                return source, None
            key = (broker, native)
            if key not in owners:
                try:
                    owner_scope(session, portfolio_id, *key)
                except ValueError:
                    owners[key] = False
                else:
                    owners[key] = True
            refs = aliases.get((source, native), set())
            if not owners[key] or len(refs) != 1:
                reasons[source].add("EVENT_OWNER_ALIAS_UNPROVEN")
                return source, None
            account, = refs
            if account not in scopes[source]:
                reasons[source].add("EVENT_HISTORICAL_SCOPE_UNPROVEN")
                return source, None
            return source, account

        rows = _bounded(session.query(HistoryEvent, HistoryImport)
                        .join(HistoryImport, HistoryEvent.import_id == HistoryImport.id)
                        .filter(HistoryEvent.portfolio_id == portfolio_id,
                                HistoryImport.portfolio_id == portfolio_id)
                        .order_by(HistoryEvent.id.desc()))
        selected, legacy, additional = set(), set(), []
        for row, receipt in rows:
            if (row.broker, row.account_id) != (receipt.broker, receipt.account_id):
                continue
            source, account = account_scope(row.broker, row.account_id)
            if not account:
                continue
            raw = json.loads(row.payload_json)
            if row.kind.startswith(PERIOD_NAMESPACE) and receipt.source.startswith(PERIOD_NAMESPACE):
                key = (source, account, raw["kind"], raw["economic_id"])
                if key not in selected:
                    selected.add(key)
                    event = _period_projection(row, raw, account, source)
                    if (receipt.source == PERIOD_NAMESPACE + CHANNEL and source == "TIGER"
                            and event["kind"] == "CASH_TRANSFER" and event["direction"] == "OUT"
                            and event["transfer_scope"] == "UNKNOWN"
                            and re.fullmatch(PREFIX + "[0-9a-f]{64}", event["transfer_ref"] or "")):
                        event["issues"].append(ISSUE)
                    if (receipt.source == PERIOD_NAMESPACE + ibkr_hsbc.CHANNEL and source == "IBKR"
                            and event["kind"] == "CASH_TRANSFER" and event["direction"] == "IN"
                            and event["transfer_scope"] == "UNKNOWN"
                            and re.fullmatch(ibkr_hsbc.PREFIX + "[0-9a-f]{64}", event["transfer_ref"] or "")):
                        event["issues"].append(ibkr_hsbc.ISSUE)
                    additional.append((key, event))
            elif row.kind in SECURITY_KINDS and not receipt.source.startswith(PERIOD_NAMESPACE):
                key = (source, account, "TAX" if row.kind == "INCOME_TAX" else row.kind, row.external_id)
                legacy.add(key)
                membership = window_membership(raw, start_utc, end_utc)
                if membership != "outside":
                    facts.append(_project(row, raw, account, source, uncertain=membership == "uncertain"))
        for key, event in additional:
            if key in legacy:
                reasons[key[0]].add("CROSS_CHANNEL_SECURITY_EVENT_REQUIRES_REVIEW")
                continue
            if event["kind"] in TRANSFERS or (event["kind"] == "EXTERNAL_CASH" and event.get("transfer_ref")):
                transfer_candidates.append(event)
            if start.isoformat() <= event["business_date"] < end.isoformat():
                facts.append(event)

        imports = _bounded(session.query(HistoryImport).filter(
            HistoryImport.portfolio_id == portfolio_id, HistoryImport.coverage_start <= end_utc,
            HistoryImport.coverage_end >= start_utc))
        fx_facts = {}
        for receipt in imports:
            source, account = account_scope(receipt.broker, receipt.account_id)
            if not account:
                continue
            proof = json.loads(receipt.evidence_json)
            namespaced = receipt.source.startswith(PERIOD_NAMESPACE)
            if namespaced and (valuation := proof.get("boundary_valuation")):
                raw = {k: v for k, v in valuation.items() if k != "quality"}
                binding = valuation_owner_binding(portfolio_id, receipt.broker, receipt.account_id)
                value = boundary_valuation_proof(raw, proof["source_sha256"], binding)
                key = (source, account, value["business_date"], value["revision"], value["evidence_sha256"])
                reviewed.setdefault(key, []).append((value, receipt.id))
            if receipt.coverage_start >= end_utc or receipt.coverage_end <= start_utc:
                continue
            coverage = (proof.get("coverage_proof") or {}) if namespaced else {}
            kinds = coverage.get("complete_kinds", [])
            instrument_scope = {"instrument_ref": coverage["instrument_ref"]} if coverage.get("instrument_ref") else {}
            intervals[source].append({"account_ref": account, "source_ref": receipt.id, **instrument_scope,
                "source_channel": receipt.source, "start_at": receipt.coverage_start,
                "end_at": receipt.coverage_end, "coverage": "COMPLETE" if kinds else "PARTIAL",
                "complete_kinds": kinds, "source_sha256": proof.get("source_sha256"),
                "identity_account_refs": coverage.get("identity_account_refs"),
                "no_activity_kinds": sorted(set(kinds) - {e["kind"] for e in proof.get("events", [])}),
                "not_applicable_kinds": coverage.get("not_applicable_kinds", []),
                "reason": None if kinds else "REPORT_INTERVAL_NOT_FULL_EVENT_COVERAGE"})
            if source != "IBKR" or receipt.source not in {"ibkr_flex", "ibkr_recent", "ibkr_trade_confirmation"}:
                continue
            for raw in proof.get("source_metadata", {}).get("fx_conversions", []):
                if window_membership(raw, start_utc, end_utc) != "inside":
                    continue
                event = _fx_projection(raw, receipt, account)
                key = event["event_ref"]
                if key not in fx_facts:
                    fx_facts[key] = event
                    continue
                old = fx_facts[key]
                fields = ("event_at", "direction", "native_amount", "legs")
                if (any(event[f] != old[f] for f in fields) or
                        (event["commission"] is not None and old["commission"] is not None and
                         (event["commission"], event["commission_currency"]) !=
                         (old["commission"], old["commission_currency"]))):
                    old.update(quality="UNKNOWN", native_amount=None, legs=None)
                    old["issues"].append("FX_ECONOMIC_FACT_CONFLICT")
                elif not old["issues"] and old["commission"] is None and event["commission"] is not None:
                    fx_facts[key] = event
        facts.extend(fx_facts.values())

    _associate_hsbc_transfers(transfer_candidates)
    _associate_conditional_tiger_hsbc(transfer_candidates)
    suppressed = _associate_conditional_hsbc_ibkr(transfer_candidates, facts)
    _matched_transfers(transfer_candidates, start.isoformat(), end.isoformat())
    facts = [event for event in facts if event["event_ref"] not in suppressed
             and (not {ISSUE, ibkr_hsbc.ISSUE}.intersection(event["issues"]) or event.get("matched_transfer_leg_ref"))]
    _link_embedded_events(facts)
    identities = {}
    for event in facts:
        if event.get("instrument_ref") and event.get("native_instrument_ref"):
            key = (event["source_type"], event["account_ref"], event["instrument_ref"])
            identities.setdefault(key, set()).add(event["native_instrument_ref"])
    for event in facts:
        key = (event["source_type"], event["account_ref"], event.get("instrument_ref"))
        if len(identities.get(key, ())) > 1:
            event["instrument_ref"] = None
            event["issues"].append("EVENT_CANONICAL_INSTRUMENT_AMBIGUOUS")
        for issue in event["issues"]:
            if issue.startswith("EVENT_CANONICAL_INSTRUMENT_"):
                reasons[event["source_type"]].add(issue)
        activity[event["source_type"]].add(event["account_ref"])
    existing_interest = tuple(facts)
    for ref, (identity, stamp, amount, wallet, run_id, hashes, asset) in earn_rewards:
        # No amount/time heuristic may deduplicate a distinct provider event.
        # A competing existing interest row makes this source ambiguous.
        if any(event['account_ref'] == ref and event['kind'] in {'INTEREST', 'DIVIDEND'}
               and (event.get('currency') == asset or asset == 'USDT' and event.get('currency') == 'USD')
               for event in existing_interest):
            reasons['BINANCE_SPOT'].add('BINANCE_EARN_CROSS_CHANNEL_REWARD_UNVERIFIED')
            continue
        # Preserve all pre-existing USDT event IDs.
        key = identity if asset == "USDT" else (asset, *identity)
        native_id = _opaque('BINANCE_EARN', ref, *key)
        source_ref = f'position-sync-run:{run_id}'
        facts.append(dict(event_ref=_opaque('BINANCE_SPOT', ref, 'INTEREST', native_id),
            source_type='BINANCE_SPOT', source_event_id=native_id, source_ref=source_ref,
            evidence_ref=source_ref, evidence_refs=[source_ref, *hashes], revision=_opaque(native_id, stamp.isoformat(), str(amount), wallet),
            account_ref=ref, kind='INTEREST', business_date=stamp.astimezone(daily.BJT).date().isoformat(),
            event_at=stamp.isoformat(), date_precision='INSTANT', direction='IN', currency=asset,
            native_amount=number(amount), cny_amount=None, fx_ref=None, quality='FACT',
            issues=['BINANCE_EARN_NATIVE_REWARD_FX_UNVERIFIED']))
        activity['BINANCE_SPOT'].add(ref)
    sources = []
    identity_proofs = {}
    for source in daily.SOURCES:
        accounts = []
        account_intervals = [entry for entry in intervals[source] if "instrument_ref" not in entry]
        for ref in sorted(scopes[source]):
            receipts = [entry for entry in account_intervals if entry["account_ref"] == ref]
            status = _coverage(ref, receipts, facts, start_utc, end_utc)
            account_reasons = set(reasons[source])
            if source == "BINANCE_SPOT" and ref in earn_gaps:
                status = {key: "PARTIAL" if value == "COMPLETE" else value for key, value in status.items()}
            if all(value == "COMPLETE" for value in status.values()):
                account_reasons.discard("FLOW_COVERAGE_UNPROVEN")
            accounts.append({"account_ref": ref, **status, "reasons": sorted(account_reasons)})
        # A byte-bound roster must span the requested period and agree with known owners.
        rosters = [set(r["identity_account_refs"]) for r in account_intervals if r["identity_account_refs"]]
        whole_rosters = [set(r["identity_account_refs"]) for r in account_intervals if r["identity_account_refs"]
                         and r["start_at"] <= start_utc and r["end_at"] >= end_utc]
        proven = bool(whole_rosters and all(roster == scopes[source] for roster in rosters))
        identity_coverage = "COMPLETE" if proven else "PARTIAL" if scopes[source] else "UNKNOWN"
        identity_proofs[source] = {"coverage": identity_coverage, "refs": scopes[source]}
        sources.append({"source": source, "coverage": "PARTIAL" if activity[source] or intervals[source] else "UNKNOWN",
                        "identity_coverage": identity_coverage, "accounts": accounts,
                        "intervals": sorted(intervals[source], key=lambda row: row["source_ref"]),
                        "reasons": sorted(reasons[source])})
    return {"schema_version": SCHEMA, "portfolio_id": portfolio_id, "scope_revision": daily.SCOPE,
            "read_at": datetime.now(timezone.utc).isoformat(), "opening_boundary": opening,
            "closing_boundary": closing, "sources": sources,
            "boundary_qualifications": [_qualify_boundary(record, identity_proofs, session=session, portfolio_id=portfolio_id,
                                                         reviewed=reviewed)
                                        for record in (opening, closing) if record],
            "events": sorted(facts, key=lambda event: (event["business_date"] or "", event["event_ref"]))}
