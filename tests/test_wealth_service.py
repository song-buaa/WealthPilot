from datetime import date, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import Portfolio, WealthItemSnapshot, WealthSnapshot
from backend.api import wealth as wealth_api
from backend.services import wealth_service
from backend.services.portfolio_service import get_summary as live_portfolio_summary


@pytest.fixture()
def wealth_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    session = factory()
    session.add(Portfolio(id=1, name="测试组合"))
    session.commit()
    session.close()
    monkeypatch.setattr(wealth_service, "get_session", factory)
    monkeypatch.setattr(
        wealth_service.portfolio_service,
        "get_summary",
        lambda _: {
            "total_assets": 1000.0,
            "total_profit_loss": 10.0,
            "allocation": {"equity": {"value": 700.0, "pct": 70.0}, "monetary": {"value": 300.0, "pct": 30.0}},
        },
    )
    return factory


def _create(kind, item_type, value, **extra):
    return wealth_service.create_item(1, {
        "kind": kind, "name": item_type, "item_type": item_type,
        "current_value": value, "value_as_of": date.today().isoformat(), **extra,
    })


def test_wealth_totals_reuse_investment_once_and_exclude_duplicate(wealth_db):
    _create("asset", "housing_fund", 200)
    _create("asset", "personal_pension", 300, already_investment_accounted=True)
    _create("liability", "credit_card", 40)

    summary = wealth_service.get_summary(1)

    assert summary["investment"]["total_assets"] == 700
    assert summary["total_assets"] == 900
    assert summary["total_liabilities"] == 40
    assert summary["net_worth"] == 860
    assert summary["pension_benefit"] == 300
    assert {item["label"]: item["value"] for item in summary["asset_breakdown"]} == {
        "投资资产": 700.0, "养老与长期权益": 200.0,
    }


def test_personal_pension_linked_to_investment_is_display_only_and_not_double_counted(wealth_db):
    pension = _create("asset", "personal_pension", 300, already_investment_accounted=True)

    summary = wealth_service.get_summary(1)

    assert summary["investment"]["total_assets"] == 700
    assert summary["total_assets"] == 700
    assert summary["net_worth"] == 700
    assert summary["pension_benefit"] == 300
    assert pension["included_in_net_worth"] is False
    assert pension["effective_included_in_net_worth"] is False
    assert {item["label"]: item["value"] for item in summary["asset_breakdown"]} == {
        "投资资产": 700.0,
    }


def test_enterprise_annuity_is_supplementary_pension_benefit(wealth_db):
    annuity = _create("asset", "enterprise_annuity", 200)
    _create("asset", "housing_fund", 300)

    summary = wealth_service.get_summary(1)

    assert annuity["effective_included_in_net_worth"] is False
    assert summary["total_assets"] == 1300
    assert summary["net_worth"] == 1300
    assert summary["pension_benefit"] == 200
    assert summary["total_wealth_including_pension_benefit"] == 1500
    assert {item["label"]: item["value"] for item in summary["asset_breakdown"]} == {
        "投资资产": 1000.0, "养老与长期权益": 300.0,
    }


def test_all_retirement_security_assets_are_display_only(wealth_db):
    _create("asset", "enterprise_annuity", 100)
    _create("asset", "personal_pension", 200)
    _create("asset", "pension_insurance", 300)
    _create("asset", "basic_pension", 400)
    _create("asset", "housing_fund", 500)

    summary = wealth_service.get_summary(1)

    assert summary["pension_benefit"] == 1000
    assert summary["total_assets"] == 1500
    assert summary["net_worth"] == 1500
    assert {item["label"]: item["value"] for item in summary["asset_breakdown"]} == {
        "投资资产": 1000.0, "养老与长期权益": 500.0,
    }


def test_today_trend_point_uses_current_scope_without_rewriting_snapshot(wealth_db):
    _create("asset", "personal_pension", 300, already_investment_accounted=True)
    session = wealth_db()
    try:
        old_snapshot = WealthSnapshot(
            portfolio_id=1, total_assets=1000, total_liabilities=0, net_worth=1000,
            investment_assets=1000, investment_profit_loss=10, non_investment_assets=0,
            pension_benefit_value=0,
        )
        session.add(old_snapshot)
        session.commit()
        old_snapshot_id = old_snapshot.id
    finally:
        session.close()

    summary = wealth_service.get_summary(1)

    assert summary["trend"][-1] == {"date": date.today().isoformat(), "net_worth": 700.0}
    session = wealth_db()
    try:
        assert session.query(WealthSnapshot).filter_by(id=old_snapshot_id).one().net_worth == 1000
    finally:
        session.close()


def test_foreign_currency_asset_keeps_source_amount_and_uses_shared_fx(wealth_db, monkeypatch):
    monkeypatch.setattr(wealth_service.fx_service, "convert", lambda amount, *_: (amount * 2, 2.0, "2026-09-01"))
    item = _create("asset", "bank_cash", 0, currency="HKD", original_value=10)

    assert item["currency"] == "HKD"
    assert item["original_value"] == 10
    assert item["current_value"] == 20
    assert item["fx_rate_to_cny"] == 2


def test_manual_update_keeps_item_history_and_old_value_remains_effective(wealth_db):
    item = _create("asset", "bank_cash", 100)
    wealth_service.update_item(1, item["id"], {"current_value": 180, "value_as_of": date.today().isoformat()})
    session = wealth_db()
    try:
        assert session.query(WealthItemSnapshot).filter_by(item_id=item["id"]).count() == 2
        row = session.query(wealth_service.WealthItem).filter_by(id=item["id"]).one()
        row.updated_at = datetime(2025, 1, 1)
        session.commit()
    finally:
        session.close()

    listed = wealth_service.list_items(1, "asset")
    assert listed[0]["current_value"] == 180
    assert listed[0]["freshness"] == "long_unupdated"
    assert wealth_service.get_summary(1)["total_assets"] == 1180


def test_monthly_attribution_does_not_use_a_change_in_holding_profit(wealth_db):
    _create("asset", "bank_cash", 100)
    session = wealth_db()
    try:
        previous_month = date.today().replace(day=1).fromordinal(date.today().replace(day=1).toordinal() - 1)
        session.add(WealthSnapshot(
            portfolio_id=1, recorded_at=datetime.combine(previous_month, datetime.min.time()),
            total_assets=1100, total_liabilities=0, net_worth=1100,
            investment_assets=1000, investment_profit_loss=5,
            non_investment_assets=100, pension_benefit_value=0,
        ))
        session.commit()
    finally:
        session.close()

    summary = wealth_service.get_summary(1)
    attribution = summary["attribution"]
    assert summary["monthly_net_worth_change"] == 0
    assert summary["investment"]["total_profit_loss"] == 10
    assert attribution["baseline_available"] is True
    assert attribution["investment_return"] is None
    assert attribution["investment_return_available"] is False
    assert attribution["other_adjustment"] is None
    assert attribution["cash_surplus"] is None


def test_preview_never_creates_an_asset_fact(wealth_db):
    preview = wealth_service.preview_import("公积金截图.png", b"not-an-image", "image/png")
    assert preview["requires_confirmation"] is True
    assert preview["source_type"] == "SCREENSHOT"
    assert wealth_service.list_items(1) == []


def test_wealth_api_create_and_update(wealth_db, monkeypatch):
    monkeypatch.setattr(wealth_api, "_pid", lambda: 1)
    app = FastAPI()
    app.include_router(wealth_api.router, prefix="/api/wealth")
    client = TestClient(app)

    created = client.post("/api/wealth/items", json={
        "kind": "liability", "name": "信用卡", "item_type": "credit_card", "current_value": 88,
    })
    assert created.status_code == 201
    item_id = created.json()["id"]
    updated = client.patch(f"/api/wealth/items/{item_id}", json={"current_value": 60})
    assert updated.status_code == 200
    assert updated.json()["current_value"] == 60
    summary = client.get("/api/wealth/summary")
    assert summary.status_code == 200
    assert summary.json()["total_liabilities"] == 60


def test_latest_portfolio_positions_drive_wealth_not_snapshots(wealth_db, monkeypatch):
    from app import analyzer
    from app.models import Position

    monkeypatch.setattr(analyzer, "get_session", wealth_db)
    monkeypatch.setattr(wealth_service.portfolio_service, "get_summary", live_portfolio_summary)
    monkeypatch.setattr(wealth_service.portfolio_service, "_get_tiger_account_cash", lambda: (0, []))
    with wealth_db() as session:
        session.add(Position(portfolio_id=1, name="fixture", platform="fixture", segment="投资",
                             asset_class="权益", market_value_cny=1000))
        session.commit()
    _create("asset", "personal_pension", 100, already_investment_accounted=True)
    _create("asset", "enterprise_annuity", 50, already_investment_accounted=True)
    _create("asset", "housing_fund", 200)
    _create("liability", "credit_card", 1500)
    before = wealth_service.get_summary(1)
    assert before["total_assets"] == 1050
    assert before["net_worth"] == -450
    with wealth_db() as session:
        count = session.query(WealthSnapshot).count()
    wealth_service.get_summary(1)
    with wealth_db() as session:
        assert session.query(WealthSnapshot).count() == count
        # Same committed business-table update produced by broker synchronization.
        session.query(Position).one().market_value_cny = 1400
        session.commit()
    after = wealth_service.get_summary(1)
    assert live_portfolio_summary(1)["total_assets"] == 1400
    assert after["investment"]["total_assets"] == 1250
    assert after["investment"]["portfolio_total_assets"] == 1400
    assert sum(row["value"] for row in after["investment"]["adjustments"]) == 150
    assert after["investment"]["holding_links_verified"] is False
    assert after["total_assets"] == 1450
    assert after["net_worth"] == -50
    assert after["pension_benefit"] == 150
    assert sum(row["value"] for row in after["asset_breakdown"]) == after["total_assets"]
    with wealth_db() as session:
        assert session.query(WealthSnapshot).count() == count + 1
        assert session.query(WealthSnapshot).order_by(WealthSnapshot.id.desc()).first().net_worth == -50


def test_portfolio_allocation_and_platform_include_unknown_and_live_cash(wealth_db, monkeypatch):
    from app import analyzer
    from app.models import Position
    monkeypatch.setattr(analyzer, "get_session", wealth_db)
    monkeypatch.setattr(wealth_service.portfolio_service, "_get_tiger_account_cash", lambda: (52.21, []))
    with wealth_db() as session:
        session.add(Position(portfolio_id=1, name="unknown fixture", platform="fixture",
                             segment="投资", asset_class="未分类", market_value_cny=100))
        session.commit()
    summary = live_portfolio_summary(1)
    assert summary["allocation"]["unknown"]["value"] == 100
    assert sum(row["value"] for row in summary["allocation"].values()) == summary["total_assets"]
    assert sum(summary["platform_distribution"].values()) == summary["total_assets"]


def test_retirement_overview_projects_registered_amounts_without_touching_wealth(wealth_db):
    from app.models import Position

    old = date(2023, 1, 1)
    basic = _create("asset", "basic_pension", 120.53, value_as_of=old.isoformat(),
                    name="地区甲养老账户 1234-5678-9012", notes="PRIVATE_NOTE")
    _create("asset", "basic_pension", 40)
    _create("asset", "enterprise_annuity", 250.01)
    pension = _create("asset", "personal_pension", 100, already_investment_accounted=True)
    _create("asset", "pension_insurance", 50)
    _create("asset", "housing_fund", 1000)
    _create("asset", "bank_cash", 2000)
    _create("asset", "other_asset", 3000)
    _create("liability", "mortgage", 1200)
    with wealth_db.begin() as session:
        session.add_all([
            Position(portfolio_id=1, name="Ordinary", ticker="AAA", platform="fixture",
                     asset_class="股票", segment="投资", market_value_cny=100),
            Position(portfolio_id=1, name="Retirement holding", ticker="BBB", platform="fixture",
                     asset_class="基金", segment="养老", market_value_cny=100),
            Position(portfolio_id=1, name="Housing", ticker="CCC", platform="fixture",
                     asset_class="基金", segment="公积金", market_value_cny=100),
        ])
    before = wealth_service.get_summary(1, record_snapshot=False, include_cashflow=False)
    with wealth_db() as session:
        snapshot_count = session.query(WealthSnapshot).count()
        item_snapshot_count = session.query(WealthItemSnapshot).count()
        view = wealth_service.get_retirement_overview(
            session, 1, position_quality=lambda _: ("2024-01-01", ["LATEST_POSITION_SYNC_FAILED"]),
        )
        assert session.query(WealthSnapshot).count() == snapshot_count
        assert session.query(WealthItemSnapshot).count() == item_snapshot_count
    after = wealth_service.get_summary(1, record_snapshot=False, include_cashflow=False)
    assert (before["net_worth"], before["pension_benefit"]) == (after["net_worth"], after["pension_benefit"])
    assert view["coverage"] == "unknown" and view["status"] == "partial"
    assert view["registered_amount_cny_minor"] == 56054 and view["record_count"] == 5
    first, second, third = view["pillars"]
    assert [p["registered_amount_cny_minor"] for p in view["pillars"]] == [16053, 25001, 15000]
    assert [p["record_count"] for p in view["pillars"]] == [2, 1, 2]
    assert [p["registered_amount_share_pct"] for p in view["pillars"]] == [28.64, 44.6, 26.76]
    assert [p["registered_amount_cny_minor"] for p in view["third_pillar_breakdown"]] == [10000, 5000]
    item = first["items"][0]
    assert item["asset_ref"] == f'wealth:{basic["id"]}'
    assert item["value_as_of"] == old.isoformat()
    assert item["source"] == basic["source_type"] and item["last_verified_at"] == basic["last_verified_at"]
    assert item["freshness"] == "long_unupdated" and "MIXED_BALANCE_DATES" in view["issues"]
    assert item["name"] == "地区甲养老账户 [已遮盖]" and "PRIVATE_NOTE" not in str(view)
    assert "VESTED_AMOUNT_UNKNOWN" in second["items"][0]["issues"]
    assert third["items"][0]["asset_ref"] == f'wealth:{pension["id"]}'
    assert third["items"][0]["deduplication"] == "amount_link_only"
    assert "PENSION_HOLDING_LINK_UNVERIFIED" in third["items"][0]["issues"]
    assert third["items"][1]["amount_semantics"] == "unknown"
    position, = view["unassigned_retirement_positions"]
    assert position["observed_amount_cny_minor"] == 10000
    assert position["value_as_of"] is None and position["source_observed_date"] == "2024-01-01"
    assert "LATEST_POSITION_SYNC_FAILED" in position["issues"]
    assert position["deduplication"] == "excluded_pending_identity"


def test_retirement_overview_preserves_stored_fx_and_distinguishes_zero_from_absence(wealth_db):
    from app.models import WealthItem

    fx = _create("asset", "personal_pension", 10)
    _create("asset", "basic_pension", 0)
    with wealth_db.begin() as session:
        row = session.get(WealthItem, fx["id"])
        row.currency = "USD"
        row.original_value = None
        row.fx_rate_date = None
    with wealth_db() as session:
        view = wealth_service.get_retirement_overview(session, 1, position_quality=lambda _: None)
    first, second, third = view["pillars"]
    assert first["registered_amount_cny_minor"] == 0 and first["registered_amount_share_pct"] == 0
    assert second["registered_amount_cny_minor"] is None and second["registered_amount_share_pct"] is None
    item = third["items"][0]
    assert item["original_amount"] is None and item["registered_amount_cny_minor"] == 1000
    assert {"MANUAL_FX_UNVERIFIED", "ORIGINAL_AMOUNT_UNKNOWN"} <= set(item["issues"])


def test_binance_unpriced_balance_preserves_wealth_subtotal_status(wealth_db, monkeypatch):
    source = wealth_service.portfolio_service.get_summary(1)
    gap = dict(broker="binance", asset="LDUSDC", valuation="UNKNOWN", market_value_cny=None)
    source.update(valuation_complete=False, valuation_scope="STORED_KNOWN_AND_LAST_GOOD_SUBTOTAL",
                  unvalued_assets=[gap])
    monkeypatch.setattr(wealth_service.portfolio_service, "get_summary", lambda _: source)
    result = wealth_service.get_summary(1, record_snapshot=False, include_cashflow=False)
    assert result["valuation_complete"] is False
    assert result["valuation_scope"] == source["valuation_scope"]
    assert result["unvalued_assets"] == [gap]
    assert result["total_assets"] == result["net_worth"] == 1000
