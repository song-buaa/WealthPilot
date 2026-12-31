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


def test_cmb_debit_nested_remark_and_missing_balance_preserve_strict_shape():
    prefix = "【招商银行】您账户1234于12月18日08:41银联扣款人民币2.00元"
    def parse(body, ref="one"):
        return parse_cmb_cash(body, when(18), ref, "cash", "1234")

    ordinary = parse(prefix + "，余额18.85元（银联在线支付）")
    nested = parse(prefix + "，余额18.85元（银联在线支付，银联转账（测试（渠道））-用户）")
    no_balance = parse(prefix + "（银联在线支付，银联转账（测试）-用户）      ", "two")
    assert ordinary == nested
    assert nested.amount == Decimal("2") and nested.balance_after == Decimal("18.85")
    assert no_balance.kind == "EXTERNAL_OUT" and no_balance.balance_after is None
    for malformed in (prefix + "（外层（内层）", prefix + "（外层）无关（另一个）",
                      prefix + "（备注）额外通知", prefix + "（备注（）",
                      prefix.replace("1234", "9999") + "（备注）"):
        assert parse(malformed) is None

    second = parse(prefix.replace("2.00元", "10.00元") + "（银联在线支付，银联转账（测试））", "three")
    result = project_amount(Decimal("100"), when(17), [nested, second, nested], liability=False)
    assert result["amount"] == Decimal("88") and result["applied"] == ["one", "three"]
    assert project_amount(Decimal("100"), when(18, 15, 12), [nested, second], liability=False)["amount"] == Decimal("100")


def test_cmb_explicit_incoming_templates_and_undated_redemption():
    prefix = "【招商银行】您账户1234于12月18日12:35"
    for message, balance in (("入账款项，人民币8.00。", None),
                             ("入账工资，人民币8.00。", None),
                             ("发生三方存管/保证金转银行活期人民币8.00，余额9.00", Decimal("9"))):
        notice = parse_cmb_cash(prefix + message, when(18, 13), "in", "cash", "1234")
        assert notice.kind == "EXTERNAL_IN" and notice.amount == Decimal("8")
        assert notice.balance_after == balance
    # An undated product credit is evidence of a credit, but cannot be placed
    # safely before or after a confirmed intraday balance boundary.
    redemption = "【招商银行】到账通知：季季宝|测试产品赎回金额1.08元已划入您尾号为1234的账户，活期余额19.81元。"
    assert parse_cmb_cash(redemption, when(18), "redemption", "cash", "1234") is None
    partial_payment = "【招商银行】您账户1234关联个人信用卡未足额扣款，应扣人民币60.00，实扣30.00。剩余部分请自行还款。"
    assert parse_cmb_cash(partial_payment, when(18), "payment", "cash", "1234") is None


def test_nanjing_explicit_dated_draw_alternate_template():
    from backend.services.portfolio_history.native_bank_notices import parse_loan_notice
    raw = "【南京银行】尊敬的测试客户，您的(个人额度贷款)贷款，金额10000.00，于2026-11-25发放成功。首次还款日为20261220。提请您注意。详情请询客服95302。"
    notice = parse_loan_notice(raw, when(18), "draw", "loan", bank="NJ", card="1234")
    assert notice.kind == "DRAW" and notice.amount == Decimal("10000")
    assert notice.business_at.date().isoformat() == "2026-11-25" and notice.time_precision == "DATE"
    assert project_amount(Decimal("130000"), when(18, 15, 20), [notice], liability=True)["amount"] == Decimal("130000")


def test_cmb_dated_realtime_credit_reconciles_with_later_sweep_without_fabricating_clock():
    from dataclasses import replace

    def credit(amount, balance, observed, ref, *, suffix="1234", day=18):
        return parse_cmb_cash(
            f"【招商银行】您账户{suffix}于12月{day}日他行实时转入人民币{amount}，余额{balance}，付方测试",
            observed, ref, "cash", "1234",
        )

    boundary = when(18, 15, 0)
    first = credit("6.00", "6.00", when(18, 21, 1), "a")
    second = credit("4.00", "10.00", when(18, 21, 2), "b")
    third = credit("4.00", "14.00", when(18, 21, 3), "c")
    sweep = parse_cmb_cash("【招商银行】您尾号1234的账户于12月18日发起朝朝宝转入，交易金额：人民币14元。",
                           when(18, 21, 5), "s", "cash", "1234")
    sweep = replace(sweep, observed_at=when(18, 21, 5))
    earlier = credit("8.00", "8.00", when(18, 12), "previous")
    assert first.kind == "EXTERNAL_IN" and first.time_precision == "DATE_REALTIME"
    assert first.business_at == when(18, 0) and first.observed_at == when(18, 21, 1)
    assert credit("6.00", "6.00", when(18, 21, 1), "wrong", suffix="9999") is None
    notices = [earlier, first, second, third, sweep, second]
    result = project_amount(Decimal("100"), boundary, notices, liability=False)
    assert result["amount"] == Decimal("114") and result["quality"] == "ESTIMATE"
    assert result["applied"] == ["a", "b", "c"]
    for ambiguous in (
        [first, second, third],  # no later sweep
        [first, replace(second, balance_after=Decimal("11")), third, sweep],
        [first, second, third, replace(sweep, observed_at=when(18, 12))],
        [first, second, replace(third, observed_at=when(19, 0)), sweep],
    ):
        result = project_amount(Decimal("100"), boundary, ambiguous, liability=False)
        assert result["amount"] == Decimal("100") and result["pending"]
    # A whole earlier business day remains included even with a late delivery.
    delayed = credit("6.00", "6.00", when(18, 21, 1), "old", day=17)
    assert project_amount(Decimal("100"), boundary, [delayed], liability=False)["amount"] == 100
    # Later dates need no intraday boundary bridge.
    later = credit("6.00", "6.00", when(19, 21, 1), "next", day=19)
    assert project_amount(Decimal("100"), boundary, [later, later], liability=False)["amount"] == 106


def test_cmb_new_cash_templates_and_replay():
    prefix = "【招商银行】您账户1234于12月19日15:56"
    cases = (
        ("银联扣款人民币20.00元，余额0.00元（银联在线支付，银联转账（测试））", "EXTERNAL_OUT", "20", "0"),
        ("银联退款人民币20.00元，余额20.00元（银联在线支付冲正，银联转账（测试））", "EXTERNAL_IN", "20", "20"),
        ("银联入账人民币7.00元，余额27.00元（测试）", "EXTERNAL_IN", "7", "27"),
        ("银联入账人民币7.00元，余额34.00元（测试）", "EXTERNAL_IN", "7", "34"),
        ("入账3.00元，余额37.00元（测试/余额宝提现）", "EXTERNAL_IN", "3", "37"),
        ("在支付宝-测试快捷支付11.00元，余额26.00", "EXTERNAL_OUT", "11", "26"),
    )
    facts = []
    for i, (body, kind, amount, balance) in enumerate(cases):
        fact = parse_cmb_cash(prefix + body, when(19, 16), str(i), "cash", "1234")
        assert (fact.kind, fact.amount, fact.balance_after) == (kind, Decimal(amount), Decimal(balance))
        assert fact.business_at == when(19, 15, 56)
        facts.append(fact)
    internal = parse_cmb_cash("【招商银行】您尾号1234的账户于12月19日发起朝朝宝转入，交易金额：人民币26元。",
                              when(19, 16), "internal", "cash", "1234")
    result = project_amount(Decimal("100"), when(18), facts + facts + [internal], liability=False)
    assert result["amount"] == Decimal("106") and len(result["applied"]) == 6
    assert project_amount(Decimal("100"), when(19, 16), facts, liability=False)["amount"] == 100


def test_cmb_new_cash_templates_reject_unbound_or_incomplete_messages():
    prefix = "【招商银行】您账户1234于12月19日15:56"
    for body in (
        "银联退款人民币20.00元（银联在线支付冲正）",
        "银联入账人民币20.00元，余额20.00元（备注（不完整）",
        "银联入账人民币20.00元，余额20.00元（备注）额外通知",
        "入账20.00元，余额20.00元（测试/未知理财）",
        "在支付宝-测试快捷支付失败20.00元，余额20.00",
        "在支付宝-测试快捷支付20.00元，余额20.00其他",
    ):
        assert parse_cmb_cash(prefix + body, when(19, 16), "a", "cash", "1234") is None
    assert parse_cmb_cash(prefix.replace("1234", "9999") + "银联入账人民币20.00元，余额20.00元（测试）",
                          when(19, 16), "a", "cash", "1234") is None


def test_cmb_verified_wechat_and_insurer_cash_debit_only():
    wechat = "【招商银行】您账户1234于12月20日18:26在财付通-微信支付-扫二维码付款快捷支付8.00元，余额0.00"
    insurer = "【招商银行】您账户1234于2026年12月21日16:41:47扣款人民币50.00，商户：太平人寿保险有限公司，余额人民币0.00。"
    a = parse_cmb_cash(wechat, when(20, 19), "w", "cash", "1234")
    b = parse_cmb_cash(insurer, when(21, 17), "i", "cash", "1234")
    assert a.kind == b.kind == "EXTERNAL_OUT"
    assert b.business_at.second == 47 and b.balance_after == 0
    assert project_amount(Decimal("2000"), when(19), [a, b, a, b], liability=False)["amount"] == 1942
    for malformed in (insurer.replace("扣款", "预计扣款"), insurer.replace("扣款", "扣款失败"),
                      insurer.replace("太平人寿保险有限公司", "其他保险公司"),
                      insurer.replace("1234", "9999"), insurer.replace("2026", "2027")):
        assert parse_cmb_cash(malformed, when(21, 17), "x", "cash", "1234") is None


def test_cmb_remittance_only_counts_the_debited_leg_after_the_confirmed_basis():
    body = "【招商银行】您账户1234于12月18日08:31转账汇款人民币27.55，余额0.00，收款人：测试甲，请以收款人实际入账为准"
    def parse(value):
        return parse_cmb_cash(value, when(18), "source", "cash", "1234")

    fact = parse(body)
    assert fact.business_at == when(18, 8, 31) and fact.balance_after == 0
    assert fact.kind == "EXTERNAL_OUT" and fact.amount == Decimal("27.55")
    redemption = Notice("INTERNAL", fact.amount, when(18, 8, 30), "fund", "cash")
    for cutoff, total in [(when(17), "72.45"), (when(18), "100")]:
        result = project_amount(Decimal("100"), cutoff, [fact, redemption, fact], liability=False)
        assert result["amount"] == Decimal(total)
    for before, after in [("1234", "4321"), ("余额0.00，", ""), ("测试甲", ""),
                          ("08:31", "15:10"), ("27.55", "0"), ("转账汇款", "预约转账汇款")]:
        assert parse(body.replace(before, after)) is None
    assert parse(body + "，已撤销") is None
