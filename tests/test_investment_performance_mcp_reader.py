"""Exercise D's bound SQLite adapter with a stand-in for the pending C API."""
import hashlib
from decimal import Decimal
import sqlite3
import sys
from types import ModuleType

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from app.models import Portfolio
from pocs.chatgpt_skills import reader


REQUEST = {"period": {"preset": {"kind": "ytd", "selection": "current"}}, "dimension": "portfolio"}
C_MODULE = "backend.services.portfolio_history.period_performance"
C_CONTRACTS = "backend.services.portfolio_history.period_performance_contracts"


class RequestFixture(BaseModel):
    model_config = ConfigDict(extra="forbid")
    period: dict
    dimension: str
    account_ref: str | None = None


class ResultFixture(BaseModel):
    fixture_gain: Decimal
    fixture_rate: Decimal
    fixture_unknown: Decimal | None


@pytest.fixture
def isolated_db(tmp_path):
    path = tmp_path / "investment-fixture.db"
    engine = create_engine(f"sqlite:///{path}")
    Portfolio.__table__.create(engine)
    with Session(engine) as session:
        session.add(Portfolio(id=17, name="bound fixture"))
        session.commit()
    engine.dispose()
    return path


def install_c_fixture(monkeypatch, query):
    service, contracts = ModuleType(C_MODULE), ModuleType(C_CONTRACTS)
    service.query_performance = query
    contracts.PerformanceRequest = RequestFixture
    monkeypatch.setitem(sys.modules, C_MODULE, service)
    monkeypatch.setitem(sys.modules, C_CONTRACTS, contracts)


def test_readonly_snapshot_keeps_owner_precision_and_database(isolated_db, monkeypatch):
    before = hashlib.sha256(isolated_db.read_bytes()).digest()

    def query(session, portfolio_id, request):
        assert portfolio_id == 17 and request.dimension == "portfolio"
        connection = session.connection().connection.driver_connection
        assert connection.in_transaction and not session.autoflush
        assert session.execute(text("PRAGMA query_only")).scalar_one() == 1
        with pytest.raises(DatabaseError):
            session.execute(text("UPDATE portfolios SET name='attempted change'"))
        # Authorizer protection is independently tested above. Also prove that
        # the SQLite connection itself was opened mode=ro for the bound file.
        connection.set_authorizer(None)
        connection.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("UPDATE portfolios SET name='attempted change'")
        connection.execute("PRAGMA query_only=ON")
        return ResultFixture(fixture_gain=Decimal("123.45678901234567890"),
                             fixture_rate=Decimal("0.01234567891234567"), fixture_unknown=None)

    install_c_fixture(monkeypatch, query)
    assert reader.read_investment_performance(isolated_db, 17, REQUEST) == {
        "fixture_gain": "123.45678901234567890", "fixture_rate": "0.01234567891234567", "fixture_unknown": None,
    }
    assert hashlib.sha256(isolated_db.read_bytes()).digest() == before


def test_missing_portfolio_is_rejected_before_c(isolated_db, monkeypatch):
    install_c_fixture(monkeypatch, lambda *_: pytest.fail("Missing portfolio reached C"))
    with pytest.raises(reader.ReadError, match="PORTFOLIO_NOT_FOUND"):
        reader.read_investment_performance(isolated_db, 99, REQUEST)


@pytest.mark.parametrize("synthetic", [False, True])
def test_worker_uses_only_private_config_for_dispatch(isolated_db, monkeypatch, capsys, synthetic):
    import io
    import json
    import logging
    import os
    from unittest.mock import patch

    from pocs.chatgpt_skills import worker

    seen = []

    def query(session, portfolio_id, request):
        seen.append((portfolio_id, request.account_ref))
        if request.account_ref:
            raise ValueError("PERFORMANCE_ACCOUNT_NOT_FOUND")
        return ResultFixture(fixture_gain=Decimal("1.23456789"), fixture_rate=Decimal("0.01999"),
                             fixture_unknown=None)

    install_c_fixture(monkeypatch, query)
    config = isolated_db.with_suffix(".json")
    config.write_text(json.dumps({"database_path": str(isolated_db), "portfolio_id": 17}))
    argv = ["worker.py", "--real-config", str(config), "--portfolio-id", "88"]
    if synthetic:
        argv.append("--synthetic-input")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    calls = [REQUEST, {**REQUEST, "portfolio_id": 88},
             {**REQUEST, "dimension": "account", "account_ref": "account_" + "a" * 20}]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(
        json.dumps({"operation": "get_investment_performance", "arguments": args}) for args in calls)))
    before = isolated_db.read_bytes()
    original_mask = os.umask(0o077)
    try:
        with patch.dict(os.environ):
            worker.main()
    finally:
        os.umask(original_mask)
    replies = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert isolated_db.read_bytes() == before and len(replies) == 3
    if synthetic:
        assert not seen and all(not reply["ok"] for reply in replies)
    else:
        assert seen == [(17, None), (17, "account_" + "a" * 20)]
        assert replies[0]["result"]["fixture_rate"] == "0.01999"
        assert replies[1]["error"] == "BUSINESS_OPERATION_UNAVAILABLE"
        assert replies[2]["error"] == "PERFORMANCE_ACCOUNT_NOT_FOUND"


def seed_period_contract(tmp_path, *, qualified_account):
    """Prepare temporary A/B evidence for the independent MCP SDK test."""
    from datetime import date
    import json
    from sqlalchemy import text

    from backend.services.portfolio_history import daily_state as daily
    from backend.services.portfolio_history.period_events import append_period_evidence, KINDS
    from scripts.migrate_b0_safety import write_private
    from tests.test_daily_asset_state import database, _view

    with pytest.MonkeyPatch.context() as patcher:
        path, contract, _ = database.__wrapped__(tmp_path, patcher)
    start, end = date(2026, 1, 1), date(2026, 1, 11)
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO portfolios(id, name) VALUES (8, 'other fixture')"))
        connection.execute(text("""INSERT INTO wealth_items (id,portfolio_id,kind,name,item_type,category,source_type,
                sync_mode,current_value,currency,fx_rate_to_cny,included_in_net_worth,
                already_investment_accounted,value_as_of,last_verified_at,updated_at,created_at)
                VALUES (6,7,'ASSET','fixture','bank_cash','bank','MANUAL','MANUAL',100,'CNY',
                1,1,0,'2025-12-28','2025-12-28','2025-12-28','2025-12-28')"""))
    for day, amount in ((start, "100"), (end, "211.123456")):
        from app.models import Position
        from backend.services.action.ownership import stored_account_ref
        position = Position(portfolio_id=7, broker="snowball", broker_account_id="test",
                            platform="IBKR", asset_class="Equity", name="fixture")
        ref = stored_account_ref(7, position)
        if day == start:
            with Session(engine) as db:
                db.add(position)
                db.commit()
        view = _view(day)
        view["data_quality"]["accounts"][0]["account_ref"] = ref
        for asset in view["data_quality"]["security_inputs"]:
            asset["account_ref"] = ref
        other = dict(view["data_quality"]["security_inputs"][1], id=3, symbol="QQQ:US")
        view["data_quality"]["security_inputs"].append(other)
        view["views"]["get_manual_wealth_items"]["items"][0]["current_value"] = amount
        snapshot = daily.project(day, view)
        # Explicit gold evidence for this isolated bank boundary. Ordinary B-1
        # snapshots without evidence retain their original PARTIAL status.
        bank = next(source for source in snapshot["sources"] if source["source"] == "CMB_CHAOCHAOBAO")
        if qualified_account:
            bank["accounts"][0].update(coverage="COMPLETE", reason=None,
                                       financing_coverage="NOT_APPLICABLE",
                                       settlement_coverage="NOT_APPLICABLE")
        assert daily.publish(path, contract, 7, snapshot, reason="DAILY_CAPTURE") == ("PUBLISHED", 1)
    other_contract = tmp_path / "other-contract.json"
    write_private(other_contract, {**json.loads(contract.read_text()), "portfolio_id": 8})
    for day in (start, end):
        other_view = _view(day)
        other_ref = "account_" + "f" * 20
        other_view.update(portfolio_id=8, internal={})
        other_view["views"] = {}
        other_view["data_quality"]["accounts"][0]["account_ref"] = other_ref
        for asset in other_view["data_quality"]["security_inputs"]:
            asset.update(account_ref=other_ref, symbol="OTHER:US")
        assert daily.publish(path, other_contract, 8, daily.project(day, other_view),
                             reason="DAILY_CAPTURE") == ("PUBLISHED", 1)
    statement, definition = b"synthetic statement", b"synthetic definition"
    with Session(engine) as session:
        append_period_evidence(session, 7, "CMB_CHAOCHAOBAO", "wealth:6", channel="test",
            source_sha256=hashlib.sha256(statement).hexdigest(), start=start, end=end,
            events=[{"kind": "EXTERNAL_CASH", "economic_id": "fixture1", "source_event_id": "event1",
                     "business_date": start.isoformat(), "currency": "CNY", "native_amount": "100",
                     "direction": "IN"}],
            source_document=statement, definition_document=definition,
            coverage_proof={"complete_kinds": sorted(KINDS), "identity_account_refs": ["wealth:6"],
                            "definition_sha256": hashlib.sha256(definition).hexdigest()})
    engine.dispose()
    (tmp_path / "config.json").write_text(json.dumps({"database_path": str(path),
        "database_contract_path": str(contract), "portfolio_id": 7}))
