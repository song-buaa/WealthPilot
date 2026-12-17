from backend.services.portfolio_history import ibkr_hsbc as link
from backend.services.portfolio_history.period_inputs import _associate_conditional_hsbc_ibkr, _matched_transfers
from backend.services.portfolio_history.period_performance import _principal_flows
from backend.services.portfolio_history.period_performance_contracts import PeriodEvent

DAY = "2031-05-07"
REF = "a" * 64


def records():
    bank = dict(kind="CASH_TRANSFER", event_ref="bank", account_ref="hsbc", source_type="HSBC_ONE",
                business_date=DAY, direction="OUT", currency="HKD", native_amount="-123.45",
                cny_amount=None, quality="FACT", transfer_ref="hsbc:" + REF, transfer_scope="UNKNOWN", issues=[])
    cash = dict(bank, kind="EXTERNAL_CASH", event_ref="cash", economic_id="native", account_ref="ibkr",
                source_type="IBKR", direction="IN", native_amount="123.45",
                event_at=DAY + "T01:15:00+00:00", transfer_ref=None, issues=[])
    marker = dict(cash, kind="CASH_TRANSFER", event_ref="marker", transfer_ref=link.PREFIX + REF,
                  issues=[link.ISSUE])
    return bank, cash, marker


def test_conditional_match_suppresses_natural_cash_and_keeps_account_legs():
    bank, cash, marker = records()
    assert _associate_conditional_hsbc_ibkr([bank, marker], [bank, marker, cash]) == {"cash"}
    _matched_transfers([bank, marker], DAY, "2031-05-08")
    pair = tuple(PeriodEvent.model_validate(x) for x in (bank, marker))
    scope = {"hsbc", "ibkr"}
    assert _principal_flows(pair, scope, scope, set(), False) == ([], ())
    assert _principal_flows(pair, {"ibkr"}, scope, set(), True) == ([pair[1]], ())
    assert pair[0].matched_transfer_leg_ref == "marker" and link.ISSUE in pair[0].issues


def test_conflicting_natural_cash_or_ambiguous_bank_never_suppressed():
    for conflict in ("cash", "bank"):
        bank, cash, marker = records()
        if conflict == "cash":
            cash["native_amount"] = "1"
            candidates = [bank, marker]
        else:
            candidates = [bank, marker, dict(bank, event_ref="second", transfer_ref="hsbc:" + "c" * 64)]
        assert not _associate_conditional_hsbc_ibkr(candidates, [bank, cash, marker])
        assert bank["transfer_scope"] == marker["transfer_scope"] == "UNKNOWN"


def test_paired_issuer_requires_route_clock_and_unique_evidence(monkeypatch):
    from datetime import date
    _, cash, _ = records()
    calls = []
    monkeypatch.setattr(link, "parse_ibkr_performance", lambda *args, **kwargs:
                        {"events": [cash], "source_sha256": "b" * 64})
    monkeypatch.setattr(link, "append_period_evidence", lambda *args, **kwargs: calls.append(kwargs) or "receipt")
    notice = dict(event=dict(direction="OUT", currency="HKD", native_amount="-123.45", business_date=DAY,
                             observed_at=DAY + "T01:00:00+00:00", transfer_ref="hsbc:" + REF),
                  counterparty="INTERACTIVE B****** L**", archive_sha256="c" * 64)
    def run(notices):
        return link.append_matches(None, 1, "account", b"x", notices,
                                   start=date.fromisoformat(DAY), end=date.fromisoformat(DAY))
    assert run([notice]) == ["receipt"]
    assert calls[0]["events"][0]["economic_id"] == "native"
    assert not run([dict(notice, counterparty="OTHER")])
    assert not run([notice, dict(notice, event=dict(notice["event"], transfer_ref="hsbc:" + "d" * 64))])
