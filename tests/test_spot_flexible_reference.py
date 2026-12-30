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


def _add_underlying(ref, asset):
    # The third asset has its own non-parity quote, native accrual and Spot bonus.
    ref["assets"] = sorted([*ref["activity"], asset])
    ref["activity"][asset] = dict(subscribed="0", redeemed="0", rewards_paid=".03",
                                realtime_delta=".01", cumulative_movement=".04", bonus_paid=".02")
    for side, earn, spot, quote in (("opening", "10", "1", ".97"), ("closing", "10.04", "1.02", ".98")):
        point = ref[side]
        point["earn"][asset], point["spot"][asset] = earn, spot
        point["inventory"][asset] = str(D(earn) + D(spot))
        point["prices_usdt"] = {asset: quote, "BTC": point["btc_price_usdt"]}
        point["price_clocks"] = dict.fromkeys(point["prices_usdt"], point["price_as_of"])
        point["price_bases"] = {k:k+"USDT" for k in point["prices_usdt"]}


@pytest.mark.parametrize("asset", ["USDC", "FOO"])
def test_underlying_selection_and_nonparity_mark_are_product_independent(monkeypatch, asset):
    original, *_ = reference(monkeypatch, packet(), SPAN)
    ref = packet()
    _add_underlying(ref, asset)
    row, a, b = reference(monkeypatch, ref, SPAN)
    assert row.opening-original.opening == D(11)*D(".97")*7
    assert row.closing-original.closing == D("11.06")*D(".98")*7
    assert row.flows == () and not row.principal_reconciled
    split = aligned_attribution(row, a, b, [], flexible=ref)
    paid = next(i for i in split["instruments"] if i["instrument_ref"] == asset+":CRYPTO")
    assert D(paid["reward_contribution"]) == D(".06")*D(".98")*7
    assert D(split["unexplained_difference"]) == 0


@pytest.mark.parametrize("fault", ["price", "time", "activity", "funding", "scope", "duplicate_bonus"])
def test_unverified_dynamic_underlying_never_drops_out_of_scope(monkeypatch, fault):
    ref = packet()
    _add_underlying(ref, "FOO")
    point = ref["closing"]
    if fault == "price":
        del point["prices_usdt"]["FOO"]
    if fault == "time":
        del point["price_clocks"]["FOO"]
    if fault == "activity":
        del ref["activity"]["FOO"]
    if fault == "funding":
        point["inventory"]["FOO"], point["spot"]["FOO"] = "12.06", "2.02"
    if fault == "scope":
        ref["assets"].remove("FOO")
    if fault == "duplicate_bonus":
        ref["activity"]["FOO"]["bonus_paid"] = ".04"
    assert reference(monkeypatch, ref, SPAN) is None


def test_credit_is_received_once_and_auto_enrollment_is_not_another_return(monkeypatch):
    ref = packet()
    _add_underlying(ref, "FOO")
    leg = dict(asset="FOO", reference="b"*64, quantity=".02", destination="SPOT",
               principal=False, additional_inventory=False)
    ref["activity"]["FOO"].update(spot_dividends_paid=".02", spot_dividend_legs=[leg], bonus_paid="0")
    ref["other_product_legs"] = {"FOO":[dict(direction="OUT", principal="UNKNOWN")]}
    row, first, last = reference(monkeypatch, ref, SPAN)
    assert not row.principal_reconciled and not row.flows and not _full_portfolio(SPAN, [row], object())
    assert D(aligned_attribution(row, first, last, [], flexible=ref)["unexplained_difference"]) == 0
    ref["activity"]["FOO"]["spot_dividend_legs"].append(leg.copy())
    assert reference(monkeypatch, ref, SPAN) is None


def test_zero_start_requires_native_proof_and_does_not_invent_a_price(monkeypatch):
    ref = packet()
    _add_underlying(ref, "FOO")
    for field in ("spot","earn","inventory"):
        ref["opening"][field]["FOO"]="0.00000000"
    for field in ("prices_usdt","price_bases","price_clocks"):
        del ref["opening"][field]["FOO"]
    ref["closing"]["earn"]["FOO"]=".06"
    ref["closing"]["inventory"]["FOO"]=".06"
    ref["closing"]["spot"]["FOO"]="0"
    ref["activity"]["FOO"]["subscribed"]=".02"
    row, a, b = reference(monkeypatch, ref, SPAN)
    split = aligned_attribution(row,a,b,[],flexible=ref)
    asset=next(r for r in split["instruments"] if r["instrument_ref"]=="FOO:CRYPTO")
    assert asset["opening_price"] is None and D(asset["reward_contribution"]) == D(".06")*D(".98")*7
    assert D(split["unexplained_difference"]) == 0
    del ref["opening"]["inventory"]["FOO"]
    assert "FOO:CRYPTO" in aligned_attribution(row,a,b,[],flexible=ref)["uncovered_instruments"]


def usdm_window():
    from backend.services.portfolio_history.daily_state import boundary
    from backend.services.portfolio_history.spot_wallet_archive import _routes
    rows = {name: [] for name, _, _ in _routes()}
    rows["MAIN_UMFUTURE"] = [dict(timestamp=int(boundary(SPAN.start).timestamp()+3600)*1000,
                                  tranId=12345, type="MAIN_UMFUTURE", status="CONFIRMED", asset="USDT", amount="1")]
    return dict(start=SPAN.start.isoformat(), end=SPAN.end.isoformat(), scope="SPOT_ALLOWED_ROUTES_ONLY",
                rows=rows, evidence_sha256="f"*64)


def test_observed_internal_wallet_leg_only_offsets_scoped_quantity_and_not_portfolio_principal(monkeypatch):
    ref = packet()
    ref["opening"]["observed_at"] = "2026-04-30T14:00:00Z"
    ref["closing"]["spot"]["USDT"] = "1"
    ref["closing"]["inventory"]["USDT"] = "9.15"
    monkeypatch.setattr(reader, "read_evidence", lambda *a, **kw: ref)
    window = usdm_window()
    monkeypatch.setattr(bridge, "read_wallet_window", lambda *a: window)
    (row, first, last), details = bridge.combined_reference(None, 1, "native", NS(account_ref="opaque"),
        SPAN, [], lambda _: (None, None, D("6.9")), None, (None, None))
    assert row.flows == ((SPAN.start, D("-6.9")),)
    assert details["observed_deposits"] == 0 and not details["deposit_legs"]
    internal, = details["internal_wallet_legs"]
    assert internal["native_amount"] == "-1" and "tranId" not in internal
    assert not row.principal_reconciled and _full_portfolio(SPAN,[row],object()) is None
    assert D(aligned_attribution(row,first,last,[],flexible=details)["unexplained_difference"]) == 0
    assert "f"*64 in row.evidence_refs


@pytest.mark.parametrize("change", [dict(status="PENDING"), dict(type="UMFUTURE_MAIN"), dict(asset="BTC"),
                                    dict(amount="0"), dict(amount="-1"), dict(amount="NaN"), dict(timestamp=1),
                                    dict(tranId=True), dict(duplicate=True)])
def test_scope_transfer_rejects_unverified_legs_and_replays(change):
    ref, page = packet(), usdm_window()
    ref["opening"]["observed_at"] = "2026-04-30T14:00:00Z"
    item, = page["rows"]["MAIN_UMFUTURE"]
    if change.get("duplicate"):
        page["rows"]["MAIN_UMFUTURE"].append(dict(item))
    else:
        item.update(change)
    with pytest.raises(ValueError):
        bridge._scope_funding(page, SPAN.start, SPAN.end, ref)
