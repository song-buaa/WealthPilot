"""Read-only strategic allocation of the included rows of one B2 snapshot."""

from decimal import Decimal
from fractions import Fraction
import re

from backend.services.execution_batch.trusted_instruments import TRUSTED_INSTRUMENTS
from backend.services.instruments.etf_listings import US_EQUITY_ETF_SOURCES
from backend.services.instruments.issuers import IDENTITIES, ISSUERS, extended_common_issuer, policy_target_identity
from backend.services.instruments.verified_classifications import RESEARCH_GOLD_LISTINGS
from backend.utils.symbol import parse_symbol

from .contracts import PolicyReference, Snapshot, SnapshotV2, digest
from .parser import PolicyError


STRATEGIC_BUCKETS = {
    'growth_and_alternatives': ('us_etf', 'us_direct', 'china', 'gold', 'btc'),
    'stable_pool': ('ib01', 'cbu3', 'cash'),
}
DIRECT_VEHICLES = {'COMMON_STOCK', 'ADR', 'DEPOSITARY_RECEIPT'}
ACCOUNT_FACTS = {
    'US_EQUITY_ETF': 'us_etf', 'US_DIRECT_EQUITY': 'us_direct', 'CN_DIRECT_EQUITY': 'china',
}


FACT_SUFFIXES = tuple(':' + key for key in (*ACCOUNT_FACTS, 'GOLD_EXPOSURE', 'BTC_SPOT_UNLEVERED',
                                               'TEMPORARY_INVESTMENT_CASH'))


def _owner_attests(ref, fact, refs):
    marker = f'{ref}:{fact}'
    prefix = f'{marker}:source:'
    return marker in refs and any(
        value.startswith(prefix) and value[len(prefix):].strip() and not value.endswith(FACT_SUFFIXES)
        for value in refs
    )


def _binance_btc(row):
    return (row.get("broker") == "binance" and row.get("symbol") == "BTC:CRYPTO"
            and row.get("broker_security_type") == "CRYPTO_SPOT" and row.get("vehicle_type") == "CRYPTO"
            and row.get("economic_asset_class") == "ALTERNATIVE"
            and row.get("classification_source") == "BINANCE_SPOT_NATIVE_IDENTITY"
            and row.get("classification_verification_status") == "DETERMINISTIC"
            and row.get("original_currency") == "USDT")


def _identity(ref, row, economic, coverage, direct_symbols, listings, etf_listings=None, *, registered=False):
    """Return (policy bucket, optional ETF product, identity evidence)."""
    manual = ref.startswith('wealth:')
    vehicle = row.get('vehicle_type')
    if registered:
        if _binance_btc(row) and economic == 'ALTERNATIVE':
            return 'btc', None, ['portfolio:verified_native_binance_btc']
        # Manual reserves and digital settlement balances do not meet investment
        # cash budget qualification just by contributing to the denominator.
        if (manual and economic == 'CASH') or (economic == 'CASH' and row.get('broker') == 'binance'
                and row.get('broker_security_type') == 'STABLECOIN'):
            return None
    account_refs = coverage.get('accounts', {}).get('evidence_refs', [])
    claims = [fact for fact in ACCOUNT_FACTS if f'{ref}:{fact}' in account_refs]
    if len(claims) > 1:
        return None
    claim = claims[0] if claims else None
    if claim and (economic != 'EQUITY' or not _owner_attests(ref, claim, account_refs)):
        return None

    alternative = [key for key in ('gold', 'btc') if ref in coverage.get(key, {}).get('asset_refs', [])]
    if alternative:
        # Domain coverage alone cannot distinguish BTC spot from a fund or CFD.
        if len(alternative) != 1:
            return None
        key = alternative[0]
        refs = coverage[key]['evidence_refs']
        fact = 'GOLD_EXPOSURE' if key == 'gold' else 'BTC_SPOT_UNLEVERED'
        if not _owner_attests(ref, fact, refs):
            return None
        if key == 'gold' and economic == 'COMMODITY' and (manual or vehicle in {'ETF', 'OTHER'}):
            return key, None, refs
        if key == 'btc' and economic == 'ALTERNATIVE' and (manual and row.get('item_type') == 'other_asset' or _binance_btc(row)):
            return key, None, refs
        return None
    if economic == 'CASH' and (row.get('item_type') == 'bank_cash' if manual else vehicle == 'CASH'):
        return 'cash', None, ['wealth:bank_cash' if manual else 'portfolio:canonical_cash']
    if manual:
        return None

    symbol = row.get('security_symbol') or row.get('symbol')
    currency = row.get('security_currency') or row.get('original_currency') or row.get('currency')
    if not isinstance(symbol, str):
        return None
    try:
        ticker, market = parse_symbol(symbol)
    except ValueError:
        return None
    if symbol != f'{ticker}:{market}' or not re.fullmatch(r'[A-Z0-9][A-Z0-9.-]*', ticker):
        return None

    # Only server-generated purchase rows may use public product evidence
    # here. Frozen position and wealth rows keep the original scope evidence.
    if ref.startswith('action:') and claim is None and currency == 'USD':
        gold_listing = RESEARCH_GOLD_LISTINGS.get(symbol)
        if (gold_listing and economic == gold_listing.economic_asset_class
                and vehicle == gold_listing.vehicle_type and row.get('isin') == gold_listing.isin):
            return 'gold', ticker, [gold_listing.verification_source]

    if vehicle == 'ETF' and currency == 'USD':
        if economic == 'EQUITY' and market == 'US':
            listing = (etf_listings or {}).get(symbol)
            if listing is not None:
                if (row.get("cusip") not in (None, listing.cusip)
                        or row.get("isin") not in (None, listing.isin)):
                    return None
                return ('us_etf', ticker, [listing.evidence_url, listing.identity_filing_url, listing.evidence_sha256]
                    ) if claim in {None, 'US_EQUITY_ETF'} else None
            if ticker in US_EQUITY_ETF_SOURCES:
                return ('us_etf', ticker, [US_EQUITY_ETF_SOURCES[ticker]]) if claim in {None, 'US_EQUITY_ETF'} else None
        if economic == 'FIXED_INCOME' and market == 'LSE':
            for key in ('IB01', 'CBU3'):
                instrument = TRUSTED_INSTRUMENTS[key]
                if ticker in {instrument.symbol, instrument.local_symbol}:
                    return key.lower(), None, [instrument.verification_source]
    if vehicle == 'ETF' and claim == 'US_EQUITY_ETF':
        return 'us_etf', None, account_refs
    if economic == 'EQUITY' and vehicle in DIRECT_VEHICLES:
        if ((symbol in listings or ticker == 'ANT' and market == 'US')
                and extended_common_issuer(row, listings) is None):
            return None
        issuer = IDENTITIES.get((symbol, currency))
        if issuer and ISSUERS[issuer][1] == 'CN':
            return ('china', None, ISSUERS[issuer][2]) if claim in {None, 'CN_DIRECT_EQUITY'} else None
        if market == 'US' and currency == 'USD' and vehicle == 'COMMON_STOCK' and ticker in direct_symbols:
            return ('us_direct', None, ['policy:3.2', 'portfolio:canonical_listing']) if claim in {None, 'US_DIRECT_EQUITY'} else None
        if market in {'SH', 'SZ'} and currency == 'CNY' and vehicle == 'COMMON_STOCK' and re.fullmatch(r'\d{6}', ticker):
            return ('china', None, ['portfolio:canonical_mainland_listing']) if claim in {None, 'CN_DIRECT_EQUITY'} else None
        if claim in {'US_DIRECT_EQUITY', 'CN_DIRECT_EQUITY'}:
            return ACCOUNT_FACTS[claim], None, account_refs
    return None


def _gap(amount, base, target):
    row = {'target_kind': 'NEUTRAL_POLICY', 'target_ratio': str(target)}
    if amount is None:
        return {**row, 'amount_cny': None, 'current_ratio': None, 'gap_pp': None, 'amount_gap_cny': None}
    difference = amount - base * target
    return {**row, 'amount_cny': str(amount), 'current_ratio': str(amount / base) if base else None,
            'gap_pp': str(100 * difference / base) if base else None,
            'amount_gap_cny': str(difference) if base else None}


def _possible_buckets(economic, vehicle):
    """Negative evidence only. A possible bucket never assigns an unresolved row."""
    if economic == 'EQUITY':
        if vehicle == 'ETF':
            return {'us_etf'}
        if vehicle in DIRECT_VEHICLES:
            return {'us_direct', 'china'}
        return {'us_etf', 'us_direct', 'china'}
    return {
        'CASH': {'cash'}, 'FIXED_INCOME': {'ib01', 'cbu3'},
        'COMMODITY': {'gold'}, 'ALTERNATIVE': {'btc'},
    }.get(economic, set().union(*STRATEGIC_BUCKETS.values()))


def _bounded_gap(amount, base, target, possible, *, extra_base=Decimal(0)):
    if not (possible or extra_base):
        return _gap(amount, base, target)
    row = {**_gap(None, base, target), 'statistics_status': 'PARTIAL',
           'identified_amount_cny': str(amount), 'amount_upper_bound_cny': str(amount + possible)}
    if not (base or extra_base):
        return row
    # The complete D is fixed. ETF sleeve ratios instead allow the entire
    # unresolved sleeve amount in the denominator, including on the upper side
    # when it could belong to the product being measured.
    lower = amount / (base + extra_base)
    upper = ((amount + possible) / (base + extra_base) if extra_base
             else (amount + possible) / base)
    row.update(current_ratio_lower_bound=str(lower), current_ratio_upper_bound=str(upper),
               gap_pp_lower_bound=str(100 * (lower - target)),
               gap_pp_upper_bound=str(100 * (upper - target)))
    if not extra_base:
        row.update(identified_ratio=str(lower), identified_amount_gap_cny=str(amount - base * target))
    return row


def formal_strategic_review(snapshot, hierarchy, *, policy_context, portfolio_id, snapshot_sha256, denominator, scenario=False):
    """Qualify the existing B3 calculation using the verified PolicyService context."""
    candidate = hierarchy["strategic_review"]
    if (not isinstance(snapshot, SnapshotV2) or hierarchy["status"] != "QUALIFIED"
            or (snapshot.content_status != "APPROVED_CONTENT"
                and not (snapshot.schema_version in {"wp.policy.config.v1", "wp.policy.external.v1"} and policy_context.get("release", {}).get("action")
                         in {"RELEASE", "ROLLBACK"}))
            or policy_context.get("status") != "ACTIVE" or policy_context.get("mode") != "POLICY_ACTIVE"):
        return candidate

    release = policy_context.get("release") or {}
    if (release.get("synthetic") is not False
            or release.get("environment") not in {"PRODUCTION", "ISOLATED_REHEARSAL"}
            or not re.fullmatch(r"[0-9a-f]{64}", snapshot_sha256 or "")
            or denominator is None or not denominator.is_finite() or denominator <= 0):
        return candidate
    try:
        reference = PolicyReference.model_validate(policy_context["policy_reference"])
    except (ValueError, KeyError):
        return candidate
    if (reference.scope != f"portfolio:{portfolio_id}" or reference.scope != release.get("scope")
            or reference.bundle_id != release.get("bundle_id")
            or reference.bundle_version != snapshot.policy_version
            or reference.bundle_sha256 != release.get("bundle_sha256")
            or reference.structured_sha256 != digest(snapshot)
            or snapshot.source_hashes != policy_context.get("source_hashes")):
        return candidate

    nodes = snapshot.strategic_review_scope.nodes
    # Exact ratios of the source Decimal amounts avoid rounding a strictly
    # greater deviation down to equality under the process Decimal context.
    totals = {node: sum(Fraction(row["amount_cny"]) for row in hierarchy["classified_assets"].values()
                        if row["bucket"] in STRATEGIC_BUCKETS[node]) for node in nodes}
    base = Fraction(denominator)
    known_non_budget = Fraction(hierarchy.get("non_strategic_amount_cny", "0"))
    if sum(totals.values()) + known_non_budget != base:
        return candidate
    rule = next(rule for rule in snapshot.rules if rule.rule_id == "allocation.deviation")
    hits = [node for node, target in nodes.items()
            if abs(totals[node] - base * Fraction(target)) > base * Fraction(rule.threshold)]
    if scenario:
        return {
            **candidate,
            "basis": "SCENARIO_ONLY",
            "status": "SCENARIO_REVIEW_THRESHOLD_HIT" if hits else "NO_SCENARIO_RULE_TRIGGERED",
            "scenario_hit_classes": hits,
            "triggered_classes": [],
        }
    identity = dict(policy_reference=reference.model_dump(), snapshot_sha256=snapshot_sha256,
                    rule_id=candidate["rule_id"])
    return {
        **candidate,
        **identity,
        "policy_schema_version": snapshot.schema_version,
        "status": "HUMAN_REVIEW" if hits else "NO_RULE_TRIGGERED",
        "candidate_hit_classes": hits,
        "triggered_classes": hits,
        "review_id": digest(identity) if hits else None,
    }


def build_hierarchy(snapshot: Snapshot, *, denominator, included, coverage):
    """Use B2-qualified CNY amounts and canonical economic classes from one freeze."""
    from .contracts import REGISTERED_DENOMINATORS, REGISTERED_LIQUID_ASSETS
    allocation = snapshot.allocation
    registered = allocation.denominator in REGISTERED_DENOMINATORS
    liquid = allocation.denominator == REGISTERED_LIQUID_ASSETS
    listings = getattr(snapshot, "listings", {})
    etf_listings = getattr(snapshot, "etf_listings", {})
    target_issuers = getattr(snapshot, "target_issuers", {})
    direct_symbols = set()
    direct_targets = {}
    for name, target in allocation.direct_equity.items():
        if name == 'unallocated':
            continue
        symbols, issuer = policy_target_identity(name)
        issuer = target_issuers.get(name, issuer)
        direct_symbols.update(symbols)
        direct_targets[name] = (issuer, target)
    policy_issuers = {issuer for issuer, _ in direct_targets.values() if issuer}
    direct_symbols.update(symbol.removesuffix(':US') for (symbol, currency), issuer in IDENTITIES.items()
                          if symbol.endswith(':US') and currency == 'USD' and issuer in policy_issuers)
    direct_symbols.update(symbol.removesuffix(":US") for symbol, listing in listings.items()
                          if listing.issuer_id in policy_issuers)
    direct_amounts = dict.fromkeys(policy_issuers, Decimal(0))
    direct_unresolved = dict.fromkeys(policy_issuers, Decimal(0))
    amounts = dict.fromkeys(allocation.neutral, Decimal(0))
    products = dict.fromkeys(allocation.etf_internal, Decimal(0))
    assigned, unknown = {}, []
    unclassified = Decimal(0)
    non_strategic = Decimal(0)
    other_etf = Decimal(0)
    # Amounts can contribute to several alternative upper bounds, but are
    # counted only once within each row or strategic node.
    unresolved = []
    unidentified_etf_product = Decimal(0)
    for item, row, economic, classification_refs in included:
        if item.amount_cny == 0:
            continue
        ref = item.source_ref
        match = _identity(ref, row, economic, coverage, direct_symbols, listings, etf_listings, registered=registered)
        if liquid and economic == "CASH":
            refs = coverage.get("accounts", {}).get("evidence_refs", [])
            bank = row.get("item_type") == "bank_cash"
            stablecoin = row.get("broker_security_type") == "STABLECOIN"
            temporary = (ref.startswith("position:") and bool(row.get("cash_as_of"))
                         and _owner_attests(ref, "TEMPORARY_INVESTMENT_CASH", refs))
            if stablecoin and temporary:
                match = ("cash", None, refs)
            if bank or (stablecoin and not temporary) or (match and match[0] == "cash" and not temporary):
                assigned[ref] = {'bucket': 'non_strategic', 'product': None, 'amount_cny': str(item.amount_cny),
                                 'evidence_sha256': digest(classification_refs)}
                non_strategic += item.amount_cny
                continue
        if match is None:
            unknown.append(ref)
            unclassified += item.amount_cny
            possible = _possible_buckets(economic, row.get('vehicle_type') if classification_refs else None)
            unresolved.append((item.amount_cny, possible))
            if 'us_direct' in possible:
                issuer = extended_common_issuer(row, listings) if economic == 'EQUITY' else None
                for candidate in (policy_issuers if issuer is None else policy_issuers & {issuer}):
                    direct_unresolved[candidate] += item.amount_cny
            continue
        bucket, product, identity_refs = match
        assigned[ref] = {'bucket': bucket, 'product': product, 'amount_cny': str(item.amount_cny),
                         'evidence_sha256': digest([*classification_refs, *identity_refs])}
        amounts[bucket] += item.amount_cny
        if bucket == 'us_direct':
            issuer = extended_common_issuer(row, listings)
            if issuer in direct_amounts:
                direct_amounts[issuer] += item.amount_cny
            if issuer is None:
                for candidate in direct_unresolved:
                    direct_unresolved[candidate] += item.amount_cny
        if product in products:
            products[product] += item.amount_cny
        elif bucket == 'us_etf':
            other_etf += item.amount_cny
            if product is None:
                symbol = row.get('security_symbol') or row.get('symbol')
                # A verified distinct canonical listing cannot be the target
                # product, even when admitted by Owner bucket evidence alone.
                if not (isinstance(symbol, str) and re.fullmatch(r'[A-Z0-9][A-Z0-9.-]*:US', symbol)
                        and symbol.removesuffix(':US') not in products
                        and (row.get('security_currency') or row.get('original_currency') or row.get('currency')) == 'USD'
                        and row.get('symbol') in (None, symbol)):
                    unidentified_etf_product += item.amount_cny
    if sum(amounts.values()) + non_strategic + unclassified != denominator or sum(products.values()) + other_etf != amounts['us_etf']:
        raise PolicyError('POLICY_ASSET_WEIGHTS_NOT_CLOSED')

    complete = not unknown
    targets = {'growth_and_alternatives': allocation.growth_total, 'stable_pool': allocation.stable_total}
    def possible_amount(buckets):
        return sum((amount for amount, options in unresolved if options.intersection(buckets)), Decimal(0))

    secondary = {key: _bounded_gap(amounts[key], denominator, target, possible_amount({key}))
                 for key, target in allocation.neutral.items()}
    strategic = {}
    rule = next(r for r in snapshot.rules if r.rule_id == 'allocation.deviation')
    candidate_hits = []
    for key, buckets in STRATEGIC_BUCKETS.items():
        amount = sum(amounts[bucket] for bucket in buckets)
        target = targets[key]
        strategic[key] = _bounded_gap(amount, denominator, target, possible_amount(buckets))
        # Compare CNY amounts before division so equality cannot round into a trigger.
        if complete and abs(amount - denominator * target) > denominator * rule.threshold:
            candidate_hits.append(key)

    etf_base = amounts['us_etf']
    extra_etf = possible_amount({'us_etf'})
    etf_rows = {}
    for key, target in allocation.etf_internal.items():
        amount = products[key]
        possible = extra_etf + unidentified_etf_product
        d_target = allocation.neutral['us_etf'] * target
        portfolio_gap = _bounded_gap(amount, denominator, d_target, possible)
        etf_rows[key] = {
            **_bounded_gap(amount, etf_base, target, possible, extra_base=extra_etf),
            'target_ratio_of_d': str(d_target),
            'current_ratio_of_d': portfolio_gap['current_ratio'],
            'amount_gap_to_d_target_cny': portfolio_gap['amount_gap_cny'],
            **({
                'identified_ratio_of_d': portfolio_gap['identified_ratio'],
                'ratio_of_d_upper_bound': portfolio_gap['current_ratio_upper_bound'],
                'identified_amount_gap_to_d_target_cny': portfolio_gap['identified_amount_gap_cny'],
            } if possible else {}),
        }
    issuer_ids = [issuer for issuer, _ in direct_targets.values()]
    identified_issuers = {issuer for issuer in policy_issuers if issuer_ids.count(issuer) == 1}
    direct_qualified = len(identified_issuers) == len(issuer_ids) and not any(direct_unresolved.values())
    direct_rows = {
        name: {**(_bounded_gap(direct_amounts[issuer], denominator, target, direct_unresolved[issuer])
                  if issuer in identified_issuers else _gap(None, denominator, target)), 'issuer_id': issuer}
        for name, (issuer, target) in direct_targets.items()
    }
    unallocated = allocation.direct_equity.get('unallocated')
    return {
        'direct_equity': {'status': 'QUALIFIED' if direct_qualified else 'PARTIAL' if identified_issuers else 'UNKNOWN',
                          'issuers': direct_rows, 'unallocated': {
                              'status': 'UNASSIGNED', 'target_kind': 'NEUTRAL_POLICY',
                              'target_ratio': str(unallocated),
                          } if unallocated is not None else None},
        'status': 'QUALIFIED' if complete else 'PARTIAL' if assigned else 'UNKNOWN',
        'strategic': strategic, 'secondary': secondary,
        'etf': {'status': 'PARTIAL' if extra_etf or unidentified_etf_product else
                          'QUALIFIED' if etf_base else 'NO_ETF_HOLDINGS',
                'denominator_cny': None if extra_etf else str(etf_base),
                **({'identified_denominator_cny': str(etf_base),
                    'denominator_upper_bound_cny': str(etf_base + extra_etf)} if extra_etf else {}),
                'other_etf_amount_cny': str(other_etf) if not (extra_etf or unidentified_etf_product) else None,
                'products': etf_rows},
        'strategic_review': {
            # The ACTIVE contract has the rule scope but no authorized node IDs.
            'status': 'RULE_SCOPE_UNVERIFIED', 'triggered_classes': [],
            'candidate_hit_classes': candidate_hits if complete else None,
            'rule_id': rule.rule_id, 'operator': rule.operator,
            'threshold_pp': str(rule.threshold * 100), 'source_clause': rule.source_clause.model_dump(),
        },
        **({'non_strategic_amount_cny': str(non_strategic)} if liquid else {}),
        'classified_assets': assigned, 'unclassified_asset_refs': unknown,
        'unclassified_amount_cny': str(unclassified),
        'unclassified_ratio': str(unclassified / denominator) if denominator else None,
        'execution_authorized': False,
    }
