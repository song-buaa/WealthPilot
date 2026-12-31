"""Bounded trigger evidence from two complete IBKR observations and known executions."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

from backend.services.portfolio_history.models import HistoryEvent
from backend.services.portfolio_history.sources import MAX_EVENTS
from services.broker_sync.models import PositionSnapshot
from services.broker_sync.repository import context
from services.broker_sync.snowball.flex_history import FlexHistory


def observation(rows, account, end, *, stored):
    """Return observation bracket and stable securities; an empty account is explicit."""
    if not rows or not end:
        return None
    if any(row.broker != "snowball" or row.account_id != account for row in rows):
        return None
    start = min(row.snapshot_time for row in rows)
    start = start.astimezone(timezone.utc) if start.tzinfo else start.replace(tzinfo=timezone.utc)
    try:
        end = datetime.fromisoformat(end)
    except (TypeError, ValueError):
        return None
    if end.tzinfo is None or end < start or end - start > timedelta(minutes=2):
        return None
    inventory = {}
    for row in rows:
        if row.broker_security_type == "CASH":
            continue
        raw = json.loads(row.raw_data_json) if stored else row.raw_data
        conid = str((raw or {}).get("con_id") or "")
        if (not conid.isascii() or not conid.isdecimal() or int(conid) <= 0
                or row.broker_security_type not in {"STK", "ETF"}):
            return None
        key = "conid:" + str(int(conid))
        if key in inventory:
            return None
        inventory[key] = (row.symbol, row.currency, row.broker_security_type, Decimal(row.quantity))
    return start, end, inventory


def execution_deltas(events, lower, upper, before, after, keys):
    """Deduplicate the same full Execution ID; do not guess across an observation edge."""
    seen, deltas, ambiguous = {}, dict.fromkeys(keys, Decimal(0)), set()
    for event in events:
        key = event.get("instrument_key")
        if event.get("kind") != "EXECUTION" or key not in keys:
            continue
        instant = datetime.fromisoformat(event["executed_at"])
        if not lower <= instant <= upper:
            continue
        if not before < instant < after or event["side"] not in {"BUY", "SELL"}:
            ambiguous.add(key)
            continue
        qty = Decimal(event["quantity"])
        identity = (key, instant, event["side"], qty, event["currency"], Decimal(event["price"]))
        prior = seen.get(event["external_id"])
        if prior:
            if prior != identity:
                ambiguous.update((key, prior[0]))
            continue
        seen[event["external_id"]] = identity
        deltas[key] += qty if event["side"] == "BUY" else -qty
    return deltas, ambiguous


def confirmation_gap(session, baseline, positions, gateway, flex, zone):
    if baseline is None:
        return None, "IBKR_CONFIRMATION_BASELINE_UNKNOWN"
    meta = context(baseline)
    if meta.get("source") != "ibkr_account_download" or meta.get("complete") is not True:
        return None, "IBKR_CONFIRMATION_BASELINE_UNKNOWN"
    previous = observation(session.query(PositionSnapshot).filter_by(run_id=baseline.id).all(),
                           baseline.account_id, (meta.get("history_query") or {}).get("started_at"), stored=True)
    current = observation(positions, baseline.account_id, gateway.receipt.get("started_at"), stored=False)
    if previous is None or current is None:
        return None, "IBKR_CONFIRMATION_BASELINE_UNKNOWN"
    lower, before, old = previous
    after, upper, new = current
    if not before < after or upper - lower > timedelta(hours=36):
        return None, "IBKR_CONFIRMATION_WINDOW_UNKNOWN"

    # Continuing instruments require stable listing identity. New listings
    # also need an independently observed buy before looking for a shortfall.
    changes = {key: new[key][3] - old[key][3] for key in old.keys() & new.keys()
               if old[key][:3] == new[key][:3] and old[key][3] != new[key][3]}
    unknown_inventory = old.keys() != new.keys() or any(old[k][:3] != new[k][:3] for k in old.keys() & new.keys())
    # An additional listing alone proves nothing. Include it in the
    # same-account read only to check a visible, independently timed fill.
    additions = new.keys() - old.keys()
    if not changes and not additions:
        reason = "IBKR_CONFIRMATION_INVENTORY_CHANGE_UNKNOWN" if unknown_inventory else "IBKR_CONFIRMATION_NO_QUANTITY_CHANGE"
        return None, reason
    correction = "HISTORY_CORRECTION_REQUIRES_REVIEW"
    if ("CORPORATE_ACTIONS_UNSUPPORTED" in flex.metadata.get("issues", [])
            or any(source.receipt.get("reason_code") == correction for source in (gateway, flex))):
        return None, "IBKR_CONFIRMATION_NON_TRADE_CHANGE_UNKNOWN"
    durable = session.query(HistoryEvent.payload_json).filter_by(portfolio_id=baseline.portfolio_id,
        broker="ibkr", account_id=baseline.account_id, kind="EXECUTION").filter(
        HistoryEvent.instrument_key.in_(changes.keys() | additions),
        HistoryEvent.executed_at >= lower.isoformat(), HistoryEvent.executed_at <= upper.isoformat()
    ).limit(MAX_EVENTS + 1).all()
    if len(durable) > MAX_EVENTS:
        return None, "IBKR_CONFIRMATION_HISTORY_LIMIT"
    events = [json.loads(row[0]) for row in durable] + gateway.events + flex.events
    for key in additions:
        if (new[key][3] <= 0 or any(old[k][0] == new[key][0] for k in old)
                or any(new[k][0] == new[key][0] for k in new if k != key)):
            continue
        if any(e.get("instrument_key") == key and e.get("kind") == "EXECUTION"
               and e.get("side") == "BUY" and e.get("symbol") == new[key][0]
               and before < datetime.fromisoformat(e["executed_at"]) < after
               for e in events):
            changes[key] = new[key][3]
    if not changes:
        return None, "IBKR_CONFIRMATION_INVENTORY_CHANGE_UNKNOWN"
    # A mismatched source currency cannot explain a quantity change.
    inconsistent = {e["instrument_key"] for e in events if e["instrument_key"] in changes
                    and e["currency"] != new[e["instrument_key"]][1]}
    deltas, ambiguous = execution_deltas(events, lower, upper, before, after, changes)
    gaps = {k for k, qty in changes.items() if qty != deltas[k] and k not in ambiguous | inconsistent}
    if not gaps:
        reason = "IBKR_CONFIRMATION_RECONCILIATION_UNKNOWN" if ambiguous or inconsistent or unknown_inventory else "IBKR_CONFIRMATION_DELTA_EXPLAINED"
        return None, reason
    # APP position observation time only bounds the possible interval; it
    # never substitutes for IBKR execution time or proves a trade occurred.
    watermark = FlexHistory.activity_watermark(session, baseline)
    thru = flex.receipt.get("report_through") if flex.coverage else None
    thru_dates = [date.fromisoformat(day) for day in (thru, (watermark or {}).get("through")) if day]
    if not thru_dates:
        return None, "IBKR_CONFIRMATION_ACTIVITY_WATERMARK_UNKNOWN"
    first, last = lower.astimezone(zone).date(), upper.astimezone(zone).date()
    if last <= max(thru_dates):
        return None, "IBKR_CONFIRMATION_ACTIVITY_ALREADY_COVERS_DATE"
    # A quantity delta cannot be attributed to one execution date when multiple
    # uncovered dates remain. The scheduled Activity path can recover later.
    if max(first, max(thru_dates) + timedelta(days=1)) != last:
        return None, "IBKR_CONFIRMATION_TRADE_DATE_UNKNOWN"
    return last, "IBKR_CONFIRMATION_UNEXPLAINED_RECENT_DELTA"
