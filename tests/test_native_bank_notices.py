from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from backend.services.portfolio_history.native_bank_notices import Notice, parse_ccb_draw, parse_cmb_cash, project_amount

BJT = ZoneInfo("Asia/Shanghai")


def when(day, hour=10, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=BJT)


def test_combined_cash_internal_transfer_and_external_payment():
    transfer = parse_cmb_cash("【招商银行】您尾号1234的账户于12月18日发起朝朝宝转入，交易金额：人民币8.85元。",
                              when(18), "a", "cash", "1234")
    payment = parse_cmb_cash("【招商银行】您账户1234于12月18日08:51实时转至他行人民币20.00，余额0.00，收款人测试",
                             when(18), "b", "cash", "1234")
    replay = project_amount(Decimal("100"), when(17), [transfer, payment, payment], liability=False)
    assert replay["amount"] == Decimal("80") and replay["applied"] == ["b"]
    assert payment.balance_after == 0
    assert parse_cmb_cash("【招商银行】您账户9999于12月18日08:51实时转至他行人民币20.00，余额0.00，收款人测试",
                          when(18), "c", "cash", "1234") is None


def test_ccb_without_marketing_name_and_ambiguous_boundary():
    draw = parse_ccb_draw("【建设银行】测试您好，您尾号1234的贷款于12月18日在手机银行支用700.0元，到期日为2027年02月17日，即日计息，贷款资金不可用于股票。", when(18), "d", "loan", "1234")
    assert draw.kind == "DRAW" and draw.amount == Decimal("700")
    assert project_amount(Decimal("300"), when(18), [draw], liability=True)["pending"] == ["d"]
    assert project_amount(Decimal("300"), when(17), [draw], liability=True)["amount"] == Decimal("1000")


def test_loan_repayment_total_never_reduces_principal_distinct_same_minute():
    total = Notice("REPAYMENT_TOTAL", Decimal("50"), when(18), "a", "loan")
    principal = Notice("REPAYMENT_PRINCIPAL", Decimal("10"), when(18), "b", "loan")
    second = Notice("REPAYMENT_PRINCIPAL", Decimal("10"), when(18), "c", "loan")
    result = project_amount(Decimal("100"), when(17), [total, principal, second, principal], liability=True)
    assert result["amount"] == Decimal("80") and result["pending"] == ["a"]


def test_explicit_loan_contract_and_reminder_vs_paid():
    from backend.services.portfolio_history.native_bank_notices import parse_loan_notice
    reminder = "【中国农业银行】您的贷款（还款账号尾号1234，贷款合约号尾号5678）还款日为2026年12月20日，应还金额42.50元，请确保足额。"
    paid = "【中国农业银行】您的贷款（还款账号尾号1234，贷款合约号尾号5678）于2026年12月21日偿还42.5元。"
    args = dict(bank="ABC", contract="5678", card="1234")
    due = parse_loan_notice(reminder, when(18), "a", "loan", **args)
    result = parse_loan_notice(paid, when(22), "b", "loan", **args)
    assert due.kind == "DUE" and result.kind == "REPAYMENT_TOTAL"
    assert parse_loan_notice(paid, when(22), "b", "loan", **dict(args, contract="4321")) is None
    assert project_amount(Decimal("1000"), when(17), [due, result], liability=True)["amount"] == Decimal("1000")


def test_credit_observation_excludes_loan_and_never_claims_posting():
    from backend.services.portfolio_history.native_bank_notices import observe_credit_card
    options = dict(bank_marker="【招商银行】", suffix="1234")
    assert observe_credit_card("【招商银行】您尾号1234信用卡消费人民币500元。", **options) == {
        "observation_kind": "TRANSACTION_CANDIDATE", "posting_status": "UNVERIFIED"}
    assert observe_credit_card("【招商银行】您尾号1234信用卡e招贷还款。", **options) is None
    ccb = dict(bank_marker="【建设银行】", suffix="1234")
    assert observe_credit_card("【建设银行】您尾号1234的龙卡信用卡12月18日消费100元。", **ccb)["observation_kind"] == "TRANSACTION_CANDIDATE"
    assert observe_credit_card("【建设银行】您尾号1234龙卡信用卡12月18日消费500元。", **ccb)["posting_status"] == "UNVERIFIED"


def test_nanjing_cash_repayment_and_xiaoshan_interest_are_not_principal():
    from backend.services.portfolio_history.native_bank_notices import parse_loan_notice
    cash = parse_loan_notice("【南京银行】您尾号1234的账号于2026年12月10日18时21分支出10012.50元，余额10991.50元，对方户名：测试，摘要：归还贷款",
                             when(10, 18, 22), "a", "loan", bank="NJ", card="1234")
    expected = parse_loan_notice("【浙江农信】萧山农商银行温馨提醒：尊敬的测试，您的借款合同5678本期应付利息预计为475.00元(实际金额以系统扣收为准)，本月预计因使用利率优惠券共为您减免利息金额为221.67元，请于12月20日当天17:00前在尾号为1234的账户中存入足额资金；请注意。", when(13), "b", "loan", bank="XSRC", contract="5678", card="1234")
    assert cash.kind == "REPAYMENT_TOTAL" and cash.balance_after == Decimal("10991.50")
    assert expected.kind == "EXPECTED_INTEREST" and expected.amount == Decimal("475")
    assert project_amount(Decimal("100"), when(1), [cash, expected], liability=True)["amount"] == Decimal("100")
