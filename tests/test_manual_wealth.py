"""Manual valuation mutations against isolated SQLite only."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
import json

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.manual_wealth_schema import DDL
from app.models import Portfolio, Position, WealthItem, WealthItemSnapshot, WealthSnapshot
from backend.services import manual_wealth as m
from backend.services import wealth_service as w


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + str(tmp_path / "isolated.db"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as s:
        s.execute(text(DDL))
        s.add(Portfolio(id=1, name="fixture"))
        for index, typ in enumerate(["personal_pension"] * 3 + ["bank_cash", "housing_fund",
                "enterprise_annuity", "pension_insurance", "basic_pension", "bank_cash"], 1):
            category, included = w.ASSET_TYPES[typ]
            s.add(WealthItem(id=index, portfolio_id=1, kind="ASSET", name=f"sample {index}",
                             category=category, item_type=typ, currency="HKD" if index == 4 else "CNY",
                             current_value=8, original_value=10 if index == 4 else 8,
                             fx_rate_to_cny=.8 if index == 4 else 1, source_type="PDF",
                             notes="never return this", value_as_of=date(2020, 1, 1),
                             included_in_net_worth=included))
        s.flush()
        owner = dict(schema_version="wealthpilot.owner-scope.v1", portfolio_id=1, pension_links={},
                     dispositions={f"wealth:{i}": {"reason": "PENSION"} for i in (1, 2, 3)},
                     registered_bank_identities={
                         f"wealth:{i}": w.registered_bank_identity(s.get(WealthItem, i)) for i in (4, 9)})
    path = tmp_path.resolve() / "owner"
    path.write_text(json.dumps(owner))
    path.chmod(0o600)
    monkeypatch.setenv("WEALTHPILOT_INVESTABLE_EVIDENCE_FILE", str(path))
    monkeypatch.setenv("WEALTHPILOT_FX_DAILY_CACHE", str(tmp_path / "daily.json"))
    monkeypatch.setattr(w.fx_service, "convert", lambda amount, *args:
                        (amount * .9, .9, datetime.now(m.BJT).date().isoformat()))
    monkeypatch.setattr(m, "_pending", {})
    return factory


def read(db, ids):
    items = [{"id": i} for i in ids]
    with db() as s:
        m.enrich_items(s, 1, items)
    return items


def updates(db, ids):
    return [dict(asset_ref=r["asset_ref"], record_version=r["record_version"],
                 original_value="12.50", currency="HKD" if r["id"] == 4 else "CNY",
                 value_as_of="2021-01-01", update_source="SCREENSHOT") for r in read(db, ids)]


def show(db, *ids):
    with db() as s:
        return m.preview(s, 1, updates(db, ids))


def save(db, p, pid=1):
    with db() as s:
        return m.commit(s, pid, p["preview_token"], p["fingerprint"], p["required_confirmation"])


def counts(db):
    with db() as s:
        return (s.query(WealthItemSnapshot).count(), s.query(WealthSnapshot).count(),
                s.execute(text("SELECT count(*) FROM manual_wealth_receipts")).scalar())


def test_three_atomic_restart_retry_and_audit(db):
    p = show(db, 1, 2, 3)
    assert "never return" not in str(p)
    assert counts(db) == (0, 0, 0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: save(db, p), range(2)))
    assert sorted(r["replayed"] for r in results) == [False, True]
    m._pending.clear()
    r = save(db, p)
    assert r["replayed"] and counts(db) == (3, 0, 1)
    for row in read(db, [1, 2, 3]):
        assert row["audit_ref"] == r["audit_ref"] and row["last_update_source"] == "SCREENSHOT"
    with db() as s:
        assert s.query(WealthItem).filter_by(current_value=12.5).count() == 3


def test_currency_identity_and_types(db):
    assert all(r["update_eligible"] for r in read(db, range(1, 10)))
    assert show(db, 7)["items"][0]["amount_basis"] == "CUMULATIVE_PREMIUM_PAID"
    with db() as s:
        original = w.registered_bank_identity(s.get(WealthItem, 4))
    p = show(db, 4)
    assert p["items"][0]["change_original"] == "2.50"
    save(db, p)
    with db() as s:
        bank = s.get(WealthItem, 4)
        assert w.registered_bank_identity(bank) == original
        assert (bank.currency, bank.original_value, bank.current_value, bank.fx_rate_to_cny) == ("HKD", 12.5, 11.25, .9)
        snap = s.query(WealthItemSnapshot).one()
        assert snap.value == 11.25 and snap.created_at.date() > snap.value_as_of
        assert bank.source_type == "PDF" and bank.notes == "never return this"


@pytest.mark.parametrize("change", [dict(kind="LIABILITY"), dict(sync_mode="API"),
    dict(already_investment_accounted=True), dict(source_type="API"), dict(name="sample 2"),
    dict(portfolio_id=99), dict(notes="changed"), dict(item_type="other_asset")])
def test_recheck(db, change):
    p = show(db, 1, 4)
    with db.begin() as s:
        s.query(WealthItem).filter_by(id=4).update(change)
    with pytest.raises(ValueError, match="INELIGIBLE"):
        save(db, p)
    assert counts(db) == (0, 0, 0)


def test_version_and_position_link(db):
    p = show(db, 1)
    with db.begin() as s:
        s.get(WealthItem, 1).original_value = 20
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        save(db, p)
    with db.begin() as s:
        s.add(Position(portfolio_id=1, platform="test", asset_class="test", name="Sample 1"))
    assert not read(db, [1])[0]["update_eligible"]


def test_confirmation_and_expiry(db, monkeypatch):
    p = show(db, 1)
    for value in [True, "", "确认", "other"]:
        with pytest.raises(ValueError, match="CONFIRMATION_REQUIRED"):
            save(db, dict(p, required_confirmation=value))
    with pytest.raises(ValueError, match="CONTENT_CHANGED"):
        save(db, p, 2)
    with pytest.raises(ValueError, match="CONTENT_CHANGED"):
        save(db, dict(p, fingerprint="a"*64, required_confirmation=m._confirmation("a"*64)))
    tick = m.time.monotonic()
    monkeypatch.setattr(m.time, "monotonic", lambda: tick + 901)
    with pytest.raises(ValueError, match="PREVIEW_EXPIRED"):
        save(db, p)
    assert counts(db) == (0, 0, 0)


def test_rollback_last_write(db):
    p = show(db, 1, 2, 3)
    with db.begin() as s:
        s.execute(text("CREATE TRIGGER refuse BEFORE INSERT ON manual_wealth_receipts "
                       "BEGIN SELECT RAISE(ABORT,'unavailable'); END"))
    with pytest.raises(ValueError, match="STORAGE_UNAVAILABLE"):
        save(db, p)
    assert counts(db) == (0, 0, 0)
    with db() as s:
        assert s.query(WealthItem).filter_by(current_value=8).count() == 9


def test_bad_fields_no_fx_and_missing_evidence(db, monkeypatch):
    u = updates(db, [4])[0]
    with db() as s:
        for patch in [dict(currency="CNY"), dict(original_value="NaN"), dict(original_value="-1"),
                      dict(value_as_of="2019-01-01"), dict(name="replacement"), dict(original_value="1.001")]:
            with pytest.raises(ValueError):
                m.preview(s, 1, [dict(u, **patch)])
        with pytest.raises(ValueError, match="INVALID_INPUT"):
            m.preview(s, 1, [u, u])
        monkeypatch.setattr(w.fx_service, "convert", lambda *a: (1, 1, "stale"))
        with pytest.raises(ValueError, match="FX_UNAVAILABLE"):
            m.preview(s, 1, [u])
        monkeypatch.delenv("WEALTHPILOT_INVESTABLE_EVIDENCE_FILE")
        with pytest.raises(ValueError, match="INELIGIBLE"):
            m.preview(s, 1, [u])


def test_authorized_backend_real_service_and_read_only_reader(db, monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app import database
    from backend.api import wealth
    monkeypatch.setenv("DEMO_ACCESS_PASSWORD", "isolated-tests-only")
    from backend.core import demo_mode
    from pocs.chatgpt_skills.reader import _read_details

    token = tmp_path / "private"
    token.write_text("m" * 40)
    token.chmod(0o600)
    monkeypatch.setenv("WEALTHPILOT_MANUAL_WEALTH_TOKEN_FILE", str(token))
    monkeypatch.delenv("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE", raising=False)
    monkeypatch.setattr(wealth, "_pid", lambda: 1)
    monkeypatch.setattr(demo_mode, "PUBLIC_DEMO_MODE", False)
    monkeypatch.setattr(database, "get_session", db)
    monkeypatch.setattr(w, "get_session", db)
    app = FastAPI()
    app.include_router(wealth.router, prefix="/api/wealth")
    api = TestClient(app, headers={"Authorization": "Bearer " + token.read_text(), "X-WealthPilot-Portfolio": "1"})
    url = "/api/wealth/manual-update/"
    path = tmp_path / "isolated.db"

    def pension():
        with db() as s:
            return w.get_retirement_overview(s, 1, position_quality=lambda _: (None, []))

    before = pension()
    totals = w._manual_totals(1)
    body = updates(db, [1, 2, 3])
    live = _read_details(path, 1, "get_manual_wealth_items", {"item_id": 1}, live_maintenance=True)["items"][0]
    assert live["record_version"] == body[0]["record_version"] and live["update_eligible"]
    p = api.post(url + "preview", json={"updates": body}).json()
    assert counts(db) == (0, 0, 0)
    args = dict(preview_token=p["preview_token"], fingerprint=p["fingerprint"], confirmation=p["required_confirmation"])
    assert api.post(url + "commit", json=dict(args, original_value="0")).status_code == 422
    receipt = api.post(url + "commit", json=args).json()
    assert not receipt["replayed"] and api.post(url + "commit", json=args).json()["replayed"]
    row = _read_details(path, 1, "get_manual_wealth_items", {"item_id": 1}, live_maintenance=True)["items"][0]
    assert row["audit_ref"] == receipt["audit_ref"] and row["current_value"] == 12.5
    after = pension()
    assert after["record_count"] == before["record_count"]
    assert after["registered_amount_cny_minor"] - before["registered_amount_cny_minor"] == 1350
    assert w._manual_totals(1)["non_investment_assets"] == totals["non_investment_assets"]


def test_premium_basis_must_be_confirmed_and_replayed_exactly(db):
    p = show(db, 7)
    assert p["items"][0]["previous_amount_basis"] == "UNKNOWN"
    assert "累计实缴保费" in p["required_confirmation"]
    wrong = dict(p, required_confirmation=m._confirmation(p["fingerprint"]))
    with pytest.raises(ValueError, match="CONFIRMATION_REQUIRED"):
        save(db, wrong)
    save(db, p)
    with pytest.raises(ValueError, match="CONFIRMATION_REQUIRED"):
        save(db, wrong)


def test_no_provider_fallback(db, monkeypatch):
    monkeypatch.delenv("WEALTHPILOT_FX_DAILY_CACHE")
    monkeypatch.delenv("WEALTHPILOT_SQLITE_CONTRACT", raising=False)
    monkeypatch.setattr(w.fx_service, "convert", lambda *a: pytest.fail("no provider"))
    with pytest.raises(ValueError, match="FX_UNAVAILABLE"):
        show(db, 4)
