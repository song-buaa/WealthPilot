from datetime import date, datetime
from decimal import Decimal as D
import json
from types import SimpleNamespace as N

from backend.services.portfolio_history import decision_snapshot as ds
from backend.services.portfolio_history import decision_reference as ref
from backend.services.portfolio_history.period_performance_contracts import Period
from backend.services.portfolio_history.weekly_returns import Row


def test_pinned_snapshot_preserves_signed_cash_and_native_net_liquidation(monkeypatch):
    day = date(2026, 12, 22)
    run = N(id=5, broker="tiger", finished_at=datetime(2026, 12, 21, 14),
            position_count=2)
    data = {"complete": True, "source": "tiger_api", "fx": {
        "USD": {"rate": "7", "rate_date": "2026-12-21",
                "fetched_at": "2026-12-21T13:00:00+00:00", "quality": "current"}}}
    run.context_json = json.dumps(data)
    session = N(query=lambda *_: N(filter_by=lambda **_: N(one_or_none=lambda: run)))
    holdings = [
        N(currency="USD", quantity=D(-10), market_value=D(-10), broker_security_type="CASH"),
        N(currency="USD", quantity=D(2), market_value=D(120), current_price=D(60),
          broker_security_type="STK", symbol="ABC:US", vehicle_type="COMMON_STOCK",
          economic_asset_class="EQUITY"),
    ]
    monkeypatch.setattr(ds, "inventory", lambda *_: holdings)
    record = {"evidence_sha256": "a"*64, "payload": {"sources": [
        {"source": "TIGER", "accounts": [{"account_ref": "a", "source_coverage": "COMPLETE",
                                         "source_ref": "position-sync-run:5"}]}]}}
    owner = ("native", N(account_ref="a"))
    view = ds.broker_observation(session, 1, "TIGER", owner, record, day)
    assert view.mark.amount == 770 and not view.mark.complete
    holdings[1].vehicle_type = "ADR"
    assert ds.broker_observation(session, 1, "TIGER", owner, record, day).mark.amount == 770
    holdings[1].broker_security_type = "OPT"
    assert ds.broker_observation(session, 1, "TIGER", owner, record, day) is None
    holdings[1].broker_security_type = "STK"
    data["native_net_liquidation"] = {"amount": "109", "currency": "USD",
        "observed_at": "2026-12-21T13:59:00+00:00", "effective_at": None,
        "account_bound": True, "scope": "SEC_FUND", "source": "TIGER_PRIME_SEGMENT_NET_LIQUIDATION"}
    run.context_json = json.dumps(data)
    view = ds.broker_observation(session, 1, "TIGER", owner, record, day)
    assert view.mark.amount == 763 and view.net_value_certified
    assert view.mark.categories["CASH"] == -70
    # Native NAV in a currency not present in holdings must still pass the same FX gate.
    data["native_net_liquidation"]["currency"] = "HKD"
    data["fx"]["HKD"] = {"rate": "0.85", "rate_date": "2026-12-22",
                         "fetched_at": "2026-12-22T00:00:00+00:00", "quality": "current"}
    run.context_json = json.dumps(data)
    assert ds.broker_observation(session, 1, "TIGER", owner, record, day) is None
    data["native_net_liquidation"]["currency"] = "USD"
    data["native_net_liquidation"]["observed_at"] = "2026-12-22T00:00:00+00:00"
    run.context_json = json.dumps(data)
    assert ds.broker_observation(session, 1, "TIGER", owner, record, day) is None


def test_six_conditional_bridges_require_same_registered_scope_and_real_principal():
    period = Period(start=date(2026, 12, 21), end=date(2026, 12, 22))
    accounts = [N(source=s,identity_coverage="PARTIAL",
                  accounts=[N(account_ref=str(i), principal_coverage="PARTIAL")])
                for i,s in enumerate(ref.SOURCES)]
    state = N(payload=N(sources=accounts))
    raw = N(sources=accounts, events=[], opening_boundary=state, closing_boundary=state)
    rows = [Row(s,D(100),D(101),(),"cash bridge",principal_reconciled=True) for s in ref.SOURCES]
    full = ref._full_portfolio(period, rows, raw)
    assert full.net_investment_gain.value == 6
    assert full.modified_dietz.value == D(".01")
    rows[0] = Row(ref.SOURCES[0],D(100),D(101),(),"unverified")
    assert ref._full_portfolio(period, rows, raw) is None


def test_ibkr_requires_no_reported_flow_on_all_overlapping_dates():
    from backend.services.portfolio_history.weekly_assets import AssetMark
    period = Period(start=date(2026, 12, 21), end=date(2026, 12, 22))
    def obs(run, stamp, amount, cash=D(20)):
        return ds.BrokerObservation(AssetMark(D(amount),"native",{},True,("ref",)),run,
                                    {"USD":cash},{"ABC:US":D(1)},stamp,True)
    first = obs(1,"2026-12-20T14:00:00",100)
    last = obs(2,"2026-12-21T14:00:00",101)
    book=N(daily=[N(day=date(2026,12,20),flow=D(0),sha="a"),
                  N(day=date(2026,12,21),flow=D(0),sha="b")])
    assert ds.unchanged_ibkr_row(period,book,first,last,[]).principal_reconciled
    assert ds.unchanged_ibkr_row(period,book,first,obs(2,"2026-12-21T14:00:00",101,D(21)),[]) is None
    book.daily.pop()
    assert ds.unchanged_ibkr_row(period,book,first,last,[]) is None


def test_tiger_account_cash_bridge_uses_outflow_and_no_second_fx_deduction():
    from backend.services.portfolio_history.weekly_assets import AssetMark
    period=Period(start=date(2026,12,21),end=date(2026,12,22))
    first=ds.BrokerObservation(AssetMark(D(1000),"partial",{},False,("a",)),1,
                               {"HKD":D(100),"USD":D(0)},{"META:US":D(10)},"2026-12-20T14:00:00",False)
    last=ds.BrokerObservation(AssetMark(D(1020),"partial",{},False,("b",)),2,
                              {"HKD":D(120),"USD":D(0)},{"META:US":D(8)},"2026-12-21T14:00:00",False)
    ev={"cash_changes":{"HKD":D(20),"USD":D(0)}, "unresolved":[],
        "entries":[{"kind":"SALE_CREDIT","symbol":"META"}],
        "principal":[{"event_ref":"funding123","business_date":"2026-12-21","currency":"HKD","amount":"-100"}],
        "evidence_sha256":["c"]}
    rates=lambda day,currency:(day,None,D(".85"))
    row=ds.tiger_cash_row(period,first,last,ev,rates)
    assert row.flows==((period.start,D(-85)),)
    assert ref.returns([row],period).net_investment_gain.value==105
    assert not row.principal_reconciled
    from backend.services.portfolio_history.period_inputs import _opaque
    from backend.services.portfolio_history.period_performance_contracts import PeriodEvent
    verified = PeriodEvent(event_ref="e1",account_ref="a",kind="CASH_TRANSFER",
        source_event_id=_opaque("TIGER","a","funding123"), business_date=period.start,
        native_amount=D(-100),currency="HKD",cny_amount=None,quality="FACT")
    assert ds.tiger_cash_row(period,first,last,ev,rates,[verified])
    assert ds.tiger_cash_row(period,first,last,ev,rates,[verified,verified.model_copy(update={"event_ref":"e2"})]) is None
    assert ds.tiger_cash_row(period,first,last,ev,rates,[verified.model_copy(update={"source_event_id":"unrelated"})]) is None
    ev["unresolved"].append("conflict")
    assert ds.tiger_cash_row(period,first,last,ev,rates) is None


def test_ibkr_funded_native_observations_require_exact_cash_bridge_and_clock():
    from backend.services.portfolio_history.weekly_assets import AssetMark
    from backend.services.portfolio_history.period_performance_contracts import PeriodEvent
    from datetime import timezone
    p=Period(start=date(2026,12,21),end=date(2026,12,22))
    first=ds.BrokerObservation(AssetMark(D(1000),'nav',{},True,('a',)),1,{'HKD':D(0)}, {'ABC:US':D(1)},'2026-12-20T14:00:00',True)
    last=ds.BrokerObservation(AssetMark(D(1090),'nav',{},True,('b',)),2,{'HKD':D(100)}, {'ABC:US':D(1)},'2026-12-21T14:00:00',True)
    event=PeriodEvent(event_ref='in',account_ref='a',kind='CASH_TRANSFER',source_event_id='native-id',
        business_date=p.start,event_at=datetime(2026,12,21,1,tzinfo=timezone.utc),quality='FACT',
        currency='HKD',native_amount=D(100),cny_amount=None,transfer_scope='UNKNOWN')
    rate=lambda day,currency:(day,None,D('.85'))
    row=ds.ibkr_funded_cash_row(p,first,last,[event],rate)
    assert row.flows == ((p.start,D(85)),)
    assert ref.returns([row],p).net_investment_gain.value==5
    assert ds.ibkr_funded_cash_row(p,first,last,[event,event],rate) is None
    assert ds.ibkr_funded_cash_row(p,first,last,[event.model_copy(update={'native_amount':D(99)})],rate) is None
    assert ds.ibkr_funded_cash_row(p,first,last,[event.model_copy(update={'event_at':None})],rate) is None
    assert ds.ibkr_funded_cash_row(p,first,first,[event],rate) is None


def test_midnight_run_after_cutoff_is_only_observation_and_cannot_replace_other_days(monkeypatch):
    day=date(2026,12,25)
    marker=dict(business_date='2026-12-25',boundary_at='2026-12-24T16:00:00+00:00',qualification='NEAR_BOUNDARY_OBSERVATION_ONLY')
    data=dict(complete=True,source='ibkr_account_download',ibkr_midnight=marker,fx={'USD':dict(rate='7',rate_date='2026-12-24',fetched_at='2026-12-24T15:00:00+00:00',quality='current')},
              native_net_liquidation=dict(currency='USD',amount='100',account_bound=True,scope='ACCOUNT',
                  source='IBKR_ACCOUNT_DOWNLOAD_NET_LIQUIDATION',observed_at='2026-12-24T16:00:04+00:00',effective_at=None))
    run=N(id=5,broker='snowball',triggered_by='ibkr_midnight',started_at=datetime(2026,12,24,16,0,1),finished_at=datetime(2026,12,24,16,0,30),position_count=1,context_json=json.dumps(data))
    session=N(query=lambda *_:N(filter_by=lambda **_:N(one_or_none=lambda:run)))
    monkeypatch.setattr(ds,'inventory',lambda *_:[N(currency='USD',quantity=100,market_value=100,broker_security_type='CASH')])
    payload=dict(captured_at_utc='2026-12-24T16:10:00+00:00',sources=[dict(source='IBKR',accounts=[dict(account_ref='a',source_coverage='COMPLETE',source_ref='position-sync-run:5')])])
    record=dict(evidence_sha256='a'*64,payload=payload)
    owner=('native',N(account_ref='a'))
    result=ds.broker_observation(session,1,'IBKR',owner,record,day)
    assert result.near_boundary and result.mark.amount==700 and not result.mark.complete
    period=Period(start=date(2026,12,24),end=day)
    earlier=N(run_id=4,net_value_certified=True,near_boundary=False, cash=result.cash, positions=result.positions,
              observed_at='2026-12-23T16:00:00+00:00',mark=result.mark)
    assert ds.unchanged_ibkr_row(period,N(daily=[]),earlier,result,[]) is None
    book=N(daily=[N(day=date(2026,12,23),flow=0,sha='a'),N(day=date(2026,12,24),flow=0,sha='b')])
    assert 'NEAR_BOUNDARY_OBSERVATION_NOT_EFFECTIVE_AT_CUTOFF' in ds.unchanged_ibkr_row(period,book,earlier,result,[]).assumptions
    payload['captured_at_utc']='2026-12-24T16:00:29+00:00'
    assert ds.broker_observation(session,1,'IBKR',owner,record,day) is None
