from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models import WealthItem, WealthItemSnapshot
from backend.services.portfolio_history import weekly_assets as assets, weekly_report as report


def test_registered_balance_carries_and_future_record_cannot_replace_it(monkeypatch):
    engine = create_engine("sqlite://")
    WealthItem.__table__.create(engine)
    WealthItemSnapshot.__table__.create(engine)
    with Session(engine) as session:
        item = WealthItem(id=7, portfolio_id=1, kind="ASSET", item_type="bank_cash", category="cash",
                          name="registered", currency="HKD", value_as_of=date(2026, 12, 7),
                          updated_at=datetime(2026, 12, 7), original_value=100, current_value=84)
        session.add_all([item, WealthItemSnapshot(item_id=7, value=40, value_as_of=date(2026, 9, 2),
                                                 created_at=datetime(2026, 9, 2)),
                         WealthItemSnapshot(item_id=7, value=84, value_as_of=date(2026, 12, 7),
                                             created_at=datetime(2026, 12, 7))])
        monkeypatch.setattr(assets, "fx", lambda *a, **kw: (date(2026, 12, 11), None, Decimal(".85")))
        prior = assets.bank_mark(session, 1, "HSBC_ONE", date(2026, 12, 6), {})
        later = assets.bank_mark(session, 1, "HSBC_ONE", date(2026, 12, 13), {})
        assert prior.amount == 40 and "登记人民币等值" in prior.detail
        assert later.amount == 85 and later.categories == {"CASH": Decimal(85)} and "100.00 HKD" in later.detail
        assert assets.bank_mark(session, 2, "HSBC_ONE", date(2026, 12, 13), {}) is None
        item.already_investment_accounted = True
        assert assets.bank_mark(session, 1, "HSBC_ONE", date(2026, 12, 13), {}) is None


def test_guojin_reviewed_close_is_valuation_only_and_does_not_backfill_previous_boundary(monkeypatch):
    monkeypatch.setattr(assets, "runs", lambda *args: SimpleNamespace(limit=lambda _limit: ()))
    book = SimpleNamespace(reviewed=[SimpleNamespace(
        opening_date=date(2026, 11, 30), closing_date=date(2026, 12, 12),
        opening=Decimal(100), closing=Decimal(90), evidence=("a"*64,),
    )])
    owner = "bound", book
    assert assets.guojin_mark(None, 1, owner, date(2026, 12, 6)) is None
    mark = assets.guojin_mark(None, 1, owner, date(2026, 12, 13))
    assert mark.amount == 90 and not mark.categories
    opening = {"TIGER": assets.AssetMark(Decimal(100), "", {"EQUITY": Decimal(80)})}
    closing = {**opening, "GUOJIN": mark}
    assert report.asset_label(closing) == "有估值小计（老虎证券、国金证券）"
    lines = report.allocation(opening, closing)
    assert "| 股票及权益基金 | 80.00 | 80.00% | 80.00 | 42.11% |" in lines
    assert "| 未拆分净值 | 20.00 | 20.00% | 110.00 | 57.89% |" in lines


def test_manual_guojin_partial_mark_does_not_claim_six_account_total(monkeypatch):
    import json
    stamp = "2026-12-18T09:30:00+08:00"
    receipt = dict(source="guojin_manual_market", positions_as_of="2026-12-18", price_as_of=stamp,
                   cash_as_of=None, cash_balance_cny=None, complete=False,
                   fx={"HKD": dict(rate="0.85", rate_date="2026-12-18", fetched_at=stamp, quality="current")})
    holding = SimpleNamespace(symbol="0700:HK", vehicle_type="STOCK", quantity=Decimal(10), current_price=Decimal(20),
                              currency="HKD", economic_asset_class="EQUITY", raw_data_json=json.dumps({"quote": {"quote_time": stamp, "trading_date": "2026-12-18"}}))
    run = SimpleNamespace(id=1, broker="guojin", context_json=json.dumps(receipt))
    session = SimpleNamespace(query=lambda _: SimpleNamespace(filter_by=lambda **kw: [holding]))
    monkeypatch.setattr(assets, "runs", lambda *args: SimpleNamespace(limit=lambda _: (run,)))
    owner = "native", SimpleNamespace(reviewed=[])
    mark = assets.guojin_mark(session, 1, owner, date(2026, 12, 19))
    assert mark.amount == 170 and not mark.complete
    assert mark.instruments is None  # incomplete holdings may not become attribution evidence
    assert mark.categories == {"EQUITY": Decimal(170)}
    assert "现金未知" in mark.detail
    all_marks = {name: assets.AssetMark(Decimal(1), "", {}) for name in assets.SOURCES}
    all_marks["GUOJIN"] = mark
    assert "国金证券部分" in report.asset_label(all_marks)
    assert assets.guojin_mark(session, 1, owner, date(2026, 12, 18)) is None
    receipt["positions_as_of"] = "2026-12-01"
    run.context_json = json.dumps(receipt)
    assert assets.guojin_mark(session, 1, owner, date(2026, 12, 19)).amount == 170
    holding.symbol = ""
    assert assets.guojin_mark(session, 1, owner, date(2026, 12, 19)) is None


def test_bound_native_wallet_mark_counts_underlying_once_and_never_establishes_spot_principal(monkeypatch):
    import json
    import pytest
    from backend.services.portfolio_history.weekly_returns import spot_value

    seen = "2026-12-18T15:58:00Z"
    assets_by_coin = {
        "USDT": dict(spot_quantity="1", earn_quantity="8", um_equity="2", quantity="11", price="1"),
        "BTC": dict(spot_quantity="0.1", earn_quantity=".2", um_equity="0", quantity=".3", price="100"),
        "USDC": dict(spot_quantity="0", earn_quantity="3", um_equity="0", quantity="3", price=".98"),
    }
    for item in assets_by_coin.values():
        item.update(observed_at=seen, source_status="RECONCILED", price_as_of=seen, quote_asset="USDT")
    native = dict(schema="wp.binance.valuation.v1", status="RECONCILED", assets=assets_by_coin,
                  scope="REGISTERED_WALLETS", receipt_basis="REFERENCE_ONLY", positions_counted_once=True)
    meta = dict(source="binance_spot_account", complete=True, binance_valuation=native,
                asset_price_times={asset+":CRYPTO": dict(pair=asset+"USDT", price_as_of=seen,
                    age_at_validation_ms=18000) for asset in ("BTC", "USDC")},
                balance_inventory=[dict(asset="LDBTC", quantity="1200")])
    run = SimpleNamespace(id=8, account_id="fixture", broker="binance", sync_source="api",
                          finished_at=datetime(2026, 12, 18, 15, 59))
    items = [SimpleNamespace(symbol=a+":CRYPTO", raw_symbol=a, quantity=Decimal(v["quantity"]),
                              current_price=Decimal(v["price"]), currency="USDT")
             for a, v in assets_by_coin.items()]

    class Bound:
        def filter_by(self, **kwargs):
            assert kwargs == dict(run_id=8, account_id="fixture", broker="binance")
            return items
        def first(self):
            return run

    session = SimpleNamespace(query=lambda *_: Bound())
    monkeypatch.setattr(assets, "runs", lambda *args: Bound())

    def mark():
        run.context_json = json.dumps(meta)
        return assets.broker_mark(session, 7, None, "BINANCE_SPOT", ("fixture", None),
                                  date(2026, 12, 19), lambda day: (day, None, Decimal("7")))

    result = mark()
    assert result.amount == Decimal("43.94") * 7
    assert result.categories == {"BTC": 210, "CASH": 77, "OTHER": Decimal("2.94") * 7}
    assert result.instruments["BTC:CRYPTO"].quantity == Decimal(".3")
    assert result.evidence_refs == ("Run 8",)
    assert result.complete
    with pytest.raises(ValueError, match="SPOT_SCOPE"):
        spot_value(session, run)
    native["status"] = "PARTIAL"
    assert not mark().complete
    # Last good inventory cannot be used as a current missing wallet.
    assets_by_coin["BTC"]["earn_quantity"] = None
    assert mark() is None
    assets_by_coin["BTC"]["earn_quantity"] = ".2"
    assets_by_coin["USDT"]["observed_at"] = "2026-12-18T16:00:00Z"
    assert mark() is None
    assets_by_coin["USDT"]["observed_at"] = seen
    assets_by_coin["USDC"]["quantity"] = "6"
    assert mark() is None
    assets_by_coin["USDC"]["quantity"] = "3"
    assets_by_coin["USDC"]["price_as_of"] = "2026-12-18T16:00:00Z"
    assert mark() is None
    assets_by_coin["USDC"]["price_as_of"] = seen
    assets_by_coin["USD"] = dict(spot_quantity="3", earn_quantity="0", um_equity="0", quantity="3", price="1",
                                 observed_at=seen, source_status="RECONCILED", price_as_of=None, quote_asset="USD")
    items.append(SimpleNamespace(symbol="CASH-USD:US", raw_symbol="CASH-USD", quantity=Decimal("3"),
                                 current_price=Decimal(1), currency="USD"))
    native["status"] = "RECONCILED"
    with_cash = mark()
    assert with_cash.amount == result.amount + 21 and with_cash.complete
    items.append(items[0])
    assert mark() is None
