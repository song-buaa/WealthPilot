"""R07 revision 3: offline only. No scheduler, keys, network or live orders."""
from decimal import Decimal as D

import pytest

from backend.services.action import quant_ops, s2_execution as journal, s2_runtime as runtime
from backend.services.action.s2_astar import select, SHARED_METHOD, MANUAL_PREFUND
from tests.test_s8_s2_astar import (NOW, OWNER, T, VENUE, factory, plan, intent,
                                    owner_receipts, prefund_receipts, native_batch)  # noqa: F401
from tests.test_s2_allocation import case, private_case, dynamic_case  # noqa: F401


def size(cash, *signals, busy=None):
    return select(signals, now=NOW, principal="500", eligible_cash=cash, occupied=busy or {},
                  venue=VENUE, _shared_preview=True)


def test_last_lot_includes_execution_cost_and_old_case_is_unchanged():
    old = select([plan()], now=NOW, principal="500", eligible_cash="125",
                 occupied={}, venue=VENUE)
    assert old[0]["reason"] == "CASH_BUFFER"
    last, = size("125", plan())
    assert D(last["qty"]) == D("1.248")
    assert D(last["reserve"]) <= 125 < (D(last["notional"]) + D(".1")) * D("1.0014")
    assert D(last["qty"]) * (D(last["stop"]) - D(last["entry"])) <= D("2.5")
    assert size("4.99", plan())[0]["reason"] == "VENUE_MIN_OR_MAX"
    assert D(size("600", plan())[0]["notional"]) == 125


def test_full_pool_on_original_four_slots():
    picks = size("500", *map(plan, ["ETH","ATOM","SOL","LINK","XLM"]))
    assert len([p for p in picks if p["reason"] == "PLANNED"]) == 4
    assert D("499.89") <= sum(D(p.get("reserve",0)) for p in picks) <= 500
    assert picks[-1]["reason"] == "FOUR_SLOTS"
    tail, = size("500", plan(), busy={"ATOM":"125","SOL":"125","LINK":"125"})
    assert 124 < D(tail["reserve"]) <= 125
    assert size("500", plan(), busy={"ATOM":"500"})[0]["reason"] != "PLANNED"


@pytest.fixture
def cut(factory, dynamic_case, monkeypatch):
    batch, _, _, reads, auth, *_ = dynamic_case
    batch["risk"].update(m6_reserved="0", m6_gap="0")
    monkeypatch.setattr(quant_ops, "operations", lambda *a: quant_ops.DEFAULT.copy())

    def simulate(*, signals=None, **edits):
        native = reads["native_read"](OWNER, auth)
        allocation = reads["allocation_read"](OWNER, auth, native)
        args = dict(now=NOW, authority=auth, native=native, allocation=allocation,
                    redemption_quota="200", redemption_minimum=".01", transfer_limit="200")
        return runtime.shared_preview(factory, OWNER, [plan()] if signals is None else signals, **(args | edits))

    return simulate, batch, auth


def test_real_owner_projection_with_synthetic_receipts(cut):
    run, batch, auth = cut
    report = run()
    assert report["method"] == SHARED_METHOD != auth["method"]
    assert report["eligible"] == report["spendable"] == "200"
    assert report["action"] == "REDEEM"
    assert D(report["amount"]) == D(report["plans"][0]["reserve"]) - 30
    assert run(redemption_quota="0")["action"] == "FUNDS_READY"


def test_m6_first_and_flat_only_release(cut):
    run, batch, _ = cut
    risk = batch["risk"]
    risk["m6_reserved"] = "170"
    out = run()
    assert out["action"] == "FUNDS_READY"
    assert D(out["spendable"]) == 30
    risk.update(m6_gap="8")
    held = run()
    assert not held["plans"] and held["action"] == "M6_PRIORITY"
    assert D(held["spendable"]) == 0
    assert D(run(signals=[], return_proof=flat(held))["amount"]) == 8
    assert D(run(signals=[], return_proof=flat(held) | {"owned_idle":"3"})["amount"]) == 3
    risk["m6_gap"] = None
    risk["m6_gap_status"] = "UNKNOWN"
    with pytest.raises(ValueError):
        run()


@pytest.mark.parametrize("edits", [dict(m6_pending=True), dict(withheld="1"),
                                   dict(m6_reserved="210"), dict(risk_passed=False)])
def test_unchecked_or_reserved_does_not_flow(cut, edits):
    run, batch, _ = cut
    batch["risk"].update(edits)
    with pytest.raises(ValueError):
        run()


def test_no_trades_cash_cap_or_key_scope_leak(cut, monkeypatch, factory):
    run, _, auth = cut
    assert run(signals=[])["action"] == "IDLE"
    item = run()["plans"][0]
    candidate = intent() | item
    with pytest.raises(ValueError, match="S2_CLAIM_SCOPE"):
        journal.claim(factory, OWNER, candidate, "ENTRY", now=NOW, recheck=lambda: True)
    assert auth["funding_mode"] == MANUAL_PREFUND
    with pytest.raises(ValueError):
        journal.claim(factory, OWNER, intent() | dict(funding_mode=MANUAL_PREFUND),
                      "SPOT_TO_UM", now=NOW, recheck=lambda: True)
    monkeypatch.setattr(quant_ops, "operations", lambda *a: dict(astar_entry=False))
    with pytest.raises(ValueError):
        run()


def test_clock_and_quota(cut):
    run, batch, auth = cut

    assert run(redemption_minimum="35")["action"] == "CASH_UNAVAILABLE"
    assert run(transfer_limit="0")["action"] == "FUNDS_READY"
    tiny = run(redemption_quota="0.05")
    assert tiny["action"] == "REDEEM" and 0 < D(tiny["amount"]) <= D(".05")
    with pytest.raises(ValueError):
        run(now=NOW+10001)
    with pytest.raises(ValueError):
        run(now=NOW-1)

    assert runtime.m6_priority(int(runtime.datetime(2027,2,1,tzinfo=runtime.timezone.utc).timestamp()*1000),"0",False)
    assert runtime.m6_priority(NOW,None,False)


def flat(out):
    return dict(owner=OWNER,asset="USDT",sample_id=plan().sample_id,source=out["source"],
                observed=NOW,flat_reconciled=True,fees_settled=True,funding_complete=True,
                margin_released=True,siblings_final=True,no_pending=True,demand_complete=True,
                live_demand="0", owned_idle="12",authority="b"*64)


def test_release_after_confirmed_exit_only(cut):
    run, batch, auth = cut
    close = flat(run(signals=[])) | {"authority":auth["authorization_ref"]}
    assert run(signals=[], return_proof=close)["action"] == "UM_TO_SPOT"
    assert D(run(signals=[], return_proof=close | {"live_demand":"7"})["amount"]) == 5
    for key in ("flat_reconciled","fees_settled","funding_complete","no_pending","margin_released","siblings_final"):
        with pytest.raises(ValueError):
            run(signals=[], return_proof=close | {key:False})
    with pytest.raises(ValueError):
        run(return_proof=close)
    for key, value in {"owner":[9,"333"], "source":"a"*64, "observed":NOW-10001, "asset":"BTC"}.items():
        with pytest.raises(ValueError):
            run(signals=[], return_proof=close | {key:value})
    batch["risk"]["m6_reserved"]="10"
    with pytest.raises(ValueError):
        run(signals=[], return_proof=close)


def test_stalled_leg_is_query_only_after_restart(cut, factory):
    run, _, auth = cut
    preview = run()
    funding = intent() | dict(amount=preview["amount"],product="USDT001")
    row = journal.claim(factory,OWNER,funding,preview["action"],now=NOW,recheck=lambda:True)
    assert journal.claim(factory,OWNER,funding,"REDEEM",now=NOW,recheck=lambda:True) is None
    with pytest.raises(ValueError):
        run()
    after = dict(spot=preview["amount"], um="30", earn="170")
    bad = dict(client_id=row["client_id"], owner=OWNER,native_ref="7",operation="REDEEM",
               amount=preview["amount"],status="SETTLED",asset="USDT",history_complete=True,
               other_activity=False,opening_at=NOW,closing_at=NOW+1,
               before=dict(spot="0", um="30", earn="170"),after=after)
    with pytest.raises(ValueError):
        journal.observe_result(factory,OWNER,row["key"],client_id=row["client_id"],state="RECONCILED",
                               native_ref="7",proof=bad)
    with pytest.raises(ValueError):
        run()


def test_subscription_only_after_return_and_reserve(cut, monkeypatch):
    from backend.services.action import m6_earn_runtime as earn
    monkeypatch.setattr(earn, "authority", lambda *_: dict(
        mode="AUTO", sweep_all_idle=True, policy_ref=auth["policy_ref"], product="USDT001",digest="d"*64))
    run, _, auth = cut
    sim = run(signals=[])
    close = flat(sim) | {"owned_idle": "0", "authority":auth["authorization_ref"]}
    terms = dict(owner=OWNER, approved=True, asset="USDT", observed=NOW,
                 source=close["source"], product="USDT001", approval="d"*64, band_open=True, minimum="5",quota="100", cap="100",
                 next_band_reserve="10")
    # Pass synthetic settled Spot, not the submitted amount of a UM return.
    owner_cut = dict(m6_idle_returnable="0", as_of_ms=NOW)
    close.update(source=runtime.fingerprint(owner_cut))
    terms.update(source=close["source"])

    def candidate(**change):
        return runtime._shared_idle(OWNER,NOW,close,owner_cut,False,D("0"),D(0),D(60),
                                    "100",terms | change,set(),auth)
    assert D(candidate()["amount"]) == 50 and candidate()["action"] == "SUBSCRIBE"
    assert D(candidate(quota="15")["amount"]) == 15
    assert D(candidate(next_band_reserve="56")["amount"]) == 0
    assert candidate(band_open=False)["action"] == "IDLE"
    with pytest.raises(ValueError):
        candidate(product="USDT900")
    with pytest.raises(ValueError):
        candidate(owner=[888,"9"])


@pytest.mark.parametrize("delta", [("1","0","1"),("1","1","0"),("2","-1","1")])
def test_transfers_are_not_principal(delta):
    from backend.services.action.s2_astar import qualified_cash
    from backend.services.action.m6_monthly import CapitalMovement as Event
    events = [Event("o","OPENING_ALLOCATION","120",1,True),
              Event("d","EXTERNAL_DEPOSIT","80",2,True),
              Event("a","INTERNAL_TRANSFER","40",3,True),
              Event("i","ORDER_RELEASE","30",4,True)]
    def measure(points, spot="0", earn="150", um="50"):
        return qualified_cash(points,now=NOW,independent_cap="200",strategy_settled="200",
                              spot_eligible=spot, flexible_principal=earn, um_owned=um,
                              m6_reserved="10",withheld="0",settled_complete=True)
    assert measure(events+events[1:2]) == (200,190)
    assert measure(events, "50","150","0") == (200,190)
    assert measure(events + [Event("x","EXTERNAL_DEPOSIT","10",NOW+1,False)]) == (200,190)
    cleared = Event("x","EXTERNAL_DEPOSIT","10",NOW,True)
    assert measure(events + [cleared, cleared]) == (210,190)
    with pytest.raises(ValueError):
        measure(events,*delta)


def test_timeout_restart_makes_no_second_debit(factory):
    sent=[]
    def local(row):
        sent.append(row["key"])
        raise TimeoutError()
    local.offline_only=True
    leg = intent() | {"amount":"7", "product":"USDT001"}
    def tick():
        return runtime.transition(factory,leg,"REDEEM",now=NOW,recheck=lambda:True,isolated_transport=local)
    assert tick()=="QUERY_ONLY_ALERT"
    assert tick()=="QUERY_ONLY"
    assert len(sent)==1
    with pytest.raises(ValueError):
        runtime.transition(factory,leg|{"sequence":1},"REDEEM",now=NOW,recheck=lambda:True,
                           isolated_transport=local)
    assert len(sent)==1


def test_each_leg_needs_a_new_snapshot():
    from backend.services.action.s2_scheduler import wallet_plan
    row = intent()
    facts = dict(owner=OWNER, authority=row["authority"], sample_id=row["sample_id"], observed=NOW,
                 asset="USDT", settled=True,m6_gap="0",m6_pending=False,inflight=False,
                 authority_expires=NOW+100000,owned_free_um="10",owned_free_spot="0",
                 owned_earn="120",redeem_quota="120",transfer_cap="120")
    reserve = D(row["reserve"])
    def cycle(at=NOW, **edits):
        return wallet_plan(OWNER,row,facts|edits,now=at)
    assert cycle()[0] == "REDEEM"
    assert cycle(settled=False,owned_free_spot=str(reserve))[0] == "S2_WALLET_UNQUALIFIED"
    assert cycle(inflight=True,owned_free_um=str(reserve))[0] == "S2_WALLET_UNQUALIFIED"
    assert cycle(owned_free_spot=str(reserve-10),owned_earn="0")[0] == "SPOT_TO_UM"
    assert cycle(owned_free_um=str(reserve),owned_earn="0")[0] == "FUNDS_READY"
    assert cycle(NOW+60000,observed=NOW+60000,owned_free_um=str(reserve))[0] == "FREEZE"
    assert cycle(m6_gap="20",owned_free_um=str(reserve))[0] == "FREEZE"


@pytest.mark.parametrize("qty", ["0", "0.00000001", "5", "17.17789999", "100", "125.17500000"])
def test_bound_holds_above_and_below_lot(qty):
    for value in size(qty,plan()):
        if value["reason"] == "PLANNED":
            reserve = D(value["reserve"])
            assert reserve <= D(qty)
            assert reserve >= D(value["notional"]) * D("1.0014")
            assert D(value["notional"]) <= D("125")
            assert D(value["qty"]) % D(".001") == 0
        else:
            assert "reserve" not in value


def test_identity_clock_scope_and_pause(cut, monkeypatch):
    run, batch, auth = cut
    from dataclasses import replace
    assert run(signals=[replace(plan(),observed=T)])["action"]=="IDLE"
    assert run(signals=[replace(plan(),sample_id="arbitrary")])["action"]=="IDLE"
    old = run()
    assert old["action"] == "REDEEM"
    monkeypatch.setattr(quant_ops,"operations",lambda *_:dict(quant_ops.DEFAULT,astar_limit_usdt=20))
    narrowed = run()
    assert D(narrowed["spendable"]) == 20
    assert narrowed["action"]=="FUNDS_READY"
    with pytest.raises(ValueError):
        run(authority=auth | {"funding_mode":"R07_SHARED_READ_ONLY"})
    with pytest.raises(ValueError):
        run(fee_slip="1")
    batch["risk"]["m6_reserved"]="50"
    with pytest.raises(ValueError):
        run(return_proof=flat(old),signals=[])


def test_internal_capital_chain_archive_is_still_exclusive(cut, factory):
    run, _, _ = cut
    sample = run()
    assert sample["action"] == "REDEEM"
    row = journal.claim(factory,OWNER,intent() | {"amount":sample["amount"], "product":"USDT001"},
                        "REDEEM",now=NOW,recheck=lambda:True)
    amount = D(sample["amount"])
    # Acknowledgement alone and a pre-settlement snapshot do not free cash.
    def receive(state, proof):
        return journal.observe_result(factory, OWNER, row["key"], client_id=row["client_id"],
                                      state=state, native_ref="55", proof=proof)
    refs = {"client_id":row["client_id"], "native_ref":"55"}
    receive("ACCEPTED", refs)
    with pytest.raises(ValueError):
        run()
    proof = dict(**refs, owner=OWNER, operation="REDEEM", asset="USDT",
                 status="SETTLED", history_complete=True, other_activity=False,
                 opening_at=NOW,closing_at=NOW+1,amount=sample["amount"],
                 before=dict(spot="0",earn="170",um="30"),
                 after=dict(spot=str(amount),earn=str(170-amount),um="30"))
    for defect in (dict(owner=[8,"456"]),dict(other_activity=True),dict(history_complete=False),
                   dict(closing_at=NOW),dict(asset="BTC"),dict(native_ref="foreign")):
        with pytest.raises(ValueError):
            receive("RECONCILED",proof | defect)
    assert receive("RECONCILED",proof) == receive("RECONCILED",proof)
    assert run()["action"] == "QUERY_ONLY"


def test_sweep_has_no_inferred_earn_capacity(cut):
    run, _, auth = cut
    close = flat(run(signals=[])) | {"authority":auth["authorization_ref"],"owned_idle":"0"}
    assert run(signals=[], return_proof=close)["action"] == "IDLE"
    assert run(signals=[], return_proof=close | {"owned_idle":"999"})["amount"] == "30"
    with pytest.raises(ValueError):
        run(signals=[], return_proof=close | {"observed":NOW+1})


def test_same_batch_read_once_and_no_host_order(monkeypatch, dynamic_case, factory):
    from types import SimpleNamespace
    batch, _, calls, _, auth, *_ = dynamic_case
    batch["risk"].update(m6_reserved="0", m6_gap="0")
    monkeypatch.setattr(quant_ops, "operations", lambda *args: quant_ops.DEFAULT.copy())

    def snapshot():
        calls.append("batch")
        return batch

    def preview(clock=lambda: NOW, auth_read=lambda *_:auth):
        readers=SimpleNamespace(authority_read=auth_read,signal_read=lambda *_:[plan()])
        return runtime.inspect_shared(factory,OWNER,readers=readers,snapshot=snapshot,
                                      clock=clock,decision=T,redemption_quota="190",
                                      redemption_minimum=".01",transfer_limit="500")
    assert preview()["action"]=="REDEEM" and calls==["batch"]
    with factory() as session:
        assert not journal.ledger(session,OWNER)
    reads = iter([auth, None])
    with pytest.raises(ValueError):
        preview(auth_read=lambda *_:next(reads))
    with pytest.raises(ValueError):
        preview(clock=lambda: NOW+60000)
    batch["risk"]["receipts_digest"]="0"*64
    with pytest.raises(ValueError):
        preview()


def test_no_wallet_permission_broadening_or_cash_reuse(cut, monkeypatch):
    run, _, auth = cut
    with pytest.raises(ValueError):
        run(authority=auth | {"cap_usdt":"999"})
    assert run(signals=[plan(),plan("SOL")])["action"]=="REDEEM"
    cap = run(redemption_quota="2",transfer_limit="1")
    assert D(cap["amount"]) <= 1
    assert sum(D(r.get("reserve",0)) for r in cap["plans"]) <= 31
    result = run()
    assert result["method"] != runtime.METHOD
    with pytest.raises(ValueError):
        run(signals=[plan(),plan()])
    with pytest.raises(ValueError):
        run(transfer_limit="-10")
