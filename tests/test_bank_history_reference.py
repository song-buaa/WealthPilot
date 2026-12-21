from datetime import date, datetime
from decimal import Decimal
import json

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.manual_wealth_schema import DDL
from app.models import Portfolio, WealthItem, WealthItemSnapshot
from backend.services.manual_wealth import _version
from backend.services.portfolio_history.bank_history_reference import (
    cmb_historical_reference, hsbc_historical_reference,
)
from backend.services.wealth_service import registered_bank_identity


def test_bank_references_only_use_available_bound_receipts(tmp_path):
    engine = create_engine('sqlite:///' + str(tmp_path / 'reference.sqlite'))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    cutoff = datetime.fromisoformat('2026-12-20T00:00:00+08:00')
    with factory.begin() as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name='fixture'))
        for item_id, currency in [(6, 'CNY'), (7, 'HKD')]:
            db.add(WealthItem(id=item_id, portfolio_id=1, kind='ASSET', name='fixture',
                              item_type='bank_cash', category='cash_deposits', currency=currency,
                              current_value=100, original_value=100, value_as_of=date(2026, 12, 18),
                              included_in_net_worth=True, already_investment_accounted=False))
        db.flush()
        def receipt(key, payload, at):
            db.execute(text('INSERT INTO manual_wealth_receipts '
                            '(portfolio_id,preview_id,fingerprint,committed_at,receipt_json) '
                            'VALUES (1,:key,:key,:at,:raw)'),
                       dict(key=key, at=at, raw=json.dumps(dict(payload, key=key))))
        cmb = db.get(WealthItem, 6)
        base = 'native-bank-baseline:fixture'
        receipt(base, dict(item_id=6, scope='CMB_COMBINED', status='BASELINE_CONFIRMED',
                           identity=registered_bank_identity(cmb), previous_version=_version(cmb),
                           boundary='2026-12-18T15:12:00+08:00', amount='100'),
                '2026-12-18T15:13:00+08:00')
        for ref, business, observed, committed, kind in [
            ('eligible', '19T15:00', '19T15:01', '19T15:02', 'EXTERNAL_IN'),
            ('internal', '19T15:02', '19T15:03', '19T15:04', 'INTERNAL'),
            ('late', '19T15:00', '19T15:01', '20T00:01', 'EXTERNAL_IN'),
            ('future', '20T00:00', '19T15:01', '19T15:02', 'EXTERNAL_IN'),
            ('unobserved', '19T15:00', '20T00:00', '19T15:02', 'EXTERNAL_IN'),
        ]:
            def clock(value):
                return '2026-12-' + value + ':00+08:00'
            receipt('native-bank-event:' + ref, dict(baseline_ref=base, item_id=6,
                    account_ref='wealth:6', status='OBSERVED', source_ref=ref, kind=kind,
                    amount='10', business_at=clock(business), observed_at=clock(observed),
                    time_precision='MINUTE', balance_after=None), clock(committed))
        hsbc = db.get(WealthItem, 7)
        snapshot = WealthItemSnapshot(item_id=7, value=100, value_as_of=date(2026, 12, 18),
                                      created_at=datetime(2026, 12, 18, 16))
        db.add(snapshot)
        db.flush()
        snapshot_id = snapshot.id
        receipt('hsbc-statement:fixture', dict(snapshot_id=snapshot_id,
                owner_identity=registered_bank_identity(hsbc), projection=dict(
                    quality='REFERENCE', issues=[], statement_date='2026-12-02',
                    balance_date='2026-12-18', confirmed_at='2026-12-18T16:00:00+08:00',
                    components=[dict(currency='HKD', amount='100', maturity_date='2027-01-11')],
                    last_observed_at=None)), '2026-12-18T16:00:00+08:00')
    with factory() as db:
        cmb, hsbc = db.get(WealthItem, 6), db.get(WealthItem, 7)
        result = cmb_historical_reference(db, cmb, cutoff)
        assert result['amount'] == Decimal('110')
        assert result['applied'] == ['eligible']
        assert len(result['observed_receipt_hashes']) == 2
        assert all(len(h) == 64 for h in result['observed_receipt_hashes'])
        assert result['withheld'] == ['unobserved']
        assert result['observation_count'] == 2
        assert result['quality'] == 'REFERENCE_PARTIAL'
        assert cmb_historical_reference(db, cmb, cutoff.replace(day=18)) is None
        snapshot = db.get(WealthItemSnapshot, snapshot_id)
        reference = hsbc_historical_reference(db, hsbc, snapshot, cutoff)
        assert reference['components'][0]['amount'] == '100'
        assert reference['quality'] == 'REFERENCE_PARTIAL'
        assert len(reference['receipt_sha256']) == 64
        assert hsbc_historical_reference(db, hsbc, snapshot, cutoff.replace(day=18)) is None
        assert hsbc_historical_reference(db, hsbc, snapshot, cutoff.replace(year=2027, month=1, day=11)) is None
        assert cmb.current_value == hsbc.current_value == 100
        assert db.execute(text('SELECT count(*) FROM manual_wealth_receipts')).scalar() == 7
        # Same projected total and observation count, different immutable
        # evidence bytes must change the decision source fingerprint.
        prior_hashes = result['observed_receipt_hashes']
        raw = db.execute(text("SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=1 AND preview_id=:key"), {'key':'native-bank-event:eligible'}).scalar_one()
        changed = json.loads(raw)
        changed['source_ref'] = 'different-equal-cash-evidence'
        db.execute(text("UPDATE manual_wealth_receipts SET receipt_json=:raw WHERE portfolio_id=1 AND preview_id=:key"), {'raw':json.dumps(changed), 'key':'native-bank-event:eligible'})
        latest = cmb_historical_reference(db,cmb,cutoff)
        assert latest['amount'] == result['amount'] and latest['observation_count'] == result['observation_count']
        assert latest['observed_receipt_hashes'] != prior_hashes
