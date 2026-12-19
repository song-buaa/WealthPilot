from dataclasses import replace
from datetime import date
from decimal import Decimal
from email.message import EmailMessage

from backend.api.consumption_mcp import _credit_card_coverage
from backend.services.consumption.adapters.cmb_credit_card_eml import cmb_eml_errors, parse_cmb_credit_card_eml
from backend.services.consumption.gmail_collector import CMB, CMB_SENDER, Gmail, is_statement, parsed_statement_facts
from backend.services.consumption.normalization.rules import classify_source


def test_html_statement_signed_summary_and_bank_route(monkeypatch):
    import base64

    email = EmailMessage()
    email["From"] = CMB_SENDER
    email["Subject"] = "招商银行信用卡电子账单"
    email.set_content("Plain alternative")
    email.add_alternative("""
      <p>个人消费卡账户</p><p>2026/11/13-2026/12/12</p><p>2027/01/01</p>
      <table><tr><td></td><td>¥ 100.00</td><td>¥ 0.00</td><td>¥ 15.00</td><td>¥ 120.00</td><td>¥ 5.00</td><td>¥ 0.00</td></tr></table>
      <p>还款</p><table><tr><td></td><td></td><td>1117</td><td>还款测试</td><td>¥ -15.00</td><td>1234</td><td></td><td>-15.00</td></tr></table>
      <p>分期</p><table><tr><td></td><td>1115</td><td>1202</td><td>账单分期-财政贴息</td><td>¥ -5.00</td><td>1234</td><td></td><td>-5.00</td></tr></table>
      <p>消费</p><table><tr><td></td><td>1117</td><td>1118</td><td>测试 商户</td><td>¥ 120.00</td><td>1234</td><td>HK</td><td>120.00</td></tr></table>
    """, subtype="html")
    source = email.as_bytes()
    gmail = Gmail(None)
    monkeypatch.setattr(gmail, "get", lambda path, **kw: (
        {"raw": base64.urlsafe_b64encode(source).decode()} if kw["format"] == "raw"
        else {"payload": {"headers": [{"name": key, "value": str(email[key])} for key in ("From", "Subject")]}}
    ))
    assert gmail.statement_payloads(CMB, "valid") == [source]
    assert not is_statement(CMB, CMB_SENDER, "招商银行信用卡电子账单（ｅ招贷）")
    statement = parse_cmb_credit_card_eml(source)
    assert not cmb_eml_errors(statement)
    repayment, subsidy, purchase = statement.transactions
    assert (repayment.transaction_date, repayment.posting_date) == (None, date(2026, 11, 17))
    assert subsidy.amount == Decimal("-5")
    assert classify_source(raw_description=subsidy.raw_description, account_type="CREDIT_CARD",
                           source_section=subsidy.parser_provenance["statement_section"]).event_type == "FEE_INTEREST"
    assert (purchase.currency, purchase.parser_provenance["source_region"]) == ("CNY", "HK")
    assert statement.metadata.payment_due_date == date(2027, 1, 1)
    assert cmb_eml_errors(replace(statement, transactions=statement.transactions[:-1]))
    pdf = replace(statement, metadata=replace(statement.metadata, source_format="PDF"),
                  transactions=(repayment, subsidy, replace(purchase, raw_description="测试商户")))
    assert parsed_statement_facts(CMB, statement) == parsed_statement_facts(CMB, pdf)
    assert parsed_statement_facts(CMB, statement) != parsed_statement_facts(CMB, replace(pdf, transactions=pdf.transactions + (purchase,)))


def test_overdue_respects_delivery_and_transition():
    def assess(day):
        return _credit_card_coverage({"started_at": day + "T01:00:00+00:00"}, [], {}, False)

    assert assess("2026-12-13")["CMB_CREDIT"]["status"] == "AWAITING_EXPECTED_STATEMENT"
    result = assess("2026-12-14")
    assert result["CMB_CREDIT"]["status"] == "STATEMENT_NOT_DISCOVERED"
    assert result["CCB_CREDIT"]["expected_statement_date"] == date(2027, 1, 5)
    assert assess("2027-01-07")["CCB_CREDIT"]["status"] == "REVIEW_ONLY"
