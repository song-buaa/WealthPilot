"""Read Tiger SEC cash rows by native business date, never as BJT executions."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json
import re

from .estimate_archive import (_check_page, _ledger_path, _read, _ledger_day,
                               SALE_FEES, SYMBOL, owner_digest)
from .sources import dumps, number


def _ref(owner, key):
    return sha256(dumps([owner, key]).encode()).hexdigest()


def _project(row, owner, account_ref, digest):
    kind, symbol = "UNKNOWN", None
    label, ccy = row["type"], row["currency"]
    if not re.fullmatch("[A-Z]{3}", ccy):
        raise ValueError("TIGER_LEDGER_CURRENCY")
    amount = Decimal(number(row["amount"]))
    desc = row.get("desc") or ""
    sale = SYMBOL.fullmatch(desc)
    if sale and row.get("contract_name") and ccy == "USD":
        if label == "交易" and amount > 0:
            kind, symbol = "SALE_CREDIT", sale[1]
        elif label in SALE_FEES and amount <= 0:
            kind, symbol = "FEE", sale[1]
    elif label in ("分红", "分红税") and ccy == "USD":
        dividend = re.fullmatch(r"([A-Z][A-Z0-9.]{0,14})-DIVIDEND", desc)
        if dividend and (label == "分红" and amount > 0 or label == "分红税" and amount < 0):
            kind, symbol = ("DIVIDEND" if label == "分红" else "TAX"), dividend[1]
    elif (label == "出金" and amount < 0) or (label == "入金" and amount > 0):
        kind = "CASH_TRANSFER"
    elif label in ("换汇-基础货币", "换汇-报价货币") and amount:
        kind = "FX_LEG"
    return dict(account_ref=account_ref, source_business_date=_ledger_day(row["business_date"]).isoformat(),
                time_zone="America/New_York", time_precision="DATE", currency=ccy, amount=number(amount),
                kind=kind, type=label if kind != "UNKNOWN" else "UNKNOWN", symbol=symbol,
                event_ref=_ref(owner, row["id"]), source_sha256=digest,
                transfer_scope="UNKNOWN" if kind == "CASH_TRANSFER" else None,
                fx_pair_ref=None, legs=())


def _pairs(rows, owner):
    # Update stamp disambiguates a ledger group only. No transaction time or CNY rate inferred.
    groups = defaultdict(list)
    for raw, item in rows:
        if item["kind"] == "FX_LEG" and raw.get("updated_at"):
            groups[item["source_business_date"], raw["updated_at"], raw.get("desc")].append(item)
    for (_, _, desc), group in groups.items():
        if len(group) != 2:
            continue
        base, quote = sorted(group, key=lambda item: item["type"])
        if (base["type"] != "换汇-基础货币" or quote["type"] != "换汇-报价货币"
                or base["currency"] == quote["currency"]
                or desc != base["currency"] + "兑" + quote["currency"]
                or Decimal(base["amount"]) * Decimal(quote["amount"]) >= 0):
            continue
        base["fx_pair_ref"] = quote["fx_pair_ref"] = _ref(owner, [base["event_ref"], quote["event_ref"]])
        base["legs"] = tuple({k: leg[k] for k in ("currency", "amount", "event_ref")} for leg in (base, quote))


def read_tiger_ledger(folder, portfolio_id, account_ref, aliases, start, end):
    """Known raw rows in NY [start,end); () never asserts zero or complete coverage.

    Do not add these rows to executions, aggregate fees from read_tiger_sales,
    or count FX legs a second time. No identity inference from descriptions.
    """
    if not account_ref or not 0 < (end - start).days <= 366:
        return ()
    owners = [native for (src, native), refs in aliases.items() if src == "TIGER" and account_ref in refs]
    if len(owners) != 1 or aliases["TIGER", owners[0]] != {account_ref}:
        return ()
    owner = owner_digest(portfolio_id, "TIGER", owners[0], account_ref)
    found = {}
    try:
        for offset in range((end - start).days + 13):
            day = start + timedelta(days=offset)
            try:
                data = json.loads(_read(_ledger_path(folder, owner, day)))
            except FileNotFoundError:
                continue
            digest = sha256(data["payload"].encode()).hexdigest()
            raw = json.loads(data["payload"], parse_float=Decimal)
            if digest != data["sha256"] or raw["owner"] != owner or raw["end"] != day.isoformat():
                return ()
            _check_page(raw["rows"], day)
            pairs = []
            for row in raw["rows"]:
                if any(str(row[k]) != str(owners[0]) for k in ("account", "account_id") if k in row):
                    return ()
                if start <= _ledger_day(row["business_date"]) < end:
                    pairs.append((row, _project(row, owner, account_ref, digest)))
            _pairs(pairs, owner)
            page = {item["event_ref"]: item for _, item in pairs}
            for key, prior in found.items():
                if prior["source_business_date"] >= (day - timedelta(days=13)).isoformat():
                    if key not in page or prior != dict(page[key], source_sha256=prior["source_sha256"]):
                        return ()
            for key, item in page.items():
                if found.setdefault(key, item)["source_business_date"] != item["source_business_date"]:
                    return ()
        return tuple(sorted(found.values(), key=lambda x: (x["source_business_date"], x["event_ref"])))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError, OverflowError):
        return ()
