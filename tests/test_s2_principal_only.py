"""Synthetic isolated capital accounting only. No exchange or write adapter."""
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from backend.services.action import m6_capital, m6_earn, s2_principal_only as view
from backend.services.action.models import AuditLog
from backend.services.action.spot_sizing import canonical, fingerprint


@pytest.fixture
def case(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path/'isolated.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    owner = [9, "321"]
    transfer = m6_earn.Transfer(*owner, "USDT001", "subscribe", "3", "sample", "a"*64, 200)
    wallet = dict(account=owner[1], product=transfer.product, observed_at=100, spot_free="3",
                  locked_usdt="0", open_refs=[], orders_sha=fingerprint([]), earn_total="7.01")
    opening = dict(portfolio_id=owner[0], account=owner[1], event=dict(
        amount="10", effective_at=100, kind="OPENING_ALLOCATION", settled=True, event_ref="opening"))
    def add(event, row):
        with factory() as db:
            db.add(AuditLog(event_type=event, payload=canonical(row)))
            db.commit()
    add(m6_capital.OPENING_EVENT, opening)
    prior = dict(owner=owner, key="other", state="SETTLED", broker_id="1234",
                 transfer=dict(operation="subscribe", product=transfer.product, amount="7"), spot_delta="-7")
    add(m6_earn.EVENT, prior)
    claim = dict(owner=owner, key=m6_earn._key(transfer), state="CLAIMED",
                 transfer=vars(transfer), opening=wallet)
    accepted = claim | dict(state="ACCEPTED", broker_id="1235")
    add(m6_earn.EVENT, claim)
    add(m6_earn.EVENT, accepted)
    doc = dict(schema="wp.s2.single-principal.v1", opening=opening, accepted=accepted,
               prior_principal="7", prior_rewards="0", spot_withheld="0.01", source="b"*64,
               rewards="UNKNOWN", residual="UNKNOWN")
    path = tmp_path / "s2-single-principal.json"
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT", str(tmp_path / "contract.json"))
    def install():
        path.write_bytes(canonical(doc).encode())
        path.chmod(0o600)
        monkeypatch.setattr(view, "_PIN", sha256(path.read_bytes()).hexdigest())
    return SimpleNamespace(**locals())


def test_projection_once_no_income_no_redispatch(case):
    c = case
    with c.factory() as db:
        assert view.cash_pending(db, c.owner, manual=True)
        c.install()
        before = db.query(AuditLog).count()
        for _ in range(2):
            book = view.prefund_view(db, *c.owner)
            assert book.principal == 10 and book.spot_rewards == 0
            assert book.qualified_spot("0.01") == 0
            assert view.cash_pending(db, c.owner, manual=False)
            assert not view.cash_pending(db, c.owner, manual=True)
            assert m6_earn.journal(db, *c.owner)[3] == c.accepted
            assert not db.new and not db.dirty and db.query(AuditLog).count() == before
        with pytest.raises(ValueError):
            book.qualified_spot("0")
        def bridge(free):
            return m6_capital.reconciled_capital(c.opening, [], {"net_trade_usdt": Decimal(0)},
                account=c.owner[1], cash_total=book.qualified_spot(free), now=200,
                earn_principal=book.principal, earn_spot_rewards=book.spot_rewards)
        assert len(bridge("0.01")) == 1
        with pytest.raises(ValueError, match="BRIDGE"):
            bridge("0.01000001")
    def forbidden(*args):
        raise AssertionError("transfer must not be dispatched")
    assert m6_earn.dispatch_once(c.factory, c.transfer, qualify=lambda _: True, send=forbidden,
                                clock=lambda: 101) == ("ACCEPTED", "1235")


@pytest.mark.parametrize("fault", ["replay", "issuer", "claim", "broker", "new_pending", "source",
                                    "permissions", "tamper", "residual", "rewards", "opening", "prior"])
def test_no_generic_clearance(case, fault):
    c = case
    if fault == "issuer": c.doc["accepted"] = c.accepted | {"owner": [8, "321"]}
    if fault == "rewards": c.doc["rewards"] = "OBSERVED"
    if fault == "residual": c.doc["residual"] = "0"
    if fault == "opening": c.doc["opening"] = c.opening | {"receipt_sha256": "d"*64}
    if fault == "prior": c.doc["prior_principal"] = "6"
    c.install()
    if fault == "replay": c.add(m6_earn.EVENT, c.accepted)
    if fault == "claim": c.add(m6_earn.EVENT, c.claim)
    if fault == "broker": c.add(m6_earn.EVENT, c.prior | {"broker_id": c.accepted["broker_id"]})
    if fault == "new_pending": c.add(m6_earn.EVENT, c.claim | {"key": "another"})
    if fault == "source": c.path.unlink()
    if fault == "permissions": c.path.chmod(0o644)
    if fault == "tamper": c.path.write_bytes(c.path.read_bytes()+b" ")
    with c.factory() as db:
        assert view.cash_pending(db, c.owner, manual=True)
        if fault != "new_pending":
            assert view.cash_pending(db, c.owner, manual=False)


def test_later_full_resolution_does_not_double_principal(case):
    case.install()
    case.add(m6_earn.EVENT, case.accepted | {"state": "SETTLED", "spot_delta": "-3"})
    with case.factory() as db:
        v = view.prefund_view(db, *case.owner)
        assert v.principal == 10 and v.evidence is None and v.spot_withheld == 0
        assert v.spot_rewards == 0
