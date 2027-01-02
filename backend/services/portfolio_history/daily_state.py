"""Retain investment-scope daily observations without refreshing their sources."""
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from time import sleep
from zoneinfo import ZoneInfo

from app import asset_views
from .annual_registration import bind_registration_observation, registration_clock, deposit_components
from app.daily_state_schema import TABLE, verify as verify_schema
from app.shared_sqlite import load_contract, private_file, verify, writer_connection

LOG = logging.getLogger(__name__)
BJT = ZoneInfo("Asia/Shanghai")
SCHEMA = "wealthpilot.portfolio-daily-asset-state.v1"
SCOPE = "registered-investment-sources.v1"
SOURCES = ("IBKR", "TIGER", "GUOJIN", "BINANCE_SPOT", "CMB_CHAOCHAOBAO", "HSBC_ONE")
BROKERS = {"snowball": "IBKR", "ibkr": "IBKR", "tiger": "TIGER", "guojin": "GUOJIN",
           "binance": "BINANCE_SPOT"}
# Explicit source membership in scope v1, verified against the original Owner
# binding for each observation. Each tuple can contain multiple accounts.
BANK_ITEMS = {"CMB_CHAOCHAOBAO": (6,), "HSBC_ONE": (7,)}
OPENING_DAY = date(2026, 12, 1)
ANNUAL_BOUNDARY_DAY = date(2027, 1, 1)
OPENING_REF = "asset-view:v1:100"
OPENING_CAPTURE = datetime.fromisoformat("2026-11-30T15:53:37.079416+00:00")
OPENING_HASH = "15dc42bc18d5efc4f0f06846f790c479c8efb16e30900051f7111f2c0a956808"
JOB_ID = "daily_portfolio_asset_state"
ANNUAL_BINDING = "wealthpilot.annual-wealth-binding.v1"
WEALTH_TOTALS = ("total_assets", "total_liabilities", "net_worth", "investment_assets",
                 "investment_profit_loss", "non_investment_assets", "pension_benefit_value")


def boundary(day):
    return datetime.combine(day, time(), BJT).astimezone(timezone.utc)


def _instant(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _before(value, cutoff):
    """For date-only evidence require a date strictly earlier than the boundary date."""
    if stamp := _instant(value):
        return stamp < cutoff
    try:
        return len(value) == 10 and date.fromisoformat(value) < cutoff.astimezone(BJT).date()
    except (ValueError, TypeError):
        return False


def _after(value, cutoff):
    if stamp := _instant(value):
        return stamp >= cutoff
    try:
        return len(value) == 10 and date.fromisoformat(value) >= cutoff.astimezone(BJT).date()
    except (ValueError, TypeError):
        return False


def _decimal(value):
    try:
        parsed = Decimal(str(value))
        return format(parsed.normalize(), "f") if parsed.is_finite() else None
    except InvalidOperation:
        return None


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _unsigned_evidence(payload):
    if payload["reference"].get("wealth_binding") == ANNUAL_BINDING:
        return payload
    normalized = {k: v for k, v in payload.items() if k not in {"captured_at_utc", "previous_revision"}}
    reference = normalized["reference"]
    if reference["boundary_basis"] != "PO_APPROVED_PARTIAL_OPENING":
        normalized["reference"] = {"boundary_basis": reference["boundary_basis"],
                                   "activity_coverage": reference["activity_coverage"]}
    return normalized


def _digest(payload):
    return hashlib.sha256(_encoded(_unsigned_evidence(payload)).encode()).hexdigest()


def _clocks_and_values(item, cutoff, *, count_ok, effective_at, observed_at, manual=False):
    currency = item.get("original_currency") or item.get("currency")
    cash = manual or item.get("vehicle_type") == "CASH"
    native = item.get("original_value")
    if cash and not manual and native is None:
        native = item.get("quantity")
    price_at = None if cash else item.get("price_as_of")
    fx = item.get("valuation_fx") or {}
    fx_date = fx.get("rate_date") or item.get("fx_rate_date")
    fx_at = fx.get("fetched_at")
    fx_rate = _decimal(fx["rate"] if "rate" in fx else item.get("fx_rate_to_cny"))
    fx_ok = currency == "CNY" or bool(fx_rate and Decimal(fx_rate) > 0 and _before(fx_date, cutoff)
                                     and not _after(fx_at, cutoff))
    price_ok = cash or _before(price_at, cutoff)
    valued = count_ok and price_ok
    amount = item.get("current_value" if manual else "market_value_cny")
    kind = "CASH" if cash else "SECURITY"
    # An earlier verified source observation is evidence for its own instant.
    # Without continuity proof it is only an estimate of the boundary state.
    observed_fact = count_ok and _before(effective_at, cutoff)
    return {
        "component_ref": ("wealth:" if manual else "position:") + str(item["id"]),
        "kind": kind, "instrument_ref": None if cash else item.get("security_symbol") or item.get("symbol"),
        "currency": currency, "quantity": _decimal(item.get("quantity")) if count_ok and not manual else None,
        "multiplier": None, "effective_at": effective_at, "observed_at": observed_at,
        "native_price": _decimal(item.get("current_price")) if valued and not cash else None,
        "native_market_value": _decimal(native) if valued else None,
        "cny_value": _decimal(amount) if valued and fx_ok else None,
        "price_at": price_at, "price_basis": item.get("price_basis"),
        "fx_quote_to_cny": {"rate": "1" if currency == "CNY" else fx_rate if fx_ok else None,
                            "rate_date": fx_date, "fetched_at": fx_at, "source": fx.get("source"),
                            "quality": fx.get("quality") if fx_ok else "UNKNOWN"},
        "canonical_category": item.get("economic_asset_class") or ("CASH" if cash else "UNKNOWN"),
        "classification_version": item.get("classification_version"),
        "observed_fact_quality": "FACT" if observed_fact else "UNKNOWN",
        "quality": "ESTIMATE" if count_ok else "UNKNOWN",
        "reason": None if valued and fx_ok else "BOUNDARY_VALUE_UNVERIFIED",
    }


def _account(account, items, cutoff, captured):
    ref = account["account_ref"]
    manual_guojin = account.get("broker") == "guojin" and account.get("source") == "guojin_manual_market"
    observed = account.get("account_synced_at")
    native_observed = account.get("queried_at") or account.get("fetched_at")
    matched = account.get("publication_status") == "matched" and not account.get("fill_sync_pending")
    published_before = _before(observed, cutoff) and not _after(native_observed, cutoff)
    last_attempt = account.get("last_attempt_status")
    reason = ("QUERY_FAILED" if last_attempt == "failed" else
              "STALE" if (_instant(observed) and cutoff - _instant(observed) > timedelta(hours=36)) else
              "BOUNDARY_COVERAGE_UNVERIFIED")
    components = []
    for item in sorted(items, key=lambda value: str(value["id"])):
        cash = item.get("vehicle_type") == "CASH"
        effective = account.get("cash_as_of" if cash else "positions_as_of")
        if manual_guojin and cash and not effective:
            continue
        eligible = matched and published_before and not _after(effective, cutoff)
        if captured >= cutoff or manual_guojin:
            eligible = eligible and _before(effective, cutoff)
        component = _clocks_and_values(item, cutoff, count_ok=eligible,
                                      effective_at=effective, observed_at=native_observed or observed)
        component["source_ref"] = f"position-sync-run:{account['last_good_run_id']}" if account.get("last_good_run_id") else None
        components.append(component)
    complete_at_source = account.get("complete") is True and matched
    if manual_guojin:
        complete_at_source = complete_at_source and _before(account.get("cash_as_of"), cutoff)
        reason = "BOUNDARY_COVERAGE_UNVERIFIED" if complete_at_source else "MANUAL_MARKET_ACCOUNT_INCOMPLETE"
    return {
        "account_ref": ref, "source_ref": f"position-sync-run:{account['last_good_run_id']}" if account.get("last_good_run_id") else None,
        "account_synced_at": observed, "observed_at": native_observed, "positions_as_of": account.get("positions_as_of"),
        "cash_as_of": account.get("cash_as_of"), "last_attempt_status": last_attempt,
        "last_attempt_reason_code": account.get("last_attempt_reason_code"),
        "source": account.get("source"), "source_coverage": "COMPLETE" if complete_at_source else "PARTIAL" if items else "UNKNOWN",
        "coverage": "PARTIAL" if any(c["quality"] != "UNKNOWN" for c in components) else "UNKNOWN",
        "quality": "ESTIMATE" if any(c["quality"] != "UNKNOWN" for c in components) else "UNKNOWN",
        "reason": reason, "source_inventory_empty_confirmed": bool(complete_at_source and published_before and account.get("empty_confirmed")),
        "financing_coverage": "UNKNOWN",
        "components": components,
    }


def _confirmed_manual_basis(item):
    from backend.services.wealth_service import NATIVE_PROJECTION_SCOPES

    # Native reference facts may arrive after the day boundary. Existing
    # registered clocks describe the confirmed row, not the live projection.
    bank = item.get("bank_balance") or {}
    if bank.get("scope") in NATIVE_PROJECTION_SCOPES:
        stored = item.get("stored_current_value")
        result = dict(item, current_value=stored, original_value=stored if item.get("currency") == "CNY" else None)
        if bank.get("scope") == "LOAN_ESTIMATE" and "registered_value_as_of" in bank:
            result.update(value_as_of=bank["registered_value_as_of"], updated_at=bank["registered_updated_at"])
        return result
    return item


def project(day, view, *, source_ref=None, source_hash=None, opening=False):
    cutoff = boundary(day)
    captured = _instant(view.get("captured_at"))
    if captured is None or view.get("state") != "ready":
        raise ValueError("DAILY_STATE_SOURCE_INVALID")
    facts, views = view.get("data_quality", {}), view.get("views", {})
    raw_positions = {r["id"]: r for r in views.get("positions", {}).get("items", [])}
    positions = facts.get("investable_security_inputs") or facts.get("security_inputs") or []
    manual = {r["id"]: _confirmed_manual_basis(r) for r in views.get("get_manual_wealth_items", {}).get("items", [])}

    def observed_registration(item):
        if day == ANNUAL_BOUNDARY_DAY:
            return registration_clock(view, item, cutoff) or item.get("updated_at")
        return item.get("updated_at")

    by_account = {}
    for position in positions:
        if position.get("account_ref") and position.get("segment") == "投资":
            by_account.setdefault(position["account_ref"], []).append({**raw_positions.get(position["id"], {}), **position})
    by_source = {source: [] for source in SOURCES}
    owners = {}
    for account in facts.get("investable_accounts") or facts.get("accounts") or []:
        if (source := BROKERS.get(account.get("broker"))) and (ref := account.get("account_ref")):
            owners.setdefault((source, ref), []).append(account)
    for (source, ref), receipts in owners.items():
        if len(receipts) == 1:
            by_source[source].append(_account(receipts[0], by_account.get(ref, []), cutoff, captured))
        else:
            by_source[source].append({"account_ref": ref, "coverage": "UNKNOWN", "quality": "UNKNOWN",
                                      "reason": "ACCOUNT_SCOPE_AMBIGUOUS", "components": []})
    bank_scope = view.get("internal", {}).get("registered_bank_scope") or {}
    bound_banks = bank_scope.get("dispositions", {}) if (
        bank_scope.get("portfolio_id") == view.get("portfolio_id")
        and bank_scope.get("snapshot_id") == view.get("snapshot_id")) else {}
    unmatched_banks = set()
    for source, item_ids in BANK_ITEMS.items():
        for item_id in item_ids:
            item = manual.get(item_id)
            ref = f"wealth:{item_id}"
            if not item or str(item.get("kind", "")).lower() != "asset" or item.get("item_type") != "bank_cash":
                unmatched_banks.add(source)
                continue
            # Only the byte-pinned, PO-authorized #100 may supply the old
            # identities without a frozen registered_bank_scope.
            if not opening and ref not in bound_banks:
                unmatched_banks.add(source)
                continue
            effective, observed = item.get("value_as_of"), observed_registration(item)
            eligible = _before(effective, cutoff) and (captured < cutoff or _before(observed, cutoff))
            eligible = eligible and not item.get("already_investment_accounted")
            row = _clocks_and_values(item, cutoff, count_ok=eligible,
                                     effective_at=effective, observed_at=observed, manual=True)
            row["source_ref"] = ref
            parts = (deposit_components(item, cutoff) if eligible and day == ANNUAL_BOUNDARY_DAY
                     and source == "HSBC_ONE" and item.get("currency") == "MULTI" else None)
            if parts:
                row.update(quality="ESTIMATE", reason="BANK_NOTICE_COVERAGE_UNVERIFIED")
            by_source[source].append({"account_ref": ref, "source_ref": ref, "source": item.get("source_type"),
                                      "coverage": "PARTIAL" if eligible else "UNKNOWN", "quality": row["quality"],
                                      "reason": row["reason"] or "BOUNDARY_COVERAGE_UNVERIFIED", "components": parts or [row]})
    sources = []
    for name in SOURCES:
        accounts = sorted(by_source[name], key=lambda row: (row["account_ref"], row.get("source_ref") or ""))
        known = any(row["quality"] != "UNKNOWN" for row in accounts)
        reasons = sorted({row["reason"] for row in accounts if row["reason"]})
        if name in unmatched_banks:
            reasons.append("BANK_IDENTITY_BINDING_UNVERIFIED")
        sources.append({"source": name, "accounts": accounts, "coverage": "PARTIAL" if known else "UNKNOWN",
                        "quality": "ESTIMATE" if known else "UNKNOWN",
                        "reasons": reasons or ["UNCONNECTED"]})
    # Manual liabilities are contextual and are never netted into the six source groups.
    liabilities = []
    for item in sorted(manual.values(), key=lambda row: row["id"]):
        if str(item.get("kind", "")).lower() != "liability":
            continue
        observed, effective = observed_registration(item), item.get("value_as_of")
        eligible = _before(effective, cutoff) and (captured < cutoff or _before(observed, cutoff))
        liabilities.append({"source_ref": f"wealth:{item['id']}", "category": item.get("category"),
                            "currency": item.get("currency"), "effective_at": effective, "observed_at": observed,
                            "cny_value": _decimal(item.get("current_value")) if eligible else None,
                            "quality": "ESTIMATE" if eligible else "UNKNOWN",
                            "included_in_component_ref": None})
    return {"schema_version": SCHEMA, "scope_revision": SCOPE, "business_date": day.isoformat(),
            "boundary_at_utc": cutoff.isoformat(), "captured_at_utc": captured.isoformat(),
            "status": "PARTIAL" if opening or any(s["quality"] != "UNKNOWN" for s in sources) else "UNKNOWN",
            "reference": {"u1_ref": source_ref, "u1_payload_sha256": source_hash,
                          "boundary_basis": "PO_APPROVED_PARTIAL_OPENING" if opening else "STORED_OBSERVATIONS",
                          "activity_coverage": "UNKNOWN"},
            "sources": sources, "liabilities": liabilities,
            "out_of_scope": {"reason": "OUT_OF_SCOPE",
                             "investment_rows_without_scoped_account": sum(
                                 p.get("segment") == "投资" and not p.get("account_ref") for p in positions)}}


@contextmanager
def _reader(database, contract_path):
    from app.shared_sqlite import check_file
    path = check_file(database, load_contract(contract_path))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        contract = verify(path, contract_path, connection=conn)
        yield conn, contract["portfolio_id"]


def _snapshot(conn, portfolio_id, day):
    if day == OPENING_DAY:
        row = conn.execute("SELECT id, payload_json FROM wealth_snapshots WHERE id=? AND portfolio_id=? "
                           "AND analysis_request_id IS NOT NULL", (100, portfolio_id)).fetchone()
        if row is None:
            raise ValueError("DAILY_STATE_OPENING_U1_MISSING")
    else:
        cutoff = boundary(day)
        candidates = conn.execute("SELECT id, payload_json FROM wealth_snapshots WHERE portfolio_id=? "
                                  "AND analysis_request_id IS NOT NULL AND analysis_request_id NOT GLOB ? "
                                  "AND recorded_at>=? AND recorded_at<=? "
                                  "ORDER BY recorded_at DESC, id DESC",
                                  (portfolio_id, asset_views.ANNUAL_REQUEST_GLOB, _sql_time(cutoff - timedelta(days=2)),
                                   _sql_time(cutoff + timedelta(days=1))))
        row = next((r for r in candidates if _matching_ready_snapshot(r, portfolio_id, cutoff)), None)
        if row is None:
            return None
    snapshot_id, encoded = row
    ref = f"asset-view:v1:{snapshot_id}"
    payload = asset_views.decode(encoded)
    fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
    if payload.get("portfolio_id") != portfolio_id or payload.get("snapshot_id") != ref or payload.get("state") != "ready":
        raise ValueError("DAILY_STATE_SOURCE_INVALID")
    if day == OPENING_DAY and (ref != OPENING_REF or fingerprint != OPENING_HASH
            or _instant(payload.get("captured_at")) != OPENING_CAPTURE
            or payload.get("data_quality", {}).get("status") != "partial"):
        raise ValueError("DAILY_STATE_OPENING_U1_MISMATCH")
    return project(day, payload, source_ref=ref, source_hash=fingerprint, opening=day == OPENING_DAY)


def _sql_time(value):
    # WealthSnapshot.recorded_at for U1 is a reservation clock, stored in UTC.
    # The payload capture is independently checked for boundary eligibility.
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


def _matching_ready_snapshot(row, portfolio_id, cutoff):
    payload = asset_views.decode(row[1])
    stamp = _instant(payload.get("captured_at"))
    return (payload.get("state") == "ready" and payload.get("portfolio_id") == portfolio_id
            and stamp is not None and cutoff - timedelta(days=1) <= stamp < cutoff)


def verify_annual_binding(conn, portfolio_id, revision, payload):
    """Check the retained source bytes for versioned annual records only."""
    ref = payload["reference"]
    if ref.get("wealth_binding") != ANNUAL_BINDING:
        if "wealth_binding" in ref:
            raise ValueError("DAILY_STATE_RECORD_INVALID")
        return
    if (payload["business_date"] != ANNUAL_BOUNDARY_DAY.isoformat()
            or ref.get("wealth_revision") != str(revision)):
        raise ValueError("DAILY_STATE_RECORD_INVALID")
    query = "SELECT payload_json FROM wealth_snapshots WHERE id=? AND portfolio_id=?"
    args = (asset_views.snapshot_number(ref.get("u1_ref")), portfolio_id)
    execute = getattr(conn, "exec_driver_sql", conn.execute)
    row = execute(query, args).fetchone()
    if not row or not row[0] or hashlib.sha256(row[0].encode()).hexdigest() != ref.get("u1_payload_sha256"):
        raise ValueError("DAILY_STATE_RECORD_INVALID")
    view = asset_views.decode(row[0])
    expected = {"binding": ANNUAL_BINDING, "business_date": payload["business_date"],
                "revision": revision, "boundary_at_utc": payload["boundary_at_utc"]}
    if (view.get("annual_wealth_boundary") != expected or view.get("state") != "ready"
            or view.get("portfolio_id") != portfolio_id or view.get("snapshot_id") != ref.get("u1_ref")
            or _instant(view.get("captured_at")) != _instant(payload["captured_at_utc"])):
        raise ValueError("DAILY_STATE_RECORD_INVALID")
    anchor_digest = ref.get("investment_anchor_sha256")
    if anchor_digest:
        anchor_revision = ref.get("investment_anchor_revision", "1")
        if not isinstance(anchor_revision, str) or not anchor_revision.isdecimal() or not 1 <= int(anchor_revision) < revision:
            raise ValueError("DAILY_STATE_RECORD_INVALID")
        anchor = execute(
            f"SELECT evidence_sha256, payload_json FROM {TABLE} WHERE portfolio_id=? "
            "AND business_date=? AND revision=?",
            (portfolio_id, payload["business_date"], int(anchor_revision)),
        ).fetchone()
        if not anchor:
            raise ValueError("DAILY_STATE_RECORD_INVALID")
        original = json.loads(anchor[1])
        if (anchor[0] != anchor_digest or _digest(original) != anchor_digest
                or _investment_facts(original) != _investment_facts(payload)):
            raise ValueError("DAILY_STATE_RECORD_INVALID")
        verify_annual_binding(conn, portfolio_id, int(anchor_revision), original)


def _investment_facts(payload):
    """The published investment boundary, excluding wealth-only revision metadata."""
    reference = {key: value for key, value in payload["reference"].items() if key not in {
        "u1_ref", "u1_payload_sha256", "wealth_revision", "investment_anchor_sha256", "investment_anchor_revision",
    }}
    return {**{key: value for key, value in payload.items()
               if key not in {"reference", "previous_revision"}}, "reference": reference}


def read_boundary(conn, portfolio_id, day, *, revision=None):
    """Resolve an exact day in the caller's read transaction. Never substitute another day."""
    filters = "portfolio_id=? AND business_date=?"
    params = (portfolio_id, day.isoformat())
    if revision is not None:
        filters += " AND revision=?"
        params += (revision,)
    row = conn.execute(f"""SELECT revision, status, evidence_sha256, payload_json, revision_reason
        FROM {TABLE} WHERE {filters} ORDER BY revision DESC LIMIT 1""", params).fetchone()
    if row is None:
        return None
    payload = json.loads(row[3])
    if (_digest(payload) != row[2] or payload.get("status") != row[1]
            or payload.get("business_date") != day.isoformat()
            or _instant(payload.get("boundary_at_utc")) != boundary(day)):
        raise ValueError("DAILY_STATE_RECORD_INVALID")
    verify_annual_binding(conn, portfolio_id, row[0], payload)
    return dict(revision=row[0], status=row[1], evidence_sha256=row[2],
                payload=payload, revision_reason=row[4])


def read_latest(database, contract_path, day):
    """Read the latest existing record for the bound Portfolio and exact business day."""
    with _reader(database, contract_path) as (conn, portfolio_id):
        return read_boundary(conn, portfolio_id, day)


def read_annual_transition(database, contract_path):
    """Resolve December close and 2027 opening once, with the same revision and evidence."""
    with _reader(database, contract_path) as (conn, portfolio_id):
        december_opening = read_boundary(conn, portfolio_id, OPENING_DAY)
        shared = read_boundary(conn, portfolio_id, ANNUAL_BOUNDARY_DAY)
    return {"december_opening": december_opening, "december_closing": shared,
            "annual_opening": shared}


def retain_late_annual_evidence(database, contract_path, *, at=None, snapshot_id=None, evidence_sha256=None,
                                expected_revision=None, dry_run=False, investment=False, wealth_review=None):
    """Re-evaluate stored boundary facts, optionally from an exact late-discovered U1."""
    at = at or datetime.now(timezone.utc)
    if at < boundary(ANNUAL_BOUNDARY_DAY):
        raise ValueError("DAILY_STATE_ANNUAL_BOUNDARY_NOT_REACHED")
    if not enabled(database, contract_path):
        return "DISABLED", None
    exact_restatement = snapshot_id is not None or evidence_sha256 is not None
    with _reader(database, contract_path) as (conn, portfolio_id):
        existing = read_boundary(conn, portfolio_id, ANNUAL_BOUNDARY_DAY)
        if existing is None:
            return "NO_ANNUAL_BOUNDARY", None
        if expected_revision is not None and expected_revision != existing["revision"]:
            return "REVISION_CONFLICT", existing["revision"]
        bound = existing["payload"]["reference"].get("wealth_binding") == ANNUAL_BINDING
        if bound:
            if not exact_restatement or type(expected_revision) is not int or expected_revision < 1:
                return "ANNUAL_RESTATEMENT_EXPECTED_REVISION_REQUIRED", existing["revision"]
        elif wealth_review is not None:
            return "ANNUAL_WEALTH_BOUNDARY_REQUIRED", existing["revision"]
        elif exact_restatement:
            if type(expected_revision) is not int or expected_revision < 1:
                return "ANNUAL_RESTATEMENT_EXPECTED_REVISION_REQUIRED", existing["revision"]
            payload = _annual_source(conn, portfolio_id, snapshot_id, evidence_sha256, at)
            qualified = _qualifies_annual_restatement(existing["payload"], payload)
        else:
            payload = _snapshot(conn, portfolio_id, ANNUAL_BOUNDARY_DAY)
            qualified = _improves_boundary(existing, payload)
    if bound:
        return _retain_bound_wealth_revision(database, contract_path, portfolio_id, snapshot_id,
                                             evidence_sha256, at, expected_revision, dry_run,
                                             investment=investment, wealth_review=wealth_review)
    if not qualified or not _preserves_annual_inventory(existing["payload"], payload):
        return "NO_BETTER_BOUNDARY_EVIDENCE", existing["revision"]
    if _digest(payload) == existing["evidence_sha256"]:
        return "UNCHANGED", existing["revision"]
    if dry_run:
        return "WOULD_APPEND_REVISION", existing["revision"]
    return publish(database, contract_path, portfolio_id, payload,
                   expected_revision=existing["revision"], reason="LATE_BOUNDARY_EVIDENCE")


def _annual_source_view(conn, portfolio_id, snapshot_id, evidence_sha256, at):
    if type(snapshot_id) is not int or snapshot_id < 1 or snapshot_id == 100 or not evidence_sha256:
        raise ValueError("DAILY_STATE_ANNUAL_SOURCE_INVALID")
    row = conn.execute("SELECT payload_json FROM wealth_snapshots WHERE id=? AND portfolio_id=? "
                       "AND analysis_request_id IS NOT NULL AND analysis_request_id NOT GLOB ?",
                       (snapshot_id, portfolio_id, asset_views.ANNUAL_REQUEST_GLOB)).fetchone()
    if not row or hashlib.sha256(row[0].encode()).hexdigest() != evidence_sha256:
        raise ValueError("DAILY_STATE_ANNUAL_SOURCE_INVALID")
    view = asset_views.decode(row[0])
    ref = f"asset-view:v1:{snapshot_id}"
    captured = _instant(view.get("captured_at"))
    if (view.get("portfolio_id") != portfolio_id or view.get("snapshot_id") != ref
            or view.get("state") != "ready" or captured is None
            or not boundary(ANNUAL_BOUNDARY_DAY) - timedelta(days=1) <= captured <= at):
        raise ValueError("DAILY_STATE_ANNUAL_SOURCE_INVALID")
    return view


def _annual_source(conn, portfolio_id, snapshot_id, evidence_sha256, at):
    view = _annual_source_view(conn, portfolio_id, snapshot_id, evidence_sha256, at)
    return project(ANNUAL_BOUNDARY_DAY, view, source_ref=view["snapshot_id"], source_hash=evidence_sha256)


def publish(database, contract_path, portfolio_id, payload, *, expected_revision=0, reason):
    if payload["business_date"] == OPENING_DAY.isoformat() and reason != "PO_APPROVED_U1_100":
        raise ValueError("DAILY_STATE_OPENING_IMMUTABLE")
    evidence = _digest(payload)
    with closing(writer_connection(database, contract_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if verify(database, contract_path, connection=conn)["portfolio_id"] != portfolio_id:
            raise ValueError("DAILY_STATE_PORTFOLIO_MISMATCH")
        verify_schema(conn)
        row = conn.execute(f"""SELECT revision, evidence_sha256 FROM {TABLE} WHERE portfolio_id=?
            AND business_date=? ORDER BY revision DESC LIMIT 1""",
            (portfolio_id, payload["business_date"])).fetchone()
        if row and row[1] == evidence:
            return "UNCHANGED", row[0]
        latest = row[0] if row else 0
        if latest != expected_revision:
            return "REVISION_CONFLICT", latest
        if latest:
            if reason != "LATE_BOUNDARY_EVIDENCE":
                raise ValueError("DAILY_STATE_REVISION_REQUIRES_EVIDENCE")
            payload = {**payload, "previous_revision": latest}
        _insert_revision(conn, portfolio_id, payload, latest + 1, reason)
        return "PUBLISHED", latest+1


def _insert_revision(conn, portfolio_id, payload, revision, reason):
    conn.execute(f"""INSERT INTO {TABLE} (portfolio_id, business_date, revision, boundary_at_utc,
        captured_at_utc, schema_version, scope_revision, status, evidence_sha256, payload_json, revision_reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (portfolio_id, payload["business_date"], revision,
        payload["boundary_at_utc"], payload["captured_at_utc"], SCHEMA, SCOPE, payload["status"],
        _digest(payload), _encoded(payload), reason))


def retain_opening(database, contract_path):
    with _reader(database, contract_path) as (conn, portfolio_id):
        payload = _snapshot(conn, portfolio_id, OPENING_DAY)
    return publish(database, contract_path, portfolio_id, payload, reason="PO_APPROVED_U1_100")


@contextmanager
def _frozen_observation(database, contract_path, portfolio_id):
    from backend.services.asset_analysis import worker_call

    with TemporaryDirectory(prefix="wealthpilot-daily-state-") as scratch:
        internal, path = asset_views.create_frozen_copy(database, contract_path, scratch_root=scratch)
        yield path, worker_call(path, portfolio_id, "capture_asset_view", {"internal": internal}, frozen=True)


def _capture_observation(database, contract_path, portfolio_id):
    with _frozen_observation(database, contract_path, portfolio_id) as (_, view):
        return view


def _annual_registered_wealth(view, day):
    """Distinguish a stored registered amount from an eligible boundary estimate."""
    from backend.services.wealth_service import _RETIREMENT_TYPES

    cutoff = boundary(day)
    entries = []
    for raw_item in view["views"]["get_manual_wealth_items"]["items"]:
        item = _confirmed_manual_basis(raw_item)
        recorded = item.get("updated_at")
        effective = item.get("value_as_of")
        reviewed = item.get("last_verified_at")
        eligible = (_before(effective, cutoff) and _before(recorded, cutoff)
                    and (not reviewed or _before(reviewed, cutoff))
                    and not item.get("already_investment_accounted"))
        witness = registration_clock(view, item, cutoff)
        eligible = eligible or bool(witness and not item.get("already_investment_accounted"))
        values = _clocks_and_values(item, cutoff, count_ok=eligible,
                                    effective_at=effective, observed_at=reviewed, manual=True)
        item_type = item.get("item_type")
        kind = str(item.get("kind", "")).lower()
        retirement = _RETIREMENT_TYPES.get(item_type)
        scope = ("RETIREMENT" if retirement else "LIABILITY" if kind == "liability"
                 else "HOUSING" if item_type == "housing_fund" else "REGISTERED_ASSET")
        semantics = (retirement[1] if retirement else
                     "registered_liability_amount" if kind == "liability" else "registered_account_value")
        bank = item.get("bank_balance") or {}
        if (item_type == "pension_insurance" and bank.get("scope") == "PENSION_PREMIUM"
                and bank.get("amount_semantics") == "cumulative_paid_premium"):
            semantics = "cumulative_paid_premium"
            limitations = ["INSURANCE_CASH_VALUE_UNKNOWN"]
        else:
            limitations = list(retirement[2]) if retirement else []
        if kind == "liability" and bank.get("scope") == "LOAN_ESTIMATE":
            limitations.append("INSTALLMENT_PRINCIPAL_ASSUMPTION")
        if witness and eligible:
            limitations.append("UNCHANGED_REGISTRATION_OBSERVED_BEFORE_BOUNDARY")
        if (eligible and item.get("id") in BANK_ITEMS["HSBC_ONE"] and item.get("currency") == "MULTI"
                and deposit_components(item, cutoff)):
            values["cny_value"] = _decimal(item["current_value"])
            limitations.append("COMPONENT_FX_REFERENCE_ONLY")
        if _instant(recorded) is None and recorded:
            limitations.append("REGISTERED_UPDATE_TIMEZONE_UNVERIFIED")
        if item.get("already_investment_accounted"):
            limitations.append("REGISTERED_AMOUNT_ALREADY_ACCOUNTED")
        if semantics == "unknown":
            values["cny_value"] = None
        if values["cny_value"] is None:
            limitations.append("BOUNDARY_VALUE_UNVERIFIED")
        entries.append({
            "source_ref": values["component_ref"], "scope": scope, "item_type": item_type,
            "amount_semantics": semantics, "source_type": item.get("source_type"),
            "included_in_core_wealth": bool(item.get("included_in_net_worth")) and not retirement,
            "already_investment_accounted": bool(item.get("already_investment_accounted")),
            "currency": values["currency"], "registered_native_amount": _decimal(item.get("original_value")),
            "registered_cny_amount": _decimal(item.get("current_value")),
            "effective_at": effective, "recorded_at_raw": recorded, "observed_at_raw": reviewed,
            "recorded_at_utc": _instant(recorded).isoformat() if _instant(recorded) else None,
            "fx_quote_to_cny": values["fx_quote_to_cny"],
            "boundary_cny_amount": values["cny_value"],
            "boundary_quality": "ESTIMATE" if values["cny_value"] is not None else "UNKNOWN",
            "issues": sorted(set(limitations)),
        })
    return {"status": "PARTIAL", "items": sorted(entries, key=lambda item: item["source_ref"]),
            "financing_coverage": "UNKNOWN", "settlement_coverage": "UNKNOWN", "in_transit_coverage": "UNKNOWN"}


def _retain_annual_observation(database, contract_path, portfolio_id, day, view):
    """Publish a single retained U1 and the first annual revision atomically."""

    captured = _instant(view.get("captured_at"))
    if (day != ANNUAL_BOUNDARY_DAY or view.get("portfolio_id") != portfolio_id
            or view.get("state") != "ready" or captured is None or not pending_window(day, captured)):
        raise ValueError("DAILY_STATE_ANNUAL_SOURCE_INVALID")
    with closing(writer_connection(database, contract_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if verify(database, contract_path, connection=conn)["portfolio_id"] != portfolio_id:
            raise ValueError("DAILY_STATE_PORTFOLIO_MISMATCH")
        verify_schema(conn)
        if existing := read_boundary(conn, portfolio_id, day):
            return "UNCHANGED", existing["revision"]
        from backend.services.wealth_service import freeze_investable_scope

        view = bind_registration_observation(conn, view, day)
        view = {**view, "annual_registered_wealth": _annual_registered_wealth(view, day)}
        view, encoded = _write_annual_view(conn, portfolio_id, day, view, 1, freeze_investable_scope)
        ref = view["snapshot_id"]
        payload = project(day, view, source_ref=ref, source_hash=hashlib.sha256(encoded.encode()).hexdigest())
        payload["reference"].update(wealth_binding=ANNUAL_BINDING, wealth_revision="1")
        _insert_revision(conn, portfolio_id, payload, 1, "DAILY_CAPTURE")
    return "PUBLISHED", 1


def _write_annual_view(conn, portfolio_id, day, view, revision, bind_scope):
    cursor = conn.execute("""INSERT INTO wealth_snapshots
        (portfolio_id, recorded_at, analysis_request_id, total_assets, total_liabilities,
         net_worth, investment_assets, investment_profit_loss, non_investment_assets,
         pension_benefit_value) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (portfolio_id, _sql_time(_instant(view["captured_at"])), f"@annual:{day.isoformat()}:{revision}",
         *(view["totals"][key] for key in WEALTH_TOTALS)))
    ref = f"asset-view:v1:{cursor.lastrowid}"
    view = {**view, "snapshot_id": ref, "annual_wealth_boundary": {
        "binding": ANNUAL_BINDING, "business_date": day.isoformat(), "revision": revision,
        "boundary_at_utc": boundary(day).isoformat(),
    }}
    bind_scope(view)
    encoded = asset_views.dumps(view)
    conn.execute("UPDATE wealth_snapshots SET payload_json=? WHERE id=?", (encoded, cursor.lastrowid))
    return view, encoded


def _wealth_amendments(previous, candidate, excluded_refs):
    prior = {item["source_ref"]: item for item in previous["items"]}
    replacements = {}
    for item in candidate["items"]:
        ref = item["source_ref"]
        original = prior.get(ref)
        if (ref in excluded_refs or item["boundary_quality"] == "UNKNOWN"
                or (not original and not item.get("reviewed_source_sha256"))
                or (original and original["boundary_cny_amount"] == item["boundary_cny_amount"])):
            continue
        identity = ("scope", "item_type", "currency", "amount_semantics", "included_in_core_wealth")
        if original is None or all(item[field] == original[field] for field in identity):
            replacements[ref] = item
    return replacements


def _reviewed_wealth(wealth, proof, portfolio_id, source_ref, digest, day, at):
    """Adopt exact, separately reviewed CNY source facts, never a backdated edit."""
    if proof is None:
        return wealth
    items = {item["source_ref"]: item for item in wealth["items"]}
    if (proof.get("portfolio_id") != portfolio_id or proof.get("business_date") != day.isoformat()
            or proof.get("u1_ref") != source_ref or proof.get("u1_payload_sha256") != digest):
        raise ValueError("ANNUAL_WEALTH_REVIEW_INVALID")
    cutoff = boundary(day)
    for review in proof["items"]:
        item = items.get(review["source_ref"])
        effective, observed = _instant(review.get("effective_at")), _instant(review.get("observed_at"))
        if (not item or item["currency"] != "CNY" or item["already_investment_accounted"]
                or item["amount_semantics"] == "unknown" or effective is None or observed is None
                or not cutoff - timedelta(days=1) <= effective <= cutoff or not effective <= observed <= at
                or _decimal(review["amount_cny"]) is None
                or _decimal(review["amount_cny"]) != item["registered_cny_amount"]):
            raise ValueError("ANNUAL_WEALTH_REVIEW_INVALID")
        item.update(boundary_cny_amount=item["registered_cny_amount"], boundary_quality="ESTIMATE",
                    source_effective_at=effective.isoformat(), source_observed_at=observed.isoformat(),
                    reviewed_source_sha256=review["source_sha256"],
                    issues=[issue for issue in item["issues"] if issue != "BOUNDARY_VALUE_UNVERIFIED"])
    return wealth



def _retain_bound_wealth_revision(database, contract_path, portfolio_id, snapshot_id,
                                  digest, at, expected_revision, dry_run, *, investment, wealth_review):
    day = ANNUAL_BOUNDARY_DAY
    with closing(writer_connection(database, contract_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if verify(database, contract_path, connection=conn)["portfolio_id"] != portfolio_id:
            raise ValueError("DAILY_STATE_PORTFOLIO_MISMATCH")
        verify_schema(conn)
        current = read_boundary(conn, portfolio_id, day)
        if not current or current["revision"] != expected_revision:
            return "REVISION_CONFLICT", current["revision"] if current else None
        payload = current["payload"]
        reference = payload["reference"]
        if reference.get("wealth_binding") != ANNUAL_BINDING:
            raise ValueError("DAILY_STATE_RECORD_INVALID")
        candidate = _annual_source_view(conn, portfolio_id, snapshot_id, digest, at)
        row = conn.execute("SELECT payload_json FROM wealth_snapshots WHERE id=? AND portfolio_id=?",
                           (asset_views.snapshot_number(reference["u1_ref"]), portfolio_id)).fetchone()
        original = asset_views.decode(row[0])
        wealth = original["annual_registered_wealth"]
        if investment:
            if wealth_review is not None:
                raise ValueError("ANNUAL_WEALTH_REVIEW_INVALID")
            proposed = project(day, candidate, source_ref=candidate["snapshot_id"], source_hash=digest)
            if not (_qualifies_annual_restatement(payload, proposed) and
                    _preserves_annual_inventory(payload, proposed)):
                return "NO_BETTER_BOUNDARY_EVIDENCE", expected_revision
            if dry_run:
                return "WOULD_APPEND_REVISION", expected_revision
            banks = {f"wealth:{item_id}" for item_ids in BANK_ITEMS.values() for item_id in item_ids}
            items = [item for item in wealth["items"] if item["source_ref"] not in banks]
            items.extend(item for item in _annual_registered_wealth(candidate, day)["items"]
                         if item["source_ref"] in banks)
            amended = {**candidate, "annual_registered_wealth": {**wealth, "items": items},
                       "annual_investment_amendment": {"source_ref": candidate["snapshot_id"],
                                                       "source_sha256": digest}}
            return _publish_bound_revision(conn, portfolio_id, day, current, amended, proposed)
        excluded = {item["component_ref"] for source in payload["sources"] for account in source["accounts"]
                    for item in account["components"]}
        excluded.update(f"wealth:{item_id}" for item_ids in BANK_ITEMS.values() for item_id in item_ids)
        candidates = _reviewed_wealth(_annual_registered_wealth(candidate, day), wealth_review,
                                      portfolio_id, candidate["snapshot_id"], digest, day, at)
        updates = _wealth_amendments(wealth, candidates, excluded)
        if not updates:
            return "NO_BETTER_BOUNDARY_EVIDENCE", expected_revision
        if dry_run:
            return "WOULD_APPEND_REVISION", expected_revision
        amendment = {"u1_ref": candidate["snapshot_id"], "u1_payload_sha256": digest,
                     "captured_at": candidate["captured_at"]}
        adopted = {item["source_ref"]: item for item in wealth["items"]}
        adopted.update({key: {**item, "amendment_source": amendment} for key, item in updates.items()})
        revised = {**original, "annual_registered_wealth": {**wealth, "items": list(adopted.values())}}
        return _publish_bound_revision(conn, portfolio_id, day, current, revised)


def _publish_bound_revision(conn, portfolio_id, day, current, view, investment_projection=None):
    def keep_scope(view):
        internal = view.get("internal", {})
        scope = internal.get("registered_bank_scope")
        if scope is not None:
            view["internal"] = {**internal, "registered_bank_scope": {**scope, "snapshot_id": view["snapshot_id"]}}

    previous = current["revision"]
    revision = previous + 1
    view, encoded = _write_annual_view(conn, portfolio_id, day, view, revision, keep_scope)
    payload = investment_projection or current["payload"]
    reference = {**payload["reference"], "u1_ref": view["snapshot_id"], "wealth_binding": ANNUAL_BINDING,
                 "u1_payload_sha256": hashlib.sha256(encoded.encode()).hexdigest(), "wealth_revision": str(revision)}
    if investment_projection is None:
        reference.update(
            investment_anchor_sha256=reference.get("investment_anchor_sha256", current["evidence_sha256"]),
            investment_anchor_revision=reference.get("investment_anchor_revision", str(previous)),
        )
    payload = {**payload, "previous_revision": previous, "reference": reference}
    verify_annual_binding(conn, portfolio_id, revision, payload)
    _insert_revision(conn, portfolio_id, payload, revision, "LATE_BOUNDARY_EVIDENCE")
    return "PUBLISHED", revision


def _current_observation(database, contract_path, portfolio_id, day, *, capture=None):
    from backend.services.wealth_service import freeze_investable_scope

    view = (capture or _capture_observation)(database, contract_path, portfolio_id)
    view["snapshot_id"] = "current-observation"
    freeze_investable_scope(view)
    return project(day, view)


def _gate_path(contract_path):
    return Path(contract_path).with_name("daily-asset-state-enabled.json")


def enabled(database, contract_path):
    path = _gate_path(contract_path)
    if not path.exists() and not path.is_symlink():
        return False
    config = json.loads(private_file(path, 0o600).read_text())
    with _reader(database, contract_path) as (conn, portfolio_id):
        verify_schema(conn)
        opening = conn.execute(f"""SELECT evidence_sha256 FROM {TABLE}
            WHERE portfolio_id=? AND business_date=? AND revision=1 AND revision_reason='PO_APPROVED_U1_100'""",
            (portfolio_id, OPENING_DAY.isoformat())).fetchone()
        return opening is not None and config == {"portfolio_id": portfolio_id, "opening_evidence_sha256": opening[0]}


def _coverage_score(payload):
    return sum((item["quantity"] is not None) + (item["cny_value"] is not None)
               for source in payload["sources"] for account in source["accounts"] for item in account["components"])


def _annual_facts(payload):
    return {(source["source"], account["account_ref"], item["component_ref"], field): item[field]
            for source in payload["sources"] for account in source["accounts"]
            for item in account["components"] for field in ("quantity", "cny_value")
            if item[field] is not None}


def _preserves_annual_inventory(previous, candidate):
    return _annual_facts(previous).keys() <= _annual_facts(candidate).keys()


def _qualifies_annual_restatement(previous, candidate):
    def owners(payload):
        return {(source["source"], account["account_ref"]) for source in payload["sources"]
                for account in source["accounts"]}

    if (candidate["status"] == "UNKNOWN" or candidate["scope_revision"] != previous["scope_revision"]
            or candidate["boundary_at_utc"] != previous["boundary_at_utc"]
            or _instant(candidate["captured_at_utc"]) < _instant(previous["captured_at_utc"])
            or not owners(previous) <= owners(candidate)):
        return False
    # A newer observation clock by itself must not revise a closed period.
    return _annual_facts(previous) != _annual_facts(candidate)


def _improves_boundary(existing, payload):
    if not payload or existing["status"] == "COMPLETE" or payload["status"] == "UNKNOWN":
        return False
    previous = existing["payload"]
    return (_coverage_score(payload) >= _coverage_score(previous)
            and (not previous["reference"].get("u1_ref")
                 or payload["captured_at_utc"] > previous["captured_at_utc"]))


def run_retention(database, contract_path, *, at=None, wealth_report_capture=None):
    if wealth_report_capture is None:
        return _run_retention(database, contract_path, at=at)
    at = at or datetime.now(timezone.utc)
    today = at.astimezone(BJT).date()
    with ExitStack() as frozen:
        observation = None

        def capture(db, contract, portfolio_id):
            nonlocal observation
            path, view = frozen.enter_context(_frozen_observation(db, contract, portfolio_id))
            observation = (path, portfolio_id, view)
            return deepcopy(view)

        outcomes = _run_retention(database, contract_path, at=at, capture=capture)
        try:
            if today <= OPENING_DAY or not pending_window(today, at):
                return outcomes
            needs_capture = getattr(wealth_report_capture, "needs_capture", None)
            if needs_capture is not None and not needs_capture(today):
                return outcomes
            if observation is None:
                # Reuse the same job/window when investment already has its day's record.
                # A new observation here must not be attributed to the existing B-1/U1.
                if not enabled(database, contract_path):
                    return outcomes
                with _reader(database, contract_path) as (_, portfolio_id):
                    pass
                capture(database, contract_path, portfolio_id)
            path, portfolio_id, view = observation
            captured = _instant(view.get("captured_at"))
            if (view.get("portfolio_id") != portfolio_id or view.get("state") != "ready"
                    or captured is None or not pending_window(today, captured)):
                return outcomes
            annual_u1 = None
            if today == ANNUAL_BOUNDARY_DAY and (today.isoformat(), "PUBLISHED") in outcomes:
                with _reader(database, contract_path) as (conn, _):
                    annual = read_boundary(conn, portfolio_id, today, revision=1)
                reference = annual["payload"]["reference"]
                if reference.get("wealth_binding") == ANNUAL_BINDING:
                    annual_u1 = {k: reference[k] for k in ("u1_ref", "u1_payload_sha256")}
            from backend.services.asset_analysis import worker_call

            try:
                retirement = worker_call(path, portfolio_id, "get_retirement_overview", {}, frozen=True)
            except Exception as error:
                LOG.warning("Daily wealth retirement projection failed: %s", type(error).__name__)
                retirement = {"status": "unavailable", "issues": ["RETIREMENT_OBSERVATION_UNAVAILABLE"]}
            report_view = {**view, "views": {**view["views"], "get_retirement_overview": retirement}}
            if annual_u1 is not None:
                report_view["daily_wealth_annual_u1"] = annual_u1
            wealth_report_capture(database, contract_path, today, report_view)
        except Exception as error:
            LOG.warning("Daily wealth report capture failed: %s", type(error).__name__)
    return outcomes


def _run_retention(database, contract_path, *, at=None, capture=None):
    if not enabled(database, contract_path):
        return []
    at = at or datetime.now(timezone.utc)
    today = at.astimezone(BJT).date()
    outcomes = []
    days = [today - timedelta(days=offset) for offset in (2, 1, 0)]
    # Keep an unrelated prior-day recovery from blocking the annual capture.
    if today == ANNUAL_BOUNDARY_DAY:
        days.insert(0, days.pop())
    for day in days:
        if day <= OPENING_DAY or at < boundary(day) + timedelta(minutes=10):
            continue
        existing = read_latest(database, contract_path, day)
        if day == ANNUAL_BOUNDARY_DAY and existing is None:
            if pending_window(day, at):
                with _reader(database, contract_path) as (_, portfolio_id):
                    pass
                view = (capture or _capture_observation)(database, contract_path, portfolio_id)
                result, _ = _retain_annual_observation(database, contract_path, portfolio_id, day, view)
            else:
                result = "NO_ANNUAL_BOUNDARY_EVIDENCE"
            outcomes.append((day.isoformat(), result))
            continue
        if existing and existing["payload"]["reference"].get("wealth_binding") == ANNUAL_BINDING:
            continue
        with _reader(database, contract_path) as (conn, portfolio_id):
            payload = _snapshot(conn, portfolio_id, day)
        if existing:
            if not _improves_boundary(existing, payload):
                continue
            if day == ANNUAL_BOUNDARY_DAY and not _preserves_annual_inventory(existing["payload"], payload):
                continue
        elif pending_window(day, at):
            try:
                current = (_current_observation(database, contract_path, portfolio_id, day, capture=capture)
                           if capture else _current_observation(database, contract_path, portfolio_id, day))
            except (OSError, TimeoutExpired):
                if payload is None:
                    raise
            else:
                if payload is None or _coverage_score(current) > _coverage_score(payload):
                    payload = current
        if payload is None:
            outcomes.append((day.isoformat(), "NO_BOUNDARY_EVIDENCE"))
            continue
        result, _ = publish(database, contract_path, portfolio_id, payload,
                            expected_revision=existing["revision"] if existing else 0,
                            reason="LATE_BOUNDARY_EVIDENCE" if existing else "DAILY_CAPTURE")
        outcomes.append((day.isoformat(), result))
    return outcomes


def pending_window(day, at):
    # A misfire well after midnight may use a pre-boundary U1 but never
    # extrapolates using that later day's live current state.
    return boundary(day) + timedelta(minutes=10) <= at < boundary(day) + timedelta(hours=1)


def register_scheduler(scheduler, database, contract_path, *, wealth_report_capture=None):
    """Only the existing Backend scheduler invokes this job."""
    if not contract_path:
        return
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.combining import OrTrigger

    def run():
        if recover := getattr(wealth_report_capture, "recover", None):
            try:
                recover()
            except Exception as error:
                LOG.warning("Daily wealth report recovery failed: %s", type(error).__name__)
        for attempt in range(2):
            try:
                outcomes = (run_retention(database, contract_path, wealth_report_capture=wealth_report_capture)
                            if wealth_report_capture is not None else run_retention(database, contract_path))
                for day, outcome in outcomes:
                    LOG.info("Daily asset state %s %s", day, outcome)
                return
            except (sqlite3.OperationalError, TimeoutExpired) as error:
                transient = isinstance(error, TimeoutExpired) or getattr(error, "sqlite_errorcode", None) in {
                    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                if attempt == 0 and transient:
                    LOG.warning("Daily asset state temporary failure, retrying once")
                    sleep(5)
                    continue
                LOG.error("Daily asset state attempt failed: %s", type(error).__name__)
                return
            except (ValueError, OSError, sqlite3.Error, RuntimeError) as error:
                LOG.error("Daily asset state attempt failed: %s", type(error).__name__)
                return

    def execute():
        local = datetime.now(BJT)
        if local.date() == ANNUAL_BOUNDARY_DAY and local.hour == 0 and local.minute > 10:
            try:
                if enabled(database, contract_path) and read_latest(database, contract_path, local.date()):
                    return
            except Exception as error:
                LOG.warning("Annual presence check failed: %s", type(error).__name__)
                return
        run()

    # Retry a failed shared annual capture in its original evidence window.
    # No second job, extra version, or synthetic baseline after 01:00.
    trigger = OrTrigger([
        CronTrigger(hour=0, minute=10, timezone=BJT),
        CronTrigger(year=ANNUAL_BOUNDARY_DAY.year, month=ANNUAL_BOUNDARY_DAY.month,
                    day=ANNUAL_BOUNDARY_DAY.day, hour=0, minute="20,40,53", timezone=BJT),
    ])
    scheduler.add_job(execute, trigger, id=JOB_ID,
                      replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=2700)
    # Check recent missing days on an enabled Backend restart.
    if _gate_path(contract_path).exists():
        scheduler.modify_job(JOB_ID, next_run_time=datetime.now(timezone.utc))
