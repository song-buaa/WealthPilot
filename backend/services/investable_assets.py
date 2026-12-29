"""Portfolio/Wealth's pure projection of ONE frozen U1 view into PolicyAssets.

No loader, database, provider or policy resolver. Scope evidence is an internal
source-owner extension of the frozen view, never client arguments or a second
asset ledger. Old views without it remain UNKNOWN. Allocation consumes this projection.
"""
from datetime import date, datetime, timedelta
import re
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import Field, ValidationError

from app.asset_views import VIEW_TTL, decode, dumps, snapshot_number, _source_current, manual_quality_issues, _stored_fx_current
from backend.services.investment_policy.contracts import REGISTERED_ASSETS, REGISTERED_DENOMINATORS, REGISTERED_LIQUID_ASSETS, Contract, digest
from backend.services.investment_policy.runtime import PolicyAssets


# Daily broker schedules get a 12-hour collection buffer. This is for
# strategic inventory assessment only, never for a quote or order preview.
ACCOUNT_INVENTORY_MAX_AGE = 36 * 60 * 60
_INVENTORY_OBSERVATIONS = {
    'ibkr_account_download': ('snowball', 'queried_at', frozenset({
        'BROKER_VALUATION_TIME_UNKNOWN', 'PRICE_TIME_UNKNOWN',
    })),
    'binance_spot_account': ('binance', 'account_response_at', frozenset({
        'BINANCE_SOURCE_EFFECTIVE_TIME_UNKNOWN',
        'OPENING_COST_AND_TRANSFERS_UNPROVEN', 'USDT_USD_VALUATION_CONVENTION',
        'PRICE_TIME_UNKNOWN',
    })),
}


def _binance_valuation_gaps(quality, accounts):
    # An unpriced balance may have no Position, or a retained older price.
    # Neither the current rows nor their sum prove a complete denominator.
    gaps = {"BINANCE_UNVALUED_ASSETS", "BINANCE_EARN_VALUATION_RECONCILIATION_REQUIRED"}
    found = gaps.intersection(quality.get("issues") or ())
    for account in accounts:
        if account.get("broker") == "binance":
            found.update(gaps.intersection(account.get("issues") or ()))
            if account.get("unvalued_assets"):
                found.add("BINANCE_UNVALUED_ASSETS")
    return found


def _account_observation(account, at):
    """An identified complete download proves observed inventory, no as_of is assigned."""
    rule = _INVENTORY_OBSERVATIONS.get(account.get('source'))
    if (not rule or account.get('broker') != rule[0]
            or not account.get('last_good_run_id') or account.get('last_good_run_id') != account.get('last_attempt_id')):
        return None
    value = account.get(rule[1])
    if not _source_current(value, at, ACCOUNT_INVENTORY_MAX_AGE):
        return None
    observed = datetime.fromisoformat(value)
    if not _source_current(account.get('account_synced_at'), at, ACCOUNT_INVENTORY_MAX_AGE):
        return None
    published = datetime.fromisoformat(account['account_synced_at'])
    return observed if observed <= published else None


def _inventory_current(account, at, *, strategic):
    max_age = ACCOUNT_INVENTORY_MAX_AGE if strategic else 300
    if (account.get('publication_status') != 'matched' or account.get('last_attempt_status') != 'success'
            or account.get('complete') is not True or account.get('fill_sync_pending')
            or not _source_current(account.get('account_synced_at'), at, max_age)):
        return False
    if account.get('quality') == 'current':
        return True
    issues = set(account.get('issues') or [])
    return bool(strategic and account.get('quality') == 'partial' and issues and _account_observation(account, at)
                and issues <= _INVENTORY_OBSERVATIONS[account['source']][2])


def _expires_at(value, seconds):
    return datetime.fromisoformat(value) + timedelta(seconds=seconds)


class Disposition(Contract):
    state: Literal['INCLUDED', 'EXCLUDED', 'UNKNOWN']
    reason: Literal['FREE_INVESTMENT', 'LIVING_CASH', 'EMERGENCY_RESERVE',
                    'DEBT_RESERVE', 'RESTRICTED', 'PENSION', 'DUPLICATE', 'UNKNOWN']
    evidence_refs: list[str] = Field(default_factory=list)


class Coverage(Contract):
    status: Literal['PRESENT', 'ABSENT', 'UNKNOWN']
    as_of: str
    evidence_refs: list[str] = Field(default_factory=list)
    asset_refs: list[str] = Field(default_factory=list)


class ScopeEvidence(Contract):
    schema_version: Literal['wealthpilot.investable-scope.v1']
    portfolio_id: int
    snapshot_id: str
    as_of: str
    dispositions: dict[str, Disposition]
    coverage: dict[str, Coverage]
    # wealth:<id> -> position:<id> links, evidenced by that pension's disposition.
    pension_links: dict[str, list[str]] = Field(default_factory=dict)


class ProjectedAsset(Contract):
    source_ref: str
    state: Literal['INCLUDED', 'EXCLUDED', 'UNKNOWN']
    reason: str
    amount_cny: Decimal | None
    valuation_basis: str | None = None
    issues: list[str]


class InvestableProjection(Contract):
    schema_version: Literal['wealthpilot.investable-projection.v1'] = 'wealthpilot.investable-projection.v1'
    snapshot_sha256: str
    evaluated_at: str
    valid_until: datetime | None = None
    status: Literal['QUALIFIED', 'UNKNOWN']
    policy_assets: PolicyAssets
    assets: list[ProjectedAsset]
    # Original wealth totals are distinct from D; debt is NEVER subtracted from D.
    total_assets_cny: Decimal | None
    liabilities_cny: Decimal | None
    net_assets_cny: Decimal | None
    wealth_totals_status: Literal['OBSERVED', 'UNKNOWN']
    amount_unit: Literal['CNY major decimal'] = 'CNY major decimal'
    known_registered_assets_cny: Decimal | None = None
    negative_cash_liability_cny: Decimal | None = None
    execution_authorized: Literal[False] = False


def _amount(value):
    try:
        if isinstance(value, bool):
            return None
        number = Decimal(str(value))
        return number if number.is_finite() and number >= 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _evidenced(refs):
    return bool(refs) and all(ref.strip() for ref in refs)


def project_investable_assets(view, *, portfolio_id, snapshot_id, snapshot_sha256, at, strategic=True, denominator_basis="QUALIFIED_INVESTABLE_ASSETS"):
    """Validate source identity/hash and derive qualification, never trust flags.

    The hash must come from the original frozen-input owner. A content digest
    binds bytes, not truth or authentication. Caller must already hold that
    owner's trusted view; no API/MCP accepts this evidence from users.
    """
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError('INVESTABLE_AWARE_CLOCK_REQUIRED')
    source = decode(dumps(view))  # Copy; preserves original U1 schema validation.
    if (type(portfolio_id) is not int or portfolio_id <= 0
            or source.get('portfolio_id') != portfolio_id
            or source.get('snapshot_id') != snapshot_id or source.get('state') != 'ready'):
        raise ValueError('INVESTABLE_SNAPSHOT_SCOPE_MISMATCH')
    registered = denominator_basis in REGISTERED_DENOMINATORS
    if snapshot_id != "current-observation" or not registered:
        snapshot_number(snapshot_id)
    actual_hash = digest(source)
    if snapshot_sha256 != actual_hash:
        raise ValueError('INVESTABLE_SNAPSHOT_HASH_MISMATCH')
    if registered:
        return _project_registered(source, at, actual_hash, strategic=strategic, denominator_basis=denominator_basis)
    quality = source.get('data_quality', {})
    view_age = VIEW_TTL if strategic else 300
    inventory_age = ACCOUNT_INVENTORY_MAX_AGE if strategic else 300
    limits, issues = [], []
    if not _source_current(source.get('captured_at'), at, view_age):
        issues.append('INVESTABLE_SNAPSHOT_STALE')
    else:
        limits.append(_expires_at(source['captured_at'], view_age))
    raw = quality.get('investable_scope_evidence')
    try:
        evidence = ScopeEvidence.model_validate(raw) if raw else None
    except ValidationError:
        evidence = None
        issues.append('INVESTABLE_SCOPE_EVIDENCE_INVALID')
    if evidence and (evidence.portfolio_id != portfolio_id or evidence.snapshot_id != snapshot_id):
        raise ValueError('INVESTABLE_EVIDENCE_SCOPE_MISMATCH')
    if not evidence:
        issues.append('INVESTABLE_SCOPE_EVIDENCE_MISSING')
    elif not _source_current(evidence.as_of, at, view_age):
        issues.append('INVESTABLE_SCOPE_EVIDENCE_STALE')
    else:
        limits.append(_expires_at(evidence.as_of, view_age))

    inputs = quality.get('investable_security_inputs', quality.get('security_inputs', []))
    manual = source.get('views', {}).get('get_manual_wealth_items', {}).get('items', [])
    accounts = quality.get('investable_accounts', quality.get('accounts', []))
    account_map = {a.get('account_ref'): a for a in accounts}
    if len(account_map) != len(accounts) or None in account_map:
        issues.append('INVESTABLE_ACCOUNT_IDENTITY_UNKNOWN')
    binance_gaps = _binance_valuation_gaps(quality, accounts)
    issues.extend(binance_gaps)
    for account in accounts:
        # Inventory includes excluded rows too. A failed/partial last-good
        # account cannot prove that other freely investable holdings are absent.
        if not _inventory_current(account, at, strategic=strategic):
            issues.append('INVESTABLE_ACCOUNT_INVENTORY_UNVERIFIED')
        else:
            limits.append(_expires_at(account['account_synced_at'], inventory_age))
    source_rows = [('position', row) for row in inputs]
    source_rows += [('wealth', row) for row in manual if str(row.get('kind', '')).lower() == 'asset']
    keys = [f'{kind}:{row.get("id")}' for kind, row in source_rows]
    if len(keys) != len(set(keys)) or any(type(row.get('id')) is not int or row['id'] <= 0 for _, row in source_rows):
        raise ValueError('INVESTABLE_DUPLICATE_OR_INVALID_SOURCE_ID')
    if evidence and set(evidence.dispositions) - set(keys):
        issues.append('INVESTABLE_UNKNOWN_DISPOSITION_SOURCE')
    if any(row.get('account_ref') not in account_map for row in inputs):
        issues.append('INVESTABLE_ACCOUNT_COVERAGE_UNKNOWN')

    coverage_ok = {}
    for domain in ('accounts', 'manual_assets', 'pensions', 'gold', 'btc', 'deduplication'):
        item = evidence.coverage.get(domain) if evidence else None
        ok = bool(item and item.status != 'UNKNOWN' and _evidenced(item.evidence_refs)
                  and _source_current(item.as_of, at, view_age) and set(item.asset_refs) <= set(keys))
        if item and item.status == 'PRESENT' and domain != 'accounts':
            ok = ok and bool(item.asset_refs)
        if item and item.status == 'ABSENT' and item.asset_refs:
            ok = False
        if domain == 'accounts' and accounts:
            ok = ok and item.status == 'PRESENT' and set(item.asset_refs) == {k for k in keys if k.startswith('position:')}
        if domain == 'manual_assets' and any(k.startswith('wealth:') for k in keys):
            ok = ok and item.status == 'PRESENT' and set(item.asset_refs) == {k for k in keys if k.startswith('wealth:')}
        if domain == 'deduplication':
            ok = ok and item.status == 'PRESENT' and set(item.asset_refs) == set(keys)
        coverage_ok[domain] = ok
        if not ok:
            issues.append('INVESTABLE_'+domain.upper()+'_COVERAGE_UNKNOWN')
        else:
            limits.append(_expires_at(item.as_of, view_age))

    linked_positions = set()
    pension_ok = coverage_ok['pensions']
    pension_rows = {f'wealth:{row.get("id")}' for row in manual
                    if row.get('item_type') in {'personal_pension', 'pension_insurance', 'basic_pension',
                                                'enterprise_annuity'} or row.get('already_investment_accounted')}
    if pension_rows:
        covered = evidence.coverage.get('pensions') if evidence else None
        pension_ok = bool(pension_ok and covered and covered.status == 'PRESENT'
                          and pension_rows <= set(covered.asset_refs))
        for key in pension_rows:
            disposition = evidence.dispositions.get(key) if evidence else None
            expected = 'DUPLICATE' if any(f'wealth:{row.get("id")}' == key
                and row.get('already_investment_accounted') for row in manual) else 'PENSION'
            if not (disposition and disposition.state == 'EXCLUDED'
                    and disposition.reason == expected and _evidenced(disposition.evidence_refs)):
                pension_ok = False
    for row in manual:
        if not row.get('already_investment_accounted'):
            continue
        key = f'wealth:{row.get("id")}'
        links = evidence.pension_links.get(key, []) if evidence else []
        disposition = evidence.dispositions.get(key) if evidence else None
        valid = (bool(links) and len(links) == len(set(links))
                 and set(links) <= {k for k in keys if k.startswith('position:')}
                 and not linked_positions.intersection(links)
                 and disposition and _evidenced(disposition.evidence_refs)
                 and disposition.state == 'EXCLUDED' and disposition.reason == 'DUPLICATE'
                 and all((linked := evidence.dispositions.get(ref))
                         and linked.state == 'EXCLUDED' and linked.reason == 'PENSION'
                         and _evidenced(linked.evidence_refs) for ref in links))
        if not valid:
            pension_ok = False
        linked_positions.update(links)
    if evidence and set(evidence.pension_links) - {f'wealth:{row.get("id")}' for row in manual if row.get('already_investment_accounted')}:
        pension_ok = False
    if not pension_ok:
        issues.append('PENSION_HOLDING_LINK_UNVERIFIED')

    projected, included, fx_ok = [], Decimal(0), True
    for kind, row in source_rows:
        key = f'{kind}:{row["id"]}'
        disposition = evidence.dispositions.get(key) if evidence else None
        row_issues = []
        state = disposition.state if disposition else 'UNKNOWN'
        reason = disposition.reason if disposition else 'UNKNOWN'
        if (not disposition or not _evidenced(disposition.evidence_refs)
                or state == 'UNKNOWN' or reason == 'UNKNOWN'
                or (state == 'INCLUDED') != (reason == 'FREE_INVESTMENT')):
            row_issues.append('ASSET_PURPOSE_UNVERIFIED')
        if key in pension_rows | linked_positions and not pension_ok:
            row_issues.append('PENSION_HOLDING_LINK_UNVERIFIED')
        if state == 'EXCLUDED' and reason in {'LIVING_CASH', 'EMERGENCY_RESERVE', 'DEBT_RESERVE'}:
            if not (row.get('vehicle_type') == 'CASH' or kind == 'wealth' and row.get('item_type') == 'bank_cash'):
                row_issues.append('ASSET_EXCLUSION_NOT_APPLICABLE')
        if reason == 'PENSION' and key not in pension_rows | linked_positions:
            row_issues.append('PENSION_HOLDING_LINK_UNVERIFIED')
        if state == 'EXCLUDED' and reason == 'DUPLICATE' and key not in (evidence.pension_links if evidence else {}):
            row_issues.append('ASSET_DUPLICATION_LINK_UNVERIFIED')
        amount = _amount(row.get('market_value_cny') if kind == 'position' else row.get('current_value'))
        if state != 'EXCLUDED':
            if amount is None:
                row_issues.append('ASSET_VALUE_UNVERIFIED')
            currency = row.get('original_currency') or row.get('currency')
            fx_valid = currency == 'CNY' or bool(currency and (kind == 'wealth' or row.get('fx_quality') in {'current', 'stale'})
                                               and _stored_fx_current(row, at))
            if not fx_valid:
                row_issues.append('FX_STORED_VALUATION_UNVERIFIED')
                fx_ok = False
            if kind == 'position':
                account = account_map.get(row.get('account_ref'), {})
                if not _inventory_current(account, at, strategic=strategic):
                    row_issues.append('ACCOUNT_SOURCE_UNVERIFIED_OR_STALE')
                cash = row.get('vehicle_type') == 'CASH'
                source_time = row.get('cash_as_of' if cash else 'positions_as_of')
                if source_time is None and strategic:
                    observed = _account_observation(account, at)
                elif _source_current(source_time, at, inventory_age):
                    observed = datetime.fromisoformat(source_time)
                else:
                    observed = None
                if observed is None:
                    row_issues.append('ASSET_SOURCE_TIME_UNKNOWN_OR_STALE')
                else:
                    limits.append(observed + timedelta(seconds=inventory_age))
                if not cash:
                    # Like U1's qualify_view, defer the optional market helper;
                    # its legacy package initializer adjusts sys.path.
                    from backend.services.execution_plan.market_hours import valuation_quality
                    symbol = row.get('security_symbol') or row.get('symbol') or ''
                    price = valuation_quality(row.get('price_as_of'), symbol.rsplit(':', 1)[-1], at=at,
                                              basis=row.get('price_time_basis'), for_allocation=strategic)
                    if price['status'] not in {'intraday', 'recent_close'}:
                        row_issues.append('PRICE_TIME_UNKNOWN_OR_STALE')
                    elif price.get('valid_until'):
                        limits.append(price['valid_until'])
            elif manual_quality_issues(row):
                row_issues.append('MANUAL_ASSET_VALUE_UNVERIFIED')
        if row_issues:
            state = 'UNKNOWN'
            issues.extend(f'{key}:{code}' for code in row_issues)
        elif state == 'INCLUDED':
            included += amount
        projected.append(ProjectedAsset(source_ref=key, state=state, reason=reason,
                                        amount_cny=amount, issues=row_issues))

    if not projected or included <= 0:
        issues.append('INVESTABLE_POSITIVE_DENOMINATOR_UNVERIFIED')
    totals = source.get('totals', {})
    assets, debt = _amount(totals.get('total_assets')), _amount(totals.get('total_liabilities'))
    if binance_gaps:
        assets = None
    wealth_ok = all(not manual_quality_issues(row) for row in manual)
    net = assets-debt if assets is not None and debt is not None and wealth_ok else None
    qualified = not issues
    receipt = PolicyAssets(portfolio_id=portfolio_id, snapshot_id=snapshot_id, as_of=source['captured_at'],
        denominator_cny=included if qualified else None, denominator_qualified=qualified,
        complete_inventory=not binance_gaps and all(coverage_ok.values()), fx_qualified=fx_ok,
        pension_exclusion_verified=bool(pension_ok),
        deduplication_verified=bool(pension_ok and coverage_ok['deduplication'] and not issues),
        external_assets_verified=bool(coverage_ok['gold'] and coverage_ok['btc']),
        coverage_evidence=sorted({ref for item in evidence.coverage.values() for ref in item.evidence_refs}) if evidence else [],
        issues=sorted(set(issues)))
    return InvestableProjection(snapshot_sha256=actual_hash, evaluated_at=at.isoformat(),
        status='QUALIFIED' if qualified else 'UNKNOWN', valid_until=min(limits) if qualified else None,
        policy_assets=receipt, assets=projected, total_assets_cny=assets, liabilities_cny=debt,
        net_assets_cny=net, wealth_totals_status='OBSERVED' if net is not None else 'UNKNOWN')


def _reference_amount(row, currency, at):
    """Validate the frozen #189 reference amount and its currency/quantity basis."""
    quote = row["market_valuation"]
    basis = row.get("security_currency") or currency
    if (not isinstance(quote, dict) or quote.get("currency") != basis
            or quote.get("freshness") not in {"REALTIME", "DELAYED", "RECENT_CLOSE"}
            or not quote.get("source") or not quote.get("price_as_of")
            or quote.get("original_value_basis") != "FROZEN_QUANTITY"):
        return None
    if basis != currency and not (basis == "HKD" and currency == "CNY" and row.get("broker") == "guojin"
            and row.get("broker_security_type") == "QNX_NATIVE_POSITION"
            and row.get("price_basis") == "BROKER_CNY_VALUE_PER_UNIT"
            and re.fullmatch(r"[0-9]{4,5}\.(HGT|SGT):HK", row.get("symbol") or "")):
        return None
    try:
        label = quote["price_as_of"]
        if len(label) == 10:
            if date.fromisoformat(label) > at.date():
                return None
        else:
            stamp = datetime.fromisoformat(label)
            if stamp.tzinfo is None or stamp > at:
                return None
    except (TypeError, ValueError):
        return None
    price, qty = _amount(quote.get("price")), _amount(row.get("quantity"))
    converted = _amount(quote.get("reference_value_cny"))
    rate = _amount(quote.get("fx_rate_to_cny", 1 if basis == "CNY" else row.get("fx_rate_to_cny")))
    if not price or qty is None or not rate or converted is None or (basis == "CNY" and rate != 1):
        return None
    if basis != "CNY":
        fx = quote.get("valuation_fx") or {
            "rate": row.get("fx_rate_to_cny"), "rate_date": row.get("fx_rate_date")}
        if (not isinstance(fx, dict) or _amount(fx.get("rate")) != rate
                or fx.get("rate_date") != quote.get("fx_rate_date")
                or not _stored_fx_current(dict(currency=basis, original_currency=basis,
                                               fx_rate_to_cny=rate, fx_rate_date=fx.get("rate_date")), at)):
            return None
    if abs(qty * price * rate - converted) > Decimal("0.02"):
        return None
    return converted


def _registered_liquid_disposition(ref, row, accounts, scope, bank_scope):
    """Admit positive registered assets from structural source and purpose evidence."""
    proof = bank_scope if row.get("item_type") == "bank_cash" and ref.startswith("wealth:") else scope
    disposition = proof.get("dispositions", {}).get(ref, {})
    reason = disposition.get("reason")
    attested = _evidenced(disposition.get("evidence_refs", []))
    if attested and disposition.get("state") == "EXCLUDED" and reason in {"PENSION", "RESTRICTED"}:
        return "EXCLUDED", reason
    if row.get("segment") == "公积金" or row.get("item_type") == "housing_fund":
        return "EXCLUDED", "HOUSING_FUND"
    if ref.startswith("position:"):
        account = accounts.get(row.get("account_ref")) or {}
        if (row.get("segment") == "投资" and row.get("broker")
                and account.get("broker") == row["broker"] and account.get("last_good_run_id")):
            return "INCLUDED", "FREE_INVESTMENT"
    elif row.get("item_type") == "bank_cash" and attested:
        if ((reason in {"LIVING_CASH", "EMERGENCY_RESERVE", "DEBT_RESERVE"}
                and disposition.get("state") in {"INCLUDED", "EXCLUDED"})
                or (reason == "FREE_INVESTMENT" and disposition.get("state") == "INCLUDED")):
            return "INCLUDED", reason
    return "UNKNOWN", "REGISTERED_LIQUID_SCOPE_REVIEW_REQUIRED"


def _priced_binance_usdc(row, account, at):
    """A native price can prove registered value without assigning USDC a policy bucket."""
    if (row.get("broker") != "binance" or row.get("broker_security_type") != "SPOT_ASSET"
            or row.get("symbol") != "USDC:CRYPTO" or row.get("security_symbol") != row["symbol"]
            or row.get("vehicle_type") != "UNKNOWN" or row.get("economic_asset_class") != "UNKNOWN"
            or (row.get("original_currency") or row.get("currency")) != "USDT"
            or row.get("security_currency") != "USDT" or row.get("market_valuation") is not None
            or account.get("broker") != "binance" or account.get("source") != "binance_spot_account"
            or account.get("complete") is not True
            or account.get("publication_status") != "matched" or account.get("last_attempt_status") != "success"
            or not _account_observation(account, at)):
        return False
    times = account.get("asset_price_times")
    proof = times.get(row["symbol"]) if isinstance(times, dict) else None
    if (not isinstance(proof, dict) or proof.get("pair") != "USDCUSDT"
            or type(proof.get("age_at_validation_ms")) is not int or not 0 <= proof["age_at_validation_ms"] <= 300_000
            or proof.get("price_time_basis") != "last_trade" or row.get("price_time_basis") != "last_trade"
            or proof.get("price_as_of") != row.get("price_as_of")
            or not _source_current(row.get("price_as_of"), at, 86400)):
        return False
    price, qty = _amount(row.get("current_price")), _amount(row.get("quantity"))
    converted, rate = _amount(row.get("market_value_cny")), _amount(row.get("fx_rate_to_cny"))
    return bool(price and qty and rate and converted and abs(qty * price * rate - converted) <= Decimal("0.02"))


def _project_registered(source, at, actual_hash, *, strategic, denominator_basis):
    liquid = denominator_basis == REGISTERED_LIQUID_ASSETS
    from backend.services.wealth_service import registered_pension_refs
    from backend.utils.symbol import parse_symbol

    quality = source["data_quality"]
    clock = source["captured_at"]
    observation = datetime.fromisoformat(clock)
    if observation.tzinfo is None or observation > at:
        raise ValueError("INVESTABLE_SNAPSHOT_CLOCK_INVALID")
    # Keep the strict receipt for execution-adjacent callers. Strategic reads may
    # use a labeled historical amount; their individual risk metrics qualify separately.
    expiry = at + timedelta(seconds=VIEW_TTL) if strategic else observation + timedelta(minutes=5)
    warnings = {code for code in quality.get("issues", ()) if not code.startswith("INVESTABLE_OWNER_")}
    blockers = set()
    if not _source_current(clock, at, VIEW_TTL):
        warnings.add("STALE_ANALYSIS_VIEW")
    if expiry < at:
        blockers.add("INVESTABLE_SNAPSHOT_STALE")

    positions = quality.get("investable_security_inputs", quality.get("security_inputs", []))
    manual = source["views"]["get_manual_wealth_items"]["items"]
    accounts = quality.get("investable_accounts", quality.get("accounts", []))
    keys = [f'position:{r["id"]}' for r in positions] + [f'wealth:{r["id"]}' for r in manual]
    if len(set(keys)) != len(keys) or any(type(r["id"]) is not int or r["id"] <= 0 for r in [*positions, *manual]):
        raise ValueError("INVESTABLE_DUPLICATE_OR_INVALID_SOURCE_ID")
    if "positions" in source["views"] and (
            {r["id"] for r in source["views"]["positions"]["items"]} != {r["id"] for r in positions}):
        blockers.add("INVESTABLE_POSITION_SCOPE_INCOMPLETE")

    position_refs = {f'position:{r["id"]}': r for r in positions}
    account_map = {r["account_ref"]: r for r in accounts}
    if len(account_map) != len(accounts) or None in account_map:
        blockers.add("INVESTABLE_ACCOUNT_IDENTITY_UNKNOWN")
    binance_gaps = _binance_valuation_gaps(quality, accounts)
    blockers.update(binance_gaps)
    missing_guojin_cash = "GUOJIN_CASH_BALANCE_UNKNOWN" in warnings or any(
        a.get("source") == "guojin_manual_market" and a.get("cash_balance_cny") is None for a in accounts)
    if missing_guojin_cash:
        blockers.add("GUOJIN_CASH_BALANCE_UNKNOWN")
    for account in accounts:
        publication = str(account.get("publication_status", "")).lower()
        if publication in {"diverged", "conflict", "mismatched"}:
            blockers.add("INVESTABLE_SYNC_PUBLICATION_CONFLICT")
        if account.get("fill_sync_pending"):
            blockers.add("FILL_SYNC_PENDING_OR_UNVERIFIED")
        if not _inventory_current(account, at, strategic=True):
            warnings.add("ACCOUNT_LAST_GOOD_OR_INVENTORY_UNVERIFIED")

    # Only an actual, identified pension duplicate needs a link. Missing global
    # Owner evidence is immaterial when all registered pension rows are separate.
    pension_refs, linked_manual = registered_pension_refs(position_refs, manual)
    linked = set()
    scope = quality.get("investable_scope_evidence") or {}
    if any(disposition.get("reason") == "DUPLICATE" and ref in keys and ref not in linked_manual
           for ref, disposition in scope.get("dispositions", {}).items()):
        blockers.add("ASSET_DUPLICATION_LINK_UNVERIFIED")
    for ref in sorted(linked_manual):
        links = scope.get("pension_links", {}).get(ref, [])
        disposition = scope.get("dispositions", {}).get(ref, {})
        if (scope.get("portfolio_id") != source["portfolio_id"] or scope.get("snapshot_id") != source["snapshot_id"]
                or disposition.get("state") != "EXCLUDED" or disposition.get("reason") != "DUPLICATE"
                or not _evidenced(disposition.get("evidence_refs", [])) or not links
                or len(links) != len(set(links)) or set(links) - position_refs.keys() or linked.intersection(links)
                or any(scope.get("dispositions", {}).get(target, {}).get("reason") != "PENSION"
                       or scope["dispositions"][target].get("state") != "EXCLUDED"
                       or not _evidenced(scope["dispositions"][target].get("evidence_refs", [])) for target in links)):
            blockers.add("PENSION_HOLDING_LINK_UNVERIFIED")
        else:
            linked.update(links)
    pension_refs |= linked

    scoped_purpose = scope if (scope.get("portfolio_id") == source["portfolio_id"] and
                              scope.get("snapshot_id") == source["snapshot_id"]) else {}
    bank_scope = source.get("internal", {}).get("registered_bank_scope", {})
    if (bank_scope.get("portfolio_id"), bank_scope.get("snapshot_id")) != (source["portfolio_id"], source["snapshot_id"]):
        bank_scope = {}
    amounts = Decimal(0)
    registered_total = Decimal(0)
    negative_cash = Decimal(0)
    pension_values_known = True
    projected = []
    seen = set()
    fx_ok = True
    rows = list(position_refs.items()) + [(f'wealth:{r["id"]}', r) for r in manual if str(r.get("kind")).lower()=="asset"]
    for ref, row in rows:
        position = ref in position_refs
        raw = row.get("market_value_cny") if position else row.get("current_value")
        amount = _amount(raw)
        reason, state = "FREE_INVESTMENT", "INCLUDED"
        row_issues = []
        basis = "STORED_BROKER_VALUE" if position else "STORED_MANUAL_VALUE"
        cash = position and row.get("vehicle_type") == "CASH"
        currency = row.get("original_currency") or row.get("currency")
        if position:
            symbol = row.get("security_symbol") or row.get("symbol")
            identity = (row.get("account_ref"), row.get("symbol") or row.get("ticker"))
            if identity[0] and identity[1]:
                if identity in seen:
                    row_issues.append("ASSET_DUPLICATE_HOLDING")
                seen.add(identity)
            if row.get("broker") and (row.get("account_ref") not in account_map or not symbol):
                row_issues.append("ASSET_SECURITY_IDENTITY_INVALID")
            if (row.get("broker") and symbol and not cash and row.get("vehicle_type") != "CRYPTO"
                    and not (strategic and _priced_binance_usdc(row, account_map.get(row.get("account_ref"), {}), at))):
                try:
                    ticker, market = parse_symbol(symbol)
                    if not ticker or symbol != f"{ticker}:{market}":
                        raise ValueError
                    security_currency = row.get("security_currency") or currency
                    if market in {"US", "HK", "SH", "SZ"} and security_currency != {
                            "US": "USD", "HK": "HKD", "SH": "CNY", "SZ": "CNY"}[market]:
                        row_issues.append("ASSET_SECURITY_CURRENCY_INVALID")
                except (ValueError, AttributeError):
                    row_issues.append("ASSET_SECURITY_IDENTITY_INVALID")
        if ref in pension_refs:
            reason, state = ("DUPLICATE" if ref in linked_manual else "PENSION"), "EXCLUDED"
            if ref not in linked_manual:
                if amount is None or row_issues:
                    pension_values_known = False
                    warnings.add("REGISTERED_PENSION_VALUE_UNAVAILABLE")
                else:
                    registered_total += amount
        else:
            negative = cash and amount is None and str(raw).startswith("-")
            if liquid and not negative:
                state, reason = _registered_liquid_disposition(ref, row, account_map, scoped_purpose, bank_scope)
                if state == "UNKNOWN":
                    row_issues.append(reason)
                elif state == "EXCLUDED":
                    # Explicit exclusions never turn missing excluded values into
                    # an investable denominator failure. Wealth totals stay distinct.
                    projected.append(ProjectedAsset(source_ref=ref, state=state, reason=reason,
                        amount_cny=amount, valuation_basis=basis, issues=row_issues))
                    if amount is not None and not row_issues:
                        registered_total += amount
                    else:
                        pension_values_known = False
                    continue
            if (not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3,5}", currency)
                    or currency != "CNY" and (not _amount(row.get("fx_rate_to_cny")) or not _stored_fx_current(row, at))):
                row_issues.append("FX_STORED_VALUATION_UNVERIFIED")
                fx_ok = False
            if cash and amount is None and (debt := _amount(str(raw).removeprefix("-"))) is not None and str(raw).startswith("-"):
                reason, state, amount = "SIGNED_CASH_LIABILITY", "EXCLUDED", debt
                if not row_issues:
                    negative_cash += debt
            elif row.get("market_valuation") is not None:
                reference = _reference_amount(row, currency, at)
                if reference is None:
                    row_issues.append("REFERENCE_VALUATION_INVALID")
                else:
                    amount, basis = reference, "FROZEN_MARKET_REFERENCE"
            elif position and not cash and row.get("vehicle_type") != "CRYPTO":
                warnings.add("STORED_BROKER_VALUATION_FALLBACK")
            if amount is None:
                row_issues.append("ASSET_VALUE_UNVERIFIED")
            if state == "INCLUDED" and not row_issues:
                amounts += amount
                registered_total += amount
        if row_issues:
            blockers.update(f"{ref}:{code}" for code in row_issues)
            state = "UNKNOWN"
        projected.append(ProjectedAsset(source_ref=ref, state=state, reason=reason,
            amount_cny=amount, valuation_basis=basis, issues=row_issues))

    if amounts <= 0:
        blockers.add("INVESTABLE_POSITIVE_DENOMINATOR_UNVERIFIED")
    debt = _amount(source.get("totals", {}).get("total_liabilities"))
    if any(_amount(row.get("current_value")) is None for row in manual if str(row.get("kind")).lower()=="liability"):
        debt = None
        warnings.add("REGISTERED_LIABILITY_VALUE_UNAVAILABLE")
    pension_ok = "PENSION_HOLDING_LINK_UNVERIFIED" not in blockers
    qualified = not blockers
    receipt = PolicyAssets(portfolio_id=source["portfolio_id"], snapshot_id=source["snapshot_id"], as_of=clock,
        denominator_basis=denominator_basis, denominator_cny=amounts if qualified else None,
        denominator_qualified=qualified, complete_inventory=qualified, fx_qualified=fx_ok,
        pension_exclusion_verified=pension_ok, deduplication_verified=pension_ok and not any(
            "ASSET_DUPLICATE_HOLDING" in code for code in blockers), issues=sorted(blockers | warnings))
    totals = source.get("totals", {})
    wealth_assets = _amount(totals.get("total_assets")) if liquid else (
        registered_total if qualified and pension_values_known else None)
    if liquid:
        try:
            wealth_net = Decimal(str(totals.get("net_worth")))
            wealth_net = wealth_net if wealth_net.is_finite() else None
        except InvalidOperation:
            wealth_net = None
    else:
        wealth_net = wealth_assets - debt - negative_cash if wealth_assets is not None and debt is not None else None
    if missing_guojin_cash or binance_gaps:
        wealth_assets = wealth_net = None
    return InvestableProjection(snapshot_sha256=actual_hash, evaluated_at=at.isoformat(),
        status="QUALIFIED" if qualified else "UNKNOWN", valid_until=expiry if qualified else None,
        policy_assets=receipt, assets=projected, total_assets_cny=wealth_assets,
        liabilities_cny=debt, net_assets_cny=wealth_net,
        wealth_totals_status="OBSERVED" if wealth_assets is not None and wealth_net is not None and debt is not None else "UNKNOWN",
        known_registered_assets_cny=registered_total, negative_cash_liability_cny=negative_cash)
