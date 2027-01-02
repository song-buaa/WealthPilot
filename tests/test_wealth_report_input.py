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
    for label in ("登记合计", "估算本金", "信用卡", "日界", "190.01", "UNKNOWN", "HKD"):
        assert label in doc["markdown"]
    assert "2026/12/30" in doc["markdown"]
    assert "普通可投资资产" in raw and "估算本金" in raw and "信用卡" in raw
    assert all(token not in raw for token in ("190.01", "日界", "UNKNOWN", "HKD", "<details", "2026-12-30"))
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


def test_annual_reference_separate_from_policy_and_reconcile():
    from backend.services.weekly_investment.daily_html_v2 import _liquid_reference
    from backend.services.daily_wealth.daily_sources import REFERENCE_LABELS
    items = [dict(source=name, amount_cny_minor=1200) for name in REFERENCE_LABELS]
    p = dict(annual_revision=2, investment_anchor_revision=1, reference_amount_cny_minor=7200,
             reference_basis="same day <source>", reference_components=items, reference_limitations=["partial"],
             reference_wealth_gap_cny_minor=-910)
    body = _liquid_reference(p)
    assert "72.00" in body and "估算" in body
    assert "6/6" not in body and "9.10" not in body and "source" not in body
    assert _liquid_reference(dict(p, annual_revision=1))
    assert not _liquid_reference(dict(p, investment_anchor_revision=None))
    assert not _liquid_reference(dict(p, reference_amount_cny_minor=7201))
    assert not _liquid_reference(dict(p, reference_components=items[1:] + [items[-1]]))
    assert not _liquid_reference(dict(p, reference_components=items[:-1]))
    assert not _liquid_reference(dict(p, reference_amount_cny_minor=True))


def test_wealth_bridge_same_dates_and_scope_change_display(archive, monkeypatch):
    from backend.services.weekly_investment.daily_html import CURRENT_TEMPLATES, render
    from backend.services.daily_wealth import daily_sources
    folder, _ = archive
    capture(folder, "2026-12-20")
    facts = source("2026-12-21")
    original = facts["views"]["get_manual_wealth_items"]["items"]
    original.append(dict(id=9, kind="liability", item_type="credit_card", current_value=400))
    facts["totals"].update(total_liabilities=1500, net_worth=-499.99)
    facts["views"]["wealth_summary"].update(total_liabilities=1500, net_worth=-499.99)
    facts["views"]["get_wealth_overview"].update(total_liabilities_minor=150000, net_worth_minor=-49999)
    with closing(service.open_archive(folder, 7)) as store:
        store.capture("2026-12-21", facts)
        store.publish("2026-12-21")

    def facts_for_period(db, contract, pid, directory, start, end):
        assert (db, contract, pid, directory) == ("db", "contract", 7, folder)
        assert start == date(2026, 12, 20) and end == date(2026, 12, 21)
        return dict(coverage="PARTIAL", observations={"income": dict(amount=543, count=2)},
                    covered=5, paired=4, conditional_gain=-15050)

    monkeypatch.setattr(daily_sources, "read_period", facts_for_period)
    cutoff = date(2026, 12, 21)
    doc = report_input.read_report_input(folder, 7, cutoff, html=True, database="db", contract="contract")["document"]
    doc["template_version"] = CURRENT_TEMPLATES["wealth"]
    html = render("wealth", cutoff, doc).decode()
    assert not doc["metrics"]["endpoint_comparable"]
    assert doc["metrics"]["changes"]["liabilities_cny_minor"] is None
    assert doc["metrics"]["opening"]["liabilities_cny_minor"] == 110000
    assert doc["metrics"]["investment_return_cny_minor"] is None
    assert doc["metrics"]["income_cny_minor"] is None
    for value in ("5.43", "5/6", "4/6", "150.50", "UNKNOWN", "余额校准"):
        assert value in doc["markdown"]
    assert "5.43" in html and "5/6" in html and "150.50" in html
    assert "暂不可比" in html and "UNKNOWN" not in html and "登记范围变动" not in html
    assert html.count("<section>") == 7


def test_income_spending_and_debt_are_disjoint_observations():
    from backend.services.daily_wealth.daily_sources import _observations

    def fact(kind, amount, *, base=None, currency="CNY", eligible=False):
        return (SimpleNamespace(event_type=kind, original_amount=amount, base_net_amount=base, currency=currency),
                SimpleNamespace(eligibility_status="ELIGIBLE" if eligible else "INELIGIBLE"))

    facts = _observations([fact("INCOME", 4), fact("LOAN_DISBURSEMENT", 30), fact("CREDIT_CARD_REPAYMENT", 7),
        fact("FEE_INTEREST", 2), fact("CONSUMPTION", 8, base=5, eligible=True), fact("REFUND", 3),
        fact("INVESTMENT_TRANSFER", 99), fact("INTERNAL_TRANSFER", 110), fact("DEBT_REPAYMENT", 6),
        fact("CONSUMPTION", 10, base=10), fact("INCOME", 41, currency="USD"), fact("OTHER", 100)])
    assert facts == {k: dict(amount=v, count=1) for k, v in (
        ("income", 400), ("expense", 500), ("card", 700), ("debt", 600), ("service", 200))}
    assert _observations([]) == {}
    assert _observations([fact("CONSUMPTION", 8, base=0, eligible=True)])["expense"]["amount"] == 0


def test_owner_cash_receipts_dedup_verified_only():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.database import Base
    from backend.services.consumption.tests.test_analytics_service import _account, _event
    from backend.services.daily_wealth.daily_sources import _observed_flows

    start, stop = date(2026, 7, 3), date(2026, 7, 4)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(bind=engine) as session:
        owner = _account(session)
        other = _account(session, "elsewhere")
        _event(session, "old", account=owner, when=date(2026, 7, 2))
        _event(session, "next", account=owner, when=stop)
        _event(session, "income", account=owner, event_type="INCOME")
        _event(session, "foreign", account=other, amount="100", net="100")
        _event(session, "approved", account=owner, net="5.60")
        _event(session, "void", account=owner, active=False)
        session.flush()
        assert not _observed_flows(session, start, stop)
        owner.ownership_status = "CONFIRMED_OWNED"
        session.flush()
        assert _observed_flows(session, start, stop) == {"expense": dict(amount=560, count=1)}
    engine.dispose()


def test_gain_observation_requires_same_window_and_preserves_zero(monkeypatch):
    from backend.services.daily_wealth import daily_sources
    from backend.services.portfolio_history import report_input as investment
    from backend.services.weekly_investment import account_summary

    start, end = date(2026, 12, 31), date(2027, 1, 1)
    requested = {"start": start.isoformat(), "end": end.isoformat()}
    payload = dict(requested_period=requested, effective_period=requested,
                   period_in_progress=False, portfolio_currency="CNY",
                   closing_boundary={"business_date": end.isoformat(), "evidence_sha256": "a" * 64},
                   opening_boundary={"business_date": start.isoformat(), "evidence_sha256": "b" * 64},
                   portfolio={"net_investment_gain": dict(value="0", status="UNKNOWN")})
    monkeypatch.setattr(investment, "_performance", lambda *a, **kw: payload)
    summary = SimpleNamespace(subtotal=None, paired=0, amounts=0, lines=[])
    monkeypatch.setattr(account_summary, "project", lambda *a, **kw: summary)

    def result():
        return daily_sources._gains(None, 7, None, start, end)

    assert result()["conditional_gain"] is None and result()["formal_gain"] is None
    from decimal import Decimal
    summary.subtotal = Decimal("0")
    payload["portfolio"]["net_investment_gain"]["status"] = "KNOWN"
    assert result()["formal_gain"] == result()["conditional_gain"] == 0
    payload["closing_boundary"]["business_date"] = start.isoformat()
    assert not result()
    payload["closing_boundary"]["business_date"] = end.isoformat()
    payload["effective_period"] = None
    assert not result()


def test_owner_bridge_calls_actual_investment_calculator_readonly(tmp_path, monkeypatch):
    from backend.services.portfolio_history import report_input as investment, period_performance, decision_reference
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from backend.services.daily_wealth import daily_sources
    from tests.test_period_performance import inputs, cash

    def formal(session, pid, start, end):
        return inputs({"a": [cash(100)]}, {"a": [cash(113)]}, start=start, end=end,
                      unknown=("TIGER", "GUOJIN", "BINANCE_SPOT", "CMB_CHAOCHAOBAO", "HSBC_ONE"))

    monkeypatch.setattr(period_performance, "_period_source", lambda: SimpleNamespace(read_period_inputs=formal))
    monkeypatch.setattr(investment, "read_period_inputs", formal)
    monkeypatch.setattr(investment, "_account_aliases", lambda *_: {})
    monkeypatch.setattr(decision_reference, "bound_books", lambda *_: {})
    monkeypatch.setattr(decision_reference, "marks", lambda *_: {})
    engine = create_engine("sqlite://")
    with engine.connect() as conn, Session(bind=conn, join_transaction_mode="rollback_only") as session:
        conn.exec_driver_sql("PRAGMA query_only=ON")
        conn.exec_driver_sql("BEGIN")
        a, b = date(2026, 12, 18), date(2026, 12, 19)
        projection = daily_sources._gains(session, 1, tmp_path, a, b)
        assert projection["boundary_sha256"]
        assert projection["formal_gain"] is None
        assert projection == daily_sources._gains(session, 1, tmp_path, a, b)
    engine.dispose()


def test_bound_cmb_single_intake_is_never_promoted_to_expense_or_income():
    from backend.services.daily_wealth.daily_sources import _bank_notices, attribution_lines
    fact = dict(business_date="2026-12-19", currency="CNY", cny_amount="-3.47", event_ref="e1")
    events = dict(source="CMB_CHAOCHAOBAO", observed_flows=[fact, dict(fact)], evidence_refs=["e1"])
    data = dict(accounts=[dict(source="CMB_CHAOCHAOBAO", account_refs=["test"], bank_funding_reference=events)])

    def read():
        return _bank_notices(data, "2026-12-19", "2026-12-20")

    assert read() == {"out": dict(count=1, amount=347)}
    proof = "\n".join(attribution_lines(dict(observations={}, bank_notices=read())))
    assert "3.47" in proof and "收入：UNKNOWN" in proof and "净消费：UNKNOWN" in proof
    events["observed_flows"][1]["cny_amount"] = "-3.46"
    assert not read()
    events["observed_flows"] = [fact]
    events["reasons"] = ["CMB_SOURCE_IDENTITY_CONFLICT"]
    assert not read()
    events["reasons"] = []
    fact["business_date"] = "2026-12-20"
    assert not read()
    fact["business_date"] = "2026-12-19"
    events["evidence_refs"] = []
    assert not read()


def test_verified_late_pension_aligns_opening_only_and_never_relaxes_core_gates():
    from backend.services.daily_wealth import render

    def frozen(rows):
        return dict(scope_version=render.SCOPE, scope_signature=render._signature(rows))

    cash = dict(kind="asset", id=1, item_type="bank_cash", included_in_net_worth=True)
    pension = dict(kind="asset", id=2, item_type="basic_pension", category="retirement_long_term",
                   included_in_net_worth=False, already_investment_accounted=False,
                   effective_included_in_net_worth=False)

    def scoped(rows, *additions):
        summary = frozen(rows)
        overlay = dict(reviewed_pensions=[dict(scope_row=r) for r in additions])
        return {**summary, **report_input._comparison_scope(summary, rows, overlay)}

    unadjusted = scoped([cash])
    revised = scoped([cash], pension)
    actual = scoped([cash, pension])
    assert report_input._comparable(unadjusted, actual)
    assert not report_input._comparable(unadjusted, actual, field="reviewed_scope")
    assert report_input._comparable(revised, actual, field="reviewed_scope")
    assert not report_input._comparable(revised, unadjusted, field="reviewed_scope")
    assert not report_input._comparable(revised, scoped([dict(cash, id=7), pension]))
    assert not report_input._comparable(revised, dict(actual, scope_version="foreign"))
    assert not report_input._scope(frozen([cash]), [pension])
    for edit in (dict(included_in_net_worth=True), dict(already_investment_accounted=True),
                 dict(effective_included_in_net_worth=None), dict(kind="liability"), dict(item_type="bank_cash")):
        assert not report_input._comparable(revised, scoped([cash, dict(pension, **edit)]))
    with pytest.raises(service.ReportError):
        scoped([cash], dict(pension, id=cash["id"]))


def test_day_after_approved_opening_and_later_frozen_trend(archive, monkeypatch):
    import datetime
    from backend.services.daily_wealth import opening_reference

    folder, _ = archive
    base = service.ANNUAL_BOUNDARY_DAY
    added = dict(id=88, kind="asset", item_type="basic_pension", category="retirement_long_term",
                 included_in_net_worth=False, already_investment_accounted=False,
                 effective_included_in_net_worth=False, current_value=1)
    with closing(service.open_archive(folder, 7)) as store:
        for offset in (-1, 0, 1, 2):
            day = (base + datetime.timedelta(days=offset)).isoformat()
            snap = source(day)
            if not offset:
                snap["annual_report_scope"] = {}
            if offset >= 0:
                snap["views"]["get_manual_wealth_items"]["items"][0]["id"] = 42
            if offset > 0:
                snap["views"]["get_manual_wealth_items"]["items"].append(added)
                snap["views"]["wealth_summary"]["pension_benefit"] = 13.35
            store.capture(day, snap)
            store.publish(day)
        original = store.read_capture(base.isoformat())

    monkeypatch.setattr(opening_reference, "bound_scope", lambda *a: dict(
        revision=2, evidence_sha256="a"*64, reviewed_pensions=[dict(scope_row=added, value=100)]))
    final = base + datetime.timedelta(days=1)
    options = dict(database="db", contract="contract")
    data = report_input.read_report_input(folder, 7, final, **options)["document"]["metrics"]
    assert data["endpoint_comparable"]
    assert data["changes"]["core_net_worth_cny_minor"] == 0
    assert data["changes"]["pension_benefit_cny_minor"] == 0
    assert data["changes"]["extended_net_worth_cny_minor"] == 0
    assert data["changes"]["ordinary_investable_cny_minor"] is None
    with closing(service.open_archive(folder, 7)) as store:
        assert original == store.read_capture(base.isoformat())
        for offset in (1, 2):
            obs = report_input._observe(store, base + datetime.timedelta(days=offset), html=True)
            points = obs["html_presentation"]["charts"][2]["points"]
            assert [p["date"] for p in points if p.get("break_before")] == [base.isoformat()]


def test_business_reader_only_accepts_bound_daily_source(tmp_path, monkeypatch):
    from pocs.chatgpt_skills import reader

    def read(folder, pid, day, **options):
        assert folder == tmp_path and pid == 7 and day == date(2027, 1, 1)
        assert options == dict(html=True, database=tmp_path / "private.db",
                               contract=tmp_path / "database-contract.json")
        return {"status": "READY"}

    monkeypatch.setattr(report_input, "read_report_input", read)
    contract = tmp_path / "database-contract.json"
    reader.read_wealth_report_input(tmp_path / "private.db", 7, dict(cutoff="2027-01-01"),
                                    database_contract=contract)
    for args in (dict(cutoff="2027-01-01", portfolio_id=8), dict(cutoff="20270101"), {}):
        with pytest.raises(reader.ReadError):
            reader.read_wealth_report_input("private.db", 7, args, database_contract=contract)
