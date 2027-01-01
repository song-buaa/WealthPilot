"""Offline same-holder wallet projection and original publication tests."""
from decimal import Decimal
import json
from urllib.parse import parse_qsl

import pytest

from app.models import Position
from app.sync_status import unvalued_source_assets
from services.broker_sync.models import PositionSnapshot, PositionSnapshotRun
from backend.services.broker_sync.binance.client import WALLET_DETAILS, UM_ACCOUNT, EARN_PREFIX
from backend.services.broker_sync.binance.sync_service import BinanceSyncService
from tests.test_binance_spot import Source, CONFIG, context  # noqa: F401


def detail(asset, free, locked="0"):
    return dict(asset=asset, free=free, locked=locked, freeze="0", withdrawing="0")


def wallet(name, *items):
    return dict(walletName=name, activate=True, balance="1" if items else "0", assetBalances=list(items))


class Account(Source):
    def __init__(self):
        super().__init__()
        self.fills = []
        self.balances += [dict(asset="LD"+k, free=v,locked="0")
                          for k,v in (("BTC","0.00003"),("USDT","6"),("USDC","4"))]
        self.other_prices["USDCUSDT"]="0.98"
        self.wallets = [
            wallet("Spot", detail("BTC","0.00123456","0.00000001"), detail("USDT","100","20")),
            wallet("Earn",detail("USDT","7"), detail("BTC","0.00400001"), detail("USDC","5")),
            wallet("USDⓈ-M Futures", detail("USDT","10")), wallet("Funding")]
        self.margin = dict(totalWalletBalance="10", totalMarginBalance="9", totalUnrealizedProfit="-1",
            positions=[{"positionAmt":"-1"}],assets=[dict(asset="USDT",walletBalance="10",
                unrealizedProfit="-1",marginBalance="9",availableBalance="3",initialMargin="6")])
        self.products = {k:dict(asset=k, productId=k+"001", totalAmount=v, collateralAmount="0",
                                canRedeem=True, cumulativeRealTimeRewards="0.00001")
                         for k,v in (("BTC","0.004"),("USDT","7"),("USDC","5"))}
        self.uid_drift = False
        self.counter = 0

    def transport(self,path,query,headers):
        params = dict(parse_qsl(query))
        if path == WALLET_DETAILS:
            assert params["needBalanceDetail"]=="true"
            doc = self.wallets
        elif path == UM_ACCOUNT:
            doc = self.margin
        elif path == EARN_PREFIX+"position":
            asset = params["asset"]
            doc = dict(total=1,rows=[self.products[asset]])
        else:
            if path=="/api/v3/account":
                self.counter += 1
                if self.uid_drift and self.counter==2:
                    self.uid="different"
            return super().transport(path, query, headers)
        assert "signature" in params and headers["X-MBX-APIKEY"] == self.config.api_key
        self.calls.append((path,params))
        return 200,{},json.dumps(doc).encode()

    def run(self, db):
        svc = BinanceSyncService(CONFIG,client=self.client(),registered_wallets=True)
        return svc.sync_and_persist(db)


def test_publish_registered_inventory_and_repeat_without_double_count(context):
    source = Account()
    with context.sessions() as db:
        for _ in range(2):
            rid = source.run(db)
            meta = json.loads(db.get(PositionSnapshotRun,rid).context_json)
            facts = meta["binance_valuation"]
            assert meta["complete"] and facts["status"]=="RECONCILED"
            assert not meta["unvalued_assets"] and unvalued_source_assets(db.connection(),7)==[]
            rows={r.symbol:r for r in db.query(PositionSnapshot).filter_by(run_id=rid)}
            assert set(rows)=={"BTC:CRYPTO","USDT:CRYPTO","USDC:CRYPTO"}
            assert rows["BTC:CRYPTO"].quantity==Decimal("0.00523457")
            assert rows["BTC:CRYPTO"].available_quantity==Decimal("0.00123456")
            assert rows["USDT:CRYPTO"].quantity==136
            assert rows["USDT:CRYPTO"].available_quantity==100
            assert rows["USDC:CRYPTO"].current_price==Decimal(".98")
            assert rows["USDC:CRYPTO"].market_value==Decimal("4.9")
            assert rows["USDC:CRYPTO"].available_quantity==0
            assert sum(r.market_value for r in rows.values())==Decimal("664.357")
            assert Decimal(facts["assets"]["BTC"]["wallet_rounding_difference"]) == Decimal("-.00000001")
            assert db.query(Position).filter_by(broker="binance").count()==3
            for s in rows.values():
                item = json.loads(s.raw_data_json)["wallet_components"]
                assert Decimal(item["quantity"])==s.quantity
                assert Decimal(item["spot_free"])==s.available_quantity
                assert sum(Decimal(item[k]) for k in ("spot_quantity","earn_quantity","um_equity"))==s.quantity
        assert not any(str(k.get("symbol","")).startswith("LD") for _,k in source.calls)


@pytest.mark.parametrize("fault", ["wallet", "duplicate", "directory", "transit", "movement", "collateral",
                                   "other_wallet", "duplicate_um", "pnl", "asset", "excess", "receipt", "identity"])
def test_conflicts_never_replace_last_good_or_imply_zero(context, fault):
    source=Account()
    with context.sessions() as db:
        old=source.run(db)
        def read():
            return sorted((r.symbol,r.quantity,r.market_value_cny) for r in db.query(Position).filter_by(broker="binance"))
        previous=read()
        source.counter=0
        if fault=="wallet": source.wallets[2]["assetBalances"][0]["free"]="11"
        if fault=="duplicate": source.wallets.append(wallet("Spot"))
        if fault=="directory": source.wallets.pop(2)
        if fault=="transit": source.wallets[1]["assetBalances"][0]["withdrawing"]="1"
        if fault=="movement": source.wallets[0]["assetBalances"][1]["free"]="49"
        if fault=="collateral": source.products["USDT"]["collateralAmount"]="2"
        if fault=="other_wallet": source.wallets[-1]=wallet("Funding",detail("USDT","0.3"))
        if fault=="duplicate_um": source.margin["assets"].append(dict(source.margin["assets"][0]))
        if fault=="pnl": source.margin["totalUnrealizedProfit"]="0"
        if fault=="asset": source.products["BTC"]["asset"]="USDC"
        if fault=="excess": source.products["USDC"]["totalAmount"]="5.000001"
        if fault=="receipt": source.balances[-1]["free"]="0"
        if fault=="identity": source.uid_drift=True
        with pytest.raises(ValueError):
            source.run(db)
        assert previous==read()
        last=db.query(PositionSnapshotRun).order_by(PositionSnapshotRun.id.desc()).first()
        assert last.status=="failed" and last.id>old
        assert db.query(PositionSnapshot).filter_by(run_id=last.id).count()==0


def test_readonly_wallet_routes_reject_unbound_and_foreign_parameters():
    client=Account().client()
    for path,args in [(WALLET_DETAILS,{"needBalanceDetail":"true"}),(UM_ACCOUNT,{})]:
        with pytest.raises(ValueError):
            client.get(path,args)
    client.get("/api/v3/account")
    for path,args in [(WALLET_DETAILS,{}),(WALLET_DETAILS,{"needBalanceDetail":"false"}),
                      (UM_ACCOUNT,{"symbol":"BTCUSDT"}),("/fapi/v1/order",{})]:
        with pytest.raises(ValueError):
            client.get(path,args)


def test_partial_subscription_redemption_and_margin_transfer_conserve_principal(context):
    """Replay settlement states, including duplicate reads of the same split."""
    source = Account()
    with context.sessions() as db:
        # Each observation includes a fixed Spot lock and an unrealized loss.
        for free, earned, margin in [(100, 7, 10), (98, 9, 10), (98, 9, 10), (96, 11, 10),
                                     (99, 8, 10), (100, 7, 10), (95, 7, 15), (100, 7, 10)]:
            source.balances[1]["free"] = str(free)
            source.balances[3]["free"] = str(earned)
            source.wallets[0]["assetBalances"][1]["free"] = str(free)
            source.wallets[1]["assetBalances"][0]["free"] = str(earned)
            source.products["USDT"]["totalAmount"] = str(earned)
            source.wallets[2]["assetBalances"][0]["free"] = str(margin)
            source.margin.update(totalWalletBalance=str(margin), totalMarginBalance=str(margin-1))
            source.margin["assets"][0].update(walletBalance=str(margin), marginBalance=str(margin-1))
            run = source.run(db)
            row = db.query(PositionSnapshot).filter_by(run_id=run, symbol="USDT:CRYPTO").one()
            assert row.quantity == 136 and row.available_quantity == free
            assert row.market_value == 136
            assert not db.get(PositionSnapshotRun, run).context_json.count('"history_import_id"')
        assert db.query(Position).filter_by(broker="binance").count() == 3


def test_missing_underlying_quote_preserves_gap_once(context):
    source = Account()
    with context.sessions() as db:
        source.run(db)
        source.other_prices.clear()
        run = source.run(db)
        meta = json.loads(db.get(PositionSnapshotRun, run).context_json)
        assert not meta["complete"] and meta["binance_valuation"]["status"] == "PARTIAL"
        gap, = unvalued_source_assets(db.connection(), 7)
        assert gap["asset"] == "USDC" and gap["last_good_retained"]
        assert Decimal(gap["quantity"]) == 5 and gap["market_value_cny"] is None
        assert not db.query(PositionSnapshot).filter_by(run_id=run, symbol="USDC:CRYPTO").count()


@pytest.mark.parametrize("wallet_total,profit", [("9","-1"), ("11","1"), ("10","1"), ("10","0")])
def test_margin_summary_never_adds_pnl_twice_or_to_free_cash(context, wallet_total, profit):
    source = Account()
    source.wallets[2]["assetBalances"][0]["free"] = wallet_total
    equity = str(Decimal("10") + Decimal(profit))
    source.margin.update(totalMarginBalance=equity, totalUnrealizedProfit=profit)
    source.margin["assets"][0].update(marginBalance=equity, unrealizedProfit=profit)
    with context.sessions() as db:
        run_id = source.run(db)
        meta = json.loads(db.get(PositionSnapshotRun, run_id).context_json)
        row = meta["binance_valuation"]["assets"]["USDT"]
        assert Decimal(row["quantity"]) == Decimal(127) + Decimal(equity)
        assert Decimal(row["um_equity"]) == Decimal(equity)
        assert Decimal(row["spot_free"]) == Decimal("100")
        assert meta["um_observation"]["directory_basis"] == (
            "MARGIN_BALANCE" if wallet_total != "10" else "WALLET_BALANCE")
        assert meta["um_observation"]["directory_value"] == wallet_total
        assert sum(path == WALLET_DETAILS for path, _ in source.calls) == 1


def test_adjacent_directory_requires_exact_mark_and_unchanged_other_wallets(context):
    source = Account()
    original = source.transport
    def next_tick(path, query, headers):
        if path == WALLET_DETAILS:
            source.wallets[2]["assetBalances"][0]["free"] = "9" if any(
                p == UM_ACCOUNT for p, _ in source.calls) else "9.001"
        return original(path,query,headers)
    source.transport = next_tick
    with context.sessions() as db:
        run = source.run(db)
        fact = json.loads(db.get(PositionSnapshotRun, run).context_json)
        assert fact["um_directory_rechecked_at"] >= fact["um_observation"]["observed_at"]
        assert fact["um_observation"]["directory_value"] == "9"
        assert sum(p == WALLET_DETAILS for p, _ in source.calls) == 2
        assert sum(p == UM_ACCOUNT for p, _ in source.calls) == 1


def test_real_conflict_cannot_silently_publish_or_collapse_to_generic(context):
    source = Account()
    with context.sessions() as db:
        old = source.run(db)
        source.counter = 0
        source.wallets[2]["assetBalances"][0]["free"] = "9.00000001"
        with pytest.raises(ValueError, match="^BINANCE_UM_DIRECTORY_CONFLICT$"):
            source.run(db)
        saved = db.query(PositionSnapshotRun).filter_by(broker="binance").order_by(PositionSnapshotRun.id.desc()).first()
        assert saved.error_message == "BINANCE_UM_DIRECTORY_CONFLICT"
        assert saved.status == "failed"
        assert db.query(PositionSnapshot).filter_by(run_id=saved.id).count() == 0
        assert db.query(PositionSnapshot).filter_by(run_id=old).count() == 3


@pytest.mark.parametrize("fault", ["total", "pnl", "idle", "other", "not_decimal"])
def test_matching_mark_never_overrides_invalid_margin_evidence(fault):
    from backend.services.broker_sync.binance.wallet_valuation import _um_equity
    raw = Account().margin
    if fault == "total":
        raw["totalMarginBalance"]="10"
    if fault == "pnl":
        raw["assets"][0]["unrealizedProfit"] = "1"
    if fault == "idle":
        raw["positions"]=[]
    if fault == "other":
        raw["assets"].append(dict(asset="BTC",walletBalance="1",marginBalance="0"))
    if fault == "not_decimal":
        raw["assets"][0]["walletBalance"]="NaN"
    with pytest.raises(ValueError):
        _um_equity(raw,{"USDT": Decimal("9")})


def test_directory_recheck_cannot_hide_wallet_cash_drift(context):
    src = Account()
    original = src.transport

    def moved(path, query, headers):
        if path == WALLET_DETAILS:
            if any(k == UM_ACCOUNT for k, _ in src.calls):
                src.wallets[0]["assetBalances"][1]["free"] = "99"
                src.wallets[2]["assetBalances"][0]["free"] = "9"
            else:
                src.wallets[2]["assetBalances"][0]["free"] = "9.01"
        return original(path, query, headers)

    src.transport = moved
    with context.sessions() as db:
        with pytest.raises(ValueError, match="^BINANCE_WALLET_CLOCK_OR_MOVEMENT$"):
            src.run(db)
        assert not db.query(PositionSnapshot).filter_by(broker="binance").count()


def test_registered_exit_retires_only_native_zero(context):
    source = Account()
    with context.sessions() as db:
        old = source.run(db)
        source.balances = [r for r in source.balances if r["asset"] != "LDUSDC"]
        source.balances.append(dict(asset="USDC", free="0", locked="0"))
        source.wallets[1]["assetBalances"].pop()
        after = source.run(db)
        assert db.query(PositionSnapshot).filter_by(run_id=old, symbol="USDC:CRYPTO").count() == 1
        assert db.query(PositionSnapshot).filter_by(run_id=after, symbol="USDC:CRYPTO").count() == 0
        assert db.query(Position).filter_by(broker="binance", symbol="USDC:CRYPTO").count() == 0
        assert db.query(Position).filter_by(broker="binance").count() == 2
        assert "UNCOVERED_POSITIONS_RETAINED" not in db.get(PositionSnapshotRun, after).context_json
