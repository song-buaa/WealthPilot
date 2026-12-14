"""TEST_ONLY frozen PRD §7 oracle and D/B3/C compatibility checks."""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backend.services.allocation_scenarios import TransitionRejected, TransitionRequest
from backend.services.allocation_service import project_frozen_transition
from backend.services.investment_policy.contracts import digest
from backend.services.investment_policy.etf_observation import ETFObservation
from backend.services.investment_policy.parser import PolicyError
from tests.test_allocation_snapshot_errors import client  # noqa: F401
from tests.test_c_concentration import AT, STAMP, TESLA, active, frozen, holdings, position, view  # noqa: F401

D = Decimal


def action(kind, ident, amount, **fields):
    return {"kind": kind, "action_id": ident, "amount": str(amount), "fee": "0", "outcome": "APPLIED",
            "assumption": "TEST_ONLY constant marks, fees and settlement as specified", **fields}


def stage(label, *actions):
    return {"label": label, "actions": list(actions)}


@pytest.fixture
def oracle(frozen, active):
    active.ensure_current = lambda: None
    q = frozen["data_quality"]
    q["security_inputs"][0]["market_value_cny"] = "1191400"
    for ticker, value, currency, vehicle, economic in [
        ("PDD:US", "77400", "USD", "ADR", "EQUITY"),
        ("3690:HK", "151650", "HKD", "COMMON_STOCK", "EQUITY"),
        ("2015:HK", "52950", "HKD", "COMMON_STOCK", "EQUITY"),
        ("2015:HK", "246624.18", "HKD", "COMMON_STOCK", "EQUITY"),
        ("TSLA:US", "85542.52", "USD", "COMMON_STOCK", "EQUITY"),
        ("AAPL:US", "288318.80", "USD", "COMMON_STOCK", "EQUITY"),
        ("IB01:LSE", "228000", "USD", "ETF", "FIXED_INCOME"),
        ("SPY:US", "60914.50", "USD", "ETF", "EQUITY"),
    ]:
        row = position(frozen, ticker, value, currency=currency, vehicle=vehicle)
        row.update(fx_rate_to_cny="1", economic_asset_class=economic)
        # Separate legacy arithmetic testing from v3 target semantics.
        if ticker.endswith((":HK", ":LSE")):
            row.update(price_time_basis="close", price_as_of=AT.date().isoformat())
    frozen["views"]["get_manual_wealth_items"]["items"].append(
        dict(id=1, kind="liability", item_type="loan", currency="CNY", current_value="1699000",
             effective_included_in_net_worth=True, value_as_of=AT.date().isoformat(), last_verified_at=STAMP))
    frozen["totals"].update(total_assets="1191400", total_liabilities="1699000")
    q["accounts"].append({**q["accounts"][0], "account_ref": "account_fixture_2"})
    # B3 needs real target identity for the fixture's Alphabet/TSLA holdings.
    raw = deepcopy(active.context["snapshot"])
    direct = raw["allocation"]["direct_equity"]
    weights = list(direct.values())
    direct.clear()
    direct.update(zip(["AAPL", "TSLA", "GOOG", "MSFT", "META", "BRK.B", "unallocated"], weights))
    from backend.services.investment_policy.contracts import parse_snapshot
    policy = parse_snapshot(raw)
    active.context["snapshot"] = policy.model_dump(mode="json")
    active.context["policy_reference"]["structured_sha256"] = digest(policy)

    stages = [
        stage("S1", action("SELL_TO_CASH", "pdd", 77400, position_ref="position:2"),
              action("BUY_WITH_CASH", "buy", 77400, cash_ref="action:pdd", symbol="IB01:LSE")),
        stage("S2", action("SELL_TO_CASH", "meituan", 151650, position_ref="position:3"),
              action("TRANSFER_CASH", "mt_cny", 151650, cash_ref="action:meituan",
                     destination_account="account_fixture_2", destination_currency="CNY", destination_per_source="1"),
              action("REPAY_DEBT_FROM_CASH", "repay_mt", 151650, cash_ref="action:mt_cny", loan_ref="wealth:1")),
        stage("S3", action("SELL_TO_CASH", "li", 52950, position_ref="position:4"),
              action("TRANSFER_CASH", "li_cny", 52950, cash_ref="action:li",
                     destination_account="account_fixture_2", destination_currency="CNY", destination_per_source="1"),
              action("REPAY_DEBT_FROM_CASH", "repay_li", 52950, cash_ref="action:li_cny", loan_ref="wealth:1")),
    ]
    paths = {"A": stages, "B": deepcopy(stages)}
    paths["B"][0]["actions"][1]["outcome"] = "FAILED"
    return frozen, active, paths


def run(oracle, **options):
    source, policy, paths = oracle
    value = TransitionRequest.model_validate(dict(paths=paths, snapshot_id=source["snapshot_id"],
        snapshot_sha256=digest(source), policy_bundle_sha256="a"*64, **options))
    return project_frozen_transition(7, source, value, session=policy, at=AT)


def test_prd_exact_s0_through_s3_with_actual_b3_and_c(oracle, monkeypatch):
    from backend.services.investment_policy import concentration

    before = deepcopy(oracle[0])
    calculate = concentration.analyze_scenario_concentration
    calls = []

    def counted(*args, **kwargs):
        calls.append(1)
        return calculate(*args, **kwargs)

    monkeypatch.setattr(concentration, "analyze_scenario_concentration", counted)
    value = run(oracle)
    assert len(calls) == 7  # One S0 and three distinct stages per path.
    assert value["basis"] == "QUALIFIED_BASELINE_SCENARIO", value["baseline_issues"]
    a, b = value["paths"]["A"], value["paths"]["B"]
    assert a[0] == b[0]
    for index, (i, loan, fixed) in enumerate([
        ("1191400", "1699000", "228000"), ("1191400", "1699000", "305400"),
        ("1039750", "1547350", "305400"), ("986800", "1494400", "305400"),
    ]):
        row = a[index]
        assert D(row["investment_assets_cny"]) == D(i)
        assert D(row["liabilities_cny"]) == D(loan)
        assert D(row["net_assets_cny"]) == -D("507600")
        assert D(row["allocation"]["secondary"]["ib01"]["amount_cny"]) == D(fixed)
        tsla = row["concentration"]["issuers"][TESLA]
        expected = D("85542.52") * 100 / D(i)
        assert D(tsla["known_lower_bound_pct"]).quantize(D(".0001")) == expected.quantize(D(".0001"))
        assert tsla["policy_hits"] == []
        assert row["cash_flow_conservation_verified"]
    assert TESLA in a[2]["newly_breached_issuers"] and TESLA not in a[3]["newly_breached_issuers"]
    assert a[2]["concentration"]["issuers"][TESLA]["scenario_risk_status"] == "HUMAN_REVIEW"
    assert D(a[0]["concentration"]["issuers"][TESLA]["repayment_threshold"]["r_trigger_cny"]) == D("122118.50")
    assert D(b[3]["allocation"]["secondary"]["ib01"]["amount_cny"]) == D("228000")
    assert D(b[3]["allocation"]["secondary"]["cash"]["amount_cny"]) == D("77400")
    assert (D(b[3]["allocation"]["secondary"]["ib01"]["current_ratio"]) * 100).quantize(D(".0001")) == D("23.1050")
    assert (D(b[3]["allocation"]["secondary"]["cash"]["current_ratio"]) * 100).quantize(D(".0001")) == D("7.8435")
    assert b[1]["actions"][1]["blocked_reason"] == "SCENARIO_ACTION_FAILED"
    assert not value["execution_authorized"] and not value["order_created"] and oracle[0] == before


def test_in_flight_fx_then_arrival_one_lot_and_excluded_reserve(oracle):
    source, _, paths = oracle
    manual = source["views"]["get_manual_wealth_items"]["items"]
    manual.append(dict(id=2, kind="asset", item_type="bank_cash", currency="CNY", current_value="100",
                       value_as_of=AT.date().isoformat(), last_verified_at=STAMP, effective_included_in_net_worth=True))
    evidence = source["data_quality"]["investable_scope_evidence"]
    evidence["coverage"]["manual_assets"].update(status="PRESENT", asset_refs=["wealth:2"])
    evidence["coverage"]["deduplication"]["asset_refs"].append("wealth:2")
    evidence["dispositions"]["wealth:2"] = dict(state="EXCLUDED", reason="DEBT_RESERVE", evidence_refs=["test:reserve"])
    source["totals"]["total_assets"] = "1191500"
    transfer = dict(destination_account="account_fixture_2", destination_currency="CNY", destination_per_source=".9")
    paths.clear()
    paths["A"] = [
        stage("S1", action("SELL_TO_CASH", "sale", 100, position_ref="position:2", fee="2"),
              action("TRANSFER_CASH", "sent", 97, cash_ref="action:sale", outcome="IN_FLIGHT", fee="1", **transfer),
              action("REPAY_DEBT_FROM_CASH", "blocked", 30, cash_ref="action:sent", loan_ref="wealth:1")),
        stage("S2", action("TRANSFER_CASH", "arrival", 97, cash_ref="action:sent", **transfer),
              action("REPAY_DEBT_FROM_CASH", "repay", 30, cash_ref="action:arrival", loan_ref="wealth:1")),
        stage("S3", action("REPAY_DEBT_FROM_CASH", "reserve", 100, cash_ref="wealth:2", loan_ref="wealth:1"),
              action("REPAY_DEBT_FROM_CASH", "salary", 10, external_cashflow="SALARY_CASHFLOW_REPAY", loan_ref="wealth:1")),
    ]
    _, departure, arrival, after = run(oracle)["paths"]["A"]
    assert departure["cash"]["action:sent"]["state"] == "TRANSFER_IN_FLIGHT"
    assert "action:arrival" not in departure["cash"]
    assert departure["actions"][-1]["blocked_reason"] == "SCENARIO_CASH_NOT_AVAILABLE"
    assert D(departure["investment_assets_cny"]) == D("1191397")
    assert D(arrival["cash"]["action:arrival"]["amount"]) == D("57.3")
    assert "action:sent" not in arrival["cash"]
    assert D(arrival["cumulative_fx_effect_cny"]) == D("-9.7")
    assert D(arrival["investment_assets_cny"]) == D("1191357.3")
    assert after["investment_assets_cny"] == arrival["investment_assets_cny"]
    assert D(after["liabilities_cny"]) == D("1698860")
    assert D(after["net_assets_cny"]) == -D("507502.7")


def test_unknown_real_denominator_cannot_be_promoted(oracle):
    oracle[0]["data_quality"].pop("investable_owner_evidence")
    value = run(oracle, assumed_denominator_cny="1191400")
    stage = value["paths"]["A"][2]
    assert value["basis"] == "ILLUSTRATIVE_ASSUMPTION"
    assert stage["concentration"]["status"] == "CONDITIONAL_RISK"
    detail = stage["concentration"]["issuers"][TESLA]
    assert detail["known_lower_bound_pct"] is None and detail["policy_hits"] == []
    assert D(detail["illustrative_lower_bound_pct"]) > 8
    assert not stage["newly_breached_issuers"]


@pytest.mark.parametrize("amount, error", [("77401", "INSUFFICIENT_CASH"), ("2000000", "INSUFFICIENT_CASH")])
def test_cash_and_loan_limits(oracle, amount, error):
    oracle[2]["A"][0]["actions"][1]["amount"] = amount
    with pytest.raises(TransitionRejected, match=error):
        run(oracle)
    oracle[2]["A"][0]["actions"][1]["amount"] = "77400"
    oracle[0]["views"]["get_manual_wealth_items"]["items"][0]["current_value"] = "100"
    with pytest.raises(TransitionRejected, match="REPAYMENT_EXCEEDS"):
        run(oracle)


def test_etf_reuses_formal_scope_and_separate_observed_projection(oracle, monkeypatch):
    from backend.services.investment_policy import concentration_adapter
    spy = holdings("SPY:US", {"GOOG:US": ".02", "GOOGL:US": ".03"})
    observation = ETFObservation.model_validate(dict(symbol="SPY:US", holdings_as_of=AT.date(), known_at=AT,
        source="https://example.invalid/test", source_sha256="c"*64, parser_version="test", issuer_version="test",
        listing_sha256="d"*64, issuer_weights_pct={"SEC_CIK_0001652044": "20", TESLA: "5"}, disclosure_rows=3,
        unmapped_equity_weight_pct="1", disclosed_weight_pct="99"))
    monkeypatch.setattr(concentration_adapter, "_read_etf_evidence",
        lambda *a, **k: ({"SPY:US": spy}, {"SPY:US": digest(spy)}, None, {"SPY:US": D("100")}, {"SPY:US": observation}))
    source, _, paths = oracle
    source["data_quality"]["security_inputs"][-1].update(quantity="60914.50", fx_rate_to_cny="1")
    paths["A"][0]["actions"][0]["position_ref"] = "position:6"
    paths["A"][0]["actions"][1]["symbol"] = "SPY:US"
    result = run(oracle)
    a0, a1, *_ = result["paths"]["A"]
    issuer = "SEC_CIK_0001652044"
    assert D(a0["concentration"]["issuers"][issuer]["indirect_known_cny"]) == D("3045.725")
    assert a0["concentration"]["issuers"][issuer]["indirect_known_cny"] == a1["concentration"]["issuers"][issuer]["indirect_known_cny"]
    assert a1["concentration"]["issuers"][issuer]["proven_upper_bound_pct"] is None
    est = a1["concentration"]["etf_observation"]["issuers"][issuer]
    assert D(est["indirect_observed_cny"]["SPY:US"]) == (D("60914.50") + D("77400")) * D(".20")
    assert est["indirect_observed_cny"]["QQQ:US"] is None
    tsla_before = a0["concentration"]["etf_observation"]["issuers"][TESLA]
    tsla_after = a1["concentration"]["etf_observation"]["issuers"][TESLA]
    assert D(tsla_before["direct_cny"]) - D(tsla_after["direct_cny"]) == D("77400")
    assert (D(tsla_after["indirect_observed_cny"]["SPY:US"])
            - D(tsla_before["indirect_observed_cny"]["SPY:US"])) == D("3870")
    assert not a1["concentration"]["issuers"][TESLA]["policy_hits"]
    assert a1["concentration"]["etf_observation"]["percentage_basis"] == "QUALIFIED_SCENARIO_DENOMINATOR"
    a3 = result["paths"]["A"][3]
    after_repay = a3["concentration"]["etf_observation"]["issuers"][issuer]
    assert est["available_observed_cny"] == after_repay["available_observed_cny"]
    assert D(after_repay["available_observed_pct"]) > D(est["available_observed_pct"])
    assert not a3["concentration"]["issuers"][issuer]["policy_hits"]
    assert source["data_quality"]["security_inputs"][-1]["symbol"] == "SPY:US"


def test_request_binding_and_web_peer_use_same_service(oracle, client, monkeypatch):
    import app.asset_views
    from backend.graph.tools import call_tool
    from backend.services.investment_policy import runtime, store
    source, policy, paths = oracle
    monkeypatch.setattr(runtime, "current", lambda _: policy)
    monkeypatch.setattr(store, "utc_now", lambda: AT.isoformat())
    monkeypatch.setattr(app.asset_views, "load_view", lambda *a: source)
    payload = dict(paths=paths, snapshot_id=source["snapshot_id"], snapshot_sha256=digest(source), policy_bundle_sha256="a"*64)
    response = client.post("/api/allocation/simulate-transition", json=payload)
    assert response.status_code == 200, response.text
    assert response.json() == call_tool("simulate_portfolio_transition", request=payload)
    assert client.post("/api/allocation/simulate-transition", json={**payload, "snapshot_sha256": "9"*64}).status_code == 409
    with pytest.raises(PolicyError, match="POLICY_VERSION_CONFLICT"):
        call_tool("simulate_portfolio_transition", request={**payload, "policy_bundle_sha256": "9"*64})


def test_configuration_v3_scoped_hit_has_no_formal_event(oracle):
    from tests.test_policy_v3_targets import AMENDMENT_APPROVAL, parse, raw_amendment
    source, session, _ = oracle
    policy = parse(raw_amendment(AMENDMENT_APPROVAL))
    session.context["snapshot"] = policy.model_dump(mode="json")
    ref = session.context["policy_reference"]
    ref.update(bundle_version=3, structured_sha256=digest(policy))
    session.context.update(source_hashes=policy.source_hashes, release=dict(
        bundle_id=ref["bundle_id"], scope=ref["scope"], bundle_sha256=ref["bundle_sha256"],
        synthetic=False, environment="ISOLATED_REHEARSAL"))
    result = run(oracle)
    s0 = result["paths"]["A"][0]["allocation"]
    assert s0["strategic"]["growth_and_alternatives"]["target_ratio"] == "0.7"
    assert s0["strategic"]["stable_pool"]["target_ratio"] == "0.3"
    assert {"NVDA", "ANT"} <= {key.split("（")[0] for key in s0["direct_equity"]["issuers"]}
    scoped = s0["strategic_review"]
    assert scoped["status"] == "SCENARIO_REVIEW_THRESHOLD_HIT"
    assert set(scoped["scenario_hit_classes"]) == {"growth_and_alternatives", "stable_pool"}
    assert not scoped["triggered_classes"] and "review_id" not in scoped

    source["data_quality"]["investable_scope_evidence"]["coverage"]["accounts"]["evidence_refs"] += [
        "position:1:US_DIRECT_EQUITY", "position:1:US_DIRECT_EQUITY:source:fixture"]
    # Keep nonzero conflicting cash in the original source row.
    cash = source["data_quality"]["security_inputs"][0]
    cash["market_value_cny"] = "1"
    partial = run(oracle)["paths"]["A"][0]
    assert partial["allocation"]["status"] == "PARTIAL"
    assert "B3_CLASSIFICATION_UNVERIFIED" in partial["concentration"]["issues"]
    assert partial["cash"]["position:1"]["state"] == "UNKNOWN"



def test_apple_to_alphabet_and_malformed_scope_remains_research(oracle):
    source, _, paths = oracle
    paths.clear()
    paths["A"] = [stage("Swap", action("SELL_TO_CASH", "apple", 100, position_ref="position:7"),
        action("BUY_WITH_CASH", "goog", 100, cash_ref="action:apple", symbol="GOOG:US"))]
    s0, after = run(oracle)["paths"]["A"]
    assert after["investment_assets_cny"] == s0["investment_assets_cny"]
    assert D(after["concentration"]["issuers"]["SEC_CIK_0001652044"]["direct_cny"]) == 100
    assert D(after["concentration"]["issuers"]["SEC_CIK_0000320193"]["direct_cny"]) == D("288218.80")

    source["data_quality"]["investable_scope_evidence"]["coverage"]["accounts"]["evidence_refs"] = "invalid-list"
    unknown = run(oracle, assumed_denominator_cny="1191400", assumed_fx_to_cny={"USD": "1"},
                  assumed_amounts_cny={"position:7": "288318.80"})["paths"]["A"][-1]
    assert unknown["allocation"]["status"] == "PARTIAL"
    assert unknown["concentration"]["status"] == "CONDITIONAL_RISK"


@pytest.fixture
def dynamic_etf_oracle(oracle):
    from datetime import timedelta
    from backend.services.investment_policy.configuration import (
        TargetConfig, compile_config, from_snapshot, target_bindings,
    )
    from tests.test_policy_btc_governance import btc_baseline
    from tests.test_policy_dynamic_etfs import owner_fixtures
    from tests.test_policy_v3_targets import parse

    source, session, paths = oracle
    raw = btc_baseline()
    base = parse(raw)
    config = from_snapshot(base).model_dump(mode="json")
    config["etf_internal"]["VOO"] = config["etf_internal"].pop("SPY")
    targets = TargetConfig.model_validate(config)
    listings = [row | {"valid_from":(AT.date()-timedelta(days=1)).isoformat(),
                       "valid_until":(AT.date()+timedelta(days=1)).isoformat()}
                for row in owner_fixtures()]
    _, snapshot = compile_config(base, raw["philosophy"], raw["policy"], targets, [],
        version=4, created_at=STAMP, bindings=target_bindings(base,targets,{}), etf_listing_values=listings)
    session.context["snapshot"] = snapshot.model_dump(mode="json")
    session.context["policy_reference"].update(bundle_version=4, structured_sha256=digest(snapshot))
    paths.pop("B")
    return source, session, paths


@pytest.mark.parametrize("symbol", ["VOO:US", "VTI:US"])
def test_dynamic_etf_purchase_uses_frozen_identity_and_keeps_lookthrough_unknown(dynamic_etf_oracle, symbol):
    from hashlib import sha256
    from pathlib import Path

    source, session, paths = dynamic_etf_oracle
    paths["A"][0]["actions"][1]["symbol"] = symbol
    view_before = deepcopy(source)
    snapshot_before = deepcopy(session.context)
    request = TransitionRequest.model_validate(dict(paths=paths, snapshot_id=source["snapshot_id"],
        snapshot_sha256=digest(source), policy_bundle_sha256="a"*64))
    result = project_frozen_transition(7, source, request, session=session, at=AT,
        freeze_evidence=True, etf_inputs=({}, {}, "ETF_OWNER_EVIDENCE_UNAVAILABLE", {}, {}))
    after = result["paths"]["A"][1]
    assert after["actions"][1]["cash_state"] == "APPLIED_TO_PURCHASE"
    assert after["cash_flow_conservation_verified"]
    assert result["policy_reference"] == session.context["policy_reference"]
    assert result["snapshot_sha256"] == digest(source)
    assert not result["execution_authorized"] and not result["order_created"]
    identity = session.context["snapshot"]["etf_listings"][symbol]
    assert after["allocation"]["classified_assets"]["action:buy"]["product"] == symbol.removesuffix(":US")
    etfs = after["concentration"]["etfs"]
    assert etfs["action:buy"]["freshness_status"] == "UNAVAILABLE"
    assert after["concentration"]["issuers"][TESLA]["proven_upper_bound_pct"] is None
    spy = next(row for row in etfs.values() if row["symbol"] == "SPY:US")
    assert D(spy["amount_cny"]) == D("60914.50")
    residual = after["allocation"]["etf"]["other_etf_amount_cny"]
    assert D(residual) == (D("138314.50") if symbol == "VTI:US" else D("60914.50"))
    evidence_file = Path(__file__).resolve().parents[1] / "backend/services/instruments/etf_listings.py"
    archive = result["evidence_archive"]
    assert archive["method"] == "wealthpilot.portfolio-transition.v1"
    assert archive["code_sha256"]["instruments/etf_listings.py"] == sha256(evidence_file.read_bytes()).hexdigest()
    assert identity["isin"].startswith("US")
    assert source == view_before and session.context == snapshot_before


@pytest.mark.parametrize("reason", ["unadmitted", "identity_conflict", "frozen_conflict", "expired"])
def test_frozen_dynamic_etf_buy_rejects_unqualified_identity(dynamic_etf_oracle, reason, monkeypatch):
    _, session, paths = dynamic_etf_oracle
    paths["A"][0]["actions"][1]["symbol"] = "VOO:US"
    frozen = session.context["snapshot"]
    if reason == "unadmitted":
        paths["A"][0]["actions"][1]["symbol"] = "UNVERIFIED:US"
    elif reason == "identity_conflict":
        from backend.services.instruments.etf_holdings import ETF_IDENTITIES
        monkeypatch.setitem(ETF_IDENTITIES,"VOO:US","US9229087690")
    elif reason == "frozen_conflict":
        frozen["etf_listings"]["OTHER:US"] = frozen["etf_listings"].pop("VOO:US")
    else:
        from datetime import timedelta
        listing = frozen["etf_listings"]["VOO:US"]
        listing["valid_until"] = (AT.date()-timedelta(days=1)).isoformat()
    if reason in {"frozen_conflict", "expired"}:
        from backend.services.investment_policy.contracts import parse_snapshot
        session.context["policy_reference"]["structured_sha256"] = digest(parse_snapshot(frozen))
    code = ("SCENARIO_BUY_INSTRUMENT_UNVERIFIED" if reason in {"unadmitted", "expired"}
            else "SCENARIO_BUY_CATALOG_CONFLICT")
    with pytest.raises(TransitionRejected, match=code):
        run(dynamic_etf_oracle)


def test_liquid_scope_transfer_conserves_membership_and_external_repayment():
    from backend.services.allocation_scenarios import CashLot, Repay, Transfer, _transition_action

    cash = {"start": CashLot("inside", "CNY", Decimal(100), Decimal(1), True, "AVAILABLE")}
    tx = dict(kind="TRANSFER_CASH", action_id="out", cash_ref="start", destination_account="outside",
              destination_currency="CNY", destination_per_source=1, amount=20, fee=1,
              outcome="APPLIED", assumption="fixture known account boundary")
    accounts = {"inside": True, "outside": False}
    args = ({}, cash, {"debt": Decimal(50)}, {"CNY": Decimal(1)}, set(accounts), {})
    event = _transition_action(Transfer(**tx), *args, investment_accounts=accounts)
    assert event["investment_change_cny"] == Decimal(-21)
    assert event["external_contribution_cny"] == Decimal(0)
    reverse = Transfer(**(tx | {"action_id": "in", "cash_ref": "action:out",
                               "destination_account": "inside", "amount": 10, "fee": 0}))
    assert _transition_action(reverse, *args, investment_accounts=accounts)["investment_change_cny"] == Decimal(10)
    repay = Repay(kind="REPAY_DEBT_FROM_CASH", action_id="repay", cash_ref="action:out",
                  loan_ref="debt", amount=5, fee=0, outcome="APPLIED", assumption="fixture funds")
    event = _transition_action(repay, *args, investment_accounts=accounts)
    assert event["investment_change_cny"] == 0 and event["principal_repaid_cny"] == Decimal(5)


@pytest.fixture
def liquid_tesla(frozen, active):
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS, parse_snapshot

    at = AT - timedelta(hours=4)
    source = frozen
    source["snapshot_id"] = "current-observation"
    q = source["data_quality"]
    q["accounts"][0].update(broker="tiger", last_good_run_id=1, account_synced_at=at.isoformat())
    tesla = position(source, "TSLA:US", 700)
    for row in q["security_inputs"]:
        row.update(broker="tiger", segment="投资")
    tesla.update(positions_as_of=at.isoformat())
    snapshot = deepcopy(active.context["snapshot"])
    snapshot["allocation"]["denominator"] = REGISTERED_LIQUID_ASSETS
    snapshot["allocation"]["etf_internal"] = {"SPY":".3", "QQQ":".5", "SPMO":".2"}
    policy = parse_snapshot(snapshot)
    active.context["snapshot"] = policy.model_dump(mode="json")
    active.context["policy_reference"]["structured_sha256"] = digest(policy)
    active.ensure_current = lambda: None
    return source, active, tesla, q["accounts"][0]


def run_current(fixture, *actions):
    source, session, _, _ = fixture
    request = TransitionRequest.model_validate({"paths": {"A": [stage("S1", *actions)]}})
    request = request.model_copy(update={"snapshot_id": source["snapshot_id"],
        "snapshot_sha256": digest(source), "policy_bundle_sha256": "a"*64})
    return project_frozen_transition(7, source, request, session=session, at=AT)


@pytest.mark.parametrize("latest", ["success", "failed"])
def test_current_liquid_last_good_tesla_can_fund_spmo_hypothetically(liquid_tesla, latest):
    _, _, _, account = liquid_tesla
    account["last_attempt_status"] = latest
    result = run_current(liquid_tesla,
        action("SELL_TO_CASH", "sale", 40, position_ref="position:2", fee="1"),
        action("BUY_WITH_CASH", "buy", 38, cash_ref="action:sale", symbol="SPMO:US", fee="1"))
    assert result["basis"] == "QUALIFIED_BASELINE_SCENARIO"
    s0, s1 = result["paths"]["A"]
    assert D(s0["investment_assets_cny"]) == 1000
    assert D(s1["investment_assets_cny"]) == 986
    assert D(s1["allocation"]["etf"]["products"]["SPMO"]["amount_cny"]) == 266
    assert s1["actions"][0]["holding_basis"]["account_synced_at"] == account["account_synced_at"]
    assert s1["actions"][0]["holding_basis"]["latest_attempt_status"] == latest
    assert s1["actions"][0]["holding_basis"]["actual_availability_verified"] is False
    assert not result["execution_authorized"] and not result["order_created"]


def test_current_research_survives_unrelated_unknown_value(liquid_tesla):
    source, _, row, _ = liquid_tesla
    source["data_quality"]["security_inputs"].append(
        {**row, "id": 3, "symbol": "SPY:US", "vehicle_type": "ETF", "market_value_cny": None})
    result = run_current(liquid_tesla,
        action("SELL_TO_CASH", "sale", 40, position_ref="position:2"),
        action("BUY_WITH_CASH", "buy", 40, cash_ref="action:sale", symbol="SPMO:US"))
    assert result["basis"] == "ILLUSTRATIVE_ASSUMPTION"
    assert result["paths"]["A"][1]["investment_assets_cny"] is None
    assert result["paths"]["A"][1]["concentration"]["status"] == "CONDITIONAL_RISK"
    assert not result["execution_authorized"]


@pytest.mark.parametrize("reason,error", [
    ("identity_conflict", "SCENARIO_POSITION_UNAVAILABLE"),
    ("missing_amount", "SCENARIO_POSITION_UNAVAILABLE"),
    ("publication_conflict", "SCENARIO_POSITION_UNAVAILABLE"),
    ("duplicate_position", "SCENARIO_POSITION_UNAVAILABLE"),
    ("oversell", "SCENARIO_SALE_AMOUNT_OR_FX_INVALID"),
    ("invalid_transfer", "SCENARIO_TRANSFER_DESTINATION_OR_FX_INVALID"),
])
def test_current_liquid_research_does_not_bypass_protections(liquid_tesla, reason, error):
    source, _, row, account = liquid_tesla
    if reason == "identity_conflict":
        row["security_symbol"] = "AAPL:US"
    elif reason == "missing_amount":
        row["market_value_cny"] = None
    elif reason == "publication_conflict":
        account["publication_status"] = "diverged"
    elif reason == "duplicate_position":
        source["data_quality"]["security_inputs"].append({**row, "id": 3})
    steps = [action("SELL_TO_CASH", "sale", 101 if reason == "oversell" else 40,
                    position_ref="position:2")]
    if reason == "invalid_transfer":
        steps.append(action("TRANSFER_CASH", "transfer", 1, cash_ref="action:sale",
                            destination_account="unknown_account", destination_currency="USD", destination_per_source="1"))
    with pytest.raises(TransitionRejected, match=error):
        run_current(liquid_tesla, *steps)


def test_current_liquid_unknown_opening_cash_does_not_fund_transfer(liquid_tesla):
    result = run_current(liquid_tesla,
        action("TRANSFER_CASH", "transfer", 20, cash_ref="position:1",
               destination_account="account_fixture", destination_currency="USD", destination_per_source=".14"))
    s0, s1 = result["paths"]["A"]
    assert s0["cash"]["position:1"]["state"] == "UNKNOWN"
    assert s1["actions"][0]["blocked_reason"] == "SCENARIO_CASH_NOT_AVAILABLE"
    assert s1["investment_assets_cny"] == s0["investment_assets_cny"]


def test_current_replacement_settles_and_reinvests_across_accounts(dynamic_etf_oracle):
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS, parse_snapshot

    source, session, _ = dynamic_etf_oracle
    source["snapshot_id"] = "current-observation"
    quality = source["data_quality"]
    origin, destination = quality["accounts"]
    origin.update(broker="tiger", last_good_run_id=1)
    destination.update(broker="snowball", last_good_run_id=2)
    for row in quality["security_inputs"]:
        row.update(broker="tiger", segment="投资")
    # Known destination scope with stored holdings but no opening USD cash.
    for ticker in ("QQQ:US", "NVDA:US"):
        row = position(source, ticker, "100", vehicle="ETF" if ticker == "QQQ:US" else "COMMON_STOCK")
        row.update(account_ref=destination["account_ref"], broker="snowball", segment="投资", fx_rate_to_cny="1")
    # Use the two existing USD fixtures as independent funding lots.
    li = next(row for row in quality["security_inputs"] if row["symbol"] == "2015:HK")
    li.update(symbol="LI:US", currency="USD", vehicle_type="ADR")
    portfolio_before = deepcopy(source)
    snapshot = deepcopy(session.context["snapshot"])
    snapshot["allocation"]["denominator"] = REGISTERED_LIQUID_ASSETS
    policy = parse_snapshot(snapshot)
    session.context["snapshot"] = policy.model_dump(mode="json")
    session.context["policy_reference"]["structured_sha256"] = digest(policy)
    policy_before = deepcopy(session.context)
    same_currency = dict(destination_currency="USD", destination_per_source="1")

    def move(ident, amount, source_id, account, *, outcome="APPLIED", fee="0"):
        return action("TRANSFER_CASH", ident, amount, cash_ref=f"action:{source_id}",
                      destination_account=account["account_ref"], outcome=outcome, fee=fee, **same_currency)

    common = [
        stage("Sale", action("SELL_TO_CASH", "pdd", 100, position_ref="position:2", outcome="UNSETTLED", fee="2"),
              action("SELL_TO_CASH", "li", 80, position_ref=f"position:{li['id']}", outcome="UNSETTLED", fee="2"),
              action("BUY_WITH_CASH", "early", 1, cash_ref="action:pdd", symbol="QQQ:US")),
        stage("Settlement", move("pdd_settled", 98, "pdd", origin), move("li_settled", 78, "li", origin)),
        stage("In flight", move("pdd_sent", 97, "pdd_settled", destination, outcome="IN_FLIGHT", fee="1"),
              move("li_sent", 77, "li_settled", destination, outcome="IN_FLIGHT", fee="1"),
              action("BUY_WITH_CASH", "in_flight_buy", 1, cash_ref="action:pdd_sent", symbol="GLDM:US")),
        stage("Arrival", move("pdd_arrived", 97, "pdd_sent", destination),
              move("li_arrived", 77, "li_sent", destination)),
    ]

    def buy(first, second):
        return stage("Invest", action("BUY_WITH_CASH", "first", 96, cash_ref="action:pdd_arrived", symbol=first, fee="1"),
                     action("BUY_WITH_CASH", "second", 76, cash_ref="action:li_arrived", symbol=second, fee="1"))

    request = TransitionRequest.model_validate({"paths": {
        "A": [*common, buy("QQQ:US", "NVDA:US")],
        "B": [*common, buy("VOO:US", "GLDM:US")],
    }}).model_copy(update={"snapshot_id": source["snapshot_id"], "snapshot_sha256": digest(source),
                           "policy_bundle_sha256": "a"*64})
    result = project_frozen_transition(7, source, request, session=session, at=AT,
                                       freeze_evidence=True, etf_inputs=({}, {}, None, {}, {}))
    a, b = result["paths"]["A"], result["paths"]["B"]
    assert result["basis"] == "QUALIFIED_BASELINE_SCENARIO"
    assert a[:-1] == b[:-1]
    assert a[1]["actions"][-1]["blocked_reason"] == "SCENARIO_CASH_NOT_AVAILABLE"
    assert a[3]["actions"][-1]["blocked_reason"] == "SCENARIO_CASH_NOT_AVAILABLE"
    assert a[3]["cash"]["action:pdd_sent"]["state"] == "TRANSFER_IN_FLIGHT"
    assert a[4]["cash"]["action:pdd_arrived"]["account"] == destination["account_ref"]
    assert a[4]["cash"]["action:pdd_arrived"]["availability_basis"] == "SCENARIO_ACTION_OUTCOME"
    for path in (a, b):
        assert all(row["cash_flow_conservation_verified"] for row in path)
        assert D(path[-1]["investment_assets_cny"]) == D(path[0]["investment_assets_cny"]) - 8
        assert not path[-1]["cash"]
        assert {row["account_ref"] for row in path[-1]["scenario_holdings"]
                if row["source_ref"] in {"action:first", "action:second"}} == {destination["account_ref"]}
    assert b[-1]["allocation"]["classified_assets"]["action:first"]["product"] == "VOO"
    gold = b[-1]["allocation"]["classified_assets"]["action:second"]
    assert (gold["bucket"], gold["product"], D(gold["amount_cny"])) == ("gold", "GLDM", D(76))
    assert "action:second" not in b[-1]["concentration"]["etfs"]
    assert all(not issuer["policy_hits"] for issuer in b[-1]["concentration"]["issuers"].values())
    assert not result["execution_authorized"] and not result["order_created"]
    assert source == portfolio_before and session.context == policy_before


@pytest.mark.parametrize("symbol,state,currency,included,account,outcome,amount,issue", [
    ("UNKNOWN:US", "AVAILABLE", "USD", True, "registered", "APPLIED", 1, "SCENARIO_BUY_INSTRUMENT_UNVERIFIED"),
    ("GLDM:US", "AVAILABLE", "CNY", True, "registered", "APPLIED", 1, "SCENARIO_BUY_CURRENCY_UNSUPPORTED"),
    ("GLDM:US", "AVAILABLE", "USD", False, "registered", "APPLIED", 1, "SCENARIO_BUY_CASH_SCOPE_UNVERIFIED"),
    ("GLDM:US", "AVAILABLE", "USD", True, "unregistered", "APPLIED", 1, "SCENARIO_BUY_CASH_SCOPE_UNVERIFIED"),
    ("GLDM:US", "AVAILABLE", "USD", True, "registered", "IN_FLIGHT", 1, "SCENARIO_BUY_OUTCOME_UNSUPPORTED"),
    ("GLDM:US", "AVAILABLE", "USD", True, "registered", "APPLIED", 2, "SCENARIO_INSUFFICIENT_CASH"),
])
def test_buy_reports_distinct_domain_rejections(symbol, state, currency, included, account, outcome, amount, issue):
    from backend.services.allocation_scenarios import Buy, CashLot, _transition_action
    from pocs.chatgpt_skills.worker import SAFE_ERRORS

    buy = Buy.model_validate(action("BUY_WITH_CASH", "buy", amount, cash_ref="cash", symbol=symbol, outcome=outcome))
    securities = {}
    balances = {"cash": CashLot(account, currency, D(1), D(1), included, state)}
    instruments = {"GLDM:US": ({}, "COMMODITY", ())}
    with pytest.raises(TransitionRejected, match=f"^{issue}$"):
        _transition_action(buy, securities, balances, {}, {}, {"registered"}, instruments)
    assert issue in SAFE_ERRORS
    assert not securities and balances["cash"].amount == D(1)
