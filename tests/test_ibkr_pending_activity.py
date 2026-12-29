"""Decision path with delayed NY publication. Synthetic evidence only."""
import base64
from datetime import date, datetime
from decimal import Decimal as D
import json
from pathlib import Path
from types import SimpleNamespace as N

import pytest

from backend.services.portfolio_history import ibkr_activity_bridge as bridge
from backend.services.portfolio_history import ibkr_receipt as receipt, tiger_hsbc
from backend.services.portfolio_history.period_estimates import owner_digest
from backend.services.portfolio_history.period_performance_contracts import Period
from backend.services.portfolio_history.weekly_returns import dietz_details


def document():
    body = """From: donotreply@clientam.com
To: investor@example.test
Subject: Deposit Activity Update
Date: Mon, 28 Dec 2026 01:00:00 -0500
Authentication-Results: mx.google.com; dkim=pass header.i=@clientam.com; dmarc=pass header.from=clientam.com;

Deposit Activity Update Dear Client, A HKD ******** Wire deposit for account U****9999, processed on 2026-12-28 for value date 2026-12-28 was made available on 2026-12-28."""
    return body.encode()


def encode(body):
    return json.dumps(dict(id="a"*16, raw=base64.urlsafe_b64encode(body).decode(),
                           internalDate=str(int(datetime.fromisoformat("2026-12-28T06:00:00+00:00").timestamp()*1000)))).encode()


@pytest.mark.parametrize("value,other", [(b"U****9999", b"U****9990"), (b"dkim=pass", b"dkim=fail"),
    (b"@clientam.com", b"@clientam.com.invalid"), (b"for value date 2026-12-28", b"for value date 2026-12-27"),
    (b"Wire deposit", b"Wire withdrawal"), (b"HKD", b"USD")])
def test_deposit_notice_binds_clock_currency_and_mask(value, other):
    assert receipt._deposit_notice(encode(document()), "U009999", "investor@example.test")
    with pytest.raises(ValueError):
        receipt._deposit_notice(encode(document().replace(value, other)), "U009999", "investor@example.test")


def estimate_case(monkeypatch):
    period = Period(start=date(2026, 12, 28), end=date(2026, 12, 29))
    book = N(source="IBKR", portfolio_id=1, account_ref="acct", daily=[],
             owner_digest=owner_digest(1, "IBKR", "native", "acct"))
    bank = N(source_type="HSBC_ONE", transfer_ref="wire", kind="CASH_TRANSFER", quality="FACT",
             direction="OUT", currency="HKD", native_amount=D("-50"), business_date=period.start,
             transfer_scope="UNKNOWN", included_in_event_ref=None, source_ref="owner-proof", event_ref="debit")
    notice = dict(event=dict(direction="OUT", currency="HKD", native_amount="-50",
             transfer_ref="wire", business_date=period.start.isoformat(), observed_at="2026-12-28T04:00:00+00:00"),
             counterparty="INTERACTIVE BROKERS LLC", archive_sha256="proof")
    routes = [notice]
    monkeypatch.setattr(receipt, "_notices", lambda *args: routes)
    monkeypatch.setattr(tiger_hsbc, "_notices", lambda *args: routes)
    monkeypatch.setattr(receipt, "_receipt", lambda *_: (datetime.fromisoformat("2026-12-28T06:00:00+00:00"), "signed"))
    entry = N(sha="prior")
    first = N(run_id=1, near_boundary=True, net_value_certified=True, observed_at="2026-12-27T16:00:01",
              cash={"USD": D(3), "HKD": D(1)}, mark=N(evidence_refs=("a",), amount=D(500)))
    last = N(run_id=3, near_boundary=True, net_value_certified=True, observed_at="2026-12-28T16:00:01",
             cash={"USD": D(3), "HKD": D(51)}, mark=N(evidence_refs=("b",), amount=D(551)))
    marks = [N(cash=dict(last.cash), mark=N(evidence_refs=("mid",)), observed_at="2026-12-28T14:01:00")]
    monkeypatch.setattr(bridge, "_pending_cash_runs", lambda *_: (marks, {"r1", "r3"}))
    monkeypatch.setattr(bridge, "_last_statement_before_gap", lambda *_: (entry, None))
    monkeypatch.setattr(bridge, "_closed_tail", lambda *_: False)
    evidence = {}
    def read():
        evidence.clear()
        return bridge.ibkr_activity_row(None, 1, Path("x"), ("native", book), period, first, last, (),
                 all_events=[bank], rates=lambda *_: D(".8"), tiger_book=book, activity=evidence)
    return read, evidence, period, marks, last, routes, bank, book


def test_same_account_cash_bridge_midpoint_debit_one_leg(monkeypatch):
    read, evidence, period, marks, last, routes, bank, book = estimate_case(monkeypatch)
    result = read()
    assert result.flows == ((period.start, D(40)),) and not result.principal_reconciled
    assert dietz_details([result], period)["denominator_cny"] == "520.00"
    assert len(evidence["entries"]) == 1 and not evidence["unresolved"]
    item, = evidence["principal"]
    assert item["bank_source_ref"] == bank.source_ref and item["bank_event_ref"] == bank.event_ref
    assert item["observed_at"].endswith("+00:00") and item["event_at"] is None
    assert "signed" in item["evidence_refs"] and "mid" in item["evidence_refs"]
    assert read() == result
    marks[0].observed_at = "2026-12-28T04:00:00"
    assert not read()
    marks[0].observed_at = "2026-12-28T14:00:00"
    last.cash["USD"] += 1
    assert not read()
    last.cash["USD"] -= 1
    last.cash["HKD"] += 1
    marks[0].cash = last.cash
    assert not read()
    last.cash["HKD"] -= 1
    routes.append(routes[0])
    assert not read()
    routes.pop()
    bank.transfer_scope = "INTERNAL"
    assert not read()
    bank.transfer_scope = "UNKNOWN"
    assert read()
    book.daily.append(N(day=period.end,sha="late"))
    assert not read()


def test_pending_no_change_requires_independent_evidence(monkeypatch):
    read, evidence, period, marks, last, routes, bank, book = estimate_case(monkeypatch)
    last.cash["HKD"] = D(1)
    marks[0].cash = dict(last.cash)
    assert not read()  # bank debit without deposit is a possible in-flight leg
    routes.clear()
    assert read().flows == ()
    assert not evidence["principal"]
    marks.clear()
    assert not read()
