"""Confirmed Guojin inventory in the existing scoped position and history stores."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from threading import Lock
from zoneinfo import ZoneInfo

from sqlalchemy import text
from app.models import Position as BusinessPosition
from backend.services.action.ownership import portfolio_scope
from backend.services.broker_sync.guojin.native_exports import read_config
from backend.services.broker_sync.guojin.adapter import GuojinAdapter
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.repository import PositionSnapshotRepository, context
from services.broker_sync.schema import cash_position

SOURCE = 'guojin_manual_market'
PREFIX = 'guojin-manual:'
BJT = ZoneInfo('Asia/Shanghai')
_pending = {}
_lock = Lock()


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=str)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _money(value, *, signed=False):
    if not isinstance(value, str) or not re.fullmatch(r'-?\d{1,14}(?:\.\d{1,8})?', value):
        raise ValueError('GUOJIN_MANUAL_INVALID_AMOUNT')
    result = Decimal(value)
    if not signed and result < 0:
        raise ValueError('GUOJIN_MANUAL_INVALID_AMOUNT')
    return result


def _rows(db, pid, account):
    return db.query(BusinessPosition).filter_by(portfolio_id=pid, broker='guojin', broker_account_id=account,
                                               sync_source='api').all()


def active(db, pid, account):
    # This durable authority marker also fences delayed native batches.
    return db.query(PositionSnapshotRun).filter_by(portfolio_id=pid, broker='guojin', account_id=account,
        status='success').filter(text("json_extract(context_json, '$.source') = :source")).params(source=SOURCE).count() > 0


def _scope(db, pid):
    config = read_config(Path(os.environ['GUOJIN_NATIVE_CONFIG']))
    if config['portfolio_id'] != pid or portfolio_scope(db) != pid:
        raise ValueError('GUOJIN_MANUAL_SCOPE_INVALID')
    account = config['account_id']
    if not active(db, pid, account) and not _rows(db, pid, account):
        raise ValueError('GUOJIN_MANUAL_ACCOUNT_UNPROVEN')
    return account


def _version(db, pid, account):
    latest = db.query(PositionSnapshotRun.id).filter_by(portfolio_id=pid, broker='guojin', account_id=account,
        status='success').order_by(PositionSnapshotRun.id.desc()).first()
    return _digest([latest[0] if latest else None, [dict(id=r.id, symbol=r.symbol, quantity=r.quantity,
        current_price=r.current_price, market_value_cny=r.market_value_cny, currency=r.currency)
        for r in sorted(_rows(db,pid,account),key=lambda row:row.id)]])


def _symbol(raw):
    m = re.fullmatch(r'(\d{4,5})(?:\.HK|\.HGT:HK|:HK)?', raw or '')
    if not m or int(m[1]) == 0:
        raise ValueError('GUOJIN_MANUAL_HGT_SYMBOL_REQUIRED')
    return f'{int(m[1]):04d}.HGT:HK'


def _market(symbols):
    from backend.services.market_data.quote_service import market_quotes
    codes = [s.split('.')[0]+':HK' for s in symbols]
    if not codes:
        return {}
    rows = market_quotes(codes, allow_network=True)['quotes']
    return {symbol: q for symbol,q in zip(symbols,rows) if q.get('status')=='AVAILABLE' and q.get('symbol') == symbol.split('.')[0]+':HK'
            and q.get('currency')=='HKD' and q.get('freshness') in {'REALTIME','DELAYED','RECENT_CLOSE'}}


def _latest(db,pid,account):
    row = db.query(PositionSnapshotRun).filter_by(portfolio_id=pid,broker='guojin',account_id=account,status='success').order_by(PositionSnapshotRun.id.desc()).first()
    return context(row) if row else {}


def _inventory(db,pid,account):
    old = _latest(db,pid,account)
    if old.get('source') == SOURCE:
        return old['manual_inventory'], old.get('cash_balance_cny'), old['positions_as_of'], old.get('cash_as_of')
    return [], None, None, None


def _normalize(db,pid,account,request):
    operation = request['operation']
    day = date.fromisoformat(request['business_date'])
    if day > datetime.now(BJT).date() or not request.get('observation_ref'):
        raise ValueError('GUOJIN_MANUAL_DATE_OR_EVIDENCE_INVALID')
    holdings,cash,position_clock,cash_clock = _inventory(db,pid,account)
    if position_clock and day < date.fromisoformat(position_clock[:10]):
        raise ValueError('GUOJIN_MANUAL_OLDER_OBSERVATION')
    old = {r['symbol']:dict(r) for r in holdings}
    event = request.get('event')
    for field in ('available_cash_cny','withdrawable_cash_cny'):
        if request.get(field) is not None: _money(request[field], signed=field=='available_cash_cny')
    if operation == 'calibration':
        if event or request.get('holdings') is None:
            raise ValueError('GUOJIN_MANUAL_CALIBRATION_REQUIRED')
        if len(request['holdings']) > 20:
            raise ValueError('GUOJIN_MANUAL_LIMIT')
        old = {}
        for row in request['holdings']:
            symbol = _symbol(row['symbol']); qty = _money(row['quantity'])
            if symbol in old or qty != qty.to_integral_value():
                raise ValueError('GUOJIN_MANUAL_QUANTITY_INVALID')
            available = _money(row['available_quantity']) if row.get('available_quantity') is not None else None
            if available is not None and available > qty:
                raise ValueError('GUOJIN_MANUAL_QUANTITY_INVALID')
            for field in ('reference_price_hkd','broker_cost_hkd','broker_market_value_cny','broker_pnl_cny'):
                if row.get(field) is not None: _money(row[field], signed=field=='broker_pnl_cny')
            old[symbol] = dict(row,symbol=symbol,quantity=str(qty))
        position_clock = day.isoformat()
    elif operation in {'execution','cash_fact'} and event and position_clock:
        if request.get('holdings') is not None or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}',event.get('event_id','')):
            raise ValueError('GUOJIN_MANUAL_EVENT_INVALID')
        repeated = db.execute(text("SELECT 1 FROM manual_wealth_receipts WHERE portfolio_id=:pid AND preview_id LIKE :prefix AND json_extract(receipt_json,'$.request.event.event_id')=:event LIMIT 1"),
                              dict(pid=pid,prefix=PREFIX+'%',event=event['event_id'])).first()
        if repeated: raise ValueError('GUOJIN_MANUAL_EVENT_ALREADY_RECORDED')
        if operation=='execution':
            symbol=_symbol(event['symbol']);qty=_money(event['quantity']); price=_money(event['price_hkd'])
            if event['kind']!='EXECUTION' or event['direction'] not in {'BUY','SELL'} or qty<=0 or price<=0 or qty!=qty.to_integral_value():
                raise ValueError('GUOJIN_MANUAL_EVENT_INVALID')
            row=old.get(symbol,dict(symbol=symbol,name=symbol,quantity='0'))
            delta=qty if event['direction']=='BUY' else -qty
            remaining=Decimal(row['quantity'])+delta
            if remaining<0: raise ValueError('GUOJIN_MANUAL_QUANTITY_INVALID')
            old[symbol]=dict(row,quantity=str(remaining),available_quantity=None,reference_price_hkd=str(price),broker_cost_hkd=None)
            position_clock=day.isoformat()
            if event.get('fee_hkd') is not None: _money(event['fee_hkd'])
            cash=None;cash_clock=None # actual settlement is separately confirmed
        elif (event['kind'] not in {'CASH_TRANSFER','DIVIDEND'} or event['direction'] not in {'IN','OUT'}
              or (event['kind']=='DIVIDEND' and event['direction']!='IN') or _money(event['amount_cny'])<=0):
            raise ValueError('GUOJIN_MANUAL_EVENT_INVALID')
        else:
            cash=None;cash_clock=None
    else:
        raise ValueError('GUOJIN_MANUAL_OPERATION_INVALID')
    if request.get('cash_cny') is not None:
        cash=str(_money(request['cash_cny'],signed=True));cash_clock=day.isoformat()
    elif operation=='calibration':
        cash=None;cash_clock=None
    return [row for row in old.values() if Decimal(row['quantity'])>0],cash,position_clock,cash_clock


def _value(account,holdings,cash,quotes):
    adapter=GuojinAdapter(account); now=datetime.now(timezone.utc); positions=[]; prices=[]; issues=['MANUAL_HISTORY_PARTIAL']
    for row in holdings:
        symbol=row['symbol']; q=quotes.get(symbol)
        if not q:
            reference=row.get('last_good_price_hkd') or row.get('reference_price_hkd')
            if reference is None:
                raise ValueError('GUOJIN_MANUAL_PRICE_UNAVAILABLE')
            quote=_money(reference); issues.append('GUOJIN_PRICE_LAST_GOOD_OR_USER_REFERENCE')
        else:
            quote=Decimal(str(q['price'])); prices.append(q.get('quote_time') or q.get('trading_date'))
        if quote<=0: raise ValueError('GUOJIN_MANUAL_PRICE_UNAVAILABLE')
        qty=Decimal(row['quantity'])
        if q: row['last_good_price_hkd']=str(quote)
        pos=adapter.to_position(dict(symbol=symbol,raw_symbol=symbol.split('.')[0],name=row.get('name') or symbol,
            quantity=qty,available_quantity=row.get('available_quantity'),currency='HKD',last_price=quote,market_value=qty*quote,
            security_type='USER_CONFIRMED_HGT_POSITION'),now)
        positions.append(pos.model_copy(update=dict(avg_cost=None,cost_basis=None,unrealized_pnl=None,unrealized_pnl_pct=None,
            raw_data={'source_channel':SOURCE,'security_symbol':symbol.replace('.HGT',''),'user_observation':row,'quote':q})))
    if cash is None: issues.append('CASH_BALANCE_UNKNOWN')
    else: positions.append(cash_position('guojin',account,'CNY',Decimal(cash),now))
    return positions, min(prices,default=None) if len(prices)==len(holdings) and all(prices) else None,issues


def preview(session, portfolio_id, request):
    account=_scope(session,portfolio_id); version=_version(session,portfolio_id,account)
    holdings,cash,pclock,cclock=_normalize(session,portfolio_id,account,request)
    prior = {r.symbol: str(r.quantity) for r in _rows(session,portfolio_id,account) if r.vehicle_type != 'CASH'}
    previous = _latest(session,portfolio_id,account)
    session.rollback()
    quotes=_market([r['symbol'] for r in holdings]); valued,price_at,issues=_value(account,[dict(r) for r in holdings],cash,quotes)
    from app.fx_service import fx_service, use_daily_valuation
    with use_daily_valuation():
        fx=fx_service.get_quote('HKD','CNY').to_dict() if holdings else None
    indicative=[dict(symbol=p.symbol,quantity=str(p.quantity),price=str(p.current_price),currency=p.currency,
                     market_value_cny=str((p.market_value*Decimal(str(fx['rate']))).quantize(Decimal('0.01'))) if p.currency=='HKD' and fx and fx.get('rate') is not None else str(p.market_value) if p.currency=='CNY' else None) for p in valued]
    token=secrets.token_hex(32); frozen=dict(pid=portfolio_id,account=account,version=version,request=request,
        position_confirmed_at=previous.get('position_confirmed_at') if request['operation']=='cash_fact' else None,
        holdings=holdings,cash=cash,positions_as_of=pclock,cash_as_of=cclock)
    fp=_digest(frozen); expiry=datetime.now(timezone.utc)+timedelta(minutes=15)
    with _lock:
        for key in [key for key, value in _pending.items() if value[0] <= datetime.now(timezone.utc)]:
            del _pending[key]
        if len(_pending)>=16: raise ValueError('GUOJIN_MANUAL_PREVIEW_LIMIT')
        _pending[token]=(expiry,fp,frozen)
    return dict(preview_token=token,fingerprint=fp,required_confirmation='确认更新国金持仓 '+fp[:12],expires_at=expiry.isoformat(),
        holdings=holdings,cash_cny=cash,positions_as_of=pclock,observation_ref=request['observation_ref'],
        operation=request['operation'],business_date=request['business_date'],event=request.get('event'),
        available_cash_cny=request.get('available_cash_cny'),withdrawable_cash_cny=request.get('withdrawable_cash_cny'),
        previous_cash_cny=previous.get('cash_balance_cny'),previous_quantities=prior, indicative_valuation=indicative, fx=fx, price_as_of=price_at, issues=issues,
        valuation_basis='MARKET_QUOTE_AT_COMMIT',cash_quality='UNKNOWN' if cash is None else 'USER_CONFIRMED')


def commit(session,portfolio_id,preview_token,fingerprint,confirmation):
    if confirmation!='确认更新国金持仓 '+fingerprint[:12]: raise ValueError('GUOJIN_MANUAL_CONFIRMATION_REQUIRED')
    account=_scope(session,portfolio_id); key=PREFIX+fingerprint
    saved=session.execute(text('SELECT receipt_json FROM manual_wealth_receipts WHERE portfolio_id=:p AND preview_id=:k'),dict(p=portfolio_id,k=key)).scalar()
    if saved:
        row=json.loads(saved)
        if row['token_sha256']!=_digest(preview_token): raise ValueError('GUOJIN_MANUAL_CONTENT_CHANGED')
        return dict(status='COMMITTED',run_id=row['run_id'],replayed=True)
    with _lock: pending=_pending.get(preview_token)
    if not pending or pending[0]<=datetime.now(timezone.utc) or pending[1]!=fingerprint: raise ValueError('GUOJIN_MANUAL_PREVIEW_EXPIRED')
    frozen=pending[2]
    if (frozen['pid'],frozen['account'],frozen['version'])!=(portfolio_id,account,_version(session,portfolio_id,account)):
        raise ValueError('GUOJIN_MANUAL_VERSION_CONFLICT')
    frozen=dict(frozen)
    if frozen['request']['operation']!='cash_fact':
        frozen['position_confirmed_at']=datetime.now(timezone.utc).isoformat()
    result=_publish(session,portfolio_id,account,frozen,key,preview_token)
    with _lock: _pending.pop(preview_token,None)
    return result


def _publish(db,pid,account,frozen,key=None,token=None):
    previous=_latest(db,pid,account)
    db.rollback()
    holdings=[dict(r) for r in frozen['holdings']]; cash=frozen['cash']
    quotes=_market([r['symbol'] for r in holdings]); positions,price_at,issues=_value(account,holdings,cash,quotes)
    if key is None and len(quotes)!=len(holdings):
        return dict(status='LAST_GOOD_RETAINED')
    info=dict(source=SOURCE,complete=True,empty_confirmed=not positions,issues=issues,positions_as_of=frozen['positions_as_of'],
              position_confirmed_at=frozen.get('position_confirmed_at'),
              cash_as_of=frozen['cash_as_of'],price_as_of=price_at,manual_inventory=holdings,cash_balance_cny=cash,
              available_cash_cny=(frozen.get('request') or {}).get('available_cash_cny') if key else previous.get('available_cash_cny'),
              withdrawable_cash_cny=(frozen.get('request') or {}).get('withdrawable_cash_cny') if key else previous.get('withdrawable_cash_cny'),
              liquidity_as_of=frozen['request']['business_date'] if key and any(frozen['request'].get(field) is not None for field in ('available_cash_cny','withdrawable_cash_cny')) else previous.get('liquidity_as_of') if not key else None,
              ownership_mode='USER_CONFIRMED',request=frozen.get('request'))
    def reconcile(session,upsert,snapshots):
        if frozen['version']!=_version(session,pid,account):raise ValueError('GUOJIN_MANUAL_VERSION_CONFLICT')
        for snap in snapshots:upsert._upsert_single(snap,allow_legacy_claim=False)
        symbols={s.symbol for s in snapshots}
        for row in _rows(session,pid,account):
            if row.symbol not in symbols:session.delete(row)
    def after(session,run_id):
        run=session.get(PositionSnapshotRun,run_id);meta=context(run)
        if cash is None:meta.update(complete=False,source_completeness='PARTIAL')
        if key:
            request=frozen['request'];event=request.get('event')
            if event:
                _record_event(session,pid,account,request)
            receipt=dict(run_id=run_id,token_sha256=_digest(token),request=request,items=[],status='COMMITTED')
            session.execute(text('INSERT INTO manual_wealth_receipts (portfolio_id,preview_id,fingerprint,committed_at,receipt_json) VALUES (:p,:k,:f,:at,:r)'),dict(p=pid,k=key,f=key.removeprefix(PREFIX),at=datetime.now(timezone.utc).isoformat(),r=_json(receipt)))
        run.context_json=_json(meta)
    db.info['portfolio_id']=pid
    run=PositionSnapshotRepository(db).synchronize('guojin',account,lambda:positions,triggered_by='user_confirmed' if key else 'market_valuation',metadata=lambda:info,reconcile=reconcile,after_upsert=after,retries=0)
    if db.get(PositionSnapshotRun,run).status!='success':raise ValueError('GUOJIN_MANUAL_PUBLICATION_FAILED')
    return dict(status='COMMITTED',run_id=run,replayed=False)


def _record_event(session,pid,account,request):
    from backend.services.portfolio_history.period_events import append_period_evidence
    event=request['event']; day=date.fromisoformat(request['business_date']); eid='manual-guojin:'+event['event_id']
    raw=dict(economic_id=eid,source_event_id=eid,kind=event['kind'],business_date=str(day),direction=event['direction'],currency='HKD' if event['kind']=='EXECUTION' else 'CNY')
    if event['kind']=='EXECUTION':raw.update(instrument_ref=_symbol(event['symbol']).replace('.HGT',''),quantity=event['quantity'],price=event['price_hkd'],native_amount=str(Decimal(event['quantity'])*Decimal(event['price_hkd'])*(-1 if event['direction']=='BUY' else 1)),commission=event.get('fee_hkd'),commission_currency='HKD')
    else:
        raw['native_amount']=str(Decimal(event['amount_cny'])*(1 if event['direction']=='IN' else -1))
        if event['kind']=='CASH_TRANSFER':raw.update(transfer_ref=eid,transfer_scope='UNKNOWN')
    document=_json(request).encode()
    with session.begin_nested():
        append_period_evidence(session,pid,'guojin',account,channel='user-confirmed',source_sha256=hashlib.sha256(document).hexdigest(),start=day,end=day+timedelta(days=1),events=[raw],source_document=document,commit=False)


def refresh():
    from app.database import get_session
    if not os.environ.get('GUOJIN_NATIVE_CONFIG'):return
    config=read_config(Path(os.environ['GUOJIN_NATIVE_CONFIG']));pid=config['portfolio_id'];account=config['account_id']
    with get_session() as db:
        db.info['portfolio_id']=pid
        if not active(db,pid,account):return
        holdings,cash,pclock,cclock=_inventory(db,pid,account)
        _publish(db,pid,account,dict(holdings=holdings,cash=cash,positions_as_of=pclock,cash_as_of=cclock,position_confirmed_at=_latest(db,pid,account).get('position_confirmed_at'),version=_version(db,pid,account)))
