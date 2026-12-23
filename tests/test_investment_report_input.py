"""R1 read-only report inputs exercise the existing deterministic calculator."""
from datetime import date, datetime, timezone
from types import SimpleNamespace
import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.services.portfolio_history import report_input as report, period_performance as performance, decision_reference as decision
from tests.test_period_performance import cash, inputs


def test_calendar_and_year_boundary():
    target, starts = report.windows(date(2027, 1, 1))
    assert target["frequency"] == "daily"
    assert set(starts.values()) == {date(2026, 12, 31), date(2026, 12, 1), date(2026, 1, 1)}
    target, starts = report.windows(date(2027, 1, 3))
    assert target['frequency'] == 'weekly' and target['week'] == 53 and target['year'] == 2026
    assert starts['report'] == date(2026, 12, 27)
    assert starts['month_to_date'] == starts['year_to_date'] == date(2027, 1, 1)


@pytest.mark.parametrize('cutoff', [date(2026, 12, 19), date(2026, 12, 20)])
def test_projection_is_read_only_and_preserves_qualification(tmp_path, monkeypatch, cutoff):
    path = tmp_path / 'evidence.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE evidence (id INTEGER)')
    original = path.read_bytes()
    engine = create_engine(f'sqlite:///file:{path}?mode=ro&uri=true')
    observed = datetime(2026, 12, 20, 1, tzinfo=timezone.utc)
    seen = []

    def loader(session, pid, start, end):
        assert pid == 1 and session.connection().exec_driver_sql('PRAGMA query_only').scalar() == 1
        seen.append((start, end))
        return inputs({'a': [cash(100)]}, {'a': [cash(113)]}, start=start, end=end,
                      unknown=('TIGER', 'GUOJIN', 'BINANCE_SPOT', 'CMB_CHAOCHAOBAO', 'HSBC_ONE'))

    monkeypatch.setattr(performance, '_period_source', lambda: SimpleNamespace(read_period_inputs=loader))
    monkeypatch.setattr(report, 'read_period_inputs', loader)
    monkeypatch.setattr(report, '_account_aliases', lambda *_: {})
    monkeypatch.setattr(decision, 'bound_books', lambda *_: {})
    monkeypatch.setattr(decision, 'marks', lambda *_: {})
    with engine.connect() as conn, Session(bind=conn, join_transaction_mode='rollback_only') as session:
        with pytest.raises(ValueError, match='READ_SNAPSHOT_REQUIRED'):
            report.read_inputs(session, 1, tmp_path, cutoff, at=observed)
        conn.exec_driver_sql('PRAGMA query_only=ON')
        conn.exec_driver_sql('BEGIN')
        out = report.read_inputs(session, 1, tmp_path, cutoff, at=observed)
        primary = out['metrics']['report']
        assert len(primary['sources']) == 6
        assert primary['portfolio']['net_investment_gain']['status'] == 'UNKNOWN'
        assert primary['portfolio']['modified_dietz']['value'] is None
        assert primary['conditional_estimates'] == []
        assert out['evidence'][0]['digest'] == primary['evidence_digest']
        assert primary['trade_activity']['known_execution_count'] == 0
        assert primary['trade_activity']['status'] == 'UNKNOWN'
        assert out['evidence'][-1]['digest'] == report.digest(primary['trade_activity'])
        assert report.read_inputs(session, 1, tmp_path, cutoff, at=observed)['input_digest'] == out['input_digest']
        assert out['period']['end_exclusive'] == cutoff.isoformat()
        assert out['weekly_candidate'] == ({'status': 'UNAVAILABLE'} if cutoff.weekday() == 6 else None)
        assert {end for _, end in seen} == {cutoff}
        assert conn.connection.driver_connection.total_changes == 0
    assert path.read_bytes() == original
    assert list(tmp_path.glob('*.json')) == []


def test_cutoff_and_binding_rejections(tmp_path, monkeypatch):
    from app import shared_sqlite
    from pocs.poc02_wealth_mcp.reader import ReadError
    cutoff = date(2026, 12, 20)
    with pytest.raises(ValueError, match='CUTOFF_NOT_CLOSED'):
        report.read_inputs(None, 1, tmp_path, cutoff, at=datetime(2026, 12, 19, 15, tzinfo=timezone.utc))
    monkeypatch.setattr(shared_sqlite, 'load_contract', lambda *_: {'portfolio_id': 2})
    with pytest.raises(ReadError, match='PORTFOLIO_NOT_FOUND'):
        report.read_report_inputs(tmp_path/'missing.db', 1, cutoff, database_contract=tmp_path/'contract.json')


def test_cumulative_limit_does_not_hide_primary_and_old_report_is_candidate(tmp_path, monkeypatch):
    cutoff = date(2026, 12, 20)
    start = date(2026, 12, 13)
    def loader(session, pid, begin, end):
        if begin < start:
            raise ValueError('PERIOD_INPUTS_LIMIT')
        return inputs({'a': [cash(100)]}, {'a': [cash(113)]}, start=begin, end=end)
    monkeypatch.setattr(performance, '_period_source', lambda: SimpleNamespace(read_period_inputs=loader))
    monkeypatch.setattr(report, 'read_period_inputs', loader)
    monkeypatch.setattr(report, '_account_aliases', lambda *_: {})
    monkeypatch.setattr(decision, 'bound_books', lambda *_: {})
    monkeypatch.setattr(decision, 'marks', lambda *_: {})
    monkeypatch.setattr(report, '_weekly_candidate', lambda *_: {
        'status': 'CANDIDATE_ONLY', 'markdown': 'Legacy evidence',
        'metadata': {'record_id': 'legacy', 'version': 2, 'sha256': 'a'*64}})
    engine = create_engine('sqlite://')
    with engine.connect() as conn, Session(bind=conn, join_transaction_mode='rollback_only') as session:
        conn.exec_driver_sql('PRAGMA query_only=ON')
        conn.exec_driver_sql('BEGIN')
        out = report.read_inputs(session, 1, tmp_path, cutoff, at=datetime(2026, 12, 20, 1, tzinfo=timezone.utc))
        assert out['metrics']['month_to_date']['reason'] == 'PERIOD_INPUTS_LIMIT'
        assert out['metrics']['year_to_date']['effective_period'] is None
        assert out['metrics']['report']['effective_period']['start'] == start.isoformat()
        assert out['weekly_candidate']['status'] == 'CANDIDATE_ONLY'
        assert out['evidence'][-1]['kind'] == 'legacy_automated_weekly_candidate'
        assert out['evidence'][-1]['version'] == 2
