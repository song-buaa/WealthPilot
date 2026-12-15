"""Synthetic account only. Absence never authorizes retirement."""
from datetime import timedelta
from hashlib import sha256
import json
import pytest

from app.models import Position
from tests.test_guojin_native_sync import env, native_api, publish, facts
from tests.test_guojin_daily_sync import daily, execute, fixed_synthetic_source_clock
from tests.test_guojin_launch_closeout import observed_profile, observed_exporter
from tests.guojin_native_fixtures import write_json


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def setup_exit(c, fault=None):
    observed_profile(c)
    first=publish(c)
    assert first.status=='success'
    export=observed_exporter(c)
    d=export(c.config,None,None,'review',c.now-timedelta(seconds=2))
    d.rename(c.root/'review')
    d=c.root/'review'
    f=d/'sgt.xls'
    f.write_bytes(f.read_bytes().replace(b'2.00\t2.00\t2.00',b'0.00\t2.00\t0.00').replace(b'160.00',b'0.00'))
    obs=d/'observations.json'
    data=json.loads(obs.read_bytes())
    data['markets']['sgt']['sha256']=digest(f)
    write_json(obs,data)
    for path in d.iterdir():path.chmod(0o600)
    with c.sessions() as db:
        def bound(symbol):
            r=db.query(Position).filter_by(symbol=symbol).one()
            return dict(position_id=r.id,quantity=r.quantity,fingerprint=c.api.fingerprint(r))
        exit_row=bound('2015.SGT:HK')
        sale=dict(**bound('510500:SH'),side='SELL',shareholder='SYNTHETIC-SHAREHOLDER',source_sha256='a'*64)
    proof=dict(schema='guojin.sgt-exit.v1',batch=d.name,account_id='fixture-owner',portfolio_id=7,
               observations_sha256=digest(obs),sgt={'02015':exit_row},stock_sales={'510500:SH':sale})
    if fault=='owner':proof['account_id']='other'
    if fault=='cas':sale['fingerprint']='f'*64
    if fault=='shareholder':sale['shareholder']='other'
    pin=d/'reviewed-exit.json'
    write_json(pin,proof)
    c.config['sgt_exit']=dict(batch=d.name,sha256=digest(pin))
    write_json(c.config_path,c.config)
    if fault=='missing':pin.unlink()
    if fault=='hash':f.write_bytes(b'changed')
    def reduced(*args):
        source=export(*args)
        (source/'sgt.xls').unlink()
        (source/'sgt.png').unlink()
        stock=source/'stock.txt'
        stock.write_bytes(b''.join(x for x in stock.read_bytes().splitlines(True) if not x.startswith(b'510500')).replace(b'1460.00',b'1000.00').replace(b'1490.00',b'1030.00'))
        o=source/'observations.json'
        items=json.loads(o.read_bytes())
        del items['markets']['sgt']
        items['markets']['stock']['sha256']=digest(stock)
        write_json(o,items)
        if fault in ('stock.txt','hgt.xls'):(source/fault).unlink()
        return source
    return reduced


def test_reviewed_exit_then_restore_three_channels(daily):
    c=daily
    reduced=setup_exit(c)
    result=execute(c,exporter=reduced)
    assert result['status']=='SUCCESS', result
    assert set(result['query_action_at'])=={'stock','hgt'}
    with c.sessions() as db:
        assert db.query(c.api.Snapshot).filter_by(symbol='2015.SGT:HK').count()==1
        assert db.query(c.api.Snapshot).filter_by(symbol='510500:SH').count()==1
        assert {p.symbol for p in db.query(Position)}=={'2015.HGT:HK','1234.HGT:HK','CASH-CNY:CN'}
    before=facts(c)
    assert publish(c).status=='success' and facts(c)==before
    del c.config['sgt_exit']
    write_json(c.config_path,c.config)
    c.now+=timedelta(seconds=10)
    assert execute(c,exporter=observed_exporter(c))['status']=='SUCCESS'
    with c.sessions() as db:
        assert db.query(Position).filter_by(symbol='2015.SGT:HK').one().quantity==2


@pytest.mark.parametrize('fault',['hash','missing','owner','cas','shareholder','stock.txt','hgt.xls'])
def test_exit_fail_closed(daily,fault):
    reduced=setup_exit(daily,fault)
    before=facts(daily)
    def pub(*args):
        r=publish(daily)
        if r.status!='success':raise ValueError(r.error)
        return dict(published=True,run_id=r.id)
    assert execute(daily,exporter=reduced,publisher=pub)['status']=='FAILED'
    assert facts(daily)==before


def test_current_not_reported_shares(env):
    files=env.files.copy()
    files['sgt']=files['sgt'].replace(b'2.00\t2.00\t2.00',b'2.00\t5.00\t2.00')
    r=env.api.parse_exports(files).rows[-1]
    assert r['quantity']==2 and r['reported_shares']==5
    files['sgt']=files['sgt'].replace(b'2.00\t5.00\t2.00',b'0.00\t5.00\t0.00')
    with pytest.raises(ValueError):env.api.parse_exports(files)


def test_same_day_reviewed_gap_is_not_cash_or_general_tolerance(env):
    from services.broker_sync.guojin.native_exports import parse_exports
    from zoneinfo import ZoneInfo
    day=env.query.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    scope=dict(observed_at=env.query.isoformat(), funds_bridge=dict(date=day, available="-0.25",
               frozen="0.25", withdrawable="0", cash="30", hk_available="19.75"))
    data=dict(stock=env.files["stock"].replace(b"1460.00",b"1300.00").replace(b"1490.00",b"1350.00"),
              hgt=env.files["hgt"])
    result=parse_exports(data,scope=scope)
    assert result.cash==30 and result.reconciliation["settlement_status"]=="UNKNOWN"
    assert result.reconciliation["reviewed_gap_cny"]=="20.00"
    for key in ("date","cash","frozen","available","withdrawable","hk_available"):
        with pytest.raises(ValueError,match="NATIVE_RECONCILIATION_FAILED"):
            parse_exports(data,scope={**scope,"funds_bridge":{**scope["funds_bridge"],key:"99"}})
