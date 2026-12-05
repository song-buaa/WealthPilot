from collections import Counter
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from email.message import EmailMessage
from io import BytesIO
import json
from types import SimpleNamespace
from time import monotonic, sleep

from openpyxl import Workbook
import pytest
from sqlalchemy import select

from backend.scripts.ingest_gmail_statements import import_sandbox
from backend.services.consumption import gmail_sync, wechat_ingest
from backend.services.consumption.adapters.wechat_wallet_xlsx import HEADERS, parse_wechat_wallet_xlsx
from backend.services.consumption.analytics import ConsumptionAnalyticsService
from backend.services.consumption.gmail_collector import CCB, CMB, WECHAT, collect
from backend.services.consumption.gmail_sync import SyncRuntime
from backend.services.consumption.models import EconomicEvent, RawTransaction


SENDER = "approved@finance.example"
ORDER = "0000000000123456789012345678"


def payment(order=ORDER, *, at="2026-10-31 08:30:12", amount="100.00",
            kind="商户消费", direction="支出", method="零钱", state="支付成功", reference="ref-fixture"):
    return (at, kind, "Example Store", "Example", direction, amount, method, state, order, reference, "/")


def workbook(rows, *, period=("2026-10-01", "2026-10-31"), exported="2026-11-01", mismatch=False):
    book = Workbook()
    sheet = book.active
    counts = Counter(row[4] for row in rows)
    amounts = {kind: sum((Decimal(str(row[5])) for row in rows if row[4] == kind), Decimal(0))
               for kind in ("收入", "支出", "/")}
    for heading in (
        "微信支付账单明细", "微信昵称：[Fixture Owner]",
        f"起始时间：[{period[0]} 00:00:00] 终止时间：[{period[1]} 23:59:59]",
        f"导出时间：[{exported} 09:00:00]", f"共{len(rows)+int(mismatch)}笔记录",
        f"收入：{counts['收入']}笔 {amounts['收入']}元", f"支出：{counts['支出']}笔 {amounts['支出']}元",
        f"中性交易：{counts['/']}笔 {amounts['/']}元",
    ):
        sheet.append([heading])
    sheet.append(HEADERS)
    for row in rows:
        sheet.append(row)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def envelope(source, *, sender=SENDER, authenticated=True):
    message = EmailMessage()
    message["From"] = sender
    message["Subject"] = "微信支付账单流水文件 fixture"
    if authenticated:
        message["Authentication-Results"] = "mx.google.com; dmarc=pass header.from=finance.example"
    message.set_content("Fixture")
    message.add_attachment(source, maintype="application",
                           subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename="fixture.xlsx")
    return message.as_bytes()


def stage(archive, name, source, **kwargs):
    gmail = SimpleNamespace(wechat_sender=SENDER, message_ids=lambda _: [name],
                            statement_payloads=lambda *_: [envelope(source, **kwargs)])
    return collect(gmail, archive, (WECHAT,), incremental=True)[WECHAT.value]


def runtime(archive):
    import_sandbox(archive)
    return SyncRuntime({"archive": str(archive), "isolated_db": str(archive / "p2-sandbox/gmail-consumption.sqlite3"),
                        "oauth_state": str(archive), "manual_cmb": []})


def test_wechat_workbook_checks_source_summary_and_exact_order_strings():
    source = workbook([payment(), payment(ORDER[:-1]+"9", direction="/", method="招行储蓄卡", kind="充值")])
    doc = parse_wechat_wallet_xlsx(source)
    row = doc.transactions[0]
    assert row.amount == Decimal("-100") and row.source_row_identity == ORDER
    assert row.parser_provenance["transaction_time"] == "2026-10-31T08:30:12+08:00"
    for invalid in (
        workbook([payment(int(ORDER))]), workbook([payment(), payment()]), workbook([payment()], mismatch=True),
        workbook([payment(at="2026-11-30 08:30:00")]), b"not a workbook",
    ):
        with pytest.raises(ValueError):
            parse_wechat_wallet_xlsx(invalid)


def test_wechat_funding_and_refunds_preserve_distinct_orders_and_span_months(tmp_path):
    refund_order = "1000000000000000000000000001"
    full_order = "1000000000000000000000000012"
    first = workbook([
        payment(), payment(full_order, reference="another-charge"), payment(ORDER[:-1]+"9", method="建行信用卡"),
        payment(ORDER[:-1]+"0", method="/"), payment(ORDER[:-1]+"1", method="零钱+建行信用卡"),
        payment(ORDER[:-1]+"2", direction="/", method="招行储蓄卡", kind="充值"),
        payment(ORDER[:-1]+"3", direction="/", method="招行储蓄卡", kind="提现"),
        payment(ORDER[:-1]+"4", kind="转账", state="对方已收钱"),
        payment(ORDER[:-1]+"5", kind="微信红包", state="已领取"),
    ])
    # Different transaction numbers with otherwise identical facts stay separate.
    second = workbook([
        payment(state="已退款(¥20.00)"),
        payment(refund_order, reference=ORDER, at="2026-11-01 12:00:00",
                amount="20", direction="收入", kind="商户-退款", state="已退款"),
        payment(refund_order[:-1]+"2", reference=full_order, at="2026-11-02 12:00:00",
                direction="收入", kind="商户-退款", state="已全额退款"),
        payment(refund_order[:-1]+"3", reference="missing", at="2026-11-02 12:00:00",
                direction="收入", kind="商户-退款", state="已全额退款"),
        payment(refund_order[:-1]+"4", reference=ORDER, at="2026-11-02 12:00:00", amount="30",
                direction="收入", kind="商户-退款", state="已退款", method="/"),
        payment(refund_order[:-1]+"5", reference=ORDER[:-1]+"9", at="2026-11-02 12:00:00",
                direction="收入", kind="商户-退款", state="已全额退款"),
    ], period=("2026-10-28","2026-11-02"), exported="2026-11-03")
    profile = parse_wechat_wallet_xlsx(first).metadata.account_masked
    app = runtime(tmp_path)

    assert stage(tmp_path, "spoof", first, authenticated=False)["missing_payload"] == 1
    assert stage(tmp_path, "other", first, sender="other@finance.example")["missing_payload"] == 1
    assert stage(tmp_path, "first", first)["new"] == 1
    with app.session(write=True) as session:
        assert wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)["inserted_raw"] == 9
        assert app._net(session) == Decimal("200")

    assert stage(tmp_path, "same-content-other-email", first)["exact_duplicate"] == 1
    assert stage(tmp_path, "second", second)["new"] == 1
    with app.session(write=True) as session:
        imported = wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)
        assert imported["inserted_raw"] == 5 and imported["repeated_orders"] == imported["status_updates"] == 1
        assert app._net(session) == Decimal("80")
        points = ConsumptionAnalyticsService(session).summary(months=1).months
        assert points[-1].month.isoformat() == "2026-10-01" and points[-1].total_spending_cny == Decimal("80")
        assert Counter(session.scalars(select(EconomicEvent.event_type))) == {
            "CONSUMPTION": 2, "REFUND": 5, "INTERNAL_TRANSFER": 2, "OTHER": 2,
        }
        linked = session.scalars(select(EconomicEvent).where(EconomicEvent.original_event_id.is_not(None))).all()
        assert len(linked) == 2 and all(event.analytics_effective_date.month == 10 for event in linked)
        raw = session.scalars(select(RawTransaction).where(RawTransaction.source_row_identity == ORDER)).one()
        assert len(json.loads(raw.parser_provenance)["status_history"]) == 2

    conflict = workbook([payment(amount="102")], exported="2026-11-04")
    stage(tmp_path, "conflict", conflict)
    with app.session(write=True) as session:
        again = wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)
        assert again["review"] == 1 and again["duplicate"] == 2
        assert again["inserted_raw"] == again["status_updates"] == 0
        assert len(session.scalars(select(RawTransaction)).all()) == 14
        assert app._net(session) == Decimal("80")


def test_wechat_rolls_back_receipt_and_writes_on_pipeline_failure(tmp_path, monkeypatch):
    source = workbook([payment()])
    app = runtime(tmp_path)
    profile = parse_wechat_wallet_xlsx(source).metadata.account_masked
    stage(tmp_path, "expense", source)
    original = wechat_ingest.bootstrap_prepared_sources

    def failure(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("rolled back")

    with monkeypatch.context() as patcher:
        patcher.setattr(wechat_ingest, "bootstrap_prepared_sources", failure)
        with pytest.raises(RuntimeError, match="rolled back"):
            with app.session(write=True) as session:
                wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)
    with app.session(write=True) as session:
        assert not session.scalars(select(RawTransaction)).all()
        assert wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)["inserted_raw"] == 1


def test_wechat_overlap_keeps_distinct_same_day_payments_and_partial_coverage(tmp_path):
    first = workbook([payment()], period=("2026-10-27", "2026-10-31"))
    second = workbook([payment(), payment(ORDER[:-1]+"9")],
                      period=("2026-10-30", "2026-11-15"), exported="2026-11-16")
    profile = parse_wechat_wallet_xlsx(first).metadata.account_masked
    app = runtime(tmp_path)
    stage(tmp_path, "first", first)
    with app.session(write=True) as session:
        wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)
    stage(tmp_path, "overlap", second)
    with app.session(write=True) as session:
        result = wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)
        assert result["inserted_raw"] == result["repeated_orders"] == 1
        service = ConsumptionAnalyticsService(session)
        account_ids = service.adapter.expected_account_ids()
        coverage = service.adapter.coverage(account_ids, date(2026, 10, 1), date(2026, 11, 30))
        assert [(row.status.value, row.observed_through.isoformat()) for row in coverage] == [
            ("OBSERVED_ONLY", "2026-11-15"), ("OBSERVED_ONLY", "2026-11-15"),
        ]
        assert app._net(session) == Decimal("200")


def test_wechat_new_conflicting_exports_are_both_held(tmp_path):
    first = workbook([payment()])
    second = workbook([payment(amount="101")], exported="2026-11-02")
    app = runtime(tmp_path)
    profile = parse_wechat_wallet_xlsx(first).metadata.account_masked
    stage(tmp_path, "first", first)
    stage(tmp_path, "conflict", second)
    with app.session(write=True) as session:
        report = wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)
        assert report["review"] == 2 and report["inserted_raw"] == report["new"] == 0


def test_wechat_pending_then_paid_projects_the_same_raw(tmp_path):
    first = workbook([payment(state="支付中")])
    second = workbook([payment()], exported="2026-11-02")
    app = runtime(tmp_path)
    profile = parse_wechat_wallet_xlsx(first).metadata.account_masked
    stage(tmp_path, "pending", first)
    with app.session(write=True) as session:
        wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)
        raw_id = session.scalars(select(RawTransaction.id)).one()
        assert app._net(session) == 0
    stage(tmp_path, "completed", second)
    with app.session(write=True) as session:
        report = wechat_ingest.ingest_wechat(session, tmp_path, sender=SENDER, profile=profile)
        assert report["inserted_raw"] == 0 and report["status_updates"] == 1
        assert session.scalars(select(RawTransaction.id)).one() == raw_id
        assert app._net(session) == 100


@pytest.mark.parametrize("failed", ["banks", "wallet"])
def test_wechat_and_bank_import_errors_are_isolated_with_the_existing_worker(tmp_path, monkeypatch, failed):
    source = workbook([payment()])
    local = runtime(tmp_path)
    profile = parse_wechat_wallet_xlsx(source).metadata.account_masked
    stage(tmp_path, "expense", source)
    app = SyncRuntime({"archive": str(tmp_path), "isolated_db": str(local.db), "oauth_state": str(tmp_path),
                       "manual_cmb": [], "wechat_source": {"sender": SENDER, "profile": profile}})
    monkeypatch.setattr(gmail_sync, "refresh", lambda _: object())
    monkeypatch.setattr(gmail_sync, "AuthorizedSession", lambda _: nullcontext(object()))
    monkeypatch.setattr(gmail_sync, "collect", lambda *args, **kw: {
        args[2][0].value: {"parse_failed": 0, "missing_payload": 0, "latest_statement_date": None},
    })

    def failure(*args, **kwargs):
        raise RuntimeError

    monkeypatch.setattr(gmail_sync, "ingest_archive" if failed == "banks" else "ingest_wechat", failure)
    app.start("wallet-source-isolation", trigger="mcp")
    deadline = monotonic() + 6
    while app.status()["state"] == "RUNNING" and monotonic() < deadline:
        sleep(0.02)
    run = app.status()
    assert run["state"] == "PARTIAL"
    if failed == "banks":
        assert run["banks"][CMB.value]["state"] == run["banks"][CCB.value]["state"] == "FAILED"
        assert run["banks"][WECHAT.value]["import"]["inserted_raw"] == 1
    else:
        assert run["banks"][CMB.value]["state"] == "OK"
        assert run["banks"][WECHAT.value]["state"] == "FAILED"
        assert not run["notify"]
