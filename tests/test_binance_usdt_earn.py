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
