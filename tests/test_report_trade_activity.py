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
    assert trades._covers([(datetime.fromisoformat('2026-12-17T16:00:00+00:00'), datetime.fromisoformat('2026-12-18T16:00:00+00:00'))],
                         trades.boundary(start), trades.boundary(end))
