from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.services.broker_sync.binance.client import EARN_PREFIX, _valid_earn_parameters
from backend.services.broker_sync.binance.earn import collect, _page


def test_get_whitelist_only_usdt_and_bounded_window():
    params = dict(asset='USDT', current=1, size=100, startTime=1, endTime=100, type='ALL')
    endpoint = EARN_PREFIX + 'history/rewardsRecord'
    assert _valid_earn_parameters(endpoint, params)
    assert not _valid_earn_parameters(endpoint, dict(params, asset='USDC'))
    assert not _valid_earn_parameters(endpoint, dict(params, current=21))
    assert not _valid_earn_parameters(endpoint, dict(params, endTime=30*86400000+1))


def test_bound_empty_and_permission_failure_stay_distinct():
    client = Mock(config=SimpleNamespace(account_id='123'))
    client.exchange_time_ms.return_value = 2_000_000_000_000
    def get(path, params):
        if path == '/api/v3/account':
            return dict(uid='123', accountType='SPOT')
        if path.endswith('/list'):
            return dict(total=1, rows=[dict(asset='USDT', productId='synthetic', latestAnnualPercentageRate='0.01',tierAnnualPercentageRate={'0-200USDT':'0.03'})])
        if path.endswith('rewardsRecord'):
            raise ValueError('BINANCE_PERMISSION_DENIED')
        return dict(total=0, rows=[])
    client.get.side_effect = get
    result = collect(client)
    assert result['endpoints']['position']['status'] == 'OBSERVED_EMPTY'
    assert result['endpoints']['history/rewardsRecord']['rows'] is None
    assert result['endpoints']['list']['rows'][0]['latestAnnualPercentageRate'] == '0.01'
    assert result['qualification'] == 'OBSERVATION_ONLY'


def test_pagination_duplicate_and_cross_asset_rejected():
    client = Mock()
    client.get.return_value = dict(total=2, rows=[dict(asset='USDT')])
    with pytest.raises(ValueError, match='PAGE_CONFLICT'):
        _page(client,'position',{})
    client.get.return_value = dict(total=1, rows=[dict(asset='BTC')])
    with pytest.raises(ValueError, match='SCOPE_INVALID'):
        _page(client,'position',{})


def test_overlapping_subscription_pages_do_not_claim_complete():
    client = Mock()
    first = [dict(asset='USDT', productId='synthetic', purchaseId=str(i)) for i in range(100)]
    second = [dict(asset='USDT', productId='synthetic', purchaseId=str(i)) for i in (99, 101)]
    client.get.side_effect = [dict(total=102, rows=first), dict(total=102, rows=second)]
    with pytest.raises(ValueError, match='PAGE_CONFLICT'):
        _page(client, 'history/subscriptionRecord', {})


@pytest.mark.parametrize('failed', ['time', 'account'])
def test_collect_preflight_rate_limit_is_explicit(failed):
    client = Mock(config=SimpleNamespace(account_id='123'), retry_after=9)
    if failed == 'time':
        client.server_time.side_effect = ValueError('BINANCE_RATE_LIMITED')
    else:
        client.get.side_effect = ValueError('BINANCE_RATE_LIMITED')
    result = collect(client)
    assert result['rate_limited'] is True and result['retry_after_seconds'] == 9
    assert len(result['endpoints']) == 5
    assert all(page['rows'] is None for page in result['endpoints'].values())
    assert client.get.call_count == (0 if failed == 'time' else 1)


def test_annual_tier_and_native_wallet_bridge():
    from decimal import Decimal
    from backend.services.broker_sync.binance.earn import annual_reference, reconcile_native
    assert Decimal(annual_reference('300', {'latestAnnualPercentageRate':'0.01535067', 'tierAnnualPercentageRate':{'0-200USDT':'0.03'}})['annual_reference_reward']) == Decimal('10.605201')
    sub = dict(asset='USDT', productId='s', purchaseId=1, amount='300', status='SUCCESS', sourceAccount='SPOT')
    redemption = dict(asset='USDT', projectId='s', redeemId=2, amount='100', status='PAID', destAccount='SPOT')
    rewards = [dict(asset='USDT', type='REALTIME', rewards='1'),dict(asset='USDT',type='BONUS',rewards='0.5')]
    out = reconcile_native('1000','0','800.5','201',subscriptions=[sub],redemptions=[redemption],rewards=rewards)
    assert out['native_reward']=='1.5' and out['combined_closing']=='1001.5' and out['external_principal']=='0'
    assert reconcile_native('1000','0','800.5','201',subscriptions=[sub],redemptions=[dict(redemption,status='CREATED')],rewards=rewards)['qualification']=='UNKNOWN'
    assert reconcile_native('1000','0','800.5','201',subscriptions=[sub,sub],redemptions=[redemption],rewards=rewards)['qualification']=='UNKNOWN'


def test_public_projection_preserves_unknown_and_omits_ids():
    from backend.services.broker_sync.binance.earn import public_observation
    observation = {'spot_observation': {'free':'7','locked':'3'}, 'history_window_ms':{'startTime':1,'endTime':100},
                   'endpoints':{'position':{'status':'OBSERVED','rows':[{'asset':'USDT','totalAmount':'5','collateralAmount':'2'}]},
                    'history/subscriptionRecord':{'status':'OBSERVED','rows':[{'asset':'USDT','productId':'s','purchaseId':1,'time':10,'amount':'3','status':'SUCCESS'}]}}}
    result=public_observation(observation,start_ms=5,end_ms=50)
    assert result['combined_native_reference']=='15' and result['earn_trade_available'] is None
    assert result['earn_collateral_total']=='2'
    assert 'purchaseId' not in result['endpoints']['history/subscriptionRecord']['rows'][0]
    assert public_observation(observation,start_ms=5,end_ms=101)['endpoints']['history/subscriptionRecord']['rows'] is None


def test_history_read_across_disjoint_ranges_and_latest_failed():
    from sqlalchemy import create_engine, text
    import json
    from backend.services.broker_sync.binance.earn import read_reference, public_observation
    engine = create_engine('sqlite://')
    with engine.begin() as c:
        c.execute(text('CREATE TABLE position_snapshot_runs (id INTEGER,portfolio_id INTEGER,broker TEXT,account_id TEXT,sync_source TEXT,status TEXT,context_json TEXT)'))
        def add(id,start,end,rows,position):
            obs=dict(history_window_ms=dict(startTime=start,endTime=end),endpoints={
                'history/rewardsRecord':dict(rows=rows,status='OBSERVED',observed_at='2026-12-22T00:00:00+00:00'),
                'position':position})
            c.execute(text("INSERT INTO position_snapshot_runs VALUES(:id,1,'binance','abc','api','success',:raw)"),{'id':id,'raw':json.dumps({'usdt_flexible_observation':obs})})
        row=dict(asset='USDT',projectId='synthetic',type='BONUS',rewards='0.5',time=40)
        add(1,1,50,[row,row],dict(status='OBSERVED',rows=[dict(asset='USDT',totalAmount='3')]))
        add(2,35,100,[row,row,dict(row,time=90)],dict(status='UNKNOWN',rows=None,reason='BINANCE_RATE_LIMITED'))
        reference=read_reference(c,1,'abc',start_ms=1,end_ms=100)
        data=public_observation(reference['observation'],start_ms=1,end_ms=100)
        assert len(data['endpoints']['history/rewardsRecord']['rows'])==3
        assert data['endpoints']['history/rewardsRecord']['identity_coverage']=='UNVERIFIED'
        assert data['endpoints']['position']['status']=='LAST_GOOD_NOT_CURRENT'
        assert data['combined_native_reference'] is None
        assert read_reference(c,2,'abc') is None


def test_conflicting_history_retries_once_at_fixed_cutoff():
    from backend.services.broker_sync.binance.earn import _observed_page
    client = Mock()
    row = dict(asset='USDT', productId='p', purchaseId=1)
    other = dict(row, purchaseId=2)
    client.get.side_effect = [dict(total=2,rows=[row]),dict(total=2,rows=[row]),dict(total=2,rows=[row]),dict(total=2,rows=[other])]
    page = _observed_page(client,'history/subscriptionRecord',{'startTime':1,'endTime':10})
    assert page['total']==2 and len(page['rows'])==2
    assert all(call.args[1]['endTime']==10 for call in client.get.call_args_list)


def test_frozen_earn_reference_keeps_exact_boundary_and_account():
    from datetime import datetime, timezone
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from backend.services.broker_sync.binance.earn import read_boundary_reference
    import json
    engine=create_engine('sqlite://')
    with engine.begin() as c:
        c.execute(text('CREATE TABLE position_snapshot_runs (id INTEGER,portfolio_id INTEGER,broker TEXT,account_id TEXT,sync_source TEXT,status TEXT,context_json TEXT)'))
        earn={'endpoints':{'position':{'status':'OBSERVED','rows':[dict(asset='USDT',totalAmount='2')],'observed_at':'2026-12-21T10:00:00+00:00'}}}
        c.execute(text("INSERT INTO position_snapshot_runs VALUES(1,1,'binance','a','api','success',:raw)"),{'raw':json.dumps({'usdt_flexible_observation':earn})})
    doc={'payload':{'sources':[{'source':'BINANCE_SPOT','accounts':[{'account_ref':'opaque','source_ref':'position-sync-run:1'}]}]}}
    owner=('a',SimpleNamespace(account_ref='opaque'))
    with Session(engine) as s:
        assert read_boundary_reference(s,1,owner,doc,datetime(2026,12,21,16,tzinfo=timezone.utc))['earn_native_total']=='2'
        assert read_boundary_reference(s,1,owner,doc,datetime(2026,12,21,8,tzinfo=timezone.utc))['earn_native_total'] is None
        assert read_boundary_reference(s,1,('b',owner[1]),doc,datetime(2026,12,21,16,tzinfo=timezone.utc)) is None


@pytest.mark.parametrize("tiers", [None, {"invalid": "0.03"}, {"0-200USDT": "0.03", "100-300USDT": "0.02"}])
def test_unqualified_tiers_preserve_base_without_claiming_full_quote(tiers):
    from backend.services.broker_sync.binance.earn import public_observation
    client = Mock(config=SimpleNamespace(account_id="123"))
    client.exchange_time_ms.return_value = 2_000_000_000_000
    row = dict(asset="USDT", productId="synthetic", latestAnnualPercentageRate="0.01", tierAnnualPercentageRate=tiers)
    client.get.side_effect = lambda path, params: (
        dict(uid="123", accountType="SPOT") if path == "/api/v3/account"
        else dict(total=1, rows=[row]) if path.endswith("/list") else dict(total=0, rows=[]))
    collected = collect(client)
    for page in [collected["endpoints"]["list"], public_observation(collected)["endpoints"]["list"],
                 public_observation({"endpoints": {"list": {"status": "OBSERVED", "rows": [row]}}})["endpoints"]["list"]]:
        assert page["status"] == "PARTIAL"
        assert page["rows"][0]["latestAnnualPercentageRate"] == "0.01"
        assert "BINANCE_EARN_TIERS_UNVERIFIED" in page["reason"]


@pytest.mark.parametrize("collateral", [None, "", {}, -1, True])
def test_invalid_collateral_does_not_hide_inventory(collateral):
    from backend.services.broker_sync.binance.earn import public_observation
    observation = {"spot_observation": {"free": "7", "locked": "3"}, "endpoints": {
        "position": {"status": "OBSERVED", "rows": [{"asset": "USDT", "totalAmount": "100", "collateralAmount": collateral}]}}}
    result = public_observation(observation)
    assert result["earn_native_total"] == "100"
    assert result["combined_native_reference"] == "110"
    assert result["earn_collateral_total"] is None
    assert result["earn_trade_available"] is None
    assert result["endpoints"]["position"]["status"] == "PARTIAL"


def test_zero_endpoint_activity_cannot_qualify_spot_period():
    from datetime import datetime, timezone
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    import json
    from backend.services.broker_sync.binance.earn import period_scope_issue, reconcile_native
    engine = create_engine('sqlite://')
    start = datetime(2026,12,21,tzinfo=timezone.utc)
    end = datetime(2026,12,22,tzinfo=timezone.utc)
    observation = {'spot_observation': {'free':'100','locked':'0'},
        'history_window_ms': {'startTime': int(start.timestamp()*1000), 'endTime': int(end.timestamp()*1000)},
        'endpoints': {key: {'status':'OBSERVED_EMPTY','rows':[], 'observed_at':end.isoformat()} for key in ('history/subscriptionRecord','history/redemptionRecord','history/rewardsRecord')}}
    def doc(run):
        return {'payload':{'sources':[{'source':'BINANCE_SPOT','accounts':[{'account_ref':'opaque','source_ref':f'position-sync-run:{run}'}]}]}}
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE position_snapshot_runs (id INTEGER,portfolio_id INTEGER,broker TEXT,account_id TEXT,sync_source TEXT,status TEXT,context_json TEXT,finished_at TEXT)'))
        for run, stamp in ((1,'2026-12-20T23:59:00+00:00'),(2,'2026-12-21T23:59:00+00:00')):
            observation['endpoints']['position']={'status':'OBSERVED_EMPTY','rows':[],'observed_at':stamp}
            conn.execute(text("INSERT INTO position_snapshot_runs VALUES(:run,1,'binance','a','api','success',:raw,:stamp)"),dict(run=run,raw=json.dumps({'usdt_flexible_observation':observation}),stamp=stamp))
    owner=('a',SimpleNamespace(account_ref='opaque'))
    with Session(engine) as session:
        assert period_scope_issue(session,1,owner,doc(1),doc(2),start,end) is None
        # Empty USDT history cannot certify all other pockets or contracts.
        combined = dict(usdt_flexible_observation=observation, binance_valuation={"status":"RECONCILED"})
        session.execute(text("UPDATE position_snapshot_runs SET context_json=:raw WHERE id=2"),dict(raw=json.dumps(combined)))
        assert period_scope_issue(session,1,owner,doc(1),doc(2),start,end)=="BINANCE_EARN_BOUNDARY_COVERAGE_UNVERIFIED"

        observation['endpoints']['history/subscriptionRecord']={'status':'OBSERVED','rows':[{'time':int(start.timestamp()*1000),'amount':'1'}]}
        session.execute(text('UPDATE position_snapshot_runs SET context_json=:raw WHERE id=2'),dict(raw=json.dumps({'usdt_flexible_observation':observation})))
        assert period_scope_issue(session,1,owner,doc(1),doc(2),start,end)=='BINANCE_EARN_PERIOD_ACTIVITY_UNVERIFIED'
        assert period_scope_issue(session,1,owner,None,None,start,end)=='BINANCE_EARN_BOUNDARY_COVERAGE_UNVERIFIED'
        assert period_scope_issue(session,1,('other',owner[1]),None,None,start,end) is None
    reward=dict(asset='USDT',productId='p',rewardId=1,type='BONUS',rewards='1')
    assert reconcile_native('100','0','102','0',subscriptions=[],redemptions=[],rewards=[reward,reward])['reason']=='REWARD_IDENTITY_CONFLICT'
    anonymous={key:value for key,value in reward.items() if key!='rewardId'}
    assert reconcile_native('100','0','102','0',subscriptions=[],redemptions=[],rewards=[anonymous,anonymous])['reward_identity_coverage']=='UNVERIFIED'


def test_period_rewards_only_unique_native_credited_rows():
    from datetime import datetime, timezone
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from backend.services.broker_sync.binance.earn import period_rewards
    import json
    engine = create_engine('sqlite://')
    start = datetime(2026, 12, 21, tzinfo=timezone.utc)
    end = datetime(2026, 12, 22, tzinfo=timezone.utc)
    stamp = '2026-12-21T23:00:00+00:00'
    row = dict(asset='USDT', productId='p', rewardId=7, type='REALTIME', rewards='0.1', time=int(start.timestamp()*1000))
    page = dict(status='OBSERVED', rows=[row], observed_at=stamp, page_sha256=['a'*64])
    meta = dict(usdt_flexible_observation=dict(endpoints={'position':dict(status='OBSERVED_EMPTY',rows=[],observed_at=stamp),'history/rewardsRecord':page}))
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE position_snapshot_runs (id INTEGER,portfolio_id INTEGER,broker TEXT,account_id TEXT,sync_source TEXT,status TEXT,context_json TEXT)'))
        conn.execute(text("INSERT INTO position_snapshot_runs VALUES(2,1,'binance','a','api','success',:raw)"),dict(raw=json.dumps(meta)))
    doc = {'payload':{'sources':[{'source':'BINANCE_SPOT','accounts':[{'account_ref':'opaque','source_ref':'position-sync-run:2'}]}]}}
    owner = ('a',SimpleNamespace(account_ref='opaque'))
    with Session(engine) as session:
        result = period_rewards(session,1,owner,doc,start,end)
        assert len(result)==1 and str(result[0][2])=='0.1'
        page['rows']=[row,row]
        session.execute(text('UPDATE position_snapshot_runs SET context_json=:raw'),dict(raw=json.dumps(meta)))
        assert period_rewards(session,1,owner,doc,start,end)==()
        page['rows']=[{k:v for k,v in row.items() if k!='rewardId'}]
        session.execute(text('UPDATE position_snapshot_runs SET context_json=:raw'),dict(raw=json.dumps(meta)))
        assert period_rewards(session,1,owner,doc,start,end)==()


def test_dynamic_reward_requires_product_owner_window_and_unique_native_event():
    from datetime import datetime, timezone, timedelta
    from backend.services.broker_sync.binance.earn import _credited_rewards

    begin = datetime(2026, 12, 17, tzinfo=timezone.utc)
    end = begin + timedelta(days=1)
    seen = end - timedelta(minutes=20)
    stamp = int(begin.timestamp()*1000)
    product = dict(asset="BTC", productId="test")
    row = dict(product, time=stamp, rewards="0.001", type="REALTIME", rewardId=100)
    def page(data):
        return dict(status="OBSERVED", total=len(data), rows=data, observed_at=seen.isoformat(),
                    page_sha256=["2"*64],identity_coverage="UNIQUE_OBSERVED")
    def inspect(rows, *, key=product, position=product, tail=seen, start=stamp, through=stamp+1):
        obs = dict(scope="BTC_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
                   history_window_ms={"startTime":start, "endTime":through},
                   endpoints={"position":page([position]),"list":page([key]),
                              "history/rewardsRecord":{**page(rows),"observed_at":tail.isoformat()}})
        return _credited_rewards(obs, "BTC", begin, end, 31)

    assert len(inspect([row,row|dict(rewardId=101)]))==2
    assert not inspect([row,row])
    assert not inspect([row],tail=end)
    assert not inspect([row],key=dict(product, productId="other"))
    assert not inspect([row],position=dict(product, asset="USDT"))
    assert not inspect([row],start=stamp+1)
    for edit in [dict(type="PENDING"),dict(status="FAILED"),dict(type="SUBSCRIPTION"),
                 dict(asset="USDC"),dict(rewardId=None),dict(productId="unknown")]:
        assert not inspect([row | edit])
