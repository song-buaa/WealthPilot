"""Synthetic arithmetic, clocks and source eligibility for the reviewed bank addendum."""
from datetime import datetime

import pytest

from backend.services.daily_wealth import bank_review as bank
from backend.services.daily_wealth.service import ReportError


def charge(**patch):
    event = dict(kind="CARD_CHARGE", item_id=41, amount="4.50",
                 business_at="2027-01-01T23:55:00+08:00", observed_at="2027-01-01T23:55:30+08:00",
                 account_ref="wealth:41", source_ref="fixture", balance_after=None,
                 time_precision="MINUTE", obligation_ref=None)
    return {**event, **patch}


BASE = dict(item_id=41, kind="LIABILITY", boundary="2026-12-31T22:09:00+08:00", amount="35.00")
CUT = datetime(2027, 1, 2, tzinfo=bank.BJT)


def test_replay_business_day_and_cash_roundtrip():
    first = charge()
    assert bank._replay(BASE, [first], CUT) == 3950
    assert bank._replay(BASE, [charge(source_ref="a"), charge(source_ref="b")], CUT) == 4400
    assert bank._replay(BASE, [], CUT) == 3500
    debit = charge(kind="EXTERNAL_OUT", amount="3.25")
    assert bank._replay({**BASE, "kind": "ASSET"}, [debit], CUT) == 3175


@pytest.mark.parametrize("patch", [
    {"business_at": "2027-01-01T16:00:00+00:00", "observed_at": "2027-01-02T00:00:04+08:00"},
    {"business_at": "2026-12-31T23:59:59+08:00"},
    {"observed_at": "2027-01-02T00:01:00+08:00"},
    {"business_at": "2027-01-01T10:00:00"},
    {"account_ref": "wealth:42"}, {"kind": "DUE"}, {"kind": "REPAYMENT_TOTAL"},
    {"kind": "CARD_PAYMENT", "amount": "40.00"},
])
def test_refuse_unknown_wrong_date_or_account(patch):
    with pytest.raises(ReportError):
        bank._replay(BASE, [charge(**patch)], CUT)


def test_two_legs_link_by_receipt_not_amount_or_minute():
    debit = charge(kind="EXTERNAL_OUT", posting_proof="p")
    leg = charge(kind="CARD_PAYMENT", funding_ref="key")
    bank._funding({"key": debit, "linked": leg})
    with pytest.raises(ReportError):
        bank._funding({"key": debit, "linked": leg, "again": leg})
    with pytest.raises(ReportError):
        bank._funding({"key": debit, "linked": dict(leg, source_ref="other")})
    with pytest.raises(ReportError):
        bank._funding({"key": debit, "linked": dict(leg, amount="2")})
    bank._funding({"key": debit, "linked": dict(leg, kind="REPAYMENT_PRINCIPAL",
                                              obligation_ref="invoice", amount="4.00")})


def test_receipt_legs_do_not_inflate_consumption():
    window = {"bank_notices": {"in": {"amount": 500, "count": 1}}, "observations": {}}
    events = dict(credit=charge(kind="EXTERNAL_IN", amount="5"), payment=charge(kind="CARD_PAYMENT"),
                  debit=charge(kind="EXTERNAL_OUT"), spend=charge(), leg=charge(kind="REPAYMENT_PRINCIPAL"))
    bank.reconcile(window, events)
    assert window["bank_notices"]["out"] == dict(count=1, amount=450)
    assert window["observations"] == {"card": dict(count=1, amount=450)}
    with pytest.raises(ReportError):
        bank.reconcile(window, events)


def test_scoped_rollup_reconciles_in_cents():
    rows = [dict(id=1, kind="asset", item_type="bank_cash", category="cash_deposits",
                 current_value=30, effective_included_in_net_worth=True),
            dict(id=2, kind="liability", category="credit_card", current_value=17,
                 effective_included_in_net_worth=True)]
    totals = dict(total_assets=30, total_liabilities=17, net_worth=13)
    summary = dict(**totals, asset_breakdown=[dict(category="cash_deposits", value=30)],
                   liability_breakdown=[dict(category="credit_card", value=17)])
    overview = {k+"_minor": val*100 for k, val in totals.items()}
    view = dict(totals=totals, views=dict(wealth_summary=summary, get_wealth_overview=overview,
                                         get_manual_wealth_items=dict(items=rows)))
    bank.apply_closing(view, {1: 1234, 2: 2700})
    assert overview == dict(total_assets_minor=1234, total_liabilities_minor=2700, net_worth_minor=-1466)
    assert rows[1]["current_value"] == summary["liability_breakdown"][0]["value"] == 27
    assert rows[0]["current_value"] == summary["asset_breakdown"][0]["value"] == 12.34
    assert totals["net_worth"] == -14.66


def test_receipt_set_and_snapshot_are_bound_together(monkeypatch):
    from app import shared_sqlite
    from pocs.poc02_wealth_mcp import reader
    from contextlib import nullcontext

    monkeypatch.setattr(shared_sqlite, "load_contract", lambda _: {"portfolio_id": 1})
    monkeypatch.setattr(reader, "readonly_snapshot", lambda *args: nullcontext(None))
    monkeypatch.setattr(bank, "_select", lambda *args: {})
    with pytest.raises(ReportError):
        bank.correction("db", "contract", 1, {"sha256": bank.FROZEN}, {})
    with pytest.raises(ReportError):
        bank.correction("db", "contract", 2, {"sha256": bank.FROZEN}, {})
    with pytest.raises(ReportError):
        bank.correction("db", "contract", 1, {"sha256": "invalid"}, {})
