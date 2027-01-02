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


@pytest.mark.parametrize("shift", ["baseline", "redeem", "fund", "return", "subscribe", "foreign", "wrong_cash"])
@pytest.mark.parametrize("case", ["pinned"], indirect=True)
def test_cross_window_private_shared_cut(case, dynamic_case, native_batch, factory, monkeypatch, shift):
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
    if shift != "baseline":
        from backend.services.action import s2_native_cash
        # Inject at the journal boundary only. Keep native page collection,
        # owner coverage, both replay readers and personal seals intact.
        from tests.test_s2_settled_sleeves import proof
        count = {"redeem": 1, "fund": 2, "return": 3, "subscribe": 4}.get(shift, 2)
        legs = []
        start_balance = (Decimal("7.01"), Decimal("30"), Decimal("170.1"))
        for i, op in enumerate(("REDEEM", "SPOT_TO_UM", "UM_TO_SPOT", "SUBSCRIBE")[:count]):
            item = proof(op, ref=str(415+i), at=later+10*(i+1))
            item["intent"]["opening_at"] = item["proof"]["opening_at"]
            item["proof"]["owner"] = OWNER
            item["key"] = str(i) * 64
            raw, = item["proof"]["records"]
            if op == "REDEEM":
                raw.update(status="PAID", destAccount="SPOT", redeemId=415)
            elif op == "SUBSCRIBE":
                raw.update(status="SUCCESS", sourceAccount="SPOT", purchaseId=418, amtFromSpot="4", amtFromFunding="0")
            else:
                raw["tranId"] = 415+i
            delta = ((4,0,-4), (-4,4,0), (4,-4,0), (-4,0,4))[i]
            finish = tuple(x+y for x, y in zip(start_balance, delta, strict=True))
            for field, observed in (("before", start_balance), ("after", finish)):
                item["proof"][field] = dict(zip(("spot","um","earn"),map(str,observed),strict=True))
            item["intent"]["before"] = item["proof"]["before"]
            start_balance = finish
            legs.append(item)
        monkeypatch.setattr(s2_native_cash, "settled_legs", lambda *_: legs)
        usdt, um, savings = map(str,start_balance)
        bodies["um"].update(totalWalletBalance=um)
        bodies["um"]["assets"][0].update(walletBalance=um, availableBalance=um)
        product.update(totalAmount=savings)
        bodies["spot"]["balances"][0]["free"] = usdt if shift != "wrong_cash" else "7.02"
    else:
        usdt = "7.01"
    config = Configuration(OWNER[1], "offline", "unused", 1234)
    client = BinanceReadonlyClient(config, attempts=1)
    def get(route, params):
        if route == "/api/v3/account":
            return bodies["spot"]
        if route == WALLET_DETAILS:
            return [_wallet("Spot",usdt),_wallet("Funding",0)]
        lo, hi = params["startTime"], params["endTime"]
        if route == CONVERT_HISTORY:
            return dict(startTime=lo,endTime=hi,limit=1000,moreData=False,
                        list=[_order(18,later+1)] if lo<=later+1<=hi else [])
        if route == EARN_PREFIX+"history/rewardsRecord":
            rows = [reward(NOW-10,".01")] if lo<=NOW-10<=hi else []
            return dict(total=len(rows),rows=rows)
        if route == "/sapi/v1/asset/transfer":
            key = params["type"]
            if shift != "baseline":
                for step in legs:
                    raw, = step["proof"]["records"]
                    if raw.get("type")==key and lo<=raw["timestamp"]<=hi:
                        return dict(total=1, rows=[raw | {"tranId":550} if shift=="foreign" else raw])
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
    if shift in ("foreign", "wrong_cash"):
        with pytest.raises(ValueError, match="S2_NATIVE_SOURCE_UNVERIFIED"):
            capture()
        return
    data = capture()
    readers = s2_allocation.bind_dynamic_readers(factory, OWNER, clock=clock, read_once=lambda:data)
    native = readers["native_read"](OWNER,auth)
    a = readers["allocation_read"](OWNER,auth,native)
    b = m6_owner_inputs.read_capital_valuation(factory,*OWNER,batch=data,authority=auth,now=NOW)
    assert len(data["history"]["segments"]) == 4
    assert (b.personal_spot,b.paid_bonus,b.realtime_accrual)==(Decimal("5.99"), Decimal("1.02"),Decimal(".1"))
    expected = {"redeem": (4,166,30), "fund": (0,166,34), "return": (4,166,30)}.get(shift, (0,170,30))
    assert (b.strategy_spot,b.earn_principal,b.prefunded)==expected
    assert tuple(map(Decimal,[a["shared_sleeves"][k] for k in ("spot","earn","um")]))==expected
    assert a["capital_events"][0]["kind"] == "OPENING_ALLOCATION"
    assert len(a["capital_events"]) == 2
    if shift != "baseline":
        from backend.services.action import m6_split_cash as account, m6_earn
        from backend.services.action.s2_native_reader import _wallets
        opening, chain, inventory, view, used = s2_allocation._ledger(factory, OWNER)
        proofs, reds = s2_coverage._private_legs(OWNER)
        product["canRedeem"] = True
        wallets, _ = _wallets(bodies)
        cash = {"asset": "USDT", "free": usdt, "locked": "0", "quantity": usdt}
        receipt = dict(observed_at=NOW, orders=[], balance_inventory=[cash], account=OWNER[1])
        stem = data["history"]
        source = {k:stem[k] for k in ("start","end","pages","segments","personal")}
        monkeypatch.setattr(account, "_observe", lambda *_:(source, product, receipt))
        from backend.services.action import m6_earn_history
        monkeypatch.setattr(m6_earn_history,"bridge_receipt",lambda *_:{"offline":True})
        with factory() as db:
            anchor = m6_earn.journal(db,*OWNER)
        correction = m6_earn._shared_principal(legs, view.product, [], reds[0])
        assert correction == expected[1] - 170
        monkeypatch.setattr(m6_earn,"journal",lambda *args,**kw: (
            anchor if kw.get("before_manual") else (170 + correction, Decimal(0), view.product, None)))
        result, usable, events, pending = account.read(factory, OWNER, None, receipt, inventory)
        assert pending is None and usable == sum(expected[:2])
        assert Decimal(result["m6_owned_spot"]) == expected[0]
        assert Decimal(result["m6_earn_principal"]) == expected[1]
        assert receipt["balance_inventory"][0]["free"] == usdt
        assert len(events) == 2
        with pytest.raises(ValueError):
            account._settled_bridge(OWNER, opening, chain, inventory, view, used, proofs, reds,
                        source, wallets | {"spot": str(Decimal(usdt)+1)}, product, legs)
        with pytest.raises(ValueError):
            account._settled_bridge(OWNER, opening, chain, inventory, view, used, proofs, reds,
                        source, wallets, product, legs + [legs[-1]])
        spans = iter([legs, legs[:-1]])
        monkeypatch.setattr(s2_native_cash, "settled_legs", lambda *_: next(spans))
        with pytest.raises(ValueError, match="M6_SPLIT_CAPITAL_CONFLICT"):
            account.read(factory, OWNER, None, receipt, inventory)
        for bad in (product | {"autoSubscribe":True}, product | {"collateralAmount":".1"},
                    product | {"canRedeem":False}, product | {"cumulativeRealTimeRewards":".11"}):
            with pytest.raises(ValueError):
                account._settled_bridge(OWNER, opening, chain, inventory, view, used, proofs, reds,
                                        source, wallets, bad, legs)
        # A fresh private batch cannot hide the second receipt.
        monkeypatch.setattr(s2_native_cash, "settled_legs", lambda *_: legs[:-1])
        with pytest.raises(ValueError):
            m6_owner_inputs.read_capital_valuation(factory,*OWNER,batch=data,authority=auth,now=NOW)
        with pytest.raises(ValueError):
            readers["allocation_read"](OWNER,auth,readers["native_read"](OWNER,auth))
        monkeypatch.setattr(s2_native_cash,"settled_legs",lambda *_:legs)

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
