"""Synthetic, offline receipts only. No venue connection or wallet mutation."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

import pytest

from backend.services.action import m6_capital as m6

START = 1000
CUT = START + m6.MAX_CHUNK_MS
OUT = 'MAIN_UMFUTURE'


def deposit(i, when):
    return dict(id=str(i), coin='USDT', walletType=0, transferType=0, amount='2',
                status=1, insertTime=when, completeTime=when+1)


class Offline:
    def __init__(self):
        self.calls = []
        self.lock = Lock()

    def get(self, path, params):
        if path == '/api/v3/account':
            return dict(uid=7, accountType='SPOT')
        start = params['startTime']
        key = params.get("type") or ('deposit' if path.endswith('/hisrec') else 'withdraw')
        with self.lock:
            self.calls.append((key, start, params['endTime'], params.get('current', params.get('offset'))))
        if 'type' in params:
            return dict(total=0)
        if key == 'withdraw':
            return []
        return [deposit(1, CUT-2)] if start == START else [deposit(1, CUT-2), deposit(2, CUT), deposit(3, CUT)]


@pytest.mark.parametrize("width", [1, m6.MAX_CHUNK_MS, m6.MAX_CHUNK_MS+1, 30*86400000, 2*m6.MAX_CHUNK_MS+8])
def test_exact_half_open_coverage_and_replay(width):
    stop = START+width
    src = Offline()
    with ThreadPoolExecutor(max_workers=6) as pool:
        pages, segments = m6.collect_history(src, START, stop, executor=pool)
    windows = [(lo, min(stop, lo+m6.MAX_CHUNK_MS)) for lo in range(START, stop, m6.MAX_CHUNK_MS)]
    assert len(pages) == 12
    assert Counter(src.calls) == Counter((label, lo, hi-1, int(transfer))
        for lo, hi in windows for label, _, transfer in m6._routes())
    assert m6.verify_history(START, stop, pages, segments)
    if len(windows) == 1:
        assert segments is None
        assert pages == m6.collect_interval(Offline(), START, stop)
    else:
        assert [(part['start'],part['end']) for part in segments] == windows
        assert all(part['sha256'] == m6.fingerprint([part['start'],part['end'],part['pages']]) for part in segments)
        assert [r['id'] for r in m6._rows(pages['deposit'], False)] == ['1','2','3']
        assert pages['deposit'][0][0] is not segments[0]['pages']['deposit'][0][0]


@pytest.mark.parametrize("fault", ["missing","digest","conflict","terminal","clock","route","fold","order","hole","truncated"])
def test_replay_requires_every_original_and_unambiguous_union(fault):
    end = CUT+12
    pages, parts = m6.collect_history(Offline(), START, end)
    last = parts[-1]
    if fault == 'missing':
        parts = None
    elif fault == 'digest':
        last['sha256'] = 'f'*64
    elif fault == 'fold':
        pages['deposit'][0].pop()
    elif fault == 'order':
        parts.reverse()
    elif fault == 'truncated':
        parts.pop()
    else:
        if fault == 'conflict':
            last['pages']['deposit'][0][0]['amount'] = '3'
        elif fault == 'clock':
            last['pages']['deposit'][0][-1]['insertTime'] = end
        elif fault == 'terminal':
            last['pages'][OUT] = [dict(total=1, rows=[])]
        elif fault == 'route':
            del last['pages']['withdraw']
        elif fault == 'hole':
            last['start'] += 1
        last['sha256'] = m6.fingerprint([last['start'], last['end'],last['pages']])
    with pytest.raises(ValueError):
        m6.verify_history(START, end, pages, parts)


def test_native_pages_restarted_and_repacked_across_windows():
    class Multi(Offline):
        def get(self, path, params):
            default = super().get(path, params)
            index = int(params['startTime']==CUT)
            if params.get('type') == OUT:
                rows = [dict(tranId=1+index*51+i, type=OUT, timestamp=params['startTime']) for i in range(51)]
                return dict(total=len(rows),rows=rows)
            if path.endswith('/hisrec'):
                return [deposit(1+index*500+i, params['startTime']) for i in range(500)]
            return default
    pages, parts = m6.collect_history(Multi(), START, CUT+100)
    assert [len(x['rows']) for x in pages[OUT]] == [100,2]
    assert all(x['total']==102 for x in pages[OUT])
    assert list(map(len,pages['deposit'])) == [1000,0]
    assert m6.verify_history(START, CUT+100, pages, parts)


def test_settled_prefix_same_evidence_and_no_duplicate_or_lost_withdrawal():
    events, digest = m6.settled_deposits(Offline(), '7', START, CUT+100)
    pages, parts = m6.collect_history(Offline(), START, CUT+100)
    assert len(events)==3 and digest == m6.fingerprint([r['sha256'] for r in parts])
    short, old = m6.settled_deposits(Offline(), '7', START, CUT)
    assert len(short)==1 and old == m6.fingerprint([m6.fingerprint([START,CUT,parts[0]['pages']])])

    class Debit(Offline):
        def get(self, path, params):
            if path.endswith('/withdraw/history') and params['startTime']==START:
                return [dict(id="opaque")]
            return super().get(path, params)

    with pytest.raises(ValueError, match='UNCLASSIFIED'):
        m6.settled_deposits(Debit(), '7', START, CUT+100)



def test_legacy_empty_pages_and_original_transfer_leg_survive_replay():
    class Transfer(Offline):
        def get(self, path, params):
            if params.get("type") == "MAIN_FUNDING" and params["startTime"] == START:
                return dict(total=1, rows=[dict(type="MAIN_FUNDING", tranId=123, timestamp=START)])
            if params.get("type"):
                return dict(total=0, rows=[])
            return []
    src = Transfer()
    pages, parts = m6.collect_history(src, START, CUT+1)
    assert pages == parts[0]["pages"]
    assert m6.verify_history(START, CUT+1, pages, parts)
    parts[1]["pages"][OUT] = [dict(total=1, rows=[dict(type=OUT, tranId=123, timestamp=CUT)])]
    parts[1]["sha256"] = m6.fingerprint([CUT, CUT+1, parts[1]["pages"]])
    with pytest.raises(ValueError, match="ROUTE_CONFLICT"):
        m6.verify_history(START, CUT+1, pages, parts)


def test_second_window_error_never_returns_a_prefix():
    class Interrupted(Offline):
        def get(self, path, params):
            if params['startTime'] == CUT:
                raise ValueError('RATE_LIMITED')
            return super().get(path, params)
    with pytest.raises(ValueError, match='RATE_LIMITED'):
        m6.collect_history(Interrupted(), START, CUT+1)
