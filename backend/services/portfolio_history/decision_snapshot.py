"""Decision-only observations pinned to the existing daily asset freeze."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

from services.broker_sync.models import PositionSnapshotRun
from .daily_state import BROKERS, _instant
from .weekly_assets import AssetMark, ComponentMark, _number
from .weekly_returns import DAY, INVALID, boundary, inventory, utc


@dataclass(frozen=True)
class BrokerObservation:
    mark: AssetMark
    run_id: int
    cash: dict
    positions: dict
    observed_at: str
    net_value_certified: bool
    near_boundary: bool = False


def _reference_rate(quotes, currency, cutoff, day):
    quote = quotes[currency]
    rate = _number(quote["rate"])
    fetched = _instant(quote["fetched_at"])
    rate_day = date.fromisoformat(quote["rate_date"])
    if (rate <= 0 or fetched is None or fetched >= cutoff
            or quote.get("quality") not in {"current", "stale"} or not day-7*DAY <= rate_day < day):
        raise ValueError("SNAPSHOT_FX_UNVERIFIED")
    return rate


def broker_observation(session, pid, source, owner, record, day):
    """Reuse the specific successful account run named by the retained boundary.

    An observation with signed broker cash and security market values is useful
    even when native valuation clocks/settlement are incomplete. It is a
    partial asset reference until a same-read native net value is retained.
    """
    if source not in ("IBKR", "TIGER") or not record:
        return None
    native, book = owner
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
        if run is None or BROKERS.get(run.broker) != source or run.finished_at is None:
            return None
        return _observe(session, source, run, day, record["evidence_sha256"],
                        _instant(record["payload"].get("captured_at_utc")))
    except INVALID:
        return None


def ibkr_boundary_observation(session, pid, owner, day, *, asof=None):
    """Separate decision evidence when U1 had already been retained before midnight.

    Never rewrite a frozen observation or treat a post-cutoff download as an
    effective midnight valuation. Ambiguous publications fail closed.
    """
    from services.broker_sync.snowball.midnight import PUBLICATION_WINDOW, TRIGGER
    from .period_estimates import owner_digest
    from hashlib import sha256

    try:
        native, book = owner
        if (book.source != "IBKR" or book.portfolio_id != pid or
                book.owner_digest != owner_digest(pid, "IBKR", native, book.account_ref)):
            return None
        limit = utc(day)
        seen = asof or datetime.now(timezone.utc)
        if seen.tzinfo is None or seen < boundary(day):
            return None
        runs = session.query(PositionSnapshotRun).filter_by(
            portfolio_id=pid, broker="snowball", account_id=native, sync_source="api",
            status="success", triggered_by=TRIGGER).filter(
                PositionSnapshotRun.started_at >= limit, PositionSnapshotRun.started_at < limit+PUBLICATION_WINDOW
            ).limit(2).all()
        if len(runs) != 1 or runs[0].finished_at is None:
            return None
        run, = runs
        proof = sha256(run.context_json.encode()).hexdigest()
        row = _observe(session, "IBKR", run, day, proof, seen, retained=False)
        return row if row and row.near_boundary and row.net_value_certified else None
    except INVALID:
        return None


def _observe(session, source, run, day, proof, captured, *, retained=True):
    cutoff = boundary(day)
    try:
        data = json.loads(run.context_json)
        finished = run.finished_at.replace(tzinfo=timezone.utc) if run.finished_at.tzinfo is None else run.finished_at
        near_boundary = finished >= cutoff
        if near_boundary:
            from services.broker_sync.snowball.midnight import TRIGGER, PUBLICATION_WINDOW
            marker = data.get("ibkr_midnight") or {}
            requested = run.started_at.replace(tzinfo=timezone.utc) if run.started_at.tzinfo is None else run.started_at
            if (source != "IBKR" or run.triggered_by != TRIGGER or marker.get("qualification") != "NEAR_BOUNDARY_OBSERVATION_ONLY"
                    or marker.get("business_date") != day.isoformat() or _instant(marker.get("boundary_at")) != cutoff
                    or captured is None or not cutoff <= requested <= finished < min(captured, cutoff + PUBLICATION_WINDOW)):
                return None
        elif finished < cutoff-timedelta(hours=36):
            return None
        if (data.get("complete") is not True or data.get("source") !=
                ("ibkr_account_download" if source == "IBKR" else "tiger_api")):
            return None
        rows = inventory(session, run)
        if len(rows) != run.position_count or not rows:
            return None
        cash, positions, categories = {}, {}, defaultdict(Decimal)
        instruments, fx_rates = {}, {}
        quotes = data["fx"]
        for item in rows:
            ccy = item.currency
            rate = _reference_rate(quotes, ccy, cutoff, day)
            fx_rates[ccy] = rate
            quantity, value = _number(item.quantity), _number(item.market_value)
            if item.broker_security_type == "CASH":
                if ccy in cash or ccy == "BASE" or value != quantity:
                    return None
                cash[ccy] = quantity
                category = "CASH"
            else:
                price = _number(item.current_price)
                ordinary = (item.vehicle_type in {"COMMON_STOCK", "ETF", "FUND", "BOND"}
                            or item.vehicle_type == "ADR" and item.broker_security_type == "STK")
                if (item.symbol in positions or quantity < 0 or price <= 0 or not ordinary
                        or abs(quantity*price-value) > max(Decimal("0.01"), abs(value)*Decimal("0.001"))):
                    return None
                positions[item.symbol] = quantity
                category = item.economic_asset_class or "UNCLASSIFIED"
                info = json.loads(getattr(item, "raw_data_json", None) or "{}")
                identity = str(info.get("con_id") or item.symbol)
                instruments[item.symbol] = ComponentMark(ccy, quantity, price, value, rate, category, identity,
                    f"RUN_CURRENT_PRICE_AND_MARKET_VALUE:{run.finished_at.isoformat()} UTC; MARKET_CLOCK_UNVERIFIED",
                    f"{ccy}:CNY:{quotes[ccy]['rate_date']}/{quotes[ccy]['fetched_at']}")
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
                    or observed is None or not ((requested <= observed <= finished) if near_boundary
                                                else cutoff-timedelta(hours=36) <= observed < cutoff)
                    or (effective is not None and not cutoff-timedelta(hours=36) <= effective <= observed)
                    or ccy not in quotes):
                return None
            amount = _number(native_nav["amount"])*_reference_rate(quotes, ccy, cutoff, day)
            certified = True
        anchor = "日界冻结绑定" if retained else "日界外独立同户观察（未改冻结）"
        msg = (f"{anchor} Run {run.id}，观察完成 {run.finished_at:%Y-%m-%d %H:%M:%S} UTC；"
               + ("同次账户净资产（原币折算）" if certified else
                  "证券市值加各币种有符号现金，融资/应计/结算未完全核验；参考估算"))
        if near_boundary:
            msg += "；零点后有界采集，观察时点参考，未证明零点有效净值或本金"
        return BrokerObservation(
            AssetMark(amount, msg, dict(categories), certified and not near_boundary,
                      (proof, f"Run {run.id}"),
                      native_balances=cash, fx_rates=fx_rates, instruments=instruments),
            run.id, cash, positions, run.finished_at.isoformat(), certified, near_boundary)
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
    nearby = first.near_boundary or last.near_boundary
    return Row("IBKR", first.mark.amount, last.mark.amount, (),
               ("日界附近账户净资产观察" if nearby else "同日界账户净资产")
               + "；签名现金/持仓不变且纽约重叠日结无净本金；条件估算",
               tuple(sorted({*first.mark.evidence_refs, *last.mark.evidence_refs,
                             *(r.sha for r in days.values())})),
               ("BROKER_NET_LIQUIDATION_BJT_OBSERVATION", "NO_NET_PRINCIPAL_REPORTED_AND_INVENTORY_CASH_UNCHANGED",
                "UNOBSERVED_OFFSETTING_MOVEMENTS_NOT_CERTIFIED", *(
                    ("NEAR_BOUNDARY_OBSERVATION_NOT_EFFECTIVE_AT_CUTOFF",) if nearby else ())), principal_reconciled=True)



def ibkr_funded_cash_row(period, first, last, events, rates):
    """Use independent native NAVs and a dated, signed, same-account cash bridge.

    A transfer's counterparty can remain unknown at the account level. The
    matching identity and complete portfolio principal are adjudicated separately.
    """
    from .weekly_returns import Row
    if (not first or not last or first.run_id == last.run_id
            or not first.net_value_certified or not last.net_value_certified
            or first.near_boundary or last.near_boundary
            or first.positions != last.positions or not events):
        return None
    from datetime import datetime, timezone
    first_at = datetime.fromisoformat(first.observed_at).replace(tzinfo=timezone.utc)
    last_at = datetime.fromisoformat(last.observed_at).replace(tzinfo=timezone.utc)
    if not first_at < last_at:
        return None
    changes, flows, refs, seen = defaultdict(Decimal), [], set(), set()
    for event in events:
        if event.included_in_event_ref:
            continue
        if (event.kind not in {'CASH_TRANSFER', 'EXTERNAL_CASH', 'FEE', 'TAX',
                               'INCOME_TAX', 'DIVIDEND', 'INTEREST', 'FINANCING_INTEREST'}
                or event.quality != 'FACT' or not event.source_event_id
                or event.source_event_id in seen or event.event_at is None
                or not first_at < event.event_at <= last_at
                or event.business_date is None or not period.start <= event.business_date < period.end
                or not event.currency or event.native_amount is None or not event.native_amount):
            return None
        seen.add(event.source_event_id)
        refs.update((event.event_ref, *event.evidence_refs))
        changes[event.currency] += event.native_amount
        if event.kind in {'CASH_TRANSFER', 'EXTERNAL_CASH'}:
            amount = event.cny_amount
            if amount is None:
                amount = event.native_amount * rates(event.business_date, currency=event.currency)[2]
            if amount * event.native_amount <= 0:
                return None
            flows.append((event.business_date, amount))
    currencies = first.cash.keys() | last.cash.keys() | changes.keys()
    if not flows or any(abs(last.cash.get(c, Decimal(0)) - first.cash.get(c, Decimal(0))
                            - changes[c]) > Decimal('0.01') for c in currencies):
        return None
    return Row('IBKR', first.mark.amount, last.mark.amount, tuple(flows),
               '独立账户净资产观察及实际带日期本金与原币现金逐笔勾稽；组合对手资格独立核验',
               tuple(sorted({*first.mark.evidence_refs, *last.mark.evidence_refs, *refs})),
               ('BROKER_NET_LIQUIDATION_BJT_OBSERVATION', 'ACTUAL_SIGNED_CASH_BRIDGE',
                'UNOBSERVED_OFFSETTING_MOVEMENTS_NOT_CERTIFIED'), principal_reconciled=True)


def tiger_cash_row(period, first, last, evidence, rates, events=()):
    """Conditional account return only when the independent cash ledger reconciles."""
    from .weekly_returns import Row
    if not first or not last or first.run_id == last.run_id or evidence is None or evidence['unresolved']:
        return None
    native = evidence["cash_changes"]
    currencies = first.cash.keys() | last.cash.keys() | native.keys()
    if any(abs(last.cash.get(ccy, Decimal(0)) - first.cash.get(ccy, Decimal(0))
               - native.get(ccy, Decimal(0))) > Decimal("0.01") for ccy in currencies):
        return None
    changed = {symbol for symbol in first.positions.keys() | last.positions.keys()
               if first.positions.get(symbol, 0) != last.positions.get(symbol, 0)}
    traded = {item["symbol"]+":US" for item in evidence["entries"]
              if item["kind"] in {"SALE_CREDIT", "BUY_DEBIT"} and item.get("symbol")}
    if not changed <= traded:
        return None
    principals = [(date.fromisoformat(item["business_date"]), item["currency"], Decimal(item["amount"]))
                  for item in evidence["principal"]]
    from .period_events import PRINCIPAL_KINDS
    from .period_inputs import _opaque
    used = set()
    for event in events:
        if event.kind in PRINCIPAL_KINDS and not event.included_in_event_ref:
            matches = [item for item in evidence["principal"]
                       if event.source_event_id == _opaque("TIGER", event.account_ref, item["event_ref"])]
            if len(matches) != 1 or event.quality == "UNKNOWN":
                return None
            item = matches[0]
            if (item["event_ref"] in used or event.business_date != date.fromisoformat(item["business_date"])
                    or event.currency != item["currency"] or event.native_amount != Decimal(item["amount"])):
                return None
            used.add(item["event_ref"])
    flows = tuple((day, amount*rates(day, currency=ccy)[2]) for day, ccy, amount in principals)
    if any(not period.start <= day < period.end for day, _ in flows):
        return None
    exact_nav = first.net_value_certified and last.net_value_certified
    assumptions = ("COMPLETE_ACCOUNT_CASH_LEDGER_AND_SIGNED_BALANCE_BRIDGE",
                   "ACTUAL_BJT_PREBOUNDARY_OBSERVATIONS", "NATIVE_DATE_CASH_EVENT_CONDITIONAL",
                   "ACCOUNT_PRINCIPAL_SCOPE_ONLY")
    if not exact_nav:
        assumptions += ("NET_ASSET_APPROXIMATED_FROM_SECURITIES_AND_SIGNED_CASH",
                        "UNOBSERVED_ACCRUALS_AND_SETTLEMENT_MAY_AFFECT_ESTIMATE")
    return Row("TIGER", first.mark.amount, last.mark.amount, flows,
               "两日界账户观察及原币现金逐笔勾稽；同次券商净值" if exact_nav else
               "两日界证券市值及有符号现金估算净资产，已核现金逐笔勾稽；应计及结算未独立核实",
               tuple(sorted({*first.mark.evidence_refs, *last.mark.evidence_refs, *evidence["evidence_sha256"]})),
               assumptions, principal_reconciled=exact_nav)
