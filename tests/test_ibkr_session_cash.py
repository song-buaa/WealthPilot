"""The broker label is not the gain clock. Synthetic native legs only."""
from datetime import date, datetime, timezone
from decimal import Decimal as D
import json
from types import SimpleNamespace as N
from xml.etree.ElementTree import Element, SubElement

import pytest

from backend.services.portfolio_history import ibkr_session_cash as overlap
from backend.services.portfolio_history.period_performance_contracts import Period


def statement():
    root = Element("FlexStatement")
    SubElement(root, "Trades")
    cash = SubElement(root, "CashTransactions")
    for n, (action, amount) in enumerate([("Dividends", "20"), ("Withholding Tax", "-2")]):
        SubElement(cash, "CashTransaction", transactionID=str(n), conid="1", type=action,
                   reportDate="20250304", dateTime="20250304;19:15:00", amount=amount,
                   levelOfDetail="DETAIL", currency="USD")
    report = SubElement(root, "CashReport")
    for ccy in ("USD", "BASE_SUMMARY", "HKD"):
        SubElement(report, "CashReportCurrency", currency=ccy, deposits="0",
                   netTradesSales="0", netTradesPurchases="0", commissions="0", brokerInterest="0", otherFees="0",
                   startingCash="2" if ccy == "USD" else "0", endingCash="20" if ccy == "USD" else "0",
                   dividends="20" if ccy == "USD" else "0", withholdingTax="-2" if ccy == "USD" else "0")
    return root


DAY = date(2025, 3, 4)
WINDOW = Period(start=DAY+overlap.DAY, end=DAY+2*overlap.DAY)


def legs(source):
    return overlap._legs(source, N(day=DAY), WINDOW, {"1": D(4)}, "holder")


def test_ny_detail_uses_real_business_clock_and_refuses_unbound_or_duplicate_lines():
    source = statement()
    lines, funding, totals = legs(source)
    assert not funding and {l["business_date"] for l in lines} == {WINDOW.start.isoformat()}
    assert {l["kind"] for l in lines} == {"DIVIDEND", "TAX"}
    assert overlap._native_summary(source, N(flow=0), totals) == ({"USD": D(2), "HKD": D(0)},
                                                                 {"USD": D(20), "HKD": D(0)})
    source.find("CashReport")[0].set("dividends", "18")
    with pytest.raises(ValueError):
        overlap._native_summary(source, N(flow=0), totals)
    source.find("CashReport")[0].set("dividends", "20")
    source.find("CashReport")[0].set("endingCash", "22")
    with pytest.raises(ValueError):
        overlap._native_summary(source, N(flow=0), totals)
    for key, value in (("dateTime", "20250304"), ("dateTime", "20250304;09:15:00"),
                       ("conid", "2"), ("currency", "HKD"), ("transactionID", "1"),
                       ("type", "Deposits/Withdrawals"), ("amount", "-20")):
        xml = statement()
        xml.find("CashTransactions")[0].set(key, value)
        with pytest.raises(ValueError):
            legs(xml)
    SubElement(source.find("Trades"), "Trade")
    with pytest.raises(ValueError):
        legs(source)


def test_missing_zero_line_never_erases_non_zero_or_transforms_currencies():
    assert overlap._agrees({"USD": D("7.45")}, {"USD": D("7.449"), "HKD": D(0)})
    assert not overlap._agrees({"USD": D("7.45")}, {"USD": D("7.445")})
    assert not overlap._agrees({"USD": D("7.45")}, {"USD": D("7.45"), "HKD": D(".001")})
    assert not overlap._agrees({"CNY": D("7.45")}, {"USD": D("7.45")})


def test_accrual_release_must_match_every_checkpoint_and_cannot_create_new_return():
    lines, _, _ = legs(statement())
    runs = {}
    def mark(run, at, amount, accrual):
        stamp = datetime.fromisoformat(at).replace(tzinfo=timezone.utc).isoformat()
        record = dict(currency="USD", tag="AccruedDividend", amount=str(accrual), observed_at=stamp,
                      effective_at=None)
        runs[run] = N(context_json=json.dumps(dict(native_account_observations=[record],
                                                  native_net_liquidation=dict(observed_at=stamp))))
        return N(observed_at=at, cash={"USD": D(amount)}, run_id=run)
    first = mark(1, "2025-03-04T16:00:01", 2, 19)
    first.cash["HKD"] = D(0)
    pre = mark(2, "2025-03-04T19:00:00", 2, 19)
    post = mark(3, "2025-03-05T01:00:01", 20, 1)
    last = mark(4, "2025-03-05T16:00:02", 20, 1)
    read = lambda: overlap.check_bookings(N(get=lambda _, n: runs[n]), first, last, [pre, post], lines)
    assert read() is None
    pre.cash["USD"] += 1
    with pytest.raises(ValueError):
        read()
    pre.cash["USD"] -= 1
    post.cash["USD"] -= 1
    with pytest.raises(ValueError):
        read()
    post.cash["USD"] += 1
    mark(4, last.observed_at, 20, 19)
    with pytest.raises(ValueError):
        read()


def test_late_tail_qualification_requires_clocks_and_refuses_cutoff_conflict():
    xml = Element("FlexStatement", toDate="20250305")
    fills = SubElement(xml, "Trades")
    cash = SubElement(xml, "CashTransactions")
    close = N(observed_at="2025-03-05T16:00:02")
    entry = SubElement(fills, "Trade", reportDate="20250305", dateTime="20250305;11:20:00")
    SubElement(cash, "CashTransaction", reportDate="20250305", dateTime="20250305;20:20:00")
    assert overlap.verify_released_tail(xml, WINDOW, close) is None
    for time in ("20250305", "20250305;11:00:00", "20250305;11:00:01", "20250305;11:00:02",
                 "20250305;10:59:58", "20250306;19:00:00"):
        entry.set("dateTime", time)
        with pytest.raises(ValueError):
            overlap.verify_released_tail(xml, WINDOW, close)
    entry.set("dateTime", "20250305;11:01:00")
    entry.set("reportDate", "20250304")
    with pytest.raises(ValueError):
        overlap.verify_released_tail(xml, WINDOW, close)
    fills.clear()
    assert overlap.verify_released_tail(xml, WINDOW, close) is None
    xml.remove(cash)
    with pytest.raises(ValueError):
        overlap.verify_released_tail(xml, WINDOW, close)
