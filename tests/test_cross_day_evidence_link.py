"""An exchange receipt and both observations must agree independently."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as N
from xml.etree.ElementTree import fromstring
import json

import pytest

from backend.services.portfolio_history import ibkr_activity_bridge as bridge, ibkr_execution_tail as tail
from backend.services.portfolio_history import spot_wallet_archive as archive
from tests.test_ibkr_activity_bridge import DAY, OWNER, Period, obs


def test_new_listing_requires_exact_signed_execution_and_no_other_cash():
    start, end = obs(23, 1, 20), obs(24, 1, 11)
    end.mark.instruments['XYZ:US'] = N(currency='USD', identity='22', quantity=D(1))
    end.positions['XYZ:US'] = D(1)
    period = Period(start=DAY-bridge.DAY, end=DAY)
    event = N(source_type='IBKR', quality='FACT', account_ref='acct', kind='EXECUTION', direction='BUY',
              event_ref='fill', source_event_id=bridge._opaque('IBKR','acct','x'), currency='USD',
              event_at=datetime(2026,12,24,15,30,tzinfo=timezone.utc), business_date=period.start,
              quantity=D(1), native_amount=D(-8), instrument_ref='XYZ:US', included_in_event_ref=None,
              commission_currency='USD', commission=D(1), taxes=D(0))
    page = fromstring("""<FlexStatement toDate="20261224"><CashTransactions/><Trades>
        <Trade ibExecID="x" dateTime="20261224;10:30:00" reportDate="20261224" conid="22" buySell="BUY"
        levelOfDetail="EXECUTION" assetCategory="STK" transactionType="ExchTrade" multiplier="1" currency="USD"
        ibCommissionCurrency="USD" quantity="1" proceeds="-8" tradePrice="8" ibCommission="-1" taxes="0" netCash="-9"/>
        </Trades></FlexStatement>""")
    def check(fills):
        return bridge._bridge(period,start,end,fills,OWNER[1],[page],False,matched_executions=True)
    assert [line['kind'] for line in check([event])] == ['BUY_DEBIT','FEE']
    assert check([]) is None and check([event,event]) is None
    for key, value in [('commission',D(0)), ('native_amount',D(8)), ('quantity',D(2)),
                       ('event_at',event.event_at+timedelta(seconds=1)),('account_ref','wrong')]:
        assert check([N(**{**vars(event),key:value})]) is None
    end.cash['USD'] += D(1)
    assert check([event]) is None
    end.cash['USD'] -= D(1)
    end.mark.instruments['XYZ:US'].identity = '11'
    assert check([event]) is None


def test_gateway_count_without_imported_identity_is_insufficient():
    doc = dict(account_id="native",broker="ibkr",event_identities=[["EXECUTION","same"]])
    signed = N(source='ibkr_recent',broker='ibkr',account_id='native',portfolio_id=1)
    run = N(account_id='native', portfolio_id=1, finished_at=datetime(2026,4,5,16,0))
    query = dict(scope='current_gateway_visible_executions',exec_details_end=True,status='completed_with_events',
                 committed=True,persistence_status='reconciled',import_id='batch',queried_count=1,deduplicated_count=1,
                 existing_count=0,inserted_count=1,unprocessed_count=0,failed_or_conflict_count=0,excluded_fx_count=0)
    pending = {bridge._opaque('IBKR','acct','same'):N(event_at=run.finished_at.replace(tzinfo=timezone.utc)-bridge.DAY)}
    def check():
        signed.evidence_json = json.dumps(doc)
        return tail.consumes_history(N(get=lambda *_:signed),query,pending,run,OWNER[1])
    doc['event_identities'][0][1] = 'other'
    assert not check() and pending
    doc['event_identities'][0][1] = 'same'
    assert check() and not pending
    assert not check()


def test_activity_overlap_is_bound_to_original_bytes_and_unique_ids():
    def page(a,b,sha):
        return dict(start=a,end=b,fetched_at=b+'T01:00:00+08:00',evidence_sha256=sha*64,
                    scope='SPOT_ALLOWED_ROUTES_ONLY',rows={'deposit':[],'MAIN_UMFUTURE':[]})
    first = page('2026-11-27','2026-12-25','a')
    next_page = page('2026-12-03','2026-12-31','b')
    row = dict(id='leg',insertTime=1797500570000,completeTime=1797500589000,amount='1')
    first['rows']['deposit'].append(row)
    with pytest.raises(ValueError,match="CONFLICT"):
        archive._join_pages(first,next_page)
    next_page['rows']['deposit'].append(dict(row))
    result = archive._join_pages(first,next_page)
    assert result['rows']['deposit']==[row] and result['segment_refs']==['a'*64,'b'*64]
    next_page['rows']['deposit'][0]['amount']='2'
    with pytest.raises(ValueError,match="CONFLICT"):
        archive._join_pages(first,next_page)
    next_page['rows']['deposit'].append(dict(row))
    with pytest.raises(ValueError,match="DUPLICATE"):
        archive._join_pages(first,next_page)
    next_page['start']='2026-12-26'
    assert archive._join_pages(first,next_page) is None


def test_cross_scope_partial_never_in_totals_even_if_principal_qualified(monkeypatch):
    from backend.services.portfolio_history import decision_reference as decision
    def forbidden(*_):
        raise AssertionError("partial scope reached a total")
    monkeypatch.setattr(decision, "_full_portfolio", forbidden)
    monkeypatch.setattr(decision, "external_flow_scenario", forbidden)
    ref = dict(source="BINANCE_SPOT", flexible_reference=dict(registered_observation_sides=["closing"]),
               conditional_estimate=dict(source_coverage="BOUND_ACCOUNT",
                   performance=dict(net_investment_gain=dict(status="ESTIMATED",value="5"))))
    res = decision._portfolio_reference([ref], Period(start=DAY-bridge.DAY,end=DAY),
                                        [], None, scenario_rates=lambda *_: D(1))
    assert res["full_six_source_net_gain"]["value"] is None
    assert res["full_six_source_modified_dietz"]["value"] is None


@pytest.mark.parametrize("run_ref,query_ref,eligible", [
    ("a", "b", False), ("a", None, False), (None, "a", False), ("", "", False),
    (1, 1, False), ("  ", "  ", False), ("same", "same", True),
])
def test_visible_activity_must_belong_to_this_specific_run(monkeypatch, run_ref, query_ref, eligible):
    """Run scope must be checked before a valid-looking import can explain a new holding."""
    first, last = obs(23, 1, 2), obs(24, 1, 2)
    period = Period(start=DAY-bridge.DAY, end=DAY)
    first.mark.evidence_refs, last.mark.evidence_refs = ("Run 23",), ("Run 24",)
    class Query:
        def filter_by(self, **_): return self
        def filter(self,*_): return self
        def order_by(self,*_): return self
        def limit(self,*_): return self
        def all(self):
            proof = dict(history_import_id=run_ref,history_query=dict(
                status="completed_with_events", import_id=query_ref))
            return [N(id=n, context_json=json.dumps(proof)) for n in (23, 111, 24)]
    calls = []
    monkeypatch.setattr(tail, "consumes_history", lambda *_: calls.append(True) or False)
    assert bridge._pending_cash_runs(N(query=lambda *_: Query()),1,OWNER[0],period,first,last,
        executions=[N(source_event_id="test")],book=OWNER[1]) is None
    assert bool(calls) == eligible
