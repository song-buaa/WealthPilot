"""Boundary valuation for the six registered sources, independent of return eligibility."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json

from app.models import WealthItem, WealthItemSnapshot
from services.broker_sync.models import PositionSnapshot
from .daily_state import BANK_ITEMS, BJT, SOURCES
from .weekly_returns import DAY, INVALID, boundary, endpoint, fx, runs, spot_value, utc


@dataclass(frozen=True)
class AssetMark:
    amount: Decimal
    detail: str
    categories: dict[str, Decimal]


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
    total, notes = Decimal(0), []
    for item in items:
        # WealthService writes manual registration clocks in local Mini time.
        records = session.query(WealthItemSnapshot).filter(
            WealthItemSnapshot.item_id == item.id, WealthItemSnapshot.value_as_of < day,
            WealthItemSnapshot.created_at < cutoff.replace(tzinfo=None),
        ).order_by(WealthItemSnapshot.value_as_of.desc(), WealthItemSnapshot.created_at.desc(),
                   WealthItemSnapshot.id.desc())
        record = records.first()
        if record is None:
            return None
        amount = _number(record.value)
        note = (f"登记余额 {record.value_as_of}（录入 {_bjt(record.created_at):%m-%d %H:%M} BJT），"
                "沿用登记人民币等值")
        if source == "HSBC_ONE":
            from .hsbc_statement_update import snapshot_basis
            bank = snapshot_basis(session, item, record.id)
            if bank:
                when = bank.get("last_observed_at")
                when = datetime.fromisoformat(when).astimezone(BJT).strftime("%m-%d %H:%M BJT") if when else "无后续通知"
                basis = (f"汇丰人工确认 {bank['balance_date']}" if bank.get("balance_source") == "USER_CONFIRMED_CALIBRATION"
                         else f"汇丰结单 {bank['statement_date']}")
                note = (f"{basis}；观察 {when}；"
                        f"价值状态 {bank['quality']}（录入 {_bjt(record.created_at):%m-%d %H:%M} BJT）")
                if bank["issues"]:
                    note += "；" + "、".join(bank["issues"])
                if any(c["maturity_date"] and c["maturity_date"] < day.isoformat() for c in bank["components"]):
                    note += "；截止日前定存到期流转未核"
                total += amount
                notes.append(note)
                continue
        if (_bjt(item.updated_at) < cutoff and item.value_as_of == record.value_as_of
                and _number(item.current_value) == amount and item.original_value is not None):
            native = _number(item.original_value)
            note = (f"登记 {record.value_as_of}（录入 {_bjt(record.created_at):%m-%d %H:%M} BJT）"
                    f" {native:,.2f} {item.currency}")
            if item.currency != "CNY":
                try:
                    rate_day, _, rate = fx(session, pid, owners, day-DAY, currency=item.currency)
                    amount = native * rate
                    note += f"，按 {rate_day} 汇率 {rate} 折算"
                except ValueError:
                    note += f"，沿用登记折算（汇率日 {item.fx_rate_date or '未知'}）"
        if amount < 0:
            return None
        total += amount
        notes.append(note)
    return AssetMark(total, "；".join(notes) + "；银行流水未核验", {"CASH": total})


def guojin_mark(session, pid, owner, day):
    native, book = owner
    # Re-reading a sealed batch does not give it a new valuation date. A recent
    # reconciled aggregate may be useful even if the GUI cannot certify inventory.
    choices = []
    for window in book.reviewed:
        for as_of, amount in ((window.opening_date, window.opening), (window.closing_date, window.closing)):
            if day - 5*DAY <= as_of < day:
                choices.append((as_of, True, AssetMark(amount, f"已审核对账单 {as_of}，仅资产估值", {})))
    for run in runs(session, pid, "GUOJIN", native, day-5*DAY, day).limit(24):
        try:
            receipt = json.loads(run.context_json)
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
                        "持仓完整性及期间本金未核验", dict(categories))))
        except INVALID:
            continue
    return max(choices, key=lambda entry: entry[:2])[2] if choices else None


def broker_mark(session, pid, folder, source, owner, day, rates):
    native, book = owner
    rate = rates(day-DAY)[2]
    if source == "BINANCE_SPOT":
        run = runs(session, pid, source, native, day-DAY, day).first()
        values = spot_value(session, run)
        categories = defaultdict(Decimal)
        for key, (quantity, price) in values.items():
            categories["BTC" if key == "BTC:CRYPTO" else "CASH"] += quantity * price * rate
        return AssetMark(sum(categories.values()), f"现货库存 {run.finished_at:%Y-%m-%d %H:%M} UTC，USDT 按美元平价", dict(categories))

    daily = max((d for d in book.daily if day-5*DAY <= d.day < day), key=lambda d: d.day, default=None)
    if daily is None:
        return None
    categories = defaultdict(Decimal)
    try:
        lots, _ = endpoint(session, pid, folder, source, owner, day)
        for key, lot in lots.items():
            if lot.quantity > 0 and lot.price > 0 and lot.value.is_finite():
                categories["BTC" if key == "BTC:CRYPTO" else lot.category or "OTHER"] += lot.value * rate
    except INVALID:
        pass  # A qualified NAV remains useful without a usable category split.
    return AssetMark(daily.nav * rate, f"券商纽约日结 {daily.day}，按边界参考汇率折算", dict(categories))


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
