"""Annual eligibility is conditional on earlier, owner-bound observations."""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import sqlite3

import pytest
from app import asset_views
from backend.services.portfolio_history import daily_state as daily
from backend.services.portfolio_history import annual_registration as reg
from tests.test_daily_asset_state import _view

DAY = daily.ANNUAL_BOUNDARY_DAY
CUT = daily.boundary(DAY)


def pair():
    view = _view(DAY)
    at = CUT - timedelta(hours=1)
    view.update(captured_at=at.isoformat(), snapshot_id="asset-view:v1:4", state="ready")
    view["internal"]["database_sha256"] = "f"*64
    record = dict(id=40, kind="liability", item_type="credit_card", currency="CNY",
                  current_value="12.35", original_value="12.35", included_in_net_worth=True,
                  value_as_of=at.astimezone(daily.BJT).date().isoformat(),
                  updated_at="2026-12-31T18:01:01.123456", last_verified_at="2026-12-31T18:01:01.123455")
    view["views"]["get_manual_wealth_items"]["items"] = [record]
    new = deepcopy(view)
    new.update(snapshot_id=None, captured_at=(CUT+timedelta(minutes=10)).isoformat())
    return view, new


def bind(old, new, pid=7):
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE wealth_snapshots(id,portfolio_id,payload_json,recorded_at,analysis_request_id)")
        db.execute("INSERT INTO wealth_snapshots VALUES(4,?,?,?,?)",
                   (pid, asset_views.dumps(old), daily._sql_time(CUT-timedelta(hours=1)), "usual-view"))
        return reg.bind_registration_observation(db, new, DAY)


def item(view):
    return view["views"]["get_manual_wealth_items"]["items"][0]


def test_registered_proof_reused_by_both_views_with_no_clock_rewrite():
    old, new = pair()
    frozen = bind(old, new)
    debt, = daily.project(DAY, frozen)["liabilities"]
    record, = daily._annual_registered_wealth(frozen, DAY)["items"]
    assert record["boundary_cny_amount"] == debt["cny_value"] == "12.35"
    assert debt["observed_at"] == old["captured_at"]
    assert record["boundary_quality"] == "ESTIMATE" and record["recorded_at_utc"] is None
    assert record["recorded_at_raw"] == item(old)["updated_at"]
    assert "REGISTERED_UPDATE_TIMEZONE_UNVERIFIED" in record["issues"]
    assert daily.project(DAY + timedelta(days=1), frozen)["liabilities"][0]["observed_at"] == item(old)["updated_at"]


@pytest.mark.parametrize("issue", ["owner", "late", "amount", "identity", "late_update", "clock",
                                    "late_date", "future_stamp", "other_version", "absent", "duplicate", "linked"])
def test_post_cut_or_modified_receipts_are_ineligible(issue):
    prev, fresh = pair()
    r = item(fresh)
    if issue == "owner":
        prev["portfolio_id"] = 6
    if issue == "late":
        prev["captured_at"] = CUT.isoformat()
    if issue == "amount":
        r["current_value"] = "17"
    if issue == "identity":
        r["name"] = "different"
    if issue == "late_update":
        r["updated_at"] = CUT.isoformat()
    if issue == "clock":
        item(prev)["last_verified_at"] = r["last_verified_at"] = "bad"
    if issue == "late_date":
        item(prev)["value_as_of"] = r["value_as_of"] = DAY.isoformat()
    if issue == "future_stamp":
        item(prev)["last_verified_at"] = r["last_verified_at"] = DAY.isoformat()+"T00:02:00"
    if issue == "other_version":
        prev["snapshot_id"] = "asset-view:v1:5"
    if issue == "absent":
        del prev["internal"]["database_sha256"]
    if issue == "duplicate":
        prev["views"]["get_manual_wealth_items"]["items"].append(dict(item(prev)))
    if issue == "linked":
        item(prev)["already_investment_accounted"] = r["already_investment_accounted"] = True
    frozen = bind(prev, fresh)
    assert daily._annual_registered_wealth(frozen, DAY)["items"][0]["boundary_cny_amount"] is None
    assert daily.project(DAY, frozen)["liabilities"][0]["cny_value"] is None


def calibrated():
    at = (CUT - timedelta(hours=4)).isoformat()
    day = (DAY-timedelta(days=1)).isoformat()
    bank = dict(balance_source="USER_CONFIRMED_CALIBRATION", confirmed_at=at, balance_date=day,
                cny_total="10.50", components=[
                    dict(ref="one", amount="5", currency="HKD", kind="SAVINGS", cny_amount="3.50",
                         fx=dict(rate="0.7", rate_date=day, quality="current", fetched_at=at, source="sample")),
                    dict(ref="two", amount="1", currency="USD", kind="TIME_DEPOSIT", cny_amount="7.00",
                         maturity_date=(DAY+timedelta(days=3)).isoformat(),
                         fx=dict(rate="7", rate_date=day, quality="current", fetched_at=at, source="sample"))])
    return dict(id=7, kind="asset", item_type="bank_cash", currency="MULTI", value_as_of=day, updated_at=at,
                last_verified_at=at, original_value=None, current_value="10.50", bank_balance=bank,
                included_in_net_worth=True)


def test_components_reconcile_to_one_account_no_virtual_fx():
    view = _view(DAY)
    view["views"]["get_manual_wealth_items"]["items"] = [calibrated()]
    view["snapshot_id"] = view["internal"]["registered_bank_scope"]["snapshot_id"] = "asset-view:v1:21"
    state = daily.project(DAY, view)
    group = next(s for s in state["sources"] if s["source"]=="HSBC_ONE")
    account, = group["accounts"]
    a,b = account["components"]
    assert {a["currency"],b["currency"]} == {"HKD","USD"}
    assert account["quality"] == "ESTIMATE" and {a["source_ref"],b["source_ref"]} == {"wealth:7"}
    row, = daily._annual_registered_wealth(view, DAY)["items"]
    assert row["fx_quote_to_cny"]["rate"] is None
    assert Decimal(row["boundary_cny_amount"]) == Decimal(a["cny_value"])+Decimal(b["cny_value"])
    del view["internal"]["registered_bank_scope"]["dispositions"]["wealth:7"]
    assert not next(s for s in daily.project(DAY, view)["sources"] if s["source"]=="HSBC_ONE")["accounts"]


@pytest.mark.parametrize("fault", ["duplicate","matured","quote","rate","balance","calibration","notice","total"])
def test_fx_components_fail_together(fault):
    row = calibrated()
    b = row["bank_balance"]
    leg = b["components"][1]
    if fault == "duplicate":
        leg["ref"] = "one"
    if fault == "matured":
        leg["maturity_date"] = DAY.isoformat()
    if fault == "quote":
        leg["fx"]["fetched_at"] = CUT.isoformat()
    if fault == "rate":
        leg["fx"]["rate_date"] = DAY.isoformat()
    if fault == "balance":
        leg["amount"] = "2"
    if fault == "calibration":
        b["confirmed_at"] = CUT.isoformat()
    if fault == "notice":
        b["last_observed_at"] = CUT.isoformat()
    if fault == "total":
        row["current_value"] = "1"
    assert reg.deposit_components(row,CUT) is None


def test_premium_is_never_a_surrender_value():
    old, new = pair()
    for v in (old,new):
        item(v).update(kind="asset",item_type="pension_insurance",stored_current_value="2",
                       included_in_net_worth=False, bank_balance=dict(scope="PENSION_PREMIUM",
                       amount_semantics="cumulative_paid_premium"))
    row, = daily._annual_registered_wealth(bind(old,new),DAY)["items"]
    assert row["amount_semantics"] == "cumulative_paid_premium"
    assert row["boundary_cny_amount"] == "2" and not row["included_in_core_wealth"]
    assert "INSURANCE_CASH_VALUE_UNKNOWN" in row["issues"]


def test_delayed_receipt_count_is_not_a_change_of_confirmed_cash_basis():
    old, new = pair()
    for view, observations in [(old, 1), (new, 2)]:
        item(view).update(kind="asset", item_type="bank_cash", id=6, stored_current_value="12.35",
                          bank_balance=dict(scope="CMB_COMBINED", observation_count=observations,
                                            audit_ref="same", reference_amount="12.35"))
    field, = daily._annual_registered_wealth(bind(old, new), DAY)["items"]
    assert field["boundary_cny_amount"] == "12.35"
    for key, changed in (("audit_ref", "other"), ("reference_amount", "12.36")):
        edited = deepcopy(new)
        item(edited)["bank_balance"][key] = changed
        assert reg.registration_clock(bind(old, edited), item(edited), CUT) is None
