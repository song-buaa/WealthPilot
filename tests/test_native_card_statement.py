from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest
from tests.test_native_payment_link import setup_bank  # noqa: F401

from backend.services.consumption.contracts import (StatementBalance, StatementMetadata, ParsedStatement,
                                                    NormalizedRawTransaction, FieldAvailability as Field)
from backend.services.portfolio_history.native_bank_notices import Notice
from backend.services.portfolio_history.native_card_statement import compare_ordinary, LOCAL


def at(day):
    return datetime(2031, 4, day, 15, tzinfo=LOCAL)


def event(ref, day, amount, label="CARD_CHARGE"):
    return Notice(label,D(amount),at(day),ref,"wealth:1",observed_at=at(day)+timedelta(minutes=2),
                  obligation_ref="proof" if label=="CARD_PAYMENT" else None)


def fixture():
    meta = StatementMetadata("CMB", "CREDIT_CARD", "EML", "synthetic", statement_date=at(24).date(),
                             payment_due_date=at(28).date(), statement_period_start=at(1).date(),
                             statement_period_end=at(24).date(), account_masked="****0000",instrument_masked="****0000",
                             field_availability={"cmb_dom_reconciliation": Field.AVAILABLE})
    def raw(index, section, day, total):
        return NormalizedRawTransaction(index, f"imaginary-{index}", at(day).date(), Field.AVAILABLE, at(day+1).date(),
                                        Field.AVAILABLE,D(total),"CNY","synthetic","****0000","****0000",
                                        settlement_amount=D(total),settlement_currency="CNY",
                                        parser_provenance={"statement_section":section})
    return ParsedStatement(meta, (raw(1,"CONSUMPTION",11,"31"),raw(2,"CREDIT_CARD_REPAYMENT",13,"-8"),
                                  raw(3,"CONSUMPTION",15,"7"),raw(4,"CONSUMPTION",15,"7"),
                                  raw(5,"REFUND",16,"-3"), raw(6,"FEE_INTEREST",17,"2"),
                                  raw(7,"INSTALLMENT_PRINCIPAL",18,"1")),
                           (StatementBalance("CNY",D("8"),D("48"),D("11"),D("45")),))


def cases(**kwargs):
    args = dict(suffix="0000", boundary=at(5), opening=D("8"), as_of=at(26),
                notices=[event("old",2,"13"), event("sale",11,"31"), event("sale",11,"31"),
                         event("paid",13,"8","CARD_PAYMENT"),event("a",15,"7"),event("b",15,"7"),
                         event("after",25,"6")])
    return compare_ordinary(kwargs.pop("statement",fixture()), **(args | kwargs))


def test_multiset_and_statement_only_legs_never_rewrite_a_newer_balance():
    check=cases()
    assert check["matches"]==2 and check["ambiguous_groups"]==1
    assert check["sms_unpaired"]==2 and check["statement_unpaired"]==5
    assert check["later_events"]==1 and check["auto_adjusted"] is False
    assert check["segments"]["REFUND"]==check["segments"]["INSTALLMENT_PRINCIPAL"]==1
    assert check["balance_comparison"]=="UNVERIFIED" and check["minute_conflicts"]==1 and check["quality"]=="REVIEW_REQUIRED"


@pytest.mark.parametrize("change", ["suffix", "overlap", "incomplete", "foreign", "fx", "bank","anchor","day",
                                   "status", "repeat", "sibling", "product"])
def test_no_cross_account_or_unverified_amount(change):
    doc=fixture()
    sale,*others=doc.transactions
    edits = dict(suffix={"suffix":"9999"},overlap={"as_of":at(24)},anchor={"boundary":at(25)},
                 day={"as_of":at(24).replace(tzinfo=None)},
                 incomplete={"statement":replace(doc,balances=())},
                 bank={"statement":replace(doc,metadata=replace(doc.metadata,institution="CCB"))},
                 foreign={"statement":replace(doc,transactions=(replace(sale,currency="USD"),*others))},
                 fx={"statement":replace(doc,transactions=(replace(sale,settlement_amount=D(44)),*others))},
                 sibling={"statement":replace(doc,transactions=(replace(sale,instrument_masked="****0001"),*others))},
                 product={"notices":[event("x",12,"1","DRAW")]},
                 status={"notices":[replace(event("a",12,"7","CARD_PAYMENT"),obligation_ref=None)]},
                 repeat={"notices":[event("a",12,"7"), event("a",12,"17")]})
    with pytest.raises(ValueError):
        cases(**edits[change])


def test_late_and_payment_cannot_imply_zero_balance():
    pending=event("refund",14,"88","CARD_PAYMENT")
    assert cases(notices=[pending])["balance_comparison"]=="UNVERIFIED"
    assert cases(notices=[pending])["difference_cny"] is None
    later=replace(event("late",11,"31"),observed_at=at(27))
    assert cases(notices=[later])["sms_count"]==0
    assert cases(notices=[later],as_of=at(28))["matches"]==1

def test_real_journal_source_receipt_and_private_original_are_all_required(tmp_path, monkeypatch, setup_bank):
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from backend.services.consumption import gmail_ingest as ingest
    from backend.services.consumption.models import Account, PaymentInstrument, ImportBatch
    from backend.services.portfolio_history.native_card_statement import review_status
    from backend.services.portfolio_history.native_bank_spool import Rule
    from backend.services.consumption.gmail_collector import CMB
    from backend.services.consumption.contracts import source_file_hash
    from tests.test_native_payment_link import BUY, CASH

    play, ref, engine, keys = setup_bank
    from app.database import Base
    Base.metadata.create_all(engine)
    assert play([("only-one","CMB_CARD", BUY), ("credit","CMB",CASH.format("4567", "1.01", "98.99"))])["linked"] == 1
    access = Rule(bank="CMB_CARD", sender="CMB_CARD", bank_marker="【招商银行】", account_ref="wealth:25",
                  baseline_ref=keys[25], portfolio_id=1,card="4567")
    def status(**edit):
        return review_status(engine,[access.model_copy(update=edit)],tmp_path,None,at(27))["card_review"]

    opening = ref(25)
    assert status()["quality"]=="ACCOUNT_UNBOUND"
    statement = fixture()
    digest = source_file_hash(b"synthetic-gmail-body")
    masked = "****4567"
    statement = replace(statement,
                        metadata=replace(statement.metadata,source_file_hash=digest,account_masked=masked,
                                         instrument_masked=masked),
                        transactions=tuple(replace(row,account_masked=masked,instrument_masked=masked)
                                           for row in statement.transactions))
    meta = statement.metadata
    ingest.RECEIPTS.create(engine, checkfirst=True)
    with Session(engine) as session:
        session.add(Account(id="a",institution="CMB",account_type="CREDIT_CARD",
                            masked_account_identifier=masked,base_currency="CNY"))
        session.flush()
        session.add(PaymentInstrument(account_id="a",instrument_type="PHYSICAL_CARD",masked_identifier=masked))
        session.add(ImportBatch(account_id="a",institution="CMB",statement_type="CREDIT_CARD",source_format="EML",
                                source_file_hash=digest,parser_version=meta.parser_version,row_count=len(statement.transactions),
                                statement_period_start=meta.statement_period_start,statement_period_end=meta.statement_period_end,
                                statement_period_availability="AVAILABLE",coverage_status="EXPLICIT"))
        session.commit()
    prepared=SimpleNamespace(parsed_statement=statement)
    def fetch(path, kind):
        assert kind==CMB and path==tmp_path/CMB.value/"originals"/(digest+".eml")
        return prepared,"fixture-key","fixture-fingerprint"
    monkeypatch.setattr(ingest,"_candidate",fetch)
    assert status()["quality"]=="UNVERIFIED"
    with Session(engine) as session:
        session.execute(ingest.RECEIPTS.insert().values(cycle_key="fixture-key", facts_hash="fixture-fingerprint"))
        session.commit()
    assert status()["quality"]=="REVIEW_REQUIRED"
    assert status()["sms_count"] == 0  # the period is later than these events
    assert status()["balance_comparison"] == "DIFFERENCE"
    assert status()["later_events"] == 0
    assert status()["auto_adjusted"] is False and "difference_cny" not in status()
    assert status(card="0001")["quality"]=="ACCOUNT_UNBOUND"
    for bad in (dict(baseline_ref="stale"),dict(portfolio_id=32)):
        assert status(**bad)["quality"]=="UNVERIFIED"
    assert ref(25)==opening
    with Session(engine) as session:
        from sqlalchemy import text
        # Isolated corrupted bridge must not produce a successful match.
        session.execute(text("UPDATE manual_wealth_receipts SET receipt_json=json_set(receipt_json, "
                             "'$.amount','19.27') WHERE json_extract(receipt_json,'$.kind')='EXTERNAL_OUT'"))
        session.commit()
    assert status()["quality"]=="UNVERIFIED"


def test_statement_posting_date_alone_and_identical_minutes_remain_candidates():
    doc = fixture()
    sale, repayment, *rest = doc.transactions
    partial = replace(doc, transactions=(sale, replace(repayment, transaction_date=None), *rest))
    only = event("repay", repayment.posting_date.day, "8", "CARD_PAYMENT")
    result = cases(statement=partial, notices=[only])
    assert (result["matches"], result["posting_hints"], result["sms_unpaired"]) == (0, 1, 1)
    assert result["auto_adjusted"] is False
    single = event("one", 11, "31")
    assert cases(notices=[single, single])["matches"] == 1
    assert cases(notices=[single, replace(single, source_ref="another")])["matches"] == 0
    assert cases(notices=[single, replace(single, source_ref="another")])["minute_conflicts"] == 1
    assert cases(notices=[event("boundary", 5, "31")])["balance_comparison"] == "UNVERIFIED"


def test_new_subscription_does_not_promote_unsupported_notices_or_post_spending(setup_bank):
    from tests.test_native_payment_link import BUY

    play, ref, _, _ = setup_bank
    sample = [("demo-"+str(index), "CMB_CARD", BUY.replace("13.51", value))
              for index, value in enumerate(("0.07", "500.00", "629.99"))]
    assert play(sample)["recorded"] == 3
    assert play(sample[::-1])["replayed"] == 3
    prior = ref(25)
    assert prior["observation_count"] == 3 and prior["quality"] == "REFERENCE_PARTIAL"
    assert prior["amount"] == prior["baseline_amount"] + D("1130.06")
    review = [(str(i), "CMB_CARD", BUY.replace("消费", word)) for i, word in enumerate(
        ("退款", "撤销", "预授权", "冻结", "消费失败", "分期", "费用", "冲正", "消费美元", "应还", "额度"))]
    stats = play(review + [("other", "CMB_CARD", BUY.replace("4567", "4444")),
                           ("wrong", "CMB_WRONG", BUY), ("loan", "CMB_CARD", BUY.replace("消费", "e招贷"))])
    assert stats.get("card_review_only") == len(review)
    assert stats["recorded"] == 0 and ref(25) == prior
