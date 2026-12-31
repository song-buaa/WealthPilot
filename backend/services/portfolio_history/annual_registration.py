"""Pre-cut witnesses for unchanged registrations in the annual observation only."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from app import asset_views


def _manual(view):
    return view["views"]["get_manual_wealth_items"]["items"]


def _facts(row):
    # Freshness/age may change at midnight even if the registered facts did not.
    facts = {key: value for key, value in row.items() if key not in {"age_days", "freshness", "review_required"}}
    bank = facts.get("bank_balance") or {}
    if bank.get("scope") == "CMB_COMBINED":
        # A delayed pre-calibration receipt increments the audit counter only.
        # Keep the binding, registered value, reference value and quality in equality.
        facts["bank_balance"] = {k: v for k, v in bank.items() if k != "observation_count"}
    return facts


def bind_registration_observation(conn, view, day):
    """A prior, ordinary U1 proves availability. It never supplies the new balance."""
    from .daily_state import _sql_time, _matching_ready_snapshot, boundary, _instant

    cut = boundary(day)
    rows = conn.execute("""SELECT id, payload_json FROM wealth_snapshots WHERE portfolio_id=?
        AND analysis_request_id IS NOT NULL AND analysis_request_id NOT GLOB ?
        AND recorded_at>=? AND recorded_at<? ORDER BY recorded_at DESC,id DESC LIMIT 32""",
        (view["portfolio_id"], asset_views.ANNUAL_REQUEST_GLOB, _sql_time(cut-timedelta(days=1)), _sql_time(cut)))
    for row in rows:
        if not _matching_ready_snapshot(row, view["portfolio_id"], cut):
            continue
        prior = asset_views.decode(row[1])
        ref = f"asset-view:v1:{row[0]}"
        if prior.get("snapshot_id") != ref or not prior.get("internal", {}).get("database_sha256"):
            continue
        old = {item["id"]: item for item in _manual(prior)}
        current = _manual(view)
        if len(old) != len(_manual(prior)) or len({item["id"] for item in current}) != len(current):
            return view
        matched = [f"wealth:{item['id']}" for item in current
                   if item["id"] in old and _facts(item) == _facts(old[item["id"]])]
        proof = dict(u1_ref=ref, u1_payload_sha256=sha256(row[1].encode()).hexdigest(),
                     observed_at=_instant(prior["captured_at"]).isoformat(), matches=sorted(matched))
        return {**view, "internal": {**view.get("internal", {}), "annual_registration_witness": proof}}
    return view


def registration_clock(view, row, cutoff):
    """Keep the original naive stamps. Only bound the time we saw the exact fact."""
    from .daily_state import _instant, _before

    recorded, checked = row.get("updated_at"), row.get("last_verified_at")
    if _before(recorded, cutoff) and (not checked or _before(checked, cutoff)):
        return None
    witness = view.get("internal", {}).get("annual_registration_witness") or {}
    seen = _instant(witness.get("observed_at"))
    if (not seen or not cutoff-timedelta(days=1) <= seen < cutoff
            or f"wealth:{row['id']}" not in witness.get("matches", ())
            or row.get("already_investment_accounted") or not recorded or not checked or not _before(row.get("value_as_of"), cutoff)):
        return None
    for raw in (recorded, checked):
        if not isinstance(raw, str) or "T" not in raw or (_instant(raw) and _instant(raw) > seen):
            return None
        try:
            if datetime.fromisoformat(raw).date() > seen.astimezone(ZoneInfo('Asia/Shanghai')).date():
                return None
        except ValueError:
            return None
    return witness["observed_at"]


def deposit_components(item, cutoff):
    """Calibrated savings and term principal only; never apply one FX rate to MULTI."""
    from .daily_state import _before, _clocks_and_values, _instant

    bank = item.get("bank_balance") or {}
    if (item.get("currency") != "MULTI" or item.get("item_type") != "bank_cash"
            or bank.get("balance_source") != "USER_CONFIRMED_CALIBRATION"
            or not _before(bank.get("confirmed_at"), cutoff)
            or not _before(bank.get("balance_date"), cutoff)
            or bank.get("last_observed_at") and not _before(bank["last_observed_at"], cutoff)
            or bank.get("overlap")):
        return None
    parts, seen = [], set()
    try:
        for leg in bank["components"]:
            key, currency, fx = leg["ref"], leg["currency"], leg["fx"]
            rate, amount = Decimal(str(fx["rate"])), Decimal(str(leg["amount"]))
            quoted = _instant(fx["fetched_at"])
            if (not key or key in seen or currency not in {"HKD", "USD", "CNY"}
                    or not amount.is_finite() or amount < 0 or not rate.is_finite() or rate <= 0
                    or not quoted or not _before(fx["fetched_at"], cutoff) or not _before(fx["rate_date"], cutoff)
                    or fx["quality"] != "current" or not fx.get("source")
                    or leg["kind"] not in {"SAVINGS", "TIME_DEPOSIT"}
                    or leg["kind"] == "TIME_DEPOSIT" and (not leg.get("maturity_date")
                        or leg["maturity_date"] <= cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat())
                    or (rate*amount).quantize(Decimal(".01")) != Decimal(str(leg["cny_amount"]))):
                return None
            seen.add(key)
            native = dict(item, currency=currency, original_currency=currency,
                          original_value=leg["amount"], current_value=leg["cny_amount"], valuation_fx=fx)
            row = _clocks_and_values(native, cutoff, count_ok=True, manual=True,
                                     effective_at=item["value_as_of"], observed_at=item["updated_at"])
            row.update(component_ref=f"wealth:{item['id']}:{len(parts)+1}", source_ref=f"wealth:{item['id']}")
            parts.append(row)
        if parts and sum(Decimal(r["cny_value"]) for r in parts) == Decimal(str(bank["cny_total"])) == Decimal(str(item["current_value"])):
            return parts
    except (KeyError, TypeError, ValueError, InvalidOperation):
        pass
    return None
