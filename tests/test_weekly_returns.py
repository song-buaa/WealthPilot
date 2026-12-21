"""Isolated Sunday-week SOP, with synthetic evidence only."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N
from hashlib import sha256
import json
import pytest

from backend.services.portfolio_history import weekly_returns as wr, weekly_job as job, weekly_report as report
from backend.services.portfolio_history.period_estimates import Daily, Evidence, owner_digest
from backend.services.portfolio_history.estimate_archive import publish
from backend.services.portfolio_history.period_performance_contracts import Period, PeriodEvent
from backend.services.weekly_investment import performance_archive as archive

END = date(2027, 1, 3)
START = END - timedelta(days=7)
WEEK = Period(start=START, end=END)
E = "a"*64


def test_windows_use_last_included_day():
    assert [p.start for p in wr.periods(END)] == [
        START, date(2027, 1, 1), date(2026, 12, 4), date(2027, 1, 1), date(2026, 1, 3)]
    assert wr.periods(date(2026, 11, 1))[1].start == date(2026, 10, 1)
    with pytest.raises(ValueError):
        wr.periods(START + wr.DAY)


def test_gate_no_prior_week_backfill():
    gate = {"portfolio_id": 7, "enabled": True, "first_cutoff": END.isoformat()}
    assert not job.due(gate, 7, wr.boundary(START)+timedelta(hours=1))
    assert not job.due(gate, 7, wr.boundary(END)+timedelta(minutes=29))
    at = (wr.boundary(END)+timedelta(minutes=30)).astimezone(timezone.utc)
    assert job.due(gate, 7, at) == END
    assert job.due(gate, 7, at+wr.DAY) == END
    assert not job.due(gate, 8, at)
    assert not job.due(dict(gate, enabled=False), 7, at)
    assert not job.due(dict(gate, first_cutoff="2027-01-02"), 7, at)
    assert job.due(gate, 7, at+7*wr.DAY) == END+7*wr.DAY


def test_dynamic_dietz_and_signed_legs():
    a = wr.Row("A", D(100), D(121), [(START, D(10))], "")
    b = wr.Row("B", D(80), D(79), [(START, D(-10))], "")
    assert wr.returns([a], WEEK).modified_dietz.display == "10.00%"
    net = wr.returns([a, b], WEEK)
    assert net.net_investment_gain.value == 20 and net.net_external_flow.value == 0
    assert net.modified_dietz.display == "11.11%"
    assert net.net_investment_gain.status == "ESTIMATED"
    with pytest.raises(ValueError):
        wr.returns([a, a], WEEK)


def test_principal_no_double_count_across_archives():
    f = N(day=START, key="K", amount=D(70))
    book = N(reviewed=[N(flows=[f]), N(flows=[f])])
    daily = N(flows=[N(day=START, amount=D(10))])
    posted = N(kind="EXTERNAL_CASH", native_amount=10, cny_amount=D(70), business_date=START)
    rate = lambda d: (d, None, D(7))
    assert wr.principal(book, WEEK, daily, rate, [posted]) == ((START, D(70)),)
    for ev in ([posted, posted], [N(kind="CASH_TRANSFER", transfer_scope="UNKNOWN")], [N(kind="SECURITY_TRANSFER")]):
        with pytest.raises(ValueError):
            wr.principal(book, WEEK, daily, rate, ev)
    with pytest.raises(ValueError):
        wr.principal(book, WEEK, N(flows=[]), rate, [])


def test_bank_cash_notice_lines_and_reciprocal_match():
    bank = N(source="HSBC_ONE", accounts=[N(account_ref="bank")])
    tiger = N(source="TIGER", accounts=[N(account_ref="tiger")])
    incoming = PeriodEvent(event_ref="in", account_ref="bank", kind="CASH_TRANSFER",
                           transfer_scope="UNKNOWN", business_date=START, cny_amount=None,
                           quality="FACT", direction="IN", currency="HKD", native_amount="110.54")
    outgoing = incoming.model_copy(update={"event_ref": "out", "direction": "OUT", "native_amount": D("-110")})
    data = N(sources=[bank, tiger], events=[incoming, outgoing])
    lines = report.bank_transfers(data)
    assert sum("对侧逐笔券商流水待核" in line for line in lines) == 2
    assert any("0.54 HKD" in line for line in lines)
    incoming = incoming.model_copy(update={"transfer_scope": "INTERNAL", "transfer_ref": "a",
                                           "matched_transfer_leg_ref": "t"})
    other = incoming.model_copy(update={"event_ref": "t", "account_ref": "tiger", "direction": "OUT",
                                       "native_amount": D("-110.54"), "matched_transfer_leg_ref": "in"})
    data.events = [incoming, other, outgoing]
    lines = report.bank_transfers(data)
    assert sum("老虎证券 → 汇丰银行" in line for line in lines) == 1
    assert sum("对侧逐笔券商流水待核" in line for line in lines) == 1

    book = N(reviewed=[])
    window = N(flows=[N(day=START, amount=D(10))])
    rates = lambda d: (d, None, D(7))
    matched = incoming.model_copy(update={"counterparty_account_ref": "tiger", "cny_amount": D(70)})
    assert wr.principal(book, WEEK, window, rates, [matched]) == ((START, D(70)),)
    with pytest.raises(ValueError, match="TRANSFER_OR_UNMATCHED_PRINCIPAL"):
        wr.principal(book, WEEK, window, rates, [incoming])


def test_price_quantity_bridge_missing_and_sale():
    def lot(n, px, identity="K"):
        return {"K:US": wr.Lot(D(n), D(px), "EQUITY", identity)}
    def calculate(b, events=(), sales=()):
        return wr.contributions(lot(3, 10), b, events, sales, D(6), D(7))
    assert not calculate(lot(2, 12))
    assert not calculate(lot(3, 12, "K2"))
    assert not calculate({})
    event = PeriodEvent(event_ref="ev", account_ref="A", instrument_ref="K:US", kind="EXECUTION", direction="BUY",
                        quality="UNKNOWN", business_date=START, quantity="1", currency="USD",
                        native_amount="-11", cny_amount=None)
    line, = calculate(lot(4, 12), [event])
    assert line[4:6] == (49, 7)
    assert not calculate(lot(4, 12), [event.model_copy(update={"kind": "SECURITY_TRANSFER"})])
    credit = dict(symbol="K", event_ref="same", gross_usd=D(11))
    sale, = calculate(lot(2, 12), sales=[credit, credit])
    assert sale[4] == 35
    assert not calculate(lot(2, 12), [event], [credit])


def test_tiger_reference_shows_broker_dates_and_paired_exchange_once():
    base = dict(source_business_date="2026-12-29", currency="USD", amount="100", type="卖出贷记",
                symbol="TEST", kind="SALE_CREDIT")
    lines = report.tiger_reference([
        base,
        {**base, "kind": "FEE", "amount": "-1", "type": "佣金"},
        {**base, "kind": "FEE", "amount": "-2", "type": "平台费"},
        {**base, "kind": "FX_LEG", "amount": "-97", "fx_pair_ref": "pair", "legs": [
            {"currency": "USD", "amount": "-97"}, {"currency": "HKD", "amount": "754"},
        ]},
        {**base, "kind": "FX_LEG", "currency": "HKD", "amount": "754", "fx_pair_ref": "pair"},
        {**base, "kind": "CASH_TRANSFER", "currency": "HKD", "amount": "-754", "type": "出金"},
    ])
    text = "\n".join(lines)
    assert "纽约业务日期，DATE" in text
    assert "费用合计 -3.00 USD" in text
    assert text.count("账户内换汇") == 1
    assert "对手方及组合本金归属待证" in text


def test_sunday_render_and_archive_with_late_evidence(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from contextlib import closing
    from backend.services.weekly_investment.service import WeeklyInvestment
    folder = tmp_path.resolve()/"config"
    root = tmp_path.resolve()/"weekly"
    folder.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    config = folder/"weekly-investment.json"
    config.write_text(json.dumps(dict(root=str(root), portfolio_id=7, enable_writes=False)))
    config.chmod(0o600)
    aliases = {("TIGER", "owner"): {"test"}}
    for mod in (report, wr):
        monkeypatch.setattr(mod, "_account_aliases", lambda *args: aliases)
    def raw(session, pid, a, b):
        return dict(schema_version="wealthpilot.period-inputs.v1", portfolio_id=pid, scope_revision="test",
                    read_at=datetime.now(timezone.utc), opening_boundary=None, closing_boundary=None,
                    sources=[dict(source=k, coverage="UNKNOWN", accounts=[
                        dict(account_ref="test", principal_coverage="UNKNOWN", attribution_coverage="UNKNOWN")
                    ] if k == "TIGER" else []) for k in wr.NAMES], events=[])
    monkeypatch.setattr(wr, "read_period_inputs", raw)
    monkeypatch.setattr(report, "fx", lambda s, pid, owners, d: (d, None, D(7)))
    def endpoint(*args):
        return {"TEST:US": wr.Lot(D(1), D(100 if args[-1] == START else 110), "EQUITY", "K")}, "Run fixture"
    monkeypatch.setattr(report, "endpoint", endpoint)
    monkeypatch.setattr("backend.services.portfolio_history.weekly_assets.endpoint", endpoint)
    def write(nav):
        days = [Daily(day=START+(i-1)*wr.DAY, nav=str(100 if i<7 else nav), flow="0", sha=E) for i in range(8)]
        publish(folder, Evidence(version=1, portfolio_id=7, source="TIGER", account_ref="test",
                                 owner_digest=owner_digest(7, "TIGER", "owner", "test"), daily=days))
    write(110)
    engine = create_engine("sqlite://")
    from app.models import WealthItem, WealthItemSnapshot
    WealthItem.__table__.create(engine)
    WealthItemSnapshot.__table__.create(engine)
    monkeypatch.setattr(archive, "_now", lambda: wr.boundary(END)+wr.DAY)
    with Session(engine) as s:
        plan = archive.read_plan(folder, 7, START)
        args = (s, 7, folder, END, plan)
        with pytest.raises(ValueError, match="READ_ONLY"):
            job.render(*args)
        s.connection().exec_driver_sql("PRAGMA query_only=ON")
        s.connection().exec_driver_sql("BEGIN")
        # Control generation clock for a future year boundary.
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return wr.boundary(END)+timedelta(hours=1)
        monkeypatch.setattr(job, "datetime", Clock)
        monkeypatch.setattr(wr, "read_period_inputs", lambda *a: dict(raw(*a), read_at=wr.boundary(END)))
        with monkeypatch.context() as flat:
            write(100)
            flat.setattr(report, "endpoint", lambda *a: endpoint(START))
            text, _ = job.render(*args)
            assert "| TEST:US | 0.00 |" in text and "0.00 元（0.00%）" in text
            flat.setattr(report, "endpoint", lambda *a: ({}, "Run empty"))
            with pytest.raises(ValueError, match="WEEKLY_INSUFFICIENT_EVIDENCE"):
                job.render(*args)
            write(110)

        def generate():
            markdown, meta = job.render(*args)
            assert markdown.count("## 第") == 7 and "TEST:US" in markdown
            assert "| 本周 | 2026-12-27 至 2027-01-02 | — | — | — | 六户" in markdown
            assert "| 本周诊断 | 2026-12-27 至 2027-01-02 |" in markdown
            assert "期初美元等值汇率影响" not in markdown
            assert all(markdown.count(f"| {name} |") == 3 for name in wr.NAMES.values())
            return archive.publish_report(folder, 7, START, markdown, meta)
        assert generate()["version"] == 1
        assert generate()["status"] == "ALREADY_ARCHIVED"
        write(111)
        assert generate()["version"] == 2
        assert s.connection().connection.driver_connection.total_changes == 0
        aliases.clear()
        with pytest.raises(ValueError, match="NO_COMPARABLE"):
            job.render(*args)
    with closing(archive.open_configured_archive(folder, 7)) as repo:
        service = WeeklyInvestment(repo)
        row = service.get(view="period", year=2026, week=53)["performance"]
        assert row["metadata"]["version"] == 2 and "77.00" in row["markdown"]
        recent = service.get(view="recent_reviews", year=2027, week=1)
        assert [r["status"] for r in recent["performances"][:3]] == ["MISSING"]*3
        for first in (row, recent["performances"][-1]):
            page, body = first, first["markdown"]
            while page["continuation"]:
                page = service.get(**page["continuation"])
                body += page["markdown"]
            assert sha256(body.encode()).hexdigest() == first["metadata"]["sha256"]
        assert recent["performances"][-1]["metadata"]["sha256"] == row["metadata"]["sha256"]


def test_gross_class_requires_historical_consistency():
    for old,new,expected in [('UNKNOWN','EQUITY','UNCLASSIFIED'),('EQUITY','FIXED_INCOME','UNCLASSIFIED'),('EQUITY',None,'UNCLASSIFIED'),('EQUITY','EQUITY','EQUITY')]:
        a = {'ABC:US': wr.Lot(D(2),D(10),old,'security')}
        b = {'ABC:US': wr.Lot(D(2),D(11),new,'security')}
        row, = wr.contributions(a,b,[],[],D(1),D(1))
        assert row[1] == expected and row[4] == D(2)


def test_spot_deposit_and_base_fee_quantity_bridge():
    opening = {"BTC:CRYPTO": (D(".01"), D(100)), "USDT:CRYPTO": (D(5), D(1))}
    closing = {"BTC:CRYPTO": (D(".01999"), D(110)), "USDT:CRYPTO": (D(14), D(1))}
    funding = {"facts": [{"source_event_id": "deposit:1", "native_amount": "10",
                          "business_date": START.isoformat()}]}
    event = PeriodEvent(event_ref="trade", source_event_id="trade:1", account_ref="spot",
                        kind="EXECUTION", business_date=START, cny_amount=None, quality="FACT",
                        instrument_ref="BTC:CRYPTO", quantity=D(".01"), direction="BUY",
                        native_amount=D(-1), currency="USDT", commission=D(".00001"),
                        commission_currency="BTC")
    rates = lambda day: (day, None, D(7))
    assert wr._spot_funding_bridge(opening, closing, funding, [event], rates) == ((START, D(70)),)
    duplicate = event.model_copy(update={"event_ref": "trade"})
    with pytest.raises(ValueError):
        wr._spot_funding_bridge(opening, closing, funding, [event, duplicate], rates)
    with pytest.raises(ValueError):
        wr._spot_funding_bridge(opening, closing, funding, [], rates)

    receipt = PeriodEvent(event_ref="deposit", source_event_id=wr._opaque("BINANCE_SPOT", "spot", "deposit:1"),
                          account_ref="spot", kind="CASH_TRANSFER", business_date=START,
                          cny_amount=None, quality="FACT", currency="USDT", native_amount=D(10),
                          direction="IN")
    assert wr._spot_funding_bridge(opening, closing, funding, [event, receipt], rates) == ((START, D(70)),)
    with pytest.raises(ValueError):
        wr._spot_funding_bridge(opening, closing, funding, [event, receipt.model_copy(update={"native_amount": D(11)})], rates)
    with pytest.raises(ValueError):
        wr._spot_funding_bridge(opening, closing, funding, [event, receipt, receipt.model_copy(update={"event_ref": "other"})], rates)
