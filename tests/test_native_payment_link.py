"""Synthetic notice fixtures only; no external reader, scheduler or account."""
from datetime import datetime, date
from decimal import Decimal
from email.message import EmailMessage
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.database import Base
from app.manual_wealth_schema import DDL
from app.models import Portfolio, WealthItem
from backend.services.manual_wealth import _version
from backend.services.wealth_service import registered_bank_identity
from backend.services.portfolio_history.native_bank_binding import (
    confirm_baseline, current_reference, record_fact,
)
from backend.services.portfolio_history.native_bank_notices import (
    Notice, parse_cmb_cash, parse_loan_notice, parse_cmb_purchase,
)
from backend.services.portfolio_history.native_bank_spool import Rule, poll_spool, APPLE_EPOCH

STAMP = datetime(2028, 1, 1, 18, tzinfo=ZoneInfo("Asia/Shanghai"))
CASH = "【招商银行】您账户1234于01月01日12:32向尾号为{}的信用卡还款人民币{}元，余额{}元。"
BUY = "【招商银行】您尾号4567的招行信用卡01月01日12:33消费13.51人民币。"
DRAW = "【南京银行】您尾号5678的账号于2028年01月01日9时07分收到由测试汇入的27.00元，余额27.11，摘要：贷款发放"


def test_disbursement_requires_exact_credit_scope():
    def parse(body):
        return parse_loan_notice(body, STAMP, "s", "wealth:8", bank="NJ", card="5678")

    f = parse(DRAW)
    assert (f.kind, f.amount, f.business_at.hour, f.balance_after) == ("DRAW", 27, 9, None)
    for change in ("贷款发放失败", "跨行转账", "贷款归还", "贷款发放，预计成功"):
        assert not parse(DRAW.replace("贷款发放", change))
    assert not parse(DRAW.replace("5678", "5555"))
    assert not parse(DRAW.replace("2028", "2029"))
    assert not parse(DRAW.replace("27.00", "0.00"))


def test_bound_templates():
    def cash(body):
        return parse_cmb_cash(body, STAMP, "s", "wealth:6", "1234")

    posted = CASH.format("7777", "14.32", "0.00")
    assert cash(posted).amount == Decimal("14.32") and cash(posted).balance_after == 0
    for changed in ("待还款", "还款失败", "预约还款", "还款撤销"):
        assert not cash(posted.replace("还款", changed))
    assert not cash(posted.replace("1234", "0000"))
    assert not cash(posted + "待处理")
    assert not cash(posted.replace("12:32", "19:30"))
    assert parse_cmb_purchase(BUY, STAMP, "r", "wealth:8", "4567").kind == "CARD_CHARGE"
    for x in ("退款", "撤销", "消费失败", "还款"):
        assert not parse_cmb_purchase(BUY.replace("消费", x), STAMP, "r", "wealth:8", "4567")


@pytest.fixture
def setup_bank(tmp_path):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.execute(text(DDL))
        db.add(Portfolio(id=1, name="test"))
        for key, amount, category, item_type in [(6, 100, "CMB_COMBINED", "bank_cash"),
                                                 (14, 30, "LOAN_ESTIMATE", "consumer_loan"),
                                                 (25, 28, "CARD_OUTSTANDING", "credit_card"),
                                                 (26, 300, "LOAN_PRINCIPAL", "consumer_loan")]:
            db.add(WealthItem(id=key, portfolio_id=1, kind="ASSET" if key == 6 else "LIABILITY",
                              name=str(key), item_type=item_type, category="fixture", currency="CNY",
                              current_value=amount, original_value=amount, value_as_of=date(2027, 12, 31)))
        db.commit()
    anchors = {}
    for key, scope in ((6, "CMB_COMBINED"), (14, "LOAN_ESTIMATE"),
                       (25, "CARD_OUTSTANDING"), (26, "LOAN_PRINCIPAL")):
        with Session(engine) as db:
            item = db.get(WealthItem, key)
            args = dict(portfolio_id=1, item_id=key, expected_identity=registered_bank_identity(item),
                        expected_version=_version(item), amount=Decimal(item.current_value),
                        confirmed_at=STAMP.replace(year=2027, month=12, day=31),
                        confirmation_ref="synthetic", scope=scope)
        with Session(engine) as db:
            anchors[key] = confirm_baseline(db, **args)["key"]
    def rule(bank, item, suffix):
        return Rule(bank=bank, portfolio_id=1, account_ref=f"wealth:{item}", baseline_ref=anchors[item],
                    sender=bank, card=suffix, bank_marker="【招商银行】")

    rules = [rule("CMB", 6, "1234"), rule("CMB_CARD", 25, "4567"), rule("NJ", 26, "5678")]
    conf = dict(enabled=True, portfolio_id=1, item_id=14, sender="fixture@message.cmbchina.com", suffix="7890")
    with Session(engine) as db:
        conf["item_identity"] = registered_bank_identity(db.get(WealthItem, 14))
    path = tmp_path / "facts.json"

    def play(notices):
        path.write_text(json.dumps([dict(rowid=i, guid=g, sender=s, body=b,
                                         appleNS=int((STAMP.timestamp() - APPLE_EPOCH)*1e9))
                                    for i, (g, s, b) in enumerate(notices, 1)]))
        path.chmod(0o600)
        return poll_spool(engine, path, rules, now=STAMP, installment=conf, statements=tmp_path)

    def ref(i):
        with Session(engine) as db:
            item = db.get(WealthItem, i)
            result = current_reference(db, item)
            assert result["registered_amount"] == Decimal(item.current_value)
            return result

    return play, ref, engine, anchors


def test_cash_card_and_draw_do_not_create_spending_or_repeat(tmp_path, setup_bank):
    play, ref, engine, keys = setup_bank
    rows = [("draw", "NJ", DRAW), ("payment", "CMB", CASH.format("4567", "12.50", "87.50")),
            ("charge", "CMB_CARD", BUY), ("another", "CMB_CARD", BUY.replace("13.51", "2.75"))]
    assert play(rows)["linked"] == 1
    assert play(rows[::-1])["linked_replay"] == 1
    assert play([("new", "NJ", DRAW), ("mirror", "CMB", rows[1][2])])["rejected"] == 2
    assert ref(26)["amount"] == 327
    assert ref(25)["amount"] == Decimal("31.76")
    assert ref(6)["amount"] == Decimal("87.50")
    assert play([("payment","CMB",CASH.format("4567", "14.50", "85.50"))])["rejected"] == 1
    assert not play([("missing","CMB",CASH.format("4321","5.00","82.50"))]).get("linked")
    assert ref(25)["amount"] == Decimal("31.76")
    assert ref(6)["amount"] == Decimal("82.50")
    assert play([("old","CMB_CARD",BUY.replace("01月01日","12月31日").replace("12:33","10:00"))])["rejected"] == 1
    assert ref(25)["amount"] == Decimal("31.76")
    with Session(engine) as db, pytest.raises(ValueError, match="CASH_RECEIPT"):
        record_fact(db, portfolio_id=1, baseline_ref=keys[25],
                    fact=Notice("CARD_PAYMENT",Decimal("15"),STAMP,"cashless","wealth:25", observed_at=STAMP))


def test_authentic_bill_and_debit_are_both_required(tmp_path, setup_bank):
    play, ref, engine, keys = setup_bank
    mail = EmailMessage()
    mail["From"] = "fixture@message.cmbchina.com"
    mail["Subject"] = "招商银行信用卡ｅ招贷账单"
    mail["Authentication-Results"] = "mx.google.com; dmarc=pass dkim=pass header.from=cmbchina.com"
    mail.set_content("<div>E招贷账户 12月账单</div>"
                     "<div>2027/11/13-2027/12/12 &yen; 11.00 &yen; 11.00 2028/01/01</div>"
                     "<div>0101 1113 e招贷 本金 第10/12期 &yen;10.00 7890</div>"
                     "<div>0101 1113 e招贷 分期利息 第10/12期 &yen;1.00 7890</div>", subtype="html")
    raw = mail.as_bytes()
    digest = sha256(raw).hexdigest()
    f = tmp_path / (digest + ".eml")
    f.write_bytes(raw)
    f.chmod(0o600)
    with Session(engine) as db:
        record_fact(db, portfolio_id=1, baseline_ref=keys[14],
                    fact=Notice("DUE",Decimal("11"),STAMP.replace(hour=0),digest,"wealth:14",
                                time_precision="DATE", observed_at=STAMP.replace(year=2027,month=12,day=30),
                                obligation_ref="installment-bill"))
    assert ref(14)["amount"] == 30
    msg = [("paid", "CMB", CASH.format("7890","11.00","89.00"))]
    f.write_bytes(raw + b"!")
    assert play(msg)["rejected"] == 1 and ref(14)["amount"] == 30
    f.write_bytes(raw)
    assert play(msg)["linked"] == 1
    assert play(msg)["linked_replay"] == 1
    assert ref(14)["amount"] == 20 and ref(6)["amount"] == 89
    assert play([("other","CMB",CASH.format("7890","12.00","77.00"))])["rejected"] == 1
    assert ref(14)["amount"] == 20
    assert ref(6)["amount"] == 77
