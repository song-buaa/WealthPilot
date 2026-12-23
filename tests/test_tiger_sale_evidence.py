"""Broker cash credits are observations, not execution records or realized PnL."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from backend.services.portfolio_history import estimate_archive as archive, period_inputs
from tests.test_period_estimates import book, tiger

END = date(2026, 12, 11)
ALIASES = {("TIGER", "test"): {"b"}}


def page():
    return [dict(id=str(i), business_date=END.isoformat(), updated_at=1797000000,
                 contract_name="Example", desc="卖出-XYZ", currency="USD", amount=amount,
                 type=kind, seg_type="SEC", page=1, page_count=1, item_count=5)
            for i, (kind, amount) in enumerate(zip(
                ("交易", "佣金", "平台费", "结算费", "证监会费"), (100, -1, -0.25, 0, 0)))]


def store(folder, rows, day=END):
    client = Mock()
    client.get_fund_details.return_value = pd.DataFrame(rows)
    archive._archive_tiger_ledger(folder, book("TIGER", "b"), "test", client, day)
    return client


def read(folder, aliases=ALIASES, pid=1, ref="b", end=END + timedelta(days=1)):
    return archive.read_tiger_sales(folder, pid, ref, aliases, END - timedelta(days=6), end)


def test_credit_overlap_identity_and_tamper(tmp_path):
    client = store(tmp_path, page())
    assert client.get_fund_details.call_args.kwargs == dict(
        account="test", seg_types=["SEC"], start=0, limit=100, start_date="2026-11-28", end_date="2026-12-11")
    assert not store(tmp_path, page()).get_fund_details.called
    path, = tmp_path.iterdir()
    assert path.stat().st_mode & 0o077 == 0
    sale, = read(tmp_path)
    assert sale["gross_usd"] == 100 and sale["fee_usd"] == Decimal("1.25")
    assert sale["symbol"] == "XYZ" and sale["business_date"] == END.isoformat()
    assert len(sale["event_ref"]) == len(sale["source_sha256"]) == 64
    assert not read(tmp_path, end=END) and not read(tmp_path, pid=2) and not read(tmp_path, ref="a")
    assert not read(tmp_path, {}) and not read(tmp_path, {("TIGER", "other"): {"b"}})
    assert not read(tmp_path, {**ALIASES, ("TIGER", "other"): {"b"}})
    store(tmp_path, page(), END + timedelta(days=1))
    assert read(tmp_path) == (sale,)
    rows = page()
    rows[0]["amount"] += 1
    store(tmp_path, rows, END + timedelta(days=2))
    assert not read(tmp_path)
    for p in tmp_path.iterdir():
        p.write_text(p.read_text().replace("XYZ", "ABC"))
    assert not read(tmp_path)


@pytest.mark.parametrize("bad", [dict(page_count=2), dict(item_count=8), dict(id="1"),
                                 dict(account="other"), dict(seg_type="FUT"), dict(business_date="2026-10-01")])
def test_failed_page_preserves_last_good(tmp_path, bad):
    store(tmp_path, page())
    original = read(tmp_path)
    rows = page()
    rows[0].update(bad)
    with pytest.raises(ValueError):
        store(tmp_path, rows, END + timedelta(days=1))
    assert read(tmp_path) == original and len(list(tmp_path.iterdir())) == 1


def test_no_inferred_fee_or_sale(tmp_path):
    rows = page()
    rows[1]["updated_at"] += 1
    rows.append(dict(rows[0], id="x", desc="买入-XYZ"))
    for row in rows:
        row["item_count"] = len(rows)
    store(tmp_path, rows)
    sale, = read(tmp_path)
    assert sale["fee_usd"] is None


def test_late_analytics_and_ledger_independence(tmp_path, monkeypatch):
    db = tmp_path / "data" / "test.db"
    folder = tmp_path / "config"
    folder.mkdir()
    monkeypatch.setenv("WEALTHPILOT_DB_PATH", str(db))
    session = SimpleNamespace(info={"portfolio_id": 1}, get_bind=lambda: SimpleNamespace(
        url=SimpleNamespace(database=str(db))))
    monkeypatch.setattr(period_inputs, "_account_aliases", lambda *args: ALIASES)
    clock = Mock()
    clock.now.side_effect = lambda tz: datetime(2026, 12, 12, 9, tzinfo=tz)
    monkeypatch.setattr(archive, "datetime", clock)
    b = book("TIGER", "b")
    archive.publish(folder, b)
    client = Mock()
    client.get_fund_details.side_effect = lambda **kw: pd.DataFrame([dict(r,business_date=kw["end_date"]) for r in page()])
    archive.refresh(session, "TIGER", "wrong", client)
    assert not client.mock_calls
    client.get_analytics_asset.return_value = tiger(date(2026, 11, 30), 11)
    archive.refresh(session, "TIGER", "test", client)
    assert archive.load(folder, "TIGER") == b and len(read(folder)) == 1
    client.get_analytics_asset.return_value = tiger(date(2026, 11, 30), 12)
    archive.refresh(session, "TIGER", "test", client)
    assert archive.load(folder, "TIGER").daily[-1].day == END
    assert client.get_fund_details.call_count == 2


def test_committed_flex_only_and_keep_last_good(tmp_path, monkeypatch):
    db = tmp_path / "data" / "test.db"
    folder = tmp_path / "config"
    folder.mkdir()
    monkeypatch.setenv("WEALTHPILOT_DB_PATH", str(db))
    session = SimpleNamespace(info={"portfolio_id": 1}, get_bind=lambda: SimpleNamespace(
        url=SimpleNamespace(database=str(db))))
    monkeypatch.setattr(period_inputs, "_account_aliases", lambda *args: {("IBKR", "test"): {"a"}})
    b = book()
    archive.publish(folder, b)
    body = b"""<FlexQueryResponse><FlexStatements><FlexStatement accountId="test" toDate="20261211">
    <ChangeInNAV currency="USD" toDate="20261211" fromDate="20261211" endingValue="125"
    depositsWithdrawals="25"/></FlexStatement></FlexStatements></FlexQueryResponse>"""
    flex = SimpleNamespace(receipt={"committed": False}, report=SimpleNamespace(body=body))
    archive.refresh(session, "IBKR", "test", flex)
    assert archive.load(folder, "IBKR") == b
    flex.receipt["committed"] = True
    archive.refresh(session, "IBKR", "test", flex)
    previous = archive.load(folder, "IBKR")
    assert previous.daily[-1].day == END
    for data in (body, body.replace(b"test", b"other"), body.replace(b"125", b"130")):
        flex.report.body = data
        archive.refresh(session, "IBKR", "test", flex)
        assert archive.load(folder, "IBKR") == previous
    assert len(list(folder.iterdir())) == 1


def test_weekly_attribution_requires_one_spanning_page(tmp_path):
    saturday = END + timedelta(days=1)

    def weekly():
        return archive.read_tiger_sales(tmp_path, 1, "b", ALIASES, saturday - timedelta(days=6),
                                        saturday + timedelta(days=1), require_full_page=True)

    store(tmp_path, page())
    assert len(read(tmp_path)) == 1 and not weekly()
    additional = [dict(r, id="extra"+r["id"], business_date=saturday.isoformat()) for r in page()]
    additional[0]["amount"] = 400
    store(tmp_path, additional, saturday)
    assert not weekly()
    all_rows = [dict(r, item_count=10) for r in page()+additional]
    store(tmp_path, all_rows, saturday + timedelta(days=1))
    assert sum(s["gross_usd"] for s in weekly()) == 500
    store(tmp_path, page(), saturday + timedelta(days=2))
    assert not weekly()
    all_rows[0]["amount"] = 101
    store(tmp_path, all_rows, saturday + timedelta(days=3))
    assert not weekly()


def test_current_booking_page_and_funding_are_independent_of_previous_day(tmp_path):
    day = END + timedelta(days=1)
    client = Mock()
    rows = [dict(page()[0], business_date=day.isoformat(), type='出金', amount=-100,
                 currency='HKD', item_count=1)]
    client.get_fund_details.return_value = pd.DataFrame(rows)
    client.get_funding_history.return_value = pd.DataFrame([dict(id='fund', amount=-100)])
    b = book('TIGER', 'b')
    archive._archive_tiger_current_observation(tmp_path, b, 'test', client, day)
    assert client.get_fund_details.call_args.kwargs['start_date'] == day.isoformat()
    assert client.get_fund_details.call_args.kwargs['end_date'] == day.isoformat()
    assert client.get_funding_history.call_count == 1
    archive._archive_tiger_current_observation(tmp_path, b, 'test', client, day)
    assert client.get_fund_details.call_count == client.get_funding_history.call_count == 1
    assert len(list(tmp_path.iterdir())) == 2


def test_failed_gateway_can_refresh_private_flex_reference_without_event_commit(tmp_path, monkeypatch):
    db = tmp_path / 'data' / 'test.db'; folder = tmp_path / 'config'; folder.mkdir()
    monkeypatch.setenv('WEALTHPILOT_DB_PATH', str(db))
    session = SimpleNamespace(info={'portfolio_id': 1}, get_bind=lambda: SimpleNamespace(
        url=SimpleNamespace(database=str(db))), rollback=Mock())
    monkeypatch.setattr(period_inputs, '_account_aliases', lambda *a: {('IBKR','test'):{'a'}})
    b=book(); archive.publish(folder,b)
    body=b'<FlexQueryResponse><FlexStatements><FlexStatement accountId="test" toDate="20261211"><ChangeInNAV currency="USD" toDate="20261211" fromDate="20261211" endingValue="125" depositsWithdrawals="25"/></FlexStatement></FlexStatements></FlexQueryResponse>'
    from services.broker_sync.snowball import performance_history
    provider=SimpleNamespace(receipt={'status':'archived','committed':False},report=SimpleNamespace(body=body),fetch=Mock())
    ctor=Mock(return_value=provider)
    monkeypatch.setattr(performance_history,'PerformanceHistory',ctor)
    archive.refresh(session,'IBKR','wrong',None,archived_reference_only=True)
    assert not ctor.called
    archive.refresh(session,'IBKR','test',None,archived_reference_only=True)
    provider.fetch.assert_called_once()
    session.rollback.assert_called_once()
    assert archive.load(folder,'IBKR').daily[-1].day==END
    assert provider.receipt['committed'] is False
