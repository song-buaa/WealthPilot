from datetime import timedelta
from decimal import Decimal
import json

import pytest

from backend.services.portfolio_history.tiger_ledger import read_tiger_ledger
from tests.test_tiger_sale_evidence import ALIASES, END, page, store, read


def ledger(path, aliases=ALIASES):
    return read_tiger_ledger(path, 1, "b", aliases, END, END + timedelta(days=1))


def details():
    rows = page()
    for label, currency, amount, desc in (
        ("换汇-基础货币", "USD", -10, "USD兑HKD"), ("换汇-报价货币", "HKD", 78, "USD兑HKD"),
        ("分红", "USD", 3, "XYZ-DIVIDEND"), ("分红税", "USD", -.3, "XYZ-DIVIDEND"),
        ("出金", "HKD", -78, "private")):
        rows.append(dict(rows[0], id=str(len(rows)), type=label, currency=currency,
                         amount=amount, desc=desc, contract_name=None))
    for row in rows:
        row["item_count"] = len(rows)
    return rows


def test_bound_observations_only(tmp_path):
    store(tmp_path, details())
    result = ledger(tmp_path)
    assert len(result) == len({r["event_ref"] for r in result}) == 10
    assert all(r["source_business_date"] == END.isoformat() and r["time_precision"] == "DATE"
               and r["time_zone"] == "America/New_York" and "event_at" not in r for r in result)
    assert "private" not in json.dumps(result)
    sale, = [r for r in result if r["kind"] == "SALE_CREDIT"]
    assert sale["event_ref"] == read(tmp_path)[0]["event_ref"] and sale["amount"] == "100"
    assert "quantity" not in sale and "commission" not in sale
    assert sum(Decimal(r["amount"]) for r in result if r["kind"] == "FEE") == Decimal("-1.25")
    assert sorted(r["kind"] for r in result if r["symbol"] == "XYZ") == [
        "DIVIDEND", "FEE", "FEE", "FEE", "FEE", "SALE_CREDIT", "TAX"]
    fx = [r for r in result if r["kind"] == "FX_LEG"]
    assert len(fx) == 2 and fx[0]["fx_pair_ref"] == fx[1]["fx_pair_ref"]
    assert [leg["amount"] for r in fx for leg in r["legs"]] == ["-10", "78"]
    transfer, = [r for r in result if r["kind"] == "CASH_TRANSFER"]
    assert transfer["transfer_scope"] == "UNKNOWN" and transfer["amount"] == "-78"
    assert not ledger(tmp_path, {("TIGER", "other"): {"b"}})
    assert not ledger(tmp_path, {**ALIASES, ("TIGER", "other"): {"b", "c"}})
    assert not read_tiger_ledger(tmp_path, 1, "b", ALIASES, END - timedelta(days=1), END)
    store(tmp_path, details(), END + timedelta(days=1))
    assert ledger(tmp_path) == result


@pytest.mark.parametrize("change", ["missing", "amount", "hash"])
def test_bad_overlapping_ledger(tmp_path, change):
    rows = page()
    store(tmp_path, rows)
    if change == "hash":
        path, = tmp_path.iterdir()
        path.write_text(path.read_text().replace("XYZ", "ABC"))
    else:
        if change == "missing":
            rows.pop()
            for row in rows:
                row["item_count"] = len(rows)
        else:
            rows[0]["amount"] += 1
        store(tmp_path, rows, END + timedelta(days=1))
    assert not ledger(tmp_path)


@pytest.mark.parametrize("edit", [dict(updated_at=None), dict(currency="USD"), dict(amount=-78),
                                  dict(updated_at=123), dict(desc="unverified")])
def test_unverified_pair_not_linked(tmp_path, edit):
    rows = details()
    rows[6].update(edit)
    store(tmp_path, rows)
    result = ledger(tmp_path)
    assert len(result) == 10 and all(not r["fx_pair_ref"] and not r["legs"] for r in result)
