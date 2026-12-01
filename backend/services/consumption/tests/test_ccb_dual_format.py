from dataclasses import replace
from datetime import date
from decimal import Decimal
from email.message import EmailMessage
import sqlite3
from types import SimpleNamespace

import pytest

from backend.scripts.ingest_gmail_statements import import_sandbox
from backend.services.consumption import gmail_ingest, import_runner
from backend.services.consumption.adapters.ccb_credit_card_eml import parse_ccb_credit_card_eml
from backend.services.consumption.adapters.ccb_credit_card_pdf import parse_ccb_credit_card_pdf
from backend.services.consumption.ccb_quality import QualityStatus, assess_ccb, ccb_facts, reconciliation_errors
from backend.services.consumption.contracts import source_file_hash
from backend.services.consumption.gmail_collector import CCB, CCB_SENDER, ccb_mime_payloads, collect
from backend.services.consumption.source_adapter_golden import assert_source_adapter_golden


def _pdf(description="Test  Store", currency="933"):
    return (f"""%PDF-synthetic
Statement Date 2027-01-05
Statement Cycle 2026/11/13-2027/01/05
Payment Due Date 2027/01/25
人民币(CNY) 30.00 200.00 20.00 210.00
美元(USD) 0.00 0.00 0.00 0.00
12345678****1234 人民币(CNY) 210.00 100.00
2026-11-13 2026-11-14 4567/1234 {description} {currency} 40.00 CNY 100.00
2026-11-13 2026-11-14 4567/1234 {description} {currency} 40.00 CNY 100.00
2027-01-04 2027-01-04 1234 按卡转账还款 CNY -20.00 CNY -20.00
""").encode()


def _eml():
    message = EmailMessage()
    message["From"] = CCB_SENDER
    message["Subject"] = "中国建设银行信用卡电子账单"
    message.set_content("""
      <p>卡号：****1234</p>
      <table><tr><td>本期账单日</td><td>2027-01-05</td></tr>
      <tr><td>账单周期</td><td>2026-11-13 - 2027-01-05</td></tr>
      <tr><td>本期到期还款日</td><td>2027-01-25</td></tr></table>
      <table><tr><td>上期全部应还款额</td></tr>
      <tr><td>人民币(CNY)</td><td>30.00</td><td>200.00</td><td>20.00</td><td>210.00</td></tr>
      <tr><td>美元(USD)</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td></tr></table>
      <table><tr><td>detail</td></tr>
      <tr><td>2026-11-13</td><td>2026-11-14</td><td>4567/1234</td><td>Test Store</td>
        <td>933</td><td>40.00</td><td>CNY</td><td>100.00</td></tr>
      <tr><td>2026-11-13</td><td>2026-11-14</td><td>4567/1234</td><td>Test Store</td>
        <td>933</td><td>40.00</td><td>CNY</td><td>100.00</td></tr>
      <tr><td>2027-01-04</td><td>2027-01-04</td><td>1234</td><td>按卡转账还款</td>
        <td>CNY</td><td>-20.00</td><td>CNY</td><td>-20.00</td></tr></table>
    """, subtype="html")
    return message.as_bytes()


def _envelope(body, *, sender=CCB_SENDER):
    message = EmailMessage()
    message["From"] = sender
    message["Subject"] = "中国建设银行信用卡账单（补）"
    message.set_content("Supplemental statement")
    message.add_attachment(body, maintype="text", subtype="plain", filename="statement.pdf")
    return message.as_bytes()


def _synthetic_pdf(content):
    return parse_ccb_credit_card_pdf(content, page_text=(content.decode(),))


def test_ccb_pdf_eml_same_facts_with_multiplicity_and_long_cycle():
    pdf = _synthetic_pdf(_pdf())
    eml = parse_ccb_credit_card_eml(_eml())
    assert not reconciliation_errors(pdf) and not reconciliation_errors(eml)
    assert pdf.metadata.payment_due_date == date(2027, 1, 25)
    assert ccb_facts(pdf) == ccb_facts(eml)
    assert [(r.currency, r.amount, r.settlement_amount) for r in pdf.transactions] == [
        ("BYN", Decimal(40), Decimal(100)), ("BYN", Decimal(40), Decimal(100)),
        ("CNY", Decimal(-20), Decimal(-20)),
    ]
    assert ccb_facts(_synthetic_pdf(_pdf("Test"))) != ccb_facts(eml)
    expected_metadata = eml.metadata.to_dict() | {
        "source_format": "PDF", "parser_version": "ccb-credit-card-pdf-v1",
        "field_availability": {field: "AVAILABLE" for field in (
            "statement_date", "statement_period", "payment_due_date", "account_masked", "instrument_masked",
        )},
    }
    expected_rows = []
    for n, row in enumerate(eml.transactions, start=8):
        expected = row.to_dict()
        expected["source_row_identity"] = f"pdf-line-{n}"
        expected["parser_provenance"] = {
            "adapter": "ccb_credit_card_pdf", "source_row": str(n),
            **({"source_currency_code": "933", "source_card_tails": "4567/1234"} if n in (8, 9) else {}),
        }
        expected_rows.append(expected)
    assert_source_adapter_golden(pdf, source_bytes=_pdf(), expected_statement=expected_metadata,
                                 expected_transactions=expected_rows)


def test_ccb_mime_routing_import_proof_and_hash_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(import_runner, "parse_ccb_credit_card_pdf", _synthetic_pdf)
    pdf = _pdf()
    direct = _envelope(pdf)
    forwarded = _envelope(pdf, sender="forwarder@example.test")
    assert ccb_mime_payloads(direct) == ((pdf, ".pdf"),)
    assert ccb_mime_payloads(forwarded) == ()
    assert ccb_mime_payloads(_envelope(b"invalid PDF")) == ()
    bodies = {"first": direct, "second": _eml(), "third": direct}
    client = SimpleNamespace(message_ids=lambda _: list(bodies), statement_payloads=lambda _, mid: [bodies[mid]])
    report = collect(client, tmp_path, (CCB,))[CCB.value]
    assert report["new"] == report["same_statement"] == report["exact_duplicate"] == 1
    assert (tmp_path / CCB.value / "source-messages/first.json").is_file()
    assert (tmp_path / CCB.value / "originals" / (source_file_hash(pdf) + ".pdf")).is_file()
    first = import_sandbox(tmp_path, ccb_enabled=True)["import"]
    assert first["new"] == 1 and first["inserted_raw"] == 3
    second = import_sandbox(tmp_path, ccb_enabled=True)["import"]
    assert second == {"new": 0, "duplicate": 2, "review": 0, "inserted_raw": 0}


def test_ccb_html_first_then_pdf_is_also_a_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(import_runner, "parse_ccb_credit_card_pdf", _synthetic_pdf)
    raw, pdf = _eml(), _envelope(_pdf())
    bodies = {"first": raw, "second": pdf, "third": raw}
    client = SimpleNamespace(message_ids=lambda _: list(bodies), statement_payloads=lambda _, mid: [bodies[mid]])
    report = collect(client, tmp_path, (CCB,))[CCB.value]
    assert report["new"] == report["same_statement"] == report["exact_duplicate"] == 1
    results = import_sandbox(tmp_path, ccb_enabled=True)["import"]
    assert results["new"] == 1 and results["inserted_raw"] == 3


def test_ccb_cycle_conflict_and_forwarded_archive_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(import_runner, "parse_ccb_credit_card_pdf", _synthetic_pdf)
    pdf = _pdf()
    bodies = {"first": _envelope(pdf), "second": _envelope(_pdf("Unproven truncated description"))}
    client = SimpleNamespace(message_ids=lambda _: list(bodies), statement_payloads=lambda _, mid: [bodies[mid]])
    report = collect(client, tmp_path, (CCB,))[CCB.value]
    assert report["cycle_conflict"] == 1
    assert import_sandbox(tmp_path, ccb_enabled=True)["import"] == {
        "new": 0, "duplicate": 0, "review": 2, "inserted_raw": 0,
    }
    other = tmp_path / "forwarded"
    other.mkdir(mode=0o700)
    root = other / CCB.value
    (root / "originals").mkdir(parents=True)
    (root / "source-messages").mkdir()
    (root / "originals" / (source_file_hash(pdf) + ".pdf")).write_bytes(pdf)
    (root / "source-messages/forwarded.eml").write_bytes(_envelope(pdf, sender="forwarder@example.test"))
    assert import_sandbox(other, ccb_enabled=True)["import"]["new"] == 0


def test_ccb_cross_cycle_refund_updates_original_month(tmp_path, monkeypatch):
    monkeypatch.setattr(import_runner, "parse_ccb_credit_card_pdf", _synthetic_pdf)
    def statement(date_line, cycle, due, summary, row):
        return (f"%PDF-fixture\nStatement Date {date_line}\nStatement Cycle {cycle}\nPayment Due Date {due}"
                f"\n人民币(CNY) {summary}\n12345678****1234 人民币(CNY) 0.00 0.00\n{row}").encode()

    purchase = statement("2026-11-12", "2026/10/13-2026/11/12", "2026/12/01", "0.00 30.00 0.00 30.00",
                         "2026-10-30 2026-10-31 1234 Sample Shop CNY 30.00 CNY 30.00")
    refund = statement("2027-01-05", "2026/11/13-2027/01/05", "2027/01/25", "30.00 0.00 30.00 0.00",
                       "2026-11-20 2026-11-21 1234 Sample Shop CNY -30.00 CNY -30.00")
    bodies = {"purchase": _envelope(purchase)}
    gmail = SimpleNamespace(message_ids=lambda _: list(bodies), statement_payloads=lambda _, mid: [bodies[mid]])
    collect(gmail, tmp_path, (CCB,), incremental=True)
    first = import_sandbox(tmp_path, ccb_enabled=True)
    assert Decimal(first["after"]["monthly_net_cny"]["2026-10"]) == 30
    bodies["refund"] = _envelope(refund)
    collect(gmail, tmp_path, (CCB,), incremental=True)
    second = import_sandbox(tmp_path, ccb_enabled=True)
    assert second["import"]["new"] == 1
    assert Decimal(second["after"]["monthly_net_cny"]["2026-10"]) == 0


def _out_of_summary_credit():
    return (
        _pdf().replace(b"200.00 20.00 210.00", b"200.00 0.00 230.00"),
        _eml().replace(b"<td>20.00</td><td>210.00</td>", b"<td>0.00</td><td>230.00</td>"),
    )


def test_ccb_warning_needs_cross_format_proof_of_one_explicit_credit():
    pdf_bytes, eml_bytes = _out_of_summary_credit()
    pdf = _synthetic_pdf(pdf_bytes)
    eml = parse_ccb_credit_card_eml(eml_bytes)
    assert assess_ccb(_synthetic_pdf(_pdf())).status == QualityStatus.PASS
    assert assess_ccb(pdf).status == assess_ccb(pdf, pdf).status == QualityStatus.NEEDS_REVIEW
    decision = assess_ccb(pdf, eml)
    assert decision.status == QualityStatus.PASS_WITH_WARNING
    assert decision.difference == Decimal("20")
    assert decision.reasons == ("CCB_REPAYMENT_SUMMARY_DIFFERENCE",)

    def with_credit(statement, **changes):
        return replace(statement, transactions=(
            *statement.transactions[:-1], replace(statement.transactions[-1], **changes),
        ))

    assert assess_ccb(pdf, with_credit(eml, raw_description="Different repayment")).status == QualityStatus.NEEDS_REVIEW
    for changes in (
        {"raw_description": "Merchant refund"},
        {"currency": "USD"},
        {"amount": Decimal("20")},
    ):
        assert assess_ccb(with_credit(pdf, **changes), with_credit(eml, **changes)).status == QualityStatus.NEEDS_REVIEW
    rebate = {"raw_description": "CCB CXMUSE 1pct Rebate"}
    assert assess_ccb(with_credit(pdf, **rebate), with_credit(eml, **rebate)).reasons == (
        "CCB_REBATE_SUMMARY_DIFFERENCE",
    )
    # Summary reports a credit for which no unique detail exists.
    def with_unexplained_summary_credit(document):
        balance = replace(document.balances[0], credits=Decimal("40"), closing=Decimal("190"))
        return replace(document, balances=(balance, *document.balances[1:]))

    assert assess_ccb(
        with_unexplained_summary_credit(pdf), with_unexplained_summary_credit(eml),
    ).status == QualityStatus.NEEDS_REVIEW


def test_ccb_warning_archive_admission_is_atomic_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(import_runner, "parse_ccb_credit_card_pdf", _synthetic_pdf)
    pdf, eml = _out_of_summary_credit()
    gmail = SimpleNamespace(message_ids=lambda _: ["direct"], statement_payloads=lambda *_: [_envelope(pdf)])
    collect(gmail, tmp_path, (CCB,))
    assert import_sandbox(tmp_path, ccb_enabled=True)["import"]["review"] == 1
    evidence = tmp_path / CCB.value / "review-evidence"
    evidence.mkdir()
    (evidence / (source_file_hash(eml) + ".eml")).write_bytes(eml)
    original = gmail_ingest.bootstrap_prepared_sources

    def fail_after_import(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("Injected failure")

    with monkeypatch.context() as failure:
        failure.setattr(gmail_ingest, "bootstrap_prepared_sources", fail_after_import)
        with pytest.raises(RuntimeError, match="Injected failure"):
            import_sandbox(tmp_path, ccb_enabled=True)
    assert import_sandbox(tmp_path, ccb_enabled=True)["import"] == {
        "new": 1, "duplicate": 0, "review": 0, "inserted_raw": 3,
    }
    assert import_sandbox(tmp_path, ccb_enabled=True)["import"] == {
        "new": 0, "duplicate": 1, "review": 0, "inserted_raw": 0,
    }
    with sqlite3.connect(tmp_path / "p2-sandbox/gmail-consumption.sqlite3") as db:
        assert db.execute(
            "SELECT status, reason FROM consumption_gmail_ccb_quality_decisions",
        ).fetchall() == [("PASS_WITH_WARNING", "CCB_REPAYMENT_SUMMARY_DIFFERENCE")]
        assert db.execute("SELECT count(*) FROM consumption_gmail_ccb_reviews").fetchone() == (1,)
