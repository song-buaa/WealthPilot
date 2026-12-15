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
        opening=Decimal(100), closing=Decimal(90),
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
