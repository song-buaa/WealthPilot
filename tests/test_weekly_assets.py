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
