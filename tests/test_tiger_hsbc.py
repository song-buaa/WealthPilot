from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from backend.services.portfolio_history import tiger_hsbc as bridge
from backend.services.portfolio_history.period_inputs import (
    _associate_conditional_tiger_hsbc, _associate_hsbc_transfers, _matched_transfers,
)
from backend.services.portfolio_history.period_performance import _principal_flows
from backend.services.portfolio_history.period_performance_contracts import PeriodEvent
from backend.services.portfolio_history.weekly_report import bank_transfers

DAY = "2031-05-07"
CLOCK = int(datetime(2031, 5, 7, 1, tzinfo=timezone.utc).timestamp() * 1000)
BANK_REF = "hsbc:" + "a" * 64
BROKER_REF = bridge.PREFIX + "a" * 64


def documents():
    ledger = dict(id="ledger", type="出金", desc="出金 汇丰银行", updated_at=CLOCK,
                  amount="-123.45", currency="HKD", business_date=DAY)
    funding = dict(id="funding", type_desc="出金", completed_status=True, updated_at=CLOCK,
                   created_at=CLOCK, amount="-123.45", currency="HKD", business_date=DAY)
    notice = dict(counterparty="TIGER B****** (*** L******", archive_sha256="c" * 64,
                  event=dict(direction="IN", currency="HKD", native_amount="123.45",
                             business_date=DAY, transfer_ref=BANK_REF, observed_at=DAY + "T01:02:00+00:00"))
    return ledger, funding, notice


def test_unique_route_requires_independent_identity_and_compatible_clocks():
    ledger, funding, notice = documents()
    assert len(list(bridge.candidates([ledger], [funding], [notice]))) == 1
    bad = (
        ([{**ledger, "desc": "出金"}], [funding], [notice]),
        ([ledger], [{**funding, "completed_status": False}], [notice]),
        ([ledger], [{**funding, "created_at": CLOCK - 1000}], [notice]),
        ([ledger], [funding, {**funding, "id": "another"}], [notice]),
        ([ledger, {**ledger, "id": "another"}], [funding], [notice]),
        ([ledger], [funding], [{**notice, "counterparty": "TIGER BOGUS"}]),
        ([ledger], [funding], [{**notice, "event": {**notice["event"], "native_amount": "123.46"}}]),
        ([ledger], [funding], [{**notice, "event": {**notice["event"], "observed_at": DAY + "T01:06:00+00:00"}}]),
        ([ledger], [funding], [notice, {**notice, "event": {**notice["event"], "transfer_ref": "hsbc:" + "d" * 64}}]),
    )
    assert all(not list(bridge.candidates(*case)) for case in bad)


def test_broker_observation_uses_stable_economic_identity_and_no_posting_clock(monkeypatch):
    ledger, funding, notice = documents()
    calls = []
    monkeypatch.setattr(bridge, "append_period_evidence", lambda *a, **kw: calls.append(kw) or "receipt")
    book = SimpleNamespace(portfolio_id=7, owner_digest="owner")
    for sha in ("b" * 64, "f" * 64):
        assert bridge.append_matches(None, book, "native", [ledger], [funding], [notice],
                                     ledger_sha=sha, funding_sha="e" * 64) == ["receipt"]
    first, second = (call["events"][0] for call in calls)
    assert first == second
    assert first["transfer_ref"] == BROKER_REF and first["transfer_scope"] == "UNKNOWN"
    assert first["business_date"] == DAY and "event_at" not in first
    assert calls[0]["source_sha256"] != calls[1]["source_sha256"]


def events():
    bank = dict(kind="CASH_TRANSFER", event_ref="bank-in", account_ref="bank", source_type="HSBC_ONE",
                business_date=DAY, direction="IN", currency="HKD", native_amount="123.45",
                cny_amount=None, quality="FACT", transfer_ref=BANK_REF, transfer_scope="UNKNOWN", issues=[])
    broker = dict(bank, event_ref="tiger-out", account_ref="tiger", source_type="TIGER",
                  direction="OUT", native_amount="-123.45", transfer_ref=BROKER_REF, issues=[bridge.ISSUE])
    return bank, broker


@pytest.mark.parametrize("conflict", [
    lambda bank, broker: [dict(bank, event_ref="another-bank", transfer_ref="hsbc:" + "b" * 64)],
    lambda bank, broker: [dict(broker, event_ref="another-broker")],
])
def test_late_ambiguity_leaves_pair_unmatched(conflict):
    bank, broker = events()
    _associate_conditional_tiger_hsbc([bank, broker, *conflict(bank, broker)])
    assert bank["transfer_scope"] == broker["transfer_scope"] == "UNKNOWN"


def test_explicit_pair_wins_and_conditional_pair_flows_once():
    bank, broker = events()
    exact = dict(broker, event_ref="exact", kind="EXTERNAL_CASH", transfer_ref=BANK_REF, issues=[])
    _associate_hsbc_transfers([bank, broker, exact])
    _associate_conditional_tiger_hsbc([bank, broker, exact])
    assert bank["transfer_scope"] == exact["transfer_scope"] == "INTERNAL"
    assert broker["transfer_scope"] == "UNKNOWN"

    bank, broker = events()
    debit = dict(bank, event_ref="bank-out", direction="OUT", native_amount="-122.91",
                 transfer_ref="hsbc:" + "c" * 64, issues=[])
    _associate_conditional_tiger_hsbc([bank, broker, debit])
    _matched_transfers([bank, broker, debit], DAY, "2031-05-08")
    assert bank["matched_transfer_leg_ref"] == broker["event_ref"]
    legs = tuple(PeriodEvent.model_validate(x) for x in (bank, broker))
    scope = {"bank", "tiger"}
    assert _principal_flows(legs, scope, scope, set(), False) == ([], ())
    assert _principal_flows(legs, {"tiger"}, scope, set(), True) == ([legs[1]], ())
    assert _principal_flows(legs[:1], scope, scope, set(), False) == ([], ("TRANSFER_RECONCILIATION_UNVERIFIED",))
    pending = PeriodEvent.model_validate(debit)
    data = SimpleNamespace(events=(*legs, pending), sources=[
        SimpleNamespace(source=source, accounts=[SimpleNamespace(account_ref=key)])
        for source, key in (("HSBC_ONE", "bank"), ("TIGER", "tiger"))
    ])
    lines = bank_transfers(data)
    assert sum("条件匹配，组合内部" in line for line in lines) == 1
    assert sum("对侧逐笔券商流水待核" in line for line in lines) == 1
    assert any("0.54 HKD" in line for line in lines)


def test_scheduled_archive_consumes_late_mail_and_reuses_funding_page(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from hashlib import sha256
    import json
    import pandas as pd

    from backend.services.portfolio_history.estimate_archive import _ledger_path

    day = date.fromisoformat(DAY)
    ledger, funding, notice = documents()
    ledger.update(page=1, page_count=1, item_count=1, seg_type="SEC")
    book = SimpleNamespace(owner_digest="owner", portfolio_id=7)
    payload = json.dumps(dict(owner=book.owner_digest, end=DAY, rows=[ledger]))
    path = _ledger_path(tmp_path, book.owner_digest, day)
    path.write_text(json.dumps(dict(payload=payload, sha256=sha256(payload.encode()).hexdigest())))
    path.chmod(0o600)
    calls = []
    notices = []

    def provider(**kw):
        calls.append("funding")
        return pd.DataFrame([funding, {**funding, "id": "other", "currency": "USD"}])

    monkeypatch.setattr(bridge, "_notices", lambda *args: notices)
    monkeypatch.setattr(bridge, "Session", lambda **kw: nullcontext())
    monkeypatch.setattr(bridge, "append_matches",
                        lambda *args, **kw: calls.append(len(list(bridge.candidates(*args[3:])))))
    session = SimpleNamespace(get_bind=lambda: None)
    client = SimpleNamespace(get_funding_history=provider)
    bridge.refresh(session, tmp_path, book, "native", client, day)
    assert calls == []
    notices.append(notice)
    bridge.refresh(session, tmp_path, book, "native", client, day)
    bridge.refresh(session, tmp_path, book, "native", client, day)
    assert calls == ["funding", 1, 1]
