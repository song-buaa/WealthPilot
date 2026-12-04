"""Execution-shaped synthetic inputs. No real account, executions or amounts."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.services.portfolio_history.models import HistoryEvent, HistoryImport
from backend.services.portfolio_history.imports import import_batch
from backend.services.portfolio_history.query import query
from backend.services.portfolio_history.sources import parse_flex
from tests.test_b2_history import flex, coverage, history_db  # noqa: F401


def fill(exec_id="synthetic.01", **extra):
    return dict(exec_id=exec_id, observed_account_id="fixture", symbol="NVDA", con_id=4815747,
        currency="USD", sec_type="STK", side="BOT", shares=2, price=15.25, order_id=0, perm_id=1234,
        native_time="20250102 10:00:00 US/Eastern", timestamp="2025-01-02T15:00:00+00:00",
        execution_venue="DRCTEDGE", commission=None, commission_currency=None) | extra


@pytest.fixture
def sync(history_db, monkeypatch):
    from app.fx_service import fx_service, FXQuote
    from core.config import settings
    from services.broker_sync.snowball.sync_service import SnowballSyncService
    from backend.services.restricted_sync import SyncExecutor
    monkeypatch.setattr(settings, "ibkr_account", "fixture")
    monkeypatch.setattr(fx_service, "get_quote", lambda *_: FXQuote(7, "2025-01-02", "fixture", "fixture", "current"))
    state = SimpleNamespace(fills=[fill()], error=None, quantity=2)

    def executions():
        if state.error:
            raise state.error
        return state.fills

    def factory(_):
        return SnowballSyncService(SimpleNamespace(broker_name="ibkr", _account_id="fixture",
            get_account_info=lambda: dict(account_id="fixture", cash_balances=[dict(currency="USD", amount=20)]),
            get_positions=lambda: [dict(con_id=4815747, symbol="NVDA", sec_type="STK", currency="USD",
                primary_exchange="NASDAQ", quantity=state.quantity, current_price=20, market_value=state.quantity*20)],
            list_execution_details=executions))

    factory.restricted = False

    def executor():
        return SyncExecutor(("snowball",), 7, factory, session_factory=lambda: Session(history_db.engine),
                            account_resolver=lambda *_: "fixture")

    def run(request_id=None):
        owner = executor()
        if request_id:
            run_id = owner.reserve_account("snowball", "fixture", request_id)
        else:
            jobs, _ = owner.reserve("snowball", "cron")
            run_id = jobs[0]["run_id"]
        return owner.execute("snowball", run_id)

    return SimpleNamespace(run=run, db=lambda: Session(history_db.engine), state=state, executor=executor)


def receipt(db, run_id):
    from services.broker_sync.models import PositionSnapshotRun
    run = db.get(PositionSnapshotRun, run_id)
    return run.status, json.loads(run.context_json)["history_query"]


def test_ibkr_partial_fills_flex_overlap_late_fee_and_restart(sync):
    from backend.services.broker_sync.account_sync import status
    from pocs.chatgpt_skills.contracts import AccountSyncQuery
    from services.broker_sync.repository import SyncReusable

    sync.state.fills += [fill("another.01", commission="0.5", commission_currency="USD")]
    first = sync.run("p1-fixture")
    with sync.db() as db:
        _, proof = receipt(db, first)
        assert proof["committed"] and proof["queried_count"] == 2 and proof["inserted_count"] == 2
        result = query(db, 7, symbol="NVDA:US")
        assert len(result["items"]) == 2
        assert all(item["local_order_id"] is None and item["execution_venue"] == "DRCTEDGE" for item in result["items"])
        assert all(item["source_timezone"] == "US/Eastern" for item in result["items"])
        assert all(item["instrument_key"] == "conid:4815747" for item in result["items"])
        assert len(query(db, 7, symbol="conid:4815747")["items"]) == 2
        assert len(query(db, 7, symbol="NVDA")["items"]) == 2

    with pytest.raises(SyncReusable) as replay:
        sync.executor().reserve_account("snowball", "fixture", "p1-fixture")
    assert replay.value.run_id == first
    sync.state.fills[0] = fill(commission="1.25", commission_currency="USD")
    next_run = sync.run()
    with sync.db() as db:
        _, proof = receipt(db, next_run)
        assert (proof["inserted_count"], proof["existing_count"], proof["fee_enriched_count"]) == (0, 2, 1)
        view = status(db, sync.executor(), AccountSyncQuery(run_id=next_run, execution_id="synthetic.01"))
        assert view["items"][0]["execution_coverage"]["status"] == "CONFIRMED_BY_THIS_RUN"

    document = flex([dict(symbol="NVDA", conid=4815747, listingExchange="NASDAQ", exchange="DRCTEDGE",
        ibExecID="synthetic.01", dateTime="20250102;10:00:00", quantity=2, tradePrice="15.25",
        ibCommission="-1.25")])
    events, metadata = parse_flex(document, "fixture", zone="US/Eastern")
    manifest = coverage(scope="account", source_timezone="US/Eastern", opening_zero_keys=[],
                        coverage_start="2025-01-02T00:00:00Z", coverage_end="2025-01-03T00:00:00Z")
    with sync.db() as db:
        for _ in range(2):
            result = import_batch(db, 7, "ibkr", "fixture", "ibkr_flex",
                metadata["source_sha256"], events, manifest, metadata)
            assert result["inserted_count"] == 0 and result["existing_count"] == 1
        assert db.query(HistoryEvent).count() == 2


def test_savepoint_rejects_conflict_but_inventory_publishes(sync):
    from app.models import Position

    sync.run()
    sync.state.quantity = 5
    sync.state.fills = [fill("new.01"), fill(price=88)]
    run = sync.run()
    with sync.db() as db:
        state, proof = receipt(db, run)
        assert state == "success" and proof["exec_details_end"]
        assert not proof["committed"] and proof["reason_code"] == "HISTORY_EVENT_CONFLICT"
        assert proof["inserted_count"] == 0 and proof["failed_or_conflict_count"] == 1
        assert db.query(HistoryEvent).count() == db.query(HistoryImport).count() == 1
        assert db.query(Position).filter_by(symbol="NVDA:US").one().quantity == 5


@pytest.mark.parametrize("error", [TimeoutError(), ConnectionError("unavailable")])
def test_query_failure_keeps_inventory(sync, error):
    sync.state.error = error
    with sync.db() as db:
        state, proof = receipt(db, sync.run())
        assert state == "success" and proof["status"] == "failed"
        assert not proof["exec_details_end"] and proof["queried_count"] is None
        assert db.query(HistoryEvent).count() == 0


def test_db_error_and_wrong_account_fail_closed(sync, monkeypatch):
    from app.models import Position
    from services.broker_sync.snowball import execution_history

    sync.run()
    sync.state.quantity = 8
    sync.state.fills = [fill(observed_account_id="another")]
    with sync.db() as db:
        assert receipt(db, sync.run())[0] == "failed"
    sync.state.fills = [fill("new.01")]

    def unavailable(*args, **kwargs):
        raise OperationalError("isolated error", None, None)

    monkeypatch.setattr(execution_history, "import_batch", unavailable)
    with sync.db() as db:
        state, proof = receipt(db, sync.run())
        assert state == "failed" and not proof["committed"]
        assert db.query(Position).filter_by(symbol="NVDA:US").one().quantity == 2
        assert db.query(HistoryEvent).count() == 1


def test_revision_family_and_empty_query_keep_existing_facts(sync):
    sync.run()
    sync.state.fills = [fill("synthetic.02")]
    correction = sync.run()
    sync.state.fills = []
    empty = sync.run()
    with sync.db() as db:
        state, proof = receipt(db, correction)
        assert state == "success" and not proof["committed"]
        assert proof["reason_code"] == "HISTORY_CORRECTION_REQUIRES_REVIEW"
        state, proof = receipt(db, empty)
        assert state == "success" and proof["exec_details_end"]
        assert proof["status"] == "completed_empty" and proof["inserted_count"] == 0
        assert db.query(HistoryEvent).count() == 1
