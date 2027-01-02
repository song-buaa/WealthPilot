"""Synthetic official-shaped GET responses, no exchange, credentials or storage."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from backend.services.action.s2_native_cash import native_cash_record
from backend.services.action.s2_owner_inputs import FUNDING_WINDOW_MS, quant_receipt_ref, SCHEMA, METHOD
from backend.services.action.m6_capital import _routes
from backend.services.action.spot_sizing import fingerprint

START = 1782345600000
OWNER = [9, "891"]
PRODUCT = "USDT001"


class Venue:

    def __init__(self):
        self.config = SimpleNamespace(account_id=OWNER[1])
        self.pages = {}
        self.gets = []

    def get(self, path, params):
        assert path.endswith(("subscriptionRecord", "redemptionRecord", "rewardsRecord"))
        assert params["asset"] == "USDT" and params["startTime"] == START
        assert params["endTime"] == START+99
        self.gets.append(path)
        return deepcopy(self.pages.get(path.rsplit("/", 1)[1], dict(total=0, rows=[])))


def data(action="REDEEM"):
    after = dict(spot="5", um="20", earn="10")
    before = {
        "REDEEM": dict(spot="0",um="20",earn="15"),
        "SUBSCRIBE": dict(spot="10",um="20",earn="5"),
        "SPOT_TO_UM": dict(spot="10",um="15",earn="10"),
        "UM_TO_SPOT": dict(spot="0",um="25",earn="10"),
    }[action]
    intent = dict(owner=OWNER,amount="5",product=PRODUCT,before=before,authority="a"*64,opening_at=START)
    claim = dict(owner=OWNER,intent=intent,state="ACCEPTED",claimed_at=START+10,
                 action=action,native_ref="171")
    pages = {name:[dict(total=0)] if move else [[]] for name,_,move in _routes()}
    source = dict(owner=OWNER,start=START-500,end=START+100,pages=pages,complete=True,um_exclusive=True)
    client = Venue()
    item = dict(asset="USDT",amount="5.00")
    if action in {"REDEEM","SUBSCRIBE"}:
        item.update(time=START+20,productId=PRODUCT)
        if action=="REDEEM":
            item.update(redeemId=171,status="PAID",destAccount="SPOT")
            name="redemptionRecord"
        else:
            item.update(purchaseId=171,status="SUCCESS",sourceAccount="SPOT",amtFromSpot="5",amtFromFunding="0")
            name="subscriptionRecord"
        client.pages[name] = dict(total=1,rows=[item])
    else:
        route = "MAIN_UMFUTURE" if action=="SPOT_TO_UM" else "UMFUTURE_MAIN"
        item.update(timestamp=START+20,tranId=171,type=route,status="CONFIRMED")
        pages[route] = [dict(total=1,rows=[item])]
    native = dict(schema=SCHEMA, issuer="4.1", method=METHOD, complete=True, owner=OWNER,identity_verified=True,transfer_allowed=True,observed_at=source["end"],
                  authority_ref=intent["authority"],policy_ref="p"*64,receipts_digest="b"*64,
                  history_digest=fingerprint(source),wallet_settled=after,credential_source="BINANCE_QUANT",
                  credential_source_verified=True)
    native["quant_scope_ref"]=quant_receipt_ref(native)
    return claim,dict(native=native,history=source,viewer=client,clock=lambda:START+112),item


@pytest.mark.parametrize("action", ["REDEEM","SUBSCRIBE","SPOT_TO_UM","UM_TO_SPOT"])
def test_native_routes(action):
    row, kwargs, item=data(action)
    result=native_cash_record(OWNER,row,**kwargs)
    assert result==item and result is not item
    assert len(kwargs["viewer"].gets)==3


@pytest.mark.parametrize("fault", ["queued","wrong_id","foreign","stale","grant","after","late","pending",
                                  "truncated","more","absent","same_value","reward","retimed","wrong_product",
                                  "side","amount","unclaimed","unknown_identity","sealed","forged_history"])
def test_never_reconcile_by_delta_alone(fault):
    row, kwargs, item=data()
    history=kwargs["history"]
    native=kwargs["native"]
    viewer=kwargs["viewer"]
    page=viewer.pages["redemptionRecord"]
    if fault=="queued": row["state"]="CLAIMED"
    if fault=="wrong_id": item.update(redeemId=173)
    if fault=="foreign": viewer.config.account_id="890"
    if fault=="stale": kwargs["clock"]=lambda:START+101+FUNDING_WINDOW_MS
    if fault=="grant": native.update(authority_ref="c"*64)
    if fault=="after": item.update(time=START+100)
    if fault=="late": item.update(time=START+101)
    if fault=="pending": item.update(status="PENDING")
    if fault=="truncated": page.update(total=2)
    if fault=="more": page.update(rows=[item,item],total=2)
    if fault=="absent": page.update(total=0,rows=[])
    if fault=="same_value": page.update(total=2,rows=[item,item|dict(redeemId=172)])
    if fault=="reward": viewer.pages["rewardsRecord"]=dict(total=1,rows=[dict(time=START+2,asset="USDT",rewards="0.01")])
    if fault=="retimed": item.update(time=START+9)
    if fault=="wrong_product": item.update(productId="USDT002")
    if fault=="side": item.update(destAccount="FUNDING")
    if fault=="amount": item.update(amount="5.00000001")
    if fault=="unclaimed": row.update(native_ref=None)
    if fault=="unknown_identity": native["identity_verified"]=False
    if fault=="sealed": history["end"]-=1
    if fault=="forged_history": history["pages"]["MAIN_UMFUTURE"]=[dict(total=1)]
    with pytest.raises(ValueError):
        native_cash_record(OWNER,row,**kwargs)


@pytest.mark.parametrize("fault", ["wrong_route","double","duplicate","wrong_asset","old","direction","unconfirmed"])
def test_wallet_page_must_match_even_when_fingerprint_is_current(fault):
    row, kwargs, item=data("SPOT_TO_UM")
    pages=kwargs["history"]["pages"]
    if fault=="wrong_route": item.update(type="UMFUTURE_MAIN")
    if fault=="double": pages["UMFUTURE_MAIN"]=[dict(total=1,rows=[item|dict(type="UMFUTURE_MAIN",tranId=179)])]
    if fault=="duplicate": pages["MAIN_UMFUTURE"]=[dict(total=2,rows=[item,item])]
    if fault=="wrong_asset": item.update(asset="USDC")
    if fault=="old": item.update(timestamp=START-10)
    if fault=="direction": item.update(status="PENDING")
    if fault=="unconfirmed": pages["MAIN_UMFUTURE"]=[dict(total=0)]
    n=kwargs["native"]
    n.update(history_digest=fingerprint(kwargs["history"]))
    n["quant_scope_ref"]=quant_receipt_ref(n)
    with pytest.raises(ValueError):
        native_cash_record(OWNER,row,**kwargs)


def test_wallet_history_requires_the_last_page_even_if_the_first_has_the_right_id():
    row, opts, item = data("UM_TO_SPOT")
    old = [item | dict(tranId=i+1000, timestamp=START-20) for i in range(100)]
    pages = opts["history"]["pages"]
    pages["UMFUTURE_MAIN"] = [dict(total=101, rows=[item]+old[1:]),dict(total=101, rows=old[:1])]
    native = opts["native"]
    native.update(history_digest=fingerprint(opts["history"]))
    native["quant_scope_ref"] = quant_receipt_ref(native)
    assert native_cash_record(OWNER,row,**opts) == item
    pages["UMFUTURE_MAIN"].pop()
    native.update(history_digest=fingerprint(opts["history"]))
    native["quant_scope_ref"] = quant_receipt_ref(native)
    with pytest.raises(ValueError):
        native_cash_record(OWNER,row,**opts)


def test_inconclusive_identity_or_an_expired_cut_stops_before_the_next_endpoint():
    row, opts, _ = data()
    viewer = opts["viewer"]
    old = opts["clock"]
    opts["clock"] = lambda: old() if not viewer.gets else START+100+FUNDING_WINDOW_MS
    with pytest.raises(ValueError):
        native_cash_record(OWNER,row,**opts)
    assert len(viewer.gets)==1

@pytest.mark.parametrize("bad", ["ok","uid","stale","amount","blocked","foreign","cross","side","unknown","offset"])
def test_evidence_read_uses_no_coverage_projection_and_no_writes(monkeypatch,bad):
    from backend.services.action import s2_native_source as src
    from backend.services.action.s2_native_cash import bind_evidence_read
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient, Configuration, EARN_PREFIX
    from backend.services.action.spot_sizing import canonical
    row, opts, item = data()
    row.update(key="d"*64,client_id="s2-"+"d"*29)
    row["intent"].update(cash_pin="a"*64,history_digest="8"*64)
    client = BinanceReadonlyClient(Configuration(OWNER[1],"read","unused",1234),attempts=1)
    quant = Configuration(OWNER[1],"quant","dummy",1234)
    spot = dict(uid=OWNER[1],accountType="SPOT",canTrade=True,balances=[dict(asset="USDT",free="5",locked="0")])
    data_ = dict(spot=spot,earn=dict(total=1,rows=[dict(asset="USDT",productId=PRODUCT,totalAmount="10",
                            canRedeem=True,collateralAmount="0")]),
                 um=dict(positions=[],totalWalletBalance="20",totalInitialMargin="0",
                         assets=[dict(asset="USDT",walletBalance="20",availableBalance="20",initialMargin="0")]),
                 mode=dict(canTrade=True,dualSidePosition=True,multiAssetsMargin=False),orders=[],um_orders=[],algo=[])
    if bad=="uid": spot.update(uid="912")
    if bad=="amount": spot["balances"][0]["free"]="5.00000001"
    if bad=="blocked": data_["um_orders"]=[{}]
    if bad=="foreign": row["owner"]=[10,"999"]
    if bad=="cross": data_["mode"]["multiAssetsMargin"]=True
    if bad=="side": item.update(destAccount="FUNDING")
    if bad=="unknown": row["state"]="CLAIMED"
    if bad=="offset": data_["um"]["totalWalletBalance"]="21"
    def get(path,params):
        if path=="/api/v3/account":
            return spot
        if path=="/sapi/v1/asset/transfer":
            return dict(total=0)
        if path.startswith(EARN_PREFIX):
            return opts["viewer"].get(path,params)
        assert "capital/" in path
        return []
    def raw(config,method,path,*args,**kw):
        assert config==quant and method=="GET"
        k,=[key for key,route in src._ROUTES.items() if path==route]
        return 200,{},canonical(data_[k]).encode()
    monkeypatch.setattr(client,"get",get)
    monkeypatch.setattr(src,"connect_spot_transport",raw)
    monkeypatch.setattr(src,"connect_usdm_transport",raw)
    reader=bind_evidence_read(OWNER,clock=lambda:START+100,history_client=client,quant_read=lambda:quant)
    if bad=="ok":
        result=reader(OWNER,row)
        assert result["records"]==[item] and result["native_ref"]=="171"
        assert result["history_digest"]==row["intent"]["history_digest"]
    else:
        if bad=="stale":
            item["time"]=START+181
        with pytest.raises(ValueError, match="QUERY_ONLY"):
            reader(OWNER,row)
