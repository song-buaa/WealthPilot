from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backend.scripts.ingest_gmail_statements import import_sandbox
from backend.services.consumption.analytics import ConsumptionAnalyticsService
from backend.services.consumption.candidate_review import CandidateReviewError, ConsumptionCandidateReviewService
from backend.services.consumption.classification import ClassificationResolver
from backend.services.consumption.classification_design import PrimaryCategory
from backend.services.consumption.gmail_sync import SyncRuntime
from backend.services.consumption.manual_events import ManualConsumptionSpec, upsert_manual_consumption
from backend.services.consumption.models import (
    Account, ConsumptionEventNote, EconomicEvent, EventRawLink, ImportBatch, RawTransaction, UserClassificationRule,
)
from backend.services.consumption.normalization import EconomicEventNormalizer
from backend.services.consumption.recurring_rent import RENT_LINK, RENT_REVIEW, register_rent_scheduler, run_rent


def at(value):
    return datetime.fromisoformat(value + "+08:00")


@pytest.fixture
def fixture(tmp_path):
    import_sandbox(tmp_path)
    rule = {"id": "test-rent", "versions": [{
        "effective_from": "2026-09-01", "account_id": "bank", "bank_rule_id": "landlord-rule",
        "amount": "6500.00", "day": 25, "local_time": "12:00", "status": "ENABLED",
    }]}
    runtime = SyncRuntime({
        "archive": str(tmp_path), "isolated_db": str(tmp_path / "p2-sandbox/gmail-consumption.sqlite3"),
        "oauth_state": str(tmp_path), "manual_cmb": [], "fixed_rent": rule,
    })
    with runtime.session(write=True) as session:
        session.add(Account(id="bank", institution="CMB", account_type="DEBIT_CARD", display_name="test debit"))
        session.flush()
        session.add(UserClassificationRule(
            id="landlord-rule", eligibility_action="ELIGIBLE", account_id="bank", match_text="owned lease reference",
            amount=Decimal("6500"), primary_category="HOUSING", secondary_category="RENT",
            effective_from=date(2026, 9, 1),
        ))
    return runtime, rule


def _bank_fact(session, key, when, description, amount="-6500"):
    batch = ImportBatch(id=key, account_id="bank", source_format="TEST", institution="CMB",
                        statement_type="DEBIT_CARD", source_file_hash=(key*64)[:64], parser_version="fixture",
                        statement_period_availability="SOURCE_UNAVAILABLE", coverage_status="OBSERVED_ONLY",
                        row_count=1, observed_transaction_start=when, observed_transaction_end=when)
    row = RawTransaction(id=key, import_batch_id=key, account_id="bank", source_row_index=1,
                         source_row_identity=key, source_row_fingerprint_candidate=key, match_fingerprint=key,
                         transaction_date=when, transaction_date_availability="AVAILABLE",
                         posting_date_availability="SOURCE_UNAVAILABLE", amount=Decimal(amount), currency="CNY",
                         raw_description=description, parser_provenance="{}", source_field_availability="{}")
    session.add(batch)
    session.flush()
    session.add(row)
    session.flush()
    return row


def test_exact_due_time_concurrent_restart_and_catchup(fixture):
    runtime, rule = fixture
    jobs = []
    register_rent_scheduler(SimpleNamespace(add_job=lambda *args, **kwargs: jobs.append((args, kwargs))), runtime)
    cron = jobs[0][0][1]
    assert cron.get_next_fire_time(None, at("2026-09-24T23:00:00")) == at("2026-09-25T12:00:00")
    assert jobs[1][1]["id"].endswith("-recovery")

    def execute(now):
        with runtime.session(write=True, recurring_rent=True) as session:
            return run_rent(session, rule, now)

    assert execute(at("2026-09-25T11:59:59")) == []
    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(execute, [at("2026-09-25T12:00:00")]*4))
    assert sum(len(outcome) for outcome in outcomes) == 1
    caught = execute(at("2026-11-29T01:00:00"))
    assert [r["month"] for r in caught] == ["2026-10", "2026-11"]
    assert caught[-1]["scheduled_at"] == "2026-11-25T12:00:00+08:00"
    assert caught[-1]["executed_at"] == "2026-11-29T01:00:00+08:00"
    assert execute(at("2026-12-24T12:00:00")) == []
    with runtime.session() as session:
        assert session.query(EconomicEvent).count() == 3
        assert session.query(RawTransaction).count() == session.query(ImportBatch).count() == 0


def test_existing_bank_and_manual_skip_then_link_only_unique_supported_bank(fixture):
    runtime, rule = fixture
    with runtime.session(write=True, recurring_rent=True) as session:
        bank = _bank_fact(session, "bank-preexisting", date(2026, 9, 24), "owned lease reference")
        EconomicEventNormalizer().normalize(session, (bank,))
        ClassificationResolver().replay(session)
        upsert_manual_consumption(session, ManualConsumptionSpec(
            "existing-manual", date(2026, 10, 20), Decimal("6200"), "existing rent", PrimaryCategory.HOUSING, "RENT",
        ))
        receipts = run_rent(session, rule, at("2026-11-25T12:00:00"))
        assert [r["outcome"] for r in receipts] == ["EXISTS", "EXISTS", "CREATED"]
        event_id = receipts[-1]["event_id"]
        session.add(ConsumptionEventNote(event_id=event_id, note="retained"))
        newcomer = _bank_fact(session, "new-proof", date(2026, 11, 27), "owned lease reference")
        EconomicEventNormalizer().normalize(session, (newcomer,))
        ClassificationResolver().replay(session)
        link = session.query(EventRawLink).filter_by(raw_transaction_id=newcomer.id, is_active=True).one()
        assert (link.event_id, link.link_role) == (event_id, RENT_LINK)
        assert EconomicEventNormalizer().replay(session).new_event_ids == ()
        service = ConsumptionAnalyticsService(session)
        detail = service.adapter.detail_in_period(date(2026,11,1),date(2026,12,1),("bank",),limit=20,offset=0)
        assert detail.total == 1
        item, = detail.items
        assert item.analytics_effective_date == date(2026,11,25)
        assert item.bank_evidence_date == date(2026,11,27) and item.user_note == "retained"
        assert item.amount_cny == Decimal("6500") and item.source == "RECURRING_RENT_BANK_VERIFIED"
        assert service.summary(as_of=date(2026,11,30),months=1,account_ids=("bank",)).months[0].housing_cny == 6500


def test_same_amount_and_multiple_payee_matches_are_held(fixture):
    runtime, rule = fixture
    with runtime.session(write=True, recurring_rent=True) as session:
        run_rent(session, rule, at("2026-09-25T12:00:00"))
        rows = (
            _bank_fact(session, "uncertain", date(2026,9,25), "ordinary unproven transfer"),
            _bank_fact(session, "known-payee-1", date(2026,9,26), "owned lease reference"),
            _bank_fact(session, "known-payee-2", date(2026,9,27), "owned lease reference"),
        )
        EconomicEventNormalizer().normalize(session, rows)
        ClassificationResolver().replay(session)
        candidates = ConsumptionCandidateReviewService(session)
        page = candidates.list_candidates()
        assert page.total == 3 and {session.get(EconomicEvent, row.event_id).resolution_reason for row in page.items} == {RENT_REVIEW}
        assert candidates.confirm_candidates_in_period(start_date=date(2026,9,1),end_date=date(2026,9,30)).candidate_count == 0
        with pytest.raises(CandidateReviewError):
            candidates.confirm_as_consumption(page.items[0].event_id, primary_category=PrimaryCategory.HOUSING, secondary_category="RENT")
        assert runtime._net(session) == Decimal("6500")


def test_versions_pause_stop_exceptions_and_atomic_rollback(fixture):
    runtime, base_rule = fixture
    rule = deepcopy(base_rule)
    initial = rule["versions"][0]
    rule["versions"] += [
        initial | {"effective_from":"2026-10-01", "amount":"6800", "day":26, "skip_months":["2026-11"]},
        initial | {"effective_from":"2026-12-01", "status":"PAUSED"},
        initial | {"effective_from":"2027-01-01", "status":"STOPPED"},
    ]
    with pytest.raises(RuntimeError, match="rollback"):
        with runtime.session(write=True, recurring_rent=True) as session:
            run_rent(session, rule, at("2027-01-29T12:00:00"))
            raise RuntimeError("rollback")
    with runtime.session(write=True, recurring_rent=True) as session:
        assert session.query(EconomicEvent).count() == 0
        report = run_rent(session, rule, at("2027-01-29T12:00:00"))
        assert [r["outcome"] for r in report] == ["CREATED", "CREATED", "SKIPPED_POLICY", "SKIPPED_POLICY", "SKIPPED_POLICY"]
        assert sorted((e.event_date.day, e.amount) for e in session.query(EconomicEvent)) == [(25,6500),(26,6800)]
    with runtime.session(write=True, recurring_rent=True) as session:
        rule["versions"][0]["amount"] = "1"
        with pytest.raises(ValueError, match="HISTORY_CHANGED"):
            run_rent(session, rule, at("2027-01-29T12:00:00"))


def test_recovery_window_never_backfills_unbounded_months(fixture):
    runtime, rule = fixture
    with runtime.session(write=True, recurring_rent=True) as session:
        rule["catchup_months"] = 2
        records = run_rent(session, rule, at("2027-03-29T12:00:00"))
        assert [record["month"] for record in records] == ["2027-02", "2027-03"]


def test_bank_evidence_with_conflicting_amount_requires_review(fixture):
    runtime, rule = fixture
    with runtime.session(write=True, recurring_rent=True) as session:
        run_rent(session, rule, at("2026-09-25T12:00:00"))
        mismatched = _bank_fact(session, "amount-conflict", date(2026,9,26), "owned lease reference", "-6800")
        EconomicEventNormalizer().normalize(session, (mismatched,))
        ClassificationResolver().replay(session)
        page = ConsumptionCandidateReviewService(session).list_candidates()
        assert page.total == 1 and session.get(EconomicEvent, page.items[0].event_id).resolution_reason == RENT_REVIEW
        assert runtime._net(session) == Decimal("6500")
