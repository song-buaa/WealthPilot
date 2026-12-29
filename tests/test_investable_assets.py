"""A-min: frozen synthetic original-owner facts, no DB/Provider/Policy writes."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import socket
import sqlite3

import pytest

from app.asset_views import VIEW_TTL
from backend.services.investable_assets import project_investable_assets
from backend.services.investment_policy.contracts import digest

AT = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
STAMP = AT.isoformat()


@pytest.fixture
def view(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('projection must not perform I/O')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    from backend.services.investment_policy import runtime
    monkeypatch.setattr(runtime, 'resolve', forbidden)
    coverage = {k: dict(status='ABSENT', as_of=STAMP, evidence_refs=['fixture:inventory'], asset_refs=[])
                for k in ['accounts', 'manual_assets', 'pensions', 'gold', 'btc', 'deduplication']}
    coverage['accounts'].update(status='PRESENT', asset_refs=['position:1'])
    coverage['deduplication'].update(status='PRESENT', asset_refs=['position:1'])
    return dict(schema_version='wealthpilot.asset-view.v1', pipeline='u1.1', state='ready',
        portfolio_id=7, snapshot_id='asset-view:v1:1', captured_at=STAMP,
        totals=dict(total_assets=1500, total_liabilities=2000, net_worth=-500),
        views={'get_manual_wealth_items': {'items': []}},
        data_quality=dict(accounts=[dict(account_ref='account_fixture', publication_status='matched',
            last_attempt_status='success', account_synced_at=STAMP, quality='current', complete=True)],
            security_inputs=[dict(id=1, symbol='CASH:CNY', vehicle_type='CASH', currency='CNY',
                market_value_cny='1000.00', account_ref='account_fixture', cash_as_of=STAMP)],
            investable_scope_evidence=dict(schema_version='wealthpilot.investable-scope.v1',
                portfolio_id=7, snapshot_id='asset-view:v1:1', as_of=STAMP, coverage=coverage,
                dispositions={'position:1': dict(state='INCLUDED', reason='FREE_INVESTMENT', evidence_refs=['fixture:purpose'])})))


def project(view, **kw):
    return project_investable_assets(view, portfolio_id=7, snapshot_id='asset-view:v1:1',
                                     snapshot_sha256=digest(view), at=AT, **kw)


def test_qualified_decimal_projection_is_pure_and_not_net_worth(view):
    before = deepcopy(view)
    result = project(view)
    assert result.status == 'QUALIFIED'
    assert result.policy_assets.denominator_cny == Decimal('1000.00')
    assert result.total_assets_cny == 1500 and result.liabilities_cny == 2000
    assert result.net_assets_cny == -500  # Negative net worth does not subtract debt from D.
    assert result.snapshot_sha256 == digest(view)
    assert not result.execution_authorized
    assert view == before
    assert result.policy_assets.bucket_weights == {}  # No B2 classification/targets.


@pytest.mark.parametrize('reason', ['LIVING_CASH', 'EMERGENCY_RESERVE', 'DEBT_RESERVE', 'RESTRICTED'])
def test_known_non_investable_cash_is_excluded_once(view, reason):
    q = view['data_quality']; q['security_inputs'].append({**q['security_inputs'][0], 'id': 2, 'market_value_cny': '123.45'})
    e = q['investable_scope_evidence']; e['coverage']['accounts']['asset_refs'].append('position:2')
    e['coverage']['deduplication']['asset_refs'].append('position:2')
    e['dispositions']['position:2'] = dict(state='EXCLUDED', reason=reason, evidence_refs=['fixture:restriction'])
    result = project(view)
    assert result.status == 'QUALIFIED'
    assert result.policy_assets.denominator_cny == Decimal('1000')
    assert result.assets[1].state == 'EXCLUDED'


@pytest.mark.parametrize('domain', ['accounts', 'manual_assets', 'pensions', 'gold', 'btc', 'deduplication'])
def test_missing_external_or_inventory_coverage_never_means_zero(view, domain):
    view['data_quality']['investable_scope_evidence']['coverage'][domain]['status'] = 'UNKNOWN'
    result = project(view)
    assert result.status == 'UNKNOWN' and result.policy_assets.denominator_cny is None
    assert not result.policy_assets.denominator_qualified


@pytest.mark.parametrize('key,value', [('cash_as_of', None), ('cash_as_of', '2020-01-01T00:00:00Z'),
                                     ('currency', None), ('market_value_cny', 'NaN'),
                                     ('market_value_cny', True), ('market_value_cny', '-1')])
def test_source_data_unknown_cannot_be_overridden_by_purpose_evidence(view, key, value):
    view['data_quality']['security_inputs'][0][key] = value
    assert project(view).policy_assets.denominator_cny is None


@pytest.mark.parametrize('change', [dict(last_attempt_status='failed'), dict(publication_status='unverified'),
                                   dict(account_synced_at='2020-01-01T00:00:00Z'), dict(fill_sync_pending=True),
                                   dict(quality='partial'), dict(complete=False)])
def test_account_failure_and_last_good_remain_unknown(view, change):
    view['data_quality']['accounts'][0].update(change)
    assert project(view).status == 'UNKNOWN'


def test_old_u1_or_client_flags_cannot_establish_qualification(view):
    del view['data_quality']['investable_scope_evidence']
    view['data_quality'].update(can_propose_rebalance=True, policy_asset_qualification={'denominator_qualified': True})
    result = project(view)
    assert result.policy_assets.denominator_cny is None
    assert all(row.state == 'UNKNOWN' for row in result.assets)


def test_snapshot_scope_hash_and_clock_bindings(view):
    args = dict(portfolio_id=7, snapshot_id=view['snapshot_id'], snapshot_sha256=digest(view), at=AT)
    for change, error in [(dict(portfolio_id=8), 'SCOPE'), (dict(snapshot_id='asset-view:v1:2'), 'SCOPE'),
                           (dict(snapshot_sha256='0'*64), 'HASH'), (dict(at=AT.replace(tzinfo=None)), 'CLOCK')]:
        with pytest.raises(ValueError, match=error):
            project_investable_assets(view, **{**args, **change})
    view['totals']['total_assets'] = 999
    with pytest.raises(ValueError, match='HASH'):
        project_investable_assets(view, **args)


def test_evidence_scope_and_duplicate_rows_fail_closed(view):
    view['data_quality']['investable_scope_evidence']['portfolio_id'] = 8
    with pytest.raises(ValueError, match='EVIDENCE_SCOPE'):
        project(view)
    view['data_quality']['investable_scope_evidence']['portfolio_id'] = 7
    view['data_quality']['security_inputs'] *= 2
    with pytest.raises(ValueError, match='DUPLICATE'):
        project(view)


def test_source_clock_not_rejuvenated_by_fresh_receipt(view):
    view['captured_at'] = (AT-timedelta(seconds=301)).isoformat()
    assert project(view).status == 'QUALIFIED'
    assert project(view, strategic=False).status == 'UNKNOWN'
    view['captured_at'] = (AT-timedelta(seconds=VIEW_TTL+1)).isoformat()
    assert project(view).status == 'UNKNOWN'


def pension(view, links):
    row = dict(id=10, kind='asset', item_type='personal_pension', current_value=20,
               currency='CNY', value_as_of='2026-11-02', quality_issues=[], already_investment_accounted=True)
    view['views']['get_manual_wealth_items']['items'].append(row)
    e = view['data_quality']['investable_scope_evidence']
    e['coverage']['deduplication']['asset_refs'].append('wealth:10')
    for domain in ['manual_assets', 'pensions']:
        e['coverage'][domain].update(status='PRESENT', asset_refs=['wealth:10'])
    e['dispositions']['wealth:10'] = dict(state='EXCLUDED', reason='DUPLICATE', evidence_refs=['fixture:pension'])
    e['pension_links'] = {'wealth:10': links}


@pytest.mark.parametrize('links', [[], ['position:999'], ['position:1', 'position:1']])
def test_pension_amount_dedup_does_not_prove_holding_identity(view, links):
    pension(view, links)
    result = project(view)
    assert result.status == 'UNKNOWN'
    assert 'PENSION_HOLDING_LINK_UNVERIFIED' in result.policy_assets.issues


def test_verified_pension_mapping_excludes_restricted_holding_and_duplicate_amount(view):
    q = view['data_quality']; q['security_inputs'].append({**q['security_inputs'][0], 'id': 2, 'market_value_cny': 20})
    e = q['investable_scope_evidence']; e['coverage']['accounts']['asset_refs'].append('position:2')
    e['coverage']['deduplication']['asset_refs'].append('position:2')
    e['dispositions']['position:2'] = dict(state='EXCLUDED', reason='PENSION', evidence_refs=['fixture:restricted-pension'])
    pension(view, ['position:2'])
    result = project(view)
    assert result.status == 'QUALIFIED'
    assert result.policy_assets.denominator_cny == 1000


def test_linked_pension_holding_cannot_remain_freely_investable(view):
    pension(view, ['position:1'])
    result = project(view)
    assert result.status == 'UNKNOWN'
    assert result.policy_assets.denominator_cny is None
    assert not result.policy_assets.pension_exclusion_verified
    assert result.assets[0].state == 'UNKNOWN'


def test_known_manual_pension_cannot_be_claimed_as_free_investment(view):
    pension(view, ['position:1'])
    row = view['views']['get_manual_wealth_items']['items'][0]
    row.update(already_investment_accounted=False, last_verified_at=STAMP)
    evidence = view['data_quality']['investable_scope_evidence']
    evidence['pension_links'] = {}
    evidence['dispositions']['wealth:10'].update(state='INCLUDED', reason='FREE_INVESTMENT')
    result = project(view)
    assert result.status == 'UNKNOWN'
    assert result.policy_assets.denominator_cny is None
    assert not result.policy_assets.pension_exclusion_verified
    assert result.assets[1].state == 'UNKNOWN'


def test_fx_source_quality_and_native_currency_are_not_assumed(view):
    row = view['data_quality']['security_inputs'][0]
    row.update(currency='USD', original_currency='USD', fx_rate_to_cny=7,
               fx_rate_date='2026-11-02', fx_quality='unverified')
    assert project(view).status == 'UNKNOWN'
    row['fx_quality'] = 'current'
    assert project(view).status == 'QUALIFIED'
    # A known previous fixing remains usable, including during provider outages.
    row.update(fx_rate_date='2020-01-01', fx_quality='stale')
    assert project(view).status == 'QUALIFIED'
    row['fx_rate_date'] = '2099-01-01'
    assert project(view).status == 'UNKNOWN'


def test_decimal_addition_preserves_source_precision(view):
    q = view['data_quality']; q['security_inputs'][0]['market_value_cny'] = '0.1'
    q['security_inputs'].append({**q['security_inputs'][0], 'id': 2, 'market_value_cny': '0.2'})
    e = q['investable_scope_evidence']; e['coverage']['accounts']['asset_refs'].append('position:2')
    e['coverage']['deduplication']['asset_refs'].append('position:2')
    e['dispositions']['position:2'] = e['dispositions']['position:1'].copy()
    assert project(view).policy_assets.denominator_cny == Decimal('0.3')


def test_manual_debt_age_does_not_replace_real_net_worth_quality_checks(view):
    view['views']['get_manual_wealth_items']['items'].append(dict(id=20, kind='liability',
        current_value=2000, currency='CNY', value_as_of='2020-01-01', quality_issues=['MANUAL_VALUE_STALE']))
    result = project(view)
    assert result.status == 'QUALIFIED' and result.policy_assets.denominator_cny == 1000
    assert result.net_assets_cny == -500 and result.wealth_totals_status == 'OBSERVED'
    view['views']['get_manual_wealth_items']['items'][-1]['quality_issues'] = ['MANUAL_FX_UNVERIFIED']
    assert project(view).net_assets_cny is None
    assert project(view).policy_assets.denominator_cny == 1000


def test_missing_purpose_or_empty_evidence_stays_unknown(view):
    e = view['data_quality']['investable_scope_evidence']
    e['dispositions']['position:1']['evidence_refs'] = []
    assert project(view).status == 'UNKNOWN'
    del e['dispositions']['position:1']
    assert project(view).status == 'UNKNOWN'


def test_manual_free_asset_and_restricted_pension_use_original_wealth_values(view):
    manual = view['views']['get_manual_wealth_items']['items']
    manual.extend([dict(id=10, kind='asset', item_type='bank_cash', current_value='12.34',
                       currency='CNY', value_as_of='2026-11-02', last_verified_at=STAMP, quality_issues=[]),
                   dict(id=11, kind='asset', item_type='personal_pension', current_value='99',
                       currency='CNY', value_as_of='2026-11-02', last_verified_at=STAMP, quality_issues=[])])
    e = view['data_quality']['investable_scope_evidence']
    e['coverage']['manual_assets'].update(status='PRESENT', asset_refs=['wealth:10', 'wealth:11'])
    e['coverage']['pensions'].update(status='PRESENT', asset_refs=['wealth:11'])
    e['coverage']['deduplication']['asset_refs'].extend(['wealth:10', 'wealth:11'])
    e['dispositions']['wealth:10'] = dict(state='INCLUDED', reason='FREE_INVESTMENT', evidence_refs=['fixture:bank'])
    e['dispositions']['wealth:11'] = dict(state='EXCLUDED', reason='PENSION', evidence_refs=['fixture:pension'])
    assert project(view).policy_assets.denominator_cny == Decimal('1012.34')
    manual[0].update(value_as_of='2020-01-01', last_verified_at='2020-01-01', quality_issues=['MANUAL_VALUE_STALE'])
    assert project(view).policy_assets.denominator_cny == Decimal('1012.34')
    manual[0]['current_value'] = None
    assert project(view).policy_assets.denominator_cny is None


def test_invalid_freeform_qualifying_flag_is_rejected(view):
    e = view['data_quality']['investable_scope_evidence']
    e['denominator_qualified'] = True
    assert project(view).status == 'UNKNOWN'


def test_equity_source_price_time_reuses_original_calendar_qualification(view):
    row = view['data_quality']['security_inputs'][0]
    row.update(symbol='TSLA:US', vehicle_type='COMMON_STOCK', positions_as_of=STAMP,
               price_as_of=STAMP)
    assert project(view).status == 'QUALIFIED'
    row['price_as_of'] = '2020-01-01'
    assert project(view).status == 'UNKNOWN'


def test_cash_only_exclusion_cannot_hide_an_equity_holding(view):
    row = view['data_quality']['security_inputs'][0]
    row.update(symbol='TSLA:US', vehicle_type='COMMON_STOCK')
    e = view['data_quality']['investable_scope_evidence']
    e['dispositions']['position:1'].update(state='EXCLUDED', reason='DEBT_RESERVE')
    result = project(view)
    assert result.status == 'UNKNOWN'
    assert 'ASSET_EXCLUSION_NOT_APPLICABLE' in result.assets[0].issues


def test_failed_account_cannot_be_hidden_by_excluding_its_observed_rows(view):
    q = view['data_quality']
    q['accounts'].append(dict(account_ref='account_unknown', publication_status='matched',
        last_attempt_status='failed', account_synced_at=STAMP, quality='current', complete=True))
    q['security_inputs'].append({**q['security_inputs'][0], 'id': 2, 'account_ref': 'account_unknown'})
    e = q['investable_scope_evidence']
    for domain in ['accounts', 'deduplication']:
        e['coverage'][domain]['asset_refs'].append('position:2')
    e['dispositions']['position:2'] = dict(state='EXCLUDED', reason='RESTRICTED', evidence_refs=['fixture:restricted'])
    assert project(view).status == 'UNKNOWN'


@pytest.mark.parametrize(('broker', 'source', 'clock', 'warning'), [
    ('snowball', 'ibkr_account_download', 'queried_at', 'BROKER_VALUATION_TIME_UNKNOWN'),
    ('binance', 'binance_spot_account', 'account_response_at', 'BINANCE_SOURCE_EFFECTIVE_TIME_UNKNOWN'),
])
def test_complete_native_read_can_prove_cash_observation_without_claiming_source_as_of(
        view, broker, source, clock, warning):
    observed = (AT - timedelta(hours=25)).isoformat()
    account = view['data_quality']['accounts'][0]
    account.update(broker=broker, source=source, quality='partial', issues=[warning],
                   last_attempt_id=17, last_good_run_id=17, account_synced_at=observed)
    account[clock] = (AT - timedelta(hours=25, seconds=1)).isoformat()
    row = view['data_quality']['security_inputs'][0]
    row['cash_as_of'] = None

    assert project(view).status == 'QUALIFIED'
    assert row['cash_as_of'] is None
    assert project(view, strategic=False).status == 'UNKNOWN'

    for change in (dict(complete=False), dict(fill_sync_pending=True), dict(last_attempt_id=18),
                   dict(issues=[warning, 'UNEXPLAINED_PARTIAL']), dict(source='other'),
                   {clock: None}, {clock: (AT - timedelta(hours=37)).isoformat()},
                   {clock: (AT + timedelta(seconds=1)).isoformat()}):
        baseline = account.copy()
        account.update(change)
        assert project(view).status == 'UNKNOWN'
        account.clear()
        account.update(baseline)

    row['cash_as_of'] = (AT + timedelta(seconds=1)).isoformat()
    assert project(view).status == 'UNKNOWN'
    row['cash_as_of'] = None
    account[clock] = (AT - timedelta(hours=36) + timedelta(seconds=15)).isoformat()
    assert project(view).valid_until == AT + timedelta(seconds=15)
    if broker == 'binance':
        account['issues'].append('BINANCE_NON_SPOT_WALLETS_NOT_COVERED')
        assert project(view).status == 'UNKNOWN'


def test_allocation_accepts_latest_completed_equity_close_during_next_session(view):
    from backend.services.execution_plan.market_hours import valuation_quality

    row = view['data_quality']['security_inputs'][0]
    row.update(symbol='TSLA:US', vehicle_type='COMMON_STOCK', positions_as_of=STAMP,
               price_as_of='2026-10-30', price_time_basis='close')
    assert project(view).status == 'QUALIFIED'
    assert valuation_quality(row['price_as_of'], 'US', at=AT, basis='close')['status'] == 'stale'
    row['price_as_of'] = '2026-10-29'
    assert project(view).status == 'UNKNOWN'


def test_btc_allocation_requires_a_real_price_basis_and_remains_separate_from_live_quote(view):
    from backend.services.execution_plan.market_hours import valuation_quality

    stamp = (AT - timedelta(hours=12)).isoformat()
    row = view['data_quality']['security_inputs'][0]
    row.update(symbol='BTC:CRYPTO', vehicle_type='CRYPTO', positions_as_of=STAMP, price_as_of=stamp)
    assert project(view).status == 'UNKNOWN'
    row['price_time_basis'] = 'last_trade'
    assert project(view).status == 'QUALIFIED'
    assert valuation_quality(stamp, 'CRYPTO', at=AT, basis='last_trade')['status'] == 'stale'
    row['price_as_of'] = (AT - timedelta(hours=25)).isoformat()
    assert project(view).status == 'UNKNOWN'


def test_registered_scope_keeps_pension_liability_and_unclassified_distinct(view):
    from backend.services.investment_policy.contracts import REGISTERED_ASSETS

    q = view["data_quality"]
    q.pop("investable_scope_evidence")
    q["accounts"][0].update(last_attempt_status="failed", complete=False)
    q["security_inputs"].append(dict(id=2, symbol="CASH-USD:US", vehicle_type="CASH",
        account_ref="account_fixture", currency="USD", original_currency="USD", market_value_cny="-70",
        fx_rate_to_cny="7", fx_rate_date="2026-10-10"))
    manual = view["views"]["get_manual_wealth_items"]["items"]
    manual.extend(dict(id=i, kind=kind, item_type=typ, currency="CNY", current_value=value)
                  for i, kind, typ, value in (
                      (1, "asset", "bank_cash", 90), (2, "asset", "housing_fund", 15),
                      (3, "asset", "personal_pension", 30), (4, "liability", "consumer_loan", 2000)))
    result = project(view, denominator_basis=REGISTERED_ASSETS)
    assert result.policy_assets.denominator_cny == Decimal("1105")
    assert result.total_assets_cny == Decimal("1135") and result.liabilities_cny == Decimal("2000")
    assert result.negative_cash_liability_cny == Decimal("70")
    assert "ACCOUNT_LAST_GOOD_OR_INVENTORY_UNVERIFIED" in result.policy_assets.issues
    assert not result.execution_authorized and not result.policy_assets.coverage_evidence
    assert project(view).policy_assets.denominator_cny is None
    manual.pop(1)
    assert project(view, denominator_basis=REGISTERED_ASSETS).policy_assets.denominator_cny == Decimal("1090")


def test_registered_scope_uses_frozen_reference_with_checked_fallback(view):
    from backend.services.investment_policy.contracts import REGISTERED_ASSETS

    row = view["data_quality"]["security_inputs"][0]
    row.update(symbol="SYN:US", vehicle_type="COMMON_STOCK", market_value_cny=1100, quantity=2,
               currency="USD", original_currency="USD", fx_rate_to_cny=7, fx_rate_date="2026-10-10")
    row["market_valuation"] = dict(currency="USD", price=100, fx_rate_date="2026-10-10",
        reference_value_cny=1400, freshness="RECENT_CLOSE", source="test",
        price_as_of="2026-10-30", original_value_basis="FROZEN_QUANTITY")
    assert project(view, denominator_basis=REGISTERED_ASSETS).policy_assets.denominator_cny == 1400
    row["market_valuation"]["currency"] = "HKD"
    assert project(view, denominator_basis=REGISTERED_ASSETS).policy_assets.denominator_cny is None
    del row["market_valuation"]
    fallback = project(view, denominator_basis=REGISTERED_ASSETS)
    assert fallback.policy_assets.denominator_cny == 1100
    assert "STORED_BROKER_VALUATION_FALLBACK" in fallback.policy_assets.issues


@pytest.mark.parametrize("failure", ["duplicate", "publication", "fill", "fx", "identity", "pension", "earn"])
def test_registered_scope_keeps_real_blockers(view, failure):
    from backend.services.investment_policy.contracts import REGISTERED_ASSETS

    q = view["data_quality"]
    q.pop("investable_scope_evidence")
    row = q["security_inputs"][0]
    if failure == "duplicate":
        q["security_inputs"].append(dict(row, id=99))
    elif failure == "publication":
        q["accounts"][0]["publication_status"] = "diverged"
    elif failure == "fill":
        q["accounts"][0]["fill_sync_pending"] = True
    elif failure == "fx":
        row.update(currency="HKD", fx_rate_to_cny=0.9, fx_rate_date="2027-01-01")
    elif failure == "identity":
        row.update(broker="tiger", symbol="SYN:AAA", vehicle_type="COMMON_STOCK")
    elif failure == "earn":
        q.setdefault("issues", []).append("BINANCE_EARN_VALUATION_RECONCILIATION_REQUIRED")
    else:
        view["views"]["get_manual_wealth_items"]["items"].append(dict(id=3, kind="asset",
           item_type="personal_pension", currency="CNY", current_value=500, already_investment_accounted=True))
    assert project(view, denominator_basis=REGISTERED_ASSETS).policy_assets.denominator_cny is None


def test_liquid_registered_scope_reuses_bank_purpose_and_preserves_old_projection(view):
    from backend.services.investment_policy.contracts import REGISTERED_ASSETS, REGISTERED_LIQUID_ASSETS

    quality = view["data_quality"]
    a, row = quality["accounts"][0], quality["security_inputs"][0]
    a.update(broker="fixture_existing_adapter", last_good_run_id=10)
    row.update(broker=a["broker"], segment="投资")
    quality["accounts"].append({**a, "account_ref": "new_account", "broker": "future_adapter"})
    quality["security_inputs"].extend([
        {**row, "id": 2, "account_ref": "new_account", "broker": "future_adapter", "market_value_cny": "30"},
        {**row, "id": 3, "symbol": "CASH:USD", "market_value_cny": "-10"},
        {**row, "id": 4, "symbol": "RETIREMENT:US", "segment": "养老", "market_value_cny": "300"},
    ])
    view["views"]["get_manual_wealth_items"]["items"] = [
        dict(id=1, kind="asset", item_type="housing_fund", current_value="100", currency="CNY"),
        dict(id=2, kind="asset", item_type="bank_cash", current_value="50", currency="CNY"),
    ]
    quality["investable_scope_evidence"]["dispositions"]["wealth:2"] = {
        "state": "EXCLUDED", "reason": "LIVING_CASH", "evidence_refs": ["fixture:owner-purpose"],
    }
    view.setdefault("internal", {})["registered_bank_scope"] = {
        "portfolio_id": view["portfolio_id"], "snapshot_id": view["snapshot_id"],
        "dispositions": {"wealth:2": quality["investable_scope_evidence"]["dispositions"]["wealth:2"]},
    }
    old = project(view, denominator_basis=REGISTERED_ASSETS)
    new = project(view, denominator_basis=REGISTERED_LIQUID_ASSETS)
    assert old.policy_assets.denominator_cny == Decimal(1180)
    assert new.policy_assets.denominator_cny == Decimal(1080)
    assert new.negative_cash_liability_cny == Decimal(10)
    assert new.total_assets_cny == Decimal(view["totals"]["total_assets"])
    assert new.net_assets_cny == Decimal(view["totals"]["net_worth"])
    dispositions = {row.source_ref: (row.state, row.reason) for row in new.assets}
    assert dispositions["wealth:1"] == ("EXCLUDED", "HOUSING_FUND")
    assert dispositions["wealth:2"] == ("INCLUDED", "LIVING_CASH")
    assert dispositions["position:4"] == ("EXCLUDED", "PENSION")
    assert dispositions["position:2"][0] == "INCLUDED"
    del view["internal"]["registered_bank_scope"]["dispositions"]["wealth:2"]
    uncertain = project(view, denominator_basis=REGISTERED_LIQUID_ASSETS)
    assert uncertain.policy_assets.denominator_cny is None
    assert "wealth:2:REGISTERED_LIQUID_SCOPE_REVIEW_REQUIRED" in uncertain.policy_assets.issues


@pytest.mark.parametrize("balance", [None, "0"])
def test_guojin_missing_cash_account_blocks_registered_total_not_other_rows(view, balance):
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS
    view["data_quality"]["accounts"][0].update(broker="tiger", last_good_run_id=10)
    view["data_quality"]["security_inputs"][0].update(broker="tiger", segment="投资")
    view["data_quality"]["accounts"].append(dict(account_ref="account_empty", broker="guojin",
        source="guojin_manual_market", cash_balance_cny=balance, complete=balance is not None,
        publication_status="matched", account_synced_at=STAMP))
    result = project(view, denominator_basis=REGISTERED_LIQUID_ASSETS)
    assert result.known_registered_assets_cny == 1000
    assert result.policy_assets.denominator_qualified == (balance is not None)
    if balance is None:
        assert "GUOJIN_CASH_BALANCE_UNKNOWN" in result.policy_assets.issues
        assert result.total_assets_cny is result.net_assets_cny is result.policy_assets.denominator_cny is None


@pytest.mark.parametrize("source", ["top", "account", "row"])
def test_binance_gap_cannot_qualify_a_known_subtotal(view, source):
    from backend.services.investment_policy.contracts import REGISTERED_ASSETS, REGISTERED_LIQUID_ASSETS

    quality = view["data_quality"]
    account = quality["accounts"][0]
    account.update(broker="binance", last_good_run_id=7)
    quality["security_inputs"][0].update(broker="binance", segment="投资")
    if source == "row":
        account["unvalued_assets"] = [{"asset": "LDUSDC", "valuation": "UNKNOWN"}]
    else:
        target = account if source == "account" else quality
        target["issues"] = ["BINANCE_UNVALUED_ASSETS"]
    for mode in (REGISTERED_ASSETS, REGISTERED_LIQUID_ASSETS, "QUALIFIED_INVESTABLE_ASSETS"):
        result = project(view, denominator_basis=mode)
        assert result.policy_assets.denominator_cny is None
        assert "BINANCE_UNVALUED_ASSETS" in result.policy_assets.issues
        assert not result.policy_assets.complete_inventory
        assert result.net_assets_cny is result.total_assets_cny is None
        assert result.wealth_totals_status == "UNKNOWN"
        if mode != "QUALIFIED_INVESTABLE_ASSETS":
            assert result.known_registered_assets_cny == 1000


def test_registered_usdc_requires_native_pair_without_claiming_cash_or_execution(view):
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS
    from backend.services.allocation_service import _classified_amounts

    quality = view["data_quality"]
    account = quality["accounts"][0]
    proof = dict(pair="USDCUSDT", price_as_of=STAMP, price_time_basis="last_trade", age_at_validation_ms=100)
    account.update(broker="binance", source="binance_spot_account", last_good_run_id=7, last_attempt_id=7,
                   account_response_at=STAMP, asset_price_times={"USDC:CRYPTO": proof})
    row = quality["security_inputs"][0]
    row.update(broker="binance", symbol="USDC:CRYPTO", security_symbol="USDC:CRYPTO",
               broker_security_type="SPOT_ASSET", vehicle_type="UNKNOWN", economic_asset_class="UNKNOWN",
               original_currency="USDT", security_currency="USDT", currency="USDT", segment="投资",
               price_as_of=STAMP, price_time_basis="last_trade", current_price="0.99", quantity="10",
               market_value_cny="69.30", fx_rate_to_cny="7", fx_rate_date=AT.date().isoformat())
    result = project(view, denominator_basis=REGISTERED_LIQUID_ASSETS)
    assert result.policy_assets.denominator_cny == Decimal("69.30")
    included, buckets, unknown = _classified_amounts(view, result, registered=True)
    assert len(included) == 1 and not any(buckets.values()) and unknown == Decimal("69.30")
    assert not result.execution_authorized
    for target, key, value in [
            (proof, "pair", "BTCUSDT"), (proof, "price_as_of", None), (proof, "age_at_validation_ms", 300001),
            (account, "last_attempt_id", 8), (account, "complete", False),
            (row, "price_as_of", (AT - timedelta(hours=25)).isoformat()),
            (row, "market_value_cny", "70"), (row, "economic_asset_class", "CASH"),
            (row, "broker_security_type", "STABLECOIN"), (row, "symbol", "XYZ:CRYPTO")]:
        old = target[key]
        target[key] = value
        assert project(view, denominator_basis=REGISTERED_LIQUID_ASSETS).policy_assets.denominator_cny is None
        target[key] = old
