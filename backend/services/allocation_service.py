"""
资产配置模块 — 服务层

编排数据库查询 → 计算引擎 → 返回结果，不含 AI 逻辑。
"""

from __future__ import annotations

from typing import List, Optional

from app.allocation.calculator import (
    allocate_increment,
    build_allocation_snapshot,
    build_deviation_snapshot,
    calc_initial_allocation,
)
from app.allocation.classifier import classify_position
from app.allocation.defaults import get_default_targets
from app.allocation.discipline import auto_correct_violations, check_discipline
from app.allocation.types import (
    AllocAssetClass,
    AllocationResult,
    AllocationSnapshot,
    AssetTarget,
    CN_TO_ALLOC,
    DeviationSnapshot,
    DisciplineCheckResult,
)
from app.database import get_session
from app.models import Position


def get_snapshot(portfolio_id: int, *, snapshot_id=None) -> AllocationSnapshot:
    """获取当前配置快照"""
    from backend.services.investment_policy.runtime import current, bind
    pinned = current(portfolio_id)
    frozen = None
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS
    if snapshot_id and pinned.assets is None and pinned.denominator_basis == REGISTERED_LIQUID_ASSETS:
        frozen = _read_allocation_view(portfolio_id, snapshot_id=snapshot_id)
        pinned = _historical_policy_for_view(pinned, frozen)
    if pinned.mode != 'LEGACY':
        if snapshot_id and pinned.assets and pinned.assets.snapshot_id != snapshot_id:
            from backend.services.investment_policy.parser import PolicyError
            raise PolicyError('POLICY_SCOPE_MISMATCH')
        from backend.services.investment_policy.consumers import snapshot
        with bind(pinned):
            if pinned.mode == 'POLICY_ACTIVE' and pinned.assets is None:
                from backend.services.investment_policy.parser import PolicyError
                try:
                    with _assembled_policy_assets(portfolio_id, snapshot_id, frozen_view=frozen):
                        return snapshot(portfolio_id)
                except PolicyError as error:
                    if str(error) not in {'POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED',
                                          'POLICY_BUCKET_CLASSIFICATION_UNVERIFIED'}:
                        raise
                    estimate = read_allocation_estimate(portfolio_id, snapshot_id=snapshot_id)
                    if estimate is None:
                        raise
                    estimate['issues'] = sorted(set(estimate['issues']) | {str(error)}
                        | set(getattr(error, 'qualification', {}).get('issues', [])))
                    pinned.ensure_current()
                    from app.allocation.types import PolicyAllocationSnapshot
                    return PolicyAllocationSnapshot(snapshot_at=estimate['as_of'],
                        policy_allocation={
                            **estimate, 'policy_reference':pinned.context['policy_reference']})
            return snapshot(portfolio_id)
    with get_session() as session:
        positions = (
            session.query(Position)
            .filter(Position.portfolio_id == portfolio_id)
            .all()
        )
        return build_allocation_snapshot(positions, segment="投资")


def _read_allocation_view(portfolio_id, *, snapshot_id=None, database=None, contract=None, market_valuation=False):
    """Read one immutable or current stored inventory without reserving any sync."""
    from pathlib import Path
    import os
    import sqlite3
    from subprocess import TimeoutExpired
    from app import asset_views
    from app.database import DB_PATH
    from backend.services.asset_analysis import worker_call
    from backend.services.wealth_service import freeze_investable_scope

    database = database if database is not None else DB_PATH
    contract = contract if contract is not None else os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    try:
        if snapshot_id:
            view = asset_views.load_view(database, portfolio_id, snapshot_id, contract)
        else:
            copy_info, path = asset_views.create_frozen_copy(database, contract)
            try:
                args = {"internal":copy_info}
                if market_valuation and contract:
                    args["market_valuation"] = True
                view = worker_call(path, portfolio_id, "capture_asset_view", args, frozen=True)
                view["snapshot_id"] = "current-observation"
                freeze_investable_scope(view)
            finally:
                Path(path).unlink(missing_ok=True)
    except (OSError, TimeoutExpired):
        return None
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", None) not in {
            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY
        }:
            raise
        return None
    except ValueError as error:
        if str(error) not in asset_views.ERRORS and not str(error).startswith("SHARED_"):
            raise
        return None
    if view["portfolio_id"] != portfolio_id:
        return None
    return view


def read_allocation_estimate(portfolio_id, *, snapshot_id=None, database=None, contract=None):
    from backend.services.investment_policy.runtime import current
    session = current(portfolio_id)
    view = _read_allocation_view(portfolio_id, snapshot_id=snapshot_id, database=database, contract=contract,
                                 market_valuation=session.registered_assets)
    if view is None:
        return None
    return estimate_allocation(view, snapshot_id=snapshot_id, denominator_basis=session.denominator_basis)


def estimate_allocation(view, *, snapshot_id=None, registered=False, denominator_basis=None):
    """Read the active registered scope or preserve the old bounded subset."""
    from backend.services.investment_policy.contracts import REGISTERED_ASSETS, REGISTERED_DENOMINATORS, digest

    if registered or denominator_basis in REGISTERED_DENOMINATORS:
        from backend.services.investable_assets import project_investable_assets
        denominator_basis = denominator_basis or REGISTERED_ASSETS
        from app.asset_views import now
        projection = project_investable_assets(view, portfolio_id=view["portfolio_id"], snapshot_id=view["snapshot_id"],
            snapshot_sha256=digest(view), at=now(), denominator_basis=denominator_basis)
        _, amounts, unclassified = _classified_amounts(view, projection, registered=True)
        denominator = projection.policy_assets.denominator_cny
        subtotal = sum(amounts.values()) + unclassified
        if not subtotal:
            return None
        return dict(status="AVAILABLE" if denominator is not None else "PARTIAL", scope=denominator_basis,
            snapshot_id=snapshot_id, snapshot_sha256=projection.snapshot_sha256, as_of=view["captured_at"],
            observed_subtotal_cny=str(subtotal), denominator_cny=str(denominator) if denominator is not None else None,
            denominator_qualified=denominator is not None, unclassified_amount_cny=str(unclassified),
            by_class={key:dict(amount=float(value), ratio=float(value / subtotal)) for key,value in amounts.items()},
            issues=projection.policy_assets.issues, risk_status="UNKNOWN", execution_authorized=False)

    from collections import Counter
    from decimal import Decimal
    from app.asset_views import VIEW_TTL, _source_current, now
    from backend.services.instruments.classification import CLASSIFICATION_VERSION, ECONOMIC_CLASS_TO_CN
    from backend.services.investable_assets import ACCOUNT_INVENTORY_MAX_AGE, _amount
    from backend.services.investment_policy.contracts import digest
    from backend.services.wealth_service import PENSION_SECURITY_ITEM_TYPES

    quality = view["data_quality"]
    accounts = quality.get("investable_accounts", quality.get("accounts", []))
    at = now()
    issues = set(quality.get("issues") or []) - {"STALE_ACCOUNT_SYNC", "STALE_ANALYSIS_VIEW",
                                               "MANUAL_VALUE_STALE", "MANUAL_CONFIRMATION_STALE"}
    if not _source_current(view["captured_at"], at, VIEW_TTL):
        issues.add("ANALYSIS_CONTEXT_EXPIRED")
    if any(not _source_current(row.get("account_synced_at"), at, ACCOUNT_INVENTORY_MAX_AGE)
           for row in accounts):
        issues.add("STALE_ACCOUNT_SYNC")
    owner = quality.get("investable_owner_evidence", {})
    scope = quality.get("investable_scope_evidence", {})
    if scope.get("portfolio_id") != view["portfolio_id"] or scope.get("snapshot_id") != view["snapshot_id"]:
        scope = {}
    dispositions = scope.get("dispositions", {})
    linked_pensions = {ref for links in scope.get("pension_links", {}).values() for ref in links}
    rows = [(f'position:{row["id"]}', row) for row in
            quality.get("investable_security_inputs", quality.get("security_inputs", []))]
    rows += [(f'wealth:{row["id"]}', row) for row in view["views"]["get_manual_wealth_items"]["items"]
             if row.get("kind") == "asset"]
    identities = Counter(ref for ref, _ in rows)
    holdings = Counter((row.get("account_ref"), row.get("symbol")) for ref, row in rows
                       if ref.startswith("position:") and row.get("account_ref") and row.get("symbol"))
    conflicted_accounts = {account.get("account_ref") for account in accounts
                           if account.get("publication_status") == "diverged" or account.get("fill_sync_pending")}
    unpriced = {(account.get("account_ref"), item.get("symbol"))
                for account in accounts
                for item in account.get("unvalued_assets") or []}
    amounts = Counter()
    omitted = Counter()
    valued_from_market = 0
    for ref, row in rows:
        position = ref.startswith("position:")
        if position and row.get("account_ref") in conflicted_accounts:
            omitted["ACCOUNT_DATA_CONFLICT"] += 1
            continue
        disposition = dispositions.get(ref)
        holding = (row.get("account_ref"), row.get("symbol"))
        if identities[ref] != 1 or (position and holdings[holding] > 1):
            omitted["IDENTITY_DUPLICATE"] += 1
            continue
        if disposition and disposition.get("state") == "EXCLUDED" and disposition.get("evidence_refs"):
            omitted["OWNER_EXCLUDED"] += 1
            continue
        assigned = (disposition and disposition.get("state") == "INCLUDED"
                    and disposition.get("reason") == "FREE_INVESTMENT" and disposition.get("evidence_refs"))
        # Without purpose evidence only clearly classified, broker-held investment
        # securities enter the observed subset. Cash and manual rows are ambiguous.
        observed = (disposition is None and position and row.get("broker") and row.get("account_ref")
                    and row.get("segment") == "投资" and row.get("vehicle_type") not in {None, "CASH"})
        if (not (assigned or observed) or row.get("already_investment_accounted")
                or ref in linked_pensions or row.get("item_type") in PENSION_SECURITY_ITEM_TYPES
                or (position and (not holding[0] or not holding[1]))):
            omitted["PURPOSE_OR_DEDUP_UNVERIFIED"] += 1
            continue
        if position:
            verified = (row.get("classification_version") == CLASSIFICATION_VERSION
                        and row.get("classification_source")
                        and row.get("classification_verification_status") in {"VERIFIED", "EXPLICIT", "DETERMINISTIC"})
            economic = row.get("economic_asset_class") if verified else None
        elif row.get("item_type") == "bank_cash":
            economic = "CASH"
        else:
            economic = owner.get("manual_classes", {}).get(ref, {}).get("economic_asset_class")
        category = CN_TO_ALLOC.get(ECONOMIC_CLASS_TO_CN.get(economic))
        amount = _amount(row.get("market_value_cny") if position else row.get("current_value"))
        if amount is None or not row.get("currency") or (position and holding in unpriced):
            omitted["AMOUNT_UNVERIFIED"] += 1
            continue
        if not category:
            omitted["CLASSIFICATION_UNVERIFIED"] += 1
            continue
        if position:
            reference = row.get("market_valuation") or {}
            reference_amount = _amount(reference.get("reference_value_cny"))
            if reference_amount is not None:
                amount = reference_amount
                valued_from_market += 1
        amounts[category.value] += amount
    total = sum(amounts.values(), Decimal(0))
    if total <= 0:
        return None
    return {
        "status": "PARTIAL", "scope": "OBSERVED_INVESTMENT_SUBSET",
        "snapshot_id": snapshot_id, "snapshot_sha256": digest(view) if snapshot_id else None,
        "as_of": view["captured_at"], "observed_subtotal_cny": str(total), "denominator_cny": None,
        "denominator_qualified": False, "risk_status": "UNKNOWN", "execution_authorized": False,
        "by_class": {key: {"amount": float(amount), "ratio": float(amount / total)}
                     for key, amount in sorted(amounts.items())},
        "omitted_rows_by_reason": dict(omitted), "candidate_rows": len(rows),
        "market_reference_rows": valued_from_market,
        "manual_baseline_confirmed_on": owner.get("manual_baseline_confirmed_on"),
        "source_observations": [{key: account.get(key) for key in ("broker", "last_attempt_status",
            "last_good_run_id", "account_synced_at", "positions_as_of", "cash_as_of", "price_as_of")}
            for account in accounts],
        "issues": sorted(issues | {"SUBSET_ESTIMATE_NOT_FULL_COVERAGE",
                  "STORED_AMOUNTS_MAY_BE_STALE", "FORMAL_DENOMINATOR_AND_RISK_UNVERIFIED"}),
    }


def _classified_amounts(view, projection, *, registered, reject=None):
    from decimal import Decimal
    from app.allocation.types import CN_TO_ALLOC
    from backend.services.instruments.classification import ECONOMIC_CLASS_TO_CN, CLASSIFICATION_VERSION
    quality = view["data_quality"]
    rows = {f'position:{r["id"]}':r for r in quality.get("investable_security_inputs", quality.get("security_inputs", []))}
    rows.update({f'wealth:{r["id"]}':r for r in view["views"]["get_manual_wealth_items"]["items"]})
    manual_classes = quality.get("investable_owner_evidence", {}).get("manual_classes", {})
    classes = {str(k):CN_TO_ALLOC[v].value for k,v in ECONOMIC_CLASS_TO_CN.items() if v in CN_TO_ALLOC}
    amounts = {key:Decimal(0) for key in ("cash", "fixed", "equity", "alt", "deriv")}
    unclassified = Decimal(0)
    included = []
    for item in projection.assets:
        if item.state != "INCLUDED":
            continue
        row = rows[item.source_ref]
        if item.source_ref.startswith("position:"):
            verified = (row.get("classification_verification_status") in {"VERIFIED","EXPLICIT","DETERMINISTIC"}
                        and isinstance(row.get("classification_source"), str) and row["classification_source"].strip()
                        and row.get("classification_version") == CLASSIFICATION_VERSION)
            economic = row.get("economic_asset_class") if verified else None
            refs = [row["classification_source"]] if verified else []
        elif row.get("item_type") == "bank_cash" or registered and row.get("item_type") == "time_deposit":
            economic, refs = "CASH", [f'wealth:{row["item_type"]}']
        else:
            evidence = manual_classes.get(item.source_ref, {})
            refs = evidence.get("evidence_refs") or []
            economic = evidence.get("economic_asset_class") if refs else None
        key = classes.get(economic)
        if key:
            amounts[key] += item.amount_cny
        elif registered:
            unclassified += item.amount_cny
        else:
            reject("POLICY_BUCKET_CLASSIFICATION_UNVERIFIED", [f"{item.source_ref}:CLASSIFICATION_UNVERIFIED"])
        included.append((item, row, economic, refs))
    return included, amounts, unclassified


def _assembled_policy_assets(portfolio_id, snapshot_id=None, *, frozen_view=None, evaluation_at=None,
                             etf_inputs=None, strategic=True):
    """Server-owned read only: pin policy, original stored U1 bytes and A-min.

    Never call prepare, live Portfolio, FX providers or broker synchronization.
    API arguments select an existing ID; they cannot provide assets/evidence.
    """
    from contextlib import contextmanager
    from decimal import Decimal
    from datetime import timedelta
    import os
    import sqlite3
    from app import asset_views
    from app.database import DB_PATH
    from backend.services.investable_assets import project_investable_assets
    from backend.services.investment_policy.contracts import digest, MetricEvidence, parse_snapshot
    from backend.services.investment_policy.allocation_hierarchy import build_hierarchy, formal_strategic_review
    from backend.services.investment_policy.concentration_adapter import allocation_concentration
    from backend.services.investment_policy.runtime import current, bind, assets_qualified
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.store import clock, utc_now

    @contextmanager
    def assembled():
        pinned = current(portfolio_id)
        pinned.ensure_current()
        policy_snapshot = parse_snapshot(pinned.context["snapshot"])
        registered = pinned.registered_assets
        try:
            contract = os.environ.get('WEALTHPILOT_SQLITE_CONTRACT')
            view = frozen_view if frozen_view is not None else (
                asset_views.load_view(DB_PATH, portfolio_id, snapshot_id, contract) if snapshot_id
                else _read_allocation_view(portfolio_id, database=DB_PATH, contract=contract, market_valuation=True) if registered
                else asset_views.latest_view(DB_PATH, portfolio_id, contract))
            if view is None:
                raise ValueError("ASSET_VIEW_NOT_FOUND")
        except (OSError, ValueError) as exc:
            if (isinstance(exc, ValueError) and str(exc) not in asset_views.ERRORS
                    and not str(exc).startswith('SHARED_')):
                raise
            raise PolicyError('POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED') from None
        except sqlite3.OperationalError as exc:
            if (getattr(exc, 'sqlite_errorcode', None) not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                    sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY}
                    and str(exc) not in {'no such table: wealth_snapshots', 'no such column: payload_json',
                        'no such column: analysis_request_id', 'no such column: portfolio_id'}):
                raise
            raise PolicyError('POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED') from None
        def reject(code, issues):
            error = PolicyError(code)
            error.qualification = {'status':'UNKNOWN', 'snapshot_id':view['snapshot_id'],
                'snapshot_sha256':digest(view), 'issues':issues, 'execution_authorized':False}
            if (frozen_view is None and os.environ.get("WEALTHPILOT_ETF_RELEASE_DIRECTORY")
                    and timedelta(0) <= clock(utc_now()) - clock(view["captured_at"]) < timedelta(minutes=5)):
                research = _conditional_concentration(portfolio_id, view, pinned, code)
                if "etf_observation" in research:
                    error.qualification["concentration"] = research
            raise error
        evaluated_at = evaluation_at or clock(utc_now())
        owner = view['data_quality'].get('investable_owner_evidence', {})
        from backend.services.wealth_service import owner_confirmation_expiry
        owner_until = owner_confirmation_expiry(owner, strategic=strategic) if owner and not registered else None
        owner_issue = ('INVESTABLE_OWNER_EVIDENCE_MISSING' if not owner else
                       'INVESTABLE_OWNER_EVIDENCE_EXPIRED' if owner_until and owner_until < evaluated_at else None)
        if owner_issue and not registered:
            reject('POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED',
                ['INVESTABLE_OWNER_EVIDENCE_UNAVAILABLE_OR_EXPIRED', owner_issue,
                 *[i for i in view['data_quality'].get('issues', []) if i.startswith('INVESTABLE_')]])
        projection = project_investable_assets(view, portfolio_id=portfolio_id,
            snapshot_id=view['snapshot_id'], snapshot_sha256=digest(view), at=evaluated_at, strategic=strategic,
            denominator_basis=policy_snapshot.allocation.denominator)
        # A new request-local session; never mutate a caller's pinned assets.
        session = pinned.with_assets(projection.policy_assets)
        if session.context.get('policy_reference') != pinned.context.get('policy_reference'):
            raise PolicyError('POLICY_VERSION_CONFLICT')
        if projection.valid_until is None:
            reject('POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED', projection.policy_assets.issues)
        session.allocation_source = {'snapshot_id':view['snapshot_id'], 'snapshot_sha256':digest(view),
            'as_of':view['captured_at'], 'evaluated_at':projection.evaluated_at,
            'expires_at':min(projection.valid_until, owner_until or projection.valid_until).isoformat(),
            'owner_evidence_sha256':view['data_quality'].get('investable_owner_evidence', {}).get('sha256'),
            'issues':projection.policy_assets.issues}
        if registered:
            session.allocation_source.update(denominator_basis=projection.policy_assets.denominator_basis,
                known_registered_assets_cny=str(projection.known_registered_assets_cny),
                recorded_liabilities_cny=str(projection.liabilities_cny) if projection.liabilities_cny is not None else None,
                negative_cash_liability_cny=str(projection.negative_cash_liability_cny))
        if not assets_qualified(session, complete=True):
            reject('POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED', projection.policy_assets.issues)
        included, amounts, unclassified = _classified_amounts(view, projection, registered=registered, reject=reject)
        denominator = projection.policy_assets.denominator_cny
        if sum(amounts.values()) + unclassified != denominator:
            raise PolicyError("POLICY_ASSET_WEIGHTS_NOT_CLOSED")
        weights = {k:v/denominator for k,v in amounts.items()}
        if not unclassified:
            # Only division residue may be assigned to the largest class.
            weights[max(amounts, key=amounts.get)] += Decimal(1)-sum(weights.values())
        session.assets = session.assets.model_copy(update={"major_class_weights": {
            key:MetricEvidence(value=value, complete=not unclassified, fresh=True, identity_verified=True,
                denominator_qualified=True, as_of=view["captured_at"]) for key,value in weights.items()}})
        session.allocation_amounts = amounts
        if registered:
            session.allocation_source["unclassified_amount_cny"] = str(unclassified)
        context = session.consumer("allocation")
        q = view["data_quality"]
        coverage = q.get("investable_scope_evidence", {}).get("coverage", {})
        session.allocation_hierarchy = build_hierarchy(policy_snapshot,
            denominator=denominator, included=included, coverage=coverage)
        session.allocation_hierarchy["strategic_review"] = formal_strategic_review(
            policy_snapshot, session.allocation_hierarchy, policy_context=context,
            portfolio_id=portfolio_id, snapshot_sha256=projection.snapshot_sha256, denominator=denominator)
        session.allocation_concentration = allocation_concentration(view, projection=projection, session=session,
            at=evaluated_at, classified_assets=session.allocation_hierarchy['classified_assets'], etf_inputs=etf_inputs)
        with bind(session):
            session.ensure_current()
            yield session
            session.ensure_current()
    return assembled()


def _historical_policy_for_view(session, view, expected_bundle_sha=None):
    """Reopen the verified bundle that was active at the server-owned view time."""
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.runtime import PolicySession, resolve

    reference = session.context.get("policy_reference") or {}
    if expected_bundle_sha and reference.get("bundle_sha256") == expected_bundle_sha:
        return session
    basis = session.context.get("snapshot", {}).get("allocation", {}).get("denominator")
    if basis != REGISTERED_LIQUID_ASSETS:
        if expected_bundle_sha:
            raise PolicyError("POLICY_VERSION_CONFLICT")
        return session
    if not view:
        raise PolicyError("POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED")
    at = view["captured_at"]
    if not expected_bundle_sha:
        resolved = resolve(session.portfolio_id, as_of=at).get("policy_reference") or {}
        expected_bundle_sha = resolved.get("bundle_sha256")
    if expected_bundle_sha:
        historical = PolicySession(session.portfolio_id, historical_at=at,
                                   expected_bundle_sha=expected_bundle_sha)
        if historical.mode == "POLICY_ACTIVE":
            return historical
    raise PolicyError("POLICY_VERSION_CONFLICT")


def read_frozen_concentration(database, portfolio_id, snapshot_id, contract=None, *, expected_policy=None,
                              include_policy_context=False):
    from app.asset_views import load_view
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.runtime import bind, context, current

    session = current(portfolio_id)
    view = load_view(database, portfolio_id, snapshot_id, contract)
    try:
        session = _historical_policy_for_view(session, view, (expected_policy or {}).get("bundle_sha256"))
        if expected_policy is not None and session.context.get("policy_reference") != expected_policy:
            raise PolicyError("POLICY_VERSION_CONFLICT")
    except PolicyError:
        unknown = {"status": "UNKNOWN", "issues": ["POLICY_VERSION_CONFLICT"], "execution_authorized": False}
        return {"concentration": unknown, "policy_reference": None} if include_policy_context else unknown
    with bind(session):
        result = project_frozen_concentration(portfolio_id, view)
        if include_policy_context:
            return {**context(portfolio_id, consumer="mcp", view="risk"), "concentration": result}
        return result


def read_risk_context(database, portfolio_id, contract=None, *, consumer="mcp", symbol=None):
    """Project risk from the same current registered inventory as Allocation."""
    from backend.services.investment_policy.concentration_adapter import project_issuer_policy_hits
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.runtime import bind, context, current
    from backend.services.investment_policy.store import utc_now

    pinned = current(portfolio_id)
    with bind(pinned):
        if not pinned.registered_assets:
            return context(portfolio_id, consumer=consumer, view="risk", symbol=symbol)
        view = _read_allocation_view(portfolio_id, database=database, contract=contract, market_valuation=True)
        if view is not None and pinned.mode == "POLICY_ACTIVE":
            try:
                with _assembled_policy_assets(portfolio_id, view["snapshot_id"], frozen_view=view, strategic=False) as assembled:
                    result = context(portfolio_id, consumer=consumer, view="risk", symbol=symbol)
                    result["concentration"] = assembled.allocation_concentration
                    if symbol is None:
                        project_issuer_policy_hits(result, assembled.allocation_source, at=utc_now())
                    return result
            except PolicyError as error:
                reason = str(error)
                if reason not in {"POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED", "POLICY_BUCKET_CLASSIFICATION_UNVERIFIED"}:
                    raise
            result = context(portfolio_id, consumer=consumer, view="risk", symbol=symbol)
            # The inventory exists, even when it cannot qualify a formal denominator.
            diagnostic = result["risk_diagnostic"]
            diagnostic["asset_issues"] = [reason if issue == "REGISTERED_INVENTORY_VIEW_UNAVAILABLE" else issue
                                          for issue in diagnostic.get("asset_issues", [])]
            result["concentration"] = _conditional_concentration(portfolio_id, view, pinned, reason)
            return result
        result = context(portfolio_id, consumer=consumer, view="risk", symbol=symbol)
        if view is None:
            result["concentration"] = {"status": "UNKNOWN", "issues": ["REGISTERED_INVENTORY_VIEW_UNAVAILABLE"],
                                       "execution_authorized": False}
        return result


def project_frozen_concentration(portfolio_id, view):
    """Original Allocation qualification for an explicitly selected server-owned U1 view."""
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.runtime import current

    session = current(portfolio_id)
    session.ensure_current()
    if session.mode != 'POLICY_ACTIVE':
        return {"status": "UNKNOWN", "issues": ["POLICY_CONTEXT_UNAVAILABLE"], "execution_authorized": False}
    try:
        with _assembled_policy_assets(portfolio_id, view["snapshot_id"], frozen_view=view) as assembled:
            return assembled.allocation_concentration
    except PolicyError as error:
        reason = str(error)
        if reason not in {"POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED", "POLICY_BUCKET_CLASSIFICATION_UNVERIFIED"}:
            raise
    return _conditional_concentration(portfolio_id, view, session, reason)


def _conditional_concentration(portfolio_id, view, session, reason, *, at=None, etf_inputs=None):
    from backend.services.investable_assets import project_investable_assets
    from backend.services.investment_policy.concentration_adapter import allocation_concentration
    from backend.services.investment_policy.contracts import digest
    from backend.services.investment_policy.store import clock, utc_now

    at = at or clock(utc_now())
    projection = project_investable_assets(view, portfolio_id=portfolio_id, snapshot_id=view["snapshot_id"],
                                            snapshot_sha256=digest(view), at=at,
        denominator_basis=session.context.get("snapshot", {}).get("allocation", {}).get("denominator", "QUALIFIED_INVESTABLE_ASSETS"))
    # A failed Allocation qualification cannot be promoted by the research view.
    projection = projection.model_copy(update={"status": "UNKNOWN"})
    result = allocation_concentration(view, projection=projection, session=session,
                                      at=at, classified_assets=None, etf_inputs=etf_inputs)
    result["issues"] = sorted(set(result["issues"]) | {reason, "DENOMINATOR_UNVERIFIED"})
    result["assumptions"] = ["EXISTING_FROZEN_SOURCE_ONLY", "NO_QUALIFIED_DENOMINATOR",
                             "OBSERVED_AMOUNTS_DO_NOT_PROVE_PORTFOLIO_RISK"]
    session.ensure_current()
    return result


def get_targets() -> List[AssetTarget]:
    """
    获取目标区间。
    V1: 返回固定的默认目标（稳健偏进取）。
    后续迭代时可根据用户画像动态生成。
    """
    from backend.services.investment_policy.runtime import current
    if current().mode != 'LEGACY':
        from backend.services.investment_policy.consumers import targets
        return targets()
    return get_default_targets()


def get_deviation(portfolio_id: int) -> DeviationSnapshot:
    """获取偏离度快照"""
    from backend.services.investment_policy.runtime import current
    if current(portfolio_id).mode != 'LEGACY':
        from backend.services.investment_policy.consumers import deviation
        return deviation(portfolio_id)
    snapshot = get_snapshot(portfolio_id)
    targets = get_targets()
    return build_deviation_snapshot(snapshot, targets)


def compute_increment_plan(
    portfolio_id: int,
    increment_amount: float,
    user_requested_deriv: bool = False,
) -> AllocationResult:
    """
    计算增量分配方案。
    含纪律校验 + block 级自动修正。
    """
    from backend.services.investment_policy.runtime import current
    if current(portfolio_id).mode != 'LEGACY':
        from backend.services.investment_policy.consumers import conditional_plan
        return conditional_plan(increment_amount,portfolio_id)
    snapshot = get_snapshot(portfolio_id)
    targets = get_targets()

    result = allocate_increment(
        new_money=increment_amount,
        current=snapshot,
        targets=targets,
        user_requested_deriv=user_requested_deriv,
    )

    # 纪律校验
    check = check_discipline(result.allocations, snapshot, targets)

    if not check.passed:
        # block 级违规自动修正
        corrected = auto_correct_violations(result.allocations, snapshot, targets)
        # 用修正后的分配重建 plan_items
        from app.allocation.calculator import round_allocation, _build_result
        result = _build_result(corrected, increment_amount, snapshot, targets)
        # 重新校验
        check = check_discipline(result.allocations, snapshot, targets)

    result.discipline_check = check
    return result


def compute_initial_plan(
    total_amount: float,
) -> AllocationResult:
    """
    计算初始配置方案（从零开始）。
    货币类默认只分配到下限。
    """
    from backend.services.investment_policy.runtime import current
    if current().mode != 'LEGACY':
        from backend.services.investment_policy.consumers import conditional_plan
        return conditional_plan(total_amount)
    targets = get_targets()
    result = calc_initial_allocation(total_amount, targets)

    # 构建空快照用于纪律校验
    empty_snapshot = AllocationSnapshot(total_investable_assets=0)
    check = check_discipline(result.allocations, empty_snapshot, targets)
    result.discipline_check = check
    return result


def run_discipline_check(
    portfolio_id: int,
    proposed_allocations: dict,
) -> DisciplineCheckResult:
    """对任意拟议分配执行纪律校验"""
    from backend.services.investment_policy.runtime import current, diagnose
    if current(portfolio_id).mode != 'LEGACY':
        diagnose(portfolio_id)
        return DisciplineCheckResult(passed=False, violations=[])
    snapshot = get_snapshot(portfolio_id)
    targets = get_targets()
    return check_discipline(proposed_allocations, snapshot, targets)


def classify_asset(
    holding_id: int,
    asset_class: str,
) -> bool:
    """
    手动归类：更新持仓的 asset_class 字段。
    asset_class 传入英文值（如 'equity'），转换为中文存储。
    """
    from app.allocation.types import ALLOC_TO_CN
    from backend.services.instruments.classification import (
        AssetClassificationEvidence,
        business_position_classification_fields,
        classify_instrument,
    )
    cn_class = ALLOC_TO_CN.get(AllocAssetClass(asset_class))
    if not cn_class:
        return False

    with get_session() as session:
        pos = session.query(Position).filter(Position.id == holding_id).first()
        if not pos:
            return False
        evidence = AssetClassificationEvidence(
            broker="manual_ui",
            broker_security_type=getattr(pos, "broker_security_type", None),
            vehicle_type_hint=getattr(pos, "vehicle_type", None),
            explicit_economic_asset_class=cn_class,
            explicit_source="USER_EXPLICIT_UI",
            long_name=pos.name,
            currency=pos.currency,
        )
        fields = business_position_classification_fields(
            classify_instrument(evidence), evidence=evidence
        )
        for field, value in fields.items():
            setattr(pos, field, value)
        session.commit()
        return True


def get_unclassified_holdings(portfolio_id: int) -> list:
    """获取未分类持仓列表"""
    from backend.services.instruments.classification import economic_asset_class_cn

    with get_session() as session:
        positions = (
            session.query(Position)
            .filter(Position.portfolio_id == portfolio_id)
            .all()
        )
        unclassified = []
        for pos in positions:
            if getattr(pos, "segment", "投资") != "投资":
                continue
            canonical_label = economic_asset_class_cn(pos)
            ac = classify_position(canonical_label, pos.name)
            if ac == AllocAssetClass.UNCLASSIFIED:
                unclassified.append({
                    "id": pos.id,
                    "name": pos.name,
                    "ticker": pos.ticker,
                    "platform": pos.platform,
                    "asset_class": canonical_label,
                    "market_value_cny": pos.market_value_cny,
                })
        return unclassified


def simulate_exit_scenario(asset_view, legs, *, amount_qualified=False, target=None):
    """4.2 static scenario on existing U1 inputs; never persists positions or orders."""
    from backend.services.allocation_scenarios import simulate
    return simulate(asset_view,legs,amount_qualified=amount_qualified,target=target)


def read_frozen_transition(database, portfolio_id, request, contract=None):
    """Simulate on one current inventory by default, with strict explicit U1 compatibility."""
    from app.asset_views import load_view
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.runtime import current
    from backend.services.investment_thesis.portfolio_sources import project_portfolio_sources
    from backend.services.investment_thesis.transition_receipts import remember

    session = current(portfolio_id)
    if request.snapshot_id:
        view = load_view(database, portfolio_id, request.snapshot_id, contract)
        historical = _historical_policy_for_view(session, view, request.policy_bundle_sha256)
        return project_frozen_transition(portfolio_id, view, request, session=historical)
    session.ensure_current()
    if not session.registered_assets:
        raise PolicyError("POLICY_CONTEXT_UNAVAILABLE")
    view = _read_allocation_view(portfolio_id, database=database, contract=contract, market_valuation=True)
    if view is None:
        raise PolicyError("REGISTERED_INVENTORY_VIEW_UNAVAILABLE")
    source = project_portfolio_sources(portfolio_id, view, request, session, include_conditional=True, governance=False)
    scenario = source["scenario"]
    return {**{key: value for key, value in scenario.items() if key != "evidence_archive"},
            "analysis_ref": remember(source), "source_mode": "CURRENT"}


def _research_sale_identity(row, currency, economic, policy):
    """Admit a verified, source-consistent listing, independently of its budget bucket."""
    from backend.services.investment_policy.allocation_hierarchy import DIRECT_VEHICLES
    from backend.services.instruments.issuers import extended_common_issuer
    from backend.utils.symbol import parse_symbol, position_security_identity

    vehicle = row.get("vehicle_type")
    if not ((economic == "EQUITY" and vehicle in DIRECT_VEHICLES)
            or (economic in {"EQUITY", "FIXED_INCOME", "COMMODITY"} and vehicle == "ETF")):
        return False
    symbol, security_currency = position_security_identity(row.get("symbol"), row.get("broker"),
                                                           row.get("broker_security_type"), currency)
    try:
        ticker, market = parse_symbol(symbol)
    except (TypeError, ValueError, AttributeError):
        return False
    if (symbol != f"{ticker}:{market}" or not currency
            or row.get("security_symbol") not in (None, symbol)
            or row.get("security_currency") not in (None, security_currency)):
        return False
    listings = getattr(policy, "listings", {})
    if symbol in listings and extended_common_issuer(row, listings) is None:
        return False
    listing = getattr(policy, "etf_listings", {}).get(symbol)
    return listing is None or (row.get("cusip") in (None, listing.cusip) and row.get("isin") in (None, listing.isin))


def project_frozen_transition(portfolio_id, view, request, *, session, at=None, freeze_evidence=False, etf_inputs=None):
    from datetime import timedelta
    from decimal import Decimal, localcontext
    from pydantic import TypeAdapter, ValidationError

    from backend.services.allocation_scenarios import CashLot, ScenarioHolding, TransitionRejected, simulate_transition
    from backend.services.instruments.etf_listings import US_EQUITY_ETF_SOURCES, owner_etf_listings
    from backend.services.instruments.issuers import IDENTITIES, ISSUERS
    from backend.services.instruments.verified_classifications import RESEARCH_GOLD_LISTINGS
    from backend.services.execution_batch.trusted_instruments import TRUSTED_INSTRUMENTS
    from backend.services.investable_assets import ScopeEvidence, _amount, manual_quality_issues, _source_current, project_investable_assets
    from backend.services.investment_policy.allocation_hierarchy import _identity, build_hierarchy, formal_strategic_review
    from backend.services.investment_policy.concentration import analyze_scenario_concentration, _canonical, _pinned_policy
    from backend.services.investment_policy.concentration_adapter import _read_etf_evidence
    from backend.services.investment_policy.contracts import digest
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.store import clock, utc_now

    at = at or clock(utc_now())
    session.ensure_current()
    reference, policy = _pinned_policy(session, portfolio_id, at)
    from backend.services.investment_policy.contracts import REGISTERED_DENOMINATORS
    registered = policy.allocation.denominator in REGISTERED_DENOMINATORS
    if request.policy_bundle_sha256 != reference.bundle_sha256:
        raise PolicyError("POLICY_VERSION_CONFLICT")
    if request.snapshot_id != view["snapshot_id"] or request.snapshot_sha256 != digest(view):
        raise TransitionRejected("SCENARIO_SNAPSHOT_BINDING_MISMATCH")
    projection = project_investable_assets(view, portfolio_id=portfolio_id, snapshot_id=request.snapshot_id,
                                            snapshot_sha256=request.snapshot_sha256, at=at, denominator_basis=policy.allocation.denominator)
    quality = view["data_quality"]
    owner = quality.get("investable_owner_evidence")
    denominator = projection.policy_assets.denominator_cny
    from backend.services.wealth_service import owner_confirmation_expiry
    if not registered and (not owner or not clock(owner['confirmed_at']) <= clock(view["captured_at"]) <= at
            <= min(owner_confirmation_expiry(owner, strategic=False),
                   clock(view["captured_at"]) + timedelta(minutes=5))):
        denominator = None
    if denominator is not None and (request.assumed_amounts_cny or request.assumed_loan_principal_cny
                                    or request.assumed_fx_to_cny):
        raise TransitionRejected("SCENARIO_ASSUMPTIONS_REQUIRE_UNQUALIFIED_BASELINE")

    positions = {f"position:{row['id']}": row for row in
                 quality.get("investable_security_inputs", quality.get("security_inputs", []))}
    manual = {f"wealth:{row['id']}": row for row in view["views"]["get_manual_wealth_items"]["items"]}
    account_rows = {row["account_ref"]: row for row in quality.get("investable_accounts", quality.get("accounts", []))}
    accounts = {ref for ref, account in account_rows.items()
                if account.get("publication_status") == "matched" and account.get("last_attempt_status") == "success"
                and account.get("complete") is True and not account.get("fill_sync_pending")
                and _source_current(account.get("account_synced_at"), at)}
    current_research = registered and view["snapshot_id"] == "current-observation"
    research_sales = {} if current_research else None
    research_accounts = set()
    position_counts = {}
    if current_research:
        from collections import Counter

        position_counts = Counter((row.get("account_ref"), row.get("symbol") or row.get("ticker"))
                                  for row in positions.values())
        account_counts = Counter(row["account_ref"] for row in
                                 quality.get("investable_accounts", quality.get("accounts", [])))
        for ref, account in account_rows.items():
            try:
                published_at = clock(account.get("account_synced_at"))
            except (ValueError, TypeError):
                continue
            # Keep publication and scope evidence. Neither age nor the latest
            # attempted refresh makes a last-good position an available balance.
            if (account_counts[ref] == 1 and account.get("last_good_run_id") and published_at <= at
                    and account.get("publication_status") == "matched"
                    and account.get("complete") is True and not account.get("fill_sync_pending")):
                research_accounts.add(ref)
    elif denominator is None:
        # Preserve the original historical research-assumption contract.
        accounts = set(account_rows)
    coverage = {domain: {"evidence_refs": [], "asset_refs": []} for domain in ("accounts", "gold", "btc")}
    try:
        scope = ScopeEvidence.model_validate(quality.get("investable_scope_evidence"))
    except ValidationError:
        scope = None
    if scope is not None:
        coverage.update(scope.model_dump(mode="json")["coverage"])
    rates = {"CNY": Decimal(1)}
    fx_candidates = {}
    for item in projection.assets:
        row = positions.get(item.source_ref)
        if item.state != "INCLUDED" or not row:
            continue
        currency = row.get("original_currency") or row.get("currency")
        rate = _amount(row.get("fx_rate_to_cny"))
        if currency and currency != "CNY" and rate:
            fx_candidates.setdefault(currency, set()).add(rate)
    rates.update({currency: next(iter(values)) for currency, values in fx_candidates.items() if len(values) == 1})
    for currency, assumption in request.assumed_fx_to_cny.items():
        if currency in rates and rates[currency] != assumption:
            raise TransitionRejected("SCENARIO_ASSUMED_FX_CONFLICT")
        rates[currency] = assumption

    holdings, cash, cash_sources, loans = {}, {}, {}, {}
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS
    investment_accounts = {} if policy.allocation.denominator == REGISTERED_LIQUID_ASSETS else None
    if investment_accounts is not None:
        for item in projection.assets:
            row = positions.get(item.source_ref)
            account = row.get("account_ref") if row else None
            if account and item.state == "INCLUDED":
                investment_accounts[account] = True
            elif account and item.state == "EXCLUDED" and item.reason == "RESTRICTED":
                investment_accounts.setdefault(account, False)
    manual_classes = (owner or {}).get("manual_classes", {})
    def currency_unverified_reserve(row):
        return (row.get("currency") != "CNY" or manual_quality_issues(row)
                or not row.get("effective_included_in_net_worth", row.get("included_in_net_worth")))

    assumed_refs = set(request.assumed_amounts_cny)
    denomination_current = timedelta(0) <= at - clock(view["captured_at"]) <= timedelta(minutes=5)
    with localcontext() as arithmetic:
        arithmetic.prec = 60
        for item in projection.assets:
            ref = item.source_ref
            assumed = ref in assumed_refs
            if assumed and (item.state != "UNKNOWN" or ref not in positions):
                raise TransitionRejected("SCENARIO_ASSUMED_ASSET_NOT_UNCLASSIFIED_POSITION")
            assumed_refs.discard(ref)
            row = positions.get(ref) or manual[ref]
            included = item.state == "INCLUDED" or assumed
            is_manual_cash = ref in manual and row.get("item_type") == "bank_cash"
            economic = row.get("economic_asset_class") if ref in positions and _canonical(row) else None
            evidence = [row["classification_source"]] if economic else []
            if ref in manual:
                attested = manual_classes.get(ref, {})
                economic = "CASH" if is_manual_cash else attested.get("economic_asset_class")
                evidence = attested.get("evidence_refs", [])
            reserve = (item.state == "EXCLUDED" and item.reason == "DEBT_RESERVE"
                       and (is_manual_cash or economic == "CASH"))
            if reserve:
                reserve = (not currency_unverified_reserve(row) if is_manual_cash else
                           row.get("currency") == "CNY" and row.get("account_ref") in accounts
                           and _source_current(row.get("cash_as_of"), at) and denomination_current)
            if not included and not reserve:
                continue
            amount = request.assumed_amounts_cny[ref] if assumed else item.amount_cny
            if not amount:
                continue
            currency = row.get("original_currency") or row.get("currency")
            account = row.get("account_ref") or (ref if is_manual_cash else None)
            if economic == "CASH" or is_manual_cash:
                cash_sources[ref] = ScenarioHolding(ref, amount, account, currency, row, economic,
                                                   tuple(evidence), amount)
                rate = rates.get(currency)
                cash_identity = _identity(ref, row, economic, coverage, set(), {})
                # A registered amount does not prove that cash is spendable.
                if registered:
                    purpose = (scope.dispositions.get(ref) if scope else None)
                    purpose_available = bool(purpose and purpose.state == "INCLUDED"
                                             and purpose.reason == "FREE_INVESTMENT" and purpose.evidence_refs)
                    if (not denomination_current or currency != "CNY" and rate is None
                            or row.get("broker_security_type") == "STABLECOIN"
                            or (is_manual_cash and (not purpose_available or currency_unverified_reserve(row)))
                            or (ref in positions and (account not in accounts
                                or not _source_current(row.get("cash_as_of"), at)))):
                        cash_identity = None
                cash_state = "AVAILABLE" if cash_identity else "UNKNOWN"
                if rate is None and included:
                    # Keep value in D but block spending without a coherent FX rate.
                    cash[ref] = CashLot(account, currency, None, None, included, "UNKNOWN", frozen_cny=amount,
                                        availability_basis="UNKNOWN")
                elif rate is not None:
                    units = (amount / rate).quantize(Decimal("0.00000001"), rounding="ROUND_DOWN")
                    cash[ref] = CashLot(account, currency, units, rate, included, cash_state, frozen_cny=amount,
                        availability_basis="ASSUMED_FROM_FROZEN_BALANCE" if cash_state == "AVAILABLE" else "UNKNOWN")
            else:
                holdings[ref] = ScenarioHolding(ref, amount, account, currency, row, economic,
                                                 tuple(evidence), amount)
                if (research_sales is not None and item.state == "INCLUDED" and ref in positions
                        and account in research_accounts and row.get("broker")
                        and row["broker"] == account_rows[account].get("broker")
                        and position_counts[(account, row.get("symbol") or row.get("ticker"))] == 1
                        and _research_sale_identity(row, currency, economic, policy)):
                    source = account_rows[account]
                    research_sales[ref] = {
                        "basis": "LAST_SUCCESSFUL_STORED_HOLDING",
                        "account_synced_at": source["account_synced_at"],
                        "latest_attempt_status": source.get("last_attempt_status"),
                        "positions_as_of": row.get("positions_as_of"),
                        "price_as_of": (row.get("market_valuation") or {}).get("price_as_of") or row.get("price_as_of"),
                        "valuation_basis": item.valuation_basis,
                        "actual_availability_verified": False,
                    }
    if assumed_refs:
        raise TransitionRejected("SCENARIO_ASSUMED_ASSET_NOT_FOUND")
    unresolved_loans = set(request.assumed_loan_principal_cny)
    for ref, row in manual.items():
        if (str(row.get("kind", "")).lower() != "liability" or row.get("currency") != "CNY"
                or not row.get("effective_included_in_net_worth", row.get("included_in_net_worth"))):
            continue
        known = not manual_quality_issues(row)
        principal = _amount(row.get("current_value")) if known else None
        if ref in unresolved_loans:
            if principal is not None:
                raise TransitionRejected("SCENARIO_ASSUMED_LOAN_CONFLICT")
            principal = request.assumed_loan_principal_cny[ref]
            unresolved_loans.remove(ref)
        if principal is not None:
            loans[ref] = principal
    if unresolved_loans:
        raise TransitionRejected("SCENARIO_ASSUMED_LOAN_NOT_FOUND")

    instruments = {}
    for symbol in {*getattr(policy, "listings", {}), *(symbol for symbol, currency in IDENTITIES if currency == "USD")}:
        listing = getattr(policy, "listings", {}).get(symbol)
        issuer = IDENTITIES.get((symbol, "USD"))
        if not symbol.endswith(":US") or (issuer and ISSUERS[issuer][1] != "US"):
            continue
        instruments[symbol] = ({"symbol": symbol, "currency": "USD", "vehicle_type": "COMMON_STOCK",
                                "economic_asset_class": "EQUITY", "cusip": getattr(listing, "cusip", None)},
                               "EQUITY", ("scenario:canonical_issuer_listing",))
    # Use the admissions bound to this PolicyReference, never the live
    # policy publication configuration or the caller's scenario payload.
    frozen_etfs = getattr(policy, "etf_listings", {})
    try:
        effective_etfs = owner_etf_listings(
            (listing for listing in frozen_etfs.values() if listing.valid_from <= at.date() <= listing.valid_until),
            at.date(), verify_owner=True)
    except ValueError as exc:
        raise TransitionRejected("SCENARIO_BUY_CATALOG_CONFLICT") from exc
    if (any(key != listing.symbol for key, listing in frozen_etfs.items())
            or instruments.keys() & effective_etfs.keys()):
        raise TransitionRejected("SCENARIO_BUY_CATALOG_CONFLICT")
    for ticker, url in US_EQUITY_ETF_SOURCES.items():
        symbol = f"{ticker}:US"
        instruments[symbol] = ({"symbol": symbol, "currency": "USD", "vehicle_type": "ETF",
                                "economic_asset_class": "EQUITY"}, "EQUITY", (url,))
    for symbol, listing in effective_etfs.items():
        instruments.setdefault(symbol, (
            {"symbol": symbol, "currency": listing.currency, "vehicle_type": listing.vehicle,
             "economic_asset_class": "EQUITY", "cusip": listing.cusip, "isin": listing.isin},
            "EQUITY", (listing.evidence_url, listing.identity_filing_url, listing.evidence_sha256)))
    if current_research:
        for symbol, listing in RESEARCH_GOLD_LISTINGS.items():
            if symbol in instruments or symbol in frozen_etfs:
                raise TransitionRejected("SCENARIO_BUY_CATALOG_CONFLICT")
            economic = listing.economic_asset_class
            instruments[symbol] = ({"symbol": symbol, "currency": "USD", "vehicle_type": listing.vehicle_type,
                                    "economic_asset_class": economic, "isin": listing.isin},
                                   economic, (listing.verification_source,))
    for ticker in ("IB01", "CBU3"):
        product = TRUSTED_INSTRUMENTS[ticker]
        symbol = f"{product.local_symbol}:LSE"
        instruments[symbol] = ({"symbol": symbol, "currency": "USD", "vehicle_type": "ETF",
                                "economic_asset_class": "FIXED_INCOME"}, "FIXED_INCOME", (product.verification_source,))
    evidence = _read_etf_evidence(portfolio_id, at=at) if etf_inputs is None else etf_inputs

    def evaluate(securities, balances, scenario_d, qualified_baseline):
        holdings = dict(securities)
        from dataclasses import replace
        for ref, lot in balances.items():
            if not lot.included or not lot.cny:
                continue
            original = cash_sources.get(ref)
            holdings[ref] = replace(original, amount_cny=lot.cny) if original else ScenarioHolding(
                ref, lot.cny, lot.account, lot.currency, {"vehicle_type": "CASH"}, "CASH", ("scenario:cash_lot",))
        if scenario_d is None:
            allocation = {"status": "UNKNOWN", "issues": ["NO_ASSUMED_OR_QUALIFIED_DENOMINATOR"]}
        else:
            visible = sum((holding.amount_cny for holding in holdings.values()), Decimal(0))
            if scenario_d > visible:
                holdings["scenario:unknown"] = ScenarioHolding("scenario:unknown", scenario_d-visible,
                    None, "CNY", {}, None, ())
            allocation = build_hierarchy(policy, denominator=scenario_d,
                included=[(h, h.identity, h.economic, h.evidence) for h in holdings.values()], coverage=coverage)
            allocation["basis"] = "SCENARIO_ONLY" if qualified_baseline else "ILLUSTRATIVE_ASSUMPTION"
            if qualified_baseline:
                allocation["strategic_review"] = formal_strategic_review(policy, allocation,
                    policy_context=session.context, portfolio_id=portfolio_id,
                    snapshot_sha256=projection.snapshot_sha256, denominator=scenario_d, scenario=True)
        try:
            concentration = analyze_scenario_concentration(view, projection=projection, session=session,
                at=at, evidence=evidence, classified_assets=allocation.get("classified_assets"),
                holdings=holdings, denominator=scenario_d, qualified_baseline=qualified_baseline, coverage=coverage)
        except PolicyError as error:
            if str(error) not in {"CONCENTRATION_REVIEW_RULE_UNAVAILABLE", "CONCENTRATION_BTC_RULES_UNAVAILABLE",
                                  "CONCENTRATION_POLICY_SUBJECT_UNMAPPED"}:
                raise
            concentration = {"status": "UNKNOWN" if qualified_baseline else "CONDITIONAL_RISK",
                             "basis": "SCENARIO_ONLY", "issues": [str(error)], "execution_authorized": False}
        return allocation, concentration

    wealth_observed = (projection.wealth_totals_status == "OBSERVED" and not request.assumed_loan_principal_cny
                       and timedelta(0) <= at - clock(view["captured_at"]) <= timedelta(minutes=5))
    debt = projection.liabilities_cny if wealth_observed else None
    if debt is not None and sum(loans.values(), Decimal(0)) > debt:
        raise TransitionRejected("SCENARIO_LOAN_TOTAL_NOT_CLOSED")
    paths = simulate_transition(request, holdings=holdings, cash=cash, loans=loans,
        total_debt=debt, net_assets=projection.net_assets_cny if wealth_observed and denominator is not None else None,
        denominator=denominator, rates=rates, accounts=accounts, instruments=instruments, evaluate=evaluate,
        archive_stage_holdings=freeze_evidence, investment_accounts=investment_accounts,
        research_accounts=research_accounts if current_research else None, research_sales=research_sales)
    session.ensure_current()
    records, pins, source_issue, caps, observations = evidence
    evaluation_sha256 = digest({
        "request_sha256": digest(request), "evaluated_at": at.isoformat(),
        "policy_reference": reference.model_dump(), "etf_records": pins, "close_caps": {symbol: str(cap) for symbol, cap in caps.items()},
        "etf_source_issue": source_issue, "etf_observations": {key: digest(row) for key, row in observations.items()},
    })
    archive = {}
    if freeze_evidence:
        from pathlib import Path
        import hashlib

        # Hash the actual loaded implementation family. An installed runtime
        # also carries the original deployment revision when available.
        from backend.services.investment_policy.runtime import _INSTALLED_RUNTIME
        base = Path(__file__).resolve().parent
        methods = ("allocation_service.py", "allocation_scenarios.py", "investable_assets.py",
                   "investment_policy/allocation_hierarchy.py", "investment_policy/concentration.py",
                   "investment_policy/etf_observation.py", "investment_policy/etf_release.py",
                   "investment_policy/concentration_adapter.py", "instruments/issuers.py",
                   "instruments/classification.py", "instruments/etf_holdings.py", "instruments/etf_listings.py",
                   "instruments/verified_classifications.py")
        archive = {"evidence_archive": {
            "normalized_input": request.model_dump(mode="json"),
            "method": "wealthpilot.portfolio-transition.v1",
            "code_revision": (_INSTALLED_RUNTIME or {}).get("code_sha"),
            "code_sha256": {name: hashlib.sha256((base / name).read_bytes()).hexdigest() for name in methods},
            "frozen_etf_evidence": {"formal": {key: item.model_dump(mode="json") for key, item in records.items()},
                "formal_pins": pins, "source_issue": source_issue,
                "close_caps_usd": {key: str(value) for key, value in caps.items()},
                "observations": {key: item.model_dump(mode="json") for key, item in observations.items()}},
        }}
    return TypeAdapter(dict).dump_python({
        **archive, "schema_version": "wealthpilot.portfolio-transition.v1", "scenario_revision_sha256": digest(request),
        "evaluated_at": at.isoformat(), "evaluation_sha256": evaluation_sha256,
        "snapshot_id": request.snapshot_id, "snapshot_sha256": request.snapshot_sha256,
        "policy_reference": reference.model_dump(),
        "basis": "QUALIFIED_BASELINE_SCENARIO" if denominator is not None else "ILLUSTRATIVE_ASSUMPTION",
        "baseline_issues": projection.policy_assets.issues if denominator is not None else
            sorted(set(projection.policy_assets.issues) | {"NO_QUALIFIED_BASELINE_DENOMINATOR"}),
        "paths": paths, "execution_authorized": False, "order_created": False,
    }, mode="json")
