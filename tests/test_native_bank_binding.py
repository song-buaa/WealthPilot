from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.manual_wealth_schema import DDL
from app.models import Portfolio, WealthItem, WealthItemSnapshot
from backend.services.manual_wealth import _version
from backend.services.portfolio_history.native_bank_binding import confirm_baseline
from backend.services.wealth_service import registered_bank_identity


def test_baseline_receipt_keeps_existing_amount_and_version(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "baseline.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory.begin() as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name="fixture"))
        item = WealthItem(id=10, portfolio_id=1, kind="LIABILITY", name="fixture",
                          item_type="credit_loan", category="loan", currency="CNY",
                          current_value=100, original_value=100, value_as_of=date(2026, 12, 1))
        db.add(item)
        db.flush()
    with factory() as db:
        item = db.get(WealthItem, 10)
        identity, version = registered_bank_identity(item), _version(item)
    args = dict(portfolio_id=1, item_id=10, expected_identity=identity, expected_version=version,
                amount=Decimal("100"), confirmed_at=datetime(2026, 12, 18, 15, tzinfo=ZoneInfo("Asia/Shanghai")),
                confirmation_ref="fixture-approval")
    with factory() as db:
        assert confirm_baseline(db, **args)["replayed"] is False
    with factory() as db:
        assert confirm_baseline(db, **args)["replayed"] is True
        assert _version(db.get(WealthItem, 10)) == version
        assert db.query(WealthItemSnapshot).count() == 0
        assert db.execute(text("SELECT count(*) FROM manual_wealth_receipts")).scalar() == 1
    with factory() as db, pytest.raises(ValueError, match="VERSION_CONFLICT"):
        confirm_baseline(db, **dict(args, amount=Decimal("101")))


def test_observation_receipt_is_idempotent_and_conflicts_fail_closed(tmp_path):
    from backend.services.portfolio_history.native_bank_binding import record_fact
    from backend.services.portfolio_history.native_bank_notices import Notice
    engine = create_engine("sqlite:///" + str(tmp_path / "facts.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    boundary = datetime(2026, 12, 18, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    with factory.begin() as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name="fixture"))
        db.add(WealthItem(id=10, portfolio_id=1, kind="LIABILITY", name="fixture",
                          item_type="credit_loan", category="loan", currency="CNY",
                          current_value=100, original_value=100, value_as_of=date(2026, 12, 1)))
    with factory() as db:
        item = db.get(WealthItem, 10)
        identity, version = registered_bank_identity(item), _version(item)
    with factory() as db:
        base = confirm_baseline(db, portfolio_id=1, item_id=10, expected_identity=identity,
                                expected_version=version, amount=Decimal("100"), confirmed_at=boundary,
                                confirmation_ref="fixture-approval")
    event = Notice("REPAYMENT_TOTAL", Decimal("15"), boundary, "sms-guid", "wealth:10")
    args = dict(portfolio_id=1, baseline_ref=base["key"])
    with factory() as db:
        assert record_fact(db, **args, fact=event)["replayed"] is False
    with factory() as db:
        assert record_fact(db, **args, fact=event)["replayed"] is True
        item = db.get(WealthItem, 10)
        assert item.current_value == 100
        from backend.services.portfolio_history.native_bank_binding import read_reference
        assert read_reference(db, item, base["key"])["amount"] == Decimal("100")
        assert read_reference(db, item, base["key"])["observation_count"] == 1
    from dataclasses import replace
    with factory() as db, pytest.raises(ValueError, match="SOURCE_CONFLICT"):
        record_fact(db, **args, fact=replace(event, amount=Decimal("16")))
