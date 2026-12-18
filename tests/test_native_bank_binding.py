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


def test_native_spool_reuses_receipt_without_double_count(tmp_path):
    import json
    from backend.services.portfolio_history.native_bank_spool import Rule, poll_spool, APPLE_EPOCH
    engine = create_engine("sqlite:///" + str(tmp_path / "spool.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    boundary = datetime(2026, 12, 18, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    with factory.begin() as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name="fixture"))
        db.add(WealthItem(id=10, portfolio_id=1, kind="ASSET", name="fixture",
                          item_type="bank_cash", category="cash_deposits", currency="CNY",
                          current_value=100, original_value=100, value_as_of=date(2026, 12, 1)))
    with factory() as db:
        item = db.get(WealthItem, 10)
        identity, version = registered_bank_identity(item), _version(item)
    with factory() as db:
        base = confirm_baseline(db, portfolio_id=1, item_id=10, expected_identity=identity,
                                expected_version=version, amount=Decimal("100"), confirmed_at=boundary,
                                confirmation_ref="fixture")
    stamp = boundary.replace(hour=16)
    spool = tmp_path / "notices.json"
    spool.write_text(json.dumps([dict(rowid=1,guid="fixture-guid",sender="test",
                                      appleNS=int((stamp.timestamp()-APPLE_EPOCH)*1e9),
                                      body="【招商银行】您账户1234于12月18日16:00实时转至他行人民币20.00，余额0.00，收款人测试")]))
    spool.chmod(0o600)
    rule = Rule(bank="CMB", sender="test", account_ref="wealth:10", portfolio_id=1,
                baseline_ref=base["key"], card="1234")
    assert poll_spool(engine, spool, [rule], now=stamp)["recorded"] == 1
    assert poll_spool(engine, spool, [rule], now=stamp)["replayed"] == 1
    from backend.services.portfolio_history.native_bank_binding import read_reference
    with factory() as db:
        item = db.get(WealthItem, 10)
        assert item.current_value == 100
        assert read_reference(db, item, base["key"])["amount"] == Decimal("80")


def test_cmb_reference_projects_once_preserves_confirmed_row(tmp_path, monkeypatch):
    from backend.services import wealth_service
    from backend.services.portfolio_history.native_bank_binding import record_fact
    from backend.services.portfolio_history.native_bank_notices import Notice
    engine = create_engine("sqlite:///" + str(tmp_path / "cmb.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    boundary = datetime(2026, 12, 18, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    with factory.begin() as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name="fixture"))
        db.add(WealthItem(id=6, portfolio_id=1, kind="ASSET", name="fixture", item_type="bank_cash",
                          category="cash_deposits", currency="CNY", current_value=100, original_value=100,
                          value_as_of=date(2026, 12, 18)))
    with factory() as db:
        item = db.get(WealthItem, 6)
        identity, version = registered_bank_identity(item), _version(item)
    with factory() as db:
        base = confirm_baseline(db, portfolio_id=1, item_id=6, expected_identity=identity, expected_version=version,
                                amount=Decimal("100"), confirmed_at=boundary, confirmation_ref="fixture",
                                scope="CMB_COMBINED")
    with factory() as db:
        record_fact(db, portfolio_id=1, baseline_ref=base["key"],
                    fact=Notice("EXTERNAL_OUT", Decimal("20"), boundary.replace(hour=16), "sms", "wealth:6"))
    monkeypatch.setattr(wealth_service, "get_session", factory)
    row = wealth_service.get_item(1, 6)
    assert row["current_value"] == 80 and row["stored_current_value"] == 100
    assert row["original_value"] is None and row["bank_balance"]["confirmed_amount"] == 100
    assert wealth_service._manual_totals(1)["non_investment_assets"] == 80
    with factory() as db:
        assert db.get(WealthItem, 6).current_value == 100


def test_installment_estimate_is_current_liability_with_prior_registration_preserved(tmp_path, monkeypatch):
    from backend.services import wealth_service
    engine = create_engine("sqlite:///" + str(tmp_path / "estimate.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    boundary = datetime(2026, 12, 18, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    with factory.begin() as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name="fixture"))
        db.add(WealthItem(id=14, portfolio_id=1, kind="LIABILITY", name="fixture", item_type="consumer_loan",
                          category="loan", currency="CNY", current_value=100, original_value=100,
                          value_as_of=date(2026, 12, 18)))
    with factory() as db:
        item = db.get(WealthItem, 14)
        identity, version = registered_bank_identity(item), _version(item)
    with factory() as db:
        confirm_baseline(db, portfolio_id=1, item_id=14, expected_identity=identity, expected_version=version,
                         amount=Decimal("90"), confirmed_at=boundary, confirmation_ref="fixture-approval",
                         scope="LOAN_ESTIMATE")
    monkeypatch.setattr(wealth_service, "get_session", factory)
    row = wealth_service.get_item(1, 14)
    assert row["current_value"] == 90 and row["stored_current_value"] == 100
    assert row["bank_balance"]["reference_amount"] == 90
    assert row["bank_balance"]["estimate_basis"] == "INSTALLMENT_PRINCIPAL_ASSUMPTION"
    assert "confirmed_amount" not in row["bank_balance"]
    assert wealth_service._manual_totals(1)["liabilities"] == 90
    assert wealth_service._manual_totals(1)["native_liability_adjustment"] == -10
    with factory() as db:
        assert db.get(WealthItem, 14).current_value == 100


def test_unversioned_wealth_snapshot_retains_confirmed_basis(tmp_path, monkeypatch):
    from app.models import WealthSnapshot
    from backend.services import wealth_service
    engine = create_engine("sqlite:///" + str(tmp_path / "aggregate.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory.begin() as db:
        db.add(Portfolio(id=1, name="fixture"))
    monkeypatch.setattr(wealth_service, "get_session", factory)
    totals = dict(total_assets=80, total_liabilities=30, net_worth=50, non_investment_assets=80,
                  investment_assets=0, investment_profit_loss=0, pension_benefit_value=0,
                  native_wealth_quality=[{"quality": "REFERENCE_PARTIAL"}],
                  native_asset_adjustment=-20, native_liability_adjustment=10)
    wealth_service._record_aggregate_snapshot(1, totals)
    with factory() as db:
        snapshot = db.query(WealthSnapshot).one()
        assert (snapshot.total_assets, snapshot.total_liabilities, snapshot.net_worth) == (100, 20, 80)
    assert totals["net_worth"] == 50


def test_live_private_native_disable_is_consumed_without_restart(tmp_path):
    import json
    from backend.services.consumption.gmail_sync import SyncRuntime
    path = tmp_path / "config.json"
    runtime = object.__new__(SyncRuntime)
    runtime._native_config_path = str(path)
    path.write_text(json.dumps({"native_sms_source": {"enabled": True}})); path.chmod(0o600)
    assert runtime._native_source("native_sms_source", None)["enabled"] is True
    path.write_text(json.dumps({"native_sms_source": {"enabled": False}}))
    assert runtime._native_source("native_sms_source", {"enabled": True})["enabled"] is False
    path.write_text("invalid")
    assert runtime._native_source("native_sms_source", {"enabled": True}) is None
    for malformed in ("null", "[]", '"unexpected"'):
        path.write_text(malformed)
        assert runtime._native_source("native_sms_source", {"enabled": True}) is None
