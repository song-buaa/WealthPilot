from decimal import Decimal
from email.message import EmailMessage

from backend.services.consumption.wise_notice import parse_observation


def mail(subject, body, sender="noreply@wise.com"):
    message = EmailMessage()
    message["From"] = sender
    message["Subject"] = subject
    message.set_content("<p>" + body + "</p>", subtype="html")
    return message.as_bytes()


def test_received_credit_uses_business_id_without_mail_channel():
    subject = "已收到来自 示例 的汇款"
    facts = "款项已存入您的账户，可供您随时使用。 已收到的金额： 12.34 EUR 汇款编号： #12345678"
    first = parse_observation(mail(subject, facts))
    second = parse_observation(mail(subject, facts + " 其他邮件页脚"))
    assert first.credited_amount == Decimal("12.34")
    assert first == second and first.business_key(verified_account_ref="account")
    assert first.business_key(verified_account_ref=None) is None
    assert first.business_key(verified_account_ref="account") != first.business_key(verified_account_ref="other")
    assert parse_observation(mail(subject, facts, "noreply@wise.com.example")) is None


def test_delivery_subject_does_not_override_body_and_fee_stays_separate():
    facts = "1,234.30 HKD 现已存入您的账户。 金额： 1,235 HKD Wise 手续费： 0.70 HKD 汇款编号： #12345678"
    event = parse_observation(mail("汇款已发送(#12345678)", facts))
    assert event.credited_amount == Decimal("1234.30")
    assert event.stated_amount == Decimal("1235") and event.fee_amount == Decimal("0.70")
    assert event.quality == "OBSERVATION_ONLY"
    assert parse_observation(mail("汇款已发送(#99999999)", facts)) is None
    assert parse_observation(mail("汇款已发送(#12345678)", facts.replace("现已存入您的账户", "正在处理"))) is None


def test_top_up_without_id_keeps_duplicate_risk_explicit():
    subject = "资金已充入您的账户"
    event = parse_observation(mail(subject, "您已向您的账户充入 1,200 HKD。 现在您可以使用这笔金额进行交易。"))
    assert event.template == "TOP_UP_ZH" and event.credited_amount == Decimal("1200")
    assert event.business_key(verified_account_ref="account") is None
    english = parse_observation(mail("Money added to your account",
                                    "You added 12 HKD to your account. And it’s ready to be used."))
    assert english.template == "TOP_UP_EN"
