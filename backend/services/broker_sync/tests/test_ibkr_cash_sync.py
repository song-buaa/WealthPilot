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
