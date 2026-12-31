"""Synthetic closed cash only. Exercise the real same-batch consumer paths."""
import json
from decimal import Decimal
from hashlib import sha256
import pytest

from tests import test_s2_allocation as base
from tests.test_s2_allocation import (case, dynamic_case, factory, native_batch, private_case,
                                      prefund_receipts, owner_receipts, OWNER, NOW, T)  # noqa: F401
from tests.test_s2_personal_flows import _transfer, _order, _wallet
from backend.services.action import (s2_native_source as src, s2_principal_only, s2_personal_convert,
    s2_personal_flow as flow, s2_allocation, s2_coverage, m6_owner_inputs)
from backend.services.action.spot_sizing import fingerprint, canonical
from backend.services.broker_sync.binance.client import (Configuration, BinanceReadonlyClient,
    CONVERT_HISTORY, WALLET_DETAILS, EARN_PREFIX)


@pytest.fixture(autouse=True)
def dated(monkeypatch):
    monkeypatch.setattr(base, "T", T - 91 * flow.DAY)


@pytest.mark.parametrize("case", ["pinned"], indirect=True)
def test_cross_window_private_shared_cut(case, dynamic_case, native_batch, factory, monkeypatch):
    batch, _, _, _, auth, sub, path = dynamic_case
    _, _, bodies, _, _ = native_batch
    start = base.T
    doc = json.loads(path.read_bytes())
    hist = batch["history"]
    doc["manual_redemptions"] = hist["manual_redemptions"]
    path.write_text(canonical(doc))
    pin = path.with_name("s2-single-principal.json")
    pin.write_text(canonical(json.loads(pin.read_bytes()) | {"spot_withheld": ".99"}))
    monkeypatch.setattr(s2_principal_only, "_PIN", sha256(pin.read_bytes()).hexdigest())
    product = bodies["earn"]["rows"][0]
    product.update(autoSubscribe=False, cumulativeBonusRewards="1.02", cumulativeTotalRewards="1.12")
    bodies["um"].update(totalWalletBalance="30", totalOpenOrderInitialMargin="0", totalMaintMargin="0")
    bodies["rights"]["permitsUniversalTransfer"] = False
    bodies["spot"]["permissions"] = ["SPOT"]
    bodies["spot"]["balances"][0]["free"] = "7.01"
    hist["pages"]["MAIN_UMFUTURE"][0]["rows"][0]["tranId"] = 12
    at = start + 2*flow.DAY
    initial = _transfer("MAIN_FUNDING", 15, "USDC", "4.01", at)
    hist["pages"]["MAIN_FUNDING"] = [dict(total=1, rows=[initial])]
    deal = _order(16, at+1) | {"fromAmount": "4.01", "toAmount": "4"}
    def reward(t, q):
        return dict(time=t, asset="USDT", productId="USDT001", type="BONUS", rewards=q)
    sealed = dict(schema="wp.s2.personal-convert.v1", owner_digest=fingerprint(OWNER),
        start=start, cut=at+2, anchor=".99", prior="1", prefund_digest=fingerprint(doc["proofs"][0]),
        movement=hist["pages"]["MAIN_FUNDING"],
        page_digests={k:fingerprint(v) for k,v in hist["pages"].items()},
        product=product | {"cumulativeBonusRewards":"1.01", "cumulativeTotalRewards":"1.11"},
        conversion=dict(startTime=at-1, endTime=at+2, moreData=False, list=[deal]),
        snapshots=[dict(at=start+10, spot="1"),dict(at=start+10+flow.DAY, spot="1.01")],
        history={"history/rewardsRecord":[reward(start+1,"1"),reward(start+20,".01")]},
        spot=[dict(asset="USDT", free="5.01", locked="0")],
        wallets=dict(Funding=[], Spot=_wallet("Spot","5.01")["assetBalances"]))
    monkeypatch.setattr(s2_personal_convert,"_receipt",lambda:sealed)
    later = start+60*flow.DAY
    config = Configuration(OWNER[1], "offline", "unused", 1234)
    client = BinanceReadonlyClient(config, attempts=1)
    def get(route, params):
        if route == "/api/v3/account":
            return bodies["spot"]
        if route == WALLET_DETAILS:
            return [_wallet("Spot","7.01"),_wallet("Funding",0)]
        lo, hi = params["startTime"], params["endTime"]
        if route == CONVERT_HISTORY:
            return dict(startTime=lo,endTime=hi,limit=1000,moreData=False,
                        list=[_order(18,later+1)] if lo<=later+1<=hi else [])
        if route == EARN_PREFIX+"history/rewardsRecord":
            rows = [reward(NOW-10,".01")] if lo<=NOW-10<=hi else []
            return dict(total=len(rows),rows=rows)
        if route == "/sapi/v1/asset/transfer":
            key = params["type"]
            if lo == start:
                return hist["pages"][key][0]
            if key=="MAIN_FUNDING" and lo<=later<=hi:
                return dict(total=1,rows=[_transfer(key,17,"USDC","2",later)])
            return dict(total=0)
        return []
    def offline(config, method, path, *args, **kwargs):
        assert method == "GET"
        key, = [name for name, route in src._ROUTES.items() if path == route]
        return 200, {}, canonical(bodies[key]).encode()
    monkeypatch.setattr(client, "get", get)
    monkeypatch.setattr(src, "connect_spot_transport", offline)
    monkeypatch.setattr(src, "connect_usdm_transport", offline)
    clock = lambda: NOW
    capture = src.bind_read_once(OWNER, clock=clock, authority_read=lambda *_: auth,
        opening_at=start, history_client=client,
        coverage_read=s2_coverage.bind_coverage_read(factory,OWNER,region_read=lambda *_:b"offline"),
        risk_read=s2_allocation.bind_risk_read(factory, OWNER, clock=clock, current=s2_allocation.flat_current),
        quant_read=lambda:config)
    data = capture()
    readers = s2_allocation.bind_dynamic_readers(factory, OWNER, clock=clock, read_once=lambda:data)
    native = readers["native_read"](OWNER,auth)
    a = readers["allocation_read"](OWNER,auth,native)
    b = m6_owner_inputs.read_capital_valuation(factory,*OWNER,batch=data,authority=auth,now=NOW)
    assert len(data["history"]["segments"]) == 4
    assert (b.personal_spot,b.paid_bonus,b.realtime_accrual)==(Decimal("5.99"), Decimal("1.02"),Decimal(".1"))
    assert (b.strategy_spot,b.earn_principal,b.prefunded)==(0,170,30)
    assert tuple(map(Decimal,[a["shared_sleeves"][k] for k in ("spot","earn","um")]))==(0,170,30)

    # Even a re-digested legacy payload cannot cover 91 days without all four witnesses.
    missing = data["history"]["segments"].pop(1)
    assert missing["start"] > start
    digest = fingerprint(data["history"])
    for k in ("coverage", "risk"):
        data[k]["history_digest"] = digest
    with pytest.raises(ValueError):
        m6_owner_inputs.read_capital_valuation(factory,*OWNER,batch=data,authority=auth,now=NOW)
    with pytest.raises(ValueError):
        readers["allocation_read"](OWNER,auth,readers["native_read"](OWNER,auth))
