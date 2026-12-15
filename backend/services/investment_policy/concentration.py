"""C issuer and BTC diagnostics on an already frozen Portfolio and ACTIVE policy."""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation, localcontext

from backend.services.instruments.classification import CLASSIFICATION_VERSION
from backend.services.instruments.etf_holdings import ETFHoldings, ETF_IDENTITIES
from backend.services.instruments.issuers import IDENTITIES, ISSUERS, VERSION, extended_common_issuer

from .contracts import PolicyReference, digest, parse_snapshot
from .allocation_hierarchy import _binance_btc
from .etf_observation import project_observations
from .parser import PolicyError
from .store import clock

ZERO = Decimal(0)


def _pinned_policy(session, portfolio_id, at):
    raw = session.context
    if raw.get("mode") != "POLICY_ACTIVE" or raw.get("status") != "ACTIVE":
        raise PolicyError("POLICY_CONTEXT_UNAVAILABLE")
    reference = PolicyReference.model_validate(raw["policy_reference"])
    snapshot = parse_snapshot(raw["snapshot"])
    if (session.portfolio_id != portfolio_id or reference.scope != f"portfolio:{portfolio_id}"
            or reference.bundle_version != snapshot.policy_version
            or reference.structured_sha256 != digest(snapshot) or clock(raw["effective_at"]) > at):
        raise PolicyError("CONCENTRATION_POLICY_BINDING_MISMATCH")
    return reference, snapshot


def _denominator(view, projection, at):
    assets = projection.policy_assets
    captured = clock(view["captured_at"])
    evaluated = clock(projection.evaluated_at)
    if (assets.portfolio_id != view["portfolio_id"] or assets.snapshot_id != view["snapshot_id"]
            or assets.as_of != view["captured_at"] or projection.snapshot_sha256 != digest(view)
            or not captured <= evaluated <= at):
        raise ValueError("CONCENTRATION_SNAPSHOT_BINDING_MISMATCH")
    from .contracts import REGISTERED_DENOMINATORS
    if assets.denominator_basis in REGISTERED_DENOMINATORS:
        return (assets.denominator_cny if projection.status == "QUALIFIED" and assets.denominator_qualified
                and assets.denominator_cny is not None and assets.denominator_cny > 0
                and evaluated == at and projection.valid_until and at <= projection.valid_until else None)
    owner = view["data_quality"].get("investable_owner_evidence")
    from backend.services.wealth_service import owner_confirmation_expiry
    owner_until = owner_confirmation_expiry(owner, strategic=True) if owner else None
    if (projection.status == "QUALIFIED" and assets.denominator_qualified
            and assets.denominator_cny is not None and assets.denominator_cny > 0
            and evaluated == at
            and projection.valid_until is not None and at <= projection.valid_until and owner
            and clock(owner["confirmed_at"]) <= captured <= at and (owner_until is None or at <= owner_until)):
        return assets.denominator_cny
    return None


def _canonical(row):
    return (row.get("classification_verification_status") in {"VERIFIED", "EXPLICIT", "DETERMINISTIC"}
            and isinstance(row.get("classification_source"), str) and bool(row["classification_source"].strip())
            and row.get("classification_version") == CLASSIFICATION_VERSION)


def _btc_identity(ref, row, quality):
    # Same frozen Owner row/fact convention as B3; C never consumes user arguments.
    coverage = quality.get("investable_scope_evidence", {}).get("coverage", {})
    btc = coverage.get("btc", {})
    marker = f"{ref}:BTC_SPOT_UNLEVERED"
    prefix = marker + ":source:"
    refs = btc.get("evidence_refs", [])
    classes = quality.get("investable_owner_evidence", {}).get("manual_classes", {})
    classification = classes.get(ref, {})
    return ((ref.startswith("wealth:") and row.get("item_type") == "other_asset" or _binance_btc(row))
            and btc.get("status") == "PRESENT" and ref in btc.get("asset_refs", [])
            and ref not in coverage.get("gold", {}).get("asset_refs", [])
            and (classification.get("economic_asset_class") == "ALTERNATIVE" and bool(classification.get("evidence_refs"))
                 or _binance_btc(row)) and marker in refs
            and not any(f"{ref}:{fact}" in coverage.get("accounts", {}).get("evidence_refs", [])
                        for fact in ("US_EQUITY_ETF", "US_DIRECT_EQUITY", "CN_DIRECT_EQUITY"))
            and any(r.startswith(prefix) and r[len(prefix):].strip()
                    and not r.endswith((":GOLD_EXPOSURE", ":BTC_SPOT_UNLEVERED", ":US_EQUITY_ETF",
                                        ":US_DIRECT_EQUITY", ":CN_DIRECT_EQUITY")) for r in refs))


def _direct_conflict(ref, issuer, coverage, assignment):
    expected = "china" if ISSUERS.get(issuer, (None, "US"))[1] == "CN" else "us_direct"
    opposite_claims = {"US_EQUITY_ETF", "US_DIRECT_EQUITY" if expected == "china" else "CN_DIRECT_EQUITY"}
    refs = coverage.get("accounts", {}).get("evidence_refs", [])
    return (bool(assignment and assignment["bucket"] != expected)
            or any(f"{ref}:{fact}" in refs for fact in opposite_claims)
            or any(ref in coverage.get(domain, {}).get("asset_refs", []) for domain in ("gold", "btc")))


def _direct_position_evidence(row, account, item, at):
    """Prove freshness on this member using the existing strict inventory and price gates."""
    from app.asset_views import _source_current, _stored_fx_current
    from backend.services.execution_plan.market_hours import valuation_quality
    from backend.services.investable_assets import _inventory_current

    blockers = list(item.issues)
    if not row.get("broker") or row["broker"] != account.get("broker"):
        blockers.append("ACCOUNT_SOURCE_IDENTITY_UNVERIFIED")
    if not _inventory_current(account, at, strategic=False):
        blockers.append("ACCOUNT_INVENTORY_UNVERIFIED_OR_STALE")
    if not _source_current(row.get("positions_as_of"), at):
        blockers.append("POSITION_SOURCE_TIME_UNVERIFIED_OR_STALE")
    if not _stored_fx_current(row, at):
        blockers.append("FX_STORED_VALUATION_UNVERIFIED")
    symbol = row.get("security_symbol") or row.get("symbol") or ""
    market = symbol.rpartition(":")[2]
    price_at, basis = row.get("price_as_of"), row.get("price_time_basis")
    if item.valuation_basis == "FROZEN_MARKET_REFERENCE":
        quote = row["market_valuation"]
        price_at = quote["price_as_of"]
        basis = "close" if quote["freshness"] == "RECENT_CLOSE" else None
    price = valuation_quality(price_at, market, at=at, basis=basis, for_allocation=True)
    if price["reason_code"] is not None:
        blockers.append(price["reason_code"])
    if blockers:
        return None, sorted(set(blockers))
    expiry = min(clock(row["positions_as_of"]), clock(account["account_synced_at"])) + timedelta(minutes=5)
    return min(expiry, price.get("valid_until") or expiry), []


def _issuer_rules(snapshot):
    rules = [r for r in snapshot.rules if r.metric == "issuer_weight"
             and r.scope == "ALL_INVESTABLE_ASSETS_LOOKTHROUGH" and r.operator in {"gt", "gte"}]
    review = next((r for r in rules if r.rule_id == "issuer.review" and not r.subject
                   and r.action == "HUMAN_REVIEW" and r.operator == "gte" and r.threshold > 0), None)
    if review is None:
        raise PolicyError("CONCENTRATION_REVIEW_RULE_UNAVAILABLE")
    exceptions = {}
    for rule in rules:
        if rule.subject:
            issuer = IDENTITIES.get((rule.subject + ":US", "USD"))
            if issuer is None:
                raise PolicyError("CONCENTRATION_POLICY_SUBJECT_UNMAPPED")
            exceptions.setdefault(issuer, []).append(rule)
    return rules, exceptions, review


def _risk(rules, lower, denominator, complete):
    if denominator is None:
        return "CONDITIONAL_RISK", []
    matches = []
    for rule in rules:
        boundary = denominator * rule.threshold
        if lower > boundary or (lower == boundary and rule.operator == "gte"):
            matches.append({"rule_id": rule.rule_id, "action": rule.action, "operator": rule.operator,
                            "threshold": rule.threshold, "source_clause": rule.source_clause.model_dump()})
    if any(hit["action"] == "HUMAN_REVIEW" for hit in matches):
        return "HUMAN_REVIEW", matches
    if matches:
        return "WARNING", matches
    return ("SAFE_BOUNDED" if complete else "UNKNOWN"), []


def _percent(amount, denominator):
    return amount * 100 / denominator if denominator is not None else None


def _critical(amount, denominator, threshold, complete):
    if denominator is None or amount <= 0:
        return None
    critical = amount / threshold
    return {
        "i_critical_cny": critical,
        "r_trigger_cny": max(ZERO, denominator - critical),
        "already_triggered": amount >= denominator * threshold,
        "exposure_basis": "EXACT" if complete else "KNOWN_LOWER_BOUND_ONLY",
        "assumptions": ("ISSUER_EXPOSURE_FIXED", "PRICES_FX_AND_ETF_WEIGHTS_FIXED",
                        "NO_CHANGE_IN_FEES", "REAL_NET_DEBT_REPAYMENT_REDUCES_I_ONE_FOR_ONE"),
        "execution_authorized": False,
    }


def analyze_concentration(view, *, projection, session, at, etf_evidence: dict[str, ETFHoldings],
                          evidence_pins: dict[str, str], classified_assets=None, close_caps_usd=None, observations=None):
    """C/D internal contract. Pass only the original U1/A-min result and pinned PolicySession.

    Evidence pins come from the source owner independently of the supplied records.
    Future integration must verify that the pinned session remains current before publishing.
    Values are CNY Decimal and percentages are in points, e.g. Decimal('8') is 8%.
    """
    if at.utcoffset() is None:
        raise ValueError("CONCENTRATION_AWARE_CLOCK_REQUIRED")
    with localcontext() as ctx:
        ctx.prec = 60
        return _analyze(view, projection, session, at, etf_evidence, evidence_pins, classified_assets, close_caps_usd or {}, observations or {})


def analyze_scenario_concentration(view, *, projection, session, at, evidence, classified_assets,
                                   holdings, denominator, qualified_baseline, coverage):
    """Run the C kernel on scenario holdings, with the original U1 kept intact."""
    records, pins, issue, close_caps, observations = evidence
    result = _analyze(view, projection, session, at, records, pins, classified_assets, close_caps, observations,
                      scenario=(holdings, denominator, qualified_baseline, coverage))
    if issue:
        result["issues"].append(issue)
    return result


def _analyze(view, projection, session, at, etf_evidence, evidence_pins, classified_assets, close_caps_usd,
             observations, scenario=None):
    reference, snapshot = _pinned_policy(session, view["portfolio_id"], at)
    listings = getattr(snapshot, "listings", {})
    listing_names = {item.issuer_id: item.issuer_name for item in listings.values()}
    from .contracts import REGISTERED_DENOMINATORS
    registered = snapshot.allocation.denominator in REGISTERED_DENOMINATORS
    if projection.policy_assets.denominator_basis != snapshot.allocation.denominator:
        raise PolicyError("CONCENTRATION_POLICY_BINDING_MISMATCH")
    original_denominator = _denominator(view, projection, at)
    denominator = original_denominator if scenario is None else scenario[1] if scenario[2] else None
    if scenario is not None and scenario[2] and original_denominator is None:
        raise ValueError("SCENARIO_BASELINE_DENOMINATOR_UNVERIFIED")
    issuer_rules, exceptions, review = _issuer_rules(snapshot)
    btc_rules = [r for r in snapshot.rules if r.metric == "btc_weight" and not r.subject
                 and r.scope == "ALL_INVESTABLE_ASSETS_ECONOMIC" and r.operator in {"gt", "gte"}]
    if not btc_rules:
        raise PolicyError("CONCENTRATION_BTC_RULES_UNAVAILABLE")

    quality = view["data_quality"]
    positions = quality.get("investable_security_inputs", quality.get("security_inputs", []))
    rows = {f"position:{r['id']}": r for r in positions}
    rows.update({f"wealth:{r['id']}": r for r in view["views"]["get_manual_wealth_items"]["items"]
                 if str(r.get("kind", "")).lower() == "asset"})
    refs = [item.source_ref for item in projection.assets]
    if len(refs) != len(set(refs)) or set(refs) != set(rows):
        raise ValueError("CONCENTRATION_INVENTORY_BINDING_MISMATCH")
    direct, indirect = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    fresh_direct = defaultdict(list)
    members, indirect_members, etfs = defaultdict(list), defaultdict(list), {}
    observed_funds = {}
    coverage_issues = set()
    unknown_cny = ZERO
    btc_amount = ZERO
    scope = quality.get("investable_scope_evidence", {})
    coverage = scope.get("coverage", {}) if scenario is None else scenario[3]
    if scenario is not None:
        # Reject malformed source coverage in research mode without constructing
        # a replacement frozen view. BTC's verifier needs only this coverage.
        quality = {**quality, "investable_scope_evidence": {"coverage": coverage}}
    btc_coverage = coverage.get("btc", {})
    expires_at = None
    if denominator is not None and scenario is None:
        from backend.services.wealth_service import owner_confirmation_expiry
        owner_until = None if registered else owner_confirmation_expiry(quality["investable_owner_evidence"], strategic=True)
        expires_at = min(owner_until or projection.valid_until, projection.valid_until)
    btc_complete = (denominator is not None and btc_coverage.get("status") in {"ABSENT", "PRESENT"})
    source_issues = set(projection.policy_assets.issues)
    risk_denominator = (None if registered and source_issues & {
        "STALE_ANALYSIS_VIEW", "PRICE_STALE", "STALE_ACCOUNT_SYNC", "ACCOUNT_LAST_GOOD_OR_INVENTORY_UNVERIFIED"}
        else denominator)
    current_direct_evidence = registered and scenario is None
    qualify_direct = (current_direct_evidence and denominator is not None
                      and "STALE_ANALYSIS_VIEW" not in source_issues)
    accounts = {a["account_ref"]: a for a in quality.get("investable_accounts", quality.get("accounts", []))}

    if registered and "STALE_ANALYSIS_VIEW" in projection.policy_assets.issues:
        coverage_issues.add("CONCENTRATION_VIEW_STALE")
    principal = ZERO
    inputs = ((item, rows[item.source_ref], None) for item in projection.assets) if scenario is None else (
        (holding, holding.identity, holding) for holding in scenario[0].values())
    for item, row, derived in inputs:
        ref = item.source_ref
        if derived is None and item.state != "INCLUDED":
            if item.state == "UNKNOWN":
                coverage_issues.add("ASSET_SCOPE_UNVERIFIED")
            continue
        amount = item.amount_cny
        if amount is None or not amount.is_finite() or amount < 0:
            raise ValueError("CONCENTRATION_INVALID_AMOUNT")
        principal += amount
        position = ref.startswith(("position:", "action:"))
        if not amount:
            continue
        assignment = classified_assets.get(ref) if classified_assets is not None else None
        if classified_assets is not None and assignment is None:
            coverage_issues.add("B3_CLASSIFICATION_UNVERIFIED")
        if assignment and Decimal(assignment["amount_cny"]) != amount:
            raise ValueError("CONCENTRATION_CLASSIFICATION_AMOUNT_MISMATCH")
        if ((classified_assets is None or (assignment and assignment["bucket"] == "btc"))
                and (_btc_identity(ref, row, quality) or (registered and _binance_btc(row)))):
            btc_amount += amount
            continue
        if ref in btc_coverage.get("asset_refs", []):
            btc_complete = False
        verified = position and (_canonical(row) if derived is None else derived.economic is not None)
        new_security = derived is not None and derived.original_amount_cny is None
        if ((derived is not None and derived.economic == "CASH")
                or (verified and row.get("vehicle_type") == "CASH" and row.get("economic_asset_class") == "CASH")
                or (not position and row.get("item_type") == "bank_cash")):
            continue
        issuer = extended_common_issuer(row, listings) if verified else None
        # Budget eligibility is independent of the canonical issuer. Preserve
        # a proven breach when B3 cannot assign a bucket, unless facts conflict.
        if issuer and not _direct_conflict(ref, issuer, coverage, assignment):
            direct[issuer] += amount
            member = {"source_ref": ref, "symbol": row.get("symbol"),
                      "security_symbol": row.get("security_symbol") or row.get("symbol"),
                      "currency": row.get("original_currency") or row.get("currency"),
                      "account_ref": row.get("account_ref"), "amount_cny": amount}
            if current_direct_evidence:
                expiry, blockers = None, ["DENOMINATOR_OR_VIEW_UNQUALIFIED"]
                if qualify_direct:
                    expiry, blockers = _direct_position_evidence(row, accounts.get(row.get("account_ref"), {}), item, at)
                    if expiry is not None:
                        fresh_direct[issuer].append((amount, expiry))
                    else:
                        coverage_issues.add("DIRECT_RISK_EVIDENCE_UNVERIFIED")
                        unknown_cny += amount
                member["risk_evidence"] = {"status": "QUALIFIED" if expiry is not None else "OBSERVATION_ONLY",
                                           "expires_at": expiry, "blockers": blockers}
            members[issuer].append(member)
            continue
        stock_etf = verified and row.get("vehicle_type") == "ETF" and row.get("economic_asset_class") == "EQUITY"
        symbol = row.get("symbol")
        currency = row.get("original_currency") or row.get("currency")
        identity_conflict = ((classified_assets is not None and (not assignment or assignment["bucket"] != "us_etf"))
                             or row.get("security_symbol") not in (None, symbol)
                             or row.get("security_currency") not in (None, "USD", "CNY"))
        if stock_etf and symbol:
            observed_symbol = row.get("security_symbol") or symbol
            subtotal, qualified = observed_funds.get(observed_symbol, (ZERO, True))
            observed_funds[observed_symbol] = (subtotal + amount, qualified and (
                observed_symbol not in ETF_IDENTITIES or currency == "USD" and not identity_conflict))
        if stock_etf and currency == "USD":
            evidence = etf_evidence.get(symbol)
            if identity_conflict or new_security:
                # A hypothetical purchase has no verified share count or valuation.
                evidence = None
            status = (evidence.status(snapshot_at=clock(view["captured_at"]), at=at,
                                      expected_sha256=evidence_pins.get(symbol),
                                      valuation_as_of=row.get("price_as_of"),
                                      valuation_basis=row.get("price_time_basis"))
                      if evidence is not None and evidence.symbol == symbol else "UNAVAILABLE")
            if status == "FRESH" and symbol in close_caps_usd:
                # A NAV-claim lower bound from the automatic publisher is only
                # valid at or below its independently verified ETF close ceiling.
                try:
                    quantity = Decimal(str(row["quantity"]))
                    fx = Decimal(str(row["fx_rate_to_cny"]))
                    marked = derived.original_amount_cny if derived is not None else amount
                    if (not quantity.is_finite() or not fx.is_finite() or quantity <= 0 or fx <= 0
                            or marked > quantity * fx * close_caps_usd[symbol]):
                        status = "VALUATION_BASIS_UNVERIFIED"
                except (KeyError, ValueError, InvalidOperation):
                    status = "VALUATION_BASIS_UNVERIFIED"
            resolved = ZERO
            if status == "FRESH":
                if expires_at is not None:
                    expires_at = min(expires_at, evidence.valid_until)
                for constituent in evidence.rows:
                    underlying = extended_common_issuer({"symbol": constituent.symbol, "currency": constituent.currency,
                                               "economic_asset_class": "EQUITY", "vehicle_type": "COMMON_STOCK"}, listings)
                    if underlying:
                        resolved += constituent.weight_lower_bound
                        contribution = amount * constituent.weight_lower_bound
                        indirect[underlying] += contribution
                        indirect_members[underlying].append({
                            "etf_source_ref": ref, "security_symbol": constituent.symbol,
                            "currency": constituent.currency, "weight_lower_bound": constituent.weight_lower_bound,
                            "known_cny": contribution,
                        })
            etfs[ref] = {"symbol": symbol, "amount_cny": amount, "freshness_status": status,
                         "valuation_as_of": row.get("price_as_of"), "resolved_weight": resolved,
                         "evidence_coverage": evidence.coverage if evidence else None,
                         "evidence_sha256": digest(evidence) if evidence else None,
                         "holdings_as_of": evidence.holdings_as_of if evidence else None,
                         "known_at": evidence.known_at if evidence else None,
                         "valid_until": evidence.valid_until if evidence else None,
                         "source": evidence.source if evidence else None,
                         "source_sha256": evidence.source_sha256 if evidence else None,
                         "parser_version": evidence.parser_version if evidence else None,
                         "method_version": evidence.method_version if evidence else None,
                         "evidence_scope": evidence.scope if evidence else None}
            if resolved < 1 or evidence.scope != "COMPLETE_UNLEVERED":
                coverage_issues.add("ETF_LOOKTHROUGH_INCOMPLETE")
                unknown_cny += amount * (1 - resolved)
            continue
        coverage_issues.add("SECURITY_IDENTITY_OR_SCOPE_UNVERIFIED")
        unknown_cny += amount

    if denominator is not None and principal != denominator:
        raise ValueError("CONCENTRATION_DENOMINATOR_NOT_CLOSED")
    complete = risk_denominator is not None and not coverage_issues
    issuer_rows = {}
    for issuer in sorted(direct.keys() | indirect.keys()):
        applicable = [r for r in issuer_rules if not r.subject
                      and not (issuer in exceptions and r.rule_id == "issuer.warning.default")]
        applicable += exceptions.get(issuer, [])
        lower = direct[issuer] + indirect[issuer]
        qualified_members = fresh_direct.get(issuer, ())
        proved_direct = sum((amount for amount, _ in qualified_members), ZERO) if qualify_direct else direct[issuer]
        proved_lower = proved_direct + (indirect[issuer] if risk_denominator is not None else ZERO)
        formal_denominator = risk_denominator
        risk, hits = _risk(applicable, proved_lower, formal_denominator, complete)
        if formal_denominator is None and qualified_members:
            local_risk, local_hits = _risk(applicable, proved_lower, denominator, False)
            if local_hits:
                risk, hits, formal_denominator = local_risk, local_hits, denominator
        evidence_expiry = min((expiry for _, expiry in qualified_members), default=None)
        if evidence_expiry is not None and (hits or complete):
            expires_at = min(expires_at, evidence_expiry)
        proof = {}
        if hits and (risk_denominator is None or proved_lower != lower):
            proof = {
                "formal_lower_bound_cny": proved_lower,
                "formal_lower_bound_pct": _percent(proved_lower, formal_denominator),
                "risk_evidence_basis": ("QUALIFIED_HOLDINGS_AND_ETF_EVIDENCE" if risk_denominator is not None
                                        and indirect[issuer] else "QUALIFIED_DIRECT_HOLDINGS_ONLY"),
                "risk_evidence_expires_at": expires_at if evidence_expiry is None else min(expires_at, evidence_expiry),
            }
        repayment = _critical(proved_lower, formal_denominator, review.threshold, complete)
        direct_proof = {}
        if current_direct_evidence and members[issuer]:
            direct_proof["direct_risk_evidence"] = {
                "status": ("UNKNOWN" if not qualified_members else "QUALIFIED"
                           if len(qualified_members) == len(members[issuer]) else "PARTIAL"),
                "lower_bound_cny": proved_direct if qualified_members else None,
                "lower_bound_pct": _percent(proved_direct, denominator) if qualified_members else None,
                "qualified_members": len(qualified_members),
                "observed_members": len(members[issuer]),
                "expires_at": min(evidence_expiry, projection.valid_until) if qualified_members else None,
            }
        issuer_rows[issuer] = {
            "issuer_name": listing_names.get(issuer) or ISSUERS[issuer][0],
            "direct_cny": direct[issuer], "direct_pct": _percent(direct[issuer], denominator),
            "direct_members": members[issuer], "indirect_members": indirect_members[issuer],
            "indirect_known_cny": indirect[issuer],
            "indirect_known_pct": _percent(indirect[issuer], denominator),
            "known_lower_bound_cny": lower, "known_lower_bound_pct": _percent(lower, denominator),
            "proven_upper_bound_pct": _percent(lower, denominator) if complete else None,
            "risk_status": risk, "policy_hits": hits, "unknown_coverage": not complete,
            "repayment_threshold": repayment, **proof, **direct_proof,
        }
    btc_risk, btc_hits = _risk(btc_rules, btc_amount, risk_denominator, btc_complete)
    if scenario is not None:
        for details in issuer_rows.values():
            details["scenario_risk_status"] = details.pop("risk_status")
            details["scenario_policy_hits"] = details.pop("policy_hits")
            details["policy_hits"] = []
        btc_scenario = {"scenario_risk_status": btc_risk, "scenario_policy_hits": btc_hits} if scenario[2] else {}
        btc_hits = []
    else:
        btc_scenario = {}
    result = {
        "snapshot_id": view["snapshot_id"], "snapshot_sha256": projection.snapshot_sha256,
        "snapshot_at": view["captured_at"], "evaluated_at": at.isoformat(), "expires_at": expires_at,
        "policy_reference": reference.model_dump(), "issuer_mapping_version": VERSION,
        "classification_sha256": digest(classified_assets) if classified_assets is not None else None,
        "denominator_cny": denominator, "status": "CONDITIONAL_RISK" if denominator is None else "DIAGNOSTIC" if scenario is None else "SCENARIO_ONLY",
        "issues": sorted(coverage_issues | ({"DENOMINATOR_UNVERIFIED", *projection.policy_assets.issues}
                                            if denominator is None else set())),
        "unknown_coverage": not complete, "unresolved_principal_cny": unknown_cny if denominator is not None else None,
        "issuers": issuer_rows, "etfs": etfs,
        "btc": {"known_spot_cny": btc_amount, "known_lower_bound_pct": _percent(btc_amount, denominator),
                "risk_status": btc_risk if scenario is None else "SCENARIO_ONLY", "policy_hits": btc_hits,
                "unknown_coverage": not btc_complete or risk_denominator is None, **btc_scenario},
        "execution_authorized": False,
    }
    if scenario is not None:
        result["basis"] = "SCENARIO_ONLY"
        if scenario[1] is not None and not scenario[2]:
            for details in issuer_rows.values():
                details["illustrative_lower_bound_pct"] = _percent(details["known_lower_bound_cny"], scenario[1])
    if observations or observed_funds:
        result["etf_observation"] = project_observations(
            observations, at=at, snapshot_at=view["captured_at"], denominator=denominator,
            formal_issuers=issuer_rows, funds=observed_funds, listing_names=listing_names,
            scenario=scenario is not None, assumed_denominator=scenario[1] if scenario and not scenario[2] else None,
        )
    return result
