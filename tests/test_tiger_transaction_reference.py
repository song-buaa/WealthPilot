from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pandas as pd
import pytest

from backend.services.portfolio_history import estimate_archive as archive, report_trades, tiger_transactions as tx
from backend.services.portfolio_history.sources import dumps
from backend.services.portfolio_history.tiger_cash_bridge import read_tiger_cash_bridge
from tests.test_period_estimates import book

DAY = date(2026, 12, 17)
ALIASES = {("TIGER", "test"): {"b"}}
BOOK = book("TIGER", "b")
FIRST, LAST = tx._window(DAY)


def fill(i=1):
    return dict(account='test', action='SELL', id=i, transaction_time=FIRST+i,
                filled_quantity_scale=0, filled_amount=80, filled_quantity=4, filled_price=20,
                contract=dict(currency='USD', sec_type='STK', market='US', symbol='XYZ'))


def save(tmp_path, rows, **updates):
    data = dict(owner=BOOK.owner_digest, start_ms=FIRST, end_ms=LAST, symbol='XYZ', sec_type='STK',
                issued_at='2026-12-18T09:00:00+00:00', fetched_at='2026-12-18T09:00:01+00:00', limit=100, rows=rows)
    data.update(updates)
    raw = dumps(data)
    path = tx._path(tmp_path, BOOK.owner_digest, DAY)
    archive._replace(path, dumps(dict(payload=raw, sha256=sha256(raw.encode()).hexdigest())))
    return path


def read(tmp_path, aliases=ALIASES, day=DAY):
    return tx.read_executions(tmp_path, 1, aliases, day, day+timedelta(days=1))


def test_tiger_uses_actual_transactions_not_cash_or_order_and_deduplicates(tmp_path, monkeypatch):
    account = NS(account_ref='b')
    raw = NS(sources=[NS(source='TIGER', accounts=[account], intervals=[], identity_coverage='COMPLETE')],
             closing_boundary=None)
    history = dict(items=[], attribution=[], coverage=[], uncertain_events=[], issues=[])
    monkeypatch.setattr(report_trades, 'query', lambda *a, **kw:history)
    def projection(events=()):
        return report_trades.project(None, 1, raw, dict(events=events), DAY, DAY+timedelta(days=1), ALIASES, folder=tmp_path)
    assert projection()['known_execution_count'] == 0
    save(tmp_path, [fill(2), fill(1)])
    result=projection()
    assert result['known_execution_count']==2
    one, two=result['executions']
    assert one['source_reported_quote_amount']==one['gross_calculated_amount']=='80'
    assert one['executed_at_bjt'].endswith('00:00:00.001000+08:00')
    assert one['instrument_ref']=='XYZ:US' and one['source_event_id']!=two['source_event_id']
    assert one['realized_pnl']['status']=='UNKNOWN' and one['fees_status']=='PARTIAL'
    assert result['coverage'][0]['status']=='PARTIAL' and result['coverage'][0]['actual_execution_count'] is None
    event, _ = read(tmp_path)[0]
    assert projection([{**event, 'kind':'EXECUTION', 'quality':'FACT'}])['known_execution_count']==2
    assert projection([{**event, 'kind':'EXECUTION', 'quality':'UNKNOWN'}])['known_execution_count']==1


@pytest.mark.parametrize("change", [
    dict(account="wrong"),dict(id=None),dict(id=0),dict(transaction_time=FIRST-1),
    dict(transaction_time=LAST+1),dict(transaction_time=FIRST//1000),dict(action="CANCEL"),
    dict(filled_price=0),dict(filled_amount=99),dict(filled_quantity_scale=2),
    dict(contract=dict(fill()['contract'],market='HK')),dict(contract=dict(fill()['contract'],sec_type='OPT')),
])
def test_invalid_rows_reject_entire_receipt(tmp_path, change):
    save(tmp_path, [fill(1), dict(fill(2),**change)])
    assert not read(tmp_path)


def test_identity_scope_page_revision_and_integrity(tmp_path):
    save(tmp_path,[fill(),fill()]);assert not read(tmp_path)
    save(tmp_path,[fill()],owner="wrong");assert not read(tmp_path)
    save(tmp_path,[fill()],start_ms=FIRST-1);assert not read(tmp_path)
    save(tmp_path,[fill()],symbol="OTHER");assert not read(tmp_path)
    save(tmp_path,[fill()],fetched_at="2026-12-17T01:00:00");assert not read(tmp_path)
    save(tmp_path,[fill(i+1) for i in range(100)]);assert not read(tmp_path)
    f=save(tmp_path,[fill()])
    assert not read(tmp_path,day=DAY+timedelta(days=1))
    assert not read(tmp_path,{**ALIASES,("TIGER","other"):{"b"}})
    assert not read(tmp_path,{("TIGER","test"):{"b","collision"}})
    f.write_text(f.read_text().replace('SELL', 'BUY'))
    assert not read(tmp_path)


def test_existing_sync_widens_one_page_to_prove_a_quiet_day(tmp_path,monkeypatch):
    class Clock(datetime):
        @staticmethod
        def now(tz=None):
            return datetime(2026, 12, 18, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(archive,"datetime",Clock)
    client = Mock()
    current = DAY+timedelta(days=1)
    rows = [dict(id='old',seg_type='SEC',type='分红',desc='XYZ-DIVIDEND', currency='USD',
                 updated_at=FIRST + 2400, business_date=DAY.isoformat(),amount=1,
                 page=1,page_count=1,item_count=1)]
    client.get_fund_details.return_value=pd.DataFrame(rows)
    archive._archive_tiger_ledger(tmp_path, BOOK, 'test', client, DAY)
    client.reset_mock()
    archive._archive_tiger_current_observation(tmp_path, BOOK, 'test', client, current)
    assert client.get_fund_details.call_count==1
    assert client.get_fund_details.call_args.kwargs['start_date']==DAY.isoformat()
    assert client.get_fund_details.call_args.kwargs['end_date']==current.isoformat()
    first=datetime(2026,12,17,14,tzinfo=timezone.utc)
    last=first+timedelta(days=1)
    bridge=read_tiger_cash_bridge(tmp_path,1,'b',ALIASES,first,last)
    assert bridge and not bridge['cash_changes'] and not bridge['unresolved']
    archive._archive_tiger_current_observation(tmp_path, BOOK, 'test', client, current)
    assert client.get_fund_details.call_count==1 and not client.get_transactions.called
    assert not client.get_funding_history.called


def test_archive_stock_transaction_on_closed_trade_day_and_reuse(tmp_path, monkeypatch):
    class Clock(datetime):
        @staticmethod
        def now(tz=None):
            return datetime(2026, 12, 18, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(tx,'datetime',Clock)
    provider=Mock()
    provider.get_transactions.return_value=[NS(**dict(fill(),contract=NS(**fill()['contract'],multiplier=None)))]
    ledger=[dict(type='交易', currency='USD')]
    tx.archive_fills(tmp_path,BOOK,'test',provider,[],DAY)
    assert not provider.get_transactions.called
    tx.archive_fills(tmp_path,BOOK,'test',provider,ledger,DAY)
    tx.archive_fills(tmp_path,BOOK,'test',provider,ledger,DAY)
    assert provider.get_transactions.call_count==1
    assert len(read(tmp_path))==1
    assert tx._path(tmp_path,BOOK.owner_digest,DAY).stat().st_mode & 0o077 == 0


def test_empty_unpaged_response_stays_unqualified(tmp_path):
    provider = Mock()
    provider.get_fund_details.return_value = pd.DataFrame([])
    with pytest.raises(ValueError, match='TIGER_PAGE_UNVERIFIED'):
        archive._archive_tiger_current_observation(tmp_path, BOOK, 'test', provider, DAY)
    assert not list(tmp_path.iterdir()) and not provider.get_transactions.called


def test_completed_ledger_signal_only_triggers_original_fill_lookup(tmp_path, monkeypatch):
    class Clock(datetime):
        @staticmethod
        def now(tz=None):
            return datetime(2026, 12, 18, 14, tzinfo=timezone.utc)
    monkeypatch.setattr(archive, 'datetime', Clock)
    monkeypatch.setattr(tx, 'datetime', Clock)
    provider = Mock()
    provider.get_fund_details.return_value = pd.DataFrame([
        dict(id='signal',seg_type='SEC',type='交易',desc='卖出-XYZ',currency='USD',
             updated_at=FIRST+2000, business_date=DAY.isoformat(),amount=80,
             page=1,page_count=1,item_count=1)])
    provider.get_transactions.return_value = [NS(**dict(fill(),contract=NS(**fill()['contract'],multiplier=None)))]
    archive._archive_tiger_ledger(tmp_path, BOOK,'test',provider,DAY)
    current=DAY+timedelta(days=1)
    for _ in range(2):
        archive._archive_tiger_current_observation(tmp_path, BOOK,'test',provider,current)
    assert provider.get_fund_details.call_count==2
    provider.get_transactions.assert_called_once_with(account='test',sec_type='STK',start_time=FIRST,end_time=LAST,limit=100)
    assert read(tmp_path)[0][0]['quantity']=='4'
