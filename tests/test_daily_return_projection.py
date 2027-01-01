"""Source-bound deterministic display tests. No live accounts, values or dates."""
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from backend.services.portfolio_history.report_input import windows
from backend.services.weekly_investment import account_summary as summary
from backend.services.weekly_investment.daily_html import ACCOUNTS, render
from backend.services.weekly_investment.report_workflow import digest
from tests.test_daily_report_html_v2 import DAY, investment_document


def measure(n):
    return dict(value=n, status="ESTIMATED" if n is not None else "UNKNOWN")


def seal(ref):
    ref["evidence_digest"] = digest({key: value for key, value in ref.items() if key != "evidence_digest"})


def feed(data, gains, *, name="report", rates=None, day=DAY):
    period = {"start": windows(day, html=True)[1][name].isoformat(), "end": day.isoformat()}
    window = data.setdefault(name, {})
    window.update(requested_period=period, effective_period=period, evidence_digest="3"*64)
    ref = window.setdefault("decision_reference", {})
    sources = list(ACCOUNTS)[:len(gains)]
    accounts = []
    for i, key in enumerate(sources):
        rate = rates[i] if rates is not None else ".012"
        estimate = dict(qualification="CONDITIONAL_ESTIMATE", source_coverage="BOUND_ACCOUNT", currency="CNY",
                        account_ref=f"demo-{i}", evidence_refs=["receipt"], period=dict(period),
                        performance=dict(net_investment_gain=measure(gains[i]), modified_dietz=measure(rate)))
        accounts.append(dict(source=key, account_refs=[estimate["account_ref"]], conditional_estimate=estimate))
    ref.update(accounts=accounts, period=period, currency="CNY", formal_evidence_digest=window["evidence_digest"],
               coverage=dict(conditional_return_sources=sources,
                             conditional_account_refs=[a["account_refs"][0] for a in accounts]))
    seal(ref)
    return ref


def test_only_native_cash_zero_approximation_is_not_a_return():
    doc = investment_document(None)
    ref = doc["metrics"]["report"]["decision_reference"]
    ref.update(accounts=[dict(source="CMB_CHAOCHAOBAO", bank_approximation={"assumption":"ZERO"})],
               decision_portfolio=dict(covered_gain_subtotal=dict(value="0", status="UNKNOWN", included=[
                   dict(source="CMB_CHAOCHAOBAO", qualification="PO_APPROVED_ZERO_RETURN_APPROXIMATION")])))
    assert summary.project(doc["metrics"]["report"], {}).subtotal is None
    html = render("investment", DAY, doc).decode()
    assert "小计（金额覆盖 0/6）" in html and "小计（金额覆盖 1/6）" not in html
    assert "金额和收益率均可估算 0/6" in html


@pytest.mark.parametrize("n", [1, 4, 5, 6])
def test_binding_and_exact_amount_coverage(n):
    payload = {}
    ref = feed(payload, ["0", "-2.11", "8.23", "0.09", "0.01", "1.37"][:n])
    totals = summary.project(payload["report"], ref["period"])
    assert totals.amounts == totals.paired == n
    assert totals.subtotal == sum(Decimal(r["conditional_estimate"]["performance"]["net_investment_gain"]["value"])
                                  for r in ref["accounts"])
    assert not hasattr(totals, "rate")
    assert f"{n}/6" in totals.label() and f"{n}/6" in totals.note()


def test_independent_periods_and_two_wallet_scopes_have_no_portfolio_rate():
    doc = investment_document(None)
    data = doc["metrics"]
    for name, gains in (("report", ["1","-1","1","4","0","2"]),
                        ("week_to_date", ["1","2","3","4","5"]), ("month_to_date", ["-1.11"])):
        ref = feed(data, gains, name=name)
        ref["decision_portfolio"] = dict(covered_gain_subtotal=dict(
            status="PARTIAL", included=[dict(source="IBKR")], value="99666"))
        if len(gains) > 3:
            ref["accounts"][3]["scope_limitation"] = "SPOT_AND_BOUND_FLEXIBLE_ONLY"
        seal(ref)
    before = digest(doc)
    result = render("investment",DAY,doc).decode()
    assert digest(doc) == before
    assert "99666" not in result and "99,666" not in result
    assert "6/6" in result and "5/6" in result and "1/6" in result
    assert "+¥7.00" in result and "+¥15.00" in result and "−¥1.11" in result
    assert result.count("仅含两端") == 2 and "合约钱包" in result and "组合净收益和收益率待核" in result
    assert result.count("<section>") == 7


def test_native_approximation_and_unqualified_amount_never_fill_the_rate():
    data = {}
    ref = feed(data, ["2.333","1.333","1.333",None], rates=[".01",None,None,".1"])
    ref["accounts"].append(dict(source="CMB_CHAOCHAOBAO", bank_approximation={"assumption":"ZERO"}))
    seal(ref)
    totals = summary.project(data["report"],ref["period"])
    assert (totals.amounts,totals.paired,totals.subtotal,totals.rounding) == (3,1,Decimal("4.999"),Decimal(".01"))
    assert "1/6" in totals.note() and "仅有金额" in totals.note()
    assert "3/6" in totals.label() and "+0.01" in totals.note()
    for field in (dict(amounts=4),dict(paired=2),dict(subtotal=Decimal(5)),dict(rounding=0)):
        with pytest.raises(ValueError, match=summary.MISMATCH):
            replace(totals,**field).check()


@pytest.mark.parametrize("fault", ["repeated_source", "repeated_owner", "different_aggregate", "other_clock",
                                   "wrong_ref", "unbound", "bad_payload", "nonfinite", "conflicting_coverage"])
def test_bad_report_source_cannot_preview(fault):
    doc = investment_document(None)
    data = doc["metrics"]
    ref = feed(data, ["11", "19"], name="week_to_date")
    first, second = ref["accounts"]
    item = first["conditional_estimate"]
    if fault == "repeated_source":
        ref["accounts"].append(first)
    elif fault == "repeated_owner":
        item["account_ref"] = second["conditional_estimate"]["account_ref"]
        first["account_refs"] = [item["account_ref"]]
    elif fault == "different_aggregate":
        data["month_to_date"] = data["week_to_date"]
    elif fault == "other_clock":
        item["period"] = {**ref["period"], "end": "1999-12-31"}
    elif fault == "wrong_ref":
        ref["formal_evidence_digest"] = "x"*64
    elif fault == "unbound":
        first["account_refs"] = ["id","extra"]
    elif fault == "bad_payload":
        item["performance"]["net_investment_gain"]["value"] = "1"
    elif fault == "nonfinite":
        item["performance"]["net_investment_gain"]["value"] = "NaN"
    elif fault == "conflicting_coverage":
        ref["coverage"]["conditional_return_sources"] = ["IBKR","IBKR"]
    if fault != "bad_payload":
        seal(ref)
    with pytest.raises(ValueError,match=summary.MISMATCH):
        render("investment", DAY, doc)


def test_unknown_ineligible_or_foreign_values_are_never_money():
    d = {}
    ref = feed(d, ["1","2","3","4"], rates=[".01",None,None,None])
    x,y,z,k = [r["conditional_estimate"] for r in ref["accounts"]]
    x["performance"]["net_investment_gain"]["status"] = "PARTIAL"
    y["qualification"] = "UNVERIFIED"
    z["currency"] = "USD"
    k["source_coverage"] = "ACCOUNT_ONLY"
    seal(ref)
    row = summary.project(d["report"],ref["period"])
    assert row.subtotal is None and row.amounts == row.paired == 0


def test_year_change_periods_follow_last_included_day():
    cutoff=date(2028,1,1)
    _, spans=windows(cutoff,html=True)
    assert spans["month_to_date"] == date(2027,12,1)
    assert spans["week_to_date"] == date(2027,12,27)
    assert spans["year_to_date"] == date(2027,1,1)
    doc = investment_document(None)
    for key in spans:
        feed(doc["metrics"],["1"],name=key,day=cutoff)
    assert render("investment",cutoff,doc).decode().count("金额覆盖 1/6") == 6


def test_inconsistent_source_blocks_new_revision_and_preserves_original(tmp_path):
    from contextlib import closing
    from copy import deepcopy
    from backend.services.weekly_investment.archive import DEFAULT_QUOTA
    from backend.services.weekly_investment.report_workflow import ReportWorkflow, ReportWorkflowError
    from tests.test_daily_report_html import _source, document
    root = tmp_path/"drafts"
    root.mkdir(mode=0o700)
    with closing(ReportWorkflow(root,1,DEFAULT_QUOTA)) as svc:
        svc.source_reader_html = _source
        doc = document(svc, "investment")
        from backend.services.weekly_investment.daily_html import CURRENT_TEMPLATES
        doc["template_version"] = CURRENT_TEMPLATES["investment"]
        first = svc.preview("investment", DAY, doc)
        broken = deepcopy(doc)
        ref = feed(broken["metrics"], ["0", "1.11"])
        ref["accounts"].append(ref["accounts"][0])
        seal(ref)
        with pytest.raises(ReportWorkflowError, match=summary.MISMATCH):
            svc.preview("investment",DAY,broken,expected_parent=first["fingerprint"])
        assert svc.latest("investment", DAY) == first


def test_receipted_zero_pair_and_amount_only_account_do_not_change_eligibility():
    metrics = {}
    ref=feed(metrics,["0", "6.00"], rates=["0", None])
    ref['accounts'].append(dict(source="CMB_CHAOCHAOBAO",bank_approximation={"approximation":"ZERO"}))
    seal(ref)
    row=summary.project(metrics["report"],ref["period"])
    assert row.amounts==2 and row.paired==1 and row.subtotal==Decimal('6.00')
    assert row.lines[0].rate==row.lines[0].gain==0
    assert "1/6" in row.note() and "仅有金额" in row.note()


@pytest.mark.parametrize("field",["amounts","paired","subtotal"])
def test_forged_calendar_card_is_rejected_before_persistence(monkeypatch, field):
    doc = investment_document(None)
    feed(doc["metrics"], ["0","-2"], name="month_to_date")
    base = summary.Summary
    def corrupt(*values):
        row = base(*values)
        return replace(row, **{field: 1}) if row.amounts == 2 else row
    monkeypatch.setattr(summary, "Summary", corrupt)
    with pytest.raises(ValueError, match=summary.MISMATCH):
        render("investment",DAY,doc)


def _cross_anchor(monkeypatch, period, *, opening="100", reason=None, evidence=("old-basis",), events=()):
    from decimal import Decimal as D
    from types import SimpleNamespace as N
    from backend.services.portfolio_history import decision_reference as ref
    from backend.services.portfolio_history.period_performance_contracts import Period
    from backend.services.portfolio_history.weekly_assets import AssetMark
    from backend.services.portfolio_history.bank_decision_facts import _result
    from tests.test_period_performance import cash, inputs

    cmb = "CMB_CHAOCHAOBAO"
    interval = Period(start=date.fromisoformat(period["start"]), end=date.fromisoformat(period["end"]))
    data = inputs({"bank1": [cash(opening)]}, {"bank1": [cash(20)]}, events, start=interval.start,
                  end=interval.end, unknown=(cmb,))
    monkeypatch.setattr(ref, "read_period_inputs", lambda *_: data)
    monkeypatch.setattr(ref, "bound_books", lambda *_: {})
    monkeypatch.setattr(ref, "account_rows", lambda *a, **kw: ([], {}))

    def marks(*args):
        prior = args[4] == interval.start
        amount = D(opening if prior else "20")
        return {cmb: AssetMark(amount, "bank", {}, False, evidence if prior else ("new-basis",),
                               {"CNY": amount}, {"CNY": D(1)})}

    facts = _result(cmb)
    facts["reasons"].append("CMB_SAME_ANCHOR_UNAVAILABLE")
    facts["evidence_refs"].append("new-basis")
    if reason:
        facts["reasons"].append(reason)
    monkeypatch.setattr(ref, "marks", marks)
    monkeypatch.setattr(ref, "bank_decision_facts", lambda *a, **k: facts)
    return ref.project(None, 1, None, N(effective_period=interval, evidence_digest="3"*64))


def test_bound_cash_reference_covers_the_sixth_account_without_inventing_principal(monkeypatch):
    doc = investment_document(None)
    window = doc["metrics"]["report"]
    ref = feed(doc["metrics"], ["1", "2", "3", "4", "5", "6"])
    result = _cross_anchor(monkeypatch, ref["period"])
    original = result["decision_portfolio"]
    assert original["conditional_six_source_net_gain"]["value"] is None
    assert original["covered_gain_subtotal"]["value"] is None
    bank = next(a for a in result["accounts"] if a["source"] == "CMB_CHAOCHAOBAO")
    assert bank["conditional_estimate"] is None
    assert bank["bank_approximation"]["principal_flow"] is None
    assert bank["bank_approximation"]["modified_dietz"] is None
    assert bank["cash_management_reference"]["evidence_refs"] == ["new-basis", "old-basis"]
    index = list(ACCOUNTS).index(bank["source"])
    ref["accounts"][index] = bank
    ref["coverage"]["conditional_account_refs"].pop(index)
    ref["coverage"]["conditional_return_sources"].pop(index)
    seal(ref)
    before = digest(doc)
    book = summary.project(window, ref["period"])
    assert book.amounts == book.paired == 6
    assert book.subtotal == Decimal(21-index-1)
    row = book.lines[index]
    assert row.cash_approximation and row.gain == row.rate == Decimal(0)
    html = render("investment", DAY, doc).decode()
    assert "金额覆盖 6/6" in html and "金额和收益率均可估算 6/6" in html
    assert "零收益近似" in html and "0.00%" in html and "实际本金流" in html
    assert "组合收益及 Modified Dietz 待核" in html
    assert digest(doc) == before
    from copy import deepcopy
    for key, value in (("gain_cny", "-80"), ("assumed_rate", ".5"), ("period", {}),
                       ("account_ref", "swapped"), ("qualification", "KNOWN"), ("evidence_refs", [])):
        wrong = deepcopy(window)
        frozen = wrong["decision_reference"]
        frozen["accounts"][index]["cash_management_reference"][key] = value
        seal(frozen)
        with pytest.raises(ValueError, match=summary.MISMATCH):
            summary.project(wrong, ref["period"])


def test_cash_reference_is_not_a_missing_value_default(monkeypatch):
    period = {"start": "2026-11-12", "end": "2026-11-13"}
    from tests.test_period_performance import event
    charge = event("fee", "FEE", -3, account="bank1", day=date.fromisoformat(period["start"]), currency="CNY")
    for kw in ({"reason": "CMB_SOURCE_IDENTITY_CONFLICT"}, {"evidence": ()}, {"events": [charge]}):
        decision = _cross_anchor(monkeypatch, period, **kw)
        assert all("cash_management_reference" not in a for a in decision["accounts"])
    decision = _cross_anchor(monkeypatch, period, opening="0")
    account = next(a for a in decision["accounts"] if a["source"] == "CMB_CHAOCHAOBAO")
    assert account["cash_management_reference"]["assumed_rate"] is None
    metrics = {"effective_period": period, "decision_reference": decision, "evidence_digest": "3"*64}
    assert summary.project(metrics, period).subtotal is None
