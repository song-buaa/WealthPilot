from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from backend.services.portfolio_history.hsbc_balance import Notice, Statement, reconcile_notices
from backend.services.portfolio_history.hsbc_evidence import _discover


def statement():
    return Statement.model_validate(dict(
        period_start="2025-01-01", statement_date="2025-01-31", components=[
            dict(ref="cash-hkd", kind="SAVINGS", currency="HKD", opening="300", closing="320",
                 rows=[dict(date="2025-01-14", amount="20", balance="320", bank_ref="first")]),
            dict(ref="cash-usd", kind="SAVINGS", currency="USD", opening="45", closing="45"),
            dict(ref="term-hkd", kind="TIME_DEPOSIT", currency="HKD", closing="2000",
                 maturity_date="2025-03-31", annual_rate_percent="2.3"),
        ]))


def notice(identity, amount, day, **values):
    return Notice(
        event_ref=identity * 64, statement_ref=values.pop("statement_ref", "cash-hkd"),
        business_date=day, observed_at=datetime(2025, 2, 2, tzinfo=timezone.utc),
        currency=values.pop("currency", "HKD"), amount=amount, **values)


def test_running_balance_and_history_replay():
    s = statement()
    overlap = notice("a", "20", date(2025, 1, 14), bank_ref="first")
    new = notice("b", "360", date(2025, 2, 1))
    replay = reconcile_notices(s, [new, overlap, new], as_of=date(2025, 2, 2))
    assert replay["balances"] == {"cash-hkd": 680, "cash-usd": 45, "term-hkd": 2000}
    assert replay["applied"] == [new.event_ref]
    assert replay["overlap"] == {"matched_bank_reference": 1}
    assert replay["quality"] == "REFERENCE"
    assert s.components[0].closing == Decimal(320)


def test_reject_unreconciled_statement():
    data = statement().model_dump()
    data["components"][0]["rows"][0]["balance"] = Decimal(0)
    with pytest.raises(ValueError, match="STATEMENT_RUNNING_BALANCE_MISMATCH"):
        Statement.model_validate(data)


def test_verified_balance_catches_gap_and_stale_baseline():
    s = statement()
    new = notice("b", "25", date(2025, 2, 1), balance_after="400")
    replay = reconcile_notices(s, [new], as_of=date(2025, 5, 2))
    assert replay["quality"] == "GAP_OR_STALE"
    assert {"NOTICE_BALANCE_RECONCILIATION_GAP", "STATEMENT_CALIBRATION_STALE"} <= set(replay["issues"])
    assert replay["balances"]["cash-hkd"] == 400


def test_conflicting_or_unmapped_notice_not_applied():
    s = statement()
    notices = [notice("b", "1", date(2025, 2, 1)), notice("b", "2", date(2025, 2, 1)),
               notice("c", "1", date(2025, 2, 1), currency="USD")]
    replay = reconcile_notices(s, notices, as_of=date(2025, 2, 2))
    assert not replay["applied"]
    assert replay["balances"]["cash-hkd"] == 320
    assert {"NOTICE_IDENTITY_CONFLICT", "NOTICE_COMPONENT_UNVERIFIED"} == set(replay["issues"])


def test_same_day_direct_balances_without_transaction_clock_do_not_guess_order():
    s = statement()
    items = [notice("d", "30", date(2025, 2, 1)), notice("e", "25", date(2025, 2, 1), balance_after="400")]
    replay = reconcile_notices(s, items, as_of=date(2025, 2, 2))
    assert not replay["applied"]
    assert "NOTICE_BALANCE_ORDER_UNVERIFIED" in replay["issues"]


def test_poll_walks_bounded_pages_without_silent_truncation():
    class Gmail:
        def get(self, path, **options):
            assert path == "" and "after:100" in options["q"]
            if not options.get("pageToken"):
                return {"messages": [{"id": "1"}], "nextPageToken": "two"}
            return {"messages": [{"id": "2"}]}

    assert _discover(Gmail(), 100000, incremental=True) == ["1", "2"]


def test_confirmed_baseline_guards_and_replay(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    import json

    from app.database import Base
    from app.manual_wealth_schema import DDL
    from app.fx_service import FXQuote
    from app.models import Portfolio, WealthItem, WealthItemSnapshot
    from backend.services.portfolio_history import hsbc_statement_update as u
    from backend.services import wealth_service as w

    engine = create_engine("sqlite:///" + str(tmp_path / "isolated.db"))
    Base.metadata.create_all(engine)
    db = sessionmaker(engine)
    with db.begin() as s:
        s.execute(text(DDL))
        s.add(Portfolio(id=2, name="fixture"))
        s.add(WealthItem(id=7, portfolio_id=2, kind="ASSET", name="bank fixture", item_type="bank_cash",
                         category="cash_deposits", currency="HKD", original_value=8, current_value=7))
        s.flush()
        scope = dict(portfolio_id=2, registered_bank_identities={"wealth:7": w.registered_bank_identity(s.get(WealthItem, 7))})
    p = tmp_path.resolve() / "scope"
    p.write_text(json.dumps(scope))
    p.chmod(0o600)
    cfg = tmp_path.resolve() / "gmail"
    cfg.write_text(json.dumps({"archive": str(tmp_path.resolve()),
                              "hsbc_source": {"enabled": True, "portfolio_id": 2, "account_mask": "123-456XXX-XXX"}}))
    cfg.chmod(0o600)
    monkeypatch.setenv("WEALTHPILOT_INVESTABLE_EVIDENCE_FILE", str(p))
    monkeypatch.setenv("WEALTHPILOT_CONSUMPTION_SYNC_CONFIG", str(cfg))
    monkeypatch.setenv("WEALTHPILOT_FX_DAILY_CACHE", str(tmp_path / "fx"))
    today = datetime.now(u.BJT).date()
    monkeypatch.setattr(u.fx_service, "get_quote", lambda a,b: FXQuote(
        .8 if a == "HKD" else 7., str(today), "fixture", "fixture", "current"))
    monkeypatch.setattr(u, "parse_one_statement", lambda raw, bound: statement() if bound("123-456789-123")
                        else pytest.fail("fixture did not owe this account"))
    monkeypatch.setattr(w, "get_session", db)

    with db() as s:
        pre = u.preview_statement(s, 2, b"synthetic fixture")
    args = [pre["preview_token"], pre["fingerprint"], pre["required_confirmation"]]
    with db() as s:
        with pytest.raises(ValueError, match="CONFIRMATION_REQUIRED"):
            u.commit_statement(s, 2, *args[:2], "wrong")
        assert not s.query(WealthItemSnapshot).count()
    with db() as s:
        result = u.commit_statement(s, 2, *args)
        assert not result["replayed"]
    with db() as s:
        assert u.commit_statement(s, 2, *args)["replayed"]
        saved = s.query(WealthItemSnapshot).one()
        assert u.snapshot_basis(s, s.get(WealthItem, 7), saved.id)["quality"] == "GAP_OR_STALE"
    from backend.services.portfolio_history.weekly_assets import bank_mark
    from datetime import timedelta
    with db() as s:
        mark = bank_mark(s, 2, "HSBC_ONE", today + timedelta(days=1), {})
        assert "GAP_OR_STALE" in mark.detail and "汇丰结单" in mark.detail
        assert mark.amount == Decimal("2171")
        assert mark.native_balances is None and mark.fx_rates is None
    assert json.loads(json.dumps(w.get_item(2, 7)))["current_value"] == 2171
    assert w.get_item(2, 7)["original_value"] is None
    with pytest.raises(ValueError, match="HSBC_STATEMENT_MANAGED"):
        w.update_item(2, 7, {"original_value": 100})

    from pocs.chatgpt_skills.hsbc_statement import BalanceCalibration
    new_statement = Statement.model_validate(dict(period_start=today-timedelta(days=2),
        statement_date=today-timedelta(days=1), components=[
            dict(ref="savings-hkd", kind="SAVINGS", currency="HKD", opening="50", closing="50"),
            dict(ref="savings-usd", kind="SAVINGS", currency="USD", opening="20", closing="20"),
            dict(ref="term-hkd", kind="TIME_DEPOSIT", currency="HKD", closing="2000",
                 maturity_date=today+timedelta(days=30), annual_rate_percent="2.3")]))
    monkeypatch.setattr(u, "parse_one_statement", lambda raw, bound: new_statement)
    with db() as s:
        pdf = u.preview_statement(s, 2, b"second synthetic fixture")
        u.commit_statement(s, 2, pdf["preview_token"], pdf["fingerprint"], pdf["required_confirmation"])
    cal = BalanceCalibration(balance_date=str(today), savings_hkd="100", savings_usd="0", term_hkd="2000")
    same_day = notice("f", "5", today, statement_ref="savings-hkd")
    later = notice("b", "10", today+timedelta(days=1), statement_ref="savings-hkd")
    observed = [same_day]
    monkeypatch.setattr(u, "_bank_notices", lambda *args: iter(observed))
    with db() as s:
        before = s.query(WealthItemSnapshot).count()
        pre = u.preview_calibration(s, 2, cal)
        assert pre["projection"]["cny_total"] == "1680.00"
        assert pre["projection"]["quality"] == "USER_CONFIRMED"
        assert not pre["projection"]["applied"] and "raw_sha256" not in pre
        assert s.query(WealthItemSnapshot).count() == before
    args = pre["preview_token"], pre["fingerprint"], pre["required_confirmation"]
    with db() as s:
        with pytest.raises(ValueError, match="CONFIRMATION_REQUIRED"):
            u.commit_statement(s, 2, args[0], args[1], u._confirm(args[1]))
        assert not u.commit_statement(s, 2, *args)["replayed"]
    with db() as s:
        assert u.commit_statement(s, 2, *args)["replayed"]
        assert s.query(WealthItemSnapshot).count() == before + 1
        assert s.get(WealthItem, 7).current_value == 7
        last = u._latest(s, 2)
        assert last["statement"]["statement_date"] == str(today-timedelta(days=1))
        assert "raw_sha256" not in last
        assert u.snapshot_basis(s, s.get(WealthItem, 7), last["snapshot_id"])["balance_source"] == "USER_CONFIRMED_CALIBRATION"
        observed.extend([later, notice("c", "3", today, statement_ref="savings-hkd")])
        projected = u._record_projection(s, 2, last, today+timedelta(days=1))
        assert projected["cny_total"] == Decimal("1688.00")
        assert projected["applied"] == [later.event_ref]
        assert "HSBC_CALIBRATION_SAME_DAY_NOTICE_UNVERIFIED" in projected["issues"]


def test_hsbc_scheduler_is_separate_and_explicit():
    from types import SimpleNamespace
    from backend.services.consumption.gmail_sync import SyncRuntime, register_scheduler

    jobs = {}
    runtime = object.__new__(SyncRuntime)
    runtime.cron = True
    runtime.contract = "bound-fixture"
    runtime.hsbc_source = {"enabled": True, "discover_after_ms": 1767225600000, "poll_minutes": 5}
    scheduler = SimpleNamespace(add_job=lambda func, **args: jobs.update({args["id"]: args}))
    register_scheduler(scheduler, runtime)
    assert jobs["daily_consumption_gmail"]["trigger"].fields[5].__str__() == "9"
    assert jobs["hsbc_notification_poll"]["minutes"] == 5
    assert jobs["hsbc_notification_poll"]["max_instances"] == 1
    runtime.hsbc_source.pop("poll_minutes")
    jobs.clear()
    register_scheduler(scheduler, runtime)
    assert set(jobs) == {"daily_consumption_gmail"}


def test_matured_deposit_does_not_double_count_its_possible_redemption():
    record = statement()
    after_maturity = notice("d", "2000", date(2025, 4, 1))
    replay = reconcile_notices(record, [after_maturity], as_of=date(2025, 4, 2))
    assert replay["quality"] == "GAP_OR_STALE"
    assert not replay["applied"]
    assert {"TIME_DEPOSIT_MATURITY_UNVERIFIED", "NOTICE_AFTER_UNVERIFIED_MATURITY"} <= set(replay["issues"])
    assert replay["balances"] == {"cash-hkd": 320, "cash-usd": 45, "term-hkd": 2000}


def test_poll_health_uses_only_bound_database_path(tmp_path):
    import json
    import time
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from backend.services.portfolio_history.hsbc_balance import poll_health_path
    from backend.services.portfolio_history.hsbc_statement_update import _poll_issue

    root = tmp_path.resolve()
    (root / "data").mkdir()
    (root / "run").mkdir()
    db = root / "data" / "fixture.db"
    status = poll_health_path(db)
    with Session(create_engine("sqlite:///" + str(db))) as s:
        assert _poll_issue(s) == "HSBC_NOTICE_POLL_UNVERIFIED"
        status.write_text(json.dumps(dict(state="OK", valid_until_ms=int(time.time() * 1000) + 10000)))
        status.chmod(0o600)
        assert _poll_issue(s) is None
        status.write_text(json.dumps(dict(state="PARTIAL", valid_until_ms=0)))
        assert _poll_issue(s) == "HSBC_NOTICE_POLL_FAILED"


def test_date_only_debit_sorted_before_credit_replays_same_valid_daily_balance():
    s = statement()
    day = date(2025, 2, 1)
    debit = notice("a", "-11250.00", day)
    credit = notice("b", "11250.54", day)
    for items in ([debit, credit], [credit, debit], [debit, credit, credit]):
        replay = reconcile_notices(s, items, as_of=day)
        assert replay["balances"]["cash-hkd"] == Decimal("320.54")
        assert replay["applied"] == [debit.event_ref, credit.event_ref]
        assert replay["quality"] == "REFERENCE"
        assert not replay["issues"]


def test_negative_daily_net_is_not_applied_or_repaired_by_future_credit():
    s = statement()
    day = date(2025, 2, 1)
    later = date(2025, 2, 2)
    items = [notice("a", "-500", day), notice("b", "100", day), notice("c", "1000", later)]
    replay = reconcile_notices(s, items, as_of=later)
    assert replay["balances"]["cash-hkd"] == Decimal("320")
    assert not replay["applied"]
    assert "NOTICE_NEGATIVE_SAVINGS_UNVERIFIED" in replay["issues"]


def test_read_projection_imports_without_optional_pdf_package(monkeypatch):
    import importlib
    import sys

    monkeypatch.setitem(sys.modules, "pypdf", None)
    monkeypatch.delitem(sys.modules, "backend.services.portfolio_history.hsbc_statement", raising=False)
    imported = importlib.import_module("backend.services.portfolio_history.hsbc_statement")
    assert callable(imported.parse_one_statement)
