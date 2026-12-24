from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
import json
import pytest
from backend.services.action.m6_inventory import inventory
from backend.services.action.m6_monthly import METHOD
from backend.services.action.state_machine import OrderStatus


def record(ref, trade, side, qty, quote, fee, asset):
    sign = Decimal(1) if side == 'BUY' else Decimal(-1)
    movement = {'BTC': sign*Decimal(qty), 'USDT': -sign*Decimal(quote), 'BNB': Decimal(0)}
    movement[asset] -= Decimal(fee)
    return SimpleNamespace(is_exact_spot_order=True, side=side, status=OrderStatus.FILLED,
        broker_order_id=ref, submission_payload_json=json.dumps({'intent': {'strategy': 'M6', 'strategy_method': METHOD, 'account': '123'},
        'spot': {'account':'123','side':side,'quantity':qty}}), fill_sync_json=json.dumps({'reconciliation_pending':False,
        'terminal_followup':False, 'filled':qty,'quote_total':quote,'asset_deltas':{k:str(v) for k,v in movement.items()},
        'trades':{trade:{'qty':qty,'quoteQty':quote,'price':'100','commission':fee,'commissionAsset':asset}}}))


def read(rows):
    session = Mock()
    session.query.return_value.filter_by.return_value.all.return_value = rows
    result = inventory(session, 4, '123')
    session.query.return_value.filter_by.assert_called_once_with(broker_name='binance', portfolio_id=4, broker_account_id='123')
    return result


def test_exact_inventory_excludes_manual_and_counts_btc_fee():
    buy = record('10','1','BUY','.1','10','.001','BTC')
    sell = record('11','2','SELL','.05','5','.01','USDT')
    manual = SimpleNamespace(is_exact_spot_order=False)
    assert read([manual])['allocated_btc'] == 0
    result = read([sell, manual, buy])
    assert result['allocated_btc'] == Decimal('.049')
    assert result['net_trade_usdt'] == Decimal('-5.01')
    assert result == read([buy, sell])


def test_inventory_conflict_or_unsettled_rejected():
    buy = record('10','1','BUY','.1','10','0','USDT')
    duplicate = record('11','1','BUY','.1','10','0','USDT')
    with pytest.raises(ValueError, match='TRADE_CONFLICT'):
        read([buy, duplicate])
    with pytest.raises(ValueError, match='NEGATIVE'):
        read([record('11','2','SELL','.05','5','0','USDT')])
    buy.status = OrderStatus.UNKNOWN
    with pytest.raises(ValueError, match='RECONCILIATION_REQUIRED'):
        read([buy])
