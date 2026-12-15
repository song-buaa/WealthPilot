"""Bounded use of 4.1 AV bars and Round 3.1 weekly risk conventions."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from itertools import combinations
from math import isfinite, sqrt
from statistics import correlation, stdev
from time import monotonic

from backend.services.market_data.evidence import stamp

# Representative equity, growth, momentum, sovereign carry and gold vehicle.
# Preserve existing request priority, then add the remaining eligible policy quotes.
REFERENCE = ('QQQ:US','VOO:US','SPMO:US','SPY:US','AAPL:US','GLDM:US','IB01:LSE','CBU3:LSE')


def capture(at, assets):
    from backend.services.market_data.public_kline import av_rows, observed_bars

    quotes = dict.fromkeys(a['quote_symbol'] for a in assets if a.get('quote_symbol'))
    first = (*REFERENCE, 'NVDA:US')
    ordered = [q for q in first if q in quotes] + [q for q in quotes if q not in first]
    deadline = monotonic()+20
    def one(symbol):
        market = symbol.rsplit(':',1)[1]
        if market != 'US' and symbol not in ('IB01:LSE', 'CBU3:LSE'):
            reason = 'HKD_HISTORY_FX_NOT_BOUND' if market=='HK' else 'NO_QUALIFIED_DAILY_HISTORY_ROUTE'
            return symbol,dict(status='NOT_ATTEMPTED',attempted=False,reason=reason)
        if monotonic() >= deadline:
            return symbol,dict(status='NOT_ATTEMPTED',attempted=False,reason='HISTORY_BATCH_DEADLINE')
        adjusted = market=='US'
        try:
            data = av_rows(symbol,'1d',adjusted=adjusted,full=True,deadline=deadline)
            fetched = stamp(data.diagnostics['fetched_at'])
            if not fetched:
                raise ValueError('HISTORY_OWNER_FETCH_CLOCK_INVALID')
            oldest = at.date()-timedelta(days=5*366)
            # Bound large full responses before converting calendar sessions.
            labels = data.bars['date'].astype(str).str[:10]
            data = replace(data,bars=data.bars[(labels>=oldest.isoformat())])
            rows,zone,calendar = observed_bars(data,market,at=fetched)
            values = [[r['trading_date'],r['end_at'],r['adjusted_close' if adjusted else 'close']]
                      for r in rows if r['complete']]
            return symbol,dict(attempted=True,status='AVAILABLE' if values else 'UNAVAILABLE',source=data.source,
                fetched_at=fetched.isoformat(),calendar=calendar,zone=zone,currency='USD',
                price_basis='VENDOR_ADJUSTED_CLOSE' if adjusted else 'RAW_ACCUMULATING_NAV_MARKET_PROXY',
                observations=values)
        except (ValueError,KeyError,TypeError,OSError,AttributeError,OverflowError) as exc:
            reason = str(exc) if str(exc) in {
                'AV_PACING_QUEUE_BUDGET_EXHAUSTED','AV_BUDGET_EXHAUSTED','AV_RATE_LIMITED',
                'AV_BAR_IDENTITY_OR_TIMEZONE_MISMATCH','AV_NETWORK_TIMEOUT','AV_NOT_CONFIGURED',
                'AV_RAW_DAILY_BASIS_UNVERIFIED','HISTORY_OWNER_FETCH_CLOCK_INVALID'
            } else 'AV_HISTORY_OWNER_UNAVAILABLE_OR_UNQUALIFIED'
            return symbol,dict(attempted=True,status='UNAVAILABLE',reason=reason)
    with ThreadPoolExecutor(max_workers=4) as executor:
        return dict(executor.map(one,ordered))


def points(receipt, cutoff):
    fetched = stamp(receipt.get('fetched_at'))
    if (receipt.get('status')!='AVAILABLE' or not fetched or not cutoff-timedelta(days=7)<=fetched<=cutoff
            or receipt.get('currency')!='USD'):
        return {}
    values = {}
    for day, observed, value in receipt['observations']:
        session = date.fromisoformat(day)
        clock = stamp(observed)
        if (clock and clock <= fetched and session.weekday() < 5 and type(value) in (int, float)
                and isfinite(value) and value > 0):
            if session in values:
                return {}
            values[session] = value
    return values


def align(series, start, stop):
    weekly = {}
    for day in sorted(set.intersection(*(set(item) for item in series))):
        if start<=day<=stop:
            weekly[day+timedelta(days=4-day.weekday())] = day
    ordered = sorted(weekly.items())
    observations = [(d,*(item[d] for item in series)) for _,d in ordered]
    changes = [(b[0],*(v/u-1 for u,v in zip(a[1:],b[1:])))
        for ((w1,_),a),((w2,_),b) in zip(zip(ordered,observations),zip(ordered[1:],observations[1:]))
        if (w2-w1).days==7]
    return observations,changes


def historical_risk(receipts, cutoff):
    all_series = {s:points(row,cutoff) for s,row in sorted(receipts.items())}
    series = {s:values for s,values in all_series.items() if values}
    summaries,paired = {},{}
    for years in (3,5):
        end = cutoff.date()
        start = end-timedelta(days=365*years)
        individual = {}
        for symbol,value in series.items():
            observations,changes = align([value],start,end)
            if len(changes)<10:
                continue
            peak = observations[0][1]
            drawdown = 0
            for _,price in observations:
                peak=max(peak,price)
                drawdown=min(drawdown,price/peak-1)
            row=receipts[symbol]
            individual[symbol] = dict(first=observations[0][0].isoformat(),last=observations[-1][0].isoformat(),
                n=len(changes), vol=stdev(r[1] for r in changes)*sqrt(52),drawdown=drawdown,
                cumulative=observations[-1][1]/observations[0][1]-1,price_basis=row['price_basis'],
                currency=row['currency'],source=row['source'],fetched_at=row['fetched_at'],frequency='WEEKLY',
                coverage='PARTIAL' if (observations[0][0]-start).days>14 or (end-observations[-1][0]).days>10
                    else 'OBSERVED_CONSECUTIVE_WEEK_PAIRS')
        pairs = []
        if years==3:
            for left,right in combinations(series,2):
                ps,chg = align([series[left],series[right]],start,end)
                a,b = ([r[i] for r in chg] for i in (1,2))
                if len(chg)<10 or len(set(a))<2 or len(set(b))<2:
                    continue
                pairs.append(dict(left=left,right=right,n=len(chg),correlation=correlation(a,b),
                    first=ps[0][0].isoformat(),last=ps[-1][0].isoformat(),
                    same_price_basis=receipts[left]['price_basis']==receipts[right]['price_basis'],
                    scope='USD_HISTORICAL_WEEKLY_DESCRIPTIVE_NO_FORWARD_FILL'))
        summaries[f'{years}Y']=individual
        paired[f'{years}Y']=pairs
    return dict(summaries=summaries,pairs=paired, source_issues={
        s:row.get('reason','INSUFFICIENT_QUALIFIED_WEEKS') for s,row in receipts.items()
        if s not in summaries['3Y']})


def coverage(receipt, windows):
    if not receipt['attempted']:
        return dict(attempted=False,status='NOT_ATTEMPTED',reason=receipt['reason'])
    if not windows:
        return dict(attempted=True,status='UNAVAILABLE',reason=receipt.get('reason') or
                    ('INSUFFICIENT_QUALIFIED_WEEKS' if receipt.get('observations') else 'NO_COMPLETED_BARS'))
    short = [key for key in ('3Y','5Y') if windows.get(key,{}).get('coverage') != 'OBSERVED_CONSECUTIVE_WEEK_PAIRS']
    return dict(attempted=True,status='PARTIAL' if short else 'QUALIFIED',
                reason='LIMITED_WINDOW_'+ '_'.join(short) if short else None)
