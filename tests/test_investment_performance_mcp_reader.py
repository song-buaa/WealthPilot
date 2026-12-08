"""Exercise D's bound SQLite adapter with a stand-in for the pending C API."""
import hashlib
from decimal import Decimal
import sqlite3
import sys
from types import ModuleType

import pytest
from pydantic import BaseModel
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from app.models import Portfolio
from pocs.chatgpt_skills import reader
from pocs.chatgpt_skills.contracts import InvestmentPerformanceQuery


REQUEST = {"period": {"preset": {"kind": "ytd"}}, "dimension": "portfolio"}
C_MODULE = "backend.services.portfolio_history.period_performance"
C_CONTRACTS = "backend.services.portfolio_history.period_performance_contracts"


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
    contracts.PerformanceRequest = InvestmentPerformanceQuery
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
