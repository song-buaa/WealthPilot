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


def test_cross_session_deposit_reference_requires_distinct_boundary_and_complete_daily_bridge(monkeypatch):
    first, last = obs(19, 1, 2), obs(25, 1, 5)
    first.net_value_certified = first.near_boundary = False
    first.observed_at = "2026-12-19T14:00:25"
    first.mark.fx_rates = {"USD": D(6)}
    last.mark.evidence_refs = ("latest",)
    last.mark.amount = D(760)
    for endpoint in (first, last):
        endpoint.mark.instruments["ABC:US"].quantity = D(1)
    span = Period(start=date(2026, 12, 20), end=DAY+bridge.DAY)
    book = N(**vars(OWNER[1]), reviewed=[])
    book.daily = []
    statements = {}
    for day in (18, 21, 22, 23, 24):
        raw = f"202612{day}"
        doc = fromstring(activity_xml(raw)).find("FlexStatements/FlexStatement")
        flow = 3 if day == 21 else 0
        prior = 100 if day <= 21 else 120
        nav = 100 if day == 18 else 120
        book.daily.append(N(day=date(2026,12,day), sha=f"{day:064x}", flow=D(flow), nav=D(nav)))
        statements[day] = doc
        doc.append(fromstring(f'<ChangeInNAV currency="USD" fromDate="{raw}" toDate="{raw}" '
                              f'startingValue="{prior}" endingValue="{nav}" depositsWithdrawals="{flow}"/>'))
        doc.append(fromstring(f'<OpenPositions><OpenPosition conid="11" position="1" multiplier="1" '
                              f'assetCategory="STK" currency="USD" reportDate="{raw}" levelOfDetail="SUMMARY"/></OpenPositions>'))
        for currency in doc.find("CashReport"):
            currency.attrib.update(deposits=str(flow), startingCash="2" if day <= 21 else "5",
                                   endingCash="2" if day == 18 else "5", fromDate=raw, toDate=raw)
    statements[21].find("StmtFunds").append(fromstring(
        '<StatementOfFundsLine activityCode="DEP" levelOfDetail="BaseCurrency" currency="USD" amount="3"/>'))
    statements[21].find("CashTransactions").append(fromstring(
        '<CashTransaction amount="3" transactionID="x" dateTime="20261220;20:30:00" reportDate="20261221" '
        'currency="USD" type="Deposits/Withdrawals" levelOfDetail="DETAIL"/>'))
    event = N(source_type="IBKR", quality="FACT", account_ref="acct", kind="EXTERNAL_CASH", direction="IN",
              event_ref="leg", source_event_id=bridge._opaque("IBKR","acct","x"), currency="USD",
              event_at=datetime(2026,12,21,1,30,tzinfo=timezone.utc), business_date=date(2026,12,21),
              native_amount=D(3), cny_amount=D(18), included_in_event_ref=None)
    proxy = N(amount=D(600), complete=True, evidence_refs=(book.daily[0].sha,))
    monkeypatch.setattr(bridge, "_statement", lambda _, owner, row, **kw: statements[row.day.day])
    monkeypatch.setattr(bridge, "fx", lambda *_: (None, None, D(6)))
    def row(events=(event,), opening=proxy):
        return bridge.ibkr_activity_row(None,1,None,("native",book),span,first,last,events,opening_proxy=opening)
    result = row()
    assert result and result.opening == 600 and result.closing == 760
    assert result.flows == ((event.business_date,D(18)),)
    assert "NY_OPEN_NAV_PROXY_BJT_NEAR_CLOSE" in result.assumptions and not result.principal_reconciled
    assert not row([]) and not row([event,event]) and not row(opening=None)
    proxy.amount += 1
    assert not row()
    proxy.amount -= 1
    proxy.evidence_refs = ("unrelated",)
    assert not row()
    proxy.evidence_refs = (book.daily[0].sha,)
    event.source_event_id = "different"
    assert not row()
    event.source_event_id = bridge._opaque("IBKR","acct","x")
    last.cash["USD"] += D("0.01")
    assert not row()
    last.cash["USD"] -= D("0.01")
    first.mark.instruments["ABC:US"].identity = "99"
    assert not row()
    first.mark.instruments["ABC:US"].identity = "11"
    last.observed_at = "2026-12-25T15:55:00"
    assert not row()
    last.observed_at = "2026-12-25T16:00:02"
    removed = book.daily.pop(2)
    assert not row()
    book.daily.insert(2,removed)
    assert row()
    monkeypatch.setattr(bridge, "_previous_close", lambda *_: None)
    assert not row()


def _holiday_anchor(day, amount=2):
    raw = day.strftime("%Y%m%d")
    statement = fromstring(activity_xml(raw)).find("FlexStatements/FlexStatement")
    statement.append(fromstring(f'<ChangeInNAV currency="USD" fromDate="{raw}" toDate="{raw}" '
                               'startingValue="100" endingValue="100" depositsWithdrawals="0"/>'))
    statement.append(fromstring('<OpenPositions><OpenPosition conid="11" position="1" multiplier="1" '
                               f'assetCategory="STK" currency="USD" reportDate="{raw}" levelOfDetail="SUMMARY"/></OpenPositions>'))
    for cash in statement.find("CashReport"):
        cash.attrib.update(endingCash=str(amount), startingCash=str(amount), fromDate=raw, toDate=raw)
    return statement


def test_consecutive_closures_bind_cash_and_inventory_but_use_two_independent_observations(monkeypatch):
    first, last = obs(26, 1, 2), obs(27, 1, 2)
    first.mark.instruments["ABC:US"].quantity = last.mark.instruments["ABC:US"].quantity = D(1)
    last.mark.amount = D(103)
    period = Period(start=DAY+2*bridge.DAY, end=DAY+3*bridge.DAY)
    entry = N(day=DAY, nav=D(100), sha="d"*64, flow=D(0))
    book = N(**{**vars(OWNER[1]), "daily": [entry]})
    docs = {DAY: _holiday_anchor(DAY)}
    monkeypatch.setattr(bridge, "_statement", lambda _, owner, x: docs[x.day])

    def estimate(events=()):
        return bridge.ibkr_activity_row(None, 1, None, ("native", book), period, first, last, events)
    row = estimate()
    assert row and row.opening == 100 and row.closing == 103 and not row.flows
    assert not row.principal_reconciled and entry.sha in row.evidence_refs
    assert "PRIOR_FLEX_INVENTORY_AND_CASH_ANCHOR" in row.assumptions
    assert not estimate([N(kind="EXTERNAL_CASH")])
    docs[DAY].find("OpenPositions")[0].set("position", "2")
    assert not estimate()
    docs[DAY] = _holiday_anchor(DAY, 3)
    assert not estimate()
    docs[DAY] = _holiday_anchor(DAY)
    last.cash["USD"] += D(".0001")
    assert not estimate()
    last.cash = dict(first.cash)
    first.observed_at = "2026-12-26T16:07:00"
    assert not estimate()
    first.observed_at = "2026-12-26T16:00:01"
    first.near_boundary = False
    assert not estimate()
    first.near_boundary = True
    entry.day = DAY-bridge.DAY
    docs[entry.day] = _holiday_anchor(entry.day)
    assert estimate()  # no statement printed on the holiday
    entry.day -= bridge.DAY  # active Thursday is missing
    docs[entry.day] = _holiday_anchor(entry.day)
    assert not estimate()
    entry.day = DAY
    book.daily.append(entry)
    assert not estimate()
    book.daily.clear()
    assert not estimate()


def test_reopening_uses_late_bound_statement_and_refuses_uncovered_listing(monkeypatch):
    first, last = obs(27, 1, 2), obs(28, 1, 2)
    first.mark.instruments["ABC:US"].quantity = last.mark.instruments["ABC:US"].quantity = D(1)
    period = Period(start=DAY+3*bridge.DAY, end=DAY+4*bridge.DAY)
    prior = N(day=DAY, nav=D(100), sha="c"*64, flow=D(0))
    book = N(**{**vars(OWNER[1]), "daily": [prior]})
    docs = {DAY: _holiday_anchor(DAY)}
    monkeypatch.setattr(bridge, "_statement", lambda _, owner, x: docs[x.day])
    def estimate():
        return bridge.ibkr_activity_row(None, 1, None, ("native", book), period, first, last, [])
    assert not estimate()  # London closed, US open
    nxt = N(day=period.start, nav=D(100), sha="e"*64, flow=D(0))
    book.daily.append(nxt)
    docs[nxt.day] = _holiday_anchor(nxt.day)
    result = estimate()
    assert result and not result.principal_reconciled and nxt.sha in result.evidence_refs
    # Ordinary fills on the reopening day require both the actual late
    # statement and the same event leg, down to native proceeds and fee.
    docs[nxt.day].find("Trades").append(fromstring(
        '<Trade ibExecID="x" dateTime="20261228;10:30:00" reportDate="20261228" conid="11" buySell="BUY" '
        'levelOfDetail="EXECUTION" assetCategory="STK" transactionType="ExchTrade" multiplier="1" currency="USD" '
        'ibCommissionCurrency="USD" quantity="1" proceeds="-8" tradePrice="8" ibCommission="-1" taxes="0" netCash="-9"/>'))
    last.mark.instruments["ABC:US"].quantity = last.positions["ABC:US"] = D(2)
    last.cash["USD"] = D(-7)
    event = N(source_type="IBKR", quality="FACT", account_ref="acct", kind="EXECUTION", direction="BUY",
              event_ref="leg", source_event_id=bridge._opaque("IBKR","acct","x"), currency="USD",
              event_at=datetime(2026,12,28,15,30,tzinfo=timezone.utc), business_date=period.start,
              quantity=D(1), native_amount=D(8), instrument_ref="ABC:US", included_in_event_ref=None,
              commission_currency="USD", commission=D(1), taxes=D(0))
    def traded():
        return bridge.ibkr_activity_row(None, 1, None, ("native", book), period, first, last, [event])
    assert not estimate() and traded()
    last.cash["USD"] += D(1)
    assert not traded()
    last.cash["USD"] -= D(1)
    first.mark.instruments["ABC:US"].identity = "1"
    assert not traded()
    first.mark.instruments["ABC:US"].identity = "11"
    monkeypatch.setattr(bridge, "_previous_close", lambda *_: None)
    assert not traded()


def test_anchor_only_accommodates_native_statement_subcent_precision(monkeypatch):
    first = obs(26, 1, 2)
    first.mark.instruments["ABC:US"].quantity = D(1)
    book = N(**{**vars(OWNER[1]), "daily": [N(day=DAY, nav=D(100), sha="b"*64, flow=D(0))]})
    report = _holiday_anchor(DAY)
    monkeypatch.setattr(bridge, "_statement", lambda *_: report)
    def bound():
        return bridge._last_statement_before_gap(None, ("native", book), first, DAY+bridge.DAY, DAY+2*bridge.DAY, {})
    usd = report.find("CashReport")[0]
    usd.set("endingCash", "1.998476333")
    assert bound()
    first.cash["USD"] = D("2.0001")
    assert not bound()
    first.cash["USD"] = D(2)
    usd.set("endingCash", "2.005")
    assert not bound()
    usd.set("endingCash", "2")
    hkd = fromstring(activity_xml("20261225")).find(".//CashReportCurrency")
    hkd.attrib.update(currency="HKD", endingCash="7.00001289", fromDate="20261225", toDate="20261225")
    report.find("CashReport").append(hkd)
    first.cash["HKD"] = D(7)
    assert bound()
    first.cash["CNH"] = first.cash.pop("HKD")
    hkd.set("currency", "CNH")
    assert not bound()
    hkd.set("endingCash", "7")
    assert bound()
    first.mark.instruments["DEF:LSE"] = first.mark.instruments.pop("ABC:US")
    first.positions["DEF:LSE"] = first.positions.pop("ABC:US")
    seen = set()
    def calendar(kind, _):
        seen.add(kind)
        return (DAY-bridge.DAY, None) if kind == "XLON" else None
    monkeypatch.setattr(bridge, "_previous_close", calendar)
    assert not bound() and seen == {"XLON", "XSWX"}
