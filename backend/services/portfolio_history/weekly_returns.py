"""SOP 1.0. Read existing account observations without modifying the formal contract."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D, DecimalException
from hashlib import sha256
import json
import re
from pathlib import Path

from services.broker_sync.models import PositionSnapshotRun as Run, PositionSnapshot as Holding
from .daily_state import BJT, BROKERS
from .period_estimates import daily_window, load, owner_digest
from .period_events import PRINCIPAL_KINDS
from .period_inputs import _account_aliases, _opaque, read_period_inputs
from .period_performance import _metric, _returns, _dietz_capital, _quantity_delta, calculate_period_performance
from .period_performance_contracts import Period, PeriodEvent, PeriodInputsV1, PerformanceRequest

DAY = timedelta(days=1)
ZERO = D(0)
_LABELS = json.loads((Path(__file__).resolve().parents[3] /
                      "frontend/src/lib/investment-account-display.json").read_text(encoding="utf-8"))
NAMES = dict(IBKR="IBKR", TIGER="老虎证券", GUOJIN="国金证券",
             **{k: _LABELS[k]["label"] for k in ("BINANCE_SPOT", "CMB_CHAOCHAOBAO", "HSBC_ONE")})
INVALID = (ValueError, OSError, KeyError, TypeError, DecimalException, AttributeError, OverflowError)


def periods(end):
    if end.weekday() != 6:
        raise ValueError("SUNDAY_REQUIRED")
    last = end - DAY
    starts = [end-7*DAY, last.replace(day=1), end-30*DAY, last.replace(month=1, day=1), end-365*DAY]
    return [Period(start=x, end=end) for x in starts]


def boundary(day):
    return datetime.combine(day, time.min, BJT)


def utc(day):
    return boundary(day).astimezone(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class Row:
    source: str
    opening: D
    closing: D
    flows: tuple
    observed: str
    evidence_refs: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    principal_reconciled: bool = False
    midpoint_flow_indices: tuple[int, ...] = ()


def _return_events(rows):
    return [PeriodEvent(event_ref=f"{r.source}:{i}", account_ref=r.source, kind="EXTERNAL_CASH",
                          business_date=day, cny_amount=value, quality="ESTIMATE")
              for r in rows for i, (day, value) in enumerate(r.flows)]


def dietz_details(rows, period):
    events = _return_events(rows)
    midpoint = frozenset(f"{r.source}:{i}" for r in rows for i in r.midpoint_flow_indices)
    days, weights, weighted, capital = _dietz_capital(sum(r.opening for r in rows), events, period, midpoint)
    return {"method_version":"modified-dietz-bjt-day-open.v1", "period_days":str(days),
            "weighted_flow_cny":str(weighted/days), "denominator_cny":str(capital/days),
            "flows":[{"source":e.account_ref,"business_date":e.business_date.isoformat(),"amount_cny":str(e.cny_amount),
                      "weight":str(w/days),"weight_basis":"MIDPOINT" if e.event_ref in midpoint else "BJT_DAY_OPEN"}
                     for e,w in zip(events,weights)]}


def returns(rows, period):
    events = _return_events(rows)
    if not rows or any(not period.start <= e.business_date < period.end for e in events):
        raise ValueError("INVALID_SUBTOTAL")
    if len({r.source for r in rows}) != len(rows):
        raise ValueError("DUPLICATE_SOURCE")
    result = _returns(_metric(sum(r.opening for r in rows), "ESTIMATED"),
                      _metric(sum(r.closing for r in rows), "ESTIMATED"), events, period, (),
                      midpoint_event_refs=frozenset(f"{r.source}:{i}" for r in rows for i in r.midpoint_flow_indices))
    if not events:
        # An empty conditional flow list is a scoped assumption, not a formal
        # proof that the account had no unrecorded principal movement.
        return result.model_copy(update={"net_external_flow": _metric(ZERO, "ESTIMATED", "CONDITIONAL_NO_RECORDED_FLOW")})
    return result


def runs(session, pid, source, native, start, end):
    return session.query(Run).filter(
        Run.portfolio_id == pid, Run.account_id == native, Run.status == "success",
        Run.broker.in_([b for b, v in BROKERS.items() if v == source]),
        Run.finished_at >= utc(start), Run.finished_at < utc(end)
    ).order_by(Run.finished_at.desc(), Run.id.desc())


def fx(session, pid, owners, day, *, currency='USD'):
    # Use only existing observations available before that day's close.
    candidates = []
    for src, (native, _) in owners.items():
        run = runs(session, pid, src, native, day-4*DAY, day+DAY).first()
        if not run:
            continue
        try:
            item = json.loads(run.context_json)["fx"][currency]
            stamp = datetime.fromisoformat(item["fetched_at"])
            rate_day = date.fromisoformat(item["rate_date"])
            rate = D(str(item["rate"]))
            if (stamp < boundary(day+DAY) and day-7*DAY <= rate_day <= day
                    and item["quality"] in ("current", "stale") and rate.is_finite() and rate > 0):
                candidates.append((rate_day, stamp, rate))
        except INVALID:
            continue
    if not candidates:
        raise ValueError("FX_MISSING")
    return max(candidates)


def bound_books(session, pid, folder):
    aliases = _account_aliases(session, pid)
    owners = {}
    for source in NAMES:
        try:
            book = load(folder, source)
            native, = [a for (s, a), refs in aliases.items() if s == source and refs == {book.account_ref}]
            if (book.source == source and book.portfolio_id == pid and native
                    and book.owner_digest == owner_digest(pid, source, native, book.account_ref)):
                owners[source] = native, book
        except INVALID:
            continue
    return owners


def principal(book, period, window, rates, events):
    """One selector per day. Reviewed postings replace, never augment, overlapping NAV flows."""
    posted = defaultdict(dict)
    for w in book.reviewed:
        for flow in w.flows:
            if period.start <= flow.day < period.end:
                if posted[flow.day].setdefault(flow.key, flow.amount) != flow.amount:
                    raise ValueError("FLOW_CONFLICT")
    daily = {f.day: f.amount for f in window.flows} if window else {}
    result = {}
    for day in sorted(set(daily) | set(posted)):
        if day in posted:
            amount = sum(posted[day].values())
            if window and (amount * daily.get(day, ZERO) <= 0 or
                           abs(amount-daily[day]*rates(day)[2]) > abs(amount)*D("0.03")+1):
                raise ValueError("REVIEWED_NAV_FLOW_MISMATCH")
            result[day] = amount
        else:
            result[day] = daily[day] * rates(day)[2]
    seen = defaultdict(list)
    for e in events:
        if e.kind not in PRINCIPAL_KINDS:
            continue
        matched = (e.kind == "CASH_TRANSFER" and e.transfer_scope == "INTERNAL"
                   and e.matched_transfer_leg_ref and e.counterparty_account_ref and e.quality == "FACT")
        if (e.kind != "EXTERNAL_CASH" and not matched) or e.business_date not in result:
            raise ValueError("TRANSFER_OR_UNMATCHED_PRINCIPAL")
        seen[e.business_date].append(e)
    for day, rows in seen.items():
        if any(e.native_amount is None or e.native_amount * result[day] <= 0 for e in rows):
            raise ValueError("UNVERIFIED_PRINCIPAL")
        if day in posted and len(rows) > len(posted[day]):
            raise ValueError("EXCESS_PRINCIPAL")
        if all(e.cny_amount is not None for e in rows):
            observed = sum(e.cny_amount for e in rows)
            if abs(observed) > abs(result[day]) * D("1.02") + 1:
                raise ValueError("PRINCIPAL_DISCREPANCY")
    return tuple(result.items())


def inventory(session, run):
    if not run or json.loads(run.context_json).get("complete") is not True:
        raise ValueError("NO_COMPLETE_INVENTORY")
    return session.query(Holding).filter_by(run_id=run.id, broker=run.broker, account_id=run.account_id).all()


def spot_value(session, run):
    # A cross-wallet position is not a Spot leg. Its quantities already include
    # Earn and possibly USD-M; the old deposit-only bridge cannot qualify it.
    if run and "binance_valuation" in json.loads(run.context_json):
        raise ValueError("SPOT_SCOPE")
    values = {}
    for h in inventory(session, run):
        if not h.quantity:
            continue
        if (h.symbol not in ("BTC:CRYPTO", "USDT:CRYPTO", "CASH-USD:US") or h.quantity < 0
                or h.currency not in ("USDT", "USD") or not h.current_price or h.current_price <= 0
                or h.symbol in values):
            raise ValueError("SPOT_SCOPE")
        values[h.symbol] = h.quantity, h.current_price
    if not values:
        raise ValueError("SPOT_MISSING")
    return values


def _spot_funding_bridge(opening, closing, funding, events, rates, *, tolerance=D("0.00000001")):
    """Verify the account's inventory and value only receipted Spot deposits."""
    quantities = defaultdict(lambda: ZERO, {k: q for k, (q, _) in opening.items()})
    deposits = {f["source_event_id"]: f for f in funding["facts"]}
    if len(deposits) != len(funding["facts"]):
        raise ValueError("SPOT_DEPOSIT_DUPLICATE")
    flows = []
    for fact in deposits.values():
        amount = D(fact["native_amount"])
        day = date.fromisoformat(fact["business_date"])
        quantities["USDT:CRYPTO"] += amount
        flows.append((day, amount * rates(day)[2]))
    seen, seen_deposits = set(), set()
    for event in events:
        if event.quality != "FACT" or event.event_ref in seen:
            raise ValueError("SPOT_EVENT_UNVERIFIED")
        seen.add(event.event_ref)
        if event.kind == "CASH_TRANSFER":
            matched = [f for key, f in deposits.items()
                       if event.source_event_id == _opaque("BINANCE_SPOT", event.account_ref, key)]
            fact = matched[0] if len(matched) == 1 else None
            if (not fact or fact["source_event_id"] in seen_deposits or event.direction != "IN" or event.currency != "USDT" or event.native_amount != D(fact["native_amount"])
                    or event.business_date != date.fromisoformat(fact["business_date"])):
                raise ValueError("SPOT_DEPOSIT_CONFLICT")
            seen_deposits.add(fact["source_event_id"])
            continue
        if (event.kind != "EXECUTION" or event.instrument_ref != "BTC:CRYPTO"
                or event.currency not in ("USD", "USDT") or event.native_amount is None
                or event.commission_currency not in (None, "BTC")
                or not event.source_event_id):
            raise ValueError("SPOT_MOVEMENT_UNVERIFIED")
        delta = _quantity_delta(event)
        if delta is None:
            raise ValueError("SPOT_QUANTITY_UNVERIFIED")
        quantities["BTC:CRYPTO"] += delta
        quantities["USDT:CRYPTO"] += event.native_amount
    if any(abs(quantities[k] - closing.get(k, (ZERO, ZERO))[0]) > tolerance
           for k in quantities.keys() | closing.keys()):
        raise ValueError("SPOT_INVENTORY_BRIDGE_MISMATCH")
    return tuple(sorted(flows))


def spot_row(session, pid, native, book, period, rates, events, *, folder=None):
    snapshots = runs(session, pid, book.source, native, period.start-DAY, period.end).all()
    opening = next(r for r in snapshots if r.finished_at < utc(period.start))
    closing = snapshots[0]
    if closing.finished_at < utc(period.end-DAY):
        return None
    shots = [spot_value(session, run) for run in snapshots if run.finished_at >= opening.finished_at]
    def nav(shot, day):
        return sum(q*p for q, p in shot.values()) * rates(day)[2]

    if folder is not None:
        from .spot_wallet_archive import read_wallet_window, spot_account_funding
        window = read_wallet_window(folder, book, period.start, period.end)
        if window is not None:
            funding = spot_account_funding(window, period.start, period.end)
            if funding is None:
                return None
            flows = _spot_funding_bridge(shots[-1], shots[0], funding, events, rates)
            refs = (funding["evidence_sha256"], *(f"Run {r.id}" for r in snapshots))
            if window.get("snapshot_sha256"):
                refs += (window["snapshot_sha256"],)
            return Row(book.source, nav(shots[-1], period.start-DAY), nav(shots[0], period.end-DAY),
                       flows, f"现货库存与已证充值/成交勾稽；估值时点 {opening.finished_at}–{closing.finished_at} UTC",
                       refs, ("SPOT_ALLOWED_ROUTES_ONLY", "ACCOUNT_DEPOSITS_ORIGIN_UNKNOWN",
                              "ACTUAL_INVENTORY_QUANTITY_BRIDGE", "USDT_USD_PARITY_REFERENCE"), principal_reconciled=True)
    # No zero-flow inference from two isolated endpoints or unbridged inventory changes.
    if len({(r.finished_at + timedelta(hours=8)).date() for r in snapshots}) < (period.end-period.start).days+1:
        return None
    if any(e.kind in PRINCIPAL_KINDS or e.kind == "EXECUTION" for e in events):
        return None
    if any(period.start <= f.day < period.end for w in book.reviewed for f in w.flows):
        return None
    if len({tuple(sorted((k, v[0]) for k, v in shot.items())) for shot in shots}) != 1:
        return None

    return Row(book.source, nav(shots[-1], period.start-DAY), nav(shots[0], period.end-DAY), (),
               f"现货 {opening.finished_at:%m/%d %H:%M}–{closing.finished_at:%m/%d %H:%M} UTC，"
               f"{len(shots)} 次库存一致，假设无遗漏钱包净流，USDT 按美元平价",
               tuple(f"Run {run.id}" for run in snapshots if run.finished_at >= opening.finished_at))


def account_rows(session, pid, period, owners, events, rates, *, partial_rows=None, folder=None):
    rows, notes = [], {}
    for src, (native, book) in owners.items():
        owned = [e for e in events if e.account_ref == book.account_ref]
        try:
            if src == "BINANCE_SPOT":
                row = spot_row(session, pid, native, book, period, rates, owned, folder=folder)
                if row:
                    rows.append(row)
                else:
                    notes[src] = "缺连续现货库存或可核验钱包本金覆盖"
                continue
            w = daily_window(book, period)
            if not w:
                notes[src] = "缺覆盖请求期间的券商日结及有证本金；不将沿用净值视为零收益"
                continue
            if w.period != period:
                notes[src] = f"日结仅至 {w.closing_date}，未纳入整段"
                if partial_rows is not None and w.period.start == period.start:
                    within = [e for e in owned if e.business_date is None or w.period.start <= e.business_date < w.period.end]
                    partial, _ = account_rows(session, pid, w.period, {src: (native, book)}, within, rates, folder=folder)
                    if partial:
                        partial_rows[src] = (w.period, partial[0])
                continue
            flows = principal(book, period, w, rates, owned)
            rows.append(Row(src, w.opening*rates(period.start-DAY)[2], w.closing*rates(period.end-DAY)[2],
                            flows, f"纽约 {w.opening_date}–{w.closing_date}，美元净值 {w.opening:,.2f} → {w.closing:,.2f}", w.evidence,
                            ("NEW_YORK_DAILY_NAV_PROXY", "RECENT_REFERENCE_FX", "EXISTING_PRINCIPAL_RECONCILIATION")))
        except (StopIteration, *INVALID):
            notes[src] = "缺估值、汇率或本金无法核对"
    return rows, notes

@dataclass(frozen=True)
class Lot:
    quantity: D
    price: D
    category: str
    identity: str

    @property
    def value(self):
        return self.quantity * self.price


def _flex_london_classification(row, day):
    """Resolve the two USD Treasury ETFs as of the Flex statement, never from today's inventory."""
    from backend.services.execution_batch.trusted_instruments import TRUSTED_INSTRUMENTS
    from backend.services.instruments.verified_classifications import find_verified_classification
    from .sources import instrument

    for alias in ("IB01", "CBU3"):
        trusted = TRUSTED_INSTRUMENTS[alias]
        if (row.get("conid") != str(trusted.con_id) and row.get("isin") != trusted.isin
                and row.get("symbol") not in {trusted.symbol, trusted.local_symbol}):
            continue
        verified, conflict = find_verified_classification(con_id=row.get("conid"), isin=row.get("isin"))
        if (conflict or not verified or trusted.verification_status != "VERIFIED"
                or row.get("conid") != str(trusted.con_id) or row.get("isin") != trusted.isin
                or row.get("reportDate") not in (day.isoformat(), day.strftime("%Y%m%d"))
                or row.get("listingExchange") != trusted.primary_exchange
                or row.get("subCategory") != trusted.stock_type
                or verified.vehicle_type != "ETF" or verified.economic_asset_class != "FIXED_INCOME"
                or any(datetime.fromisoformat(stamp).date() > day
                       for stamp in (trusted.verified_at, verified.verified_at))):
            return None, True
        try:
            _, canonical, _, _ = instrument(row)
        except ValueError:
            return None, True
        return (canonical, verified.economic_asset_class), False
    return None, False


def flex_lots(folder, day, native, book, mapping):
    """Read only the immutable report named by the enrolled account's daily evidence."""
    from types import SimpleNamespace
    from backend.services.instruments.verified_classifications import find_verified_listing
    from services.broker_sync.snowball.flex_client import parse_xml
    from .broker_reference import _read

    item, = [r for r in book.daily if r.day == day]
    name = item.sha + ".xml"
    path = folder.parent / "data" / "ibkr-flex-private" / name
    if not path.exists():
        path, = (folder.parent / "diagnostics").glob("ibkr-performance-evidence-*/" + name)
    raw = _read(path)
    if sha256(raw).hexdigest() != item.sha:
        raise ValueError("FLEX_HASH")
    statement, = [r for r in parse_xml(raw).findall("FlexStatements/FlexStatement")
                  if r.get("accountId") == native and date.fromisoformat(r.get("toDate")) == day]
    if statement.find("OpenPositions") is None:
        raise ValueError("FLEX_POSITIONS_MISSING")
    lots = {}
    for x in statement.findall("OpenPositions/OpenPosition"):
        symbol = x.get("symbol")
        if x.get("currency") != "USD" or not symbol or not x.get("conid"):
            continue
        listing = x.get("listingExchange")
        key = symbol + ":" + ("US" if listing in {"NASDAQ", "NYSE", "ARCA", "AMEX", "BATS"} else str(listing))
        product, conflict = find_verified_listing(SimpleNamespace(
            broker="snowball", con_id=x.get("conid"), isin=x.get("isin"), listing_symbol=key,
            listing_market=key.split(":")[-1], primary_exchange=listing, currency=x.get("currency"),
            broker_security_type=x.get("assetCategory"), stock_type=x.get("subCategory"), vehicle_type_hint=None))
        category = product.economic_asset_class if product else mapping.get((x.get("conid"), key, "USD"), "UNCLASSIFIED")
        london, rejected = _flex_london_classification(x.attrib, day)
        if london:
            key, category = london
        if key in lots:
            raise ValueError("LISTING_COLLISION")
        lots[key] = Lot(D(x.get("position")), D(x.get("markPrice")),
                        "UNKNOWN" if conflict or rejected else category, x.get("conid"))
    return lots, item.sha


def endpoint(session, pid, folder, source, owner, cutoff):
    native, book = owner
    run = runs(session, pid, source, native, cutoff-7*DAY, cutoff).first()
    if source == "IBKR":
        day = max(r.day for r in book.daily if r.day < cutoff)
        mapping = {}
        for holding in inventory(session, run) if run else ():
            raw = json.loads(holding.raw_data_json or "{}")
            conid = raw.get("con_id")
            if conid and holding.economic_asset_class:
                identity = (str(conid), holding.symbol, holding.currency)
                previous = mapping.setdefault(identity, holding.economic_asset_class)
                if previous != holding.economic_asset_class:
                    mapping[identity] = "UNCLASSIFIED"
        return flex_lots(folder, day, native, book, mapping)
    if not run or run.finished_at < utc(cutoff-DAY):
        raise ValueError("ENDPOINT_MISSING")
    lots = {}
    for h in inventory(session, run):
        if (not h.quantity or h.currency not in ("USD", "USDT") or not h.symbol
                or h.symbol.startswith(("CASH-", "USDT:"))):
            continue
        if h.symbol in lots:
            raise ValueError("LISTING_COLLISION")
        price = (json.loads(h.raw_data_json).get("last_close_price")
                 if source == "TIGER" else h.current_price)
        if price:
            lots[h.symbol] = Lot(h.quantity, D(str(price)), h.economic_asset_class, h.symbol)
    return lots, f"Run {run.id} {run.finished_at:%Y-%m-%d %H:%M} UTC"


def contributions(start, end, events, sales, rate0, rate1):
    """Gross price effects, never cost-basis gains. Only bridge demonstrable movements."""
    traded = defaultdict(list)
    for e in events:
        if e.kind in ("EXECUTION", "SECURITY_TRANSFER", "CORPORATE_ACTION"):
            if not e.instrument_ref:
                return []
            traded[e.instrument_ref].append(e)
    credits = defaultdict(dict)
    for sale in sales:
        credits[sale["symbol"]+":US"][sale["event_ref"]] = sale["gross_usd"]
    result = []
    for key in sorted(start.keys() | end.keys()):
        if not re.fullmatch(r"[A-Z0-9.\-]+:[A-Z0-9.\-]+", key):
            continue
        a, b = start.get(key), end.get(key)
        if not b or b.price <= 0 or b.quantity <= 0 or not b.price.is_finite():
            continue
        if a and (a.identity != b.identity or a.price <= 0 or a.quantity < 0):
            continue
        before = a.quantity if a else ZERO
        delta, proceeds, buys = ZERO, ZERO, ZERO
        for e in traded[key]:
            units = _quantity_delta(e)
            if e.kind != "EXECUTION" or e.currency not in ("USD", "USDT") or not units or not e.native_amount:
                break
            delta += units
            proceeds += e.native_amount
            if units > 0:
                buys += units*b.price + e.native_amount
        else:
            if credits[key]:
                if traded[key] or before <= b.quantity:
                    continue
                proceeds = sum(credits[key].values())
                basis = f"减持期卖出贷记 {proceeds:,.2f} 美元，库存净减少，成交数量及成本未核实"
            elif before + delta != b.quantity:
                continue
            else:
                basis = "成交与数量勾稽" if traded[key] else "持有数量相同"
            old = a.value if a else ZERO
            change = (b.value-old+proceeds)*rate1
            category = "BTC" if key == "BTC:CRYPTO" else b.category
            if category not in {"EQUITY", "FIXED_INCOME", "GOLD", "CASH", "OTHER", "BTC", "ALTERNATIVE"} or (a and a.category != b.category):
                category = "UNCLASSIFIED"
            result.append((key, category, old*rate0, b.value*rate1, change, buys*rate1, basis))
    return result


def period_data(session, pid, folder, owners, period, rates):
    raw = read_period_inputs(session, pid, period.start, period.end)
    inputs = PeriodInputsV1.model_validate(raw)
    if inputs.portfolio_id != pid:
        raise ValueError("PORTFOLIO_MISMATCH")
    request = PerformanceRequest(period={"dates": {"start_date": period.start,
                                                   "end_date_inclusive": period.end-DAY}})
    result = calculate_period_performance(inputs, request, period, period)
    valid = {(s.source, a.account_ref) for s in inputs.sources for a in s.accounts}
    scoped = {k: pair for k, pair in owners.items() if (k, pair[1].account_ref) in valid}
    rows, notes = account_rows(session, pid, period, scoped, inputs.events, rates, folder=folder)
    return inputs, result, rows, notes
