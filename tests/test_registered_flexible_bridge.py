"""The approved wallet mark and the signed native movement ledger must agree."""
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as NS
import json

import pytest

from backend.services.portfolio_history import flexible_reference as bridge
from backend.services.portfolio_history import decision_attribution
from tests.test_spot_flexible_reference import reader, packet, SPAN, usdm_window


def registered_input(point, *, day, equity, pnl="0"):
    root = day.isoformat() + "T13:59:"
    point["observed_at"] = root + "00+00:00"
    point["prices_usdt"] = dict(BTC=point["btc_price_usdt"], USDT="1")
    point["price_bases"] = {"BTC":"RUN_LAST_TRADE"}
    point["price_clocks"] = {"BTC":root+"02+00:00"}
    point["fx_basis"] = "SAME_RUN"
    ledger = dict(wallet_balance=str(D(equity)-D(pnl)), unrealized_pnl=pnl, equity=equity,
                  observed_at=root+"03+00:00", positions_open=bool(D(pnl)))
    facts = dict(schema="wp.binance.valuation.v1", scope="REGISTERED_WALLETS",
                 classification="UNKNOWN", status="RECONCILED", assets={},
                 scope_completeness="REGISTERED_WALLETS_RECONCILED", attribution="UNKNOWN",
                 positions_counted_once=True, receipt_basis="REFERENCE_ONLY", price_complete=True,
                 active_wallets=["Spot","Earn","USDⓈ-M Futures"], zero_wallets=["Funding"],
                 spot_opened_at=point["observed_at"], wallet_checked_at=root+"01+00:00",
                 observed_at=root+"05+00:00")
    for coin, inventory in point["inventory"].items():
        amount = D(inventory) + (D(equity) if coin == "USDT" else D(0))
        facts["assets"][coin] = dict(status="RECONCILED", quantity=str(amount),
            source_status="RECONCILED", spot_quantity=point["spot"][coin], earn_quantity=point["earn"][coin],
            quantity_asset=coin, price=point["prices_usdt"][coin], quote_asset="USDT",
            price_as_of=point["price_clocks"].get(coin), observed_at=facts["observed_at"],
            earn_observed_at=root+"01+00:00" if D(point["earn"][coin]) else None,
            um_equity=equity if coin == "USDT" else "0")
    return dict(binance_valuation=facts, complete=True, source="binance_spot_account", outside_scope=[],
                um_observation=ledger, asset_price_times={"BTC:CRYPTO":dict(
                    pair="BTCUSDT",price_as_of=point["price_clocks"]["BTC"],age_at_validation_ms=100)})


def evaluate(monkeypatch, conflict=None):
    ref = packet()
    ref["closing"]["spot"]["USDT"]="1"
    ref["closing"]["inventory"]["USDT"]="9.15"
    metadata = [registered_input(ref["opening"], day=date(2026,4,30), equity="2"),
                registered_input(ref["closing"], day=SPAN.start, equity="3.5",pnl=".5")]
    closer = metadata[1]
    if conflict in {"upgrade", "unbound_upgrade", "uncovered_upgrade", "broken_upgrade"}:
        metadata[0] = {}
        ref["wallet_coverage"] = "ALLOWED_ROUTES_COMPLETE_WINDOW_ONLY"
        ref["opening"]["wallet_cut"] = dict(scope="SPOT_FLEXIBLE_ONLY")
        ref["closing"]["wallet_cut"] = dict(scope="REGISTERED_WALLETS")
        if conflict != "unbound_upgrade":
            ref["evidence_refs"].append(usdm_window()["evidence_sha256"])
        if conflict == "uncovered_upgrade":
            ref["wallet_coverage"] = "PARTIAL_HASH_ONLY_NO_RAW_BYTES"
        if conflict == "broken_upgrade":
            closer["um_observation"]["unrealized_pnl"] = "0"
    elif conflict == "legacy":
        metadata[0] = {}
    elif conflict == "bad_leg":
        closer["um_observation"].update(wallet_balance="3.1", unrealized_pnl=".4")
    elif conflict == "pnl":
        closer["um_observation"]["unrealized_pnl"] = ".2"
    elif conflict == "clock":
        closer["um_observation"]["observed_at"] = "2026-05-01T16:01:13Z"
    elif conflict == "missing":
        del closer["um_observation"]
    elif conflict == "wrong_component":
        closer["binance_valuation"]["assets"]["BTC"]["spot_quantity"] = ".01"
    elif conflict == "transit":
        closer["outside_scope"] = ["FUNDING"]
    elif conflict == "duplicate":
        closer["binance_valuation"]["positions_counted_once"] = False
    elif conflict == "price":
        closer["asset_price_times"]["BTC:CRYPTO"]["age_at_validation_ms"] = 300001
    if conflict == "partial":
        closer["binance_valuation"]["status"] = "PARTIAL"
    endpoints = {}
    instruments = {}
    for k, payload in enumerate(metadata, 1):
        day = date(2026,4,30) if k==1 else SPAN.start
        endpoints[k] = NS(id=k, portfolio_id=7, account_id="verified", broker="binance",
                        sync_source="api", status="success", context_json=json.dumps(payload),
                        finished_at=bridge._instant(day.isoformat()+"T13:59:09+00:00"))
        instruments[k] = [NS(raw_symbol=coin, symbol=coin+":CRYPTO", currency="USDT",
                              quantity=D(v["quantity"]),current_price=D(v["price"]))
                          for coin,v in payload.get("binance_valuation",{}).get("assets",{}).items()]

    class Reader:
        def query(self,*args):
            return self
        def filter_by(self,**kw):
            if "id" in kw:
                assert kw==dict(id=kw["id"],portfolio_id=7,account_id="verified",broker="binance",
                                sync_source="api",status="success")
                return NS(one=lambda:endpoints[kw["id"]])
            assert kw==dict(run_id=kw["run_id"],account_id="verified",broker="binance")
            return instruments[kw["run_id"]]

    monkeypatch.setattr(reader,"read_evidence",lambda *a,**kw:ref)
    monkeypatch.setattr(bridge,"read_wallet_window",lambda *args:usdm_window())
    return bridge.combined_reference(Reader(),7,"verified",NS(account_ref="opaque"),
                                    SPAN,[],lambda _: (None,None,D("6.98")),None,(None,None))


def test_registered_equity_once_matched_derivatives_are_not_new_principal(monkeypatch):
    (row, first, last), result = evaluate(monkeypatch)
    assert row.opening == D("224") and row.closing == D("7")*(D("1.001")*22 + D("12.65"))
    assert row.flows == () and result["deposit_legs"]==[] and result["observed_deposits"]==0
    assert result["registered_wallets_consumed"] and not row.principal_reconciled
    assert not first.complete and not last.complete
    assert D(result["account_gain"]) == D("7")*(D("1.001")*22-D("20")+D(".15")+D(".5"))
    assert D(decision_attribution.aligned_attribution(
        row,first,last,[],flexible=result)["unexplained_difference"]) == 0


@pytest.mark.parametrize("bad",["legacy","bad_leg","pnl","clock","missing","wrong_component",
                                 "transit","duplicate","price","partial"])
def test_registered_pair_rejects_mixed_unbound_or_incomplete_scope(monkeypatch,bad):
    row, ref = evaluate(monkeypatch,bad)
    assert row is None and not ref.get("registered_wallets_consumed")


def test_scope_transition_reprices_both_sides_and_never_counts_missing_um_as_zero(monkeypatch):
    (row, first, last), ref = evaluate(monkeypatch, "upgrade")
    assert ref["registered_observation_sides"] == ["closing"]
    assert ref["scope"] == "SPOT_AND_BOUND_FLEXIBLE_ONLY"
    assert not ref.get("registered_wallets_consumed") and not row.principal_reconciled
    assert row.opening == D(210) and row.closing == D(7)*(D('1.001')*22 + D('9.15'))
    assert not first.complete and not last.complete
    assert not any("registered_wallet" in ref[key] for key in ("opening","closing"))
    for name in ("unbound_upgrade", "uncovered_upgrade", "broken_upgrade"):
        assert evaluate(monkeypatch, name)[0] is None


@pytest.mark.parametrize("error", [None, "extra", "residual", "owner", "authority", "principal", "absent", "wrong_order"])
def test_verified_native_activity_is_not_an_external_deposit(monkeypatch, error):
    from backend.services.portfolio_history import registered_activity as source
    from backend.services.broker_sync.binance import flexible_evidence
    from types import SimpleNamespace as Stub

    ref = packet()
    pair = ref["opening"], ref["closing"]
    nodes = []
    for i, pt in enumerate(pair):
        pt["prices_usdt"] = dict(BTC=pt["btc_price_usdt"], USDT="1")
        pt["price_clocks"] = {"BTC": pt["observed_at"]}
        pt["price_bases"] = {"BTC":"RUN_LAST_TRADE"}
        pt.update(wallet_cut=dict(scope="REGISTERED_WALLETS", requires_history=[], products=dict(BTC={},USDT={})),
                  terminal_page=True, execution_status="completed_empty")
        positions = {a:dict(rows=[dict(totalAmount=v)]) for a,v in pt["earn"].items()}
        nodes.append((pt, dict(wallet_flexible_positions=positions), pt["spot"]))
    ref.update(qualification="PARTIAL", limits=["FLEXIBLE_BOUND_PRODUCT_OR_HISTORY_MISSING"])
    monkeypatch.setattr(reader, "read_evidence", lambda *a, **k: ref)
    monkeypatch.setattr(flexible_evidence, "_position", lambda *a: nodes[a[4]-1])
    monkeypatch.setattr(bridge, "_registered_cut", lambda s,p,n,v,d:
                        None if error=="authority" and v is pair[1] else
                        dict(mark=bridge._mark(v, ()), wallet_balance="0", equity="0",
                             unrealized_pnl="0", observed_at=v["observed_at"]))
    movement = {"type":"MAIN_FUNDING"}
    from backend.services.portfolio_history import spot_wallet_archive
    monkeypatch.setattr(spot_wallet_archive, "read_wallet_window", lambda *a, **kw: dict(evidence_sha256="a"*64,
        rows=dict(MAIN_FUNDING=[movement], deposit=[dict(id="old",insertTime=0,completeTime=1)] if error=="extra" else [])))
    def material(*args):
        if error in ("owner","absent"):
            return None
        return dict(spot_delta=dict(BTC=D("-1"),USDT=D("-8")),
                    flexible_delta=dict(BTC=D("1.001"),USDT=D("8.15")),
                    um_native_change=D("1" if error=="residual" else "0"), limits=[],
                    evidence_refs=["a"*64], funding_leg={} if error=="wrong_order" else movement)
    monkeypatch.setattr(source, "read_registered_activity", material)
    events = [Stub(account_ref="account")] if error=="principal" else []
    marks, info = bridge.combined_reference(object(),1,"holder",Stub(account_ref="account"),SPAN,events,
                                            None,"test",(1,2))
    if error:
        assert marks is None and info.get("account_gain") is None
    else:
        estimate, start, end = marks
        assert estimate.flows == () and end.amount-start.amount == D(info["account_gain"])
        assert not estimate.principal_reconciled and info["registered_wallets_consumed"]
        assert decision_attribution.aligned_attribution(estimate,start,end,(),flexible=info)["quality"] == "UNKNOWN"

def test_prior_sealed_routes_are_checked_but_only_same_window_activity_is_consumed():
    lower = int(bridge.boundary(SPAN.start).timestamp())*1000
    points = dict(opening=dict(observed_at=(bridge.boundary(SPAN.start)-bridge.DAY/24).isoformat()),
                  closing=dict(observed_at=(bridge.boundary(SPAN.end)-bridge.DAY/24).isoformat()))
    funding = dict(timestamp=lower+1000)
    earlier = dict(tranId=11, timestamp=lower-7200000, type="MAIN_UMFUTURE")
    rows = dict(MAIN_FUNDING=[funding], MAIN_UMFUTURE=[earlier],
                deposit=[dict(id="x", insertTime=lower-7500000, completeTime=lower-7200000)])
    archive = dict(start=(SPAN.start-bridge.DAY).isoformat(), end=SPAN.end.isoformat(), rows=rows)
    assert bridge._window_routes(archive, points, SPAN) == [funding]
    assert len(rows) == 3
    for stamp in (lower-3600000, lower-1, lower, lower+1):
        earlier["timestamp"] = stamp
        with pytest.raises(ValueError):
            bridge._window_routes(archive, points, SPAN)
    earlier["timestamp"] = lower-7200000
    rows["deposit"][0]["completeTime"] = lower
    with pytest.raises(ValueError):
        bridge._window_routes(archive, points, SPAN)
    rows["deposit"] = []
    rows["MAIN_UMFUTURE"].append(earlier.copy())
    with pytest.raises(ValueError):
        bridge._window_routes(archive, points, SPAN)
