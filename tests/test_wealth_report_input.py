from contextlib import closing
from datetime import date
from types import SimpleNamespace

import pytest

from backend.services.daily_wealth import report_input, service
from tests.test_daily_asset_state import database
from tests.test_daily_wealth_archive import archive, source


def capture(folder, day, *, publish=True, scope_changed=False):
    facts = source(day)
    if scope_changed:
        facts["views"]["get_manual_wealth_items"]["items"][0]["id"] = 99
    with closing(service.open_archive(folder, 7)) as store:
        store.capture(day, facts)
        if publish:
            store.publish(day)


def test_daily_captured_only_is_readable_without_publication(archive):
    folder, root = archive
    capture(folder, "2026-12-20")
    capture(folder, "2026-12-21", publish=False)
    before = {p: p.read_bytes() for p in root.rglob("*.json")}
    result = report_input.read_report_input(folder, 7, date(2026, 12, 21))
    assert result["status"] == "READY"
    assert result["period"]["frequency"] == "daily"
    document = result["document"]
    assert document["metrics"]["changes"]["core_net_worth_cny_minor"] == 0
    assert document["metrics"]["investment_return_cny_minor"] is None
    assert document["evidence"][-1]["source_status"] == "CAPTURED"
    assert document["charts"][0]["points"][0]["value"] == -9999
    assert "-¥99.99" in document["markdown"]
    assert "not-for-public-read" not in str(document)
    assert before == {p: p.read_bytes() for p in root.rglob("*.json")}
    assert service.query(folder, 7, date="2026-12-21")["status"] == "CAPTURED"


def test_sunday_seven_closing_points_and_missing_opening(archive):
    folder, _ = archive
    for day in ("2026-12-22", "2026-12-27"):
        capture(folder, day)
    result = report_input.read_report_input(folder, 7, date(2026, 12, 27))
    assert result["period"]["start"] == "2026-12-20"
    assert result["period"]["frequency"] == "weekly"
    doc = result["document"]
    assert doc["metrics"]["quality"] == "PARTIAL"
    assert doc["metrics"]["changes"]["core_net_worth_cny_minor"] is None
    points = doc["charts"][0]["points"]
    assert len(points) == 7 and points[0]["date"] == "2026-12-21"
    assert points[0]["value"] is None and points[-1]["value"] == -9999
    assert doc["charts"][0]["connect_gaps"] is False
    assert "2026-12-21" in doc["metrics"]["missing_dates"]


def test_missing_cutoff_and_scope_change_do_not_reuse_prior(archive):
    folder, _ = archive
    capture(folder, "2026-12-20")
    assert report_input.read_report_input(folder, 7, date(2026, 12, 21))["document"] is None
    capture(folder, "2026-12-21", scope_changed=True)
    doc = report_input.read_report_input(folder, 7, date(2026, 12, 21))["document"]
    assert doc["metrics"]["endpoint_comparable"] is False
    assert doc["metrics"]["changes"]["core_net_worth_cny_minor"] is None


def test_corrupt_source_fails_closed(archive):
    folder, root = archive
    capture(folder, "2026-12-21")
    (root / "2026-12-21/v000001/report.md").write_text("tampered")
    with pytest.raises(service.ReportError, match="CORRUPT"):
        report_input.read_report_input(folder, 7, date(2026, 12, 21))



def test_actual_frozen_input_gate_partial_and_missing(archive, tmp_path):
    from backend.services.weekly_investment.report_workflow import ReportWorkflow, ReportWorkflowError

    folder, _ = archive
    capture(folder, "2026-12-20", publish=False)
    root = tmp_path / "report-workflow"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root, 7)) as workflow:
        workflow.source_reader = lambda kind, cutoff: report_input.read_report_input(folder, 7, cutoff)
        end = date(2026, 12, 20)
        qualified = workflow.qualify_source("wealth", end)
        assert qualified["binding"]["quality"] == "PARTIAL"
        doc = report_input.read_report_input(folder, 7, end)["document"]
        doc["evidence"] = qualified["required_evidence"]
        doc["metrics"] = qualified["required_metrics"]
        draft = workflow.preview("wealth", end, doc)
        args = "wealth", end, draft["revision"], draft["fingerprint"]
        assert workflow.confirm(*args, confirmed=True, confirmation="Isolated fixture")["status"] == "CONFIRMED"
        assert workflow.publish_confirmed(*args)["status"] == "ARCHIVED"
        with pytest.raises(ReportWorkflowError, match="REPORT_SOURCE_MISSING"):
            workflow.preview("wealth", date(2026, 12, 21), doc)
        assert workflow.latest("wealth", date(2026, 12, 21)) is None
        assert service.query(folder, 7, date="2026-12-20")["status"] == "CAPTURED"


@pytest.mark.parametrize("qualified", [True, False])
def test_bound_annual_debt_currency_and_scope(archive, qualified):
    from backend.services.weekly_investment.daily_html import CURRENT_TEMPLATES, render
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS

    folder, _ = archive
    day = date(2027, 1, 1)
    facts = source(day.isoformat())
    items = facts["views"]["get_manual_wealth_items"]["items"]
    for index, amount in enumerate([100] * 6 + [50, 200, 250]):
        items.append(dict(id=index + 2, name=f"合成负债{index}", kind="liability", currency="CNY",
                          item_type="consumer_loan" if index < 7 else "credit_card",
                          current_value=amount, original_value=amount, value_as_of="2026-12-31",
                          bank_balance={"scope": "LOAN_ESTIMATE"} if index == 6 else {}))
    items[0]["bank_balance"] = {"components": [
        dict(currency="HKD", amount=10, cny_amount=8, fx=dict(rate=0.8, rate_date="2026-12-30",
                                                            fetched_at="2026-12-31T00:00:00+00:00"))]}
    items[0]["item_type"] = "bank_cash"
    facts["annual_report_scope"] = dict(
        qualified=qualified, revision=1, denominator=REGISTERED_LIQUID_ASSETS, amount_cny_minor=12345,
        boundary_items=[dict(source_ref="wealth:1", boundary_cny_amount="190.01", boundary_quality="ESTIMATE")])
    with closing(service.open_archive(folder, 7)) as store:
        store.capture(day.isoformat(), facts)
        store.publish(day.isoformat())
    doc = report_input.read_report_input(folder, 7, day, html=True)["document"]
    doc["template_version"] = CURRENT_TEMPLATES["wealth"]
    raw = render("wealth", day, doc).decode()
    metrics = doc["metrics"]
    assert metrics["html_presentation"]["liability_groups"] == [
        ["信用贷", 6, 60000], ["信用贷（估算本金）", 1, 5000], ["信用卡", 2, 45000], ["登记合计", 9, 110000]]
    assert metrics["closing"]["ordinary_investable_cny_minor"] == (12345 if qualified else None)
    assert metrics["closing"]["extended_net_worth_cny_minor"] == -8764
    assert metrics["closing"]["core_net_worth_cny_minor"] == -9999
    for label in ("登记合计", "估算本金", "信用卡", "普通可投资资产", "日界", "190.01", "UNKNOWN", "HKD"):
        assert label in raw and label in doc["markdown"]
    assert "2026-12-30" in raw and "2026/12/30" in doc["markdown"]
    assert ("123.45" in raw) == qualified
    assert "信用卡欠款尚未登记" not in raw


def test_annual_u1_must_match_original_observation(database, monkeypatch):
    from backend.services import investable_assets
    from backend.services.investment_policy import runtime
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS
    from tests.test_daily_asset_state import _view, daily

    monkeypatch.setattr(runtime, "resolve", lambda *args, **kwargs: {"status": "UNAVAILABLE"})
    db, contract, _ = database
    day = daily.ANNUAL_BOUNDARY_DAY
    view = _view(day)
    view["totals"] = dict.fromkeys(daily.WEALTH_TOTALS, 0)
    daily._retain_annual_observation(db, contract, 7, day, view)
    annual = daily.read_annual_transition(db, contract)["annual_opening"]
    ref = annual["payload"]["reference"]
    view["daily_wealth_annual_u1"] = {k: ref[k] for k in ("u1_ref", "u1_payload_sha256")}
    scope = service._annual_report_scope(db, contract, 7, day, view)
    assert scope["evidence_sha256"] == annual["evidence_sha256"]
    assert scope["boundary_items"][0]["boundary_cny_amount"] == "100"
    assert not scope["qualified"] and scope["amount_cny_minor"] is None
    assert "政策" in scope["gap"]

    def active(pid, *, as_of):
        assert pid == 7 and as_of == daily.boundary(day).isoformat()
        return dict(status="ACTIVE", snapshot={"allocation": {"denominator": REGISTERED_LIQUID_ASSETS}},
                    policy_reference={"bundle_sha256": "a" * 64})

    monkeypatch.setattr(runtime, "resolve", active)
    scope = service._annual_report_scope(db, contract, 7, day, view)
    assert scope["policy_sha256"] == "a" * 64
    assert "issues" in scope and not scope["qualified"]

    receipt = SimpleNamespace(denominator_basis=REGISTERED_LIQUID_ASSETS, denominator_cny="200.55",
                              denominator_qualified=True, pension_exclusion_verified=True,
                              deduplication_verified=True, fx_qualified=True, complete_inventory=True, issues=[])

    def project(frozen, **params):
        assert frozen["snapshot_id"] == params["snapshot_id"] == ref["u1_ref"]
        assert params["at"].isoformat() == frozen["captured_at"]
        return SimpleNamespace(status="QUALIFIED", policy_assets=receipt)

    monkeypatch.setattr(investable_assets, "project_investable_assets", project)
    assert service._annual_report_scope(db, contract, 7, day, view)["amount_cny_minor"] == 20055
    receipt.pension_exclusion_verified = False
    assert service._annual_report_scope(db, contract, 7, day, view)["amount_cny_minor"] is None
    view["daily_wealth_annual_u1"]["u1_payload_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="ANCHOR_INVALID"):
        service._annual_report_scope(db, contract, 7, day, view)
    view["daily_wealth_annual_u1"]["u1_payload_sha256"] = ref["u1_payload_sha256"]
    view["views"]["get_manual_wealth_items"]["items"][0]["current_value"] = 101
    with pytest.raises(ValueError, match="OBSERVATION_MISMATCH"):
        service._annual_report_scope(db, contract, 7, day, view)


def test_year_end_without_shared_u1_still_captures_without_qualification(archive, monkeypatch):
    folder, _ = archive
    monkeypatch.setattr(service, "load_contract", lambda contract: {"portfolio_id": 7})
    day = date(2027, 1, 1)
    facts = source(day.isoformat())
    result = service.retain_observation(None, folder / "synthetic.json", day, facts)
    assert result["status"] == "ARCHIVED"
    with closing(service.open_archive(folder, 7)) as store:
        evidence = store.read_capture(day.isoformat())["view"]["annual_report_scope"]
        assert "绑定" in evidence["gap"] and not evidence["qualified"]
    assert "annual_report_scope" not in facts
    assert service.query(folder, 7, date=day.isoformat())["summary"]["ordinary_investable_cny_minor"] is None


def test_debt_groups_never_turn_an_unmatched_balance_into_a_total():
    from backend.services.daily_wealth.render import liability_groups
    debts = [dict(item_type="credit_card", current_value=30), dict(item_type="consumer_loan", current_value=None)]
    assert liability_groups(debts, 3000)[-1] == ["合计待核", 2, None]
    debts[1]["current_value"] = 1
    assert liability_groups(debts, 3000)[-1] == ["合计待核", 2, None]
