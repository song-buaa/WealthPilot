from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.manual_wealth_schema import DDL
from app.models import Portfolio, WealthItem, WealthItemSnapshot
from backend.services import wealth_service
from backend.services.portfolio_history import hang_seng_cn as bank


@pytest.fixture
def wealth_db(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "fixture.db"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory.begin() as session:
        session.execute(text(DDL))
        session.add(Portfolio(id=1, name="synthetic portfolio"))
        session.add(WealthItem(id=20, portfolio_id=1, kind="ASSET", name="bank fixture",
                               item_type="bank_cash", category="cash_deposits", currency="CNY",
                               current_value=100, original_value=100, value_as_of=date(2025, 3, 18)))
        session.flush()
        identity = wealth_service.registered_bank_identity(session.get(WealthItem, 20))
    return factory, bank.Binding(portfolio_id=1, item_id=20, account_suffix="6789", currency="CNY",
                                 item_identity=identity, not_before="2025-03-18T00:00:00+08:00")


def fact(at="2025-03-19T19:05:02+08:00", balance="102.01", amount="2.01", suffix="6789"):
    return bank.SMSFact(account_suffix=suffix, currency="CNY", event_at=at,
                        amount=amount, balance_after=balance)


def apply(db, binding, event, h="a"):
    with db() as session:
        return bank.apply_sms(session, binding, event,
                              received_at=datetime.fromisoformat("2025-03-19T19:07:00+08:00"),
                              message_sha256=h * 64)


def test_direct_balance_and_durable_duplicate(wealth_db, monkeypatch):
    db, binding = wealth_db
    event = fact(balance="122.01")  # post-transaction balance is authoritative even after unseen movements
    receipt = apply(db, binding, event)
    replay = apply(db, binding, event, h="b")
    assert receipt["balance_updated"] and not receipt["replayed"]
    assert replay["audit_ref"] == receipt["audit_ref"] and replay["replayed"]
    with db() as session:
        item = session.get(WealthItem, 20)
        assert item.original_value == item.current_value == 122.01
        assert session.query(WealthItemSnapshot).count() == 1
        source = bank.last_applied(session, item)
        assert source["reported_post_balance"] == "122.01" and source["signed_amount"] == "2.01"
        assert source["principal_classification"] == "UNKNOWN"
        assert wealth_service.registered_bank_identity(item) == binding.item_identity
    monkeypatch.setattr(wealth_service, "get_session", db)
    status = wealth_service.get_item(1, 20)
    assert status["balance_quality"] == "BANK_SMS_REPORTED_BALANCE"
    with pytest.raises(ValueError, match="HANG_SENG_SMS_MANAGED"):
        wealth_service.update_item(1, 20, {"original_value": 95})
    with pytest.raises(ValueError, match="HANG_SENG_SMS_MANAGED"):
        wealth_service.delete_item(1, 20)


def test_late_fact_archives_without_rolling_back_last_good(wealth_db):
    db, binding = wealth_db
    apply(db, binding, fact())
    late = apply(db, binding, fact("2025-03-19T19:01:00+08:00", balance="92", amount="-8"), h="b")
    assert late["status"] == "RECORDED_LATE" and not late["balance_updated"]
    with db() as session:
        assert session.get(WealthItem, 20).original_value == 102.01
        assert session.query(WealthItemSnapshot).count() == 1
        assert session.execute(text("SELECT count(*) FROM manual_wealth_receipts")).scalar() == 2


def test_wrong_account_or_clock_rejected_and_atomic(wealth_db):
    db, binding = wealth_db
    with pytest.raises(ValueError, match="SMS_ACCOUNT_UNVERIFIED"):
        apply(db, binding, fact(suffix="9876"))
    with pytest.raises(ValueError, match="SMS_CLOCK_OUT_OF_SCOPE"):
        apply(db, binding, fact(at="2025-03-20T19:05:02+08:00"))
    with pytest.raises(ValueError, match="ACCOUNT_BINDING_UNVERIFIED"):
        apply(db, binding.model_copy(update={"portfolio_id": 3}), fact())
    apply(db, binding, fact())
    with pytest.raises(ValueError, match="SMS_SAME_TIME_CONFLICT"):
        apply(db, binding, fact(balance="105.01"))
    with db() as session:
        assert session.get(WealthItem, 20).original_value == 102.01
        assert session.query(WealthItemSnapshot).count() == 1


def test_statement_transaction_balance_reconciliation():
    from backend.services.portfolio_history.hang_seng_cn_statement import _component
    def line(label, incoming="", outgoing="", balance=""):
        return f"{label:<132}{incoming:>13}{'':21}{outgoing:>13}{'':26}{balance:>13}"
    lines = [
        line("18/03/2025 承上结余", balance="100.00"),
        line("19/03/2025", outgoing="32.00", balance="68.00"),
        line("20/03/2025", incoming="7.01", balance="75.01"),
        line("本期结余", balance="75.01"),
    ]
    start, record = _component("\n".join(lines), "fixture", "CNY", Decimal("75.01"))
    assert start == date(2025, 3, 18)
    assert [e["amount"] for e in record["rows"]] == [Decimal("-32"), Decimal("7.01")]
    with pytest.raises(ValueError, match="CLOSING_MISMATCH"):
        _component("\n".join(lines), "fixture", "CNY", Decimal("75"))


def test_gmail_relay_and_balance_receipt(wealth_db, tmp_path, monkeypatch):
    from base64 import urlsafe_b64encode
    from email.message import EmailMessage
    from sqlalchemy import create_engine
    from backend.services.portfolio_history import hang_seng_cn_gmail as relay

    db, binding = wealth_db
    binding = binding.model_copy(update={"account_suffix": "56789"})
    source = relay.Source(enabled=True, sender="fixture@outlook.com", discover_after_ms=1742370000000,
                         templates=[dict(
                             literal="【恒生测试】尾号为 {suffix} 账户于 {occurred} 入账 人民币 {amount} ，余额 {balance} 。",
                             time_format="%Y-%m-%d %H:%M", direction="IN", binding=binding.model_dump())])
    mail = EmailMessage()
    mail["From"] = "Fixture <fixture@outlook.com>"
    mail["Subject"] = relay.SUBJECT
    mail["Authentication-Results"] = "mx.google.com; spf=pass smtp.mailfrom=fixture@outlook.com; dmarc=pass header.from=outlook.com"
    mail.set_content("【恒生测试】尾号为 56789 账户于 2025-03-19 19:05 入账 人民币 2.01 ，余额 122.01 。")
    raw = mail.as_bytes()
    now = int(datetime.fromisoformat("2025-03-19T19:10:00+08:00").timestamp() * 1000)
    assert relay.parse_relay(raw, source)[1].balance_after == Decimal("122.01")
    with pytest.raises(ValueError, match="AUTH_UNVERIFIED"):
        relay.parse_relay(raw.replace(b"dmarc=pass", b"dmarc=fail"), source)
    with pytest.raises(ValueError, match="IDENTITY_UNVERIFIED"):
        relay.parse_relay(raw.replace(b"fixture@outlook.com", b"other@outlook.com"), source)
    changed = mail.get_content().replace("56789", "abcdef")
    mail.set_content(changed)
    with pytest.raises(ValueError, match="TEMPLATE_UNVERIFIED"):
        relay.parse_relay(mail.as_bytes(), source)
    db_engine = db.kw["bind"]

    class GmailFixture:
        messages_fetched = 0

        def get(self, path, **params):
            if not path:
                assert f'from:{source.sender} subject:"{relay.SUBJECT}"' in params["q"]
                return {"messages": [{"id": "test-id"}]}
            self.messages_fetched += 1
            return {"id": "test-id", "internalDate": str(now - 240000),
                    "raw": urlsafe_b64encode(raw).decode()}

    monkeypatch.setattr(relay, "verify", lambda *_: {"portfolio_id": 1})
    # Reuse the isolated test engine instead of the production connection factory.
    monkeypatch.setattr(relay, "create_engine", lambda *_, **__: create_engine(str(db_engine.url)))
    gmail = GmailFixture()
    first = relay.poll_hang_seng(gmail, tmp_path, None, None, source, now)
    second = relay.poll_hang_seng(gmail, tmp_path, None, None, source, now + 300000)
    assert first["applied"] == second["replayed"] == gmail.messages_fetched == 1
    with db() as session:
        item = session.get(WealthItem, 20)
        receipt = bank.last_applied(session, item)
        assert item.original_value == 122.01
        assert receipt["bank_event_at"] != receipt["gmail"]["received_at"] != receipt["recorded_at"]
        assert session.query(WealthItemSnapshot).count() == 1


def test_statement_confirmed_archive_and_later_sms(wealth_db, tmp_path, monkeypatch):
    import hashlib
    import json

    from backend.services.portfolio_history import hang_seng_cn_statement_update as update
    from backend.services.portfolio_history.hsbc_balance import Statement

    db, binding = wealth_db
    archive = tmp_path / "private-archive"
    config = tmp_path / "statement.json"
    config.write_text(json.dumps({"archive": str(archive), "accounts": [{
        "account": "111-222678-900", "binding": binding.model_copy(update={"account_suffix": "8900"}).model_dump()}]}))
    config.chmod(0o600)
    monkeypatch.setenv(update.CONFIG_ENV, str(config))
    monkeypatch.setattr(update, "_pending", {})
    now = datetime.fromisoformat("2025-03-19T19:07:00+08:00")
    pdf = b"%PDF-synthetic fixture"
    parsed = Statement(period_start="2025-03-01", statement_date="2025-03-18", components=[{
        "ref": "wealth-20", "currency": "CNY", "kind": "SAVINGS", "opening": "95",
        "closing": "95", "rows": [],
    }])
    monkeypatch.setattr(update, "parse_hang_seng_statement", lambda raw, refs: parsed)
    apply(db, binding, fact())
    with db() as session:
        p = update.preview_statement(session, 1, pdf, now=now)
        assert p["balances"][0]["amount"] == "102.01"
        assert p["balances"][0]["statement_balance"] == "95"
        assert session.query(WealthItemSnapshot).count() == 1
        assert not archive.exists()
    args = [p["preview_token"], p["fingerprint"], p["required_confirmation"]]
    with db() as session, pytest.raises(ValueError, match="CONFIRMATION_REQUIRED"):
        update.commit_statement(session, 1, *args[:2], "确认", now=now)
    with db() as session, pytest.raises(ValueError, match="CONTENT_CHANGED"):
        update.commit_statement(session, 2, *args, now=now)
    with db() as session:
        result = update.commit_statement(session, 1, *args, now=now)
        assert not result["replayed"]
    monkeypatch.setattr(update, "_pending", {})
    with db() as session:
        assert update.commit_statement(session, 1, *args, now=now)["replayed"]
        assert session.get(WealthItem, 20).original_value == 102.01
        assert session.query(WealthItemSnapshot).count() == 1
    assert (archive / (hashlib.sha256(pdf).hexdigest() + ".pdf")).read_bytes() == pdf
    older_notice = apply(db, binding, fact("2025-03-18T23:59:59+08:00", balance="1"))
    assert older_notice["status"] == "RECORDED_LATE"


def test_statement_baseline_rejects_same_day_notice(wealth_db, tmp_path, monkeypatch):
    import json

    from backend.services.portfolio_history import hang_seng_cn_statement_update as update
    from backend.services.portfolio_history.hsbc_balance import Statement

    db, binding = wealth_db
    config = tmp_path / "statement.json"
    config.write_text(json.dumps({"archive": str(tmp_path / "archive"), "accounts": [{
        "account": "111-222678-900", "binding": binding.model_copy(update={"account_suffix": "8900"}).model_dump()}]}))
    config.chmod(0o600)
    monkeypatch.setenv(update.CONFIG_ENV, str(config))
    monkeypatch.setattr(update, "_pending", {})
    now = datetime.fromisoformat("2025-03-19T19:07:00+08:00")
    parsed = Statement(period_start="2025-03-01", statement_date="2025-03-18", components=[{
        "ref": "wealth-20", "currency": "CNY", "kind": "SAVINGS", "opening": "95",
        "closing": "95", "rows": [],
    }])
    monkeypatch.setattr(update, "parse_hang_seng_statement", lambda raw, refs: parsed)
    with db() as session:
        p = update.preview_statement(session, 1, b"%PDF-baseline fixture", now=now)
    with db() as session:
        update.commit_statement(session, 1, p["preview_token"], p["fingerprint"],
                                p["required_confirmation"], now=now)
    late = apply(db, binding, fact("2025-03-18T22:00:00+08:00", balance="1"))
    assert late["status"] == "RECORDED_LATE"
    with db() as session:
        item = session.get(WealthItem, 20)
        assert item.original_value == item.current_value == 95
        assert bank.managed(session, item)
    assert apply(db, binding, fact())["status"] == "APPLIED"


def test_statement_overlap_requires_unique_same_day_balance_evidence(wealth_db):
    from backend.services.portfolio_history import hang_seng_cn_statement_update as update
    from backend.services.portfolio_history.hsbc_balance import Statement

    db, binding = wealth_db
    apply(db, binding, fact(balance="102.01"))
    conf = update.Config(archive="/unused", accounts=[update.Account(account="111-111678-900", binding=binding)])
    now = datetime.fromisoformat("2025-03-19T20:00:00+08:00")
    component = dict(ref="wealth-20", currency="CNY", kind="SAVINGS", opening="100", closing="110", rows=[
        dict(date="2025-03-19", amount="2.01", balance="102.01"),
        dict(date="2025-03-19", amount="7.99", balance="110"),
    ])
    statement = Statement(period_start="2025-03-01", statement_date="2025-03-19", components=[component])
    with db() as session:
        result = update._build(session, conf, statement, now)
        assert result[0]["matched_notices"] == 1 and result[0]["amount"] == "110"
    unconfirmed = Statement(period_start="2025-03-01", statement_date="2025-03-19",
                            components=[dict(component, rows=[dict(date="2025-03-19", amount="10", balance="110")])])
    with db() as session, pytest.raises(ValueError, match="SAME_DAY_BALANCE_UNVERIFIED"):
        update._build(session, conf, unconfirmed, now)


def test_shared_poll_preserves_hsbc_and_isolates_hang_seng_failure(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from backend.services.consumption import gmail_sync
    from backend.services.portfolio_history import hang_seng_cn_gmail as relay

    runtime = object.__new__(gmail_sync.SyncRuntime)
    runtime.archive = tmp_path
    runtime.contract = "test-contract"
    runtime.db = tmp_path / "database"
    runtime.oauth = tmp_path / "oauth"
    runtime.cron = True
    calls = []

    def hsbc():
        calls.append("hsbc")
        return {"state": "OK"}

    monkeypatch.setattr(runtime, "poll_hsbc", hsbc)
    assert runtime.poll_bank_notifications() == {"state": "OK"}
    runtime.hang_seng_source = dict(enabled=True, sender="fixture@outlook.com", discover_after_ms=1742370000000,
                                    templates=[dict(
                                        literal="【恒生测试】尾号为 {suffix} 账户于 {occurred} 入账 {amount} ，余额 {balance} 。",
                                        time_format="%Y-%m-%d %H:%M", direction="IN", binding=dict(
                                            portfolio_id=1, item_id=20, account_suffix="56789", currency="CNY",
                                            item_identity="a"*64, not_before="2025-03-18T00:00:00+08:00"))])
    monkeypatch.setattr(gmail_sync, "refresh", lambda _: "fixture")
    monkeypatch.setattr(gmail_sync, "AuthorizedSession", lambda _: nullcontext(None))

    def failed(*_):
        calls.append("hang_seng")
        raise OSError("private context must not leak")

    monkeypatch.setattr(relay, "poll_hang_seng", failed)
    assert runtime.poll_bank_notifications() == {
        "hsbc": {"state": "OK"}, "hang_seng_cn": {"state": "PARTIAL", "error": "TRANSPORT_OR_IO_ERROR"}}
    assert calls == ["hsbc", "hsbc", "hang_seng"]


def test_retired_sms_route_is_absent():
    from backend.api.hang_seng_cn import router

    assert {r.path for r in router.routes} == {
        "/hang-seng-cn/statement/preview", "/hang-seng-cn/statement/commit"}
