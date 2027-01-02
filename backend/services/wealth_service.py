"""Wealth overview v0.1 aggregation and manual-record service.

The investment domain remains authoritative: this module obtains investment
values exclusively through ``portfolio_service.get_summary``.  It owns only
non-investment manual assets/liabilities and their confirmation snapshots.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal
from math import isfinite
import re
from typing import Any

from sqlalchemy import inspect, text

from app.fx_service import fx_service, projected_valuation, use_stored_valuation
from app.models import Position, WealthItem, WealthItemSnapshot, WealthSnapshot, get_session
from backend.services import portfolio_service


ASSET_TYPES: dict[str, tuple[str, bool]] = {
    "bank_cash": ("cash_deposits", True),
    "time_deposit": ("cash_deposits", True),
    "housing_fund": ("retirement_long_term", True),
    # 企业缴费及收益是否已完全归属个人取决于原单位方案；在明确已归属金额前，仅展示。
    "enterprise_annuity": ("retirement_long_term", False),
    # These retirement products have a material pre-retirement withdrawal
    # restriction, so the core balance sheet treats them as display-only.
    "personal_pension": ("retirement_long_term", False),
    "pension_insurance": ("retirement_long_term", False),
    "basic_pension": ("retirement_long_term", False),
    "other_asset": ("other_assets", True),
}
PENSION_SECURITY_ITEM_TYPES = frozenset({
    "enterprise_annuity", "personal_pension", "pension_insurance", "basic_pension",
})


def registered_pension_refs(positions, manual):
    """Identify retirement rows from the original Portfolio and Wealth types."""
    linked_manual = {f'wealth:{row["id"]}' for row in manual if row.get("already_investment_accounted")}
    pensions = {f'wealth:{row["id"]}' for row in manual if row.get("item_type") in PENSION_SECURITY_ITEM_TYPES}
    pensions.update(ref for ref,row in positions.items() if row.get("segment") == "养老")
    return pensions | linked_manual, linked_manual


def investable_inventory_identity(view, *, include_liabilities=False):
    """Identity only, no new amount ledger. Changes require renewed owner evidence."""
    from backend.services.investment_policy.contracts import digest
    rows = view['data_quality'].get('investable_security_inputs', view['data_quality'].get('security_inputs', []))
    manual = view['views']['get_manual_wealth_items']['items']
    return digest({'portfolio_id': view['portfolio_id'],
        'all_position_ids': sorted(r['id'] for r in view['views'].get('positions', {}).get('items', rows)),
        'accounts': sorted(a['account_ref'] for a in view['data_quality'].get('investable_accounts', view['data_quality'].get('accounts', []))),
        'positions': sorted([{k:r.get(k) for k in ('id', 'account_ref', 'symbol', 'security_symbol',
            'vehicle_type', 'currency', 'economic_asset_class', 'segment', 'classification_source',
            'classification_verification_status','classification_version')} for r in rows], key=lambda r:r['id']),
        'manual': sorted([{**{k:r.get(k) for k in ('id', 'kind', 'item_type', 'currency',
            'already_investment_accounted')}, 'currency': r.get('registered_currency', r.get('currency'))} for r in manual if r.get('kind') == 'asset'
            or (include_liabilities and r.get('kind') == 'liability')], key=lambda r:r['id'])})


def owner_confirmation_expiry(owner, *, strategic):
    from datetime import timedelta
    from backend.services.investment_policy.store import clock

    if owner.get('confirmation_mode') == 'EVENT_DRIVEN':
        return None if strategic else clock(owner['confirmed_at']) + timedelta(days=30)
    return clock(owner['valid_until'])


def registered_bank_identity(item: WealthItem) -> str:
    """Bind the existing wealth row and its account/purpose descriptors."""
    from backend.services.investment_policy.contracts import digest

    return digest({
        **{field: getattr(item, field) for field in (
            "id", "portfolio_id", "kind", "name", "item_type", "category", "source_type",
            "sync_mode", "currency", "included_in_net_worth", "already_investment_accounted", "notes",
        )},
        "created_at": item.created_at.isoformat(),
    })


def _freeze_registered_bank_scope(view, raw, identities):
    """Reuse an existing scoped disposition only for the same bank identity."""
    from backend.services.investable_assets import Disposition, _evidenced
    from pydantic import ValidationError

    bindings = raw.get("registered_bank_identities", {})
    if not isinstance(bindings, dict):
        raise ValueError("invalid registered bank identities")
    pension_links = raw.get("pension_links", {})
    if not isinstance(pension_links, dict):
        raise ValueError("invalid owner pension links")
    matched = {}
    for ref, identity in identities.items():
        if bindings.get(ref) != identity or ref in pension_links:
            continue
        try:
            disposition = Disposition.model_validate(raw["dispositions"].get(ref))
        except ValidationError:
            continue
        if _evidenced(disposition.evidence_refs):
            matched[ref] = disposition.model_dump(mode="json")
    view.setdefault("internal", {})["registered_bank_scope"] = {
        "portfolio_id": view["portfolio_id"], "snapshot_id": view["snapshot_id"],
        "dispositions": matched,
    }


def freeze_investable_scope(view):
    """Original Wealth Owner's optional private evidence, frozen before publication.

    No API accepts these assertions. File contains no values/targets/qualification
    flags: it attests inventory completeness, purpose and pension identity only.
    Account freshness, source times, FX and all amounts are rechecked by A-min.
    Existing snapshots are never enriched retrospectively.
    """
    import json
    import os
    from pathlib import Path
    from datetime import timedelta
    from backend.services.investable_assets import ScopeEvidence
    from backend.services.investment_policy.contracts import digest
    from backend.services.investment_policy.store import clock
    from pydantic import ValidationError
    path = os.environ.get('WEALTHPILOT_INVESTABLE_EVIDENCE_FILE')
    identities = view.get('internal', {}).pop('registered_bank_identities', {})
    view.get('internal', {}).pop('registered_bank_scope', None)
    view['data_quality'].pop('investable_scope_evidence', None)
    view['data_quality'].pop('investable_owner_evidence', None)
    if not path:
        return view
    try:
        from app.shared_sqlite import private_file
        file = private_file(Path(path))
        if file.stat().st_size > 262144:
            raise ValueError('bounded evidence file required')
        raw = json.loads(file.read_text())
        allowed = {'schema_version', 'portfolio_id', 'inventory_sha256', 'confirmed_at',
                   'valid_until', 'dispositions', 'coverage', 'pension_links', 'manual_classes',
                   'confirmation_mode', 'manual_baseline_confirmed_on', 'registered_bank_identities'}
        if set(raw) - allowed or raw['schema_version'] != 'wealthpilot.owner-scope.v1':
            raise ValueError('invalid owner evidence')
        at = clock(view['captured_at'])
        confirmed = clock(raw['confirmed_at'])
        mode = raw.get('confirmation_mode')
        baseline = raw.get('manual_baseline_confirmed_on')
        if mode == 'EVENT_DRIVEN':
            from zoneinfo import ZoneInfo
            if ('valid_until' in raw or not isinstance(baseline, str)
                    or date.fromisoformat(baseline).isoformat() != baseline
                    or confirmed.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat() < baseline):
                raise ValueError('invalid event-driven owner evidence')
        elif (mode is not None or baseline is not None
              or not at <= clock(raw['valid_until']) <= confirmed + timedelta(days=30)):
            raise ValueError('invalid or expired owner evidence')
        if confirmed > at:
            raise ValueError('future owner evidence')
        if raw['portfolio_id'] != view['portfolio_id']:
            raise ValueError('owner portfolio changed')
        _freeze_registered_bank_scope(view, raw, identities)
        inventory = investable_inventory_identity(view, include_liabilities=mode == 'EVENT_DRIVEN')
        if raw['inventory_sha256'] != inventory:
            raise ValueError('inventory identity changed')
        # The old U1 investment reader can omit retirement/other segments.
        # An inventory assertion cannot silently hide those known source rows.
        all_ids = {r['id'] for r in view['views'].get('positions', {}).get('items', [])}
        captured_ids = {r['id'] for r in view['data_quality'].get('investable_security_inputs', view['data_quality'].get('security_inputs', []))}
        if all_ids - captured_ids:
            view['data_quality'].setdefault('issues', []).append('INVESTABLE_POSITION_SCOPE_INCOMPLETE')
            raise ValueError('full source inventory not represented')
        from backend.services.instruments.classification import ECONOMIC_CLASS_TO_CN
        manual_classes = raw.get('manual_classes', {})
        manual_refs = {f'wealth:{r["id"]}' for r in view['views']['get_manual_wealth_items']['items'] if r.get('kind') == 'asset'}
        if not isinstance(manual_classes, dict):
            raise ValueError('invalid manual classification')
        for ref, item in manual_classes.items():
            if (ref not in manual_refs or not isinstance(item, dict)
                    or set(item) != {'economic_asset_class', 'evidence_refs'}
                    or item['economic_asset_class'] not in ECONOMIC_CLASS_TO_CN
                    or item['economic_asset_class'] == 'UNKNOWN'
                    or not isinstance(item['evidence_refs'], list) or not item['evidence_refs']
                    or any(not isinstance(r, str) or not r.strip() for r in item['evidence_refs'])):
                raise ValueError('invalid manual classification')
        # Structured retirement-product identity already belongs to Wealth.
        # It proves restriction, not the absence of any other pension account.
        dispositions = dict(raw['dispositions'])
        for row in view['views']['get_manual_wealth_items']['items']:
            if row.get('kind') == 'asset' and row.get('item_type') in PENSION_SECURITY_ITEM_TYPES and not row.get('already_investment_accounted'):
                dispositions.setdefault(f'wealth:{row["id"]}', {'state':'EXCLUDED','reason':'PENSION',
                    'evidence_refs':[f'wealth:{row["id"]}:structured-retirement-product']})
        # Coverage assertions have explicit PRESENT/ABSENT/UNKNOWN states and
        # evidence refs. Their validity is bounded above; live facts stay frozen.
        scope = ScopeEvidence(schema_version='wealthpilot.investable-scope.v1',
            portfolio_id=view['portfolio_id'], snapshot_id=view['snapshot_id'], as_of=view['captured_at'],
            dispositions=dispositions, pension_links=raw.get('pension_links', {}),
            coverage={k:{**v, 'as_of':view['captured_at']} for k,v in raw['coverage'].items()})
        view['data_quality']['investable_scope_evidence'] = scope.model_dump(mode='json')
        view['data_quality']['investable_owner_evidence'] = {
            'sha256':digest({k: v for k, v in raw.items() if k != 'registered_bank_identities'}), 'inventory_sha256':raw['inventory_sha256'],
            'confirmed_at':raw['confirmed_at'],
            **({'confirmation_mode':mode, 'manual_baseline_confirmed_on':baseline}
                if mode else {'valid_until':raw['valid_until']}),
            'manual_classes':raw.get('manual_classes', {})}
    except (OSError, ValueError, KeyError, TypeError, ValidationError):
        view['data_quality'].setdefault('issues', []).append('INVESTABLE_OWNER_EVIDENCE_UNAVAILABLE')
    return view
LIABILITY_TYPES: dict[str, tuple[str, bool]] = {
    "credit_card": ("credit_card", True),
    "consumer_loan": ("consumer_loan", True),
    "mortgage": ("mortgage", True),
    "other_liability": ("other_liability", True),
}


def _now() -> datetime:
    return datetime.now()


def _hsbc_balance(session, item):
    if session is not None and item.id == 7:
        from backend.services.portfolio_history.hsbc_statement_update import current_balance
        return current_balance(session, item)
    return None


NATIVE_PROJECTION_SCOPES = frozenset({
    "CMB_COMBINED", "LOAN_PRINCIPAL", "LOAN_ESTIMATE", "CARD_OUTSTANDING", "PENSION_PREMIUM",
})


def _native_bank_reference(session, item):
    if session is None or (item.id != 6 and item.kind != "LIABILITY" and item.item_type != "pension_insurance"):
        return None
    from backend.services.portfolio_history.native_bank_binding import current_reference
    return current_reference(session, item)


def _item_to_dict(item: WealthItem, session=None) -> dict[str, Any]:
    today = date.today()
    # Editing a label today must not rejuvenate a previously confirmed balance.
    age_days = max((today - item.value_as_of).days, (today-item.last_verified_at.date()).days,
                   (today-item.updated_at.date()).days, 0)
    freshness = "latest" if age_days <= 30 else "suggested_update" if age_days <= 90 else "long_unupdated"
    value, reference_fx = item.current_value, None
    if not item.already_investment_accounted:
        value, reference_fx = projected_valuation(item.current_value, item.original_value,
                                                   item.currency, item.fx_rate_to_cny)
    quality_issues = []
    if item.currency != "CNY":
        from app.fx_service import fx_observation_date_valid
        if not fx_observation_date_valid(item.fx_rate_date) or not item.fx_rate_to_cny or item.fx_rate_to_cny <= 0:
            quality_issues.append("MANUAL_FX_UNVERIFIED")
    if item.already_investment_accounted:
        quality_issues.append("PENSION_HOLDING_LINK_UNVERIFIED")
    effective_included = bool(item.included_in_net_worth)
    result = {
        "id": item.id,
        "kind": item.kind.lower(),
        "name": item.name,
        "item_type": item.item_type,
        "category": item.category,
        "source_type": item.source_type,
        "sync_mode": item.sync_mode,
        "current_value": round(float(value or 0), 2),
        **({"stored_current_value": item.current_value, "valuation_fx": reference_fx.to_dict()} if reference_fx else {}),
        "currency": item.currency,
        "original_value": round(float(item.original_value if item.original_value is not None else item.current_value or 0), 2),
        "fx_rate_to_cny": round(float(reference_fx.rate if reference_fx else item.fx_rate_to_cny or 1), 8),
        "fx_rate_date": reference_fx.rate_date if reference_fx else item.fx_rate_date,
        "included_in_net_worth": bool(item.included_in_net_worth),
        "already_investment_accounted": bool(item.already_investment_accounted),
        "effective_included_in_net_worth": effective_included,
        "value_as_of": item.value_as_of.isoformat(),
        "last_verified_at": item.last_verified_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
        "age_days": age_days,
        "freshness": freshness,
        "quality_issues": quality_issues,
        "review_required": bool(quality_issues),
        "update_path": "/#/wealth",
        "notes": item.notes,
    }

    if bank := _hsbc_balance(session, item):
        result.update(current_value=round(float(bank["cny_total"]), 2), original_value=None,
                      currency="MULTI", registered_currency=item.currency, fx_rate_to_cny=None, fx_rate_date=None,
                      balance_quality=bank["quality"], bank_balance=bank,
                      value_as_of=str(bank.get("balance_date", bank["statement_date"])), review_required=True,
                      quality_issues=["HSBC_MULTI_CURRENCY", *bank["issues"]])
        if bank.get("balance_source") == "USER_CONFIRMED_CALIBRATION":
            # Use the actual confirmation/notice clocks for new boundary captures.
            observed = max((datetime.fromisoformat(v) for v in
                            (bank["confirmed_at"], bank.get("last_observed_at")) if v))
            result.update(last_verified_at=bank["confirmed_at"], updated_at=observed.isoformat())
        result.pop("stored_current_value", None)
        result.pop("valuation_fx", None)
    if session is not None and item.item_type == "bank_cash":
        from backend.services.portfolio_history.hang_seng_cn import last_applied, last_statement
        notice = last_applied(session, item)
        statement = last_statement(session, item)
        statement_date = statement["statement"]["statement_date"] if statement else ""
        if notice and notice["bank_event_at"][:10] > statement_date:
            result.update(balance_quality="BANK_SMS_REPORTED_BALANCE", bank_balance={
                "source": notice["scope"], "bank_event_at": notice["bank_event_at"],
                "mail_received_at": notice.get("gmail", {}).get("received_at"),
                "recorded_at": notice["recorded_at"], "audit_ref": notice["key"]})
        elif statement:
            result.update(balance_quality="BANK_STATEMENT_BALANCE", bank_balance={
                "source": "HANG_SENG_CN_BANK_STATEMENT", "statement_date": statement_date,
                "audit_ref": statement["key"]})
    if reference := _native_bank_reference(session, item):
        amount = reference.get("amount")
        details = {k: reference[k] for k in ("quality", "audit_ref", "scope", "confirmed_at",
                                               "observation_count", "upcoming") if k in reference}
        if "pending_count" in reference:
            details["pending_count"] = reference["pending_count"]
        if reference.get("scope") == "CARD_OUTSTANDING":
            # This is a liability projection only. A card alert is not a
            # posted consumption row and a debit is not another purchase.
            details.update(amount_semantics="SMS_OUTSTANDING_REFERENCE",
                           posting_status="PENDING_STATEMENT_REVIEW")
        if reference.get("last_activity_at"):
            # Business time of the latest observed activity is not a new confirmation.
            details.update(original_registered_date=result["value_as_of"], last_activity_at=reference["last_activity_at"])
        if amount is not None:
            details.update(reference_amount=float(amount), registered_amount=float(reference["registered_amount"]))
            if reference.get("scope") == "PENSION_PREMIUM":
                details["amount_semantics"] = "cumulative_paid_premium"
            if reference.get("scope") != "LOAN_ESTIMATE":
                details["confirmed_amount"] = float(reference["baseline_amount"])
            else:
                details["estimate_basis"] = "INSTALLMENT_PRINCIPAL_ASSUMPTION"
                details["registered_value_as_of"] = result["value_as_of"]
                details["registered_updated_at"] = result["updated_at"]
                result["value_as_of"] = datetime.fromisoformat(reference["confirmed_at"]).date().isoformat()
                result["updated_at"] = reference["confirmed_at"]
        result.update(bank_balance=details, balance_quality=reference["quality"], review_required=True,
                      quality_issues=[*result["quality_issues"], "BANK_EVENT_COVERAGE_PARTIAL"])
        if amount is not None and reference.get("scope") in NATIVE_PROJECTION_SCOPES:
            # The single existing row represents the amount; keep its separately
            # confirmed principal or source-currency basis available.
            result.update(current_value=float(amount), stored_current_value=item.current_value,
                          original_value=None, registered_currency=item.currency)
    return result


def list_items(portfolio_id: int, kind: str | None = None) -> list[dict[str, Any]]:
    session = get_session()
    try:
        query = session.query(WealthItem).filter_by(portfolio_id=portfolio_id)
        if kind:
            query = query.filter_by(kind=kind.upper())
        return [_item_to_dict(item, session) for item in query.order_by(WealthItem.kind, WealthItem.category, WealthItem.name)]
    finally:
        session.close()


# The registration type supplies the pillar. It does not establish additional
# valuation or vesting facts from an account label or free-text note.
_RETIREMENT_TYPES = {
    "basic_pension": (1, "personal_account_balance", ()),
    "enterprise_annuity": (2, "registered_account_value", ("VESTED_AMOUNT_UNKNOWN",)),
    "personal_pension": (3, "registered_product_or_account_value", ()),
    "pension_insurance": (3, "unknown", ("INSURANCE_AMOUNT_BASIS_UNKNOWN",)),
}


def _retirement_name(name: str) -> str:
    # Keep account/product labels while masking account-length number strings.
    return re.sub(r"(?<![0-9])(?:[0-9][ -]?){7,}[0-9](?![0-9])", "[已遮盖]", name)


def _cny_minor(value: float | None) -> int | None:
    return int(Decimal(str(round(value, 2))) * 100) if value is not None and isfinite(value) else None


def _registered_subtotal(items: list[dict]) -> int | None:
    amounts = [item["registered_amount_cny_minor"] for item in items
               if item["registered_amount_cny_minor"] is not None]
    return sum(amounts) if amounts else None


def get_retirement_overview(session, portfolio_id: int, *, position_quality) -> dict[str, Any]:
    """Project recorded retirement facts on the caller's read-only transaction."""
    queried_at = datetime.now(timezone.utc)
    registered = session.query(WealthItem).filter(
        WealthItem.portfolio_id == portfolio_id, WealthItem.kind == "ASSET",
        WealthItem.item_type.in_(PENSION_SECURITY_ITEM_TYPES),
    ).order_by(WealthItem.id)
    items = []
    with use_stored_valuation():
        for row in registered:
            item = _item_to_dict(row, session=session) if row.item_type == "pension_insurance" else _item_to_dict(row)
            pillar, semantics, limitations = _RETIREMENT_TYPES[row.item_type]
            if (item.get("bank_balance") or {}).get("scope") == "PENSION_PREMIUM":
                semantics, limitations = "cumulative_paid_premium", ("INSURANCE_CASH_VALUE_UNKNOWN",)
            issues = list(item["quality_issues"]) + list(limitations)
            if item["freshness"] == "suggested_update":
                issues.append("BALANCE_UPDATE_SUGGESTED")
            elif item["freshness"] == "long_unupdated":
                issues.append("BALANCE_LONG_UNUPDATED")
            original = row.original_value if row.currency != "CNY" else item["current_value"]
            if original is None or not isfinite(original):
                original = None
                issues.append("ORIGINAL_AMOUNT_UNKNOWN")
            amount_minor = _cny_minor(item["current_value"])
            if amount_minor is None:
                issues.append("REGISTERED_AMOUNT_UNKNOWN")
            items.append(dict(
                asset_ref=f"wealth:{row.id}", name=_retirement_name(row.name), pillar=pillar,
                asset_type=row.item_type, registered_amount_cny_minor=amount_minor,
                original_currency=row.currency, original_amount=original, fx_rate_date=item["fx_rate_date"],
                value_as_of=item["value_as_of"], source=item["source_type"],
                source_updated_at=item["updated_at"], last_verified_at=item["last_verified_at"],
                freshness=item["freshness"], amount_semantics=semantics,
                quality="partial" if issues else "ok", issues=sorted(issues),
                deduplication=("amount_link_only" if item["already_investment_accounted"]
                               else "no_link_recorded"),
            ))

    # Position.segment establishes retirement identity only. The existing
    # amount link is not an identity match and cannot assign a position a pillar.
    unassigned = []
    positions = session.query(Position).filter_by(portfolio_id=portfolio_id, segment="养老").order_by(Position.id)
    for row in positions:
        updated_date, source_issues = position_quality(row)
        issues = set(source_issues) | {"PILLAR_UNKNOWN", "POSITION_OVERLAP_UNVERIFIED", "VALUATION_DATE_UNKNOWN"}
        currency = row.original_currency or row.currency
        original = row.market_value_cny if currency == "CNY" else row.original_value
        if original is None or not isfinite(original) or not currency:
            original = None
            issues.add("ORIGINAL_AMOUNT_UNKNOWN")
        unassigned.append(dict(
            asset_ref=f"position:{row.id}", name=_retirement_name(row.name),
            asset_type="retirement_position", source=row.sync_source or "UNKNOWN",
            observed_amount_cny_minor=_cny_minor(row.market_value_cny),
            original_currency=currency, original_amount=original, fx_rate_date=row.fx_rate_date,
            source_observed_date=updated_date, value_as_of=None, quality="partial",
            issues=sorted(issues), deduplication="excluded_pending_identity",
        ))

    total = _registered_subtotal(items)
    pillars = []
    for pillar in (1, 2, 3):
        entries = [item for item in items if item["pillar"] == pillar]
        subtotal = _registered_subtotal(entries)
        percentage = round(Decimal(subtotal) * 100 / total, 2) if subtotal is not None and total and total > 0 else None
        pillars.append(dict(pillar=pillar, registered_amount_cny_minor=subtotal,
                            registered_amount_share_pct=float(percentage) if percentage is not None else None,
                            record_count=len(entries), items=entries))
    third_pillar_breakdown = []
    for kind in ("personal_pension", "pension_insurance"):
        entries = [item for item in items if item["asset_type"] == kind]
        third_pillar_breakdown.append(dict(asset_type=kind, registered_amount_cny_minor=_registered_subtotal(entries),
                                          record_count=len(entries)))
    issues = {issue for item in items + unassigned for issue in item["issues"]} | {"ACCOUNT_COVERAGE_UNKNOWN"}
    if len({item["value_as_of"] for item in items}) > 1:
        issues.add("MIXED_BALANCE_DATES")
    if not items:
        issues.add("NO_REGISTERED_RETIREMENT_ITEMS")
    return dict(
        queried_at=queried_at.isoformat(), status="partial" if items or unassigned else "no_records",
        coverage="unknown", registered_amount_cny_minor=total, record_count=len(items), pillars=pillars,
        third_pillar_breakdown=third_pillar_breakdown,
        unassigned_retirement_positions=unassigned, issues=sorted(issues),
    )


def _type_metadata(kind: str, item_type: str) -> tuple[str, bool]:
    values = ASSET_TYPES if kind == "ASSET" else LIABILITY_TYPES
    try:
        return values[item_type]
    except KeyError as exc:
        raise ValueError("不支持的财富项目类型") from exc


def _validate_payload(payload: dict[str, Any]) -> tuple[str, str, str, bool]:
    kind = str(payload.get("kind", "")).upper()
    if kind not in {"ASSET", "LIABILITY"}:
        raise ValueError("kind 必须是 asset 或 liability")
    item_type = str(payload.get("item_type", ""))
    category, default_included = _type_metadata(kind, item_type)
    if float(payload.get("current_value", 0)) < 0:
        raise ValueError("金额不能小于 0")
    if not str(payload.get("name", "")).strip():
        raise ValueError("请填写名称")
    return kind, item_type, category, default_included


def _base_currency_value(amount: float, currency: str) -> tuple[float, float, str]:
    """Convert an asset fact to CNY through the shared FX service."""
    normalized_currency = (currency or "CNY").upper()
    if normalized_currency == "CNY":
        return amount, 1.0, "latest"
    converted, rate, rate_date = fx_service.convert(amount, normalized_currency, "CNY")
    return converted, rate, rate_date


def _currency_payload_values(payload: dict[str, Any], existing: WealthItem | None = None) -> tuple[float, str, float, float, str]:
    """Return CNY value plus preserved source-currency facts.

    Legacy callers only provide ``current_value`` and therefore retain their
    CNY behaviour. New callers may provide a source ``currency`` and
    ``original_value``; the CNY aggregation value is then derived here.
    """
    currency = str(payload.get("currency", existing.currency if existing else "CNY") or "CNY").upper()
    if "original_value" in payload:
        original_value = float(payload["original_value"])
    elif existing and currency == existing.currency and "current_value" not in payload:
        original_value = float(existing.original_value if existing.original_value is not None else existing.current_value)
    else:
        original_value = float(payload.get("current_value", existing.current_value if existing else 0))
    if original_value < 0:
        raise ValueError("金额不能小于 0")
    cny_value, fx_rate, fx_rate_date = _base_currency_value(original_value, currency)
    return cny_value, currency, original_value, fx_rate, fx_rate_date


def create_item(portfolio_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    kind, item_type, category, default_included = _validate_payload(payload)
    as_of = payload.get("value_as_of") or date.today()
    if isinstance(as_of, str):
        as_of = date.fromisoformat(as_of)
    cny_value, currency, original_value, fx_rate, fx_rate_date = _currency_payload_values(payload)
    now = _now()
    item = WealthItem(
        portfolio_id=portfolio_id,
        kind=kind,
        name=str(payload["name"]).strip(),
        item_type=item_type,
        category=category,
        source_type=str(payload.get("source_type") or "MANUAL").upper(),
        sync_mode="MANUAL",
        current_value=cny_value,
        currency=currency,
        original_value=original_value,
        fx_rate_to_cny=fx_rate,
        fx_rate_date=fx_rate_date,
        included_in_net_worth=bool(payload.get("included_in_net_worth", default_included)),
        already_investment_accounted=bool(payload.get("already_investment_accounted", False)),
        value_as_of=as_of,
        last_verified_at=now,
        notes=payload.get("notes") or None,
    )
    session = get_session()
    try:
        session.add(item)
        session.flush()
        session.add(WealthItemSnapshot(item_id=item.id, value=item.current_value, value_as_of=item.value_as_of))
        session.commit()
        item_id = item.id
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    _record_aggregate_snapshot(portfolio_id)
    return get_item(portfolio_id, item_id)


def get_item(portfolio_id: int, item_id: int) -> dict[str, Any]:
    session = get_session()
    try:
        item = session.query(WealthItem).filter_by(id=item_id, portfolio_id=portfolio_id).first()
        if not item:
            raise LookupError("财富项目不存在")
        return _item_to_dict(item, session)
    finally:
        session.close()


def update_item(portfolio_id: int, item_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    session = get_session()
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        item = session.query(WealthItem).filter_by(id=item_id, portfolio_id=portfolio_id).first()
        if not item:
            raise LookupError("财富项目不存在")
        if item_id == 7:
            from backend.services.portfolio_history.hsbc_statement_update import is_managed
            if is_managed(session, item):
                raise ValueError("HSBC_STATEMENT_MANAGED")
        from backend.services.portfolio_history.hang_seng_cn import managed
        if managed(session, item):
            raise ValueError("HANG_SENG_SMS_MANAGED")
        from backend.services.portfolio_history.native_bank_binding import premium_managed
        if premium_managed(session, item):
            raise ValueError("PENSION_PREMIUM_MANAGED")

        if reference := _native_bank_reference(session, item):
            if reference.get("scope") in NATIVE_PROJECTION_SCOPES and reference.get("amount") is not None:
                proposed = payload.get("original_value", payload.get("current_value"))
                if (proposed is not None and round(float(proposed), 2) == round(float(reference["amount"]), 2)
                        and round(float(proposed), 2) != round(float(item.current_value), 2)):
                    raise ValueError("NATIVE_BANK_REFERENCE_CONFIRMATION_REQUIRED")

        merged = {key: getattr(item, key) for key in ("kind", "name", "item_type", "current_value")}
        merged.update(payload)
        kind, item_type, category, _ = _validate_payload(merged)
        as_of = payload.get("value_as_of", item.value_as_of)
        if isinstance(as_of, str):
            as_of = date.fromisoformat(as_of)
        item.kind, item.item_type, item.category = kind, item_type, category
        item.name = str(merged["name"]).strip()
        cny_value, currency, original_value, fx_rate, fx_rate_date = _currency_payload_values(payload, item)
        item.current_value = cny_value
        item.currency = currency
        item.original_value = original_value
        item.fx_rate_to_cny = fx_rate
        item.fx_rate_date = fx_rate_date
        item.value_as_of = as_of
        item.included_in_net_worth = bool(payload.get("included_in_net_worth", item.included_in_net_worth))
        item.already_investment_accounted = bool(payload.get("already_investment_accounted", item.already_investment_accounted))
        item.source_type = str(payload.get("source_type", item.source_type)).upper()
        item.notes = payload.get("notes", item.notes) or None
        item.last_verified_at = _now()
        session.add(WealthItemSnapshot(item_id=item.id, value=item.current_value, value_as_of=item.value_as_of))
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    _record_aggregate_snapshot(portfolio_id)
    return get_item(portfolio_id, item_id)


def delete_item(portfolio_id: int, item_id: int) -> None:
    session = get_session()
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        item = session.query(WealthItem).filter_by(id=item_id, portfolio_id=portfolio_id).first()
        if not item:
            raise LookupError("财富项目不存在")
        if item_id == 7:
            from backend.services.portfolio_history.hsbc_statement_update import is_managed
            if is_managed(session, item):
                raise ValueError("HSBC_STATEMENT_MANAGED")
        from backend.services.portfolio_history.hang_seng_cn import managed
        if managed(session, item):
            raise ValueError("HANG_SENG_SMS_MANAGED")
        from backend.services.portfolio_history.native_bank_binding import premium_managed
        if premium_managed(session, item):
            raise ValueError("PENSION_PREMIUM_MANAGED")

        # SQLite does not necessarily enforce ON DELETE CASCADE in older local DBs.
        session.query(WealthItemSnapshot).filter_by(item_id=item.id).delete()
        session.delete(item)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    _record_aggregate_snapshot(portfolio_id)


def _investment_summary(portfolio_id: int) -> dict[str, Any]:
    summary = portfolio_service.get_summary(portfolio_id)
    if "error" in summary:
        return {"total_assets": 0.0, "total_profit_loss": None, "allocation": {}}
    return summary


def _manual_totals(portfolio_id: int) -> dict[str, float]:
    session = get_session()
    try:
        items = session.query(WealthItem).filter_by(portfolio_id=portfolio_id).all()
        non_investment_assets = 0.0
        pension_benefit_value = 0.0
        reclassified_investment_assets = 0.0
        investment_linked_assets = 0.0
        investment_adjustments = []
        liabilities = 0.0
        by_category: dict[str, float] = {}
        liability_categories: dict[str, float] = {}
        bank_quality = None
        native_quality = []
        native_asset_adjustment = native_liability_adjustment = native_pension_adjustment = 0.0
        for item in items:
            effective = item.included_in_net_worth and not item.already_investment_accounted
            value = item.current_value
            if not item.already_investment_accounted:
                value, _ = projected_valuation(value, item.original_value, item.currency, item.fx_rate_to_cny)
            if bank := _hsbc_balance(session, item):
                value = bank["cny_total"]
                bank_quality = {k: bank[k] for k in ("quality", "statement_date", "issues")}
            if reference := _native_bank_reference(session, item):
                native_quality.append(dict(asset_ref=f"wealth:{item.id}", quality=reference["quality"]))
                if reference.get("scope") in NATIVE_PROJECTION_SCOPES and reference.get("amount") is not None:
                    adjustment = float(reference["amount"]) - float(value or 0)
                    if reference.get("scope") == "PENSION_PREMIUM":
                        native_pension_adjustment += adjustment
                    if effective:
                        if item.kind == "ASSET":
                            native_asset_adjustment += adjustment
                        else:
                            native_liability_adjustment += adjustment
                    value = reference["amount"]
            value = float(value or 0)
            if item.kind == "ASSET":
                if item.already_investment_accounted:
                    # The investment module remains the source of the value.
                    # Remove its amount from ordinary investment assets before
                    # either reclassifying it as a core manual asset or showing
                    # it as a non-core retirement security benefit.
                    investment_linked_assets += value
                    investment_adjustments.append({
                        "wealth_item_id": item.id, "name": item.name,
                        "value": round(value, 2), "item_type": item.item_type,
                        "treatment": "reclassified" if item.included_in_net_worth else "excluded",
                        "value_source": "manual_confirmed", "holding_link_verified": False,
                    })
                if item.item_type in PENSION_SECURITY_ITEM_TYPES and not item.included_in_net_worth:
                    pension_benefit_value += value
                if item.already_investment_accounted and item.included_in_net_worth:
                    # This is a classification link to an investment-account
                    # fact, not a second asset. Shift it out of the ordinary
                    # investment bucket while keeping the global total intact.
                    reclassified_investment_assets += value
                    by_category[item.category] = by_category.get(item.category, 0.0) + value
                    continue
                if effective:
                    non_investment_assets += value
                    by_category[item.category] = by_category.get(item.category, 0.0) + value
            elif effective:
                liabilities += value
                liability_categories[item.category] = liability_categories.get(item.category, 0.0) + value
        return {
            "non_investment_assets": non_investment_assets,
            "pension_benefit_value": pension_benefit_value,
            "reclassified_investment_assets": reclassified_investment_assets,
            "investment_linked_assets": investment_linked_assets,
            "investment_adjustments": investment_adjustments,
            "liabilities": liabilities,
            "asset_categories": by_category,
            "liability_categories": liability_categories,
            **({"hsbc_wealth_quality": bank_quality} if bank_quality else {}),
            **({"native_wealth_quality": native_quality,
                "native_asset_adjustment": native_asset_adjustment,
                "native_liability_adjustment": native_liability_adjustment,
                "native_pension_adjustment": native_pension_adjustment} if native_quality else {}),
        }
    finally:
        session.close()


def _current_totals(portfolio_id: int) -> dict[str, Any]:
    manual = _manual_totals(portfolio_id)
    investment_linked = manual["investment_linked_assets"]
    if investment_linked:
        # The current pension basis is amount-linked. Keep both sides of that
        # calculation on the stored basis until holding identity is verified.
        with use_stored_valuation():
            investment = _investment_summary(portfolio_id)
    else:
        investment = _investment_summary(portfolio_id)
    gross_investment_assets = float(investment.get("total_assets") or 0)
    reclassified = manual["reclassified_investment_assets"]
    if investment_linked > gross_investment_assets:
        raise ValueError("投资账户重分类金额不能超过投资资产总额")
    investment_assets = gross_investment_assets - investment_linked
    # Reclassified values are already present in the investment source of
    # truth; add them back only under their retirement classification.
    total_assets = investment_assets + manual["non_investment_assets"] + reclassified
    total_liabilities = manual["liabilities"]
    return {
        "investment": investment,
        "investment_valuation_basis": "STORED_PENSION_LINK_BASIS" if investment_linked else "CURRENT_AVAILABLE_BASIS",
        "investment_assets": investment_assets,
        "investment_profit_loss": investment.get("total_profit_loss"),
        "gross_investment_assets": gross_investment_assets,
        "reclassified_investment_assets": reclassified,
        "investment_linked_assets": investment_linked,
        "investment_adjustments": manual["investment_adjustments"],
        "non_investment_assets": manual["non_investment_assets"],
        "pension_benefit_value": manual["pension_benefit_value"],
        "total_assets": total_assets,
        "total_liabilities": total_liabilities,
        "net_worth": total_assets - total_liabilities,
        "asset_categories": manual["asset_categories"],
        "liability_categories": manual["liability_categories"],
        **({"hsbc_wealth_quality": manual["hsbc_wealth_quality"]} if "hsbc_wealth_quality" in manual else {}),
        **({key: manual[key] for key in ("native_wealth_quality", "native_asset_adjustment",
                                        "native_liability_adjustment", "native_pension_adjustment")} if "native_wealth_quality" in manual else {}),
    }


def _record_aggregate_snapshot(portfolio_id: int, totals: dict[str, Any] | None = None) -> None:
    totals = _current_totals(portfolio_id) if totals is None else totals
    # The unversioned historical aggregate has no quality/observation field.
    # Preserve the confirmed registration there; reference is live-only.
    if "native_wealth_quality" in totals:
        totals = dict(totals)
        assets = totals.get("native_asset_adjustment", 0)
        liabilities = totals.get("native_liability_adjustment", 0)
        totals["pension_benefit_value"] -= totals.get("native_pension_adjustment", 0)
        totals["total_assets"] -= assets
        totals["non_investment_assets"] -= assets
        totals["total_liabilities"] -= liabilities
        totals["net_worth"] = totals["total_assets"] - totals["total_liabilities"]
    session = get_session()
    try:
        # Append current observations without rewriting historical scope. Repeated
        # reads of unchanged values on the same day must not create duplicates.
        latest = session.query(WealthSnapshot).filter_by(portfolio_id=portfolio_id, analysis_request_id=None).order_by(
            WealthSnapshot.recorded_at.desc(), WealthSnapshot.id.desc()
        ).first()
        fields = ("total_assets", "total_liabilities", "net_worth", "investment_assets",
                  "investment_profit_loss", "non_investment_assets", "pension_benefit_value")
        if latest and latest.recorded_at.date() == date.today() and all(
            getattr(latest, field) == totals[field] for field in fields
        ):
            return
        session.add(WealthSnapshot(
            portfolio_id=portfolio_id,
            total_assets=totals["total_assets"],
            total_liabilities=totals["total_liabilities"],
            net_worth=totals["net_worth"],
            investment_assets=totals["investment_assets"],
            investment_profit_loss=totals["investment_profit_loss"],
            non_investment_assets=totals["non_investment_assets"],
            pension_benefit_value=totals["pension_benefit_value"],
        ))
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _cashflow_for_month(portfolio_id: int, now: date) -> dict[str, Any]:
    """Reuse confirmed consumption economic events without treating absent imports as zero."""
    # The consumption domain is optional in v0.1 and tables can be absent in an old local DB.
    session = get_session()
    try:
        if "consumption_economic_events" not in inspect(session.bind).get_table_names():
            return {"income": None, "expense": None, "surplus": None, "available": False}
        from backend.services.consumption.models import EconomicEvent
        from backend.services.consumption.economic_events import EventType

        start = date(now.year, now.month, 1)
        events = session.query(EconomicEvent).filter(
            EconomicEvent.is_active.is_(True),
            EconomicEvent.analytics_effective_date >= start,
            EconomicEvent.analytics_effective_date <= now,
            EconomicEvent.base_amount.isnot(None),
        ).all()
        if not events:
            return {"income": None, "expense": None, "surplus": None, "available": False}
        income = sum(float(item.base_amount) for item in events if item.event_type == EventType.INCOME.value)
        expense = sum(float(item.base_amount) for item in events if item.event_type == EventType.CONSUMPTION.value)
        return {"income": income, "expense": expense, "surplus": income - expense, "available": True}
    finally:
        session.close()


def _month_start_snapshot(portfolio_id: int, today: date) -> WealthSnapshot | None:
    start = datetime.combine(date(today.year, today.month, 1), time.min)
    session = get_session()
    try:
        return (session.query(WealthSnapshot)
                .filter(WealthSnapshot.portfolio_id == portfolio_id, WealthSnapshot.recorded_at < start,
                        WealthSnapshot.analysis_request_id.is_(None))
                .order_by(WealthSnapshot.recorded_at.desc()).first())
    finally:
        session.close()


def _trend(portfolio_id: int, totals: dict[str, Any], days: int | None) -> list[dict[str, Any]]:
    session = get_session()
    try:
        query = session.query(WealthSnapshot).filter_by(portfolio_id=portfolio_id, analysis_request_id=None)
        if days:
            since = datetime.combine(date.today().fromordinal(date.today().toordinal() - days), time.min)
            query = query.filter(WealthSnapshot.recorded_at >= since)
        points = query.order_by(WealthSnapshot.recorded_at).all()
        # Multiple confirmations in one day are represented by their latest state.
        by_day: dict[str, WealthSnapshot] = {}
        for point in points:
            by_day[point.recorded_at.date().isoformat()] = point
        result = [{"date": day, "net_worth": round(value.net_worth, 2)} for day, value in by_day.items()]
        today_key = date.today().isoformat()
        if result and result[-1]["date"] == today_key:
            # Preserve the stored snapshot for audit history while rendering
            # today's current calculation under the latest accounting scope.
            result[-1]["net_worth"] = round(totals["net_worth"], 2)
        else:
            result.append({"date": today_key, "net_worth": round(totals["net_worth"], 2)})
        return result
    finally:
        session.close()


def get_summary(portfolio_id: int, trend_days: int | None = None, *, record_snapshot=True, include_cashflow=True) -> dict[str, Any]:
    totals = _current_totals(portfolio_id)
    if record_snapshot:
        _record_aggregate_snapshot(portfolio_id, totals)
    today = date.today()
    baseline = _month_start_snapshot(portfolio_id, today)
    monthly_change = round(totals["net_worth"] - baseline.net_worth, 2) if baseline else None
    # Consumption accounts currently have no investment Portfolio binding.
    # Fixed asset views must not attribute global consumption to this scope.
    cashflow = _cashflow_for_month(portfolio_id, today) if include_cashflow else {
        "income": None, "expense": None, "surplus": None, "available": False}
    investment = totals["investment"]
    assets = [
        {"category": "investment", "label": "投资资产", "value": totals["investment_assets"], "source": "investment_account"},
        *[
            {"category": category, "label": _category_label(category), "value": value, "source": "manual"}
            for category, value in totals["asset_categories"].items()
        ],
    ]
    return {
        **({key: investment[key] for key in ("valuation_complete", "valuation_scope", "unvalued_assets")}
           if investment.get("unvalued_assets") else {}),
        **({"hsbc_wealth_quality": totals["hsbc_wealth_quality"]} if "hsbc_wealth_quality" in totals else {}),
        **({"native_wealth_quality": totals["native_wealth_quality"]} if "native_wealth_quality" in totals else {}),
        "net_worth": round(totals["net_worth"], 2),
        "total_assets": round(totals["total_assets"], 2),
        "total_liabilities": round(totals["total_liabilities"], 2),
        "monthly_net_worth_change": monthly_change,
        "investment": {
            "total_assets": round(totals["investment_assets"], 2),
            "total_profit_loss": investment.get("total_profit_loss"),
            "allocation": investment.get("allocation", {}),
            "allocation_scope": "portfolio_before_wealth_adjustments",
            "portfolio_total_assets": round(totals["gross_investment_assets"], 2),
            "adjustments": totals["investment_adjustments"],
            "holding_links_verified": not totals["investment_adjustments"],
            "valuation_basis": totals["investment_valuation_basis"],
            "source": "portfolio_summary",
        },
        "pension_benefit": round(totals["pension_benefit_value"], 2),
        "total_wealth_including_pension_benefit": round(totals["total_assets"] + totals["pension_benefit_value"], 2),
        "asset_breakdown": assets,
        "liability_breakdown": [
            {"category": category, "label": _category_label(category), "value": value}
            for category, value in totals["liability_categories"].items()
        ],
        "attribution": {
            "cash_surplus": cashflow["surplus"],
            "cashflow_available": cashflow["available"],
            "cashflow_income": cashflow["income"],
            "cashflow_expense": cashflow["expense"],
            # The wealth observations have no verified binding to the two 4.7
            # period boundaries. An unaligned gain cannot reconcile this change.
            "investment_return": None,
            "investment_return_available": False,
            "other_adjustment": None,
            "baseline_available": baseline is not None,
        },
        "trend": _trend(portfolio_id, totals, trend_days),
    }


def _category_label(category: str) -> str:
    return {
        "cash_deposits": "现金及存款",
        "retirement_long_term": "养老与长期权益",
        "pension_benefit": "养老保障权益",
        "other_assets": "其他资产",
        "credit_card": "信用卡",
        "consumer_loan": "信用贷",
        "mortgage": "房贷",
        "other_liability": "其他负债",
    }.get(category, category)


def preview_import(filename: str, content: bytes, content_type: str | None) -> dict[str, Any]:
    """Best-effort candidate extraction; persistence is always a separate confirmation."""
    text = ""
    source_type = "PDF" if filename.lower().endswith(".pdf") else "SCREENSHOT"
    if source_type == "PDF":
        try:
            from backend.services.research_service import _extract_pdf_text
            text, _ = _extract_pdf_text(content)
        except Exception:
            text = ""
    searchable = f"{filename}\n{text}".lower()
    matched_type = next((key for key, words in {
        "housing_fund": ("公积金",), "enterprise_annuity": ("企业年金",),
        "personal_pension": ("个人养老金",), "basic_pension": ("养老保险", "社保"),
        "credit_card": ("信用卡",), "consumer_loan": ("信用贷", "消费贷"),
        "mortgage": ("房贷",), "time_deposit": ("定期", "大额存单"),
        "bank_cash": ("活期", "余额", "存款"),
    }.items() if any(word in searchable for word in words)), "other_asset")
    kind = "liability" if matched_type in LIABILITY_TYPES else "asset"
    # A date or page number must never be guessed as a balance.  Only return a
    # candidate where the source itself carries an explicit currency marker.
    amount_match = re.search(r"(?:¥|￥|人民币|rmb)\s*([0-9][0-9,]*(?:\.\d{1,2})?)", text, re.I)
    value = float(amount_match.group(1).replace(",", "")) if amount_match else None
    date_match = re.search(r"(20\d{2})[年\-/](\d{1,2})[月\-/](\d{1,2})", text)
    value_as_of = "-".join((date_match.group(1), date_match.group(2).zfill(2), date_match.group(3).zfill(2))) if date_match else None
    return {
        "requires_confirmation": True,
        "source_type": source_type,
        "draft": {"kind": kind, "item_type": matched_type, "name": filename.rsplit(".", 1)[0], "current_value": value, "value_as_of": value_as_of},
        "message": "已生成候选值，请核对后确认保存。" if value is not None else "未能可靠提取金额，请手工补全后确认保存。",
    }
