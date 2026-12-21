from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as N

from backend.services.portfolio_history import decision_reference as ref
from backend.services.portfolio_history.period_performance_contracts import Period
from backend.services.portfolio_history.weekly_assets import AssetMark
from backend.services.portfolio_history.weekly_returns import Row
from tests.test_period_performance import cash, inputs


def test_reference_does_not_promote_formal_returns_or_principal(monkeypatch):
    start, end = date(2026, 12, 13), date(2026, 12, 20)
    period = Period(start=start, end=end)
    book = N(account_ref='a')
    result = N(effective_period=period, evidence_digest='formal')
    monkeypatch.setattr(ref, 'read_period_inputs', lambda *_: inputs({'a': [cash(100)]}, {'a': [cash(110)]}, start=start, end=end))
    monkeypatch.setattr(ref, 'bound_books', lambda *_: {'IBKR': ('opaque', book)})
    monkeypatch.setattr(ref, 'marks', lambda s,p,f,o,day,r: {key:AssetMark(D(100 if day == start else 110), 'historical reference', {}) for key in ('IBKR','CMB_CHAOCHAOBAO','HSBC_ONE')})
    monkeypatch.setattr(ref, 'account_rows', lambda *_: ([Row('IBKR',D(100),D(110),((start,D(5)),),'verified references')], {}))
    monkeypatch.setattr(ref, 'fx', lambda *args:(start,None,D(7)))
    monkeypatch.setattr(ref, 'priced_sources', lambda *_:([('ABC:US','EQUITY',D(100),D(110),D(10),D(0),'price bridge')],['b'*64],[]))
    out = ref.project(None,1,None,result)
    assert len(out['accounts']) == 6 and result.evidence_digest == 'formal'
    ibkr = out['accounts'][0]['conditional_estimate']
    assert ibkr['performance']['net_investment_gain']['value'] == '5'
    assert ibkr['performance']['net_investment_gain']['status'] == 'ESTIMATED'
    bank = out['accounts'][-1]['bank_approximation']
    assert bank['native_investment_gain'] == '0' and bank['principal_flow'] is None
    assert bank['fx_effect_cny'] is None and bank['currency'] == 'NATIVE_CURRENCIES'
    assert out['accounts'][2]['opening']['status'] == 'UNKNOWN'
    assert out['gross_category_contributions']['EQUITY']['value'] == '10'
    assert out['gross_category_contributions']['EQUITY']['quality'] == 'PARTIAL'
    assert out['gross_instrument_ranking'][0]['instrument_ref'] == 'ABC:US'
    assert out['accounts'][0]['unallocated_diagnostic_difference'] == '-5'
    assert out['gross_price_contributions'][0]['qualification'] == 'GROSS_PRICE_ONLY'


def test_bank_fx_kept_separate_from_native_zero():
    opening = AssetMark(D(80),'opening',{},False,native_balances={'HKD': D(100)},fx_rates={'HKD':D('0.8')})
    closing = AssetMark(D(170),'closing',{},False,native_balances={'HKD': D(200)},fx_rates={'HKD':D('0.85')})
    bank = ref._bank_approximation('HSBC_ONE',opening,closing,[])
    assert bank['native_investment_gain'] == '0'
    assert bank['opening_exposure_fx_reference_cny'] == '5.00'
    assert bank['fx_effect_cny'] is None and bank['principal_flow'] is None
