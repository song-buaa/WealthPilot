"""Posted bank descriptions only. No live source or SMS ingestion."""

from decimal import Decimal

import pytest

from backend.services.consumption.economic_events import EventType
from backend.services.consumption.normalization.rules import classify_source


@pytest.mark.parametrize(("label", "account_type", "amount", "expected"), [
    ("向尾号为1234的信用卡还款人民币1.00元", "DEBIT_CARD", "-1", EventType.CREDIT_CARD_REPAYMENT),
    ("信用卡还款", "CREDIT_CARD", "-1", EventType.CREDIT_CARD_REPAYMENT),
    ("e招贷还款", "CREDIT_CARD", "-1", EventType.DEBT_REPAYMENT),
    ("Ｅ招贷 自动还款", "DEBIT_CARD", "-1", EventType.DEBT_REPAYMENT),
    ("e招贷 本金 第2/3期", "CREDIT_CARD", "1", EventType.DEBT_REPAYMENT),
    ("e招贷 分期利息 第2/3期", "CREDIT_CARD", "1", EventType.FEE_INTEREST),
    ("归还贷款", "DEBIT_CARD", "-1", EventType.DEBT_REPAYMENT),
    ("朝朝宝转出", "DEBIT_CARD", "1", EventType.LIQUIDITY_SWEEP),
    ("转账汇款 备注归还贷款", "DEBIT_CARD", "-1", EventType.OTHER),
    ("e招贷还款失败", "DEBIT_CARD", "-1", EventType.OTHER),
    ("e招贷还款助手-商城", "CREDIT_CARD", "1", EventType.CONSUMPTION),
    ("e招贷还款助手-商城", "CREDIT_CARD", "-1", EventType.REFUND),
])
def test_explicit_debt_rows_do_not_enter_merchant_spend(label, account_type, amount, expected):
    evidence = classify_source(raw_description=label, account_type=account_type, source_amount=Decimal(amount))
    assert evidence.event_type == expected
