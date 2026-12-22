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
    data["native_net_liquidation"] = {"amount": "109", "currency": "USD",
        "observed_at": "2026-12-21T13:59:00+00:00", "effective_at": None,
        "account_bound": True, "scope": "SEC_FUND", "source": "TIGER_PRIME_SEGMENT_NET_LIQUIDATION"}
    run.context_json = json.dumps(data)
    view = ds.broker_observation(session, 1, "TIGER", owner, record, day)
    assert view.mark.amount == 763 and view.net_value_certified
    assert view.mark.categories["CASH"] == -70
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
