"""Read separately qualified broker observations from the private release configuration."""

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import re
from zoneinfo import ZoneInfo

from app.shared_sqlite import private_file

from .daily_state import BJT
from .period_performance_contracts import BrokerCashPath, BrokerReference
from .sources import MAX_REPORT, number

NEW_YORK = ZoneInfo("America/New_York")
SALE_FEES = {"平台费", "结算费", "证监会费", "佣金"}
SYMBOL = re.compile(r"卖出-([A-Z][A-Z0-9.]{0,14})")


def _read(path):
    with private_file(path).open("rb") as stream:
        data = stream.read(MAX_REPORT + 1)
    if not data or len(data) > MAX_REPORT:
        raise ValueError("BROKER_REFERENCE_FILE_INVALID")
    return data


def _bound(entry):
    data = _read(entry["path"])
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError("BROKER_REFERENCE_HASH_MISMATCH")
    return json.loads(data, parse_float=Decimal)


def _instant(value, *, milliseconds=None):
    raw = str(value)
    if not re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?", raw) or (milliseconds is True and len(raw) != 13):
        raise ValueError("BROKER_REFERENCE_CLOCK_INVALID")
    amount = int(raw)
    if len(raw) == 13:
        return datetime.fromtimestamp(amount // 1000, timezone.utc) + timedelta(milliseconds=amount % 1000)
    return datetime.fromtimestamp(amount, timezone.utc)


def _ledger_day(value):
    return date.fromisoformat(value.replace("/", "-"))


def _trade_cash_path(sale, rows, withdrawals):
    match = SYMBOL.fullmatch(sale["desc"])
    contract = sale.get("contract_name")
    if match is None or not contract or sale["currency"] != "USD":
        return None
    day = _ledger_day(sale["business_date"])
    booked = _instant(sale["updated_at"])
    if booked.astimezone(BJT).date() != day:
        return None
    batch = [row for row in rows if row["business_date"] == sale["business_date"]
             and row.get("contract_name") == contract and row["desc"] == sale["desc"]
             and row["updated_at"] == sale["updated_at"] and row["currency"] == "USD"]
    if sorted(row["type"] for row in batch) != sorted(SALE_FEES | {"交易"}):
        return None
    credit = Decimal(number(sale["amount"], positive=True))
    fees = [-Decimal(number(row["amount"])) for row in batch if row["type"] in SALE_FEES]
    if any(fee < 0 for fee in fees) or sum(fees) >= credit:
        return None
    exchange = [row for row in rows if row["business_date"] == sale["business_date"]
                and row["desc"] == "USD兑HKD" and row["type"].startswith("换汇-")]
    debit = [row for row in exchange if row["type"] == "换汇-基础货币" and row["currency"] == "USD"]
    if len(exchange) != 2 or len(debit) != 1:
        return None
    usd, = debit
    hkd = next(row for row in exchange if row is not usd)
    conversion_at = _instant(usd["updated_at"])
    if (hkd["type"] != "换汇-报价货币" or hkd["currency"] != "HKD"
            or hkd["updated_at"] != usd["updated_at"] or conversion_at <= booked
            or conversion_at.astimezone(BJT).date() != day
            or -Decimal(number(usd["amount"])) != credit - sum(fees)):
        return None
    received = Decimal(number(hkd["amount"], positive=True))
    following = day + timedelta(days=1)
    ledger_withdrawals = [row for row in rows if row["type"] == "出金"
                          and _ledger_day(row["business_date"]) == following and row["currency"] == "HKD"
                          and Decimal(number(row["amount"])) == -received]
    confirmed = [row for row in withdrawals if row["type_desc"] == "出金" and row["completed_status"] is True
                 and _ledger_day(row["business_date"]) == following and row["currency"] == "HKD"
                 and Decimal(number(row["amount"])) == -received and row.get("ref_id")]
    if len(ledger_withdrawals) != 1 or len(confirmed) != 1:
        return None
    recorded = _instant(confirmed[0]["updated_at"], milliseconds=True)
    if recorded != _instant(ledger_withdrawals[0]["updated_at"]) or recorded.astimezone(BJT).date() != following:
        return None
    return BrokerCashPath(
        instrument_ref=match[1] + ":US", sale_ledger_date=day, sale_ledger_updated_at=booked,
        sale_currency="USD", sale_credit=credit, fees=sum(fees),
        exchange_ledger_updated_at=conversion_at, exchange_out=credit - sum(fees),
        exchange_in_currency="HKD", exchange_in=received, withdrawal_date=following,
        withdrawal_recorded_at=recorded, withdrawal=received,
    )



def _cash_paths(entry, period, instrument):
    rows = _bound(entry["ledger"])
    withdrawals = _bound(entry["funding"])["matches"]
    if not isinstance(rows, list) or not isinstance(withdrawals, list) or len(rows) > 1000 or len(withdrawals) > 1000:
        raise ValueError("BROKER_REFERENCE_RANGE_INVALID")
    paths = []
    for sale in rows:
        if sale["type"] == "交易":
            if chain := _trade_cash_path(sale, rows, withdrawals):
                paths.append(chain)
    exchanges = Counter(path.exchange_ledger_updated_at for path in paths)
    outflows = Counter(path.withdrawal_recorded_at for path in paths)
    return [path for path in paths if exchanges[path.exchange_ledger_updated_at] == 1
            and outflows[path.withdrawal_recorded_at] == 1 and
            period.start <= path.sale_ledger_date < path.withdrawal_date < period.end
            and (instrument is None or instrument == path.instrument_ref)]


def _tiger_reference(entry, request, period):
    analytics = _bound(entry["analytics"])
    history = analytics["history"]
    if not 1 <= len(history) <= 370:
        raise ValueError("BROKER_REFERENCE_RANGE_INVALID")
    days = [_instant(row["date"], milliseconds=True).astimezone(NEW_YORK).date() for row in history]
    if days != sorted(set(days)) or days[0] >= period.end or days[-1] < period.start:
        return None
    hashes = [entry["analytics"]["sha256"]]
    paths = []
    if "ledger" in entry and "funding" in entry:
        try:
            paths = _cash_paths(entry, period, request.instrument_ref)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            paths = []
        if paths:
            hashes.extend((entry["ledger"]["sha256"], entry["funding"]["sha256"]))
    summary = analytics["summary"]
    return BrokerReference(
        source="TIGER", account_ref=entry["account_ref"], start_date=days[0],
        end_date_inclusive=days[-1], report_timezone="America/New_York", currency="USD",
        pnl=number(summary["pnl"]), pnl_percentage=number(summary["pnl_percentage"]),
        annualized_return=number(summary["annualized_return"]), source_sha256=tuple(hashes), cash_paths=tuple(paths),
    )


def load_broker_reference(path, portfolio_id, request, result):
    try:
        catalog = json.loads(_read(path))
        if type(catalog["portfolio_id"]) is not int or catalog["portfolio_id"] != portfolio_id:
            return ()
        entries = catalog["references"]
        if catalog["version"] != 1 or not isinstance(entries, list) or len(entries) > 20:
            return ()
    except (OSError, ValueError, KeyError, TypeError):
        return ()
    accounts = {account.account_ref for source in result.sources if source.source == "TIGER"
                for account in source.accounts}
    if request.account_ref:
        accounts.intersection_update({request.account_ref})
    references = []
    for entry in entries:
        try:
            if (entry["source"] != "TIGER" or entry["account_ref"] not in accounts
                    or entry["currency"] != "USD"):
                continue
            reference = _tiger_reference(entry, request, result.effective_period or result.requested_period)
            if reference is not None:
                references.append(reference)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            continue
    return tuple(references)
