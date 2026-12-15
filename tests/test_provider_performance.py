from datetime import date
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models import Position
from backend.services.action.ownership import stored_account_ref
from backend.services.portfolio_history import daily_state as daily
from backend.services.portfolio_history.period_events import append_period_evidence
from backend.services.portfolio_history.period_inputs import read_period_inputs
from backend.services.portfolio_history.provider_performance import parse_guojin_performance, parse_ibkr_performance
from tests.test_daily_asset_state import _view, database  # noqa: F401
from tests.test_period_performance import calculate
from tests.test_ibkr_history_sync import history_db, sync  # noqa: F401


START = date(2026, 12, 1)
END = date(2026, 12, 9)
OWNER = "fixture"
IBKR = b"""<FlexQueryResponse type="AF"><FlexStatements>
<FlexStatement accountId="fixture" fromDate="20261201" toDate="20261201">
<EquitySummaryInBase><EquitySummaryByReportDateInBase reportDate="20261201" currency="USD" total="200"/></EquitySummaryInBase>
<CashReport><CashReportCurrency currency="HKD" levelOfDetail="Currency" deposits="15" endingCash="18" endingSettledCash="16"/></CashReport>
<StmtFunds><StatementOfFundsLine activityCode="DEP" transactionID="x" currency="HKD" amount="15"/></StmtFunds>
<CashTransactions><CashTransaction type="Deposits/Withdrawals" transactionID="x" dateTime="20261130;22:00:00" currency="HKD" amount="15"/></CashTransactions>
<ConversionRates><ConversionRate fromCurrency="HKD" toCurrency="USD" reportDate="20261201" rate="0.12"/>
<ConversionRate fromCurrency="CNY" toCurrency="USD" reportDate="20261201" rate="0.15"/></ConversionRates>
</FlexStatement></FlexStatements></FlexQueryResponse>"""


def test_flex_daily_nav_cash_date_and_matched_principal(database):
    parsed = parse_ibkr_performance(IBKR, OWNER, zone="America/New_York",
                                    requested_start=START, requested_end=END)
    assert parsed["nav"][0]["total"] == "200"
    assert parsed["days"]["2026-12-01"]["cash"][0]["endingSettledCash"] == "16"
    event, = parsed["events"]
    assert event["business_date"] == "2026-12-01"
    assert event["event_at"] == "2026-12-01T03:00:00+00:00"
    assert event["fx_ref"]["rate"] == "0.8"
    with pytest.raises(ValueError, match="OWNER_UNPROVEN"):
        parse_ibkr_performance(IBKR, "wrong", zone="America/New_York",
                               requested_start=START, requested_end=END)
    with pytest.raises(ValueError, match="CASH_REPORT_MISMATCH"):
        parse_ibkr_performance(IBKR.replace(b'deposits="15"', b'deposits="14"'), OWNER,
                               zone="America/New_York", requested_start=START, requested_end=END)

    path, contract, _ = database
    view = _view(START)
    ref = stored_account_ref(7, SimpleNamespace(broker="snowball", broker_account_id=OWNER, platform="IBKR"))
    view["data_quality"]["accounts"][0]["account_ref"] = ref
    daily.publish(path, contract, 7, daily.project(START, view), reason="PO_APPROVED_U1_100")
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        session.add(Position(portfolio_id=7, name="fixture", platform="IBKR", asset_class="固收",
                             broker="snowball", broker_account_id=OWNER, currency="USD", quantity=1))
        session.commit()
    with Session(engine) as session, session.begin():
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        args = {"channel": "ibkr-performance-flex", "source_sha256": sha256(IBKR).hexdigest(),
                "start": START, "end": END, "events": parsed["events"], "source_document": IBKR, "commit": False}
        with session.begin_nested():
            receipt = append_period_evidence(session, 7, "ibkr", OWNER, **args)
            assert append_period_evidence(session, 7, "ibkr", OWNER, **args) == receipt
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        evidence = read_period_inputs(session, 7, START, END)
    event, = evidence["events"]
    assert event["cny_amount"] == "12"
    assert evidence["sources"][0]["accounts"][0]["principal_coverage"] == "PARTIAL"
    output = calculate(evidence, start=START, end=END)
    assert output.portfolio.net_investment_gain.status == "UNKNOWN"


@pytest.mark.parametrize("code,currency,posted", [
    ("WITH", "USD", "-99"),
    ("DEP", "HKD", "14"),
    ("DEP", "CNH", "15"),
    ("DEP", "USD", "1.81"),
])
def test_flex_crosscheck_rejects_conflicting_funds_leg(code, currency, posted):
    raw = IBKR.replace(b'activityCode="DEP" transactionID="x" currency="HKD" amount="15"',
                       f'activityCode="{code}" transactionID="x" currency="{currency}" amount="{posted}"'.encode())
    raw = raw.replace(b'currency="HKD" amount="15"/></CashTransactions>',
                      b'currency="HKD" amount="15" fxRateToBase="0.12"/></CashTransactions>')
    result = parse_ibkr_performance(raw, OWNER, zone="America/New_York", requested_start=START, requested_end=END)
    assert not result["events"]
    assert "IBKR_EXTERNAL_CASH_CONFLICT" in result["issues"]


def test_flex_crosscheck_accepts_proven_base_translation():
    raw = IBKR.replace(b'activityCode="DEP" transactionID="x" currency="HKD" amount="15"',
                       b'activityCode="DEP" transactionID="x" currency="USD" amount="1.8"')
    raw = raw.replace(b'currency="HKD" amount="15"/></CashTransactions>',
                      b'currency="HKD" amount="15" fxRateToBase="0.12"/></CashTransactions>')
    result = parse_ibkr_performance(raw, OWNER, zone="America/New_York", requested_start=START, requested_end=END)
    assert [event["kind"] for event in result["events"]] == ["EXTERNAL_CASH"]



def test_guojin_wrong_channel_cannot_contribute_financial_event():
    raw = """日期	成交日期	流水号	操作	发生金额	本次金额	交易市场	股东帐户	货币单位
20261201	20261201	id1	港股通组合费收取	-1	9	沪HK	="APPROVED"	人民币
20261201	20261201	id2	港股通组合费收取	-1	8	深HK	="UNPROVEN"	人民币
20261201	20261201	id3	银行转取	-2	6	上海Ａ股		人民币
""".encode("gb18030")
    parsed = parse_guojin_performance(raw, {"APPROVED"}, start=START, end=END)
    assert parsed["cash_chain"] == 2
    assert parsed["owner_matched_rows"] == 1
    assert [event["kind"] for event in parsed["events"]] == ["FEE"]
    assert "GUOJIN_ROW_OWNER_UNVERIFIED" in parsed["issues"]
    with pytest.raises(ValueError, match="OWNER_UNPROVEN"):
        parse_guojin_performance(raw, {"WRONG"}, start=START, end=END)



def test_guojin_sale_uses_date_only_and_native_price_not_cny_settlement():
    raw = """日期	成交日期	流水号	操作	发生金额	本次金额	交易市场	股东帐户	货币单位	证券代码	成交数量	成交均价
20261201	20261201	eq01	证券卖出	195	200	上海Ａ股	="APPROVED"	人民币	510300	-100	2
20261202	20261201	eq02	证券卖出	750	950	沪HK	="APPROVED"	人民币	00001	-150	6
20261202	20261201	eq03	证券卖出	1000	1950	沪HK	="WRONG"	人民币	00001	-150	6
20261202	20261201	eq04	证券卖出	1000	2950	沪HK	="APPROVED"	人民币	00001	150	6
""".encode("gb18030")
    parsed = parse_guojin_performance(raw, {"APPROVED"}, start=START, end=END)
    a, b = parsed["events"]
    assert [(e["kind"], e["instrument_ref"], e["direction"], e["currency"], e["native_amount"]) for e in (a, b)] == [
        ("EXECUTION", "510300:SH", "SELL", "CNY", "200"),
        ("EXECUTION", "00001:HK", "SELL", "HKD", "900"),
    ]
    assert all(e["business_date"] == "2026-12-01" and "event_at" not in e and
               "commission" not in e and "taxes" not in e for e in (a, b))
    assert "GUOJIN_ROW_OWNER_UNVERIFIED" in parsed["issues"]


def test_guojin_sale_on_previous_week_is_not_a_second_event_on_settlement():
    raw = """日期	成交日期	流水号	操作	发生金额	本次金额	交易市场	股东帐户	货币单位	证券代码	成交数量	成交均价
20261214	20261211	eq05	证券卖出	750	950	沪HK	="APPROVED"	人民币	00001	-150	6
20261215	20261215	fee06	港股通组合费收取	-1	949	沪HK	="APPROVED"	人民币	00001	0	0
""".encode("gb18030")
    start, boundary, end = date(2026, 12, 6), date(2026, 12, 13), date(2026, 12, 20)
    first, second, both = [parse_guojin_performance(raw, {"APPROVED"}, start=a, end=b)
                           for a, b in ((start, boundary), (boundary, end), (start, end))]
    assert first["cash_chain"] == 0
    assert second["cash_chain"] == both["cash_chain"] == 1
    assert [e["kind"] for e in first["events"]] == ["EXECUTION"]
    assert [e["kind"] for e in second["events"]] == ["FEE"]
    assert both["events"] == first["events"] + second["events"]
    assert first["events"][0]["business_date"] == "2026-12-11"


def test_performance_archive_and_publish_do_not_change_gateway_sync(sync, monkeypatch, tmp_path):
    from datetime import datetime
    import json

    from backend.services.portfolio_history.models import HistoryEvent
    from services.broker_sync.models import PositionSnapshotRun
    from services.broker_sync.snowball import performance_history
    from services.broker_sync.snowball.flex_client import FlexClient, FlexReport

    class Clock(datetime):
        @classmethod
        def now(cls, zone):
            return cls(2026, 12, 2, 12, tzinfo=zone)

    observed = []
    document = [IBKR]

    def download(self, start, end, *, budget):
        observed.append((start, end, budget))
        return FlexReport(document[0], "2026-12-02T17:00:00+00:00")

    tmp_path.chmod(0o700)
    monkeypatch.setenv("IBKR_FLEX_ARCHIVE_DIR", str(tmp_path))
    monkeypatch.setenv("IBKR_FLEX_TOKEN", "123456")
    monkeypatch.setenv(performance_history.PERFORMANCE_QUERY_ENV, "123")
    monkeypatch.delenv("IBKR_FLEX_QUERY_ID", raising=False)
    monkeypatch.delenv("IBKR_TRADE_CONFIRMATION_QUERY_ID", raising=False)
    monkeypatch.setattr(performance_history, "datetime", Clock)
    monkeypatch.setattr(FlexClient, "download", download)

    first = sync.run()
    with sync.db() as db:
        run = db.get(PositionSnapshotRun, first)
        assert run.status == "success"
        context = json.loads(run.context_json)
        assert context["performance_flex_query"]["committed"]
        assert db.query(HistoryEvent).count() == 2
    assert observed[0][1:] == (START, performance_history.PERFORMANCE_BUDGET_SECONDS)
    assert len(list(tmp_path.glob("*.xml"))) == 1

    document[0] = IBKR.replace(b'accountId="fixture"', b'accountId="wrong"')
    second = sync.run()
    with sync.db() as db:
        run = db.get(PositionSnapshotRun, second)
        assert run.status == "success"
        context = json.loads(run.context_json)
        assert context["performance_flex_query"]["status"] == "evidence_rejected"
        assert db.query(HistoryEvent).count() == 2
    assert len(list(tmp_path.glob("*.xml"))) == 1


def test_tiger_reference_is_bound_and_keeps_ledger_arithmetic_separate(tmp_path):
    from datetime import datetime
    from decimal import Decimal
    import json
    from zoneinfo import ZoneInfo

    from backend.services.portfolio_history.broker_reference import load_broker_reference
    from backend.services.portfolio_history.period_performance_contracts import PerformanceRequest

    def archive(name, payload):
        path = tmp_path / name
        content = json.dumps(payload).encode()
        path.write_bytes(content)
        path.chmod(0o600)
        return {"path": str(path), "sha256": sha256(content).hexdigest()}

    def stamp(day, hour, zone):
        return int(datetime(2026, 12, day, hour, tzinfo=ZoneInfo(zone)).timestamp())

    sale_at, fx_at, paid_at = (stamp(day, hour, "Asia/Shanghai") for day, hour in ((7, 21), (7, 22), (8, 9)))

    def ledger(kind, description, currency, amount, clock, day="2026-12-07", contract=None):
        return {"type": kind, "desc": description, "currency": currency, "amount": amount,
                "updated_at": clock, "business_date": day, "contract_name": contract}

    rows = [ledger("交易", "卖出-PDD", "USD", "100", sale_at, contract="fixture")]
    rows.extend(ledger(kind, "卖出-PDD", "USD", "-1", sale_at, contract="fixture")
                for kind in ("平台费", "结算费", "证监会费", "佣金"))
    rows.extend([ledger("换汇-基础货币", "USD兑HKD", "USD", "-96", fx_at * 1000),
                 ledger("换汇-报价货币", "USD兑HKD", "HKD", "740", fx_at * 1000),
                 ledger("出金", "fixture", "HKD", "-740", paid_at, day="2026-12-08")])
    funding = {"matches": [{"type_desc": "出金", "completed_status": True, "business_date": "2026/12/08",
                            "currency": "HKD", "amount": "-740", "ref_id": "fixture",
                            "updated_at": paid_at * 1000}]}
    analytics = {"history": [{"date": stamp(day, 0, "America/New_York") * 1000} for day in (1, 8)],
                 "summary": {"pnl": "12.34", "pnl_percentage": "0.12", "annualized_return": "0.05"}}
    entry = {"source": "TIGER", "account_ref": "owner", "currency": "USD",
             "analytics": archive("analytics", analytics), "ledger": archive("ledger", rows),
             "funding": archive("funding", funding)}

    def catalog(value):
        return archive("reference", {"version": 1, "portfolio_id": 7, "references": [value]})["path"]

    result = SimpleNamespace(sources=[SimpleNamespace(source="TIGER", accounts=[SimpleNamespace(account_ref="owner")])],
                             effective_period=None, requested_period=SimpleNamespace(start=START, end=END))
    request = PerformanceRequest(period={"dates": {"start_date": START, "end_date_inclusive": date(2026, 12, 8)}},
                                 include_broker_reference=True)
    ref, = load_broker_reference(catalog(entry), 7, request, result)
    assert (ref.currency, ref.start_date, ref.end_date_inclusive, ref.pnl) == ("USD", START, date(2026, 12, 8), Decimal("12.34"))
    chain, = ref.cash_paths
    assert (chain.instrument_ref, chain.fees, chain.exchange_out, chain.withdrawal) == (
        "PDD:US", Decimal(4), Decimal(96), Decimal(740))
    assert chain.qualification == "SAME_BROKER_ARITHMETIC_ONLY"
    assert load_broker_reference(catalog(entry), 8, request, result) == ()
    assert load_broker_reference(catalog({**entry, "account_ref": "another"}), 7, request, result) == ()
    assert load_broker_reference(catalog({**entry, "analytics": {**entry["analytics"], "sha256": "a" * 64}}),
                                 7, request, result) == ()

    rows[-1]["amount"] = "-739.99"
    reference, = load_broker_reference(catalog({**entry, "ledger": archive("ledger", rows)}), 7, request, result)
    assert reference.pnl == ref.pnl and not reference.cash_paths
