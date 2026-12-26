"""Private activity/observation qualification, no credentials or network."""
from datetime import date, datetime, timezone
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace as N
from xml.etree.ElementTree import fromstring

import pytest
from backend.services.portfolio_history import decision_snapshot as ds, ibkr_activity_bridge as bridge
from backend.services.portfolio_history.period_performance_contracts import Period
from backend.services.portfolio_history.period_estimates import owner_digest

DAY = date(2026, 12, 25)
OWNER = ("native", N(source="IBKR", account_ref="acct", portfolio_id=1,
                    owner_digest=owner_digest(1, "IBKR", "native", "acct")))


def test_separate_observation_refuses_ambiguous_or_unbound_runs(monkeypatch):
    run = N(id=12, finished_at=datetime(2026, 12, 24, 16, 0, 4), context_json="{}")
    runs = [run]
    class Query:
        def filter_by(self, **keys):
            assert keys == dict(portfolio_id=1, broker="snowball", account_id="native",
                                status="success", sync_source="api", triggered_by="ibkr_midnight")
            return self
        def filter(self, *args):
            return self
        def limit(self, size):
            assert size == 2
            return self
        def all(self):
            return runs
    session = N(query=lambda *_: Query())
    observation = N(near_boundary=True, net_value_certified=True)
    monkeypatch.setattr(ds, "_observe", lambda *args, **kwargs: observation)
    lookup = lambda: ds.ibkr_boundary_observation(session, 1, OWNER, DAY, asof=bridge.boundary(DAY)+bridge.DAY)
    assert lookup() is observation
    assert ds.ibkr_boundary_observation(session, 1, ("other", OWNER[1]), DAY) is None
    assert ds.ibkr_boundary_observation(session, 1, OWNER, DAY, asof=bridge.boundary(DAY)-bridge.DAY) is None
    runs.append(run)
    assert lookup() is None
    runs.pop()
    observation.near_boundary = False
    assert lookup() is None


def activity_xml(day):
    row = '<CashReportCurrency currency="{}" deposits="0" withdrawals="0" accountTransfers="0" internalTransfers="0" paxosTransfers="0"/>'
    return (f'<FlexQueryResponse type="AF"><FlexStatements><FlexStatement accountId="native" fromDate="{day}" toDate="{day}">'
            '<Transfers/><TradeTransfers/><UnsettledTransfers/><CorporateActions/>'
            f'<CashReport>{row.format("USD")}{row.format("BASE_SUMMARY")}</CashReport>'
            '<StmtFunds/><Trades/><CashTransactions/></FlexStatement></FlexStatements></FlexQueryResponse>').encode()


def test_zero_net_principal_cannot_hide_offsetting_transfers_or_hash_failure(monkeypatch):
    from pathlib import Path
    body = activity_xml("20261224")
    entry = N(flow=0, day=DAY-bridge.DAY, sha=sha256(body).hexdigest())
    monkeypatch.setattr(bridge, "_read", lambda path: body)
    assert bridge._statement(Path("folder"), OWNER, entry).get("toDate") == "20261224"
    for body in (body.replace(b'deposits="0" withdrawals="0"', b'deposits="5" withdrawals="-5"'),
                 body.replace(b'accountId="native"', b'accountId="other"'),
                 body.replace(b'<TradeTransfers/>', b'<TradeTransfers><Item/></TradeTransfers>')):
        entry.sha = sha256(body).hexdigest()
        with pytest.raises(ValueError):
            bridge._statement(Path("folder"), OWNER, entry)
    entry.sha = "0"*64
    with pytest.raises(ValueError, match="STATEMENT_MISMATCH"):
        bridge._statement(Path("folder"), OWNER, entry)


def obs(day, quantity, balance):
    instrument = N(identity="11", currency="USD")
    return N(mark=N(amount=D(100), evidence_refs=("run",), instruments={"ABC:US": instrument}),
             run_id=day, cash={"USD": D(balance)}, positions={"ABC:US": D(quantity)},
             net_value_certified=True, near_boundary=True,
             observed_at=f"2026-12-{day}T16:00:02")


def test_bjt_bridge_exact_execution_tax_and_dividend_no_principal_or_double_count(monkeypatch):
    statements = [fromstring(activity_xml(day)).find('FlexStatements/FlexStatement')
                  for day in ('20261223','20261224')]
    statements[0].find('CashTransactions').append(fromstring(
        '<CashTransaction amount="2" transactionID="1" dateTime="20261223;21:00:00" reportDate="20261223" currency="USD" type="Dividends" levelOfDetail="DETAIL"/>'))
    statements[1].find('Trades').append(fromstring(
        '<Trade ibExecID="abc" dateTime="20261224;09:30:00" reportDate="20261224" conid="11" buySell="SELL" '
        'levelOfDetail="EXECUTION" assetCategory="STK" transactionType="ExchTrade" multiplier="1" currency="USD" '
        'ibCommissionCurrency="USD" quantity="-1" proceeds="10" tradePrice="10" ibCommission="-1" taxes="0" netCash="9"/>'))
    first,last = obs(23,2,4),obs(24,1,15)
    period = Period(start=DAY-bridge.DAY,end=DAY)
    event = N(source_type="IBKR", account_ref="acct", kind="EXECUTION", quality="FACT",
              event_ref="fact", source_event_id=bridge._opaque("IBKR","acct","abc"),
              direction="SELL",currency="USD",commission_currency="USD",commission=D(1),taxes=D(0),
              quantity=D(1), native_amount=D(10), instrument_ref="ABC:US", included_in_event_ref=None,
              event_at=datetime(2026,12,24,14,30,tzinfo=timezone.utc), business_date=period.start)
    book=OWNER[1]
    book.daily=[N(day=period.start-bridge.DAY,sha="a"*64), N(day=period.start,sha="b"*64)]
    monkeypatch.setattr(bridge,"_statement",lambda folder, owner, entry: statements[0 if entry.day < period.start else 1])
    def row(events,activity=None):
        return bridge.ibkr_activity_row(None,1,None,OWNER,period,first,last,events,activity=activity)
    facts={}
    result=row([event],facts)
    assert result and result.flows==() and result.principal_reconciled
    assert [e["kind"] for e in facts["entries"]]==["DIVIDEND","SALE_CREDIT","FEE"]
    assert sum(D(e["amount"]) for e in facts["entries"])==11
    assert all(e["business_date"]==period.start.isoformat() for e in facts["entries"])
    assert row([]) is None and row([event,event]) is None
    event.commission=D('0.5')
    assert row([event]) is None
    event.commission=D(1)
    last.cash["USD"]+=D("0.02")
    assert row([event]) is None
    last.cash["USD"]-=D("0.02")
    last.positions["ABC:US"]=D(2)
    assert row([event]) is None
    last.positions["ABC:US"]=D(1)
    event.kind="EXTERNAL_CASH"
    assert row([event]) is None


def test_non_session_tail_never_certifies_principal_or_missing_ordinary_day(monkeypatch):
    first,last=obs(24,1,2),obs(25,1,2)
    book=N(**vars(OWNER[1]))
    book.daily=[N(day=DAY-bridge.DAY,sha="a"*64)]
    period=Period(start=DAY,end=DAY+bridge.DAY)
    statement=fromstring(activity_xml("20261224")).find('FlexStatements/FlexStatement')
    monkeypatch.setattr(bridge,"_statement",lambda *_:statement)
    def row():
        return bridge.ibkr_activity_row(None,1,None,("native", book),period,first,last,[])
    result=row()
    assert result and not result.principal_reconciled and "HOLIDAY_TAIL_PRINCIPAL_UNVERIFIED" in result.assumptions
    last.cash["USD"]+=D('0.001')
    assert row() is None
    last.cash["USD"]-=D('0.001')
    monkeypatch.setattr(bridge,"_previous_close",lambda *_:None)
    assert row() is None
