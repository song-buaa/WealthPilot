"""Offline opt-in account estimates, independent of official accounting."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.services.portfolio_history.broker_reference import NEW_YORK
from backend.services.portfolio_history.estimate_archive import (
    flex_days, merge_days, owner_digest, publish, refresh, tiger_days,
)
from backend.services.portfolio_history.period_estimates import (
    Daily, Evidence, FOUR, Window, daily_window, load, location, supplement,
)
from backend.services.portfolio_history.period_performance_contracts import (
    PerformanceRequest, PerformanceResult, Period,
)
from tests.test_period_performance import DEFAULT, END, START, cash, result


def book(source="IBKR", ref="a", **extra):
    window = dict(period=dict(start=START, end=END), opening_date=START,
                  closing_date=END - timedelta(days=1), opening="100", closing="135",
                  flows=[dict(key="a"*64, day=START, amount="25")], comparable_group="same",
                  assumptions=["DOCUMENTED_CASH_ONLY"], evidence=["f"*64])
    return Evidence(version=1, portfolio_id=1, source=source, account_ref=ref,
                    owner_digest=owner_digest(1, source, "test", ref), reviewed=[window], **extra)


def formal():
    rows = {a: [cash(100)] for a in "abcd"}
    return result(rows, rows, unknown=FOUR)


def read(folder, *, pid=1, **args):
    request = PerformanceRequest.model_validate({**DEFAULT, "include_broker_reference": True, **args})
    return supplement(folder / "existing.json", pid, request, formal(), (),
                      aliases={(src, "test"): {key} for src, key in zip(FOUR, "abcd")})


def test_separation_aggregate_and_cursor(tmp_path):
    for src, key in zip(FOUR, "abcd"):
        publish(tmp_path, book(src, key))
    base = formal()
    assert read(tmp_path, include_broker_reference=False) == base
    new = read(tmp_path)
    raw = new.model_dump(mode="json")
    assert PerformanceResult.model_validate(raw) == new
    assert len(raw.pop("conditional_estimates")) == 5 and raw == base.model_dump(mode="json")
    total = new.conditional_estimates[-1]
    assert total.performance.net_investment_gain.display == "40.00"
    assert total.performance.modified_dietz.display == "8.00%"
    assert total.performance.net_investment_gain.status == "ESTIMATED"
    assert total.scope == "FOUR_ACCOUNT_SUBTOTAL"
    assert base.portfolio.net_investment_gain.value is None
    assert len(read(tmp_path, account_ref="a").conditional_estimates) == 1
    assert not read(tmp_path, dimension="instrument").conditional_estimates
    assert not read(tmp_path, pid=2).conditional_estimates
    location(tmp_path, "IBKR").write_text("{}")
    assert len(read(tmp_path).conditional_estimates) == 3
    publish(tmp_path, book("IBKR", "c"))
    assert len(read(tmp_path).conditional_estimates) == 3
    different = book()
    publish(tmp_path, different.model_copy(update={"reviewed": (
        different.reviewed[0].model_copy(update={"comparable_group": "other"}),)}))
    assert len(read(tmp_path).conditional_estimates) == 4


def test_flow_controls():
    data = book().reviewed[0].model_dump()
    for flows in ([], data["flows"] * 2, [{**data["flows"][0], "day": END}]):
        with pytest.raises(ValidationError):
            Window.model_validate({**data, "flows": flows})


def tiger(start, count):
    return {"history": [{"date": int(datetime.combine(start+timedelta(days=i), datetime.min.time(),
                                                       NEW_YORK).timestamp()*1000),
                         "asset": 100+i, "deposit": 2 if i==2 else 0, "withdrawal": -1 if i==3 else 0}
                        for i in range(count)],
            "summary": {"pnl": 8, "pnl_percentage": 7.5, "annualized_return": 9}}


def test_dynamic_daily_and_missing_opening_boundary(tmp_path):
    first = START - timedelta(days=1)
    data = tiger(first, 11)
    b = tiger_days(book("TIGER", "b").model_copy(update={"reviewed": ()}), data, first, first+timedelta(days=10))
    assert tiger_days(b, data, first, first+timedelta(days=10)) == b
    publish(tmp_path, b)
    out = read(tmp_path)
    row, = out.conditional_estimates
    assert row.currency == "USD" and row.performance.net_investment_gain.display == "9.00"
    assert row.performance.net_external_flow.value == 1
    assert out.broker_reference[0].pnl == 8
    old = b.native[0].model_copy(update={"end_date_inclusive": START, "source_sha256": ("a"*64, "b"*64)})
    request = PerformanceRequest.model_validate({**DEFAULT, "include_broker_reference": True})
    for refs, expected in [({"b"}, (b.native[0], old)), ({"other"}, (old,)), (set(), (old,))]:
        output = supplement(tmp_path/"old.json", 1, request, formal(), (old,),
                            aliases={("TIGER", "test"): refs})
        assert output.broker_reference == expected
        assert bool(output.conditional_estimates) == (refs == {"b"})
    assert row.period == out.effective_period
    assert not read(tmp_path, account_ref="a").broker_reference
    data["history"][2]["asset"] = 0
    with pytest.raises(ValueError, match="CONFLICT"):
        tiger_days(b, data, first, first+timedelta(days=10))
    incomplete = b.model_copy(update={"daily": b.daily[:3] + b.daily[4:], "native": ()})
    publish(tmp_path, incomplete)
    short, = read(tmp_path).conditional_estimates
    assert short.period.end == START + timedelta(days=2)
    assert "PARTIAL_PERIOD_SEE_ACTUAL_END" in short.assumptions
    assert not daily_window(b.model_copy(update={"daily": b.daily[1:]}), row.period)


def test_flex_overlap_and_transfer():
    data = b"""<FlexQueryResponse><FlexStatements><FlexStatement accountId="test" toDate="20261202">
    <ChangeInNAV currency="USD" toDate="20261202" fromDate="20261202" endingValue="125" depositsWithdrawals="25" />
    <Transfers/></FlexStatement></FlexStatements></FlexQueryResponse>"""
    b = flex_days(book(), data, "test")
    assert flex_days(b, data, "test") == b and len(b.daily) == 1
    for bad in (data.replace(b"test", b"other"), data.replace(b"<Transfers/>", b"<Transfers><Transfer/></Transfers>")):
        with pytest.raises(ValueError):
            flex_days(b, bad, "test")


def test_enrolled_refresh_and_errors(tmp_path, monkeypatch):
    db = tmp_path / "data" / "test.db"
    folder = tmp_path / "config"
    folder.mkdir()
    monkeypatch.setenv("WEALTHPILOT_DB_PATH", str(db))
    session = SimpleNamespace(info={"portfolio_id": 1}, get_bind=lambda: SimpleNamespace(
        url=SimpleNamespace(database=str(db))))
    requests = []
    def fetch(**kw):
        requests.append(kw)
        start, end = (date.fromisoformat(kw[k]) for k in ("start_date", "end_date"))
        return tiger(start, (end-start).days+1)
    client = SimpleNamespace(get_analytics_asset=fetch)
    refresh(session, "TIGER", "test", client)
    publish(folder, book("TIGER", "b"))
    aliases = {}
    monkeypatch.setattr("backend.services.portfolio_history.period_inputs._account_aliases",
                        lambda *args: aliases)
    refresh(session, "TIGER", "test", client)
    aliases[("TIGER", "test")] = {"other"}
    refresh(session, "TIGER", "test", client)
    aliases[("TIGER", "test")] = {"b"}
    refresh(session, "TIGER", "another", client)
    assert not requests
    refresh(session, "TIGER", "test", client)
    previous = load(folder, "TIGER")
    assert len(requests) == 1 and previous.daily
    refresh(session, "TIGER", "test", None)
    assert load(folder, "TIGER") == previous
