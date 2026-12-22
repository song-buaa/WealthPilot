"""Decision-only observations pinned to the existing daily asset freeze."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import json

from services.broker_sync.models import PositionSnapshotRun
from .daily_state import BROKERS, _instant
from .weekly_assets import AssetMark, _number
from .weekly_returns import DAY, INVALID, boundary, inventory, utc


@dataclass(frozen=True)
class BrokerObservation:
    mark: AssetMark
    run_id: int
    cash: dict
    positions: dict
    observed_at: str
    net_value_certified: bool


def broker_observation(session, pid, source, owner, record, day):
    """Reuse the specific successful account run named by the retained boundary.

    An observation with signed broker cash and security market values is useful
    even when native valuation clocks/settlement are incomplete. It is a
    partial asset reference until a same-read native net value is retained.
    """
    if source not in ("IBKR", "TIGER") or not record:
        return None
    native, book = owner
    cutoff = boundary(day)
    try:
        group, = [g for g in record["payload"]["sources"] if g["source"] == source]
        account, = group["accounts"]
        if account["account_ref"] != book.account_ref or account["source_coverage"] != "COMPLETE":
            return None
        prefix, _, identifier = account["source_ref"].rpartition(":")
        if prefix != "position-sync-run" or not identifier.isdecimal():
            return None
        run = session.query(PositionSnapshotRun).filter_by(
            id=int(identifier), portfolio_id=pid, account_id=native, status="success").one_or_none()
        if (run is None or BROKERS.get(run.broker) != source or run.finished_at is None
                or not utc(day)-timedelta(hours=36) <= run.finished_at < utc(day)):
            return None
        data = json.loads(run.context_json)
        if (data.get("complete") is not True or data.get("source") !=
                ("ibkr_account_download" if source == "IBKR" else "tiger_api")):
            return None
        rows = inventory(session, run)
        if len(rows) != run.position_count or not rows:
            return None
        cash, positions, categories = {}, {}, defaultdict(Decimal)
        quotes = data["fx"]
        for item in rows:
            ccy = item.currency
            quote = quotes[ccy]
            rate = _number(quote["rate"])
            fetched = _instant(quote["fetched_at"])
            if (rate <= 0 or fetched is None or fetched >= cutoff
                    or quote.get("quality") not in {"current", "stale"}):
                return None
            rate_day = date.fromisoformat(quote["rate_date"])
            if not day-7*DAY <= rate_day < day:
                return None
            quantity, value = _number(item.quantity), _number(item.market_value)
            if item.broker_security_type == "CASH":
                if ccy in cash or ccy == "BASE" or value != quantity:
                    return None
                cash[ccy] = quantity
                category = "CASH"
            else:
                price = _number(item.current_price)
                if (item.symbol in positions or quantity < 0 or price <= 0
                        or item.vehicle_type not in {"COMMON_STOCK", "ETF", "FUND", "BOND"}
                        or abs(quantity*price-value) > max(Decimal("0.01"), abs(value)*Decimal("0.001"))):
                    return None
                positions[item.symbol] = quantity
                category = item.economic_asset_class or "UNCLASSIFIED"
            categories[category] += value*rate
        if not cash:
            return None
        amount = sum(categories.values(), Decimal(0))
        native_nav = data.get("native_net_liquidation")
        certified = False
        if native_nav:
            ccy = native_nav["currency"]
            observed = _instant(native_nav["observed_at"])
            expected = ("ACCOUNT", "IBKR_ACCOUNT_DOWNLOAD_NET_LIQUIDATION") if source == "IBKR" else (
                "SEC_FUND", "TIGER_PRIME_SEGMENT_NET_LIQUIDATION")
            effective = _instant(native_nav.get("effective_at"))
            if (native_nav.get("account_bound") is not True
                    or (native_nav.get("scope"), native_nav.get("source")) != expected
                    or observed is None or not cutoff-timedelta(hours=36) <= observed < cutoff
                    or (effective is not None and not cutoff-timedelta(hours=36) <= effective <= observed)
                    or ccy not in quotes):
                return None
            amount = _number(native_nav["amount"])*_number(quotes[ccy]["rate"])
            certified = True
        msg = (f"日界冻结绑定 Run {run.id}，观察完成 {run.finished_at:%Y-%m-%d %H:%M:%S} UTC；"
               + ("同次账户净资产（原币折算）" if certified else
                  "证券市值加各币种有符号现金，融资/应计/结算未完全核验；参考估算"))
        return BrokerObservation(
            AssetMark(amount, msg, dict(categories), certified,
                      (record["evidence_sha256"], f"Run {run.id}")),
            run.id, cash, positions, run.finished_at.isoformat(), certified)
    except INVALID:
        return None


def unchanged_ibkr_row(period, book, first, last, events):
    """Conservative no-material-flow estimate from independent NAV and daily facts.

    Gateway execution emptiness is insufficient. The daily provider observations
    must cover both New York dates overlapping the BJT account observations and
    report zero net principal; the signed cash and quantities must also agree.
    """
    from zoneinfo import ZoneInfo
    from datetime import datetime, timezone
    from .weekly_returns import Row
    if (not first or not last or first.run_id == last.run_id
            or not first.net_value_certified or not last.net_value_certified
            or first.cash != last.cash or first.positions != last.positions or events):
        return None
    zone = ZoneInfo("America/New_York")
    start = datetime.fromisoformat(first.observed_at).replace(tzinfo=timezone.utc).astimezone(zone).date()
    end = datetime.fromisoformat(last.observed_at).replace(tzinfo=timezone.utc).astimezone(zone).date()
    days = {r.day: r for r in book.daily if start <= r.day <= end}
    if (set(days) != {start + i*DAY for i in range((end-start).days+1)}
            or any(r.flow != 0 for r in days.values())):
        return None
    return Row("IBKR", first.mark.amount, last.mark.amount, (),
               "同日界账户净资产；签名现金/持仓不变且纽约重叠日结无净本金；条件估算",
               tuple(sorted({*first.mark.evidence_refs, *last.mark.evidence_refs,
                             *(r.sha for r in days.values())})),
               ("BROKER_NET_LIQUIDATION_BJT_OBSERVATION", "NO_NET_PRINCIPAL_REPORTED_AND_INVENTORY_CASH_UNCHANGED",
                "UNOBSERVED_OFFSETTING_MOVEMENTS_NOT_CERTIFIED"), principal_reconciled=True)
