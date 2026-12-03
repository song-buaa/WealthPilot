"""Only original B/C can admit actual risk; D remains frozen scenario evidence."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal

from backend.services.instruments.issuers import IDENTITIES

from .store import digest

PORTFOLIO_SOURCE_ERRORS = {
    "E1_PORTFOLIO_SOURCE_UNAVAILABLE", "E1_PORTFOLIO_SNAPSHOT_CHANGED", "E1_PORTFOLIO_POLICY_CHANGED",
    "E1_PORTFOLIO_ISOLATION_REQUIRED", "E1_PORTFOLIO_SOURCE_CHANGED", "E1_PORTFOLIO_RISK_RULE_MISMATCH",
    "E1_PORTFOLIO_SOURCE_SCOPE_MISMATCH", "E1_PORTFOLIO_PRODUCTION_EVIDENCE_REQUIRED",
    "E1_PORTFOLIO_ANALYSIS_REFERENCE_INVALID_REANALYZE",
    "E1_PORTFOLIO_SOURCE_CHANGED_REPREVIEW", "E1_PORTFOLIO_EVIDENCE_TOO_LARGE",
    "E1_PORTFOLIO_ACCESS_DENIED", "E1_PORTFOLIO_GOVERNANCE_DISABLED",
}


def _risk_key(portfolio_id, rule_id, subject):
    return digest({"portfolio_id": portfolio_id, "rule_id": rule_id, "subject": subject})


def collect_policy_risks(portfolio_id, policy, allocation, concentration):
    facts = {}
    rules = {rule.rule_id: rule for rule in policy.rules}
    for subject, row in {**concentration.get("issuers", {}), "BTC_SPOT": concentration.get("btc", {})}.items():
        if concentration.get("status") != "DIAGNOSTIC" or concentration.get("denominator_cny") is None:
            break
        hits = {hit["rule_id"]: hit for hit in row.get("policy_hits", [])}
        ceiling = (row.get("known_lower_bound_pct") if subject == "BTC_SPOT" and not row.get("unknown_coverage", True)
                   else row.get("proven_upper_bound_pct"))
        for rule in rules.values():
            is_btc = subject == "BTC_SPOT"
            if (rule.metric != ("btc_weight" if is_btc else "issuer_weight")
                    or rule.scope != ("ALL_INVESTABLE_ASSETS_ECONOMIC" if is_btc else "ALL_INVESTABLE_ASSETS_LOOKTHROUGH")
                    or rule.operator not in {"gt", "gte"}):
                continue
            hit = hits.get(rule.rule_id)
            # A bounded row can dismiss a prior hit only against a proved
            # applicable rule. Exceptions are resolved by C's own rule logic.
            if rule.subject and IDENTITIES.get((rule.subject + ":US", "USD")) != subject:
                continue
            if not hit and ceiling is None:
                continue
            if hit and (hit["action"] != rule.action or hit["operator"] != rule.operator
                        or Decimal(str(hit["threshold"])) != rule.threshold
                        or hit["source_clause"] != rule.source_clause.model_dump(mode="json")):
                raise ValueError("E1_PORTFOLIO_RISK_RULE_MISMATCH")
            upper_amount = row.get("known_spot_cny" if is_btc else "known_lower_bound_cny")
            boundary = Decimal(str(concentration["denominator_cny"])) * rule.threshold
            exact = Decimal(str(upper_amount)) if ceiling is not None and upper_amount is not None else None
            if not hit and (exact is None or not (exact < boundary or rule.operator == "gt" and exact == boundary)):
                continue
            key = _risk_key(portfolio_id, rule.rule_id, subject)
            facts[key] = {"source": "ACTUAL_BC", "rule": rule.model_dump(mode="json"), "subject": subject,
                          "hit": bool(hit), "known_lower_bound_pct": row.get("formal_lower_bound_pct", row.get("known_lower_bound_pct")),
                          "proved_upper_bound_pct": ceiling}
    review = allocation.get("strategic_review", {})
    if review.get("status") in {"HUMAN_REVIEW", "NO_RULE_TRIGGERED"} and review.get("policy_reference"):
        rule = rules[review["rule_id"]]
        key = _risk_key(portfolio_id, rule.rule_id, "STRATEGIC_ALLOCATION")
        facts[key] = {"source": "ACTUAL_BC", "rule": rule.model_dump(mode="json"), "subject": "STRATEGIC_ALLOCATION",
                      "hit": review["status"] == "HUMAN_REVIEW",
                      "triggered_classes": review["triggered_classes"]}
    return facts


def read_portfolio_sources(database, portfolio_id, request, contract=None, *, include_conditional=False, frozen_view=None):
    """Resolve one server-owned current inventory or a strictly bound historical view."""
    from app.asset_views import load_view
    from .portfolio_access import load_portfolio_view, production_enabled, require_production_scope, validate_view_origin
    from .transition_receipts import recall
    from backend.services.allocation_scenarios import TransitionRejected, TransitionRequest
    from backend.services.allocation_service import _read_allocation_view
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.runtime import current

    pinned = current(portfolio_id)
    reviewed = None
    scenario = getattr(request, "scenario", None)
    if analysis_ref := getattr(request, "analysis_ref", None):
        reviewed = recall(analysis_ref, portfolio_id)
        data = reviewed["scenario"]["evidence_archive"]["normalized_input"]
        scenario = TransitionRequest.model_validate({key: value for key, value in data.items()
            if key not in {"snapshot_id", "snapshot_sha256", "policy_bundle_sha256"}})
    try:
        if frozen_view is not None:
            view = frozen_view
        elif request.snapshot_id:
            view = (load_portfolio_view if production_enabled() else load_view)(
                database, portfolio_id, request.snapshot_id, contract)
        else:
            if production_enabled():
                require_production_scope(database, portfolio_id, contract)
            view = _read_allocation_view(portfolio_id, database=database, contract=contract,
                                         market_valuation=pinned.registered_assets) if pinned.registered_assets else None
        if view is None:
            raise ValueError("E1_PORTFOLIO_SOURCE_UNAVAILABLE")
        context = pinned.consumer("allocation")
    except (PolicyError, ValueError) as error:
        if str(error) in PORTFOLIO_SOURCE_ERRORS:
            raise
        raise ValueError("E1_PORTFOLIO_SOURCE_UNAVAILABLE") from error
    validate_view_origin(view)
    reference = context.get("policy_reference") or {}
    expected_sha = request.policy_bundle_sha256 or (reviewed and reviewed["policy"]["reference"]["bundle_sha256"])
    if (context.get("mode") != "POLICY_ACTIVE" or context.get("status") != "ACTIVE"
            or (expected_sha and reference.get("bundle_sha256") != expected_sha)):
        raise ValueError("E1_PORTFOLIO_POLICY_CHANGED")
    if request.snapshot_id and digest(view) != request.snapshot_sha256:
        raise ValueError("E1_PORTFOLIO_SNAPSHOT_CHANGED")
    try:
        source = project_portfolio_sources(portfolio_id, view, scenario, pinned,
                                           include_conditional=include_conditional or not request.snapshot_id)
    except TransitionRejected as error:
        if reviewed is None:
            raise
        # Updated holdings or cash can invalidate a previously valid action.
        raise ValueError("E1_PORTFOLIO_SOURCE_CHANGED_REPREVIEW") from error
    validate_source_scope(source, request, portfolio_id)
    if reviewed is not None:
        if binding(source) != binding(reviewed):
            raise ValueError("E1_PORTFOLIO_SOURCE_CHANGED_REPREVIEW")
        return reviewed
    return source


def project_portfolio_sources(portfolio_id, view, scenario, pinned, *, include_conditional=False, governance=True):
    """Use one captured view, policy and ETF read for B/C and every D stage."""
    from .portfolio_access import validate_policy_origin
    from backend.services.allocation_service import _assembled_policy_assets, _conditional_concentration, project_frozen_transition
    from backend.services.investment_policy.concentration_adapter import _read_etf_evidence
    from backend.services.investment_policy.store import clock, utc_now
    from backend.services.investment_policy.contracts import parse_snapshot
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.runtime import bind

    context = pinned.consumer("allocation")
    reference = context["policy_reference"]
    if governance:
        validate_policy_origin(context)
    policy = parse_snapshot(context["snapshot"])
    at = clock(utc_now())
    evidence = _read_etf_evidence(portfolio_id, at=at)
    with bind(pinned):
        try:
            with _assembled_policy_assets(portfolio_id, view["snapshot_id"], frozen_view=view,
                                          evaluation_at=at, etf_inputs=evidence, strategic=False) as assembled:
                if assembled.context["policy_reference"] != reference:
                    raise ValueError("E1_PORTFOLIO_POLICY_CHANGED")
                concentration = assembled.allocation_concentration
                allocation = assembled.allocation_hierarchy
                qualification = {"status": "QUALIFIED", "issues": assembled.allocation_source["issues"],
                                 "investable_denominator_cny": str(assembled.assets.denominator_cny),
                                 "source_expires_at": assembled.allocation_source["expires_at"]}
        except PolicyError as error:
            if str(error) not in {"POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED",
                                  "POLICY_BUCKET_CLASSIFICATION_UNVERIFIED"}:
                raise ValueError("E1_PORTFOLIO_SOURCE_CHANGED") from error
            concentration, allocation = {}, {}
            if include_conditional:
                concentration = _conditional_concentration(portfolio_id, view, pinned, str(error), at=at, etf_inputs=evidence)
            qualification = {"status": "UNKNOWN",
                             "issues": getattr(error, "qualification", {}).get("issues", [str(error)])}
        if scenario is not None:
            if view["snapshot_id"] == "current-observation":
                scenario = scenario.model_copy(update={"snapshot_id": view["snapshot_id"], "snapshot_sha256": digest(view),
                                                        "policy_bundle_sha256": reference["bundle_sha256"]})
            scenario = project_frozen_transition(portfolio_id, view, scenario, session=pinned, at=at,
                                                 freeze_evidence=True, etf_inputs=evidence)
        pinned.ensure_current()
    facts = collect_policy_risks(portfolio_id, policy, allocation, concentration)
    result = {"snapshot": view, "policy": {"reference": reference, "structured_bundle": context["snapshot"],
             "effective_at": context["effective_at"]}, "qualification": qualification, "risk_facts": facts,
            "actual_concentration": concentration, "actual_allocation": allocation, "scenario": scenario}
    return result


def binding(source):
    """Ignore display and capture metadata, retaining real source clocks and all inputs to B/C/D."""
    snapshot = source["snapshot"]
    current = snapshot["snapshot_id"] == "current-observation"
    source_hash = digest(snapshot) if current else None
    if current:
        source = deepcopy(source)
        view = source["snapshot"]
        captured = view["captured_at"]
        quality = view["data_quality"]
        quality.get("market_valuation_coverage", {}).pop("observed_at", None)
        for key in ("security_inputs", "investable_security_inputs"):
            for row in quality.get(key, []):
                # Re-fetching the same quote is not a change in price, source, or quote time.
                (row.get("market_valuation") or {}).pop("fetched_at", None)
        evidence = quality.get("investable_scope_evidence") or {}
        for row in (evidence, *evidence.get("coverage", {}).values()):
            if row.get("as_of") == captured:
                row.pop("as_of")
        source["snapshot"] = {
            "snapshot_id": view["snapshot_id"], "portfolio_id": view["portfolio_id"], "totals": view.get("totals"),
            "data_quality": quality, "manual": view["views"]["get_manual_wealth_items"]["items"],
            "synthetic": view["views"].get("get_wealth_overview", {}).get("synthetic"),
        }
        expiry = source["qualification"].pop("source_expires_at", None)
        concentration = source["actual_concentration"]
        risk_expiry = concentration.get("expires_at")
        if expiry and risk_expiry and datetime.fromisoformat(risk_expiry) == datetime.fromisoformat(expiry):
            concentration.pop("expires_at")
        if source["scenario"] is not None:
            source["scenario"].pop("scenario_revision_sha256")
        review = source["actual_allocation"].get("strategic_review", {})
        if review.get("snapshot_sha256") == source_hash:
            review.pop("review_id", None)

    def stable(value):
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items()
                    if key not in {"evaluated_at", "evaluation_sha256"}
                    and not (current and ((key == "snapshot_sha256" and item == source_hash)
                                          or (key == "snapshot_at" and item == captured)))}
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value
    return digest(stable(source))


def validate_source_scope(source, request, portfolio_id):
    snapshot = source["snapshot"]
    reference = source["policy"]["reference"]
    if (snapshot["portfolio_id"] != portfolio_id or reference["scope"] != f"portfolio:{portfolio_id}"
            or snapshot["snapshot_id"] != (request.snapshot_id or "current-observation")
            or (request.snapshot_id and (digest(snapshot) != request.snapshot_sha256
                or reference["bundle_sha256"] != request.policy_bundle_sha256))):
        raise ValueError("E1_PORTFOLIO_SOURCE_SCOPE_MISMATCH")


def clear_absent_risk(source, prior):
    """Absence is zero only for a complete and still comparable C inventory."""
    if not prior:
        return None
    fact = prior["actual_risk"]
    subject = fact["subject"]
    rule = fact["rule"]
    reference = source["policy"]["reference"]
    concentration = source["actual_concentration"]
    if (rule["metric"] != "issuer_weight" or reference["bundle_sha256"] != prior["policy_bundle_sha256"]
            or concentration.get("status") != "DIAGNOSTIC" or concentration.get("denominator_cny") is None
            or concentration.get("unknown_coverage") is not False or subject in concentration.get("issuers", {})):
        return None
    if not any(active_rule == rule for active_rule in source["policy"]["structured_bundle"]["rules"]):
        return None
    if not (Decimal(rule["threshold"]) > 0 or rule["operator"] == "gt"):
        return None
    return {**fact, "hit": False, "known_lower_bound_pct": "0", "proved_upper_bound_pct": "0"}
