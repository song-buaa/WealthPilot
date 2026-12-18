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
