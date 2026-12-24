"""IBKR cash persists through the existing scoped snapshot/upsert path."""
from unittest.mock import MagicMock, patch
from decimal import Decimal
import pytest
from core.config import settings
from services.broker_sync.snowball.sync_service import SnowballSyncService
from app.models import Position, Portfolio
from backend.services.broker_sync.tests.test_sync_service_persistence import db_session  # noqa: F401


def client():
    c=MagicMock(broker_name='ibkr', _account_id='U1234567')
    c.list_execution_details.return_value=[]
    c.get_account_info.return_value={'account_id':'U1234567','account_snapshot_complete':True,'cash_balances':[
        {'currency':'USD','amount':120},{'currency':'CNH','amount':30},{'currency':'BASE','amount':125}]}
    c.get_positions.return_value=[]
    return c


def configure(monkeypatch):
    monkeypatch.setenv('BROKER_MODE','tiger.live')
    monkeypatch.setattr(settings,'ibkr_account','U1234567')
    monkeypatch.setattr(settings,'snowball_secret_key',None)


def test_tiger_primary_mode_uses_existing_dedicated_ibkr(monkeypatch):
    configure(monkeypatch); c=client()
    with patch('backend.api.action._get_ibkr_adapter',return_value=c) as get:
        service=SnowballSyncService()
    get.assert_called_once()
    assert service._source_channel=='ibkr' and service._client is c


def test_mismatched_account_blocks_before_positions(monkeypatch):
    configure(monkeypatch); c=client();c.get_account_info.return_value['account_id']='U9999999'
    with pytest.raises(RuntimeError,match='ACCOUNT_MISMATCH'):SnowballSyncService(c).fetch_positions()
    c.get_positions.assert_not_called()


def test_explicit_snowball_configuration_is_preserved(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setattr(settings,'snowball_account','snowball-test')
    monkeypatch.setattr(settings,'snowball_secret_key','synthetic-secret')
    with patch.object(SnowballSyncService,'_build_client',return_value=MagicMock()):
        assert SnowballSyncService()._source_channel=='snowball'


def test_cash_upsert_is_idempotent_and_scoped(db_session,monkeypatch):
    configure(monkeypatch); c=client(); service=SnowballSyncService(c)
    assert db_session.get(Portfolio, 1) is not None
    other=Position(portfolio_id=1,name='Other cash',ticker='USD',platform='老虎证券',asset_class='现金',
                   quantity=50,market_value_cny=350,original_value=50,original_currency='USD',
                   broker='tiger',broker_account_id='other',sync_source='api')
    db_session.add(other);db_session.commit()
    with patch('app.fx_service.fx_service.get_quote',
               side_effect=lambda *args:__import__('app.fx_service',fromlist=['FXQuote']).FXQuote(7,'2026-10-16','fixture','fixture','current')):
        service.sync_and_persist(db_session)
        service.sync_and_persist(db_session)
        rows=db_session.query(Position).filter_by(broker='snowball',broker_account_id='U1234567').all()
        assert len(rows)==2
        assert sorted(float(r.original_value) for r in rows)==[30,120]
        assert sum(Decimal(str(r.market_value_cny)) for r in rows)==1050
        assert db_session.get(Position,other.id).original_value==50
        c.get_account_info.return_value['cash_balances']=[{'currency':'USD','amount':0}]
        service.sync_and_persist(db_session)
    assert db_session.query(Position).filter_by(broker='snowball',broker_account_id='U1234567').count()==1
    assert db_session.get(Position,other.id).original_value==50

    assert db_session.query(Position).filter_by(broker='snowball').one().original_value == 0


def test_missing_cash_cannot_turn_holdings_refresh_into_cash_deletion(monkeypatch):
    configure(monkeypatch); c=client()
    c.get_account_info.return_value['cash_balances']=[]
    c.get_positions.return_value=[{'synthetic':'not converted'}]
    with pytest.raises(ValueError,match='INCOMPLETE_SOURCE'):
        SnowballSyncService(c).fetch_positions()


def test_native_net_liquidation_is_forwarded_without_another_request(monkeypatch):
    configure(monkeypatch); c=client()
    nav=dict(amount='150.0',currency='USD',scope='ACCOUNT',source='IBKR_ACCOUNT_DOWNLOAD_NET_LIQUIDATION',
             account_bound=True,observed_at='2026-12-01T12:00:00+00:00',effective_at=None)
    c.get_account_info.return_value['native_net_liquidation']=nav
    service=SnowballSyncService(c); service.fetch_positions()
    assert service._source_metadata['native_net_liquidation']==nav
    c.get_account_info.assert_called_once()


@pytest.mark.parametrize('phase', ['account_download', 'position_read', 'validation'])
def test_failed_ibkr_run_retains_only_fixed_fetch_stage(db_session, monkeypatch, phase):
    import json
    from services.broker_sync.models import PositionSnapshotRun
    configure(monkeypatch); c=client(); service=SnowballSyncService(c); service.MAX_RETRIES=0
    if phase == 'account_download':
        c.get_account_info.side_effect=TimeoutError('PRIVATE_PROVIDER_DETAIL')
    elif phase == 'position_read':
        c.get_positions.side_effect=TimeoutError('PRIVATE_PROVIDER_DETAIL')
    else:
        c.get_account_info.return_value['account_id']='other'
    with pytest.raises(ValueError,match='SYNC_SOURCE_FAILED'):
        service.sync_and_persist(db_session)
    run=db_session.query(PositionSnapshotRun).one()
    metadata=json.loads(run.context_json)
    assert run.status=='failed' and metadata['ibkr_fetch_stage']==phase
    assert 'PRIVATE_PROVIDER_DETAIL' not in run.context_json and 'PRIVATE_PROVIDER_DETAIL' not in run.error_message
    c.get_account_info.side_effect=None; c.get_positions.side_effect=None
    c.get_account_info.return_value['account_id']='U1234567'
    service.fetch_positions()
    assert 'ibkr_fetch_stage' not in service._source_metadata


def test_retry_diagnostic_retains_each_attempt_and_original_last_good(db_session, monkeypatch):
    import json
    from services.broker_sync.models import PositionSnapshotRun
    from backend.services.action.brokers import ibkr_diagnostics as diagnostic
    configure(monkeypatch)
    c = client()
    service = SnowballSyncService(c)
    service.RETRY_DELAY_SECONDS = 0
    with patch('app.fx_service.fx_service.get_quote',
               side_effect=lambda *args: __import__('app.fx_service', fromlist=['FXQuote']).FXQuote(
                   7, '2026-10-16', 'fixture', 'fixture', 'current')):
        first = service.sync_and_persist(db_session)
    original = sorted(float(r.original_value) for r in db_session.query(Position).filter_by(broker='snowball').all())
    def fail():
        diagnostic.mark("ACCOUNT_DOWNLOAD_TIMEOUT", connected=False, download_complete=False)
        raise TimeoutError("PRIVATE")
    c.get_account_info.side_effect = fail
    with pytest.raises(ValueError, match="SYNC_SOURCE_FAILED"):
        service.sync_and_persist(db_session)
    failed = db_session.query(PositionSnapshotRun).order_by(PositionSnapshotRun.id.desc()).first()
    attempts = json.loads(failed.context_json)["ibkr_attempts"]
    assert [r["attempt"] for r in attempts] == [1, 2, 3]
    assert all(r["stage"] == "ACCOUNT_DOWNLOAD_TIMEOUT" and r["status"] == "failed" for r in attempts)
    assert all(r["elapsed_ms"] >= 0 and r["started_at"].endswith("+00:00") for r in attempts)
    assert "PRIVATE" not in str(attempts)
    assert db_session.get(PositionSnapshotRun, first).status == "success"
    assert sorted(float(r.original_value) for r in db_session.query(Position).filter_by(broker='snowball').all()) == original
    assert diagnostic.active.get() is None


def test_fx_failure_has_own_diagnostic_and_does_not_publish(db_session, monkeypatch):
    import json
    from services.broker_sync.models import PositionSnapshotRun
    from app.fx_service import FXRateUnavailable
    configure(monkeypatch)
    service = SnowballSyncService(client())
    service.MAX_RETRIES = 0
    with patch("app.fx_service.fx_service.get_quote", side_effect=FXRateUnavailable("FX_RATE_UNAVAILABLE")):
        with pytest.raises(ValueError, match="FX_RATE_UNAVAILABLE"):
            service.sync_and_persist(db_session)
    failed = db_session.query(PositionSnapshotRun).one()
    assert failed.status == "failed"
    assert json.loads(failed.context_json)["ibkr_attempts"][0]["stage"] == "FX"
    assert db_session.query(Position).filter_by(broker="snowball").count() == 0


@pytest.mark.parametrize('failures,expected', [(0,'success'),(1,'success'),(3,'failed')])
def test_midnight_single_claim_bounded_retry_and_no_flex(db_session, monkeypatch, failures, expected):
    from datetime import datetime, timezone
    from services.broker_sync.models import PositionSnapshotRun
    from services.broker_sync.repository import PositionSnapshotRepository, SyncReusable, SyncBusy, context
    from services.broker_sync.snowball.midnight import TRIGGER
    from services.broker_sync import repository
    configure(monkeypatch)
    now = datetime(2026,12,24,16,0,5,tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(repository,'datetime',Clock)
    monkeypatch.setattr('services.broker_sync.snowball.sync_service.datetime',Clock)
    monkeypatch.setattr(repository.time,'sleep',lambda _:None)
    c = client()
    good = c.get_account_info.return_value
    c.get_account_info.side_effect = [TimeoutError('private')]*failures + [good]*max(0,3-failures)
    repo = PositionSnapshotRepository(db_session)
    prior = PositionSnapshotRun(portfolio_id=1,broker='snowball',account_id='U1234567',status='success',
                               triggered_by='cron',started_at=datetime(2026,12,24,14,tzinfo=timezone.utc))
    db_session.add(prior);db_session.commit();prior_id=prior.id
    run_id = repo.create_run('snowball','U1234567',triggered_by=TRIGGER).id
    with pytest.raises(SyncReusable):
        repo.create_run('snowball','U1234567',triggered_by=TRIGGER)
    with pytest.raises(SyncBusy):
        repo.create_run('snowball','U1234567',triggered_by='cron')
    db_session.info['sync_run_id']=run_id
    service=SnowballSyncService(c)
    from app.fx_service import FXQuote
    with patch('app.fx_service.fx_service.get_quote',return_value=FXQuote(7,'2026-12-24','fixture','fixture','current')), \
         patch('services.broker_sync.snowball.flex_history.FlexHistory.fetch') as flex, \
         patch('services.broker_sync.snowball.performance_history.PerformanceHistory.fetch') as performance:
        if expected == 'success':
            assert service.sync_and_persist(db_session,triggered_by=TRIGGER)==run_id
        else:
            with pytest.raises(ValueError,match='SYNC_SOURCE_FAILED'):
                service.sync_and_persist(db_session,triggered_by=TRIGGER)
        flex.assert_not_called();performance.assert_not_called()
    record=db_session.get(PositionSnapshotRun,run_id)
    assert record.status==expected
    assert context(record)['ibkr_midnight']['business_date']=='2026-12-25'
    assert len(context(record)['ibkr_attempts'])==min(failures+1,3)
    assert repo.get_latest_successful_run('snowball','U1234567').id == (run_id if expected=='success' else prior_id)
    assert 'private' not in record.context_json
    db_session.info.pop('sync_run_id')
    with pytest.raises(SyncReusable):
        repo.create_run('snowball','U1234567',triggered_by=TRIGGER)
    now = datetime(2026,12,24,16,10,tzinfo=timezone.utc)
    with pytest.raises(ValueError,match='IBKR_MIDNIGHT_WINDOW_CLOSED'):
        repo.create_run('snowball','U1234567',triggered_by=TRIGGER)


def test_midnight_schedule_is_single_bjt_job_and_only_reserves_ibkr():
    from datetime import datetime, timezone
    from apscheduler.schedulers.background import BackgroundScheduler
    from services.broker_sync.snowball.midnight import register_scheduler, run, TRIGGER, JOB_ID
    scheduler=BackgroundScheduler(timezone=timezone.utc)
    executor=MagicMock()
    executor.reserve.return_value=([],['snowball'])
    job=register_scheduler(scheduler,lambda:executor)
    assert job.id==JOB_ID and job.max_instances==1 and job.coalesce and job.misfire_grace_time==60
    next_at=job.trigger.get_next_fire_time(None,datetime(2026,12,24,15,tzinfo=timezone.utc))
    assert next_at.astimezone(timezone.utc)==datetime(2026,12,24,16,tzinfo=timezone.utc)
    run(lambda:executor)
    executor.reserve.assert_called_once_with('snowball',TRIGGER)
    executor.execute.assert_not_called()
