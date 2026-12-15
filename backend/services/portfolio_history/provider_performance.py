"""Broker report facts for period performance, independent of position valuation."""

from collections import Counter
from datetime import date, datetime
from decimal import Decimal
import csv
import hashlib
import re

from .daily_state import BJT
from .sources import MAX_EVENTS, MAX_REPORT, number, timestamp
from services.broker_sync.snowball.flex_client import parse_xml


def _clock(value, zone):
    stamp = timestamp(value, zone, date_only=True)
    if len(stamp) == 10:
        return stamp, None
    return datetime.fromisoformat(stamp).astimezone(BJT).date().isoformat(), stamp


def _summary_line(row, fields):
    return {field: row.get(field) for field in fields}


def _events_unique(events):
    unique = {}
    for item in events:
        key = item["kind"], item["economic_id"]
        if key in unique and unique[key] != item:
            raise ValueError("PERFORMANCE_EVENT_CONFLICT")
        unique[key] = item
    if len(unique) > MAX_EVENTS:
        raise ValueError("HISTORY_QUERY_LIMIT")
    return sorted(unique.values(), key=lambda x: (x["business_date"], x["economic_id"]))


def _activity_fx(statement, currency, business_day):
    """Use a broker conversion only when the report explicitly labels the event's date."""
    if currency == "CNY":
        return None
    rows = statement.findall("ConversionRates/ConversionRate")
    target = {}
    for source in (currency, "CNY"):
        found = [r for r in rows if r.get("fromCurrency") == source and r.get("toCurrency") == "USD"
                 and date.fromisoformat(r.get("reportDate", "")) == date.fromisoformat(business_day)]
        if source == "USD":
            target[source] = Decimal(1)
        elif len(found) == 1:
            target[source] = Decimal(number(found[0].get("rate"), positive=True))
    if len(target) != 2:
        return None
    return {"pair": currency + "/CNY", "source": "ibkr-flex-native-conversion",
            "rate_date": business_day, "rate": number(target[currency] / target["CNY"], positive=True)}


def _matches_funding_leg(cash, amount, funds, account_base):
    if funds.get("activityCode") != ("DEP" if amount > 0 else "WITH"):
        return False
    try:
        posted = Decimal(number(funds.get("amount")))
        if posted * amount <= 0:
            return False
        if funds.get("currency") == cash.get("currency"):
            return posted == amount
        if not account_base or funds.get("currency") != account_base:
            return False
        rate = Decimal(number(cash.get("fxRateToBase"), positive=True))
        # FX translation may round to half one minor unit in a USD base report.
        return account_base == "USD" and abs(posted - amount * rate) <= Decimal("0.005")
    except (TypeError, ValueError):
        return False



def parse_ibkr_performance(data, account, *, zone, requested_start, requested_end):
    """Verify daily Flex statements and separate NAV, cash, settlement and booked events."""
    root = parse_xml(data)
    statements = root.findall("FlexStatements/FlexStatement")
    if root.tag != "FlexQueryResponse" or root.get("type") != "AF" or not statements:
        raise ValueError("PERFORMANCE_REPORT_TYPE_INVALID")
    events, days, nav, issues = [], {}, {}, set()
    for statement in statements:
        if statement.get("accountId") != account:
            raise ValueError("HISTORY_OWNER_UNPROVEN")
        for item in statement.iter():
            if "accountId" in item.attrib and item.get("accountId") != account:
                raise ValueError("HISTORY_OWNER_UNPROVEN")
        day = date.fromisoformat(statement.get("toDate") or "")
        if (day != date.fromisoformat(statement.get("fromDate") or "") or day.isoformat() in days
                or not requested_start <= day <= requested_end):
            raise ValueError("HISTORY_COVERAGE_INVALID")
        equity = statement.findall("EquitySummaryInBase/EquitySummaryByReportDateInBase")
        cash = statement.findall("CashReport/CashReportCurrency")
        if not equity or not cash:
            raise ValueError("PERFORMANCE_REPORT_REQUIRED_SECTIONS_MISSING")
        currencies = {row.get("currency") for row in equity}
        account_base = next(iter(currencies)) if len(currencies) == 1 else None
        for row in equity:
            point = date.fromisoformat(row.get("reportDate") or "")
            if point > day:
                raise ValueError("HISTORY_COVERAGE_INVALID")
            key = point.isoformat(), row.get("currency"), row.get("model")
            value = _summary_line(row, ("currency", "model", "cash", "stock", "total", "interestAccruals", "dividendAccruals"))
            if key in nav and nav[key] != value:
                raise ValueError("PERFORMANCE_NAV_CONFLICT")
            nav[key] = value
        funds = statement.findall("StmtFunds/StatementOfFundsLine")
        cash_rows = statement.findall("CashTransactions/CashTransaction")
        deposits = Counter()
        for row in cash_rows:
            kind = {"Deposits/Withdrawals": "EXTERNAL_CASH", "Dividends": "DIVIDEND",
                    "Broker Interest Received": "INTEREST", "Broker Interest Paid": "FINANCING_INTEREST",
                    "Other Fees": "FEE", "Withholding Tax": "TAX"}.get(row.get("type"))
            currency = row.get("currency")
            amount = Decimal(number(row.get("amount")))
            if kind is None or not amount or not row.get("transactionID"):
                issues.add("IBKR_CASH_EVENT_UNMAPPED")
                continue
            if kind == "EXTERNAL_CASH":
                ids = {row.get("transactionID"), row.get("actionID")} - {None, "", "0"}
                matches = [r for r in funds if r.get("activityCode") in {"DEP", "WITH"}
                           and ids & ({r.get("transactionID"), r.get("actionID")} - {None, "", "0"})]
                if len(matches) != 1:
                    issues.add("IBKR_EXTERNAL_CASH_ID_UNRECONCILED")
                    continue
                if not _matches_funding_leg(row, amount, matches[0], account_base):
                    issues.add("IBKR_EXTERNAL_CASH_CONFLICT")
                    continue
                deposits[(currency, "deposits" if amount > 0 else "withdrawals")] += amount
            raw_time = row.get("dateTime")
            business_day, event_at = _clock(raw_time, zone)
            if kind != "EXTERNAL_CASH" and not event_at:
                # A New York date-only posting can straddle a Shanghai boundary.
                issues.add("IBKR_CASH_DATE_ONLY")
                continue
            if kind == "EXTERNAL_CASH" and not event_at:
                issues.add("IBKR_EXTERNAL_CASH_CLOCK_UNPROVEN")
                continue
            event = {"economic_id": row.get("transactionID"), "source_event_id": row.get("transactionID"),
                     "kind": kind, "business_date": business_day, "event_at": event_at, "currency": currency,
                     "native_amount": number(amount), "direction": "IN" if amount > 0 else "OUT"}
            if fx := _activity_fx(statement, currency, business_day):
                event["fx_ref"] = fx
            if row.get("conid") not in (None, "", "0"):
                # The normal B2 path supplies instrument identity. Do not guess here.
                issues.add("IBKR_SECURITY_CASHFLOW_REQUIRES_B2_IDENTITY")
                continue
            events.append(event)
        for (currency, field), total in deposits.items():
            balances = [r for r in cash if r.get("currency") == currency and r.get("levelOfDetail") == "Currency"]
            if len(balances) != 1 or Decimal(number(balances[0].get(field))) != total:
                raise ValueError("IBKR_CASH_REPORT_MISMATCH")
        if any(r.get("activityCode") in {"ADJ", "ACAT", "XFER"} for r in funds):
            issues.add("IBKR_FUNDS_MOVEMENT_REVIEW")
        days[day.isoformat()] = {
            "cash": [_summary_line(r, ("currency", "levelOfDetail", "model", "endingCash", "endingSettledCash",
                                       "deposits", "withdrawals", "accountTransfers", "internalTransfers")) for r in cash],
            "fx": [_summary_line(r, ("fromCurrency", "toCurrency", "reportDate", "rate"))
                   for r in statement.findall("ConversionRates/ConversionRate")],
            "executions": len(statement.findall("Trades/Trade")),
            "transfers": len(statement.findall("Transfers/*")) + len(statement.findall("TradeTransfers/*")),
            "unsettled_transfers": len(statement.findall("UnsettledTransfers/*")),
            "corporate_actions": len(statement.findall("CorporateActions/*")),
        }
    return {"source_sha256": hashlib.sha256(data).hexdigest(),
            "days": days, "nav": [{"report_date": key[0], **value} for key, value in sorted(nav.items())],
            "events": _events_unique(events), "issues": sorted(issues)}


def _plain(value):
    value = value.strip()
    return value[2:-1] if value.startswith('="') and value.endswith('"') else value


def _guojin_sell(row, ref, market, trade_day):
    """Project a proved sale using the trade currency, independent of settled cash."""
    listing = {"上海Ａ股": ("SH", "CNY", 6), "深圳Ａ股": ("SZ", "CNY", 6),
               "沪HK": ("HK", "HKD", 5), "深HK": ("HK", "HKD", 5)}.get(market)
    if listing is None or not ref:
        return None
    suffix, currency, digits = listing
    symbol = _plain(row.get("证券代码") or "")
    if re.fullmatch(rf"[0-9]{{{digits}}}", symbol) is None:
        return None
    try:
        quantity = -Decimal(number(row.get("成交数量")))
        price = Decimal(number(row.get("成交均价"), positive=True))
    except (ValueError, TypeError, ArithmeticError):
        return None
    if quantity <= 0:
        return None
    return {"economic_id": "funds:" + ref, "source_event_id": ref, "kind": "EXECUTION",
            "business_date": trade_day.isoformat(), "currency": currency, "direction": "SELL",
            "instrument_ref": f"{symbol}:{suffix}", "quantity": number(quantity), "price": number(price),
            "native_amount": number(price * quantity)}


def parse_guojin_performance(data, shareholders, *, start, end):
    """Read a native GB18030 tab export without interpreting spreadsheet formulas."""
    if not data or len(data) > MAX_REPORT or not shareholders or start >= end:
        raise ValueError("PERFORMANCE_EVIDENCE_INVALID")
    fields = {"日期", "成交日期", "操作", "发生金额", "本次金额", "交易市场", "股东帐户", "货币单位"}
    settlement_fields = {"成交日期", "成交时间", "操作", "成交编号", "成交数量", "发生金额", "交易市场", "股东帐户"}
    reader = csv.DictReader(data.decode("gb18030").splitlines(), delimiter="\t")
    columns = {x for x in reader.fieldnames or () if x}
    settlement = "日期" not in columns and settlement_fields <= columns
    if not settlement and not fields <= columns:
        raise ValueError("PERFORMANCE_REPORT_TYPE_INVALID")
    rows, cash_rows, events, counts, issues = [], [], [], Counter(), set()
    ledger_refs = {}
    matched = 0
    for row in reader:
        day = date.fromisoformat(row["成交日期" if settlement else "日期"])
        operation = _plain(row["操作"])
        trade_day = None
        if not settlement and operation == "证券卖出":
            try:
                trade_day = date.fromisoformat(row.get("成交日期") or "")
            except ValueError:
                pass
        posted = start <= day < end
        traded = trade_day is not None and start <= trade_day < end
        if not posted and not traded:
            continue
        if posted:
            cash_rows.append(row)
        owner, market = (_plain(row[k]) for k in ("股东帐户", "交易市场"))
        amount = Decimal(number(row["发生金额"]))
        counts[(day.isoformat(), market, operation)] += 1
        rows.append(row)
        if not owner or owner not in shareholders:
            issues.add("GUOJIN_ROW_OWNER_UNVERIFIED")
            continue
        matched += 1
        if settlement:
            if operation not in {"交收资金冻结", "交收资金冻结取消"} or amount or Decimal(number(row["成交数量"])):
                issues.add("GUOJIN_SETTLEMENT_REQUIRES_REVIEW")
            continue
        if row["货币单位"] != "人民币":
            raise ValueError("PERFORMANCE_CURRENCY_UNPROVEN")
        ref = _plain(row.get("流水号") or "")
        if ref:
            prior = ledger_refs.setdefault(ref, row)
            if prior is not row and prior != row:
                raise ValueError("PERFORMANCE_EVENT_CONFLICT")
        kind = {"银行转取": "EXTERNAL_CASH", "银行转存": "EXTERNAL_CASH", "港股通组合费补扣": "FEE",
                "港股通组合费收取": "FEE", "红利入账": "DIVIDEND", "红利税": "TAX"}.get(operation)
        if operation == "证券卖出" and trade_day is not None:
            if not traded:
                continue
            if amount > 0 and (event := _guojin_sell(row, ref, market, trade_day)):
                events.append(event)
                continue
        # A bank line with no shareholder belongs to the account cash ledger only
        # after an independent export-owner receipt, not through a guessed owner.
        if kind and ref and owner and amount:
            events.append({"economic_id": "funds:" + ref, "source_event_id": ref, "kind": kind,
                           "business_date": day.isoformat(), "currency": "CNY", "native_amount": number(amount),
                           "direction": "IN" if amount > 0 else "OUT"})
        else:
            issues.add("GUOJIN_EXECUTION_CASH_OR_OWNER_REVIEW")
    if len(rows) > MAX_EVENTS:
        raise ValueError("HISTORY_QUERY_LIMIT")
    cash_chain = (None if settlement else sum(
        Decimal(number(b["本次金额"])) - Decimal(number(a["本次金额"])) == Decimal(number(b["发生金额"]))
        for a, b in zip(cash_rows, cash_rows[1:])))
    if rows and not matched:
        raise ValueError("HISTORY_OWNER_UNPROVEN")
    return {"source_sha256": hashlib.sha256(data).hexdigest(), "rows": len(rows),
            "owner_matched_rows": matched, "counts": dict(counts), "cash_chain": cash_chain,
            "events": _events_unique(events), "issues": sorted(issues)}
