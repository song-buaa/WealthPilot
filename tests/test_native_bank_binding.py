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


def test_reviewed_pension_payment_and_bounded_refund(tmp_path, monkeypatch):
    from backend.services.portfolio_history.native_bank_binding import read_reference, record_fact
    from backend.services.portfolio_history.native_bank_notices import Notice
    from backend.services import wealth_service
    engine = create_engine("sqlite:///" + str(tmp_path / "premium.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    boundary = datetime(2026, 12, 18, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    with factory.begin() as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name="fixture"))
        db.add(WealthItem(id=6, portfolio_id=1, kind="ASSET", name="cash", item_type="bank_cash",
                          category="cash_deposits", currency="CNY", current_value=1000,
                          original_value=1000, value_as_of=boundary.date()))
        db.add(WealthItem(id=11, portfolio_id=1, kind="ASSET", name="pension",
                          item_type="pension_insurance", category="retirement_long_term", currency="CNY",
                          current_value=2000, original_value=2000, value_as_of=boundary.date(),
                          included_in_net_worth=False))
    def anchor(item_id, amount, scope):
        with factory() as db:
            item = db.get(WealthItem, item_id)
            identity, version = registered_bank_identity(item), _version(item)
        with factory() as db:
            return confirm_baseline(db, portfolio_id=1, item_id=item_id, expected_identity=identity,
                                    expected_version=version, amount=Decimal(amount), confirmed_at=boundary,
                                    confirmation_ref="reviewed-fixture", scope=scope)["key"]
    cash = anchor(6, "1000", "CMB_COMBINED")
    pension = anchor(11, "2000", "PENSION_PREMIUM")
    with pytest.raises(ValueError, match="PENSION_PREMIUM_BASELINE_EXISTS"):
        anchor(11, "2000", "REFERENCE_ONLY")
    with factory.begin() as db:
        db.add(WealthItem(id=12, portfolio_id=1, kind="ASSET", name="linked pension",
                          item_type="pension_insurance", category="retirement_long_term", currency="CNY",
                          current_value=2000, original_value=2000, value_as_of=boundary.date(),
                          included_in_net_worth=False, already_investment_accounted=True))
    with pytest.raises(ValueError, match="IDENTITY_UNVERIFIED|SCOPE_UNVERIFIED"):
        anchor(12, "2000", "PENSION_PREMIUM")
    at = boundary.replace(hour=16)
    def write(base, fact, **kwargs):
        with factory() as db:
            return record_fact(db, portfolio_id=1, baseline_ref=base, fact=fact, **kwargs)
    def pair(ref, amount, *, refund_of=None, at=at):
        reverse = refund_of is not None
        cash_fact = Notice("EXTERNAL_IN" if reverse else "EXTERNAL_OUT", Decimal(amount), at, ref, "wealth:6")
        cash_key = write(cash, cash_fact)["key"]
        premium = Notice("EXTERNAL_OUT" if reverse else "EXTERNAL_IN", Decimal(amount), at, ref,
                         "wealth:11", obligation_ref=refund_of)
        return premium, dict(premium_cash_ref=cash_key, premium_confirmation_ref="reviewed-event")
    def amount():
        with factory() as db:
            item = db.get(WealthItem, 11)
            assert item.current_value == 2000
            view = wealth_service._item_to_dict(item, db)
            assert view["bank_balance"]["amount_semantics"] == "cumulative_paid_premium"
            assert not view["effective_included_in_net_worth"]
            assert view["current_value"] == float(read_reference(db, item, pension)["amount"])
            return view["current_value"]
    payment, proof = pair("pay", "50")
    assert amount() == 2000
    with pytest.raises(ValueError, match="EVIDENCE_REQUIRED"):
        write(pension, payment)
    assert not write(pension, payment, **proof)["replayed"]
    assert write(pension, payment, **proof)["replayed"] and amount() == 2050
    monkeypatch.setattr(wealth_service, "get_session", factory)
    totals = wealth_service._manual_totals(1)
    assert totals["pension_benefit_value"] == 4050
    assert totals["non_investment_assets"] == 950
    with factory() as db:
        retirement = wealth_service.get_retirement_overview(db, 1, position_quality=lambda _: None)
        item = retirement["pillars"][2]["items"][0]
        assert item["registered_amount_cny_minor"] == 205000
        assert item["amount_semantics"] == "cumulative_paid_premium"
        assert "INSURANCE_CASH_VALUE_UNKNOWN" in item["issues"]
        from pocs.chatgpt_skills.contracts import RegisteredRetirementItem
        RegisteredRetirementItem.model_validate(item)
        from backend.services.portfolio_history.daily_state import _confirmed_manual_basis
        source = wealth_service._item_to_dict(db.get(WealthItem, 11), db)
        assert _confirmed_manual_basis(source)["current_value"] == 2000
    unrelated, unrelated_proof = pair("unrelated", "5", refund_of="missing")
    with pytest.raises(ValueError, match="REFUND_UNMATCHED"):
        write(pension, unrelated, **unrelated_proof)
    refund, refund_proof = pair("refund", "20", refund_of="pay")
    assert not write(pension, refund, **refund_proof)["replayed"]
    assert write(pension, refund, **refund_proof)["replayed"] and amount() == 2030
    too_much, too_much_proof = pair("over", "31", refund_of="pay")
    with pytest.raises(ValueError, match="EXCEEDS_PAYMENT"):
        write(pension, too_much, **too_much_proof)
    rest, rest_proof = pair("rest", "30", refund_of="pay")
    assert not write(pension, rest, **rest_proof)["replayed"] and amount() == 2000
    assert write(pension, rest, **rest_proof)["replayed"]
    early, early_proof = pair("early", "5", at=boundary.replace(hour=14))
    with pytest.raises(ValueError, match="EVIDENCE_REQUIRED"):
        write(pension, early, **early_proof)
