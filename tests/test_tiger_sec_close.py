"""Clock and binding tests, synthetic SEC data and fake client only."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace as N
from unittest.mock import Mock

import pandas as pd
import pytest

from backend.services.portfolio_history import tiger_sec_close as close
from backend.services.portfolio_history.estimate_archive import _replace
from backend.services.portfolio_history.period_estimates import owner_digest
from backend.services.portfolio_history.sources import dumps
from backend.services.portfolio_history.tiger_cash_bridge import read_tiger_cash_bridge

DAY = date(2025, 7, 10)
PREV = DAY - close.DAY
LAST = DAY + close.DAY
BOOK = N(owner_digest=owner_digest(2, 'TIGER', 'test', 'bound'), portfolio_id=2, account_ref='bound')
OPEN = datetime(2025, 7, 9, 14, tzinfo=timezone.utc)
CLOSE = datetime(2025, 7, 10, 14, 33, 0, tzinfo=timezone.utc)
AFTER = datetime(2025, 7, 10, 16, 13, 0, tzinfo=timezone.utc)


def line(ref, stamp, *, day=DAY):
    return dict(id=ref, business_date=day.isoformat(), updated_at=int(stamp.timestamp()*1000),
                seg_type='SEC', type="分红", amount="2", currency='USD', desc="XYZ-DIVIDEND",
                page=1, page_count=1, item_count=1)


def store(folder, day, stamp, rows):
    raw = dumps(dict(owner=BOOK.owner_digest, start=day.isoformat(), end=day.isoformat(),
                     fetched_at=stamp.isoformat(), rows=rows))
    path = folder/f"tiger-sec-window-{BOOK.owner_digest}-{day}-{day}.json"
    _replace(path, dumps(dict(payload=raw,sha256=sha256(raw.encode()).hexdigest())))
    return path


def pending(tmp_path, *, fetched=CLOSE-timedelta(minutes=30)):
    anchor = line("earlier", OPEN-timedelta(hours=1), day=PREV)
    store(tmp_path, PREV, OPEN+timedelta(hours=16), [anchor])
    stale = line("intraday", OPEN+timedelta(hours=23))
    path = store(tmp_path, DAY, fetched, [stale])
    return path, anchor, stale


def collect(folder, rows, *, owner=BOOK, clock=lambda: AFTER):
    api = Mock()
    api.get_fund_details.return_value = pd.DataFrame(rows)
    return api, lambda: close._supplement(folder, "test", owner, OPEN, CLOSE, LAST, lambda: api, clock=clock)


def read(folder):
    return read_tiger_cash_bridge(folder, 2, "bound", {("TIGER", "test"): {"bound"}}, OPEN, CLOSE)


def test_one_late_page_only_when_ledger_does_not_cover_the_actual_close(tmp_path):
    path, first, before = pending(tmp_path)
    original = path.read_bytes()
    assert not read(tmp_path)
    rows = [first, before, line("late", CLOSE-timedelta(minutes=23)), line("after", CLOSE+timedelta(minutes=5))]
    api, run = collect(tmp_path, [dict(item,item_count=len(rows)) for item in rows])
    assert run() == "CLOSED" and read(tmp_path)["cash_changes"] == {"USD": D("4")}
    assert run() == "ALREADY_COVERED"
    api.get_fund_details.assert_called_once_with(account="test", seg_types=["SEC"], start=0, limit=100,
                                                  start_date=str(PREV), end_date=str(DAY))
    assert len(api.method_calls)==1 and path.read_bytes() == original
    late, = tmp_path.glob("tiger-sec-close-*.json")
    assert (late.stat().st_mode & 0o077)==0 and late.stat().st_nlink==1
    assert str(LAST) in late.name
    assert not read_tiger_cash_bridge(tmp_path, 2, "bound", {("TIGER", "other"): {"bound"}}, OPEN, CLOSE)
    with pytest.raises(FileExistsError):
        close._publish(late,{})
    assert read(tmp_path)["cash_changes"]=={"USD":D("4")}


def test_already_covered_must_not_request_anything_and_quiet_needs_a_terminal_page(tmp_path):
    _, old, _ = pending(tmp_path, fetched=CLOSE+timedelta(seconds=1))
    api, run = collect(tmp_path, [])
    assert read(tmp_path) and run()=="ALREADY_COVERED" and not api.method_calls
    _, old, _ = pending(tmp_path)
    # Full prior booking plus terminal evidence can attest an inactive tail.
    api, run = collect(tmp_path,[old])
    assert run()=="CLOSED" and read(tmp_path)["cash_changes"] == {}
    assert run()=="ALREADY_COVERED" and api.get_fund_details.call_count==1


def test_reject_unbound_nonterminal_or_conflicting_and_never_touch_original(tmp_path):
    path, anchor, before = pending(tmp_path)
    proof = path.read_bytes()
    for rows in ([], [dict(anchor,page_count=2)], [dict(anchor,account="other")],
                 [dict(anchor,amount="3")], [dict(before)], [dict(anchor, business_date=str(LAST))]):
        api, run=collect(tmp_path, rows)
        with pytest.raises(ValueError):
            run()
        assert path.read_bytes()==proof and not list(tmp_path.glob("tiger-sec-close-*.json"))
        assert len(api.method_calls)==1 and not read(tmp_path)
    api, run = collect(tmp_path,[anchor],clock=lambda: CLOSE)
    assert run()=="OUTSIDE_ACTIVE_SCOPE" and not api.method_calls
    api, run = collect(tmp_path,[anchor],clock=lambda: AFTER+timedelta(hours=6))
    assert run()=="OUTSIDE_ACTIVE_SCOPE" and not api.method_calls
    api, run = collect(tmp_path,[dict(anchor,updated_at=int((AFTER+timedelta(days=1)).timestamp()*1000))])
    assert run()=="INVALID_SOURCE_CLOCK" and not read(tmp_path)
    api, run = collect(tmp_path,[],owner=N(owner_digest="other"))
    assert run()=="NO_BOUND_PRIOR_ACTIVITY" and not api.method_calls


def test_bound_scope_closed_before_request_and_account_conflict_never_downloads(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import backend.services.action.ownership as ownership
    import pocs.poc02_wealth_mcp.reader as reader
    import services.broker_sync.tiger.sync_service as sync
    from sqlalchemy.orm import Session
    today = datetime.now(close.BJT).date()
    monkeypatch.setattr(close,'enabled',lambda *_:True)
    monkeypatch.setattr(reader,"readonly_snapshot",lambda *_:nullcontext(None))
    monkeypatch.setattr(ownership,"portfolio_scope",lambda *_:2)
    api=Mock()
    monkeypatch.setattr(sync,"TigerSyncService",lambda:N(account_id="other",_ensure_trade_client=api))
    monkeypatch.setattr(close,"_scope",lambda *_:("test",BOOK,OPEN,CLOSE))
    assert close.close_tiger(None,tmp_path/"contract",tmp_path,2,today-close.DAY)=="OUTSIDE_ACTIVE_SCOPE"
    assert close.close_tiger(None,tmp_path/"contract",tmp_path,1,today)=="OWNER_CONFLICT"
    assert close.close_tiger(None,tmp_path/"contract",tmp_path,2,today)=="OWNER_CONFLICT"
    monkeypatch.setattr(close,"_scope",lambda *_:None)
    assert close.close_tiger(None,tmp_path/"contract",tmp_path,2,today)=="UNBOUND"
    assert not api.called


def test_bound_two_marks_unique_owner_window_and_late_coverage(tmp_path, monkeypatch):
    from backend.services.portfolio_history import period_inputs as pi, weekly_returns as wr
    from backend.services.portfolio_history import boundary_selection as selection, decision_snapshot as snap
    old = {'stale':True}
    latest = {'proof':True}
    monkeypatch.setattr(pi,'_boundary_rows',lambda *_:(old,old))
    monkeypatch.setattr(selection,'select',lambda *_:({"TIGER":latest},{}))
    monkeypatch.setattr(wr,'bound_books',lambda *_:{"TIGER":("test",BOOK)})
    observations = {DAY: OPEN, LAST: CLOSE}
    monkeypatch.setattr(snap,'broker_observation',lambda a,pid,code,pair,record,day:
                        N(observed_at=observations[day].replace(tzinfo=None).isoformat()) if record is latest else None)
    owners={("TIGER","test"):{"bound"}}
    monkeypatch.setattr(pi,'_account_aliases',lambda *_:owners)
    read=lambda:close._scope(None,None,tmp_path,2,LAST)
    assert read()==("test",BOOK,OPEN,CLOSE)
    owners[("TIGER","wrong")]={"bound","multiple"}
    assert not read()
    owners.pop(("TIGER","wrong"))
    observations[LAST]=AFTER
    assert not read()
    observations[LAST]=OPEN
    assert not read()


def test_quiet_opening_day_reuses_the_nearest_verified_row_without_counting_it(tmp_path):
    day = DAY - 3 * close.DAY
    prior = line("ref", OPEN - 2 * close.DAY, day=day)
    store(tmp_path, day, OPEN, [prior])
    store(tmp_path, day + close.DAY, OPEN, [line("other", OPEN - close.DAY, day=day + close.DAY)])
    # A complete window over a quiet day still has an earlier transaction.
    other = line("other", OPEN - close.DAY, day=day + close.DAY)
    page = dict(owner=BOOK.owner_digest, start=str(day + close.DAY), end=str(PREV),
                fetched_at=CLOSE.isoformat(), rows=[other])
    raw = dumps(page)
    _replace(tmp_path / f"tiger-sec-window-{BOOK.owner_digest}-{day + close.DAY}-{PREV}.json",
             dumps(dict(payload=raw, sha256=sha256(raw.encode()).hexdigest())))
    api, run = collect(tmp_path, [other])
    assert run() == "CLOSED"
    assert api.get_fund_details.call_args.kwargs["start_date"] == str(day + close.DAY)
    assert read(tmp_path)["cash_changes"] == {}
    assert run() == "ALREADY_COVERED" and api.get_fund_details.call_count == 1


def test_quiet_opening_day_rejects_replaced_anchor_and_missing_intermediate_day(tmp_path):
    day = DAY - 2 * close.DAY
    prior = line("ref", OPEN-close.DAY, day=day)
    store(tmp_path, day, OPEN, [prior])
    api, run = collect(tmp_path, [prior])
    assert run() == "NO_BOUND_PRIOR_ACTIVITY" and not api.method_calls
    raw = dumps(dict(owner=BOOK.owner_digest, start=str(day), end=str(PREV),
                     fetched_at=CLOSE.isoformat(), rows=[prior]))
    _replace(tmp_path / f"tiger-sec-window-{BOOK.owner_digest}-{day}-{PREV}.json",
             dumps(dict(payload=raw, sha256=sha256(raw.encode()).hexdigest())))
    api, run = collect(tmp_path, [dict(prior, id="other")])
    with pytest.raises(ValueError, match="TIGER_CASH_PAGE_CONFLICT"):
        run()
    assert not read(tmp_path) and not list(tmp_path.glob("tiger-sec-close-*.json"))
