"""Boundary valuation for the six registered sources, independent of return eligibility."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from functools import lru_cache
import json

from app.models import WealthItem, WealthItemSnapshot
from services.broker_sync.models import PositionSnapshot
from .daily_state import BANK_ITEMS, BJT, SOURCES, _before, _instant
from .weekly_returns import DAY, INVALID, boundary, endpoint, fx, runs, spot_value, utc


@dataclass(frozen=True)
class ComponentMark:
    currency: str
    quantity: Decimal
    price: Decimal
    native_value: Decimal
    fx_rate: Decimal
    category: str
    identity: str
    price_basis: str = "UNKNOWN"
    fx_basis: str = "UNKNOWN"


@dataclass(frozen=True)
class AssetMark:
    amount: Decimal
    detail: str
    categories: dict[str, Decimal]
    complete: bool = True
    evidence_refs: tuple[str, ...] = ()
    native_balances: dict[str, Decimal] | None = None
    fx_rates: dict[str, Decimal] | None = None
    manual_anchor: str | None = None
    valuation_day: date | None = None
    latest_manual_prices: bool = False
    instruments: dict[str, ComponentMark] | None = None


def _number(value):
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("ASSET_VALUE_INVALID")
    return amount


def _bjt(stamp):
    return stamp.replace(tzinfo=BJT) if stamp.tzinfo is None else stamp.astimezone(BJT)


def bank_mark(session, pid, source, day, owners):
    cutoff = boundary(day)
    items = session.query(WealthItem).filter(
        WealthItem.portfolio_id == pid, WealthItem.id.in_(BANK_ITEMS[source]),
        WealthItem.kind == "ASSET", WealthItem.item_type == "bank_cash",
        WealthItem.included_in_net_worth.is_(True),
        WealthItem.already_investment_accounted.is_(False),
    ).all()
    if len(items) != len(BANK_ITEMS[source]):
        return None
    total, notes, refs = Decimal(0), [], []
    native_balances, fx_rates = defaultdict(Decimal), {}
    native_complete = True
    from .bank_history_reference import (cmb_historical_reference, hsbc_historical_reference,
                                         hsbc_historical_provenance)
    for item in items:
        if source == "CMB_CHAOCHAOBAO":
            historical = cmb_historical_reference(session, item, cutoff)
            if historical is not None and historical.get("amount") is not None:
                amount = _number(historical["amount"])
                if amount < 0:
                    return None
                total += amount
                native_balances["CNY"] += amount
                fx_rates["CNY"] = Decimal(1)
                refs.extend([historical["audit_ref"], *historical["observed_receipt_hashes"]])
                notes.append(f"招行原确认锚点 {historical['confirmed_at']}，截至边界已观察通知 {historical['observation_count']} 条，"
                             f"已应用 {len(historical['applied'])}、待核 {len(historical['pending']) + len(historical['withheld'])}；流水未完整核验")
                continue
        # WealthService writes manual registration clocks in local Mini time.
        records = session.query(WealthItemSnapshot).filter(
            WealthItemSnapshot.item_id == item.id, WealthItemSnapshot.value_as_of < day,
            WealthItemSnapshot.created_at < cutoff.replace(tzinfo=None),
        ).order_by(WealthItemSnapshot.value_as_of.desc(), WealthItemSnapshot.created_at.desc(),
                   WealthItemSnapshot.id.desc())
        record = records.first()
        if record is None:
            return None
        refs.append(f"wealth_item_snapshot:{record.id}")
        amount = _number(record.value)
        note = (f"登记余额 {record.value_as_of}（录入 {_bjt(record.created_at):%m-%d %H:%M} BJT），"
                "沿用登记人民币等值")
        if source == "HSBC_ONE":
            historical = hsbc_historical_reference(session, item, record, cutoff)
            if historical is not None:
                amounts = defaultdict(Decimal)
                for component in historical["components"]:
                    amounts[component["currency"]] += _number(component["amount"])
                try:
                    quotes = {currency: (day-DAY, None, Decimal(1)) if currency == "CNY" else
                              fx(session, pid, owners, day-DAY, currency=currency) for currency in amounts}
                    total += sum(amount * quotes[currency][2] for currency, amount in amounts.items())
                    for currency, amount in amounts.items():
                        native_balances[currency] += amount
                        fx_rates[currency] = quotes[currency][2]
                    refs.extend([historical["audit_ref"], historical["receipt_sha256"]])
                    note = f"汇丰历史登记分量 {record.value_as_of}，原质量 {historical['recorded_quality']}；" + "、".join(
                        f"{currency} 汇率日 {quote[0]}" for currency, quote in sorted(quotes.items()))
                    notes.append(note + "；" + "、".join(historical["issues"]) + "；通知及本金覆盖未证")
                    continue
                except ValueError:
                    pass
            from .hsbc_statement_update import is_managed
            if is_managed(session, item):
                native_complete = False
                if amount < 0:
                    return None
                total += amount
                provenance = hsbc_historical_provenance(session, item, record, cutoff)
                if provenance is not None:
                    note += f"；汇丰结单原质量 {provenance['recorded_quality']}"
                    refs.extend([provenance["audit_ref"], provenance["receipt_sha256"]])
                notes.append(note + "；历史币种分量、到期流转或汇率未充分核验")
                continue
            # A simple manually registered single-currency balance remains usable
            # only if the current item is exactly the historically selected record.
            native_complete = False
        if (_bjt(item.updated_at) < cutoff and item.value_as_of == record.value_as_of
                and _number(item.current_value) == amount and item.original_value is not None):
            native = _number(item.original_value)
            note = (f"登记 {record.value_as_of}（录入 {_bjt(record.created_at):%m-%d %H:%M} BJT）"
                    f" {native:,.2f} {item.currency}")
            if item.currency != "CNY":
                try:
                    rate_day, _, rate = fx(session, pid, owners, day-DAY, currency=item.currency)
                    amount = native * rate
                    if source == "HSBC_ONE":
                        native_complete = True
                        native_balances[item.currency] += native
                        fx_rates[item.currency] = rate
                    note += f"，按 {rate_day} 汇率 {rate} 折算"
                except ValueError:
                    note += f"，沿用登记折算（汇率日 {item.fx_rate_date or '未知'}）"
        if amount < 0:
            return None
        total += amount
        if source == "CMB_CHAOCHAOBAO":
            native_balances["CNY"] += amount
            fx_rates["CNY"] = Decimal(1)
        notes.append(note)
    return AssetMark(total, "；".join(notes) + "；银行流水未核验", {"CASH": total},
                     complete=False, evidence_refs=tuple(refs),
                     native_balances=dict(native_balances) if native_complete else None,
                     fx_rates=fx_rates if native_complete else None)


def _market_day(value):
    stamp = _instant(value)
    return stamp.astimezone(BJT).date() if stamp else date.fromisoformat(value)


@lru_cache(maxsize=256)
def _latest_manual_session(market, day):
    """Last completely finished market session before the BJT boundary."""
    from .period_close import _VENUES
    try:
        import exchange_calendars as calendars
        calendar = calendars.get_calendar(_VENUES[market][0])
        return calendar.date_to_session(day-DAY, direction="previous").date()
    except (ImportError, KeyError, ValueError, TypeError, OverflowError):
        return None


def _manual_guojin_mark(session, run, receipt, native, day):
    cutoff = boundary(day)
    confirmed = receipt.get("positions_as_of")
    if not _before(confirmed, cutoff):
        return None
    observed_day = _market_day(confirmed)
    categories = defaultdict(Decimal)
    holdings = session.query(PositionSnapshot).filter_by(run_id=run.id, broker=run.broker, account_id=native)
    missing, count = 0, 0
    market_days = []
    instruments = {}
    latest = True
    for holding in holdings:
        if holding.vehicle_type == "CASH" or holding.quantity == 0:
            continue
        count += 1
        raw = json.loads(holding.raw_data_json or "{}")
        quote = raw.get("quote") or {}
        price_at = quote.get("quote_time") or quote.get("trading_date") or raw.get("price_as_of") or receipt.get("price_as_of")
        if (not _before(price_at, cutoff) or not day-5*DAY <= _market_day(price_at) < day
                or holding.quantity < 0 or holding.current_price <= 0):
            missing += 1
            continue
        rate = Decimal(1)
        fx_basis = "CNY_IDENTITY"
        if holding.currency != "CNY":
            quote = receipt.get("fx", {}).get(holding.currency, {})
            observed = _instant(quote.get("fetched_at"))
            if (observed is None or observed >= cutoff or not quote.get("rate_date")
                    or not day-7*DAY <= _market_day(quote["rate_date"]) < day
                    or quote.get("quality") not in {"current", "stale"} or quote.get("rate") is None):
                missing += 1
                continue
            rate = _number(quote["rate"])
            fx_basis = f"{quote['rate_date']} / {quote['fetched_at']}"
            if rate <= 0:
                missing += 1
                continue
        price_day = _market_day(price_at)
        market_days.append(price_day)
        latest = latest and price_day == _latest_manual_session((getattr(holding, "symbol", "") or "").rpartition(":")[2], day)
        category = holding.economic_asset_class or "OTHER"
        value = holding.quantity * holding.current_price
        categories[category] += value * rate
        symbol = holding.symbol
        if not symbol or symbol in instruments:
            return None
        instruments[symbol] = ComponentMark(holding.currency, holding.quantity, holding.current_price,
                                            value, rate, category, symbol,
                                            f"MANUAL_QUOTE:{price_at}",fx_basis)
    cash_at = receipt.get("cash_as_of")
    cash = receipt.get("cash_balance_cny")
    cash_known = _before(cash_at, cutoff) and cash is not None
    if cash_known:
        categories["CASH"] += _number(cash)
    if not categories:
        return None
    detail = f"人工持仓确认 {observed_day}（Run {run.id}）；市场估值 {count-missing}/{count} 项"
    if cash_known:
        detail += f"；现金确认 {_market_day(cash_at)}"
    else:
        detail += "；现金未知，仅有据证券市值"
    if missing:
        detail += "；部分证券行情或汇率缺证"
    if market_days:
        detail += f"；行情日 {min(market_days)}–{max(market_days)}"
    valuation_day = max(market_days) if market_days else _market_day(cash_at)
    complete = bool(cash_known and not missing and receipt.get("complete") is True
                    and len(receipt.get("manual_inventory", ())) == count)
    anchor = None
    if (complete and receipt.get("ownership_mode") == "USER_CONFIRMED" and type(receipt.get("version")) is int
            and _before(receipt.get("position_confirmed_at"), cutoff)):
        facts = {key: receipt.get(key) for key in ("version", "position_confirmed_at", "positions_as_of",
                 "cash_as_of", "cash_balance_cny")}
        facts["inventory"] = sorted((row["symbol"], str(row["quantity"]), str(row.get("available_quantity")))
                                    for row in receipt["manual_inventory"])
        anchor = sha256(json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    return valuation_day, AssetMark(sum(categories.values()), detail, dict(categories), complete,
                                    (f"Run {run.id}",), manual_anchor=anchor, valuation_day=valuation_day,
                                    latest_manual_prices=bool(complete and latest), instruments=instruments if complete else None)


def guojin_mark(session, pid, owner, day):
    native, book = owner
    # Re-reading a sealed batch does not give it a new valuation date. A recent
    # reconciled aggregate may be useful even if the GUI cannot certify inventory.
    choices = []
    for window in book.reviewed:
        for as_of, amount in ((window.opening_date, window.opening), (window.closing_date, window.closing)):
            if day - 5*DAY <= as_of < day:
                choices.append((as_of, True, AssetMark(amount, f"已审核对账单 {as_of}，仅资产估值", {}, evidence_refs=window.evidence)))
    for run in runs(session, pid, "GUOJIN", native, day-5*DAY, day).limit(24):
        try:
            receipt = json.loads(run.context_json)
            if receipt.get("source") == "guojin_manual_market":
                manual = _manual_guojin_mark(session, run, receipt, native, day)
                if manual:
                    as_of, mark = manual
                    choices.append((as_of, False, mark))
                continue
            batch = receipt["native_batch"]
            clocks = [datetime.fromisoformat(x) for x in batch["queries"].values()]
            if len(clocks) != 3 or any(x.tzinfo is None for x in clocks):
                continue
            stamp = max(clocks).astimezone(BJT)
            amount = _number(receipt["account_total_assets_cny"])
            recon = receipt["reconciliation"]
            if (receipt["source"] != "guojin_qnx_native" or not batch["id"]
                    or not boundary(day-5*DAY) <= stamp < boundary(day)
                    or recon["status"] not in {"PASS", "WARNING"}
                    or recon["currency"] != "CNY" or amount < 0
                    or _number(recon["account_total_assets_cny"]) != amount):
                continue
            cash = _number(receipt["cash_balance_cny"])
            categories = defaultdict(Decimal)
            if 0 <= cash <= amount:
                categories["CASH"] = cash
            holdings = session.query(PositionSnapshot).filter_by(
                run_id=run.id, broker=run.broker, account_id=native)
            for h in holdings:
                if h.currency == "CNY" and h.quantity > 0 and h.market_value > 0 and h.vehicle_type != "CASH":
                    categories[h.economic_asset_class or "OTHER"] += h.market_value
            choices.append((stamp.date(), False, AssetMark(
                amount, f"最近原生资产观察 {stamp:%Y-%m-%d %H:%M} BJT（Run {run.id}）；"
                        "持仓完整性及期间本金未核验", dict(categories), evidence_refs=(f"Run {run.id}",))))
        except INVALID:
            continue
    return max(choices, key=lambda entry: entry[:2])[2] if choices else None


def _binance_mark(session, run, receipt, day, rate, fx_basis):
    """Use each underlying snapshot once. This is a mark, never movement evidence."""
    scope = receipt["binance_valuation"]
    if (not isinstance(scope, dict) or receipt["source"] != "binance_spot_account" or run.broker != "binance"
            or scope.get("scope") != "REGISTERED_WALLETS" or scope.get("receipt_basis") != "REFERENCE_ONLY"
            or scope.get("positions_counted_once") is not True
            or run.sync_source != "api" or scope["schema"] != "wp.binance.valuation.v1"
            or scope["status"] not in {"RECONCILED", "PARTIAL"} or rate <= 0):
        return None
    end = boundary(day)
    at = run.finished_at if run.finished_at.tzinfo else run.finished_at.replace(tzinfo=timezone.utc)
    if not end - DAY <= at < end:
        return None
    categories, components = defaultdict(Decimal), {}
    rows = session.query(PositionSnapshot).filter_by(run_id=run.id, broker=run.broker, account_id=run.account_id)
    assets = scope["assets"]
    if not isinstance(assets, dict) or not assets or not all(isinstance(v, dict) for v in assets.values()):
        return None
    for row in rows:
        if row.quantity == 0:
            continue
        asset = "USD" if row.symbol == "CASH-USD:US" else row.raw_symbol
        currency = "USD" if asset == "USD" else "USDT"
        if (not asset or asset.startswith("LD") or row.currency != currency
                or asset != "USD" and row.symbol != asset + ":CRYPTO"):
            return None
        if asset == "USD" and row.symbol != "CASH-USD:US":
            return None
        item = assets.get(asset)
        if not item or item.get("source_status") != "RECONCILED" or item.get("quote_asset") != currency:
            return None
        if any(item.get(k) is None for k in
               ("quantity", "price", "spot_quantity", "earn_quantity", "um_equity")):
            return None
        qty = _number(item["quantity"])
        px = _number(item["price"])
        parts = [_number(item[k]) for k in ("spot_quantity", "earn_quantity", "um_equity")]
        observed = _instant(item["observed_at"])
        quote_at = observed if asset in {"USD", "USDT"} else _instant(item.get("price_as_of"))
        if (min(parts) < 0 or qty != sum(parts) or qty <= 0 or px <= 0 or qty != row.quantity
                or px != row.current_price or (asset in {"USD", "USDT"} and px != 1)
                or not quote_at or not end - DAY <= quote_at <= at
                or row.symbol in components or not observed or not end - DAY <= observed <= at):
            return None
        if asset not in {"USD", "USDT"}:
            quote = receipt.get("asset_price_times", {}).get(row.symbol, {})
            if (quote.get("pair") != asset+"USDT" or quote.get("price_as_of") != item["price_as_of"]
                    or not 0 <= _number(quote["age_at_validation_ms"]) <= 300_000):
                return None
        category = "BTC" if asset == "BTC" else "CASH" if asset in {"USD", "USDT"} else "OTHER"
        value = qty * px
        categories[category] += value * rate
        components[row.symbol] = ComponentMark(currency, qty, px, value, rate, category, row.symbol,
                                               f"BINANCE_UNDERLYING:{quote_at.isoformat()}", fx_basis)
    if not components:
        return None
    complete = (scope["status"] == "RECONCILED" and receipt.get("complete") is True
                and all(_number(r["quantity"]) == 0 or ("CASH-USD:US" if a == "USD" else a+":CRYPTO") in components
                        for a, r in assets.items()))
    return AssetMark(sum(categories.values()), f"同户已核底层资产（Run {run.id}），现货、活期与合约净权益按币种合并，"
                     "理财凭证不另计；钱包位置不证明策略归属、期间本金或收益" + ("" if complete else "；仅已核小计"),
                     dict(categories), complete=complete, evidence_refs=(f"Run {run.id}",),
                     instruments=components)


def broker_mark(session, pid, folder, source, owner, day, rates):
    native, book = owner
    rate_day,rate_at,rate = rates(day-DAY)
    fx_basis=f"USD:CNY:{rate_day}/{rate_at}"
    if source == "BINANCE_SPOT":
        run = runs(session, pid, source, native, day-DAY, day).first()
        receipt = json.loads(run.context_json) if run else {}
        if "binance_valuation" in receipt:
            return _binance_mark(session, run, receipt, day, rate, fx_basis)
        values = spot_value(session, run)
        categories = defaultdict(Decimal)
        for key, (quantity, price) in values.items():
            categories["BTC" if key == "BTC:CRYPTO" else "CASH"] += quantity * price * rate
        instruments = {key: ComponentMark("USDT", quantity, price, quantity*price, rate, "BTC", key,
                                         f"SPOT_INVENTORY:{run.finished_at.isoformat()} UTC",fx_basis)
                       for key, (quantity, price) in values.items() if key == "BTC:CRYPTO"}
        return AssetMark(sum(categories.values()), f"现货库存 {run.finished_at:%Y-%m-%d %H:%M} UTC，USDT 按美元平价",
                         dict(categories), evidence_refs=(f"Run {run.id}",),
                         native_balances={"USDT": sum(q*p for key, (q,p) in values.items() if key != "BTC:CRYPTO")},
                         fx_rates={"USDT": rate}, instruments=instruments)

    daily = max((d for d in book.daily if day-5*DAY <= d.day < day), key=lambda d: d.day, default=None)
    if daily is None:
        return None
    categories = defaultdict(Decimal)
    instruments = None
    try:
        lots, lot_ref = endpoint(session, pid, folder, source, owner, day)
        for key, lot in lots.items():
            if lot.quantity > 0 and lot.price > 0 and lot.value.is_finite():
                categories["BTC" if key == "BTC:CRYPTO" else lot.category or "OTHER"] += lot.value * rate
        # Flex lots and daily NAV must come from the same immutable report.
        # Tiger's old close-price view is deliberately not an attribution input.
        if source == "IBKR" and lot_ref == daily.sha:
            instruments = {key: ComponentMark("USD", lot.quantity, lot.price, lot.value, rate,
                           lot.category or "UNCLASSIFIED", str(lot.identity),
                           f"FLEX_MARK_PRICE_NY_DATE:{daily.day}",fx_basis) for key, lot in lots.items()}
    except INVALID:
        pass  # A qualified NAV remains useful without a usable category split.
    return AssetMark(daily.nav * rate, f"券商纽约日结 {daily.day}，按边界参考汇率折算", dict(categories), evidence_refs=(daily.sha,), instruments=instruments)


def marks(session, pid, folder, owners, day, rates):
    output = {}
    for source in SOURCES:
        try:
            if source in BANK_ITEMS:
                mark = bank_mark(session, pid, source, day, owners)
            elif source not in owners:
                continue
            elif source == "GUOJIN":
                mark = guojin_mark(session, pid, owners[source], day)
            else:
                mark = broker_mark(session, pid, folder, source, owners[source], day, rates)
        except INVALID:
            continue
        if mark is not None and mark.amount.is_finite():
            output[source] = mark
    return output
