"""Synthetic journal + independent receipts, no live reader."""
import pytest
from sqlalchemy import event

from backend.services.action import m6_capital, m6_earn
from backend.services.action.models import AuditLog
from backend.services.action.s2_allocation import bind_allocation_read
from backend.services.action.s2_owner_inputs import bind_entry_reader
from backend.services.action.spot_sizing import canonical, fingerprint
from tests.test_s8_s2_astar import NOW, OWNER, T, factory, owner_receipts, prefund_receipts  # noqa: F401


@pytest.fixture
def case(factory, prefund_receipts):
    auth, native, base = prefund_receipts
    auth["cap_usdt"] = "105"
    opening = dict(portfolio_id=OWNER[0], account=OWNER[1], receipt_sha256="1"*64,
                   event=dict(event_ref="opening", kind="OPENING_ALLOCATION",
                              amount="200", effective_at=T, settled=True))
    sub = dict(owner=OWNER, key="s", state="SETTLED", spot_delta="-199",
               transfer=dict(operation="subscribe", amount="200", product="USDT001"))
    with factory() as session:
        session.add(AuditLog(event_type=m6_capital.OPENING_EVENT, payload=canonical(opening)))
        session.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(sub)))
        session.commit()
    a = dict(spot="1", earn="200", um="0")
    b = dict(spot="31", earn="170", um="0")
    c = dict(spot="1", earn="170", um="30")
    common = dict(owner=OWNER, asset="USDT", client_id=None, amount="30", status="SETTLED",
                  history_complete=True, other_activity=False)
    redemption = dict(common, operation="REDEEM", native_ref="11", product="USDT001",
                      journal_excluded=True, opening_at=T+1, closing_at=T+2, before=a, after=b)
    move = dict(common, operation="SPOT_TO_UM", native_ref="12", opening_at=T+3, closing_at=T+5,
                before=b, after=c, funding_mode="MANUAL_PREFUND", attribution="S2_ONLY",
                native_receipt_sha256="a"*64, allocation_receipt_sha256="b"*64)
    raw = dict(tranId="12", type="MAIN_UMFUTURE", asset="USDT", status="CONFIRMED",
               amount="30", timestamp=T+4)
    native.update(wallet_settled=dict(c, earn="170.1"), um_available="30")
    facts = dict(base, native_digest=fingerprint(native), checkpoint_digest=fingerprint(opening),
                 external_tail_empty=True, prefund_rows=[raw], manual_redemptions=[redemption],
                 earn_excluded_rewards="0.1", s2_um_owned="30", m6_gap_status="KNOWN",
                 m6_reserved="170", withheld="0", occupied_s2={})
    proofs = [move]
    reader = bind_allocation_read(factory, clock=lambda: NOW,
                                  evidence_read=lambda *_: facts, proofs_read=lambda *_: proofs)
    entry = bind_entry_reader(OWNER, clock=lambda: NOW, authority_read=lambda *_: auth,
                              native_read=lambda *_: native, allocation_read=reader,
                              signal_read=lambda *_: ["signal"])
    return facts, proofs, sub, lambda: reader(OWNER, auth, native), lambda: entry(T, NOW)


def test_read_only_bridge_and_priority(case, factory):
    facts, _, _, read, entry = case
    statements = []
    event.listen(factory.kw["bind"], "before_cursor_execute",
                 lambda conn, cur, sql, *args: statements.append(sql.split()[0]))
    allocation = read()
    assert allocation["shared_sleeves"] == dict(spot="0", earn="170", um="30")
    assert allocation["shared_settled"] == "200"
    assert len(allocation["capital_events"]) == 2
    plans, book = entry()
    assert plans == ["signal"] and book["principal"] == "200" and book["eligible_cash"] == "30"
    facts.update(m6_reserved="175", withheld="1")
    assert entry()[1]["eligible_cash"] == "24"
    facts["m6_gap"] = "1"
    assert entry()[0] == []
    assert set(statements) <= {"SELECT", "BEGIN"}


@pytest.mark.parametrize("change", [
    lambda f, p: f.update(m6_gap=None, m6_gap_status="UNKNOWN"),
    lambda f, p: p[0].update(opening_at=T+1),
    lambda f, p: p[0].update(before=dict(spot="32", earn="170", um="0"),
                             after=dict(spot="2", earn="170", um="30")),
    lambda f, p: f.update(risk_passed=False),
    lambda f, p: f.update(m6_pending=True),
    lambda f, p: f.update(earn_excluded_rewards="0"),
    lambda f, p: f.update(native_digest="f"*64),
    lambda f, p: f.update(observed_at=NOW-2001),
    lambda f, p: f.update(external_tail_empty=False),
    lambda f, p: f.update(checkpoint_digest="c"*64),
    lambda f, p: f.update(s2_um_owned="31"),
    lambda f, p: f["prefund_rows"].append(f["prefund_rows"][0]),
    lambda f, p: f["manual_redemptions"].append(f["manual_redemptions"][0]),
    lambda f, p: f["manual_redemptions"].clear(),
    lambda f, p: p.clear(),
    lambda f, p: p[0].update(owner=[7, "456"]),
    lambda f, p: p[0].update(status="ACCEPTED"),
    lambda f, p: p[0].update(other_activity=True),
])
def test_unknown_stops_owner_gate(case, change):
    facts, proofs, _, _, entry = case
    change(facts, proofs)
    assert entry() is None


def test_unsettled_subscription_blocks_even_with_matching_wallet(case, factory):
    _, _, sub, _, entry = case
    with factory() as session:
        session.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(dict(sub, state="ACCEPTED"))))
        session.commit()
    assert entry() is None
