from datetime import date, datetime, timezone
from types import SimpleNamespace

from backend.services.portfolio_history import report_trades as trades
from backend.services.portfolio_history.period_inputs import _opaque
from backend.services.portfolio_history.query import history_account_ref
from backend.services.portfolio_history.period_performance_contracts import PeriodInputsV1
from tests.test_period_performance import cash, inputs


def test_report_trade_facts_coverage_and_broker_pnl(monkeypatch):
    start, end = date(2026, 12, 18), date(2026, 12, 19)
    owner = history_account_ref(1, 'ibkr', 'native')
    event = dict(event_ref='sell', source_type='IBKR', account_ref='a', kind='EXECUTION', quality='FACT',
                 direction='SELL', source_event_id=_opaque('IBKR', 'a', 'fill'), business_date='2026-12-18',
                 event_at='2026-12-18T10:27:31+00:00', date_precision='INSTANT', instrument_ref='ANT:US',
                 quantity='4', price='150', multiplier='1', currency='USD', commission='1', commission_currency='USD', taxes='0')
    raw = PeriodInputsV1.model_validate(inputs({'a': [cash(100)]}, {'a': [cash(100)]}, start=start, end=end))
    proof = dict(source='ibkr_flex', source_sha256='a'*64)
    item = dict(kind='EXECUTION', external_id='fill', account_ref=owner, broker='ibkr', source='ibkr_flex',
                broker_realized_pnl='-12.5', evidence_sources=[proof])
    history = dict(items=[item], attribution=[], coverage=[dict(**proof, account_ref=owner, scope='account',
        coverage_start='2026-12-17T16:00:00+00:00', coverage_end='2026-12-18T16:00:00+00:00', complete_executions=False)],
        uncertain_events=[], issues=[])
    monkeypatch.setattr(trades, 'query', lambda *args, **kwargs: history)
    result = trades.project(None, 1, raw, {'events': [event]}, start, end, {('IBKR', 'native'): {'a'}})
    assert len(result['coverage']) == 6 and result['known_execution_count'] == 1
    row = result['executions'][0]
    assert row['realized_pnl']['amount'] == '-12.5' and row['gross_calculated_amount'] == '600'
    assert row['executed_at_bjt'].startswith('2026-12-18T18:27:31')
    assert result['coverage'][0]['status'] == 'PARTIAL'
    assert result['coverage'][0]['no_execution_confirmed'] is None
    assert sum(c['status'] == 'NOT_APPLICABLE' for c in result['coverage']) == 2


def test_complete_coverage_is_contiguous_and_no_activity_is_not_inferred(monkeypatch):
    start, end = date(2026, 12, 18), date(2026, 12, 19)
    owner = history_account_ref(1, 'ibkr', 'native')
    raw = PeriodInputsV1.model_validate(inputs({'a': [cash(100)]}, {'a': [cash(100)]}, start=start, end=end))
    def proof(left, right):
        return dict(source='ibkr_flex', source_sha256='a'*64, account_ref=owner, scope='account',
                    coverage_start=left, coverage_end=right, complete_executions=True)
    history = dict(items=[], attribution=[], coverage=[proof('2026-12-17T16:00:00+00:00','2026-12-18T08:00:00+00:00'),
        proof('2026-12-18T09:00:00+00:00','2026-12-18T16:00:00+00:00')], uncertain_events=[], issues=[])
    monkeypatch.setattr(trades, 'query', lambda *args, **kwargs: history)
    result = trades.project(None, 1, raw, {'events': []}, start, end, {('IBKR', 'native'): {'a'}})
    assert result['coverage'][0]['no_execution_confirmed'] is None
    raw = raw.model_copy(update={'sources': tuple(s.model_copy(update={'identity_coverage': 'COMPLETE'}) if s.source == 'IBKR' else s for s in raw.sources)})
    history['coverage'][1]['coverage_start'] = '2026-12-18T08:00:00+00:00'
    complete = trades.project(None, 1, raw, {'events': []}, start, end, {('IBKR', 'native'): {'a'}})
    assert complete['coverage'][0]['status'] == 'COMPLETE'
    assert complete['coverage'][0]['no_execution_confirmed'] is True
    assert trades._covers([(datetime.fromisoformat('2026-12-17T16:00:00+00:00'), datetime.fromisoformat('2026-12-18T16:00:00+00:00'))],
                         trades.boundary(start), trades.boundary(end))


def test_bound_execution_does_not_require_common_asset_boundary(monkeypatch):
    start, end = date(2026, 12, 3), date(2026, 12, 4)
    owner = history_account_ref(1, 'binance', 'native')
    raw = PeriodInputsV1.model_validate(inputs({}, {}, start=start, end=end))
    proof = dict(import_id='receipt', source='binance_spot', source_sha256='a'*64)
    item = dict(kind='EXECUTION', external_id='fill', account_ref=owner, broker='binance', source='binance_spot',
                source_channel='binance_spot', source_trade_id=0, symbol='BTC:CRYPTO', side='BUY', quantity='0.01', price='100', multiplier='1',
                currency='USD', quote_quantity='1', quote_asset='USDT', time_precision='instant',
                executed_at='2026-12-02T16:00:00+00:00', evidence_sources=[proof])
    history = dict(items=[item, {**item, 'external_id': 'next', 'executed_at': '2026-12-03T16:00:00+00:00'}],
                   attribution=[], coverage=[], uncertain_events=[], issues=[])
    monkeypatch.setattr(trades, 'query', lambda *args, **kwargs: history)
    result = trades.project(None, 1, raw, {'events': []}, start, end, {('BINANCE_SPOT', 'native'): {'d'}})
    assert result['known_execution_count'] == 1
    assert result['executions'][0]['source_reported_quote_amount'] == '1'
    assert result['executions'][0]['source_amount_currency'] == 'USDT'
    assert result['executions'][0]['currency'] == 'USD'
    assert result['executions'][0]['broker_execution_id'] == 0
    assert result['executions'][0]['buy_since_fill_pnl']['status'] == 'UNKNOWN'
    assert result['coverage'][3]['status'] == 'PARTIAL'


def test_buy_mark_only_retained_quantity_and_qualified_price():
    from decimal import Decimal
    from tests.test_period_performance import stock
    start, end = date(2026, 12, 18), date(2026, 12, 19)
    mark = stock(120, 10, currency='USD', native_market_value='120', source_ref='close',
                 price_at='2026-12-18T15:00:00+00:00', effective_at='2026-12-18T15:00:00+00:00')
    raw = PeriodInputsV1.model_validate(inputs({'a': []}, {'a': [mark]}, start=start, end=end))
    row = dict(account_ref='a', direction='BUY', instrument_ref='ABC:US', currency='USD', quantity='2', multiplier='1',
               price='10', commission_currency='USD', executed_at_utc='2026-12-18T10:00:00+00:00', buy_since_fill_pnl={'status':'UNKNOWN'})
    trades._buy_marks([row], raw, set(), trades.boundary(end))
    assert row['buy_since_fill_pnl']['status'] == 'UNKNOWN'
    trades._buy_marks([row], raw, {'a'}, trades.boundary(end))
    assert Decimal(row['buy_since_fill_pnl']['amount']) == 4
    row['buy_since_fill_pnl']={'status':'UNKNOWN'}
    trades._buy_marks([row, {**row,'direction':'SELL'}], raw, {'a'}, trades.boundary(end))
    assert row['buy_since_fill_pnl']['status'] == 'UNKNOWN'


def test_flex_original_amount_requires_matching_private_bytes_and_execution(tmp_path):
    from hashlib import sha256
    root = tmp_path / 'data/ibkr-flex-private'
    root.mkdir(parents=True)
    data = b'<FlexQueryResponse><FlexStatement accountId="native"><Trades><Trade accountId="native" ibExecID="fill" levelOfDetail="EXECUTION" buySell="SELL" currency="USD" quantity="-4" tradePrice="150" multiplier="1" dateTime="20261218;052731" tradeMoney="600.01" /></Trades></FlexStatement></FlexQueryResponse>'
    digest = sha256(data).hexdigest()
    path = root / (digest + '.xml')
    path.write_bytes(data);path.chmod(0o600)
    item = dict(broker='ibkr', external_id='fill', side='SELL', currency='USD', quantity='4', price='150', multiplier='1',
                executed_at='2026-12-18T10:27:31+00:00', evidence_sources=[dict(source='ibkr_flex',source_sha256=digest)])
    assert trades._flex_quote(tmp_path / 'config', 'native', item, {}) == '600.01'
    assert trades._flex_quote(tmp_path / 'config', 'other', item, {}) is None
    path.write_bytes(data+b' ')
    assert trades._flex_quote(tmp_path / 'config', 'native', item, {}) is None
