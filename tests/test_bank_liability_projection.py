"""Verify live wealth consumption independently of bank collection or statement writes."""
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Portfolio, WealthItem, WealthSnapshot
from backend.services import wealth_service as wealth
from backend.services.portfolio_history.daily_state import _confirmed_manual_basis


@pytest.fixture
def account(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + str(tmp_path / "bank.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as session:
        session.add(Portfolio(id=1, name="fixture"))
    monkeypatch.setattr(wealth, "get_session", factory)
    monkeypatch.setattr(wealth, "_investment_summary", lambda pid: {"total_assets": 400})
    yield factory
    engine.dispose()


@pytest.mark.parametrize(("category", "scope", "reference"), [
    ("credit_card", "CARD_OUTSTANDING", "0"),
    ("credit_card", "CARD_OUTSTANDING", "32.75"),
    ("consumer_loan", "LOAN_PRINCIPAL", "115"),
    ("consumer_loan", "LOAN_ESTIMATE", "91"),
])
def test_each_liability_has_one_live_value_and_an_unchanged_registration(
        account, monkeypatch, category, scope, reference):
    item = wealth.create_item(1, dict(kind="liability", name="fixture", item_type=category,
                                     current_value=100, value_as_of=date(2025, 11, 5).isoformat()))
    amount = Decimal(reference)
    fact = dict(scope=scope, registered_amount=Decimal("100"), baseline_amount=Decimal("100"),
                amount=amount, quality="REFERENCE_PARTIAL", observation_count=2,
                confirmed_at="2025-12-18T15:00:00+08:00",
                last_activity_at="2026-01-03T11:04:00+08:00", pending_count=1)
    monkeypatch.setattr(wealth, "_native_bank_reference", lambda session, row: fact)
    row, = wealth.list_items(1)
    detail = row["bank_balance"]
    assert row["id"] == item["id"] and row["stored_current_value"] == 100
    assert Decimal(str(row["current_value"])) == amount
    assert row["review_required"] and "BANK_EVENT_COVERAGE_PARTIAL" in row["quality_issues"]
    assert detail["pending_count"] == 1 and detail["last_activity_at"] == fact["last_activity_at"]
    assert detail["original_registered_date"] == item["value_as_of"]
    assert row["last_verified_at"] == item["last_verified_at"]
    if scope == "LOAN_ESTIMATE":
        assert detail["estimate_basis"] == "INSTALLMENT_PRINCIPAL_ASSUMPTION"
        assert "confirmed_amount" not in detail
    archived = _confirmed_manual_basis(row)
    for key in ("current_value", "original_value", "value_as_of", "updated_at", "last_verified_at"):
        assert archived[key] == item[key]
    totals = wealth._current_totals(1)
    assert totals["total_liabilities"] == float(amount)
    assert totals["liability_categories"] == {row["category"]: float(amount)}
    assert totals["net_worth"] == 400 - float(amount)
    wealth._record_aggregate_snapshot(1, totals)
    with account() as db:
        assert db.get(WealthItem, item["id"]).current_value == 100
        assert db.query(WealthSnapshot).one().total_liabilities == 100
    with pytest.raises(ValueError, match="NATIVE_BANK_REFERENCE_CONFIRMATION_REQUIRED"):
        wealth.update_item(1, item["id"], {"current_value": float(amount)})


def test_no_invented_activity_clock_or_pending_count_for_legacy_baseline(account, monkeypatch):
    item = wealth.create_item(1, dict(kind="liability", name="fixture", item_type="credit_card",
                                     current_value=100, value_as_of="2025-11-05"))
    monkeypatch.setattr(wealth, "_native_bank_reference", lambda session, row: dict(
        quality="REFERENCE_PARTIAL", scope="CARD_OUTSTANDING", amount=None))
    row = wealth.get_item(1, item["id"])
    assert row["current_value"] == 100 and "stored_current_value" not in row
    assert not {"pending_count", "last_activity_at", "original_registered_date"}.intersection(row["bank_balance"])
