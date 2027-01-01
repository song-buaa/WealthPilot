"""Synthetic ledger/run fixtures only. No account, job, credential or provider."""

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import sqlite3

import pytest

from backend.services.daily_wealth import opening_reference as opening
from backend.services.broker_sync.position_upsert_service import _closed_wallet_zero, BROKER_TO_PLATFORM
from backend.services.action.ownership import stored_account_ref
from backend.services.portfolio_history import daily_state as state


DAY = state.ANNUAL_BOUNDARY_DAY


def _registered():
    return dict(
        source="binance_spot_account",
        complete=True,
        unvalued_assets=[],
        outside_scope=[],
        balance_inventory=[dict(asset="ZZ", free="0", locked="0", quantity="0")],
        binance_valuation=dict(
            status="RECONCILED",
            positions_counted_once=True,
            price_complete=True,
            scope_completeness="REGISTERED_WALLETS_RECONCILED",
            assets=dict(
                USDT=dict(
                    source_status="RECONCILED",
                    spot_quantity="10",
                    earn_quantity="4",
                    um_equity="2",
                    quantity="16",
                )
            ),
        ),
    )


def _unit(symbol="USDT:CRYPTO"):
    return dict(
        symbol=symbol,
        broker="binance",
        broker_security_type="SPOT_ASSET",
        currency="USDT",
        current_price="1",
        quantity=16,
        segment="投资",
        fx_rate_to_cny=7,
        market_value_cny=112,
        fx_quality="current",
        fx_rate_date="2026-12-31",
        valuation_fx={"fetched_at": "2026-12-31T10:00:00+08:00"},
    )


@pytest.mark.parametrize(
    "failure",
    [
        "none",
        "incomplete",
        "valuation",
        "duplicated",
        "earn",
        "leftover",
        "index",
        "future_fx",
        "future_mark",
        "quantity",
        "wrong_fx",
        "duplicate",
        "price",
        "scope",
        "unpriced",
    ],
)
def test_closed_inventory_and_reference_qualifications(failure):
    subject = _registered()
    rows = [_unit(), dict(_unit("ZZ:CRYPTO"), quantity=5, market_value_cny=35)]
    marks = {"USDT:CRYPTO": (16, 1, 16, "USDT")}
    wallet = subject["binance_valuation"]
    if failure == "incomplete":
        subject["complete"] = False
    if failure == "valuation":
        wallet["status"] = "PARTIAL"
    if failure == "duplicated":
        wallet["assets"]["USDT"]["um_equity"] = "4"
    if failure == "earn":
        subject["wallet_flexible_positions"] = {"ZZ": {"total": 1}}
    if failure == "leftover":
        subject["balance_inventory"][0]["free"] = "1"
    if failure == "index":
        wallet["assets"]["NEW"] = {"quantity": "1"}
    if failure == "future_fx":
        rows[0]["fx_rate_date"] = DAY.isoformat()
    if failure == "future_mark":
        rows[0]["price_as_of"] = state.boundary(DAY).isoformat()
    if failure == "quantity":
        rows[0]["quantity"] = 15
    if failure == "wrong_fx":
        rows[0]["fx_rate_to_cny"] = "8.0"
    if failure == "duplicate":
        rows.append(rows[0])
    if failure == "price":
        rows[0]["current_price"] = ".6"
    if failure == "scope":
        subject["outside_scope"] = ["opaque"]
    if failure == "unpriced":
        subject["unvalued_assets"].append(dict(asset="ZZ"))
    if failure == "none":
        assert opening._value_inventory(rows, marks, subject, "binance", DAY) == Decimal("112")
    else:
        with pytest.raises(ValueError):
            opening._value_inventory(rows, marks, subject, "binance", DAY)


def test_retirement_requires_the_native_row_and_absent_product():
    m = _registered()
    for field in ("locked", "quantity", "free"):
        altered = deepcopy(m)
        altered["balance_inventory"][0][field] = "0.01"
        assert not _closed_wallet_zero(altered, "ZZ:CRYPTO", "SPOT_ASSET")
    assert not _closed_wallet_zero(m, "ZZ:US", "SPOT_ASSET")
    assert not _closed_wallet_zero(m, "ZZ:CRYPTO", "CRYPTO_SPOT")
    assert not _closed_wallet_zero(dict(m, balance_inventory=[]), "ZZ:CRYPTO", "SPOT_ASSET")
    assert not _closed_wallet_zero(
        dict(m, balance_inventory=m["balance_inventory"] * 2), "ZZ:CRYPTO", "SPOT_ASSET"
    )


def test_exact_inventory_does_not_follow_newest_or_change_owners():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "create table position_snapshot_runs (id,broker,portfolio_id,account_id,finished_at,position_count,context_json,status)"
    )
    conn.execute(
        "create table position_snapshots (run_id,broker,account_id,symbol,quantity,current_price,market_value,currency)"
    )
    stamp = datetime(2026, 12, 31, 14, tzinfo=timezone.utc)
    for num in (11, 12):
        conn.execute(
            "insert into position_snapshot_runs values(?,'tiger',2,'mock',?,1,'{}','success')",
            (num, stamp.isoformat()),
        )
        conn.execute(
            "insert into position_snapshots values(?,'tiger','mock','A:US',?,2,?,'USD')", (num, num, num * 2)
        )
    claim = SimpleNamespace(broker="tiger", broker_account_id="mock", platform=BROKER_TO_PLATFORM["tiger"])
    owner = dict(
        source_ref="position-sync-run:11",
        account_synced_at=stamp.isoformat(),
        account_ref=stored_account_ref(2, claim),
    )
    assert opening._book(conn, 2, owner, stamp)[1]["A:US"][0] == 11
    for bad in (
        dict(owner, account_ref="another"),
        dict(owner, source_ref="position-sync-run:011"),
        dict(owner, source_ref="position-sync-run:13"),
    ):
        with pytest.raises(ValueError):
            opening._book(conn, 2, bad, stamp)
    with pytest.raises(ValueError):
        opening._book(conn, 7, owner, stamp)
    conn.close()


def test_savings_conversion_requires_all_unique_legs_and_cutoff():
    leg = dict(
        currency="HKD",
        amount="100",
        cny_amount="90",
        ref="term",
        fx=dict(rate_date="2026-12-30", rate="0.9", fetched_at="2026-12-31T02:00:00+08:00"),
    )
    fact = dict(boundary_cny_amount="90", boundary_quality="ESTIMATE")
    m = dict(
        item_type="bank_cash",
        kind="asset",
        currency="MULTI",
        included_in_net_worth=True,
        already_investment_accounted=False,
        current_value=90,
        bank_balance=dict(confirmed_at="2026-12-30T11:00:00+08:00", components=[leg]),
    )
    assert opening._deposit(m, fact, DAY) == 90
    for mistake in [
        dict(m, already_investment_accounted=True),
        dict(m, included_in_net_worth=False),
        dict(m, bank_balance=dict(m["bank_balance"], components=[leg, leg])),
        dict(
            m, bank_balance=dict(m["bank_balance"], components=[dict(leg, fx=dict(leg["fx"], rate="0.95"))])
        ),
        dict(m, bank_balance=dict(m["bank_balance"], confirmed_at=state.boundary(DAY).isoformat())),
    ]:
        with pytest.raises(ValueError):
            opening._deposit(mistake, fact, DAY)


def test_single_pillar_correction_retains_core_and_missing_qualification():
    original = dict(annual_registered_wealth={"items": [dict(source_ref="old")]})
    extra = dict(
        source_ref="new",
        item_type="basic_pension",
        scope="RETIREMENT",
        currency="CNY",
        included_in_core_wealth=False,
        already_investment_accounted=False,
        boundary_quality="ESTIMATE",
        amendment_source=dict(captured_at="2027-01-01T02:01:00+00:00"),
        reviewed_source_sha256="a" * 64,
        amount_semantics="personal_account_balance",
        boundary_cny_amount="12.34",
        registered_cny_amount="12.34",
        effective_at="2026-12-31",
        source_effective_at=state.boundary(DAY).isoformat(),
        source_observed_at="2027-01-01T02:00:00+00:00",
    )

    def envelope(*entries):
        return dict(annual_registered_wealth={"items": [dict(source_ref="old"), *entries]})

    rows = opening._supplements(original, envelope(extra))
    receipt = dict(
        reference={},
        summary=dict(
            core_net_worth_cny_minor=25,
            pension_benefit_cny_minor=50,
            extended_net_worth_cny_minor=75,
            ordinary_investable_cny_minor=None,
        ),
        html_presentation=dict(
            pension_registered=50, pension=[dict(label="第1支柱", items=[dict(value=50)], value=50)]
        ),
    )
    opening.apply_review(receipt, dict(revision=2, evidence_sha256="b" * 64, reviewed_pensions=rows))
    assert receipt["summary"] == dict(
        core_net_worth_cny_minor=25,
        pension_benefit_cny_minor=1284,
        extended_net_worth_cny_minor=1309,
        ordinary_investable_cny_minor=None,
    )
    assert receipt["html_presentation"]["pension"][0]["value"] == 1284
    for bad in (
        dict(extra, boundary_quality="UNKNOWN"),
        dict(extra, already_investment_accounted=True),
        dict(extra, included_in_core_wealth=True),
        dict(extra, reviewed_source_sha256=None),
        dict(extra, registered_cny_amount="13.34"),
        dict(extra, currency="USD"),
        dict(extra, source_observed_at="2027-01-02T00:00:00+00:00"),
    ):
        with pytest.raises(ValueError):
            opening._supplements(original, envelope(bad))
    with pytest.raises(ValueError):
        opening._supplements(original, envelope(extra, extra))


def test_review_does_not_change_immutable_history_or_reapply():
    record = dict(
        reference={},
        summary=dict(
            pension_benefit_cny_minor=100, core_net_worth_cny_minor=-10, extended_net_worth_cny_minor=90
        ),
    )
    proof = dict(revision=2, evidence_sha256="b" * 64, reviewed_pensions=[dict(value=20)])
    opening.apply_review(record, proof)
    assert record["summary"]["extended_net_worth_cny_minor"] == 110
    assert record["summary"]["core_net_worth_cny_minor"] == -10
    with pytest.raises(ValueError):
        opening.apply_review(record, proof)


def test_single_frozen_anchor_or_fail_closed():
    assert opening.bound_scope(None, None, 7, DAY, {}) == {}
    assert (
        opening.bound_scope("db", "contract", 7, date(2026, 1, 1), {"annual_report_scope": {"revision": 1}})
        == {}
    )


@pytest.mark.parametrize("side", ("foreign_owner", "wrong_digest", "old_link", "unknown_scope"))
def test_six_rows_cannot_be_borrowed_from_another_receipt(monkeypatch, side):
    from contextlib import contextmanager

    scope = dict(denominator=opening.REGISTERED_LIQUID_ASSETS, evidence_sha256="a" * 64, revision=1)
    ref = dict(u1_ref="asset-view:v1:107", u1_payload_sha256="b" * 64, wealth_binding=state.ANNUAL_BINDING)

    @contextmanager
    def reader(*args):
        yield object(), (9 if side == "foreign_owner" else 7)

    monkeypatch.setattr(state, "_reader", reader)
    monkeypatch.setattr(
        state,
        "read_boundary",
        lambda *a, **kw: dict(
            evidence_sha256="0" * 64 if side == "wrong_digest" else "a" * 64,
            payload=dict(
                reference={
                    **ref,
                    "wealth_binding": "invalid" if side == "unknown_scope" else state.ANNUAL_BINDING,
                }
            ),
        ),
    )
    view = dict(
        annual_report_scope=scope,
        daily_wealth_annual_u1=dict(
            u1_ref="asset-view:v1:107", u1_payload_sha256=("e" if side == "old_link" else "b") * 64
        ),
    )
    with pytest.raises(ValueError):
        opening.bound_scope("db", "contract", 7, DAY, view)


def test_only_positive_qualified_prices_and_finite_cny():
    row = _unit()
    for amt in ("NaN", "Infinity", "-Infinity", True):
        with pytest.raises(ValueError):
            opening._value(amt)
    with pytest.raises(ValueError):
        opening._value_inventory([row], {"missing": (1, 1, 1, "CNY")}, {}, "tiger", DAY)
    with pytest.raises(ValueError):
        opening._value_inventory([row], {"USDT:CRYPTO": (16, 1, 16, "USDT")}, {}, "tiger", DAY)


def test_first_annual_revision_has_its_own_evidence_without_a_late_review(monkeypatch):
    from contextlib import contextmanager
    from app import asset_views

    ref = dict(u1_ref="asset-view:v1:107", u1_payload_sha256="b" * 64, wealth_binding=state.ANNUAL_BINDING)
    first = dict(revision=1, evidence_sha256="a" * 64, payload=dict(reference=ref))
    frozen = dict(totals={}, captured_at="2027-01-01T00:10:00+08:00")

    @contextmanager
    def reader(*args):
        yield SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchone=lambda: ("frozen",))), 7

    monkeypatch.setattr(state, "_reader", reader)
    monkeypatch.setattr(state, "read_boundary", lambda *a, **kw: first)
    monkeypatch.setattr(asset_views, "decode", lambda raw: frozen)
    view = dict(
        **frozen,
        annual_report_scope=dict(revision=1, evidence_sha256=first["evidence_sha256"]),
        daily_wealth_annual_u1={key: ref[key] for key in ("u1_ref", "u1_payload_sha256")},
    )
    scope = opening.bound_scope("db", "contract", 7, DAY, view)
    observation = dict(reference={}, summary={})
    opening.apply_review(observation, scope)
    assert observation["reference"] == {"annual_revision": 1, "annual_evidence_sha256": first["evidence_sha256"]}
    assert observation["summary"] == {}
