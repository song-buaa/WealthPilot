from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from types import SimpleNamespace

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.manual_wealth_schema import DDL
from backend.services.portfolio_history import bank_decision_facts as bank
from backend.services.portfolio_history.period_performance_contracts import Period


def test_cmb_same_anchor_observed_flow_not_full_principal(monkeypatch):
    period = Period(start=date(2026, 12, 20), end=date(2026, 12, 22))
    rows = [dict(source_ref='in', kind='EXTERNAL_IN', amount='12', business_at='2026-12-21T09:30:00+08:00', time_precision='MINUTE'),
            dict(source_ref='out', kind='EXTERNAL_OUT', amount='2', business_at='2026-12-21T10:00:00+08:00', time_precision='DATE'),
            dict(source_ref='internal', kind='INTERNAL', amount='12', business_at='2026-12-21T10:00:00+08:00', time_precision='DATE')]
    raw = [json.dumps(row) for row in rows]
    opening = dict(audit_ref='anchor', observed_receipt_hashes=[], amount=Decimal(100), applied=[], pending=[], withheld=[])
    closing = dict(opening, observed_receipt_hashes=[], amount=Decimal(110), applied=['in', 'out'])
    # UTC boundary is preceding calendar day; compare local business date.
    monkeypatch.setattr(bank, 'cmb_historical_reference', lambda s, i, cutoff: opening if cutoff.astimezone(bank.BJT).date() == period.start else closing)
    engine = create_engine('sqlite://')
    with Session(engine) as session:
        session.execute(text(DDL))
        for row in raw:
            payload = json.loads(row) | {'baseline_ref': 'anchor'}
            encoded = json.dumps(payload)
            session.execute(text('INSERT INTO manual_wealth_receipts VALUES (1,:key,:key,:at,:raw)'),
                dict(key=bank.EVENT_PREFIX+payload['source_ref'], at='2026-12-21T11:00:00+08:00', raw=encoded))
        closing['observed_receipt_hashes'] = [sha256(json.dumps(json.loads(row) | {'baseline_ref':'anchor'}).encode()).hexdigest() for row in raw]
        result = bank._result('CMB_CHAOCHAOBAO')
        bank._cmb(session, SimpleNamespace(portfolio_id=1), period, result)
        assert result['reconciled_observed_flow'] == Decimal(10)
        assert result['principal_flow'] is None
        assert len(result['observed_flows']) == 2
        closing['withheld'] = ['unverified']
        result = bank._result('CMB_CHAOCHAOBAO')
        bank._cmb(session, SimpleNamespace(portfolio_id=1), period, result)
        assert result['reconciled_observed_flow'] is None
        assert 'CMB_PENDING_OR_WITHHELD_NOTICES' in result['reasons']
        assert len(result['observed_flows']) == 2


def test_hsbc_same_snapshot_cannot_certify_zero_principal(monkeypatch):
    from backend.services.portfolio_history.models import HistoryEvent, HistoryImport
    period = Period(start=date(2026, 12, 21), end=date(2026, 12, 22))
    endpoint = dict(snapshot_id=1, audit_ref='anchor', receipt_sha256='a'*64,
                    components=[dict(currency='HKD', amount='100')], issues=[], recorded_quality='REFERENCE')
    monkeypatch.setattr(bank, '_hsbc_endpoint', lambda *args: endpoint)
    engine = create_engine('sqlite://')
    HistoryImport.__table__.create(engine)
    HistoryEvent.__table__.create(engine)
    opening = SimpleNamespace(native_balances={'HKD': Decimal(100)}, fx_rates={'HKD': Decimal('.8')}, evidence_refs=('o',))
    closing = SimpleNamespace(native_balances={'HKD': Decimal(100)}, fx_rates={'HKD': Decimal('.81')}, evidence_refs=('c',))
    with Session(engine) as session:
        result = bank._result('HSBC_ONE')
        bank._hsbc(session, SimpleNamespace(portfolio_id=1), period, {}, (), opening, closing, result)
    assert result['principal_flow'] is None
    assert result['reconciled_observed_flow'] is None
    assert result['opening_exposure_fx_reference_cny'] == Decimal(1)
    assert result['flow_fx_reference_cny'] is None
    assert 'HSBC_SAME_SNAPSHOT_NOT_INDEPENDENT_ENDPOINT' in result['reasons']


def test_hsbc_observed_leg_requires_exact_receipt_time_and_component_bridge(monkeypatch):
    from backend.services.portfolio_history.models import HistoryEvent, HistoryImport, PERIOD_NAMESPACE
    from backend.services.portfolio_history.period_performance_contracts import PeriodEvent
    period = Period(start=date(2026, 12, 21), end=date(2026, 12, 22))
    raw = dict(kind='CASH_TRANSFER', direction='IN', business_date='2026-12-21', observed_at='2026-12-21T13:00:00+08:00',
               currency='HKD', native_amount='10', economic_id='fixture-economic-id')
    opening = dict(snapshot_id=1, audit_ref='opening', receipt_sha256='a'*64, issues=[], recorded_quality='REFERENCE',
                   components=[dict(ref='savings', kind='SAVINGS', currency='HKD', amount='100')])
    closing = dict(opening, snapshot_id=2, audit_ref='closing', receipt_sha256='b'*64,
        components=[dict(ref='savings', kind='SAVINGS', currency='HKD', amount='110')],
        applied=[sha256(raw['economic_id'].encode()).hexdigest()])
    monkeypatch.setattr(bank, '_hsbc_endpoint', lambda s, i, d: opening if d == period.start else closing)
    monkeypatch.setattr(bank, 'fx', lambda *a, **kw: (period.start, bank.boundary(period.start), Decimal('.8')))
    event = PeriodEvent(event_ref=bank._opaque('HSBC_ONE', 'wealth:7', 'CASH_TRANSFER', raw['economic_id']),
        account_ref='wealth:7', source_type='HSBC_ONE', kind='CASH_TRANSFER', business_date=period.start,
        cny_amount=None, native_amount=Decimal(10), currency='HKD', quality='FACT', transfer_scope='INTERNAL',
        matched_transfer_leg_ref='counterleg')
    engine = create_engine('sqlite://')
    HistoryImport.__table__.create(engine)
    HistoryEvent.__table__.create(engine)
    with Session(engine) as session:
        receipt = HistoryImport(id='receipt', portfolio_id=1, broker='HSBC_ONE', account_id='wealth:7',
            source=PERIOD_NAMESPACE+'hsbc-gmail', digest='c'*64, imported_at='2026-12-21T15:00:00+08:00',
            coverage_start='2026-12-21', coverage_end='2026-12-22', evidence_json='{}')
        session.add(receipt)
        session.add(HistoryEvent(portfolio_id=1, broker='HSBC_ONE', account_id='wealth:7', kind='event', external_id='fixture',
            instrument_key='', symbol='', currency='HKD', executed_at='2026-12-21', import_id='receipt', payload_json=json.dumps(raw)))
        session.flush()
        result = bank._result('HSBC_ONE')
        bank._hsbc(session, SimpleNamespace(portfolio_id=1), period, {}, (event,), None, None, result)
        assert result['reconciled_observed_flow'] == Decimal(8)
        assert result['observed_flows'][0]['matched_transfer_leg_ref'] == 'counterleg'
        assert result['principal_flow'] is None
        receipt.imported_at = '2026-12-22T00:00:00+08:00'
        session.flush()
        result = bank._result('HSBC_ONE')
        bank._hsbc(session, SimpleNamespace(portfolio_id=1), period, {}, (event,), None, None, result)
        assert not result['observed_flows']
        assert result['reconciled_observed_flow'] is None
        assert 'HSBC_NOTICE_NOT_AVAILABLE_AT_BOUNDARY' in result['reasons']


def test_cmb_late_prior_business_day_reconciles_only_reference_opening(monkeypatch):
    period = Period(start=date(2026, 12, 21), end=date(2026, 12, 22))
    opening = dict(audit_ref='anchor', observed_receipt_hashes=[], amount=Decimal('100'), applied=[], pending=[], withheld=[])
    closing = dict(opening, observed_receipt_hashes=[], amount=Decimal('127.50'), applied=['in', 'out', 'late'])
    monkeypatch.setattr(bank, 'cmb_historical_reference', lambda s, i, cutoff: opening if cutoff.astimezone(bank.BJT).date() == period.start else closing)
    rows = [('in', 'EXTERNAL_IN', '80.75', '21T14:10:00', '21T14:11:00'),
            ('out', 'EXTERNAL_OUT', '50', '21T12:00:00', '21T12:01:00'),
            ('late', 'EXTERNAL_OUT', '3.25', '20T10:00:00', '20T10:01:00')]
    def clock(value):
        return '2026-12-' + value + '+08:00'
    engine = create_engine('sqlite://')
    with Session(engine) as session:
        session.execute(text(DDL))
        for ref, kind, amount, business, observed in rows:
            raw = json.dumps(dict(baseline_ref='anchor', source_ref=ref, kind=kind, amount=amount,
                       business_at=clock(business), observed_at=clock(observed), time_precision='MINUTE'))
            closing['observed_receipt_hashes'].append(sha256(raw.encode()).hexdigest())
            session.execute(text('INSERT INTO manual_wealth_receipts VALUES (1,:key,:key,:at,:raw)'),
                dict(key=bank.EVENT_PREFIX+ref, at=clock('21T19:00:00'), raw=raw))
        result = bank._result('CMB_CHAOCHAOBAO')
        bank._cmb(session, SimpleNamespace(portfolio_id=1), period, result)
        assert result['original_opening_reference'] == Decimal('100')
        assert result['original_closing_reference'] == Decimal('127.50')
        assert result['prior_period_adjustment'] == Decimal('-3.25')
        assert result['corrected_opening_reference'] == Decimal('96.75')
        assert result['reconciled_observed_flow'] == Decimal('30.75')
        assert len(result['observed_flows']) == 2
        assert result['prior_period_adjustment_flows'][0]['business_date'] == '2026-12-20'
        assert result['principal_flow'] is None
        assert result['qualification'] == 'REFERENCE_PARTIAL'
        # A receipt already available before opening cannot explain a late adjustment.
        session.execute(text('UPDATE manual_wealth_receipts SET committed_at=:at WHERE preview_id=:key'),
                        dict(at=clock('20T19:00:00'), key=bank.EVENT_PREFIX+'late'))
        result = bank._result('CMB_CHAOCHAOBAO')
        bank._cmb(session, SimpleNamespace(portfolio_id=1), period, result)
        assert result['corrected_opening_reference'] is None
        assert result['reconciled_observed_flow'] is None
        assert 'CMB_PERIOD_REPLAY_NOT_RECONCILED' in result['reasons']
