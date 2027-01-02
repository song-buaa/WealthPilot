"""Synthetic journal + independent receipts, no live reader."""
import pytest
from sqlalchemy import event

from backend.services.action import m6_capital, m6_earn
from backend.services.action.models import AuditLog
from backend.services.action.s2_allocation import bind_allocation_read
from backend.services.action.s2_owner_inputs import bind_entry_reader
from backend.services.action.spot_sizing import canonical, fingerprint
from tests.test_s8_s2_astar import NOW, OWNER, T, factory, owner_receipts, prefund_receipts, native_batch  # noqa: F401


@pytest.fixture
def case(factory, prefund_receipts, request, tmp_path, monkeypatch):
    if getattr(request, "param", None) == "rolling":
        monkeypatch.setitem(globals(), "T", T - 3 * m6_capital.MAX_CHUNK_MS)
    auth, native, base = prefund_receipts
    auth["cap_usdt"] = "105"
    opening = dict(portfolio_id=OWNER[0], account=OWNER[1], receipt_sha256="1"*64,
                   event=dict(event_ref="opening", kind="OPENING_ALLOCATION",
                              amount="200", effective_at=T, settled=True))
    sub = dict(owner=OWNER, key="s", state="SETTLED", spot_delta="-199",
               transfer=dict(operation="subscribe", amount="200", product="USDT001"))
    extra = []
    if getattr(request, "param", None) == "pinned":
        from hashlib import sha256
        from backend.services.action import s2_principal_only

        sub.update(spot_delta="-170", transfer=dict(sub["transfer"], amount="170"))
        transfer = m6_earn.Transfer(*OWNER, "USDT001", "subscribe", "30", "sample", "a"*64, T)
        claim = dict(owner=OWNER, key=m6_earn._key(transfer), state="CLAIMED", transfer=vars(transfer),
                     opening=dict(spot_free="30", locked_usdt="0", open_refs=[]))
        accepted = dict(claim, state="ACCEPTED", broker_id="1235")
        extra = [claim, accepted]
        proof = dict(schema="wp.s2.single-principal.v1", opening=opening, accepted=accepted,
                     prior_principal="170", prior_rewards="0", spot_withheld="1",
                     rewards="UNKNOWN", residual="UNKNOWN")
        path = tmp_path.resolve() / "s2-single-principal.json"
        path.write_bytes(canonical(proof).encode())
        path.chmod(0o600)
        monkeypatch.setattr(s2_principal_only, "_PIN", sha256(path.read_bytes()).hexdigest())
    with factory() as session:
        session.add(AuditLog(event_type=m6_capital.OPENING_EVENT, payload=canonical(opening)))
        for row in [sub, *extra]:
            session.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(row)))
        session.commit()
    a = dict(spot="1", earn="200", um="0")
    b = dict(spot="31", earn="170", um="0")
    c = dict(spot="1", earn="170", um="30")
    common = dict(owner=OWNER, asset="USDT", client_id=None, amount="30", status="SETTLED",
                  history_complete=True, other_activity=False)
    redemption = dict(common, operation="REDEEM", native_ref="11", product="USDT001",
                      journal_excluded=True, opening_at=T+1, closing_at=T+2, before=a, after=b)
    redemption["native"] = dict(
        owner=OWNER, history_complete=True, rewards_complete=True, subscriptions=[], rewards=[],
        redemptions=[dict(redeemId=11, status="PAID", amount="30", destAccount="SPOT",
                          asset="USDT", projectId="USDT001", time=T+2)],
        opening=dict(account=OWNER[1], product="USDT001", observed_at=T+1, spot_free="1",
                     earn_total="200.1", cumulativeRealtimeRewards="0.1"),
        closing=dict(account=OWNER[1], product="USDT001", observed_at=T+2, spot_free="31",
                     earn_total="170.1", cumulativeRealtimeRewards="0.1"))
    move = dict(common, operation="SPOT_TO_UM", native_ref="12", opening_at=T+3, closing_at=T+5,
                before=b, after=c, funding_mode="MANUAL_PREFUND", attribution="S2_ONLY",
                native_receipt_sha256="a"*64, allocation_receipt_sha256="b"*64)
    raw = dict(tranId=12 if NOW - T > m6_capital.MAX_CHUNK_MS else "12", type="MAIN_UMFUTURE", asset="USDT", status="CONFIRMED",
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
    lambda f, p: f.update(observed_at=NOW-10_001),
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


@pytest.mark.parametrize("change", [
    lambda n: n.update(owner=[7, "other"]),
    lambda n: n.update(history_complete=False),
    lambda n: n.update(rewards_complete=False),
    lambda n: n.update(subscriptions=[{}]),
    lambda n: n["redemptions"].clear(),
    lambda n: n["redemptions"].append(dict(n["redemptions"][0])),
    lambda n: n["redemptions"][0].update(redeemId=12),
    lambda n: n["redemptions"][0].update(status="PENDING"),
    lambda n: n["redemptions"][0].update(destAccount="FUNDING"),
    lambda n: n["redemptions"][0].update(time=T+3),
    lambda n: n["redemptions"][0].update(amount="31"),
    lambda n: n["redemptions"][0].update(projectId="USDT999"),
    lambda n: n["closing"].update(account="456"),
    lambda n: n["opening"].update(observed_at=T),
    lambda n: n["closing"].update(spot_free="30"),
    lambda n: n["closing"].update(earn_total="171.1"),
    lambda n: n["closing"].update(earn_total="170.2", cumulativeRealtimeRewards="0.2"),
])
def test_native_redemption_must_be_unique_paid_and_balanced(case, change):
    facts, _, _, _, entry = case
    change(facts["manual_redemptions"][0]["native"])
    assert entry() is None


def test_independent_realtime_reward_excluded_once(case):
    facts, _, _, read, entry = case
    source = facts["manual_redemptions"][0]["native"]
    source["opening"].update(earn_total="200.08", cumulativeRealtimeRewards="0.08")
    assert entry() is None
    reward = dict(productId="USDT001", asset="USDT", type="REALTIME", rewards="0.02",
                  time=T+2, rewardId="r1")
    source["rewards"] = [reward]
    assert read()["shared_settled"] == "200"
    source["rewards"] = [dict(reward, rewards="0.01")]*2
    assert entry() is None
    source["rewards"] = [dict(reward, rewardId=None)]
    assert entry() is None


def test_existing_journal_claim_rejected_despite_exclusion_flag(case, factory):
    _, _, _, read, _ = case
    with factory() as session:
        record = dict(owner=OWNER, key="r", state="SETTLED", broker_id="11", spot_delta="30",
                      transfer=dict(operation="redeem", amount="30", product="USDT001"))
        session.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(record)))
        session.commit()
    with pytest.raises(ValueError, match="S2_REDEMPTION_CONFLICT"):
        read()


def test_replay_before_transfer_no_journal_or_cash_grant(case, factory):
    from backend.services.action.s2_allocation import verify_manual_redemption

    facts, proofs, _, _, entry = case
    proofs.clear()
    facts["prefund_rows"].clear()
    proof = facts["manual_redemptions"][0]
    expected = dict(operation="REDEEM", native_ref="11", amount="30",
                    receipt_sha256=fingerprint(proof), closing_at=T+2)
    for _ in range(2):
        assert verify_manual_redemption(factory, OWNER, proof, clock=lambda: T+2) == expected
    with pytest.raises(ValueError, match="S2_REDEMPTION_CONFLICT"):
        verify_manual_redemption(factory, OWNER, proof, clock=lambda: T+1)
    assert entry() is None
    with factory() as session:
        assert session.query(AuditLog).count() == 2


@pytest.fixture
def private_case(case, factory, prefund_receipts, tmp_path, monkeypatch):
    facts, proofs, sub, _, _ = case
    auth, native, _ = prefund_receipts
    for key in ("capital_events", "capital_complete", "capital_basis", "shared_sleeves", "shared_settled"):
        facts.pop(key)
    facts.update(prefund_settlement_sha256=fingerprint(proofs), inventory_receipt_sha256=fingerprint([]))
    doc = dict(schema="wp.s2.m6-prefund-settlements.v1", owner=OWNER, proofs=proofs,
               allocation_evidence=facts)
    folder = tmp_path.resolve()
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT", str(folder / "contract.json"))
    path = folder / "s2-m6-prefund-settlements.json"
    entry = bind_entry_reader(OWNER, clock=lambda: NOW, authority_read=lambda *_: auth,
                              native_read=lambda *_: native,
                              allocation_read=bind_allocation_read(factory, clock=lambda: NOW),
                              signal_read=lambda *_: ["signal"])
    return doc, path, lambda: entry(T, NOW), sub


def test_private_reader_end_to_end_no_injected_facts(private_case, factory):
    doc, path, entry, sub = private_case
    assert entry() is None
    path.write_text(canonical(doc))
    path.chmod(0o600)
    original = path.read_bytes()
    signals, book = entry()
    assert signals == ["signal"] and book["principal"] == "200" and book["eligible_cash"] == "30"
    assert path.read_bytes() == original
    with factory() as session:
        assert session.query(AuditLog).count() == 2
        session.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(dict(sub, state="ACCEPTED"))))
        session.commit()
    assert entry() is None


@pytest.mark.parametrize("change", [
    lambda d: d.pop("allocation_evidence"),
    lambda d: d["allocation_evidence"].update(shared_settled="999"),
    lambda d: d.update(owner=[7, "other"]),
    lambda d: d["proofs"][0].update(native_receipt_sha256="f"*64),
    lambda d: d["allocation_evidence"].update(inventory_receipt_sha256="0"*64),
    lambda d: d["allocation_evidence"].update(opening_evidence_sha256="0"*64),
    lambda d: d["allocation_evidence"].update(native_digest="0"*64),
    lambda d: d["allocation_evidence"].update(observed_at=NOW-10_001),
    lambda d: d["allocation_evidence"].update(authority_ref="0"*64),
    lambda d: d["allocation_evidence"].update(policy_ref="0"*64),
    lambda d: d["allocation_evidence"].update(m6_gap_status="UNKNOWN"),
    lambda d: d["allocation_evidence"].pop("m6_reserved"),
    lambda d: d["allocation_evidence"].pop("risk_passed"),
    lambda d: d["allocation_evidence"].update(m6_pending=True),
])
def test_private_evidence_must_match_current_receipts(private_case, change):
    doc, path, entry, _ = private_case
    change(doc)
    path.write_text(canonical(doc))
    path.chmod(0o600)
    assert entry() is None


def test_private_reader_no_cache_or_permission_fallback(private_case):
    doc, path, entry, _ = private_case
    path.write_text(canonical(doc))
    path.chmod(0o600)
    assert entry()[0] == ["signal"]
    path.chmod(0o644)
    assert entry() is None
    path.chmod(0o600)
    path.write_text('{"owner":[],' + canonical(doc)[1:])
    assert entry() is None
    path.unlink()
    assert entry() is None


@pytest.fixture
def dynamic_case(private_case, native_batch, factory):
    from backend.services.action.s2_allocation import bind_dynamic_readers

    doc, path, _, sub = private_case
    facts = doc.pop("allocation_evidence")
    path.write_text(canonical(doc))
    path.chmod(0o600)
    auth, _, bodies, coverage, capture = native_batch
    bodies["spot"]["balances"][0]["free"] = "1"
    bodies["earn"]["rows"][0].update(totalAmount="170.1", productId="USDT001", cumulativeRealTimeRewards="0.1")
    bodies["um"]["assets"][0].update(walletBalance="30", availableBalance="30")
    pages = {k: [{"total": 0}] if transfer else [[]] for k, _, transfer in m6_capital._routes()}
    pages["MAIN_UMFUTURE"] = [dict(total=1, rows=facts.pop("prefund_rows"))]
    history = dict(start=T, end=NOW, owner=OWNER, complete=True, um_exclusive=True,
                   manual_redemptions=facts.pop("manual_redemptions"), pages=pages)
    coverage["history_digest"] = fingerprint(history)
    batch = capture()
    for k in ("native_digest", "external_tail_empty", "s2_um_owned", "prefund_settlement_sha256",
              "settled_complete", "earn_excluded_rewards"):
        facts.pop(k)
    facts.update(history_digest=coverage["history_digest"], receipts_digest=batch["coverage"]["receipts_digest"])
    batch.update(history=history, risk=facts)
    calls = []

    def source():
        calls.append(1)
        return batch

    readers = bind_dynamic_readers(factory, OWNER, clock=lambda: NOW, read_once=source)
    entry = bind_entry_reader(OWNER, clock=lambda: NOW, authority_read=lambda *_: auth,
                              signal_read=lambda *_: ["signal"], **readers)
    return batch, lambda: entry(T, NOW), calls, readers, auth, sub, path


def test_dynamic_single_capture_static_proofs_only(dynamic_case, factory):
    batch, entry, calls, readers, auth, sub, path = dynamic_case
    initial = path.read_bytes()
    plans, book = entry()
    assert plans == ["signal"] and len(calls) == 1
    assert (book["principal"], book["eligible_cash"]) == ("200", "30")
    batch["risk"].update(m6_reserved="172", withheld="3")
    assert entry()[1]["eligible_cash"] == "25"
    batch["risk"]["m6_gap"] = "1"
    assert entry()[0] == []
    native = readers["native_read"](OWNER, auth)
    readers["allocation_read"](OWNER, auth, native)
    with pytest.raises(ValueError, match="BATCH_REQUIRED"):
        readers["allocation_read"](OWNER, auth, native)
    assert path.read_bytes() == initial
    with factory() as session:
        assert session.query(AuditLog).count() == 2
        session.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(dict(sub, state="ACCEPTED"))))
        session.commit()
    assert entry() is None


@pytest.mark.parametrize("change", [
    lambda b: b.pop("risk"),
    lambda b: b["risk"].pop("risk_passed"),
    lambda b: b["risk"].update(risk_passed=False),
    lambda b: b["risk"].pop("withheld"),
    lambda b: b["risk"].pop("m6_reserved"),
    lambda b: b["risk"].update(m6_pending=True),
    lambda b: b["risk"].update(owner=[7, "another"]),
    lambda b: b["risk"].update(receipts_digest="c"*64),
    lambda b: b["risk"].update(history_digest="c"*64),
    lambda b: b["coverage"].update(settled_complete=False),
    lambda b: b["history"].update(um_exclusive=False),
    lambda b: b["history"].update(end=NOW-1),
    lambda b: b["history"]["pages"].pop("withdraw"),
    lambda b: b["history"]["pages"].update(MAIN_FUNDING=[dict(total=1, rows=[{}])]),
])
def test_dynamic_no_implicit_approval(dynamic_case, change):
    batch, entry, *_ = dynamic_case
    old = fingerprint(batch["history"])
    change(batch)
    if old != fingerprint(batch["history"]):
        batch["coverage"]["history_digest"] = batch["risk"]["history_digest"] = fingerprint(batch["history"])
    assert entry() is None


def test_foreign_wallet_is_not_shared_even_if_flat(dynamic_case, native_batch):
    batch, entry, *_ = dynamic_case
    _, _, bodies, _, capture = native_batch
    bodies["um"]["assets"][0].update(walletBalance="31", availableBalance="31")
    batch.update(capture())
    batch["risk"]["receipts_digest"] = batch["coverage"]["receipts_digest"]
    assert entry() is None


def test_first_funding_excludes_observed_um_opening(dynamic_case, native_batch):
    import json

    batch, entry, _, readers, auth, _, path = dynamic_case
    _, _, bodies, coverage, capture = native_batch
    doc = json.loads(path.read_bytes())
    move, = doc["proofs"]
    move["before"]["um"], move["after"]["um"] = "1.25", "31.25"
    path.write_text(canonical(doc))
    redemption, = batch["history"]["manual_redemptions"]
    redemption["before"]["um"] = redemption["after"]["um"] = "1.25"
    coverage["history_digest"] = batch["risk"]["history_digest"] = fingerprint(batch["history"])

    def observe(balance, free):
        bodies["um"]["assets"][0].update(walletBalance=balance, availableBalance=free)
        batch.update(capture())
        batch["risk"]["receipts_digest"] = batch["coverage"]["receipts_digest"]
        return entry()

    _, book = observe("31.25", "31.25")
    assert book["principal"] == "200" and book["eligible_cash"] == "30"
    assert book["available_after_reservations"] == "30"
    native = readers["native_read"](OWNER, auth)
    allocation = readers["allocation_read"](OWNER, auth, native)
    assert allocation["shared_settled"] == "200" and allocation["shared_sleeves"]["um"] == "30"
    batch["risk"]["m6_reserved"] = "175"
    assert entry()[1]["eligible_cash"] == "25"
    assert observe("31.26", "31.26") is None
    assert observe("31.25", "31.24") is None
    assert observe("30", "30") is None
    bodies["um"]["positions"] = [dict(positionAmt="0", isolatedWallet="1")]
    assert observe("31.25", "31.25") is None


def test_flat_native_cannot_clear_an_unresolved_local_claim(dynamic_case, factory):
    from backend.services.action import s2_execution

    _, entry, *_ = dynamic_case
    with factory() as session:
        session.add(AuditLog(event_type=s2_execution.EVENT, payload=canonical(
            dict(owner=OWNER, key="entry", state="CLAIMED", action="ENTRY"))))
        session.commit()
    assert entry() is None


@pytest.mark.parametrize("case", ["ordinary", "pinned", "rolling"], indirect=True)
def test_read_once_actual_pair_without_future_signal(case, dynamic_case, native_batch, factory, monkeypatch, caplog):
    from backend.services.action import s2_native_source as src
    from backend.services.action.s2_allocation import bind_dynamic_readers, bind_risk_read
    from backend.services.broker_sync.binance.client import Configuration, BinanceReadonlyClient

    batch, _, _, _, auth, sub, path = dynamic_case
    _, _, bodies, coverage, _ = native_batch
    config = Configuration(OWNER[1], "offline", "unused", 1234)
    client = BinanceReadonlyClient(config, attempts=1)
    history = batch["history"]
    from backend.services.action.s2_coverage import bind_coverage_read
    import json

    doc = json.loads(path.read_bytes())
    if sub["transfer"]["amount"] == "170":
        history["manual_redemptions"][0]["native"]["opening"].update(
            earn_total="200.08", cumulativeRealtimeRewards="0.08")
    doc["manual_redemptions"] = history["manual_redemptions"]
    path.write_text(canonical(doc))
    bodies["um"].update(totalWalletBalance="30", totalOpenOrderInitialMargin="0", totalMaintMargin="0")
    bodies["rights"]["permitsUniversalTransfer"] = False
    bodies["spot"]["permissions"] = ["SPOT"]
    # Synthetic host supplies an independently verified offline original.
    coverage_read = bind_coverage_read(factory, OWNER, region_read=lambda *_: b"offline fixture")
    verdict = {k: batch["risk"][k] for k in (
        "schema", "issuer", "owner", "method", "policy_ref", "authority_ref", "complete",
        "observed_at", "risk_passed", "m6_pending", "m6_reserved", "withheld")}
    calls = []

    def original(route, params):
        if route == "/api/v3/account":
            return bodies["spot"]
        if route == "/sapi/v1/asset/transfer":
            if params["startTime"] != T:
                return {"total": 0}
            return history["pages"][params["type"]][0]
        return []

    def offline(config, method, path, *args, **kwargs):
        assert method == "GET"
        key, = [name for name, route in src._ROUTES.items() if path == route]
        calls.append(key)
        return 200, {}, canonical(bodies[key]).encode()

    monkeypatch.setattr(client, "get", original)
    monkeypatch.setattr(src, "connect_spot_transport", offline)
    monkeypatch.setattr(src, "connect_usdm_transport", offline)
    clock = lambda: NOW
    from backend.services.action.s2_allocation import flat_current

    flat = bind_risk_read(factory, OWNER, clock=clock, current=flat_current)
    capture = src.bind_read_once(OWNER, clock=clock, authority_read=lambda *_: auth,
                                 opening_at=T, history_client=client, coverage_read=coverage_read,
                                 risk_read=flat, quant_read=lambda: config)
    inspect = bind_entry_reader(OWNER, clock=clock, authority_read=lambda *_: auth,
                                signal_read=lambda *_: [],
                                **bind_dynamic_readers(factory, OWNER, clock=clock, read_once=capture))
    _, flat_book = inspect(T, NOW)
    assert flat_book["risk_passed"] and flat_book["eligible_cash"] == "30"
    assert flat_book["m6_gap"] == "0" and flat_book["principal"] == "200"
    assert sorted(calls) == sorted(src._ROUTES)
    from types import SimpleNamespace
    from unittest.mock import Mock
    from backend.services.action import s2_host, s2_observation as obs, s2_runtime, s2_readiness
    from backend.services.action.brokers import binance_spot_execution as quant
    from backend.services.broker_sync.binance import client as clients
    host = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setenv("BINANCE_UID", OWNER[1])
    monkeypatch.setattr(s2_runtime, "read_authority", lambda *_: auth)
    monkeypatch.setattr(obs, "milliseconds", clock)
    monkeypatch.setattr(obs, "read_current_hour", lambda *_: [])
    monkeypatch.setattr(obs, "inspect_hour", lambda: "NO_SETUP")
    monkeypatch.setattr(quant, "quant_configuration", lambda: config)
    monkeypatch.setattr(clients, "configuration", lambda: config)
    monkeypatch.setattr(clients, "BinanceReadonlyClient", Mock(return_value=client))
    monkeypatch.setattr(s2_host, "assemble_runtime", Mock(side_effect=AssertionError("no writer")))
    monkeypatch.delenv("WEALTHPILOT_S2_VERIFIED_SCOPE_SHA256", raising=False)
    hourly = s2_host.bind_observation(host, OWNER[0], factory=factory)
    calls.clear()
    assert "REGION_UNKNOWN" in s2_readiness.preflight(factory, OWNER, NOW)
    assert hourly()=="CASE_READ_ONLY" and not calls
    monkeypatch.setattr(s2_readiness, "region_original", lambda *_: b"independently verified fixture")
    assert s2_readiness.preflight(factory, OWNER, NOW)=="LOCAL_ONLY"
    import logging
    with caplog.at_level(logging.INFO):
        assert hourly()=="CASE_READ_ONLY"
    assert "code=READ_ONLY_BOOK execution=OFF" in caplog.text
    assert sorted(calls) == sorted(src._ROUTES)
    assert not hasattr(host.state, "s2_private_runtime")
    # A single native group is valid only against this owner's sealed opening
    # and independent pre-opening spot observation. No new provider calls.
    from datetime import datetime, timezone
    from services.broker_sync.models import PositionSnapshotRun as Run

    with factory() as session:
        Run.__table__.create(session.connection(), checkfirst=True)
        session.commit()
    with monkeypatch.context() as patch:
        group = ["TRD_GRP_987"]
        patch.setitem(bodies["spot"], "permissions", group)
        patch.setitem(bodies["rights"], "enableSpotAndMarginTrading", True)
        assert inspect(T, NOW) is None
        meta = dict(source="binance_spot_account", source_completeness="SPOT_RESPONSE_ONLY",
                    permission_semantics="ACCOUNT_TRADING_GROUPS_NOT_API_KEY_SCOPES",
                    account_permission_groups=group)

        def record(delta, **changes):
            at = datetime.fromtimestamp((T + delta) / 1000, timezone.utc).replace(tzinfo=None)
            row = dict(portfolio_id=OWNER[0], account_id=OWNER[1], broker="binance", status="success",
                       sync_source="api", finished_at=at, context_json=canonical(meta))
            with factory() as session:
                session.add(Run(**(row | changes)))
                session.commit()

        record(-2000, portfolio_id=OWNER[0]+1)
        record(-2000, account_id="999")
        record(1)
        record(-2000, status="failed")
        assert inspect(T, NOW) is None
        record(-1000)
        if sub["transfer"]["amount"] == "170":
            calls.clear()
            assert inspect(T, NOW)[1]["eligible_cash"] == flat_book["eligible_cash"]
            assert sorted(calls) == sorted(src._ROUTES)
            with monkeypatch.context() as missing:
                missing.delitem(bodies["rights"], "enableSpotAndMarginTrading")
                assert inspect(T, NOW) is None
            for obj, key, wrong in [
                (bodies["spot"], "permissions", [["TRD_GRP_986"], ["SPOT", *group], [], "SPOT"]),
                (bodies["spot"], "uid", ["999"]),
                (bodies["spot"], "accountType", ["MARGIN", "spot"]),
                (bodies["spot"], "canTrade", [False, 1]),
                (bodies["rights"], "enableSpotAndMarginTrading", [False, 1, None]),
                (bodies["rights"], "enableFutures", [False]),
                (bodies["rights"], "enableWithdrawals", [True]),
                (bodies["rights"], "permitsUniversalTransfer", [True]),
            ]:
                for value in wrong:
                    with monkeypatch.context() as bad:
                        bad.setitem(obj, key, value)
                        assert inspect(T, NOW) is None
            record(-500, context_json=canonical(dict(meta, account_permission_groups=["TRD_GRP_986"])))
        assert inspect(T, NOW) is None
    bodies["um"]["assets"][0]["availableBalance"] = "29"
    assert inspect(T, NOW) is None
    bodies["um"]["assets"][0]["availableBalance"] = "30"
    bodies["algo"].append({"open": True})
    assert inspect(T, NOW) is None
    bodies["algo"].clear()
    calls.clear()
    risk = bind_risk_read(factory, OWNER, clock=clock, current=lambda *_: verdict)
    once = src.bind_read_once(OWNER, clock=clock, authority_read=lambda *_: auth,
                              opening_at=T, history_client=client, coverage_read=coverage_read,
                              risk_read=risk, quant_read=lambda: config)
    readers = bind_dynamic_readers(factory, OWNER, clock=clock, read_once=once)
    entry = bind_entry_reader(OWNER, clock=clock, authority_read=lambda *_: auth,
                              signal_read=lambda *_: ["signal"], **readers)
    before = path.read_bytes()
    plans, book = entry(T, NOW)
    assert sorted(calls) == sorted(src._ROUTES)
    assert plans == ["signal"] and book["eligible_cash"] == "30" and book["m6_gap"] == "0"
    assert book["principal"] == "200"
    # R07.3: read the same Quant before/after the one optional exchange bit.
    # Keep the existing risk verdict, owner, cap, trading operations and real GET path.
    with monkeypatch.context() as reuse:
        from backend.services.action import s2_runtime
        from backend.services.broker_sync.binance import client as broker
        from backend.services.action.brokers import binance_spot_execution as venue
        from backend.services.action.s2_astar import ORDER_OPERATIONS, MANUAL_PREFUND_SOURCE
        reuse.setattr(broker, "configuration", lambda: Configuration(OWNER[1], "reader", "other", 1234))
        reuse.setattr(venue, "quant_configuration", lambda: config)
        reuse.setattr(s2_runtime, "read_authority", lambda *_: auth.copy())
        rights = bodies["rights"]
        for field, v in dict(enableSpotAndMarginTrading=True, ipRestrict=False,
                             permitsUniversalTransfer=True).items():
            reuse.setitem(rights,field,v)
        reuse.delitem(rights,"enableUniversalTransfer",raising=False)
        # Unsealed fixture without the exact parent is insufficient.
        assert entry(T, NOW) is None
        from backend.services.action.spot_sizing import fingerprint as digest
        reuse.setitem(auth,"source",MANUAL_PREFUND_SOURCE)
        reuse.setitem(auth,"operations",list(ORDER_OPERATIONS))
        reuse.setitem(auth,"authorization_ref",digest({k:v for k,v in auth.items() if k!="authorization_ref"}))
        reuse.setitem(verdict, "authority_ref", auth["authorization_ref"])
        calls.clear()
        _, switched = entry(T,NOW)
        assert sorted(calls) == sorted(src._ROUTES)
        assert switched["authority"] == auth
        for field in ("eligible_cash","principal","m6_gap","available_after_reservations","venue"):
            assert switched[field] == book[field]
        observed=readers["native_read"](OWNER,auth)
        assert observed["transfer_allowed"] is True
        from backend.services.action.s2_owner_inputs import project_entry_book
        risk_cut = readers["allocation_read"](OWNER, auth, observed)
        projected = project_entry_book(OWNER, now=NOW, authority=auth, native=observed, allocation=risk_cut)[0]
        assert projected == {k:v for k,v in switched.items() if k!="owner_evidence"}
        assert switched["owner_evidence"]["native_digest"] != book["owner_evidence"]["native_digest"]
        for alteration in ({"transfer_allowed":False}, {"quant_scope_ref":"d"*64},
                           {"credential_source":"BINANCE_VIEW"}, {"receipts_digest":"3"*64}):
            altered = observed | alteration
            with pytest.raises(ValueError):
                project_entry_book(OWNER, now=NOW, authority=auth, native=altered,
                                   allocation=risk_cut | dict(native_digest=digest(altered)))
        for k,v in (("enableUniversalTransfer",False), ("enableInternalTransfer",True),
                    ("enableWithdrawals",True),("enableMargin",True),("enableFutures",False),
                    ("permitsUniversalTransfer",1),("ipRestrict",None),("unknownExtraScope",True)):
            with monkeypatch.context() as bad:
                bad.setitem(rights,k,v)
                assert entry(T,NOW) is None
        for mod,field,value in (
            (s2_runtime,"read_authority",None),
            (venue,"quant_configuration",Configuration(OWNER[1],"changed","other",1234)),
            (broker,"configuration",config),
        ):
            with monkeypatch.context() as bad:
                bad.setattr(mod,field,lambda *_:value)
                assert entry(T,NOW) is None
        reuse.setitem(rights,"permitsUniversalTransfer",False)
        assert entry(T,NOW)[1]["eligible_cash"] == book["eligible_cash"]
    # The UM starting inventory is independently observed. Never subtract
    # the requested amount from a later balance to fabricate a baseline.
    from copy import deepcopy
    saved = deepcopy(doc)
    leg, = doc["proofs"]
    leg["before"]["um"], leg["after"]["um"] = "1.25", "31.25"
    for redemption in doc["manual_redemptions"]:
        redemption["before"]["um"] = redemption["after"]["um"] = "1.25"
    path.write_text(canonical(doc))
    observed = bodies["um"]["assets"][0]
    observed.update(walletBalance="31.25", availableBalance="31.25")
    bodies["um"]["totalWalletBalance"] = "31.25"
    native = readers["native_read"](OWNER, auth)
    assert native["um_available"] == native["wallet_settled"]["um"] == "31.25"
    facts = readers["allocation_read"](OWNER, auth, native)
    assert facts["shared_sleeves"]["um"] == "30" and facts["shared_settled"] == "200"
    assert entry(T, NOW)[1]["eligible_cash"] == "30"
    assert entry(T, NOW)[1]["available_after_reservations"] == "30"
    for balance, available in (("31.26", "31.26"), ("31.25", "31.24"), ("30", "30")):
        observed.update(walletBalance=balance, availableBalance=available)
        bodies["um"]["totalWalletBalance"] = balance
        assert entry(T, NOW) is None
    observed.update(walletBalance="31.25", availableBalance="31.25")
    bodies["um"]["totalWalletBalance"] = "31.25"
    bodies["um"]["positions"].append({"positionAmt": "0", "isolatedWallet": "1"})
    assert entry(T, NOW) is None
    bodies["um"]["positions"].clear()
    path.write_text(canonical(saved))
    observed.update(walletBalance="30", availableBalance="30")
    bodies["um"]["totalWalletBalance"] = "30"
    assert entry(T, NOW)[1] == book
    # Existing native legs, not a projected flag or a residual, decide.
    for obj, field, value in [
        (bodies["rights"], "permitsUniversalTransfer", True),
        (bodies["rights"], "enableWithdrawals", True),
        (bodies["rights"], "enableFutures", False),
        (bodies["mode"], "canTrade", False),
        (bodies["um"], "totalWalletBalance", "31"),
        (bodies["earn"]["rows"][0], "totalAmount", "170.10000001"),
        (history["pages"]["MAIN_UMFUTURE"][0]["rows"][0], "amount", "29"),
        (history["pages"]["MAIN_UMFUTURE"][0]["rows"][0], "status", "PENDING"),
        (history["pages"]["MAIN_UMFUTURE"][0]["rows"][0], "tranId", "998"),
    ]:
        old = obj[field]
        obj[field] = value
        assert entry(T, NOW) is None
        obj[field] = old
    for original_evidence in (None, True, "a"*64, {"region_product_eligible": True}, b""):
        calls.clear()
        coverage_read.region_read = lambda *_: original_evidence
        assert entry(T, NOW) is None and not calls
    coverage_read.region_read = lambda *_: b"offline fixture"
    assert entry(T, NOW)[1] == book
    pin = path.with_name("s2-single-principal.json")
    if sub["transfer"]["amount"] == "170":
        native = readers["native_read"](OWNER, auth)
        allocation = readers["allocation_read"](OWNER, auth, native)
        assert allocation["shared_sleeves"] == dict(spot="0", earn="170", um="30")
        assert entry(T, NOW)[1] == book
        row = bodies["earn"]["rows"][0]
        original = row.copy()
        row.update(totalAmount="170.09", cumulativeRealTimeRewards="0.09")
        assert inspect(T, NOW) is None
        row.update(totalAmount="170.11", cumulativeRealTimeRewards="0.11")
        assert inspect(T, NOW)[1]["eligible_cash"] == "30"
        row.update(original)
        for cumulative, total in (("1.01", "1.11"), ("1.017", "1.117")):
            bodies["spot"]["balances"][0]["free"] = cumulative
            row.update(cumulativeBonusRewards=cumulative, cumulativeTotalRewards=total, autoSubscribe=False)
            _, next_book = inspect(T, NOW)
            assert next_book["principal"] == "200" and next_book["eligible_cash"] == "30"
            assert next_book["available_after_reservations"] == "30"
        for change in (dict(cumulativeBonusRewards="1.016", cumulativeTotalRewards="1.116"),
                       dict(cumulativeTotalRewards="1.118"), dict(autoSubscribe=True),
                       dict(cumulativeBonusRewards="0.9", cumulativeTotalRewards="1.0")):
            prior = row.copy()
            row.update(change)
            assert inspect(T, NOW) is None
            row.update(prior)
        row.clear()
        row.update(original)
        bodies["spot"]["balances"][0]["free"] = "1.01"
        assert entry(T, NOW) is None
        bodies["spot"]["balances"][0]["free"] = "1"
    from types import SimpleNamespace
    from backend.services.action.s2_closed_review import compose_source, review

    inputs = SimpleNamespace(signal_read=lambda *_: [], authority_read=lambda *_: auth)
    snapshot = compose_source(factory, OWNER, inputs, clock=clock, history_client=client,
                              coverage_read=coverage_read, current=lambda *_: verdict,
                              quant_read=lambda: config)
    calls.clear()
    assert review(factory, OWNER, inputs, decision=auth["approved_at"], clock=clock, read_once=snapshot) == "READ_ONLY_BOOK"
    assert sorted(calls) == sorted(src._ROUTES)
    calls.clear()
    inputs.authority_read = lambda *_: None
    assert review(factory, OWNER, inputs, decision=auth["approved_at"], clock=clock, read_once=snapshot) == "INPUT_UNKNOWN"
    assert not calls
    inputs.authority_read = lambda *_: auth
    verdict.update(m6_gap="2", m6_gap_status="KNOWN")
    assert entry(T, NOW)[0] == []
    verdict.update(m6_gap=None, m6_gap_status="UNKNOWN")
    assert entry(T, NOW) is None
    verdict.update(m6_gap="0", m6_gap_status="KNOWN")
    for key in ("risk_passed", "withheld", "m6_reserved", "m6_pending"):
        value = verdict.pop(key)
        assert entry(T, NOW) is None
        verdict[key] = value
    if sub["transfer"]["amount"] == "170":
        with factory() as session:
            assert session.query(AuditLog).count() == 4
            assert m6_earn.journal(session, *OWNER)[3]["state"] == "ACCEPTED"
        pin.unlink()
    else:
        with factory() as session:
            assert session.query(AuditLog).count() == 2
            session.add(AuditLog(event_type=m6_earn.EVENT, payload=canonical(dict(sub, state="ACCEPTED"))))
            session.commit()
    assert entry(T, NOW) is None
    assert path.read_bytes() == before


def test_only_current_month_uses_frozen_target_and_original_sizing(factory):
    from dataclasses import asdict
    from backend.services.action import m6_signal_job
    from backend.services.action.m6_monthly import CapitalMovement, METHOD
    from backend.services.action.risk_engine import RiskCheckResult
    from backend.services.action.s2_allocation import _current_m6
    from backend.services.action.spot_sizing import Limits, Quote, Snapshot, number
    from tests.test_s8_m6_monthly import MONTHS, BASE, WINDOW, signal

    scope = dict(portfolio_id=OWNER[0], account=OWNER[1], opportunity="2027-01-01")
    native = dict(wallet_settled={"spot": "1"}, policy_ref="a"*64)
    evidence = dict(snapshot=Snapshot(OWNER[1], "M6", WINDOW, "0", "170", "0", "1", (), True, "100", "0"),
                    risk_result=RiskCheckResult(passed=True),
                    quote=Quote(WINDOW, "99", "100", "0.01", "0.01", "0.01", "5", True),
                    bounded_limits=Limits("a"*64, True, True, False, "170", "170", "0.001", "110", "80", 2000),
                    capital_events=[CapitalMovement("opening", "OPENING_ALLOCATION", "200", T, True),
                                    CapitalMovement("s2-prefund:MAIN_UMFUTURE:12", "INTERNAL_TRANSFER", "30", T+4, True)])
    args = (factory, OWNER, scope["opportunity"], WINDOW, native,
            dict(m6_evidence=evidence, m6_reserved="0"), dict(allocated_btc=0), 1)
    with pytest.raises(ValueError, match="CURRENT_M6_NOT_FROZEN"):
        _current_m6(*args)
    with factory() as session:
        saved = dict(scope, observations=MONTHS, signal=asdict(signal()), method=METHOD, known_at=BASE+60000)
        session.add(AuditLog(event_type=m6_signal_job.EVENT, payload=canonical(saved)))
        session.commit()
    result = _current_m6(*args)
    assert result["m6_gap"] == result["m6_reserved"]
    assert number(result["m6_reserved"]) == number("100.1")
    evidence["risk_result"].passed = False
    with pytest.raises(ValueError, match="MISMATCH"):
        _current_m6(*args)


def test_flat_current_preserves_priority_and_local_holds(dynamic_case, factory, monkeypatch):
    from backend.services.action import s2_runtime
    from backend.services.action.models import OrderRecord
    from backend.services.action.s2_allocation import bind_risk_read, flat_current
    from backend.services.action.s2_native_reader import _project

    batch, _, _, _, auth, _, _ = dynamic_case
    native = _project(OWNER, auth, batch, NOW)
    check = bind_risk_read(factory, OWNER, clock=lambda: NOW, current=flat_current)
    for key, value in (("non_s2_um_positions", [{}]), ("position_complete", False),
                       ("wallet_settled", dict(native["wallet_settled"], um="0"))):
        with pytest.raises(ValueError):
            check(OWNER, native | {key: value}, batch["history"])
    with monkeypatch.context() as patch:
        patch.setattr(s2_runtime, "m6_priority", lambda *_: True)
        with pytest.raises(ValueError, match="FLAT_RISK"):
            check(OWNER, native, batch["history"])
    with factory() as db:
        db.add(OrderRecord(strategy_id="offline", portfolio_id=OWNER[0], broker_name="binance",
                           broker_account_id=OWNER[1], status="unknown", symbol="BTCUSDT",
                           side="BUY", quantity=1))
        db.commit()
    with pytest.raises(ValueError, match="LOCAL_ORDER_PENDING"):
        check(OWNER, native, batch["history"])


@pytest.mark.parametrize("case", ["pinned"], indirect=True)
def test_principal_only_requires_empty_covered_reward_window(case, private_case, factory):
    from backend.services.action.s2_allocation import verify_manual_redemption

    proof = case[0]["manual_redemptions"][0]
    source = proof["native"]
    def verify():
        return verify_manual_redemption(factory, OWNER, proof, clock=lambda: T+2)

    assert verify()["amount"] == "30"  # no rewardId anywhere
    source["rewards_complete"] = False
    with pytest.raises(ValueError, match="REDEMPTION_HISTORY"):
        verify()
    source["rewards_complete"] = True
    del source["rewards"]
    with pytest.raises(ValueError, match="REWARD_WINDOW"):
        verify()
    source["opening"].update(earn_total="200.08", cumulativeRealtimeRewards="0.08")
    source["rewards"] = []
    assert verify()["amount"] == "30"
    assert source["rewards"] == []
    with pytest.raises(ValueError, match="REDEMPTION_WALLET"):
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(source["closing"], "earn_total", "170.10000001")
            verify()
    with pytest.raises(ValueError, match="REWARD_WINDOW"):
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(source["opening"], "earn_total", "200.11")
            patch.setitem(source["opening"], "cumulativeRealtimeRewards", "0.11")
            verify()
    reward = dict(productId="USDT001", asset="USDT", type="REALTIME", rewards="0.02", time=T+2)
    for row in (reward, dict(reward, rewardId="r1")):
        source["rewards"] = [row]
        with pytest.raises(ValueError, match="REWARD_WINDOW"):
            verify()
