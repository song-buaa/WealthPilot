"""Native history, private-file replay and negative cash bridges. Offline only."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal as D
from types import SimpleNamespace
import json

import pytest

from backend.services.action import s2_personal_flow as flow
from backend.services.action.s2_allocation import spot_without_bonus
from backend.services.action.s2_personal_convert import exclusion
from backend.services.broker_sync.binance.client import CONVERT_HISTORY, EARN_PREFIX, WALLET_DETAILS
from tests.test_s2_personal_convert import sample  # noqa: F401


def _wallet(name, amount):
    return dict(walletName=name, activate=True, assetBalances=[
        dict(asset="USDT", free=amount, locked="0", freeze="0", withdrawing="0")] if amount else [])


def _transfer(route, ref, asset, value, at):
    return dict(type=route, tranId=ref, timestamp=at, status="CONFIRMED", asset=asset, amount=value)


def _order(ref, at, wallet="FUNDING"):
    return dict(orderId=ref, quoteId=str(ref), orderStatus="SUCCESS", createTime=at,
                fromAsset="USDC", fromAmount="2", toAsset="USDT", toAmount="1.99", walletType=wallet)


@pytest.fixture
def fresh(sample):
    args, path = sample
    owner, history, _, _, _, product = args
    doc = json.loads(path.read_bytes())
    now = doc["cut"] + 2*flow.DAY
    history["end"] = now
    history["pages"]["FUNDING_MAIN"] = [dict(total=0)]
    product.update(cumulativeBonusRewards=".06", cumulativeTotalRewards=".16")
    args[4] = "4.06"
    paid = dict(rows=[dict(time=now-1000-i*flow.DAY, asset="USDT", productId="P",
                           type="BONUS", rewards=".01") for i in range(2)], total=2)
    return args, doc, {EARN_PREFIX+"history/rewardsRecord":paid,
                       CONVERT_HISTORY:dict(startTime=doc["cut"]+1, endTime=now-1, limit=1000,
                                            list=[], moreData=False),
                       WALLET_DETAILS:[_wallet("Spot","4.06"),_wallet("Funding",0)]}


def replay(fresh):
    args, _, pages = fresh
    _, history, _, view, observed, product = args
    called = []
    def read(path, params):
        called.append((path, params))
        return deepcopy(pages[path])
    with ThreadPoolExecutor(3) as pool:
        history["personal"] = flow.capture(SimpleNamespace(get=read), history["pages"],
                                           history["end"], pool, product)
    value = exclusion(*args)
    assert spot_without_bonus(view, D(observed)-value, product) == 0
    return value, called


def test_bonus_only(fresh):
    value, calls = replay(fresh)
    assert value == 4
    assert len(calls) == 3 and any(params.get("type") == "BONUS" for _, params in calls)
    assert replay(fresh)[0] == 4


def event(fresh):
    args, doc, pages = fresh
    ts = doc["cut"]+121
    movements = args[1]["pages"]["MAIN_FUNDING"][0]
    movements["rows"].insert(0,_transfer("MAIN_FUNDING", 12, "USDC", "2", ts))
    movements["total"] += 1
    pages[CONVERT_HISTORY]["list"].append(_order(101, ts+10))
    args[4] = "6.05"
    pages[WALLET_DETAILS][0] = _wallet("Spot", args[4])


def test_convert_and_wallet_returns_exclude_once(fresh):
    event(fresh)
    args, doc, pages = fresh
    assert replay(fresh)[0] == D("5.99")
    left = args[1]["pages"]["MAIN_FUNDING"][0]
    left["rows"].insert(0,_transfer("MAIN_FUNDING",13,"USDT","1",doc["cut"]+900))
    left["total"] += 1
    args[4] = "5.05"
    pages[WALLET_DETAILS] = [_wallet("Funding","1"),_wallet("Spot","5.05")]
    assert replay(fresh)[0] == D("4.99")
    args[1]["pages"]["FUNDING_MAIN"] = [dict(total=1,rows=[
        _transfer("FUNDING_MAIN",14,"USDT","1",doc["cut"]+901)])]
    args[4] = "6.05"
    pages[WALLET_DETAILS] = [_wallet("Spot","6.05"),_wallet("Funding",0)]
    assert replay(fresh)[0] == replay(fresh)[0] == D("5.99")


def test_convert_spot_personal_only(fresh):
    args, doc, pages = fresh
    pages[CONVERT_HISTORY]["list"].append(_order(500,doc["cut"]+1000,"SPOT"))
    args[4] = "6.05"
    pages[WALLET_DETAILS][0] = _wallet("Spot",args[4])
    assert replay(fresh)[0] == D("5.99")


@pytest.mark.parametrize("change", [
    "duplicate", "truncated", "wrong_time", "wrong_in", "wrong_out", "fraction",
    "missed", "product", "payout", "pending", "frozen", "duplicate_wallet", "old_order",
    "drift", "unknown", "duplicate_move", "anchor", "future", "wrong_leg", "partial"
])
def test_unsettled_or_unknown_never_qualified(fresh,change):
    event(fresh)
    args, doc, pages = fresh
    moves = args[1]["pages"]["MAIN_FUNDING"][0]["rows"]
    converted = pages[CONVERT_HISTORY]
    deal, = converted["list"]
    bonus = pages[EARN_PREFIX+"history/rewardsRecord"]
    if change == "duplicate":
        converted["list"].append(deal.copy())
    elif change == "truncated":
        converted["moreData"] = True
    elif change == "wrong_time":
        deal["createTime"] = doc["cut"]
    elif change == "wrong_in":
        deal["fromAsset"] = "USDT"
    elif change == "wrong_out":
        deal["toAsset"] = "BTC"
    elif change == "fraction":
        deal["toAmount"] = "1.99000001"
    elif change == "missed":
        bonus["rows"].pop()
    elif change == "product":
        bonus["rows"][0]["productId"] = "other"
    elif change == "payout":
        bonus["rows"][1] = bonus["rows"][0].copy()
    elif change == "pending":
        deal["orderStatus"] = "PROCESS"
    elif change == "frozen":
        pages[WALLET_DETAILS][0]["assetBalances"][0]["freeze"] = "1"
    elif change == "duplicate_wallet":
        pages[WALLET_DETAILS].append(_wallet("Spot","6.05"))
    elif change == "old_order":
        deal["orderId"] = doc["conversion"]["list"][0]["orderId"]
    elif change == "drift":
        args[4] = "6.05000001"
        pages[WALLET_DETAILS][0] = _wallet("Spot",args[4])
    elif change == "unknown":
        moves[0]["asset"] = "BTC"
    elif change == "duplicate_move":
        moves[0]["tranId"] = moves[1]["tranId"]
    elif change == "anchor":
        moves[-1]["amount"] = "3"
    elif change == "future":
        moves[0]["timestamp"] = args[1]["end"]
    elif change == "wrong_leg":
        moves[0]["amount"] = "1.99999999"
    elif change == "partial":
        converted["list"].clear()
    with pytest.raises(ValueError):
        replay(fresh)


def test_sealed_cut_and_future_rewards_without_transfer(fresh):
    args, doc, pages = fresh
    args[5] = doc["product"].copy()
    args[4] = "4.04"
    pages[WALLET_DETAILS][0] = _wallet("Spot",args[4])
    assert replay(fresh)[0] == 4
    del pages[EARN_PREFIX+"history/rewardsRecord"]
    args[5].update(cumulativeBonusRewards=".06", cumulativeTotalRewards=".16")
    args[4] = "4.06"
    with pytest.raises(KeyError):
        replay(fresh)


def test_funding_only_roundtrip_no_convert(fresh):
    args, doc, pages = fresh
    ts = doc["cut"]+1
    p = args[1]["pages"]
    a = p["MAIN_FUNDING"][0]
    a["rows"].append(_transfer("MAIN_FUNDING", 10, "USDT", "4", ts))
    a["total"] += 1
    pages[WALLET_DETAILS] = [_wallet("Spot",".06"),_wallet("Funding","4")]
    args[4] = ".06"
    assert replay(fresh)[0] == 0
    p["FUNDING_MAIN"] = [dict(total=1, rows=[_transfer("FUNDING_MAIN",11,"USDT","4",ts+1)])]
    pages[WALLET_DETAILS] = [_wallet("Spot","4.06"),_wallet("Funding",0)]
    args[4] = "4.06"
    assert replay(fresh)[0] == 4


def test_never_borrow_even_temporarily(fresh):
    args,doc,pages = fresh
    event(fresh)
    leg = args[1]["pages"]["MAIN_FUNDING"][0]
    leg["rows"].append(_transfer("MAIN_FUNDING",22,"USDT","4.001",doc["cut"]+1))
    leg["total"] += 1
    args[4] = "2.049"
    pages[WALLET_DETAILS] = [_wallet("Spot",args[4]), _wallet("Funding","4.001")]
    with pytest.raises(ValueError):
        replay(fresh)


def test_missing_identity_on_signed_path_skips_transport():
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient, Configuration
    client = BinanceReadonlyClient(Configuration("abc", "fake","fake"),
                                   transport=lambda *a:pytest.fail("unexpected I/O"))
    client.offset_ms = 0
    payload = dict(startTime=1,endTime=4,limit=1000)
    with pytest.raises(ValueError):
        client.get(CONVERT_HISTORY, payload)
    client.owner_verified = True
    for wrong in [dict(limit=0), dict(endTime=True), dict(asset="USDT"),
                  dict(endTime=1+30*flow.DAY), dict(startTime=0),dict(endTime=0)]:
        with pytest.raises(ValueError):
            client.get(CONVERT_HISTORY, payload|wrong)
    with pytest.raises(ValueError):
        client.get("/sapi/v1/convert/acceptQuote",payload)


@pytest.mark.parametrize("fault", ["", "switch", "unavailable", "policy", "identity", "changed"])
def test_flat_startup_rechecks_identity_and_registers_once(monkeypatch, fault):
    from unittest.mock import Mock
    from backend.services.action import s2_observation, s2_scheduler, s2_manual_host
    auth = {"authorization_ref":"case"}
    app = SimpleNamespace(state=SimpleNamespace(s2_observation_readers=SimpleNamespace(
            authority_read=lambda *_:auth)))
    scheduler = Mock()
    monkeypatch.setenv("WEALTHPILOT_S2_SCHEDULER_ENABLED","1")
    monkeypatch.setenv("BINANCE_UID","user")
    read = Mock()
    def check(*a, enabled):
        pending = s2_manual_host._BOOTSTRAP_RETRY.get()
        assert enabled is True
        read()
        if read.call_count == 1:
            if fault != "unavailable":
                pending.retry_scope = ([3,"user"],flow.fingerprint(auth))
            return False
        if fault == "changed":
            return False
        app.state.s2_private_runtime = SimpleNamespace(tick=Mock(),health=Mock())
        return True
    monkeypatch.setattr(s2_manual_host,"install_private_host",check)
    observation=Mock()
    monkeypatch.setattr(s2_observation,"register_observation",observation)
    host=Mock(side_effect=lambda s,r:r is not None)
    monkeypatch.setattr(s2_scheduler,"register_host_scheduler",host)
    assert not s2_manual_host.register_private_service(app,scheduler,object(),3)
    host.assert_called_once_with(scheduler,None)
    if fault=="unavailable":
        scheduler.add_job.assert_not_called()
        return
    callback = scheduler.add_job.call_args.args[0]
    assert scheduler.add_job.call_args.kwargs["max_instances"]==1
    if fault=="switch":
        monkeypatch.setenv("WEALTHPILOT_S2_SCHEDULER_ENABLED","0")
    if fault=="policy":
        auth["authorization_ref"]="different"
    if fault=="identity":
        monkeypatch.setenv("BINANCE_UID","another")
    callback()
    scheduler.remove_job.assert_called_once()
    if not fault:
        observation.assert_called_once_with(scheduler,inspect=None)
        host.assert_called_with(scheduler,app.state.s2_private_runtime)
        app.state.s2_private_runtime.tick.assert_not_called()
    else:
        observation.assert_not_called()
        assert all(act.args==(scheduler,None) for act in host.call_args_list)

def test_settled_convert_in_funding_then_real_return(fresh):
    event(fresh)
    args, doc, pending = fresh
    args[4] = "4.06"
    pending[WALLET_DETAILS] = [_wallet("Funding","1.99"),_wallet("Spot","4.06")]
    assert replay(fresh)[0] == 4
    args[1]["pages"]["FUNDING_MAIN"] = [dict(total=1, rows=[
        _transfer("FUNDING_MAIN",32,"USDT","1.99",doc["cut"]+500)])]
    args[4] = "6.05"
    pending[WALLET_DETAILS] = [_wallet("Funding",0),_wallet("Spot","6.05")]
    assert replay(fresh)[0] == D("5.99")


def test_money_view_is_derived_not_a_residual(fresh):
    args, doc, pages=fresh
    replay(fresh)
    projection=flow.projection
    appendix=args[1]["personal"]
    appendix["wallets"][0]=_wallet("Spot","7.06")
    args[4]="7.06"
    cut=projection(*args,settled_strategy_spot="3")
    assert cut.personal_spot==4 and cut.paid_bonus==D(".06")
    with pytest.raises(ValueError):
        projection(*args,settled_strategy_spot="2.99")
    with pytest.raises(ValueError):
        exclusion(*args)


def test_income_idempotent_closed_ranges_over_old_native_limit(fresh):
    args, doc, pages = fresh
    end = args[1]["end"] = doc["cut"]+1+flow.MAX_CHUNK_MS*2+100
    from backend.services.broker_sync.binance.client import EARN_PREFIX
    stream = list(flow.periods(doc, end))
    assert len(stream)==3 and stream[0][1]==end and stream[-1][0]==doc["cut"]+1
    assert all(0 < hi-lo <= 29*86400000 for lo, hi in stream)
    assert all(lo==hi for (lo,_),(_,hi) in zip(stream,stream[1:]))
    calls = []
    def read(path, params):
        calls.append(path)
        if path==WALLET_DETAILS:
            return deepcopy(pages[path])
        lo,hi=params["startTime"],params["endTime"]
        if path==CONVERT_HISTORY:
            return pages[path] | dict(startTime=lo,endTime=hi)
        row = dict(type="BONUS", time=lo, asset="USDT", productId="P", rewards=".01")
        return dict(total=1, rows=[row])
    args[4]="4.07"
    pages[WALLET_DETAILS][0]=_wallet("Spot",args[4])
    args[5].update(cumulativeBonusRewards=".07", cumulativeTotalRewards=".17")
    with ThreadPoolExecutor(3) as pool:
        args[1]["personal"]=flow.capture(SimpleNamespace(get=read), args[1]["pages"],end,pool,args[5])
    assert len(calls)==7 and exclusion(*args)==D("4")
    for k in ("paid","trades"):
        original=args[1]["personal"][k]
        for damaged in (original[:-1],original+[original[-1]],original[::-1]):
            args[1]["personal"][k]=damaged
            with pytest.raises(ValueError):
                exclusion(*args)
        args[1]["personal"][k]=original


def test_usdt_wallet_only_roundtrip_closes_once(fresh):
    args, doc, pages = fresh
    source = args[1]["pages"]
    first = source["MAIN_FUNDING"][0]
    first["rows"].insert(0, _transfer("MAIN_FUNDING",34,"USDT",".99",doc["cut"]+1))
    first["total"]+=1
    back = _transfer("FUNDING_MAIN",35,"USDT",".99",doc["cut"]+2)
    source["FUNDING_MAIN"]=[dict(total=1,rows=[back])]
    assert replay(fresh)[0]==4
    back["tranId"] = "034"
    with pytest.raises(ValueError):
        replay(fresh)


def test_bad_flow_before_bonus_never_relabels_earn(fresh):
    args, doc, pages = fresh
    event(fresh)
    args[4] = "6.04"
    pages[WALLET_DETAILS][0] = _wallet("Spot", args[4])
    # Balance exactly matches a partial page but the counter does not.
    payments=pages[EARN_PREFIX+"history/rewardsRecord"]
    payments["rows"].pop()
    payments["total"]=1
    with pytest.raises(ValueError):
        replay(fresh)


def test_frontier_adjacent_after_prior_year():
    for days in (1,28,29,30,58,60,367,407,730):
        doc = dict(cut=7000)
        top = doc["cut"]+1+days*flow.DAY
        spans = list(reversed(list(flow.periods(doc,top))))
        assert spans[0][0] == doc["cut"]+1 and spans[-1][1] == top
        assert sum(y-x for x,y in spans)==days*flow.DAY
        assert all(0 < b-a <= flow.MAX_CHUNK_MS for a,b in spans)
        assert all(l[1]==h[0] for l,h in zip(spans,spans[1:]))

def test_paid_reward_api_queried_on_both_increasing_and_flat_spot(fresh):
    event(fresh)
    args, doc, native = fresh
    proof, history = args[2][0], args[1]
    owner, product = args[0],args[-1]
    assert replay(fresh)[0]==D("5.99")
    facts=history["personal"]
    assert "paid" in facts and "trades" in facts
    with pytest.raises(ValueError):
        flow.projection([2,owner[1]],history,[proof],args[3],args[4],product,settled_strategy_spot=0)
    with pytest.raises(ValueError):
        flow.projection(owner,history,[proof],args[3],args[4],product,settled_strategy_spot="-1")


def _sweep(data, *, size="4.05", back=None, tick=None):
    args, doc, pages = data
    at = doc["cut"]+flow.DAY if tick is None else tick
    routes = args[1]["pages"]
    legs = routes["MAIN_FUNDING"][0]
    legs["rows"].insert(0, _transfer("MAIN_FUNDING", 301, "USDT", size, at))
    legs["total"] += 1
    routes["FUNDING_MAIN"] = [dict(total=1, rows=[
        _transfer("FUNDING_MAIN",302,"USDT",size if back is None else back,at+26000)])]
    return legs["rows"][0], routes["FUNDING_MAIN"][0]["rows"][0]


def test_paid_bonus_roundtrip_no_new_principal(fresh):
    args, doc, pages = fresh
    _sweep(fresh)
    value, seen = replay(fresh)
    assert value==4 and len(seen)==3
    # M6 uses the same projection; no extra credit, no second exclusion.
    split = flow.replay(doc,*args[:4],args[4],args[5])
    assert split.personal_spot==value and split.paid_bonus==D(".06")
    assert D(args[4])-split.personal_spot-split.paid_bonus==0
    assert replay(fresh)[0]==value


@pytest.mark.parametrize("fault", ["float","incomplete","future","reverse","collision","order","same_tick",
                                    "currency","status","duplicate","extra","before_paid","reward_inside",
                                    "settlement","other_asset","side","gross","short_return","residual"])
def test_personal_wallet_passage_does_not_borrow(fresh,fault):
    args, doc, pages = fresh
    out, back = _sweep(fresh)
    if fault=="float":out["amount"]=4.05
    if fault=="incomplete":args[1]["pages"]["FUNDING_MAIN"][0].update(rows=[],total=0)
    if fault=="future":back["timestamp"]=args[1]["end"]
    if fault=="reverse":out["timestamp"],back["timestamp"]=back["timestamp"],out["timestamp"]
    if fault=="collision":out["tranId"]=str(back["tranId"])
    if fault=="order":out["type"]="FUNDING_MAIN"
    if fault=="same_tick":back["timestamp"]=out["timestamp"]
    if fault=="currency":back["asset"]="USDC"
    if fault=="status":back["status"]="PENDING"
    if fault=="duplicate":
        dup=args[1]["pages"]["FUNDING_MAIN"][0]
        dup.update(total=2,rows=[back,back.copy()])
    if fault=="extra":
        pages[CONVERT_HISTORY].update(list=[_order(22,out["timestamp"]+1)])
    if fault=="before_paid":out["timestamp"]=doc["cut"]+10
    if fault=="reward_inside":pages[EARN_PREFIX+"history/rewardsRecord"]["rows"][1]["time"]=out["timestamp"]+1
    if fault=="settlement":pages[WALLET_DETAILS][-1]=_wallet("Funding","0.00000001")
    if fault=="other_asset":out["asset"]=back["asset"]="BTC"
    if fault=="side":out["status"]="UNCONFIRMED"
    if fault=="residual":out["amount"]=back["amount"]="4.049"
    if fault=="gross":out["amount"]=back["amount"]="4.05000001"
    if fault=="short_return":back["amount"]="4.04999999"
    with pytest.raises((ValueError,TypeError)):
        replay(fresh)


def test_prior_cut_coupon_in_wallet_pair_no_new_page(fresh):
    args, doc, native = fresh
    bonus=doc["product"]["cumulativeBonusRewards"]
    args[-1].update(cumulativeBonusRewards=bonus, cumulativeTotalRewards=str(D(bonus)+D(args[-1]['cumulativeRealTimeRewards'])))
    native.pop(EARN_PREFIX+"history/rewardsRecord")
    args[4] = str(D(4)+D(bonus))
    native[WALLET_DETAILS] = [_wallet("Spot",args[4]),_wallet("Funding",0)]
    _sweep(fresh,size=args[4],tick=doc["cut"]+1)
    assert replay(fresh)[0]==4
    s = flow.replay(doc,*args)
    assert s.paid_bonus==D(bonus) and s.personal_spot==4


@pytest.mark.parametrize("broken",["same_debit","same_credit","future_credit","mid_flow","misclassified_m6"])
def test_wallet_receipt_cannot_be_repaid_from_a_different_cut(fresh, broken):
    args, doc, native = fresh
    out, back = _sweep(fresh)
    rewards=native[EARN_PREFIX+"history/rewardsRecord"]["rows"]
    if broken=="same_debit":rewards[1]["time"]=out["timestamp"]
    elif broken=="same_credit":rewards[1]["time"]=back["timestamp"]
    elif broken=="future_credit":rewards[1]["time"]=back["timestamp"]+1
    elif broken=="mid_flow":
        page=args[1]["pages"]["MAIN_FUNDING"][0]
        page["rows"].insert(0,_transfer("MAIN_FUNDING",303,"USDC",".001",out["timestamp"]+2))
        page["total"]+=1
    else:
        # Cash belonging to M6 is never a source, even when it also returns.
        args[4] = "5.06"
        native[WALLET_DETAILS]=[_wallet("Spot","5.06"),_wallet("Funding",0)]
        out["amount"] = back["amount"] = "5.05"
        args[1]["personal"] = dict(trades=[native[CONVERT_HISTORY]],wallets=native[WALLET_DETAILS],
                                    paid=[native[EARN_PREFIX+"history/rewardsRecord"]])
        with pytest.raises(ValueError):
            flow.replay(doc,*args,settled_strategy_spot=D(1))
        return
    with pytest.raises(ValueError):
        replay(fresh)
