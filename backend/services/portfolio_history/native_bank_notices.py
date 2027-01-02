"""Normalize explicitly bound bank messages for event-driven wealth maintenance."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import re
from typing import Literal

Kind = Literal["EXTERNAL_IN", "EXTERNAL_OUT", "INTERNAL", "DRAW", "REPAYMENT_TOTAL",
               "REPAYMENT_PRINCIPAL", "DUE", "EXPECTED_INTEREST", "FAILED", "OBSERVATION", "CARD_CHARGE", "CARD_PAYMENT"]
_MONEY = r"([0-9]+(?:\.[0-9]{1,2})?)"


@dataclass(frozen=True)
class Notice:
    kind: Kind
    amount: Decimal
    business_at: datetime
    source_ref: str
    account_ref: str
    balance_after: Decimal | None = None
    time_precision: Literal["MINUTE", "DATE", "DATE_REALTIME"] = "MINUTE"
    observed_at: datetime | None = None
    obligation_ref: str | None = None


def _day_clock(month, day, hour, minute, received):
    value = received.replace(month=int(month), day=int(day), hour=int(hour), minute=int(minute),
                             second=0, microsecond=0)
    if value.date() > received.date():
        raise ValueError("NOTICE_BUSINESS_YEAR_UNVERIFIED")
    return value


def cmb_payment(body, suffix):
    if not re.fullmatch(r"[0-9]{4}", suffix):
        return None
    return re.fullmatch(
        rf"【招商银行】您账户{suffix}于([0-9]{{2}})月([0-9]{{2}})日([0-9]{{2}}):([0-9]{{2}})"
        rf"向尾号为([0-9]{{4}})的信用卡还款人民币{_MONEY}元，余额{_MONEY}元。", body)


def parse_cmb_purchase(body, received, source_ref, account_ref, suffix):
    # The issuing-bank authorization is only a provisional outstanding amount.
    if not re.fullmatch(r"[0-9]{4}", suffix) or received.utcoffset() is None:
        return None
    m = re.fullmatch(
        rf"【招商银行】您尾号{suffix}的招行信用卡(\d{{2}})月(\d{{2}})日(\d{{2}}):(\d{{2}})"
        rf"消费{_MONEY}人民币。(?:★本提醒服务由用卡安全增值服务专属提供★)?", body)
    if not m:
        return None
    at = _day_clock(*m.groups()[:4], received)
    if at > received or Decimal(m[5]) <= 0:
        return None
    return Notice("CARD_CHARGE", Decimal(m[5]), at, source_ref, account_ref)


def parse_cmb_cash(body, received, source_ref, account_ref, suffix):
    """Only explicit CMB cash notices qualify; product instructions stay observations."""
    if not body.startswith("【招商银行】") or received.utcoffset() is None:
        return None
    account = re.escape(suffix)
    prefix = rf"【招商银行】您账户{account}于(\d{{2}})月(\d{{2}})日(\d{{2}}):(\d{{2}})"
    # One outgoing leg even if the destination card is not bound.
    if m := cmb_payment(body, suffix):
        at = _day_clock(*m.groups()[:4], received)
        if at > received or Decimal(m[6]) <= 0:
            return None
        return Notice("EXTERNAL_OUT", Decimal(m[6]), at, source_ref, account_ref, Decimal(m[7]))
    # A named insurer debit is cash evidence only. The bank notice does not
    # identify an individual policy, so it cannot establish premium ownership.
    insurance = (rf"【招商银行】您账户{account}于(\d{{4}})年(\d{{2}})月(\d{{2}})日"
                 rf"(\d{{2}}):(\d{{2}}):(\d{{2}})扣款人民币{_MONEY}，商户：太平人寿保险有限公司，余额人民币{_MONEY}。")
    if m := re.fullmatch(insurance, body):
        at = datetime(*map(int, m.groups()[:6]), tzinfo=received.tzinfo)
        if at > received or Decimal(m[7]) <= 0:
            return None
        return Notice("EXTERNAL_OUT", Decimal(m[7]), at, source_ref, account_ref, Decimal(m[8]))
    # A completed payer debit is one cash leg. The beneficiary's receipt,
    # purpose and any automatic redemption require independent evidence.
    transfer = (rf"转账汇款人民币{_MONEY}，余额{_MONEY}，收款人：[^，。；：\r\n]{{1,64}}，"
                r"请以收款人实际入账为准")
    if m := re.fullmatch(prefix + transfer, body):
        at = _day_clock(*m.groups()[:4], received)
        if at > received or Decimal(m[5]) <= 0:
            return None
        return Notice("EXTERNAL_OUT", Decimal(m[5]), at, source_ref, account_ref, Decimal(m[6]))
    # The balance is optional in older debit messages. A merchant remark may
    # contain nested full-width parentheses, but must still be one balanced
    # outer remark without unrelated trailing text.
    unionpay = rf"(银联扣款|银联退款|银联入账)人民币{_MONEY}元(?:，余额{_MONEY}元)?（(.+)）[ \t\u3000]*"
    if m := re.fullmatch(prefix + unionpay, body):
        kind = "EXTERNAL_OUT" if m[5] == "银联扣款" else "EXTERNAL_IN"
        if kind == "EXTERNAL_IN" and (m[7] is None or Decimal(m[6]) <= 0):
            return None
        depth = 0
        for character in m[8]:
            if character == "（":
                depth += 1
            elif character == "）":
                depth -= 1
                if depth < 0:
                    return None
        if depth:
            return None
        return Notice(kind, Decimal(m[6]), _day_clock(*m.groups()[:4], received),
                      source_ref, account_ref, Decimal(m[7]) if m[7] is not None else None)
    for event, kind in (
        (rf"入账{_MONEY}元，余额{_MONEY}元（[^，。/（）]+/余额宝提现）", "EXTERNAL_IN"),
        (rf"在(?:支付宝-|财付通-微信支付-)[^，。\r\n]+快捷支付{_MONEY}元，余额{_MONEY}", "EXTERNAL_OUT"),
        (rf"实时转至他行人民币{_MONEY}，余额{_MONEY}，收款人[^，。]+", "EXTERNAL_OUT"),
        (rf"收款{_MONEY}元，余额{_MONEY}，备注：.+", "EXTERNAL_IN"),
        (rf"入账(?:款项|工资)，人民币{_MONEY}(?:，余额人民币{_MONEY})?。?", "EXTERNAL_IN"),
        (rf"发生三方存管/保证金转银行活期人民币{_MONEY}，余额{_MONEY}", "EXTERNAL_IN"),
    ):
        if not (m := re.fullmatch(prefix + event, body)):
            continue
        return Notice(kind, Decimal(m[5]), _day_clock(*m.groups()[:4], received),
                      source_ref, account_ref, Decimal(m[6]) if m[6] is not None else None)
    # This template provides a business date and an explicit real-time credit,
    # but no transaction minute. Retain the separate SMS observation clock.
    if m := re.fullmatch(
        rf"【招商银行】您账户{account}于(\d{{2}})月(\d{{2}})日他行实时转入人民币{_MONEY}，余额{_MONEY}，付方[^，。]+",
        body,
    ):
        return Notice("EXTERNAL_IN", Decimal(m[3]), _day_clock(m[1], m[2], 0, 0, received),
                      source_ref, account_ref, Decimal(m[4]), time_precision="DATE_REALTIME",
                      observed_at=received)
    if (m := re.fullmatch(rf"【招商银行】您尾号{account}的账户于(\d{{2}})月(\d{{2}})日发起朝朝宝(?:转入|转出)，交易金额：人民币{_MONEY}元。", body)):
        # The notice gives a date only. Neither a pending instruction nor an
        # eventual internal transfer changes the combined cash asset.
        return Notice("INTERNAL", Decimal(m[3]), _day_clock(m[1], m[2], 0, 0, received),
                      source_ref, account_ref, time_precision="DATE")
    return None


def parse_ccb_draw(body, received, source_ref, account_ref, suffix):
    """A CCB draw need not contain the marketing name of the loan."""
    if received.utcoffset() is None:
        return None
    m = re.fullmatch(
        rf"【建设银行】[^，]+，您尾号{re.escape(suffix)}的贷款于(\d{{2}})月(\d{{2}})日在手机银行支用{_MONEY}元，到期日为(\d{{4}})年(\d{{2}})月(\d{{2}})日，即日计息，.+", body)
    if not m:
        return None
    # A date-only loan notice cannot be sequenced within its business day.
    return Notice("DRAW", Decimal(m[3]), _day_clock(m[1], m[2], 0, 0, received), source_ref, account_ref, time_precision="DATE")


def _same_day_realtime_credits(boundary, notices):
    """Estimate only a reconciled, same-day observed credit sequence and internal instruction.

    An isolated day-precision notice cannot locate a credit across an intraday
    baseline. A zero-start balance chain and a later, equal internal instruction support
    the reference projection without treating SMS reception as a bank clock.
    """
    after = [fact for fact in notices if fact.business_at.date() == boundary.date()
             and fact.observed_at is not None and fact.observed_at.date() == boundary.date()
             and fact.observed_at > boundary]
    credits = sorted((fact for fact in after if fact.kind == "EXTERNAL_IN"
                      and fact.time_precision == "DATE_REALTIME"), key=lambda fact: fact.observed_at)
    if not credits:
        return set()
    if len({fact.observed_at for fact in credits}) != len(credits):
        return set()
    balance = Decimal("0")
    for fact in credits:
        balance += fact.amount
        if fact.balance_after != balance:
            return set()
    matching_internal = [fact for fact in after if fact.kind == "INTERNAL"
              and fact.amount == balance and fact.observed_at > credits[-1].observed_at]
    if len(matching_internal) != 1:
        return set()
    # Other movements in the same interval prevent this narrow reconciliation.
    if any(fact.kind in {"EXTERNAL_IN", "EXTERNAL_OUT"} and fact not in credits
           and fact.observed_at <= matching_internal[0].observed_at for fact in after):
        return set()
    return {fact.source_ref for fact in credits}


def project_amount(initial, boundary, notices, *, liability):
    """Replay event times from a confirmed opening; preserve ambiguous facts.

    Only exact source duplicate IDs are removed. Business cross-source
    matching must occur upstream: equal minute/amount is insufficient.
    """
    if boundary.utcoffset() is None or initial < 0:
        raise ValueError("INVALID_BASELINE")
    notices = list(notices)
    if len({fact.account_ref for fact in notices}) > 1:
        raise ValueError("MIXED_ACCOUNT_PROJECTION")
    delta = ({"DRAW": 1, "REPAYMENT_PRINCIPAL": -1, "CARD_CHARGE": 1, "CARD_PAYMENT": -1}
             if liability else {"EXTERNAL_IN": 1, "EXTERNAL_OUT": -1})
    amount = initial
    applied, pending, seen = [], [], {}
    for fact in notices:
        if fact.business_at.utcoffset() is None or fact.amount <= 0:
            raise ValueError("INVALID_NOTICE")
        if prior := seen.get(fact.source_ref):
            if prior != fact:
                raise ValueError("SOURCE_REFERENCE_CONFLICT")
            continue
        seen[fact.source_ref] = fact
    estimated = set() if liability else _same_day_realtime_credits(boundary, seen.values())
    for fact in sorted(seen.values(), key=lambda n: (n.business_at, n.source_ref)):
        if fact.business_at <= boundary and fact.source_ref not in estimated:
            ambiguous = (fact.business_at == boundary or
                         fact.time_precision in {"DATE", "DATE_REALTIME"} and fact.business_at.date() == boundary.date())
            if ambiguous and fact.kind in delta:
                pending.append(fact.source_ref)
            continue
        if fact.kind not in delta:
            if fact.kind == "REPAYMENT_TOTAL":
                pending.append(fact.source_ref)
            continue
        next_value = amount + fact.amount * delta[fact.kind]
        if next_value < 0:
            pending.append(fact.source_ref)
            continue
        amount = next_value
        applied.append(fact.source_ref)
    return {"amount": amount, "applied": applied, "pending": pending,
            "quality": "ESTIMATE" if applied or pending else "CONFIRMED_BASELINE"}


def parse_loan_notice(body, received, source_ref, account_ref, *, bank, contract=None, card=None):
    """Parse loan-specific facts, never infer a principal leg from gross cash."""
    if received.utcoffset() is None:
        return None
    contract_pattern = re.escape(contract or "")
    card_pattern = re.escape(card or "")
    date_pattern = r"(\d{4})\s*[年/-](\d{1,2})[月/-](\d{1,2})日?"
    patterns = []
    if bank == "ABC" and contract and card:
        prefix = rf"【中国农业银行】您的贷款（还款账号尾号{card_pattern}，贷款合约号尾号{contract_pattern}）"
        patterns = [
            ("DUE", prefix + rf"还款日为{date_pattern}，应还金额{_MONEY}元，.+"),
            ("REPAYMENT_TOTAL", prefix + rf"于{date_pattern}偿还{_MONEY}元。"),
            ("DRAW", prefix + rf"已于{date_pattern}发放，贷款金额{_MONEY}元。.+"),
        ]
    elif bank == "BOB" and contract and card:
        # Bind the full loan-note identifier, independently of the card.
        prefix = rf"【北京银行】(?:北京银行：)?尊敬的[^，]+，您在北京银行网银/手机银行办理的编号为[0-9A-Z]+合同下借据为{contract_pattern}的贷款，"
        patterns = [
            ("DUE", prefix + rf"在{date_pattern}应还的本期贷款本息为人民币{_MONEY}，请确保尾号{card_pattern}银行卡内余额充足，以免影响扣款。"),
            ("REPAYMENT_TOTAL", prefix + rf"我行已于{date_pattern}从您的还款银行卡{card_pattern}成功扣款归还您本期应还的个贷款项人民币{_MONEY}元，谢谢。"),
        ]
    elif bank == "NJ":
        if card and re.fullmatch(r"[0-9]{4}", card) and (m := re.fullmatch(
                rf"【南京银行】您尾号{card_pattern}的账号于{date_pattern}(\d{{1,2}})时(\d{{1,2}})分"
                rf"收到由[^，。\r\n]{{1,48}}汇入的{_MONEY}元，余额{_MONEY}，摘要：贷款发放", body)):
            at = received.replace(year=int(m[1]), month=int(m[2]), day=int(m[3]),
                                  hour=int(m[4]), minute=int(m[5]), second=0, microsecond=0)
            if at > received or Decimal(m[6]) <= 0:
                return None
            # The displayed balance belongs to the disbursement deposit.
            return Notice("DRAW", Decimal(m[6]), at, source_ref, account_ref)
        if card and (m := re.fullmatch(
                rf"【南京银行】您尾号{card_pattern}的账号于{date_pattern}(\d{{1,2}})时(\d{{1,2}})分支出{_MONEY}元，余额{_MONEY}元，对方户名：[^，]+，摘要：归还贷款", body)):
            year, month, day, hour, minute, amount, balance = m.groups()
            at = received.replace(year=int(year), month=int(month), day=int(day),
                                  hour=int(hour), minute=int(minute), second=0, microsecond=0)
            if at.date() > received.date():
                return None
            return Notice("REPAYMENT_TOTAL", Decimal(amount), at, source_ref, account_ref, Decimal(balance))
        prefix = r"【南京银行】尊敬的客户，您有\d+笔贷款"
        patterns = [
            ("DUE", prefix + rf"将于{date_pattern}扣款。应还本息合计{_MONEY}元,.+"),
            ("REPAYMENT_TOTAL", prefix + rf"已于{date_pattern}足额扣款，还本息合计{_MONEY}\s*。.+"),
            ("DRAW", r"【南京银行】尊敬的[^，]+，您的个人额度贷款，金额" + _MONEY + rf"元，于{date_pattern}发放成功，请您注意。"),
            ("DRAW", r"【南京银行】尊敬的[^，]+，您的\(个人额度贷款\)贷款，金额" + _MONEY + rf"，于{date_pattern}发放成功。首次还款日为\d{{8}}。提请您注意。详情请询客服95302。"),
        ]
    elif bank == "XSRC" and contract and card:
        m = re.fullmatch(
            rf"【浙江农信】萧山农商银行温馨提醒：[^，]+，您的借款合同{contract_pattern}本期应付利息预计为{_MONEY}元\(实际金额以系统扣收为准\)，本月预计因使用利率优惠券共为您减免利息金额为{_MONEY}元，请于(\d{{2}})月(\d{{2}})日当天17:00前在尾号为{card_pattern}的账户中存入足额资金；.+", body)
        if m:
            at = received.replace(month=int(m[3]), day=int(m[4]), hour=0, minute=0, second=0, microsecond=0)
            if at.date() >= received.date():
                return Notice("EXPECTED_INTEREST", Decimal(m[1]), at, source_ref, account_ref, time_precision="DATE")
    elif bank == "JIEBEI":
        patterns = [("DUE", rf"【(?:借呗Pro|蚂蚁借呗信用贷)】支付宝借呗Pro{date_pattern}需还{_MONEY}元。还款日将从余额、储蓄卡或余额宝中自动还款。")]
    for kind, pattern in patterns:
        if not (m := re.fullmatch(pattern, body)):
            continue
        fields = m.groups()
        if bank == "NJ" and kind == "DRAW":
            amount, year, month, day = fields
        else:
            year, month, day, amount = fields
        at = received.replace(year=int(year), month=int(month), day=int(day),
                              hour=0, minute=0, second=0, microsecond=0)
        if kind != "DUE" and at.date() > received.date():
            return None
        return Notice(kind, Decimal(amount), at, source_ref, account_ref, time_precision="DATE")
    return None


def observe_credit_card(body, *, bank_marker, suffix):
    """Preserve an ordinary-card message for later statement reconciliation.

    This is intentionally a candidate label, not a posted consumption fact.
    """
    cmb = bank_marker == "【招商银行】" and f"尾号{suffix}的招行信用卡" in body
    if not body.startswith(bank_marker) or not (cmb or re.search(
            rf"尾号(?:为)?{re.escape(suffix)}(?:的)?(?:龙卡信用卡|信用卡|贷记卡|卡|账户)", body)):
        return None
    if re.search(r"[eEｅＥ]招贷|快贷|贷款|借据|验证码|动态密码|校验码", body):
        return None
    label = "UNRESOLVED"
    if re.search("失败|未成功|拒绝", body):
        label = "FAILED"
    elif re.search("退款|撤销|冲正", body):
        label = "REVERSAL_CANDIDATE"
    elif re.search("还款|账单|应还", body):
        label = "NON_PURCHASE"
    elif re.search("消费|支付|交易", body):
        label = "TRANSACTION_CANDIDATE"
    return {"observation_kind": label, "posting_status": "UNVERIFIED"}
