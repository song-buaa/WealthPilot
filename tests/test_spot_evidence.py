"""Synthetic, account-bound observations from the existing per-run metadata."""
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.services.portfolio_history.period_estimates import owner_digest
from backend.services.portfolio_history.spot_evidence import wallet_reference

DAY = date(2026, 5, 7)
T = datetime(2026, 5, 6, 14, tzinfo=timezone.utc)
PERIOD = SimpleNamespace(start=DAY, end=DAY + timedelta(days=1))
BOOK = SimpleNamespace(account_ref="private", source="BINANCE_SPOT", portfolio_id=3,
                       owner_digest=owner_digest(3, "BINANCE_SPOT", "own", "private"))


def frozen(identifier):
    return {"payload": {"sources": [{"source": "BINANCE_SPOT", "accounts": [
        {"account_ref": "private", "source":"binance_spot_account", "source_ref": f"position-sync-run:{identifier}"}]}]}}


def insert(s, uid, stamp, trigger, *, spot="5", earn=None, native="own", at=None):
    value = dict(source='binance_spot_account', source_completeness='SPOT_RESPONSE_ONLY',account_response_at=stamp.isoformat(), complete=False,
                 balance_inventory=[dict(asset=k, free=v, locked="0", quantity=v)
                                    for k, v in (("USDT",spot),("BTC","0"),("LDBTC","2"),("LDUSDT","4"))])
    if earn:
        obs = (at or stamp + timedelta(seconds=1)).isoformat()
        end = int(stamp.timestamp())*1000
        value["usdt_flexible_observation"] = dict(scope="USDT_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
            spot_observation=dict(free=spot, locked="0"),
            history_window_ms=dict(startTime=end-10*86400000, endTime=end), endpoints={
                "position": dict(status="OBSERVED", total=1, identity_coverage="UNIQUE_OBSERVED", rows=[dict(asset="USDT", totalAmount=earn,
                    collateralAmount="0")], observed_at=obs),
                "history/redemptionRecord": dict(total=0, status="OBSERVED_EMPTY", rows=[], identity_coverage="UNIQUE_OBSERVED"),
                "history/subscriptionRecord": dict(total=1,status="OBSERVED",identity_coverage="UNIQUE_OBSERVED",
                    rows=[dict(asset="USDT",amount="5",status="SUCCESS",sourceAccount="SPOT",
                               time=end-1800000,purchaseId="opaque",productId="private")]),
            })
    s.execute(text("INSERT INTO position_snapshot_runs VALUES(:id,3,'binance',:native,'api','success',:trigger,:finished,:raw)"),
              dict(id=uid,native=native,trigger=trigger,finished=(stamp+timedelta(seconds=3)).replace(tzinfo=None),
                   raw=json.dumps(value)))


@pytest.fixture
def session():
    engine = create_engine('sqlite://')
    with Session(engine) as session:
        session.execute(text('CREATE TABLE position_snapshot_runs (id INTEGER,portfolio_id INTEGER,broker TEXT,'
                             'account_id TEXT,sync_source TEXT,status TEXT,triggered_by TEXT,finished_at TEXT,context_json TEXT)'))
        yield session
    engine.dispose()


def read(s):
    return wallet_reference(s, 3, "own", BOOK, PERIOD, boundaries=(frozen(2), frozen(3)))


def test_earn_receipts_not_counted_twice_internal_leg_never_external(session):
    insert(session,1,T,'cron',earn="9")
    insert(session,2,T+timedelta(minutes=33),'analysis')
    insert(session,3,T+timedelta(days=1),'cron',spot="0",earn="14.10")
    result = read(session)
    assert result["opening"]["prior_earn_observation"]["run_id"] == 1
    prior=wallet_reference(session,3,"own",BOOK,SimpleNamespace(start=DAY-timedelta(days=1),end=DAY),
                           boundaries=(None,frozen(2)))
    assert prior['internal_activity']['observed_run_id'] == 1
    assert prior['internal_activity']['subscribed'] == "5"
    assert prior['closing']['earn_observation'] is None
    assert result["opening"]["earn_observation"] is None
    assert result["opening"]["spot_usdt_plus_earn_reference"] is None
    assert result["closing"]["spot_usdt_plus_earn_reference"] == "14.10"
    assert result["closing"]["unpriced_receipts"] == {"LDBTC":"2","LDUSDT":"4"}
    assert result["internal_activity"]["subscribed"] == "5"
    assert result["external_principal"] is result["account_gain"] is result["earn_income"] is None
    assert "private" not in json.dumps(result)
    assert wallet_reference(session,3,"other",BOOK,PERIOD,boundaries=(frozen(2),frozen(3))) is None


@pytest.mark.parametrize("other,spot,lag", [("other","5",33),("own","4",33),("own","5",100)])
def test_observation_pinned_to_scope_and_clock(session,other,spot,lag):
    insert(session,1,T,'cron',spot=spot,earn="9",native=other)
    insert(session,2,T+timedelta(minutes=lag),'analysis')
    insert(session,3,T+timedelta(days=1),'cron',earn="11",at=T+timedelta(days=1,hours=2))
    result=read(session)
    assert result["opening"].get("prior_earn_observation") is None
    assert result["closing"]["earn_observation"] is None
    assert result["closing"]["spot_usdt_plus_earn_reference"] is None


def test_inventory_conflict_cannot_turn_into_zero_or_fee(session):
    insert(session,2,T,'cron',earn="9")
    insert(session,3,T+timedelta(days=1),'cron',spot="0",earn="14")
    raw=json.loads(session.execute(text('select context_json from position_snapshot_runs where id=3')).scalar())
    raw['usdt_flexible_observation']['endpoints']['history/subscriptionRecord']['rows'][0]['sourceAccount']='FUNDING'
    raw['balance_inventory'][1]['free']='-1'
    session.execute(text('UPDATE position_snapshot_runs SET context_json=:raw WHERE id=3'),dict(raw=json.dumps(raw)))
    result=read(session)
    assert 'closing' not in result and result['account_gain'] is None
    raw['balance_inventory'][1]['free']='0'
    session.execute(text('UPDATE position_snapshot_runs SET context_json=:raw WHERE id=3'),dict(raw=json.dumps(raw)))
    assert read(session)['internal_activity'] is None


def test_spot_only_cash_fx_and_public_price_never_extend_to_receipt(session):
    insert(session,2,T,'cron',earn="9")
    insert(session,3,T+timedelta(days=1),'cron',spot="0",earn="14")
    raw=json.loads(session.execute(text('select context_json from position_snapshot_runs where id=2')).scalar())
    raw['fx']={"USDT":dict(rate="7",rate_date="2026-05-06",fetched_at=T.isoformat(), quality="current",
                           convention="USDT_USD_PARITY_APPROVED")}
    raw['btc_underlying_reference']=dict(pair="BTCUSDT",price="50000",price_as_of=T.isoformat(),
                                         qualification="UNDERLYING_ONLY_NOT_RECEIPT_VALUE")
    session.execute(text('UPDATE position_snapshot_runs SET context_json=:raw WHERE id=2'),dict(raw=json.dumps(raw)))
    result=read(session)
    assert result["opening"]["spot_usdt_only_cny"] == "35"
    assert result["opening"]["btc_price_reference_only"]["price"] == "50000"
    assert result["opening"]["spot_usdt_plus_earn_reference"] == "14"
    assert result["external_principal"] is result["account_gain"] is None
    raw['fx']['USDT']['fetched_at']=(T+timedelta(hours=2)).isoformat()
    raw['btc_underlying_reference']['price_as_of']=(T+timedelta(minutes=3)).isoformat()
    session.execute(text('UPDATE position_snapshot_runs SET context_json=:raw WHERE id=2'),dict(raw=json.dumps(raw)))
    result=read(session)
    assert "spot_usdt_only_cny" not in result["opening"]
    assert "btc_price_reference_only" not in result["opening"]


def test_registered_wallet_does_not_promote_observation_subtotal(session):
    insert(session, 2, T, "cron", earn="12")
    insert(session, 3, T + timedelta(days=1), "cron", earn="12")
    raw = json.loads(session.execute(text("select context_json from position_snapshot_runs where id=3")).scalar())
    raw["binance_valuation"] = {"status": "PARTIAL"}
    session.execute(text("UPDATE position_snapshot_runs SET context_json=:raw WHERE id=3"), dict(raw=json.dumps(raw)))
    ref = read(session)
    assert ref["closing"]["registered_wallets_observed"] is True
    assert "registered_wallets_observed" not in ref["opening"]
    assert ref["account_gain"] is None and ref["external_principal"] is None
