from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from backend.services.broker_sync.binance import flexible_evidence as reader
from backend.services.portfolio_history import flexible_reference as bridge
from backend.services.portfolio_history.decision_attribution import aligned_attribution
from backend.services.portfolio_history.decision_reference import _full_portfolio
from backend.services.portfolio_history.weekly_returns import Period, returns


def endpoint(run, spot, earn, price):
    return dict(run_id=run, receipts_excluded=True, observed_at="2026-05-01T14:00:00Z", spot=spot, earn=earn,
                inventory={k:str(D(spot[k])+D(earn[k])) for k in earn},
                btc_price_usdt=price, fx_rate_cny_per_usdt="7",
                price_as_of="2026-05-01T15:59:59Z", price_basis="BTCUSDT")


def packet():
    return dict(qualification="CONDITIONAL_NATIVE_REFERENCE", owner_bound=True,
        wallet_coverage="PARTIAL_HASH_ONLY_NO_RAW_BYTES", wallet_terminal_date="2026-05-02",
        activity_start="2026-05-01", limits=[], evidence_refs=["a"*64],
        opening=endpoint(1,dict(BTC="1",USDT="10"),dict(BTC="0",USDT="0"),"20"),
        closing=endpoint(2,dict(BTC="0",USDT="2"),dict(BTC="1.001",USDT="8.15"),"22"),
        activity=dict(BTC=dict(subscribed="1",redeemed="0",rewards_paid="0.001",realtime_delta="0",
                               cumulative_movement="0.001"),
                      USDT=dict(subscribed="9",redeemed="1",rewards_paid=".10",realtime_delta=".05",
                                cumulative_movement=".15")))


def reference(monkeypatch, ref, period, *, events=()):
    monkeypatch.setattr(reader, "read_evidence", lambda *args, **kwargs: ref)
    monkeypatch.setattr(bridge, "read_wallet_window", lambda *args: None)
    return bridge.combined_reference(None, 1, "native", NS(account_ref="opaque"), period,
                                     events, None, None, (None, None))[0]


SPAN = Period(start=date(2026,5,1), end=date(2026,5,2))


def test_bound_receipts_cancel_and_reward_is_inside_gain_once(monkeypatch):
    ref = packet()
    row, a, b = reference(monkeypatch, ref, SPAN)
    assert row.flows == () and not row.principal_reconciled
    assert row.opening == D(210) and row.closing == (D("1.001")*22+D("10.15"))*7
    assert not a.complete and not b.complete and bridge.SCOPE in row.assumptions
    assert _full_portfolio(SPAN, [row], object()) is None
    gain = (D("2")+D("0.001")*22+D(".15"))*7
    assert returns([row], SPAN).net_investment_gain.value == gain
    attribution = aligned_attribution(row, a, b, [], flexible=ref)
    assert D(attribution["unexplained_difference"]) == 0
    btc, = attribution["instruments"]
    assert D(btc["gross_price_contribution"]) == 14
    assert D(btc["reward_contribution"]) == D(".154")
    assert D(attribution["categories"]["CASH"]) == D("1.05")
    assert D(attribution["covered_contribution"]) == gain
    assert not ref.get("principal_qualified") and ref["observed_deposits"] == 0


@pytest.mark.parametrize("conflict", ["owner","receipt","unknown","duplicate","reward","price","principal","route"])
def test_native_bridge_never_guesses_missing_evidence(monkeypatch, conflict):
    ref = packet()
    if conflict == "owner":
        ref["owner_bound"] = False
    if conflict == "receipt":
        ref["closing"]["inventory"]["BTC"] = "2.001"
    if conflict == "unknown":
        ref["qualification"] = "PARTIAL"
    if conflict == "duplicate":
        ref["closing"]["run_id"] = 1
    if conflict == "reward":
        ref["activity"]["BTC"]["realtime_delta"] = ".001"
    if conflict == "price":
        ref["closing"]["btc_price_usdt"] = "NaN"
    if conflict == "principal":
        ref["closing"]["spot"]["BTC"] = "0.00000001"
        ref["closing"]["inventory"]["BTC"] = "1.00100001"
    if conflict == "route":
        ref["wallet_coverage"] = "NO_VERIFIED_ROUTE_WINDOW"
    assert reference(monkeypatch, ref, SPAN) is None


def test_daily_tail_is_only_conditional_and_cannot_extend_two_days(monkeypatch):
    ref = packet()
    ref.update(wallet_coverage="PRIOR_CLOSED_WINDOW_ONLY",wallet_terminal_date="2026-05-01")
    assert reference(monkeypatch,ref,SPAN)[0].principal_reconciled is False
    ref["wallet_terminal_date"] = "2026-04-30"
    assert reference(monkeypatch,ref,SPAN) is None


def test_receipted_principal_is_external_at_the_account_only(monkeypatch):
    ref = packet()
    last = ref["closing"]
    last["spot"]["USDT"] = "12"
    last["inventory"]["USDT"] = "20.15"
    monkeypatch.setattr(reader, "read_evidence", lambda *args, **kwargs: ref)
    fact = dict(source_event_id="deposit", business_date=SPAN.start.isoformat(), native_amount="10")
    monkeypatch.setattr(bridge, "_funding", lambda *args: dict(facts=[fact], evidence_sha256="b"*64))
    (row,a,b), facts = bridge.combined_reference(None, 1, "native", NS(account_ref="opaque"),
        SPAN, [], lambda _: (None, None, D("6.98")), None, (None, None))
    assert row.flows == ((SPAN.start, D("69.8")),)
    assert facts["deposit_legs"][0]["principal_scope"] == "ACCOUNT_ONLY_ORIGIN_UNKNOWN"
    assert D(aligned_attribution(row,a,b,[],flexible=facts)["unexplained_difference"]) == 0
    assert not row.principal_reconciled
    fact["native_amount"]="10.00000001"
    assert bridge.combined_reference(None, 1, "native", NS(account_ref="opaque"),
        SPAN, [], lambda _: (None,None,D("6.98")), None, (None,None))[0] is None


def test_repeated_ambiguous_and_unbound_cash_fail_closed(monkeypatch):
    ref = packet()
    ref["closing"]["receipts_excluded"] = False
    assert reference(monkeypatch,ref,SPAN) is None
    ref = packet()
    ref["closing"]["spot"]["BTC"] = "-1"
    ref["closing"]["inventory"]["BTC"] = ".001"
    assert reference(monkeypatch,ref,SPAN) is None


def test_native_fill_without_cny_binds_inventory_cash_fee_and_subscription(monkeypatch):
    ref = packet()
    first = ref["opening"]
    first["spot"].update(BTC=".91", USDT="11")
    first["inventory"] = first["spot"].copy()
    fill = NS(account_ref="opaque", kind="EXECUTION", event_ref="fill1", quality="FACT",
              instrument_ref="BTC:CRYPTO", currency="USD", direction="BUY", source_event_id="real1",
              native_amount=D(-1), cny_amount=None, commission_currency="BTC", commission=D(".01"),
              quantity_delta=None, quantity=D(".1"), included_in_event_ref=None)
    row, a, b = reference(monkeypatch, ref, SPAN, events=(fill,))
    part = aligned_attribution(row, a, b, [fill], flexible=ref)
    assert D(part["unexplained_difference"]) == 0
    assert part["instruments"][0]["execution_fx_basis"] == "NATIVE_USDT_LEGS_AT_CLOSING_REFERENCE_FX"
    assert D(part["instruments"][0]["quantity_change"]) == D(".091")
    assert fill.cny_amount is None and not row.flows
    assert reference(monkeypatch, packet(), SPAN, events=(fill,fill)) is None
