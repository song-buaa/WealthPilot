"""Display-only valuations from the successful run pinned by a frozen boundary."""
from collections import Counter
from datetime import datetime, time, timezone
from decimal import Decimal, localcontext
import re

from .daily_state import BROKERS


def _utc(value):
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime.max.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc) if at.tzinfo else at.replace(tzinfo=timezone.utc)


def observations(session, raw, inputs, zone):
    # Keep these outside the proof, quantity bridge, and all gain calculations.
    values = {}
    for side in ("opening_boundary", "closing_boundary"):
        boundary = getattr(inputs, side)
        if not boundary:
            continue
        cutoff = datetime.combine(boundary.payload.business_date, time.min, zone)
        pinned = {(s["source"], a["account_ref"]): a for s in raw[side]["payload"]["sources"]
                  for a in s["accounts"]}
        owners = Counter(a.get("source_ref") for a in pinned.values())
        for group in boundary.payload.sources:
            for account in group.accounts:
                ref = account.account_ref
                pin = pinned[group.source, ref]
                match = re.fullmatch(r"position-sync-run:([0-9]{1,18})", pin.get("source_ref") or "")
                if (not match or owners[pin["source_ref"]] != 1 or not pin.get("account_synced_at")
                        or account.coverage == "COMPLETE"):
                    continue
                rows = session.connection().exec_driver_sql("""
                    SELECT r.broker, r.finished_at, r.position_count, p.snapshot_time, p.symbol,
                           p.currency, p.quantity, p.current_price, p.vehicle_type
                    FROM position_snapshot_runs r JOIN position_snapshots p
                      ON p.run_id=r.id AND p.account_id=r.account_id AND p.broker=r.broker
                    WHERE r.portfolio_id=? AND r.id=? AND r.status='success'
                """, (inputs.portfolio_id, int(match[1]))).all()
                if not rows or len(rows) != rows[0].position_count or BROKERS.get(rows[0].broker) != group.source:
                    continue
                finished = _utc(rows[0].finished_at)
                if finished >= cutoff or finished != _utc(pin["account_synced_at"]):
                    continue
                keys = Counter((c.kind, c.instrument_ref, c.currency) for c in account.components)
                for item in account.components:
                    if (item.source_ref != pin["source_ref"] or item.included_in_component_ref
                            or keys[item.kind, item.instrument_ref, item.currency] != 1
                            or not item.currency or (item.price_at and _utc(item.price_at) >= cutoff)
                            or (item.effective_at and _utc(item.effective_at) >= cutoff)
                            or item.kind not in ("SECURITY", "CASH") or item.multiplier not in (None, 1)):
                        continue
                    cash = item.kind == "CASH"
                    matches = [r for r in rows if r.currency == item.currency and
                               (r.vehicle_type == "CASH" if cash else
                                r.symbol == item.instrument_ref and r.vehicle_type in
                                ("COMMON_STOCK", "ADR", "ETF", "CRYPTO"))]
                    if len(matches) != 1 or _utc(matches[0].snapshot_time) > finished:
                        continue
                    row = matches[0]
                    quantity = Decimal(str(row.quantity))
                    price = Decimal(1) if cash else Decimal(str(row.current_price))
                    if (not price.is_finite() or not quantity.is_finite() or price <= 0
                            or item.quantity not in (None, quantity)
                            or (not cash and (quantity <= 0 or item.price_basis == "BROKER_CNY_VALUE_PER_UNIT"))):
                        continue
                    fx = item.fx_quote_to_cny
                    if item.currency != "CNY" and (not fx or not fx.rate or fx.rate <= 0 or
                            (fx.quality or "").upper() in {"UNKNOWN", "UNAVAILABLE"} or
                            not fx.rate_date or _utc(fx.rate_date).date() >= cutoff.date() or
                            (fx.fetched_at and _utc(fx.fetched_at) >= cutoff)):
                        continue
                    rate = Decimal(1) if item.currency == "CNY" else fx.rate
                    with localcontext() as ctx:
                        ctx.prec = 60
                        values[side, ref, item.component_ref] = (
                            quantity * price * rate, item.source_ref, str(row.snapshot_time), str(quantity), str(price))
    return values
