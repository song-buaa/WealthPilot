from copy import deepcopy

from backend.services.daily_wealth.render import build, minor


def view():
    return dict(captured_at="2026-12-20T00:10:03+08:00", data_quality={"issues": []},
                totals={"total_assets": 1000.01, "total_liabilities": 1100, "net_worth": -99.99,
                        "pension_benefit_value": 12.35}, views={
                    "wealth_summary": {"total_assets": 1000.01, "total_liabilities": 1100, "net_worth": -99.99,
                                       "pension_benefit": 12.35},
                    "get_wealth_overview": {"status": "partial", "issues": [], "total_assets_minor": 100001,
                                           "total_liabilities_minor": 110000, "net_worth_minor": -9999},
                    "get_manual_wealth_items": {"items": [dict(id=1, kind="asset", name="housing|example\n12345678901", item_type="housing_fund",
                        current_value=200, original_value=200, currency="CNY", included_in_net_worth=True,
                        already_investment_accounted=False, value_as_of="2026-12-19", source_type="MANUAL")]},
                    "get_investment_details": {"items": [dict(name="Stock", original_value=100, currency="USD", market_value_cny=800.01)]},
                    "get_retirement_overview": {"coverage": "unknown", "registered_amount_cny_minor": 1235,
                        "pillars": [{"pillar": 1, "items": [dict(name="Pension", registered_amount_cny_minor=1235,
                                        amount_semantics="registered_value", value_as_of="2026-12-19")]}]}})


def test_eight_chapters_original_totals_and_independent_pension():
    source = view()
    original = deepcopy(source)
    result = build(source, "2026-12-20")
    assert result["markdown"].count("\n## ") == 8
    assert result["summary"]["core_net_worth_cny_minor"] == -9999
    assert result["summary"]["extended_net_worth_cny_minor"] == -8764
    assert result["summary"]["housing_assets_cny_minor"] == 20000
    assert result["summary"]["ordinary_investable_cny_minor"] is None
    assert "-¥99.99" in result["markdown"] and "USD 100.00" in result["markdown"]
    assert "12345678901" not in result["markdown"] and "[已遮盖]" in result["markdown"]
    assert "housing\\|example" in result["markdown"]
    assert result["quality"] == "PARTIAL"
    assert source == original


def test_unknown_stays_unknown_and_owner_inconsistency_is_not_recomputed():
    source = view()
    source["views"]["get_wealth_overview"]["net_worth_minor"] = None
    result = build(source, "2026-12-20")
    assert result["summary"]["core_net_worth_cny_minor"] is None
    assert result["summary"]["extended_net_worth_cny_minor"] is None
    source["views"]["get_wealth_overview"]["net_worth_minor"] = 0
    assert "CORE_OWNER_RESULTS_INCONSISTENT" in build(source, "2026-12-20")["issues"]


def test_same_scope_consecutive_history_only_and_no_residual():
    source = view()
    previous = build(source, "2026-12-19")["summary"]
    previous["core_net_worth_cny_minor"] = -11000
    result = build(source, "2026-12-20", [previous])
    assert result["summary"]["daily_net_worth_change_cny_minor"] == 1001
    assert "▁█" in result["markdown"]
    previous["scope_signature"] = "changed"
    changed = build(source, "2026-12-20", [previous])
    assert changed["summary"]["daily_net_worth_change_cny_minor"] is None
    assert "HISTORICAL_SCOPE_NOT_COMPARABLE" in changed["issues"]
    previous["business_date"] = "2026-12-18"
    assert build(source, "2026-12-20", [previous])["summary"]["daily_net_worth_change_cny_minor"] is None


def test_unavailable_summary_and_missing_retirement_do_not_become_zero():
    source = view()
    source["views"]["get_wealth_overview"]["status"] = "unavailable"
    del source["views"]["get_retirement_overview"]
    result = build(source, "2026-12-20")
    assert result["summary"]["core_assets_cny_minor"] is None
    assert "RETIREMENT_PROJECTION_UNAVAILABLE" in result["issues"]
    assert minor("NaN") is None and minor(True) is None
    assert minor("1.005") == 101


def test_bank_multi_components_are_shown_without_extra_asset_addition():
    source = view()
    row = source["views"]["get_manual_wealth_items"]["items"][0]
    row.update(item_type="bank_cash", currency="MULTI", original_value=None,
               bank_balance={"components": [{"ref": "usd-cash", "currency": "USD", "kind": "SAVINGS",
                                             "amount": "25", "cny_amount": "175"}]})
    result = build(source, "2026-12-20")
    assert result["summary"]["core_assets_cny_minor"] == 100001
    assert "usd-cash" in result["markdown"] and "不可重复加总" in result["markdown"]


def test_amount_linked_pension_discloses_exclusion_without_claiming_a_holding_match():
    source = view()
    source["views"]["get_manual_wealth_items"]["items"][0].update(
        item_type="personal_pension", already_investment_accounted=True, included_in_net_worth=False)
    source["views"]["wealth_summary"]["investment"] = {"adjustments": [
        {"wealth_item_id": 1, "treatment": "excluded"}]}
    body = build(source, "2026-12-20")["markdown"]
    assert "金额级已排除核心" in body and "未映射到具体证券" in body
    assert "未经财富调整的原值" in body
