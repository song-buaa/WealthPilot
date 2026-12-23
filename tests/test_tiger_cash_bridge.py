from datetime import datetime, timezone
from hashlib import sha256
from decimal import Decimal

from backend.services.portfolio_history.period_estimates import owner_digest
from backend.services.portfolio_history.sources import dumps
from backend.services.portfolio_history.tiger_cash_bridge import read_tiger_cash_bridge


def test_cash_bridge_uses_observation_clocks_and_funding_corroboration(tmp_path):
    owner = owner_digest(1, 'TIGER', 'native', 'account')
    alias = {('TIGER', 'native'): {'account'}}
    def stamp(hour, minute=0):
        return int(datetime(2026, 12, 21, hour, minute, tzinfo=timezone.utc).timestamp()*1000)
    def row(key, kind, amount, currency, when, day='2026-12-21', desc=''):
        return dict(id=key, type=kind, amount=amount, currency=currency, updated_at=when,
                    business_date=day, desc=desc, seg_type='SEC',page=1,page_count=1,item_count=4)
    rows=[row('p','出金',-100,'HKD',stamp(2)),row('s','交易',10,'USD',stamp(3),desc='卖出-META'),
          row('f','换汇-基础货币',-10,'USD',stamp(4),desc='USD兑HKD'),
          row('g','换汇-报价货币',78,'HKD',stamp(4),desc='USD兑HKD')]
    rows[1]['contract_name']='fixture'
    def write(name, payload):
        raw=dumps(payload);(tmp_path/name).write_text(dumps(dict(payload=raw,sha256=sha256(raw.encode()).hexdigest())))
        (tmp_path/name).chmod(0o600)
    write(f'tiger-sec-window-{owner}-2026-12-21-2026-12-21.json',dict(owner=owner,start='2026-12-21',end='2026-12-21',fetched_at='2026-12-22T00:00:00+00:00',rows=rows))
    write(f'tiger-funding-{owner}-2026-12-21.json',dict(owner=owner,day='2026-12-21',rows=[dict(id='p',type_desc='出金',currency='HKD',amount=-100,business_date='2026/12/21',completed_status=True,updated_at=stamp(2))]))
    # Earlier NY date needs separate coverage: date label alone is never sufficient.
    start=datetime(2026,12,20,14,tzinfo=timezone.utc);end=datetime(2026,12,21,14,tzinfo=timezone.utc)
    assert read_tiger_cash_bridge(tmp_path,1,'account',alias,start,end) is None
    earlier=row('prior','交易',5,'USD',stamp(0),day='2026-12-20');earlier['item_count']=1
    # An actual earlier booking outside the observation interval.
    earlier['updated_at']=int(datetime(2026,12,20,12,tzinfo=timezone.utc).timestamp()*1000)
    write(f'tiger-sec-{owner}-2026-12-20.json',dict(owner=owner,end='2026-12-20',fetched_at='2026-12-21T14:00:00+00:00',rows=[earlier]))
    result=read_tiger_cash_bridge(tmp_path,1,'account',alias,start,end)
    assert result['cash_changes']=={'HKD':Decimal(-22),'USD':Decimal(0)}
    assert len(result['principal'])==1 and result['principal'][0]['amount']=='-100'
    assert result['principal'][0]['transfer_scope']=='UNKNOWN'
    assert result['unresolved']==[] and result['quality']=='REFERENCE_PARTIAL'
    # A later wider page repeats identical business rows with different page counts.
    wider=[dict(r,item_count=5,timestamp=stamp(15)) for r in [earlier,*rows]]
    write(f'tiger-sec-{owner}-2026-12-21.json',dict(owner=owner,end='2026-12-21',fetched_at='2026-12-22T14:00:00+00:00',rows=wider))
    assert read_tiger_cash_bridge(tmp_path,1,'account',alias,start,end)['cash_changes']==result['cash_changes']
    (tmp_path/f'tiger-sec-{owner}-2026-12-21.json').unlink()
    write(f'tiger-sec-window-{owner}-2026-12-21-2026-12-21.json',dict(owner=owner,start='2026-12-21',end='2026-12-21',fetched_at='2026-12-21T13:59:00+00:00',rows=rows))
    assert read_tiger_cash_bridge(tmp_path,1,'account',alias,start,end) is None
    rows[0]['amount']=-99
    write(f'tiger-sec-window-{owner}-2026-12-21-2026-12-21.json',dict(owner=owner,start='2026-12-21',end='2026-12-21',fetched_at='2026-12-22T00:00:00+00:00',rows=rows))
    result=read_tiger_cash_bridge(tmp_path,1,'account',alias,start,end)
    assert result['principal']==[] and result['unresolved']
