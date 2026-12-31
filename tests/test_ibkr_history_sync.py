"""Execution-shaped synthetic inputs. No real account, executions or amounts."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.services.portfolio_history.models import HistoryEvent, HistoryImport
from backend.services.portfolio_history.imports import import_batch
from backend.services.portfolio_history.query import query
from backend.services.portfolio_history.sources import parse_flex
from tests.test_b2_history import flex, coverage, history_db  # noqa: F401


def fill(exec_id="synthetic.01", **extra):
    return dict(exec_id=exec_id, observed_account_id="fixture", symbol="NVDA", con_id=4815747,
        currency="USD", sec_type="STK", side="BOT", shares=2, price=15.25, order_id=0, perm_id=1234,
        native_time="20250102 10:00:00 US/Eastern", timestamp="2025-01-02T15:00:00+00:00",
        execution_venue="DRCTEDGE", commission=None, commission_currency=None) | extra


@pytest.fixture
def sync(history_db, monkeypatch):
    from app.fx_service import fx_service, FXQuote
    from core.config import settings
    from services.broker_sync.snowball.sync_service import SnowballSyncService
    from backend.services.restricted_sync import SyncExecutor
    monkeypatch.setattr(settings, "ibkr_account", "fixture")
    monkeypatch.setattr(fx_service, "get_quote", lambda *_: FXQuote(7, "2025-01-02", "fixture", "fixture", "current"))
    state = SimpleNamespace(fills=[fill()], error=None, quantity=2)

    def executions():
        if state.error:
            raise state.error
        return state.fills

    def factory(_):
        return SnowballSyncService(SimpleNamespace(broker_name="ibkr", _account_id="fixture",
            get_account_info=lambda: dict(account_id="fixture", cash_balances=[dict(currency="USD", amount=20)]),
            get_positions=lambda: [dict(con_id=4815747, symbol="NVDA", sec_type="STK", currency="USD",
                primary_exchange="NASDAQ", quantity=state.quantity, current_price=20, market_value=state.quantity*20)],
            list_execution_details=executions))

    factory.restricted = False

    def executor():
        return SyncExecutor(("snowball",), 7, factory, session_factory=lambda: Session(history_db.engine),
                            account_resolver=lambda *_: "fixture")

    def run(request_id=None):
        owner = executor()
        if request_id:
            run_id = owner.reserve_account("snowball", "fixture", request_id)
        else:
            jobs, _ = owner.reserve("snowball", "cron")
            run_id = jobs[0]["run_id"]
        return owner.execute("snowball", run_id)

    return SimpleNamespace(run=run, db=lambda: Session(history_db.engine), state=state, executor=executor)


def receipt(db, run_id):
    from services.broker_sync.models import PositionSnapshotRun
    run = db.get(PositionSnapshotRun, run_id)
    return run.status, json.loads(run.context_json)["history_query"]


def test_ibkr_partial_fills_flex_overlap_late_fee_and_restart(sync):
    from backend.services.broker_sync.account_sync import status
    from pocs.chatgpt_skills.contracts import AccountSyncQuery
    from services.broker_sync.repository import SyncReusable

    sync.state.fills += [fill("another.01", commission="0.5", commission_currency="USD")]
    first = sync.run("p1-fixture")
    with sync.db() as db:
        _, proof = receipt(db, first)
        assert proof["committed"] and proof["queried_count"] == 2 and proof["inserted_count"] == 2
        result = query(db, 7, symbol="NVDA:US")
        assert len(result["items"]) == 2
        assert all(item["local_order_id"] is None and item["execution_venue"] == "DRCTEDGE" for item in result["items"])
        assert all(item["source_timezone"] == "US/Eastern" for item in result["items"])
        assert all(item["instrument_key"] == "conid:4815747" for item in result["items"])
        assert len(query(db, 7, symbol="conid:4815747")["items"]) == 2
        assert len(query(db, 7, symbol="NVDA")["items"]) == 2

    with pytest.raises(SyncReusable) as replay:
        sync.executor().reserve_account("snowball", "fixture", "p1-fixture")
    assert replay.value.run_id == first
    sync.state.fills[0] = fill(commission="1.25", commission_currency="USD")
    next_run = sync.run()
    with sync.db() as db:
        _, proof = receipt(db, next_run)
        assert (proof["inserted_count"], proof["existing_count"], proof["fee_enriched_count"]) == (0, 2, 1)
        view = status(db, sync.executor(), AccountSyncQuery(run_id=next_run, execution_id="synthetic.01"))
        assert view["items"][0]["execution_coverage"]["status"] == "CONFIRMED_BY_THIS_RUN"

    document = flex([dict(symbol="NVDA", conid=4815747, listingExchange="NASDAQ", exchange="DRCTEDGE",
        ibExecID="synthetic.01", dateTime="20250102;10:00:00", quantity=2, tradePrice="15.25",
        ibCommission="-1.25")])
    events, metadata = parse_flex(document, "fixture", zone="US/Eastern")
    manifest = coverage(scope="account", source_timezone="US/Eastern", opening_zero_keys=[],
                        coverage_start="2025-01-02T00:00:00Z", coverage_end="2025-01-03T00:00:00Z")
    with sync.db() as db:
        for _ in range(2):
            result = import_batch(db, 7, "ibkr", "fixture", "ibkr_flex",
                metadata["source_sha256"], events, manifest, metadata)
            assert result["inserted_count"] == 0 and result["existing_count"] == 1
        assert db.query(HistoryEvent).count() == 2


def test_savepoint_rejects_conflict_but_inventory_publishes(sync):
    from app.models import Position

    sync.run()
    sync.state.quantity = 5
    sync.state.fills = [fill("new.01"), fill(price=88)]
    run = sync.run()
    with sync.db() as db:
        state, proof = receipt(db, run)
        assert state == "success" and proof["exec_details_end"]
        assert not proof["committed"] and proof["reason_code"] == "HISTORY_EVENT_CONFLICT"
        assert proof["inserted_count"] == 0 and proof["failed_or_conflict_count"] == 1
        assert db.query(HistoryEvent).count() == db.query(HistoryImport).count() == 1
        assert db.query(Position).filter_by(symbol="NVDA:US").one().quantity == 5


@pytest.mark.parametrize("error", [TimeoutError(), ConnectionError("unavailable")])
def test_query_failure_keeps_inventory(sync, error):
    sync.state.error = error
    with sync.db() as db:
        state, proof = receipt(db, sync.run())
        assert state == "success" and proof["status"] == "failed"
        assert not proof["exec_details_end"] and proof["queried_count"] is None
        assert db.query(HistoryEvent).count() == 0


def test_db_error_and_wrong_account_fail_closed(sync, monkeypatch):
    from app.models import Position
    from services.broker_sync.snowball import execution_history

    sync.run()
    sync.state.quantity = 8
    sync.state.fills = [fill(observed_account_id="another")]
    with sync.db() as db:
        assert receipt(db, sync.run())[0] == "failed"
    sync.state.fills = [fill("new.01")]

    def unavailable(*args, **kwargs):
        raise OperationalError("isolated error", None, None)

    monkeypatch.setattr(execution_history, "import_batch", unavailable)
    with sync.db() as db:
        state, proof = receipt(db, sync.run())
        assert state == "failed" and not proof["committed"]
        assert db.query(Position).filter_by(symbol="NVDA:US").one().quantity == 2
        assert db.query(HistoryEvent).count() == 1


def test_revision_family_and_empty_query_keep_existing_facts(sync):
    sync.run()
    sync.state.fills = [fill("synthetic.02")]
    correction = sync.run()
    sync.state.fills = []
    empty = sync.run()
    with sync.db() as db:
        state, proof = receipt(db, correction)
        assert state == "success" and not proof["committed"]
        assert proof["reason_code"] == "HISTORY_CORRECTION_REQUIRES_REVIEW"
        state, proof = receipt(db, empty)
        assert state == "success" and proof["exec_details_end"]
        assert proof["status"] == "completed_empty" and proof["inserted_count"] == 0
        assert db.query(HistoryEvent).count() == 1


def test_flex_and_gateway_separate_fx_and_publish_independent_receipts(sync, monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    import xml.etree.ElementTree as ET
    from backend.services.broker_sync.account_sync import status
    from pocs.chatgpt_skills.contracts import AccountSyncQuery
    from services.broker_sync.snowball.flex_client import FlexClient, FlexError, FlexReport

    monkeypatch.setenv("IBKR_FLEX_TOKEN", "123456789")
    monkeypatch.setenv("IBKR_FLEX_QUERY_ID", "123")
    archive = tmp_path / "flex"
    archive.mkdir(mode=0o700)
    monkeypatch.setenv("IBKR_FLEX_ARCHIVE_DIR", str(archive))
    end = datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=1)
    start = end - timedelta(days=6)
    clock = end.strftime("%Y%m%d") + ";100000"
    doc = ET.fromstring(flex([
        dict(symbol="NVDA", conid=4815747, ibExecID="flex-stock.01", dateTime=clock, ibCommission="0"),
        dict(assetCategory="CASH", symbol="EUR.USD", conid=100, ibExecID="flex-fx.01",
             dateTime=clock, ibCommission="-0.15"),
    ]))
    doc.find(".//FlexStatement").attrib.update(fromDate=start.strftime("%Y%m%d"), toDate=end.strftime("%Y%m%d"))
    report = FlexReport(ET.tostring(doc), "2025-01-02T15:00:00+00:00")
    fail_download = False

    def download(_client, fd, td):
        assert (fd, td) == (start, end)
        if fail_download:
            raise FlexError("IBKR_FLEX_TOKEN_EXPIRED")
        return report

    monkeypatch.setattr(FlexClient, "download", download)
    sync.state.fills += [fill("gateway-fx.01", symbol="EUR.USD", sec_type="CASH", con_id=100)]
    first = sync.run("flex-first")
    with sync.db() as db:
        _, gateway = receipt(db, first)
        assert gateway["excluded_fx_count"] == 1 and gateway["inserted_count"] == 1
        response = status(db, sync.executor(), AccountSyncQuery(run_id=first, execution_id="flex-stock.01"))["items"][0]
        proof = response["run_data"]["flex_history_query"]
        assert proof["excluded_fx_count"] == 1 and proof["inserted_count"] == 1 and proof["committed"]
        assert response["execution_coverage"]["status"] == "IMPORTED_BY_THIS_RUN"
        assert db.query(HistoryEvent).count() == 2
        assert json.loads(db.query(HistoryEvent).filter_by(external_id="flex-stock.01").one().payload_json)["commission"] == "0"
        source = db.get(HistoryImport, proof["import_id"])
        evidence = json.loads(source.evidence_json)["source_metadata"]
        assert evidence["fx_conversions"][0]["commission"] == "0.15"
        assert (archive / evidence["archive_locator"]).read_bytes() == report.body
        assert "fx_conversions" not in json.dumps(response["run_data"])

    second = sync.run()
    with sync.db() as db:
        response = status(db, sync.executor(), AccountSyncQuery(run_id=second, execution_id="flex-stock.01"))["items"][0]
        proof = response["run_data"]["flex_history_query"]
        assert proof["inserted_count"] == 0 and proof["existing_count"] == 1
        assert response["execution_coverage"]["status"] == "CONFIRMED_BY_THIS_RUN"
        watermark = proof["last_successful_coverage"]

    fail_download = True
    sync.state.quantity = 3
    sync.state.fills = [fill("new-gateway.01")]
    third = sync.run()
    with sync.db() as db:
        from app.models import Position

        response = status(db, sync.executor(), AccountSyncQuery(run_id=third))["items"][0]
        proof = response["run_data"]["flex_history_query"]
        assert not proof["committed"] and proof["reason_code"] == "IBKR_FLEX_TOKEN_EXPIRED"
        assert proof["last_successful_coverage"] == watermark
        assert response["run_data"]["history_query"]["inserted_count"] == 1
        assert db.query(Position).filter_by(symbol="NVDA:US").one().quantity == 3
        assert db.query(HistoryEvent).count() == 3


@pytest.mark.parametrize("bad_fields", [
    {"assetCategory": "UNKNOWN"}, {"symbol": "USD.USD"},
    {"symbol": "EUR.GBP"}, {"tradePrice": "NaN"}, {"ibCommissionCurrency": "??"},
])
def test_ibkr_fx_unverified_semantics_rejected(bad_fields):
    row = dict(assetCategory="CASH", symbol="EUR.USD", currency="USD", conid=123)
    with pytest.raises(ValueError, match="HISTORY_"):
        parse_flex(flex([row | bad_fields]), "fixture", zone="UTC")


def test_flex_client_pacing_keeps_original_reference_and_never_uses_response_url(monkeypatch):
    from datetime import date
    import xml.etree.ElementTree as ET
    from services.broker_sync.snowball import flex_client

    now = 100.0
    calls = []
    codes = iter(["1018", None, "1019", None])

    def sleep(delay):
        nonlocal now
        now += delay

    def get(stage, query, deadline, **dates):
        calls.append((stage, query, dates, now, deadline))
        code = next(codes)
        if code == "1018":
            return None, None, code
        data = (b'<FlexStatementResponse><Status>Success</Status><ReferenceCode>456</ReferenceCode>'
                b'<url>https://example.invalid</url></FlexStatementResponse>' if stage == "SendRequest"
                else b'<FlexQueryResponse><FlexStatements><FlexStatement /></FlexStatements></FlexQueryResponse>')
        return data, ET.fromstring(data), code

    monkeypatch.setattr(flex_client, "monotonic", lambda: now)
    monkeypatch.setattr(flex_client, "sleep", sleep)
    client = flex_client.FlexClient("1234567", "123")
    monkeypatch.setattr(client, "_get", get)
    assert client.download(date(2025, 1, 2), date(2025, 1, 8)).body.startswith(b"<FlexQueryResponse>")
    assert [c[:2] for c in calls] == [("SendRequest", "123"), ("SendRequest", "123"),
                                    ("GetStatement", "456"), ("GetStatement", "456")]
    assert calls[0][2] == {"fd": "20250102", "td": "20250108"}
    assert [c[3] for c in calls] == [100, 112, 119, 126]
    assert len({c[4] for c in calls}) == 1


def test_flex_watermark_reports_gap_without_claiming_full_history():
    from datetime import date
    from services.broker_sync.snowball.flex_history import coverage_watermark

    day = date.fromisoformat
    first = coverage_watermark(None, day("2025-01-01"), day("2025-01-07"))
    later = coverage_watermark(first, day("2025-01-10"), day("2025-01-16"))
    assert later["gaps"] == [{"from_date": "2025-01-08", "through": "2025-01-09"}]
    extended = coverage_watermark(later, day("2025-01-12"), day("2025-01-18"))
    assert extended["through"] == "2025-01-18" and extended["gaps"] == later["gaps"]
    repaired = coverage_watermark(extended, day("2025-01-08"), day("2025-01-09"))
    assert repaired["gaps"] == [] and repaired["continuous_from"] == "2025-01-01"


def test_flex_non_utf8_and_xml_entities_refused_before_parse():
    from services.broker_sync.snowball.flex_client import FlexError, parse_xml

    payload = '<!DOCTYPE x [<!ENTITY x "text">]><x>&x;</x>'
    for body in (payload.encode("utf-16"), payload.encode("utf-8"), b"\xff<x/>"):
        with pytest.raises(FlexError, match="IBKR_FLEX_RESPONSE_INVALID"):
            parse_xml(body)


def test_flex_writes_neither_archive_nor_history_for_wrong_account(tmp_path):
    from datetime import date
    from services.broker_sync.snowball.flex_client import FlexError, FlexReport
    from services.broker_sync.snowball.flex_history import FlexHistory

    h = FlexHistory("fixture-other")
    archive = tmp_path / "archives"
    archive.mkdir(mode=0o700)
    with pytest.raises(FlexError, match="HISTORY_OWNER_UNPROVEN"):
        h.prepare(FlexReport(flex([{}]), "2025-01-02T15:00:00+00:00"),
                  date(2024, 1, 1), date(2025, 12, 31), "UTC", str(archive))
    assert h.events == [] and h.coverage is None and not tuple(archive.iterdir())


def test_legacy_ibkr_cash_execution_stays_out_of_security_attribution(history_db):
    from tests.test_b2_history import coverage as manifest, execution

    legacy = execution("synthetic-cash-1", instrument_key="conid:999", symbol="EUR.USD", sec_type="CASH")
    with Session(history_db.engine) as db:
        c = manifest(scope="account", instrument_keys=[], opening_zero_keys=[])
        import_batch(db, 7, "ibkr", "fixture", "ibkr_flex", "a"*64, [legacy], c)
        result = query(db, 7)
        assert result["items"] == result["attribution"] == []
        assert "IBKR_FX_CONVERSION_EXCLUDED" in result["issues"]
        assert db.query(HistoryEvent).count() == 1


def test_flex_pacer_rejects_work_that_cannot_start_before_deadline(monkeypatch):
    from services.broker_sync.snowball import flex_client

    delays = []
    monkeypatch.setattr(flex_client, "monotonic", lambda: 100)
    monkeypatch.setattr(flex_client, "sleep", delays.append)
    monkeypatch.setattr(flex_client, "_next_request", 0)
    flex_client.pace(110)
    with pytest.raises(flex_client.FlexError, match="IBKR_FLEX_BUDGET_EXHAUSTED"):
        flex_client.pace(105)
    flex_client.pace(108)
    assert delays == [6.25]


def confirmation_xml(*rows):
    import xml.etree.ElementTree as ET

    root = ET.Element("FlexQueryResponse", type="TCF")
    statement = ET.SubElement(ET.SubElement(root, "FlexStatements"), "FlexStatement",
                              accountId="fixture", fromDate="20250102", toDate="20250102")
    trades = ET.SubElement(statement, "TradeConfirms")
    for overrides in rows:
        ET.SubElement(trades, "TradeConfirm", dict(accountId="fixture", conid="4815747",
            symbol="NVDA", assetCategory="STK", currency="USD", listingExchange="NASDAQ", exchange="NASDAQ",
            tradeDate="20250102", dateTime="20250102;110000", execID="confirmation.01", buySell="BUY",
            levelOfDetail="EXECUTION", transactionType="ExchTrade", quantity="3", price="12",
            commission="-1.25", commissionCurrency="USD") | overrides)
    return ET.tostring(root)


def test_confirmation_parser_keeps_broker_trade_date_and_execution_date_separate():
    data = confirmation_xml({}, dict(assetCategory="CASH", symbol="EUR.USD", conid="123",
        execID="currency.01", dateTime="20250101;220000", commission="0"))
    events, info = parse_flex(data, "fixture", zone="America/New_York")
    event, = events
    fx, = info["fx_conversions"]
    assert event["external_id"] == "confirmation.01"
    assert event["commission"] == "1.25"
    assert fx["source_time_raw"] == "20250101;220000"
    assert fx["broker_trade_date"] == "20250102" and fx["commission"] == "0"
    assert info["broker_trade_dates"] == {"confirmation.01": "20250102", "currency.01": "20250102"}


@pytest.mark.parametrize("transform", [
    lambda x: x.replace(b'type="TCF"', b'type="UNKNOWN"'),
    lambda x: x.replace(b"TradeConfirms", b"OtherSection"),
    lambda x: x.replace(b"TradeConfirm ", b"WrongRow "),
    lambda x: x.replace(b'dateTime="20250102;110000"', b'tradeDate="20250103"'),
    lambda x: x.replace(b'accountId="fixture" conid=', b'accountId="wrong" conid='),
    lambda x: x.replace(b'transactionType="ExchTrade"', b'transactionType="Cancel"'),
    lambda x: x.replace(b'tradeDate=', b'origTradeDate="20250102" tradeDate='),
    lambda x: x.replace(b' type="TCF"', b'').replace(b"TradeConfirms", b"OtherSection"),
])
def test_confirmation_missing_kind_scope_or_valid_execution_never_becomes_empty(transform):
    with pytest.raises(ValueError, match="HISTORY_"):
        parse_flex(transform(confirmation_xml({})), "fixture", zone="America/New_York")


@pytest.mark.parametrize("scenario", [
    "no_gap", "gateway_explains", "durable_explains", "ambiguous_edge", "different_dates", "activity_covers",
    "corporate_action", "confirmed", "rate_limit", "pending", "network", "conflict", "retry",
    "old_baseline", "malformed_baseline", "preview_conflict", "opening_gap", "opening_exact", "no_opening_proof",
])
def test_confirmation_is_bounded_and_optional_in_normal_account_sync(sync, monkeypatch, tmp_path, scenario):
    from datetime import date, datetime, timezone
    import xml.etree.ElementTree as ET
    from app.fx_service import fx_service, FXQuote
    from app.models import Position
    from backend.services.broker_sync.account_sync import status
    from pocs.chatgpt_skills.contracts import AccountSyncQuery
    from services.broker_sync.snowball import execution_history, flex_history, sync_service
    from services.broker_sync.snowball.flex_client import FlexClient, FlexError, FlexReport
    from services.broker_sync.models import PositionSnapshotRun

    class FixedClock(datetime):
        moment = datetime(2025, 1, 2, 14, 0, tzinfo=timezone.utc)

        @classmethod
        def now(cls, zone=None):
            return cls.moment.astimezone(zone) if zone else cls.moment.replace(tzinfo=None)

    for module in (execution_history, flex_history, sync_service):
        monkeypatch.setattr(module, "datetime", FixedClock)
    monkeypatch.setenv("IBKR_FLEX_TOKEN", "123456789")
    monkeypatch.setenv("IBKR_FLEX_QUERY_ID", "101")
    monkeypatch.setenv("IBKR_TRADE_CONFIRMATION_QUERY_ID", "102")
    monkeypatch.setenv("IBKR_FLEX_SOURCE_TIMEZONE", "America/New_York")
    archive = tmp_path / "private"
    archive.mkdir(mode=0o700)
    monkeypatch.setenv("IBKR_FLEX_ARCHIVE_DIR", str(archive))
    calls = []

    def download(client, fd, td, *, budget=35):
        calls.append((client._query_id, fd, td, budget))
        if client._query_id == "101":
            # Earlier Activity contains a bona fide earlier covered business day.
            doc = ET.fromstring(flex([]))
            doc.find(".//FlexStatement").attrib.update(fromDate=fd.strftime("%Y%m%d"), toDate=td.strftime("%Y%m%d"))
            if scenario != "corporate_action" or len(calls) == 1:
                section = doc.find(".//CorporateActions")
                doc.find(".//FlexStatement").remove(section)
            else:
                ET.SubElement(doc.find(".//CorporateActions"), "CorporateAction")
            return FlexReport(ET.tostring(doc), FixedClock.now(timezone.utc).isoformat())
        assert fd == td == date(2025, 1, 2) and 8 <= budget <= 35
        failures = {"rate_limit": "IBKR_FLEX_RATE_LIMITED", "pending": "IBKR_FLEX_REPORT_PENDING",
                    "network": "IBKR_FLEX_NETWORK_FAILED"}
        if scenario in failures:
            raise FlexError(failures[scenario])
        rows = [{}]
        if scenario == "conflict":
            rows.append(dict(execID="same-day.01", dateTime="20250102;103000", quantity="1", price="999"))
        return FlexReport(confirmation_xml(*rows), FixedClock.now(timezone.utc).isoformat())

    monkeypatch.setattr(FlexClient, "download", download)
    sync.state.fills = []
    before = sync.run()
    assert [c[0] for c in calls] == ["101"]  # no baseline, hence no second source
    next_hour = 17 if scenario != "ambiguous_edge" else 16
    FixedClock.moment = datetime(2025, 1, 2, next_hour, tzinfo=timezone.utc)
    if scenario == "activity_covers":
        monkeypatch.setattr(flex_history.FlexHistory, "activity_watermark", staticmethod(
            lambda *_: {"through": "2025-01-02"}))
    if scenario == "old_baseline":
        FixedClock.moment = datetime(2025, 1, 4, 17, tzinfo=timezone.utc)
    if scenario == "malformed_baseline":
        with sync.db() as db:
            old = next(row for row in db.get(PositionSnapshotRun, before).snapshots if row.symbol == "NVDA:US")
            old.raw_data_json = "{"
            db.commit()
    if scenario in {"opening_gap", "opening_exact", "no_opening_proof"}:
        with sync.db() as session:
            original = session.get(PositionSnapshotRun, before)
            session.delete(next(row for row in original.snapshots if row.symbol == "NVDA:US"))
            session.commit()
    if scenario != "no_gap":
        sync.state.quantity = 5
    if scenario in {"gateway_explains", "durable_explains", "ambiguous_edge", "conflict", "retry", "preview_conflict", "opening_gap", "opening_exact"}:
        shares = 3 if scenario in {"gateway_explains", "durable_explains", "ambiguous_edge", "preview_conflict"} else 1
        if scenario == "opening_exact":
            shares = 5
        hour_minute = "09:00:00" if scenario == "ambiguous_edge" else "10:30:00"
        h, m, _ = hour_minute.split(":")
        sync.state.fills = [fill("same-day.01", shares=shares, price=11,
            native_time=f"20250102 {hour_minute} US/Eastern", timestamp=f"2025-01-02T{int(h)+5:02d}:{m}:00+00:00")]
    if scenario in {"durable_explains", "preview_conflict"}:
        from backend.services.portfolio_history.sources import recent_ibkr
        event, = recent_ibkr(SimpleNamespace(_account_id="fixture", list_execution_details=lambda: sync.state.fills), "fixture",
                             held_listings={"conid:4815747": ("NVDA:US", "USD", "STK")})
        if scenario == "preview_conflict":
            event["executed_at"] = "2025-01-01T15:00:00+00:00"
        with sync.db() as db:
            import_batch(db, 7, "ibkr", "fixture", "ibkr_recent", "1"*64, [event],
                         coverage(scope="account", opening_zero_keys=[]))
        if scenario == "durable_explains":
            sync.state.fills = []
    if scenario == "different_dates":
        # Source omits the older of two candidate NY dates. A single date is ambiguous.
        monkeypatch.setattr(flex_history.FlexHistory, "activity_watermark", staticmethod(
            lambda *_: {"through": "2024-12-31", "intervals": [["2024-12-30", "2024-12-31"]]}))
        FixedClock.moment = datetime(2025, 1, 3, 1, tzinfo=timezone.utc)  # still NY Jan 2
        with sync.db() as db:
            previous = db.get(PositionSnapshotRun, before)
            meta = json.loads(previous.context_json)
            meta["history_query"]["started_at"] = "2025-01-01T23:00:00+00:00"
            previous.context_json = json.dumps(meta)
            for snap in previous.snapshots:
                snap.snapshot_time = datetime(2025, 1, 1, 22, 59, 59)
            db.commit()
        original = FlexClient.download

        def activity_late(self, fd, td, *, budget=35):
            return original(self, fd, date(2024, 12, 31), budget=budget)
        monkeypatch.setattr(FlexClient, "download", activity_late)
    if scenario == "retry":
        attempts = 0

        def quotation(*_):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionError("synthetic transient")
            return FXQuote(7, "2025-01-02", "fixture", "fixture", "current")

        monkeypatch.setattr(fx_service, "get_quote", quotation)
        monkeypatch.setattr("services.broker_sync.repository.time.sleep", lambda *_: None)
    result_id = sync.run("confirmation-fixture")
    with sync.db() as db:
        run = db.get(PositionSnapshotRun, result_id)
        proof = json.loads(run.context_json)["trade_confirmation_query"]
        assert run.status == "success"
        assert db.query(Position).filter_by(symbol="NVDA:US").one().quantity == sync.state.quantity
        needs_request = scenario in {"opening_gap", "confirmed", "rate_limit", "pending", "network", "conflict", "retry"}
        assert [c[0] for c in calls].count("102") == int(needs_request)
        assert proof["attempted"] == needs_request
        if scenario in {"confirmed", "retry"}:
            assert proof["committed"] and proof["inserted_count"] == 1
            view = status(db, sync.executor(), AccountSyncQuery(run_id=result_id, execution_id="confirmation.01"))
            assert view["items"][0]["execution_coverage"]["status"] == "IMPORTED_BY_THIS_RUN"
        if scenario in {"conflict", "rate_limit", "pending", "network"}:
            assert not proof["committed"] and proof["inserted_count"] == 0
        if scenario == "conflict":
            assert proof["reason_code"] == "HISTORY_EVENT_CONFLICT"
            assert db.query(HistoryEvent).count() == 1  # Gateway committed, TCF savepoint rolled back.
        if scenario == "different_dates":
            assert proof["reason_code"] == "IBKR_CONFIRMATION_TRADE_DATE_UNKNOWN"
        if scenario == "preview_conflict":
            assert proof["reason_code"] == "IBKR_CONFIRMATION_PRELIMINARY_HISTORY_NOT_COMMITTED"
        if scenario == "activity_covers":
            assert proof["reason_code"] == "IBKR_CONFIRMATION_ACTIVITY_ALREADY_COVERS_DATE"
        if scenario == "old_baseline":
            assert proof["reason_code"] == "IBKR_CONFIRMATION_WINDOW_UNKNOWN"
        if scenario == "malformed_baseline":
            assert proof["reason_code"] == "IBKR_CONFIRMATION_RECONCILIATION_UNKNOWN"
    if scenario in {"rate_limit", "pending"}:
        sync.run()
        assert [c[0] for c in calls].count("102") == 1  # A historical residual is not a new observed delta.
