from decimal import Decimal
import pytest

from backend.services.portfolio_history.native_installment_statement import parse_statement


def test_statement_pair_and_separate_estimate():
    html = """<div>E招贷账户 12月账单</div>
    <div>2026/11/13-2026/12/12 &yen; 23.00 &yen; 23.00 2027/01/01</div>
    <div>0101 1113 e招贷 本金 第10/12期 &yen;10.00 1234</div>
    <div>0101 1113 e招贷 分期利息 第10/12期 &yen;1.00 1234</div>
    <div>0201 1113 e招贷 本金 第9/12期 &yen;10.00 1234</div>
    <div>0201 1113 e招贷 分期利息 第9/12期 &yen;2.00 1234</div>"""
    result = parse_statement(html, suffix="1234")
    assert result["due_amount"] == Decimal("23.00")
    assert result["estimated_remaining_principal"] == Decimal("70.00")
    assert result["quality"] == "ESTIMATE"
    with pytest.raises(ValueError, match="TOTAL_UNVERIFIED"):
        parse_statement(html.replace("23.00", "22.00"), suffix="1234")
    with pytest.raises(ValueError, match="ACCOUNT"):
        parse_statement(html, suffix="9999")


def test_independent_mail_identity_rejects_ordinary_card_statement():
    from email.message import EmailMessage
    from backend.services.portfolio_history.native_installment_statement import parse_mail

    message = EmailMessage()
    message["From"] = "fixture@message.cmbchina.com"
    message["Subject"] = "招商银行信用卡账单"
    message["Authentication-Results"] = "mx.google.com; dmarc=pass dkim=pass header.from=cmbchina.com"
    message.set_content("fixture", subtype="html")
    with pytest.raises(ValueError, match="IDENTITY_UNVERIFIED"):
        parse_mail(message.as_bytes(), sender="fixture@message.cmbchina.com", suffix="1234")


def test_installment_poll_records_due_but_never_overwrites_registered_value(tmp_path):
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    from email.message import EmailMessage
    from base64 import urlsafe_b64encode
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from app.database import Base
    from app.models import Portfolio, WealthItem
    from app.manual_wealth_schema import DDL
    from backend.services.manual_wealth import _version
    from backend.services.wealth_service import registered_bank_identity
    from backend.services.portfolio_history.native_bank_binding import confirm_baseline, current_reference
    from backend.services.portfolio_history.native_installment_statement import poll_installment_archive

    bjt = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 18, 15, tzinfo=bjt)
    engine = create_engine("sqlite:///" + str(tmp_path / "installment.sqlite"))
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name="fixture"))
        db.add(WealthItem(id=14, portfolio_id=1, kind="LIABILITY", name="fixture", item_type="consumer_loan",
                          category="loan", currency="CNY", current_value=100, original_value=100,
                          value_as_of=date(2026, 12, 1)))
        db.commit()
    with Session(engine) as db:
        item = db.get(WealthItem, 14)
        identity, version = registered_bank_identity(item), _version(item)
    with Session(engine) as db:
        confirm_baseline(db, portfolio_id=1, item_id=14, expected_identity=identity, expected_version=version,
                         amount=Decimal("30"), confirmed_at=now, confirmation_ref="fixture", scope="LOAN_ESTIMATE")
    mail = EmailMessage()
    mail["From"] = "fixture@message.cmbchina.com"
    mail["Subject"] = "招商银行信用卡ｅ招贷账单"
    mail["Authentication-Results"] = "mx.google.com; dmarc=pass dkim=pass header.from=cmbchina.com"
    mail.set_content("<div>E招贷账户 12月账单</div>"
                     "<div>2026/11/13-2026/12/12 &yen; 11.00 &yen; 11.00 2027/01/01</div>"
                     "<div>0101 1113 e招贷 本金 第10/12期 &yen;10.00 1234</div>"
                     "<div>0101 1113 e招贷 分期利息 第10/12期 &yen;1.00 1234</div>", subtype="html")

    class Gmail:
        def get(self, path, **kwargs):
            if not path:
                return {"messages": [{"id": "fixture"}]}
            return dict(id="fixture", internalDate=str(int(now.timestamp()*1000)),
                        raw=urlsafe_b64encode(mail.as_bytes()).decode())

    config = dict(portfolio_id=1,item_id=14,sender="fixture@message.cmbchina.com",suffix="1234",
                  item_identity=identity,initial_period_end="2026-12-12")
    folder = tmp_path / "private"
    assert poll_installment_archive(Gmail(), engine, folder, config, now=now)["state"] == "OK"
    assert poll_installment_archive(Gmail(), engine, folder, config, now=now)["state"] == "RECENTLY_CHECKED"
    with Session(engine) as db:
        item = db.get(WealthItem,14)
        assert item.current_value == 100
        assert current_reference(db,item)["amount"] == Decimal("30")
        assert db.execute(text("SELECT count(*) FROM manual_wealth_receipts")).scalar() == 2
