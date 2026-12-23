"""Native ledger authority; all values synthetic, no live broker calls."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from backend.services.action.tests.test_ibkr_adapter import _make_adapter
from backend.services.execution_batch.calculator import select_authoritative_cash


def row(tag, value, currency='USD', account='DU1234567', modelCode=''):
    return SimpleNamespace(tag=tag,value=str(value),currency=currency,account=account,modelCode=modelCode)


def adapter(values):
    a=_make_adapter(); a._ensure_connected=MagicMock()
    a._ib.reqAccountUpdatesAsync=AsyncMock()
    a._ib.accountValues.return_value=values
    a._ib.wrapper.accountValues={('DU1234567','old','USD',''):row('old',999),('other','old','USD',''):row('old',111)}
    return a


@pytest.mark.parametrize('prefix',['','$LEDGER-'])
def test_native_currency_not_converted_aggregate(prefix):
    a=adapter([row(prefix+'CashBalance',120),row(prefix+'CashBalance',30,'CNH'),
               row(prefix+'CashBalance',125,'BASE'),row('TotalCashValue',125),
               row('AvailableFunds',20000),row('BuyingPower',80000),
               row(prefix+'CashBalance',999,account='DU9999999'),
               row(prefix+'CashBalance',888,modelCode='model')])
    cash=a.get_cash_snapshot('USD')
    assert select_authoritative_cash(cash)[0]==120
    assert cash['account_base_TotalCashValue']==125
    assert 'TotalCashValue' not in cash and 'BuyingPower' not in cash
    assert a.get_account_info()['cash_balances']==[{'currency':'CNH','amount':30},{'currency':'USD','amount':120}]
    assert ('DU1234567','old','USD','') not in a._ib.wrapper.accountValues
    assert ('other','old','USD','') in a._ib.wrapper.accountValues
    assert a._ib.reqAccountUpdatesAsync.await_count==2
    assert a._ib.client.reqAccountUpdates.call_count==2
    a._ib.client.reqAccountUpdates.assert_called_with(False,'DU1234567')


@pytest.mark.parametrize('values,reason',[
    ([row('TotalCashValue',5000)],'UNAVAILABLE'),
    ([row('$LEDGER-CashBalance','NaN')],'INVALID'),
    ([row('$LEDGER-CashBalance',100),row('CashBalance',101)],'CONFLICT'),
    ([row('$LEDGER-CashBalance',100,'CNH')],'UNAVAILABLE:USD'),
])
def test_missing_bad_or_wrong_currency_fails_closed(values,reason):
    with pytest.raises(ConnectionError,match=reason):adapter(values).get_cash_snapshot('USD')


def test_zero_and_negative_cash_are_never_replaced_by_buying_power():
    a=adapter([row('$LEDGER-CashBalance',0),row('BuyingPower',10000)])
    assert select_authoritative_cash(a.get_cash_snapshot())[0]==0
    a._ib.accountValues.return_value=[row('$LEDGER-CashBalance',-10),row('BuyingPower',10000)]
    with pytest.raises(Exception):select_authoritative_cash(a.get_cash_snapshot())


def test_refresh_timeout_disconnects_incomplete_cache():
    a=adapter([row('$LEDGER-CashBalance',10000)])
    a._ib.reqAccountUpdatesAsync=AsyncMock(side_effect=TimeoutError('accountDownloadEnd'))
    with pytest.raises(TimeoutError):a.get_cash_snapshot()
    a._ib.disconnect.assert_called_once()
    assert not a._connected


def test_concurrent_account_downloads_are_serialized():
    a=adapter([row('$LEDGER-CashBalance',100)])
    running=0
    async def download(*args):
        nonlocal running
        running+=1
        assert running==1
        await asyncio.sleep(.01)
        running-=1
    a._ib.reqAccountUpdatesAsync=download
    async def run():
        return await asyncio.gather(a._fresh_account_values(),a._fresh_account_values())
    assert len(asyncio.run(run()))==2


@pytest.mark.parametrize('navs,expected', [
    ([row('NetLiquidation', 150, 'USD')], True),
    ([row('NetLiquidation', 150, 'USD'), row('NetLiquidation', 150, 'BASE')], True),
    ([row('NetLiquidation', 150, 'BASE')], False),
    ([row('NetLiquidation', 150, 'USD'), row('NetLiquidation', 1000, 'HKD')], False),
    ([row('NetLiquidation', 150, 'USD'), row('NetLiquidation', 151, 'USD')], False),
    ([row('NetLiquidation', 'NaN', 'USD')], False),
])
def test_native_net_liquidation_keeps_only_unambiguous_currency(navs, expected):
    a=adapter([row('CashBalance', 120), *navs])
    result=a.get_account_info()
    assert ('native_net_liquidation' in result) is expected
    if expected:
        assert result['native_net_liquidation']==dict(amount='150.0', currency='USD', scope='ACCOUNT',
            source='IBKR_ACCOUNT_DOWNLOAD_NET_LIQUIDATION', account_bound=True,
            observed_at=result['account_queried_at'], effective_at=None)
    a._ib.reqAccountUpdatesAsync.assert_awaited_once()


@pytest.mark.parametrize("values,stage", [
    ([row("CashBalance", 100), row("accountReady", "false")], "ACCOUNT_NOT_READY"),
    ([row("TotalCashValue", 100)], "NATIVE_CASH_MISSING"),
    ([row("CashBalance", 100), row("$LEDGER-CashBalance", 101)], "NATIVE_CASH_CONFLICT"),
])
def test_account_diagnostic_records_only_fixed_facts(values, stage):
    from backend.services.action.brokers import ibkr_diagnostics as diagnostic
    a = adapter(values)
    attempt = diagnostic.Attempt(1)
    token = diagnostic.active.set(attempt)
    try:
        with pytest.raises(ConnectionError):
            a.get_account_info()
    finally:
        diagnostic.active.reset(token)
    result = attempt.snapshot("failed")
    assert result["stage"] == stage
    assert result["download_complete"] is True
    assert result["download_rows"] == len(values)
    assert "DU1234567" not in str(result)


def test_download_timeout_diagnostic_disconnects_and_leaves_no_completed_callback():
    from backend.services.action.brokers import ibkr_diagnostics as diagnostic
    a = adapter([row("CashBalance", 100)])
    a._ib.reqAccountUpdatesAsync = AsyncMock(side_effect=TimeoutError("PRIVATE"))
    attempt = diagnostic.Attempt(1)
    token = diagnostic.active.set(attempt)
    try:
        with pytest.raises(TimeoutError):
            a.get_account_info()
    finally:
        diagnostic.active.reset(token)
    result = attempt.snapshot("failed")
    assert result["stage"] == "ACCOUNT_DOWNLOAD_TIMEOUT"
    assert result["connected"] is False
    assert result["download_complete"] is False
    assert result["download_rows"] is None
    assert "PRIVATE" not in str(result)
    a._ib.disconnect.assert_called_once()


def test_sdk_codes_are_fixed_and_late_events_do_not_change_next_attempt():
    from backend.services.action.brokers import ibkr_diagnostics as diagnostic
    class Event:
        def __init__(self):
            self.handlers = []
        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self
        def __isub__(self, handler):
            self.handlers.remove(handler)
            return self
        def emit(self, code):
            for handler in self.handlers:
                handler(42, code, "PRIVATE", None)
    ib = SimpleNamespace(errorEvent=Event())
    attempt = diagnostic.Attempt(1)
    token = diagnostic.active.set(attempt)
    try:
        with diagnostic.observe_events(ib):
            ib.errorEvent.emit(326)
            ib.errorEvent.emit(99999)
        ib.errorEvent.emit(1100)
    finally:
        diagnostic.active.reset(token)
    assert attempt.snapshot("failed")["event_codes"] == [326]
    assert not ib.errorEvent.handlers
