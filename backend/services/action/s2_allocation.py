"""Read-only R03 allocation for s2_host.assemble_runtime(allocation_read=...).

Bind a fresh session factory and clock. The default reader consumes the private
settlement envelope once, including independently qualified risk and reserves.
The original explicit reader seam remains available for isolated tests.
Never bind this to client arguments. No initialization, reconciliation writes,
network requests, wallet actions or inference of ownership from balances.
"""
from dataclasses import asdict
import json
import os
from pathlib import Path
import re

from backend.services.broker_sync.binance.earn import reconcile_native
from .models import AuditLog, OrderRecord
from .state_machine import OrderStatus

from . import m6_capital, m6_earn, m6_inventory, m6_legacy, s2_execution
from .m6_monthly import PREFUND_ROUTES, prefunded_cash
from .s2_principal_only import prefund_view
from .s2_astar import MANUAL_PREFUND
from .s2_owner_inputs import _bind, _require_authority, project_entry_book
from .spot_sizing import fingerprint, number


def projection_current(factory, owner, legs, opening, chain, view, claimed, proofs, reds, history, data):
    """Owner projection shared by 4.1 qualification and the independent 4.5 read."""
    from .s2_settled_sleeves import projection_current as project
    return project(factory, owner, legs, opening, chain, view, claimed, proofs, reds, history, data)


def _ledger(factory, owner, *, flat=False):
    with factory() as session, session.no_autoflush:
        conn = session.connection()
        if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN")  # one snapshot even on legacy sqlite3
        opening = m6_capital._opening(session, *owner)
        if not opening:
            raise ValueError("S2_PRIOR_OPENING_REQUIRED")
        view = prefund_view(session, *owner)
        attempted, done = m6_legacy._records(session, *owner)
        if attempted.keys() != done.keys() or s2_execution.cash_blocked(session, *owner):
            raise ValueError("S2_UNSETTLED_LEDGER")
        if flat and any(r["state"] not in s2_execution.FINAL
                        for r in s2_execution.ledger(session, owner).values()):
            raise ValueError("S2_PENDING_CLAIM")
        if flat and session.query(OrderRecord.id).filter_by(
                broker_name="binance", broker_account_id=owner[1]).filter(
                OrderRecord.status.notin_(OrderStatus.TERMINAL)).first():
            raise ValueError("S2_LOCAL_ORDER_PENDING")
        # Do not rely on the incoming journal_excluded flag alone.
        claimed = set()
        for log in session.query(AuditLog).filter_by(event_type=m6_earn.EVENT):
            row = json.loads(log.payload)
            if row["owner"] == owner and row["transfer"]["operation"] == "redeem":
                if row["state"] == "SETTLED" and not row.get("broker_id"):
                    raise ValueError("S2_MISSING_REDEMPTION_ID")
                if row.get("broker_id"):
                    claimed.add(str(row["broker_id"]))
        return (opening, m6_capital.capital_history(session, *owner, opening),
                m6_inventory.inventory(session, *owner), view, claimed)


def _flows(owner, start, end, history, facts, proofs):
    # Compare the checkpointed prefix exactly. Only verified internal moves
    # can extend it here. New external principal requires the original ledger.
    boundary, digest, prior = history
    if (not start <= boundary <= end or facts["checkpoint_digest"] != digest
            or facts["external_tail_empty"] is not True or not proofs):
        raise ValueError("S2_CAPITAL_COVERAGE")
    rows = facts["prefund_rows"]
    # Distinct receipts must not claim overlapping "no other activity" windows.
    previous = None
    for proof in sorted([*proofs, *facts["manual_redemptions"]], key=lambda p: p["opening_at"]):
        if (type(proof["opening_at"]) is not int or type(proof["closing_at"]) is not int
                or proof["opening_at"] < start or proof["closing_at"] > end
                or (previous and (previous["closing_at"] >= proof["opening_at"]
                                  or previous["after"] != proof["before"]))):
            raise ValueError("S2_SETTLEMENT_SEQUENCE")
        previous = proof
    refs = {str(row["tranId"]) for row in rows}
    if len(refs) != len(rows) or len(rows) != len(proofs):
        raise ValueError("S2_PREFUND_CLAIM_CONFLICT")
    transfers = []
    for row in rows:
        if row["type"] not in PREFUND_ROUTES:
            raise ValueError("S2_PREFUND_ROUTE")
        transfers.append(m6_capital._prefund_event(row["type"], row, proofs, owner, start, end))
    if ({e for e in transfers if e.effective_at < boundary} !=
            {e for e in prior if e.kind == "INTERNAL_TRANSFER"}):
        raise ValueError("S2_PREFUND_PREFIX_CONFLICT")
    return [*prior, *(e for e in transfers if e.effective_at >= boundary)]


def _native_redemption(owner, product, proof, reward_ids, *, principal_only):
    """Verify one covered, owner-bound history window without issuing an Earn receipt.

    before/after.earn are principal. The private native envelope carries gross
    balances and cumulative realtime rewards. Concurrent Spot bonuses require
    separate reconciliation and cannot pass this exact Spot-leg path.
    """
    source = proof["native"]
    if (source["owner"] != owner or source["history_complete"] is not True
            or source["rewards_complete"] is not True or source["subscriptions"] != []
            or len(source["redemptions"]) != 1):
        raise ValueError("S2_REDEMPTION_HISTORY")
    row = source["redemptions"][0]
    lo, hi = proof["opening_at"], proof["closing_at"]
    if (str(row["redeemId"]) != proof["native_ref"] or row["status"] != "PAID"
            or row["destAccount"] != "SPOT" or number(row["amount"]) != number(proof["amount"])):
        raise ValueError("S2_REDEMPTION_NATIVE")
    for item in [row, *source["rewards"]]:
        if ((item.get("productId") or item.get("projectId")) != product
                or item.get("projectId", product) != product or item["asset"] != "USDT"
                or type(item["time"]) is not int or not lo <= item["time"] <= hi):
            raise ValueError("S2_REDEMPTION_SCOPE")
    for reward in source["rewards"]:
        ref = str(reward["rewardId"])
        if ref in reward_ids or reward["type"] != "REALTIME":
            raise ValueError("S2_REDEMPTION_REWARD")
        number(reward["rewards"], positive=True)
        reward_ids.add(ref)
    before, after = source["opening"], source["closing"]
    for snap, leg, at in ((before, proof["before"], lo), (after, proof["after"], hi)):
        if (snap["account"] != owner[1] or snap["product"] != product or snap["observed_at"] != at
                or number(snap["spot_free"]) != number(leg["spot"])
                or number(snap["earn_total"]) - number(snap["cumulativeRealtimeRewards"]) != number(leg["earn"])):
            raise ValueError("S2_REDEMPTION_WALLET")
    bridge_before, bridge_after = before["earn_total"], after["earn_total"]
    if principal_only:
        # The sealed single subscription pays realtime accrual inside Earn.
        # A covered empty reward page is not a reward receipt. Reconcile only
        # exact principal legs, retaining the gross snapshots in the proof.
        old = number(before["cumulativeRealtimeRewards"])
        new = number(after["cumulativeRealtimeRewards"])
        if new < old or source["rewards"] != []:
            raise ValueError("S2_REDEMPTION_REWARD_WINDOW")
        if new > old:
            if number(bridge_after) + number(row["amount"]) != number(bridge_before) + (new - old):
                raise ValueError("S2_REDEMPTION_RECONCILIATION")
            bridge_before, bridge_after = proof["before"]["earn"], proof["after"]["earn"]
    result = reconcile_native(before["spot_free"], bridge_before, after["spot_free"],
                              bridge_after, subscriptions=[], redemptions=[row], rewards=source["rewards"])
    if (result["qualification"] != "CONDITIONAL_NATIVE_RECONCILIATION"
            or result["reward_identity_coverage"] != "UNIQUE_OBSERVED"):
        raise ValueError("S2_REDEMPTION_RECONCILIATION")


def _redeemed(owner, start, end, product, proofs, claimed, *, principal_only):
    # Only independently settled redemptions absent from the journal.
    # Redemption moves Earn to Spot. It is never a capital outflow.
    seen = claimed.copy()
    reward_ids = set()
    total = number(0)
    for proof in proofs:
        # Only the sealed principal path permits counter-only accrual, never reward rows.
        # A covered empty window requires no reward identifier.
        if principal_only and proof["native"].get("rewards") != []:
            raise ValueError("S2_REDEMPTION_REWARD_WINDOW")
        ref = proof["native_ref"]
        if (not isinstance(ref, str) or not re.fullmatch(r"[1-9][0-9]{0,39}", ref)
                or ref in seen or not product or proof["product"] != product
                or proof["journal_excluded"] is not True
                or not start <= proof["opening_at"] < proof["closing_at"] <= end):
            raise ValueError("S2_REDEMPTION_CONFLICT")
        amount = number(proof["amount"], positive=True)
        s2_execution.verify_transfer("REDEEM", amount, proof, owner=owner, native_ref=ref, client_id=None)
        _native_redemption(owner, product, proof, reward_ids, principal_only=principal_only)
        seen.add(ref)
        total += amount
    return total


def verify_manual_redemption(factory, owner, proof, *, clock):
    """Check one trusted historical Owner receipt, even before a separate UM move.

    This is a replayable check only. No claim, cash availability, approval or
    ledger update. The allocation reader verifies the entire sequence again.
    """
    opening, _, _, view, claimed = _ledger(factory, owner)
    earn, product = view.principal, view.product
    if any(type(proof[k]) is not int for k in ("opening_at", "closing_at")):
        raise ValueError("S2_REDEMPTION_CLOCK")
    amount = _redeemed(owner, opening["event"]["effective_at"], clock(), product, [proof], claimed,
                       principal_only=bool(view.evidence))
    if amount > earn or number(proof["before"]["earn"]) != earn:
        raise ValueError("S2_REDEMPTION_PRINCIPAL")
    return {"operation": "REDEEM", "native_ref": proof["native_ref"], "amount": str(amount),
            "receipt_sha256": fingerprint(proof), "closing_at": proof["closing_at"]}


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("S2_AMBIGUOUS_EVIDENCE")
    return result


def _private_evidence(owner, authority, native):
    """Consume the Owner-installed 0600 envelope. A transfer alone proves no reserves.

    allocation_evidence is an optional sibling of proofs on the original private
    envelope. Its absence leaves legacy M6 consumption unchanged and blocks S2.
    Never source risk, gap or exclusions from caller arguments or cached balances.
    """
    from app.shared_sqlite import private_file

    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if not contract:
        raise ValueError("S2_PRIVATE_EVIDENCE_REQUIRED")
    path = Path(contract).parent / "s2-m6-prefund-settlements.json"
    doc = json.loads(private_file(path, 0o600).read_bytes(), object_pairs_hook=_unique_fields)
    if (not isinstance(doc, dict) or doc.get("schema") != "wp.s2.m6-prefund-settlements.v1"
            or doc.get("owner") != owner or not isinstance(doc.get("proofs"), list)
            or not doc["proofs"] or not all(isinstance(p, dict) for p in doc["proofs"])):
        raise ValueError("S2_PRIVATE_SETTLEMENT_REQUIRED")
    facts = doc.get("allocation_evidence")
    # The private input contains reserves and source evidence, never a second
    # principal or sleeve projection that could conflict with the original books.
    derived = {"capital_events", "capital_complete", "capital_basis", "shared_sleeves", "shared_settled"}
    if (not isinstance(facts, dict) or derived.intersection(facts) or facts.get("owner") != owner
            or facts.get("policy_ref") != authority["policy_ref"]
            or facts.get("authority_ref") != authority["authorization_ref"]
            or facts.get("native_digest") != fingerprint(native)
            or facts.get("prefund_settlement_sha256") != fingerprint(doc["proofs"])
            or not isinstance(facts.get("manual_redemptions"), list)
            or not isinstance(facts.get("prefund_rows"), list)
            or not all(isinstance(row, dict) for row in facts["manual_redemptions"] + facts["prefund_rows"])
            or not isinstance(facts.get("occupied_s2"), dict)):
        raise ValueError("S2_PRIVATE_ALLOCATION_REQUIRED")
    return facts, doc["proofs"]


def spot_without_bonus(view, observed, row):
    """Only the pinned subscription: its verified opening bonus counter was zero.

    A new cumulative bonus may explain Spot only if it accounts for the entire
    unallocated balance. Never add a reward to either principal or available cash.
    """
    base = view.qualified_spot(observed)
    if not view.evidence or not row or not ({"cumulativeBonusRewards", "cumulativeTotalRewards"} & row.keys()):
        return base  # unchanged strict bridge; no new exclusion without counters
    bonus = number(row.get("cumulativeBonusRewards"))
    realtime = number(row["cumulativeRealTimeRewards"])
    if (row["asset"] != "USDT" or row["productId"] != view.product
            or bonus < view.spot_withheld or bonus + realtime != number(row.get("cumulativeTotalRewards"))):
        raise ValueError("S2_BONUS_COUNTER_CONFLICT")
    extra = bonus - view.spot_withheld
    if extra and (row["autoSubscribe"] is not False or number(row["collateralAmount"])
                  or base != view.spot_rewards + extra):
        raise ValueError("S2_BONUS_SPOT_CONFLICT")
    return base - extra


def bind_allocation_read(factory, *, clock, evidence_read=None, proofs_read=None, _batch=None):
    """Inject into assemble_runtime with allocation_read=bind_allocation_read(factory, clock=clock)."""
    if evidence_read is None and proofs_read is not None:
        raise ValueError("S2_SPLIT_PRIVATE_SOURCE")
    if evidence_read is not None and proofs_read is None:
        proofs_read = m6_capital.read_prefund_proofs

    def allocation_read(owner, authority, native):
        now = clock()
        _require_authority(owner, authority, now)
        if authority.get("funding_mode") != MANUAL_PREFUND:
            raise ValueError("S2_MANUAL_PREFUND_REQUIRED")
        policy, auth = authority["policy_ref"], authority["authorization_ref"]
        _bind(native, "4.1", owner, now, policy, auth)
        at, digest = native["observed_at"], fingerprint(native)
        opening, history, inventory, view, claimed = _ledger(factory, owner, flat=_batch is not None)
        earn, rewards, product = view.principal, view.spot_rewards, view.product
        projection = None
        if _batch is not None:
            if _batch["risk"].get("principal_evidence_sha256") != view.evidence:
                raise ValueError("S2_PRINCIPAL_VIEW_CHANGED")
            proofs = m6_capital.read_prefund_proofs(*owner)
            source = _batch["history"]
            if source.get("shared_legs"):
                from .s2_native_reader import _ROUTES, _check_body, _wallets
                data = {k:_check_body(_batch["receipts"][k],route) for k,route in _ROUTES.items()}
                if _wallets(data) != (native["wallet_settled"],native["um_available"]):
                    raise ValueError("S2_SHARED_WALLETS_CHANGED")
                projection = projection_current(factory, owner, source["shared_legs"], opening,
                        history, view, claimed, proofs, source["manual_redemptions"], source, data)
                if _batch["coverage"]["legs_digest"] != projection["digest"]:
                    raise ValueError("S2_SHARED_SNAPSHOT_CHANGED")
            facts, earn_row = _dynamic_facts(owner, native, _batch, opening, history, inventory,
                                              view, proofs, projection=projection)
        elif evidence_read is None:
            facts, proofs = _private_evidence(owner, authority, native)
            if (facts["opening_evidence_sha256"] != opening["receipt_sha256"]
                    or facts["inventory_receipt_sha256"] != inventory["receipt_sha256"]):
                raise ValueError("S2_M6_LEDGER_MISMATCH")
        else:
            facts = evidence_read(owner, authority, native)
            proofs = proofs_read(*owner)
        _bind(facts, "4.5", owner, clock(), policy, auth)
        if (facts["native_digest"] != digest or facts["native_at"] != at or facts["observed_at"] < at
                or facts["settled_complete"] is not True or facts["risk_passed"] is not True
                or facts["m6_pending"] is not False or native["inflight"] is not False):
            raise ValueError("S2_UNQUALIFIED_ALLOCATION_FACTS")
        if projection is not None:
            events = projection["events"]
            spot, earn, um = (number(projection[k]) for k in ("spot", "earn", "um"))
            if native["non_s2_um_positions"] or number(native["um_available"]) < um:
                raise ValueError("S2_SHARED_NATIVE_SCOPE")
            if "m6_target_digest" in _batch["risk"]:
                raise ValueError("S2_SHARED_M6_WINDOW_REQUIRES_SETTLED_BASIS")
        else:
            start = opening["event"]["effective_at"]
            flows = _flows(owner, start, at, history, facts, proofs)
            wallet = native["wallet_settled"]
            earn -= _redeemed(owner, start, at, product, facts["manual_redemptions"], claimed,
                              principal_only=bool(view.evidence))
            if _batch is not None and view.evidence:
                realtime = number(facts["earn_excluded_rewards"])
                if (any(realtime < number(r["native"]["closing"]["cumulativeRealtimeRewards"])
                        for r in facts["manual_redemptions"])
                        or any(realtime < number(p["earn_realtime_at_close"])
                               for p in proofs if "earn_realtime_at_close" in p)):
                    raise ValueError("S2_REALTIME_COUNTER_ROLLBACK")
            observed_spot = number(wallet["spot"])
            if _batch is not None and "personal_exclusion" in facts:
                observed_spot = number(observed_spot - facts["personal_exclusion"])
            qualified_spot = spot_without_bonus(view, observed_spot, earn_row if _batch is not None else None)
            if _batch is not None and view.evidence:
                last = max(proofs, key=lambda p: p["closing_at"])
                if (number(wallet["spot"]) < number(last["after"]["spot"])
                        or (qualified_spot != view.qualified_spot(wallet["spot"])
                            and "m6_target_digest" in _batch["risk"])):
                    raise ValueError("S2_BONUS_RESERVE_CONFLICT")
            spot = qualified_spot - rewards
            if spot < 0 or earn < 0 or earn + number(facts["earn_excluded_rewards"]) != number(wallet["earn"]):
                raise ValueError("S2_REWARD_OR_PRINCIPAL_CONFLICT")
            events = m6_capital.reconciled_capital(
                opening, flows, inventory, account=owner[1], cash_total=qualified_spot, now=at,
                earn_principal=earn, earn_spot_rewards=rewards)
            if _batch is not None:
                risk = _batch["risk"]
                if "m6_target_digest" in risk and (risk["m6_events_digest"] != fingerprint([asdict(e) for e in events])
                        or number(risk["m6_cash"]) != spot + earn):
                    raise ValueError("S2_M6_TARGET_NOT_RECONCILED")
                # _flows already verified the same-owner, native-ID transfer and
                # both wallet legs. Never derive the opening balance from the end.
                owned = prefunded_cash(events, as_of=at)
                first = min(proofs, key=lambda p: p["opening_at"])
                excluded = number(first["before"]["um"])
                if excluded and (len(proofs) != 1 or first["operation"] != "SPOT_TO_UM"
                                 or owned != number(first["amount"], positive=True)
                                 or native["non_s2_um_positions"] != []):
                    raise ValueError("S2_UNATTRIBUTED_UM")
                from .s2_realized_bridge import project
                owned = project(factory, owner, proofs, at, owned, excluded,
                                number(wallet["um"]), number(native["um_available"]), _batch["history"])
                facts["s2_um_owned"] = str(owned)
            um = number(facts["s2_um_owned"])
            if um > prefunded_cash(events, as_of=at) or (_batch is None and number(native["um_available"]) > um):
                raise ValueError("S2_UNATTRIBUTED_UM")
        if ((facts["m6_gap"] is None and facts["m6_gap_status"] != "NOT_DUE")
                or (facts["m6_gap"] is not None and facts["m6_gap_status"] != "KNOWN")):
            raise ValueError("S2_M6_GAP_UNKNOWN")
        result = {key: facts[key] for key in (
            "schema", "issuer", "owner", "method", "policy_ref", "authority_ref", "complete",
            "observed_at", "native_at", "native_digest", "risk_passed", "settled_complete",
            "m6_pending", "m6_reserved", "m6_gap", "m6_gap_status", "withheld", "occupied_s2")}
        if view.evidence:
            result["principal_evidence_sha256"] = view.evidence
        result.update(
            capital_basis="QUALIFIED_EXTERNAL_NET_CONTRIBUTIONS", capital_complete=True,
            opening_evidence_sha256=opening["receipt_sha256"], capital_events=[asdict(e) for e in events],
            prefund_settlement_sha256=fingerprint(proofs), evidence_digest=fingerprint(facts),
            shared_sleeves=dict(spot=str(spot), earn=str(earn), um=str(um)),
            shared_settled=str(spot + earn + um))
        project_entry_book(owner, now=clock(), authority=authority, native=native, allocation=result)
        return result

    return allocation_read


def _dynamic_facts(owner, native, batch, opening, history, inventory, view, proofs, *, projection=None):
    """Project the original private batch, never a client payload or a balance-derived risk verdict."""
    from .s2_native_reader import _check_body, _ROUTES

    at = native["observed_at"]
    risk = batch["risk"]
    if (risk["receipts_digest"] != native["receipts_digest"] or risk["native_at"] != at
            or risk["history_digest"] != native["history_digest"]
            or risk["risk_passed"] is not True or risk["m6_pending"] is not False
            or risk["opening_evidence_sha256"] != opening["receipt_sha256"]
            or risk["inventory_receipt_sha256"] != inventory["receipt_sha256"]
            or risk["checkpoint_digest"] != history[1]
            or risk["occupied_s2"] != native["occupied_s2"]):
        raise ValueError("S2_DYNAMIC_RISK_UNQUALIFIED")
    # Reuse the independently qualified Owner verdict and actual reserves.
    # No inferred NOT_DUE, zero reserve or fallback to a prior verdict.
    facts = {k: risk[k] for k in (
        "schema", "issuer", "owner", "method", "policy_ref", "authority_ref", "complete", "observed_at",
        "native_at", "risk_passed", "m6_pending", "m6_reserved", "withheld",
        "m6_gap", "m6_gap_status", "occupied_s2", "checkpoint_digest", "opening_evidence_sha256",
        "inventory_receipt_sha256")}
    source = batch["history"]
    if (fingerprint(source) != native["history_digest"] or source["owner"] != owner
            or source["start"] != opening["event"]["effective_at"] or source["end"] != at
            or not m6_capital.verify_history(source["start"], at, source["pages"], source.get("segments"))
            or source["complete"] is not True or source["um_exclusive"] is not True):
        raise ValueError("S2_DYNAMIC_HISTORY_UNQUALIFIED")
    if set(source["pages"]) != {key for key, _, _ in m6_capital._routes()}:
        raise ValueError("S2_DYNAMIC_ROUTE_SCOPE")
    if projection is not None:
        facts.update(native_digest=fingerprint(native), settled_complete=batch["coverage"]["settled_complete"],
                     shared_digest=projection["digest"], risk_digest=fingerprint(risk))
        return facts, None
    moves = []
    deposits = {}
    for label, _, transfer in m6_capital._routes():
        rows = m6_capital._rows(source["pages"][label], transfer)
        if label in PREFUND_ROUTES:
            if any(r["type"] != label for r in rows):
                raise ValueError("S2_PREFUND_ROUTE")
            moves.extend(rows)
        elif label == "deposit":
            for row in rows:
                ref = "binance:deposit:" + str(row["id"])
                if (ref in deposits or row["coin"] != "USDT" or row["status"] != 1
                        or row["walletType"] != 0 or row["transferType"] != 0
                        or not source["start"] <= row["insertTime"] <= row["completeTime"] < history[0]):
                    raise ValueError("S2_DEPOSIT_UNVERIFIED")
                deposits[ref] = (row["completeTime"], number(row["amount"], positive=True))
        elif label in {"MAIN_FUNDING", "FUNDING_MAIN"} and rows:
            if not m6_capital._rows(source["pages"]["MAIN_FUNDING"], True):
                raise ValueError("S2_UNCLASSIFIED_FLOW")
            if label == "FUNDING_MAIN":
                continue  # its complete page set is checked in MAIN_FUNDING
            # Recheck the sealed flow independently of native coverage.
            from .s2_personal_convert import exclusion
            earn, = _check_body(batch["receipts"]["earn"], _ROUTES["earn"])["rows"]
            facts["personal_exclusion"] = exclusion(owner, source, proofs, view,
                                                    native["wallet_settled"]["spot"], earn)
        elif rows:
            raise ValueError("S2_UNCLASSIFIED_FLOW")
    if deposits != {e.event_ref: (e.effective_at, number(e.amount)) for e in history[2]
                    if e.kind == "EXTERNAL_DEPOSIT"}:
        raise ValueError("S2_DEPOSIT_PREFIX_CONFLICT")
    earn = _check_body(batch["receipts"]["earn"], _ROUTES["earn"])["rows"]
    if earn and earn[0]["productId"] != view.product:
        raise ValueError("S2_EARN_PRODUCT_MISMATCH")
    excluded = number(earn[0]["cumulativeRealTimeRewards"]) if earn else number(0)
    facts.update(native_digest=fingerprint(native), settled_complete=batch["coverage"]["settled_complete"],
                 earn_excluded_rewards=str(excluded), manual_redemptions=source["manual_redemptions"],
                 external_tail_empty=True, prefund_rows=moves, risk_digest=fingerprint(risk))
    return facts, earn[0] if earn else None


def bind_dynamic_readers(factory, owner, *, clock, read_once):
    """Return native_read/allocation_read kwargs for bind_entry_reader or assemble_runtime.

    Trusted read_once returns the 4.1 batch with its covered history preimage
    and independent same-window risk fields. Static transfer proofs stay local.
    No file emission, query retry, credential loading or observation fallback.
    """
    from contextvars import ContextVar
    from copy import deepcopy
    from .s2_native_reader import bind_native_reader

    pending = ContextVar("s2_private_batch", default=None)
    owner = owner.copy()

    def native_read(scope, authority):
        pending.set(None)
        batch = None

        def capture():
            nonlocal batch
            batch = deepcopy(read_once())
            return batch

        reader = bind_native_reader(owner, clock=clock, read_once=capture)
        native = reader(scope, authority)
        pending.set((fingerprint(native), batch))
        return native

    def allocation_read(scope, authority, native):
        item = pending.get()
        pending.set(None)
        if not item or item[0] != fingerprint(native):
            raise ValueError("S2_DYNAMIC_BATCH_REQUIRED")
        try:
            return bind_allocation_read(factory, clock=clock, _batch=item[1])(scope, authority, native)
        except (AttributeError, IndexError, KeyError, TypeError) as exc:
            raise ValueError("S2_DYNAMIC_SOURCE_INCOMPLETE") from exc

    return dict(native_read=native_read, allocation_read=allocation_read)


def flat_current(owner, at, *, native, history, inventory):
    """Explicit first-prefund path after _ledger(flat=True) and 4.1 _project.

    No current order reserve outside M6 priority. This account check alone
    never qualifies cash: _flows, the exact capital bridge and the UM cap
    still run before the book can be consumed.
    """
    from .s2_runtime import m6_priority

    from .s2_owner_inputs import verified_quant_cut
    if (m6_priority(at, "0", False) or inventory["allocated_btc"]
            or history["complete"] is not True or history["um_exclusive"] is not True
            or native["venue_observed_at"] != at or native["denomination"] != "USDT"
            or native["non_s2_um_positions"] != [] or not verified_quant_cut(native)
            or native["withdrawals_enabled"] is not False or native["multi_asset"] is not False
            or native["credential_source"] != "BINANCE_QUANT"
            or any(native[k] is not True for k in (
                "identity_verified", "credential_source_verified", "connect_reachable",
                "region_product_eligible", "orders_complete", "position_complete",
                "history_complete", "non_s2_um_excluded", "hedge", "futures_allowed"))
            or number(native["um_available"], positive=True) != number(native["wallet_settled"]["um"])):
        raise ValueError("S2_FLAT_RISK_UNQUALIFIED")
    return dict(schema=native["schema"], issuer="4.5", owner=owner, method=native["method"],
                policy_ref=native["policy_ref"], authority_ref=native["authority_ref"],
                complete=True, observed_at=at, risk_passed=True, m6_pending=False,
                m6_reserved="0", withheld="0", m6_gap=None, m6_gap_status="NOT_DUE")


def bind_risk_read(factory, owner, *, clock, current):
    """4.1 bind_read_once risk_read hook. current is a trusted local read of the
    existing S2 risk verdict and holds, never a portfolio diagnostic or request.
    Missing independent evidence cannot be inferred from venue permission.
    """
    from .m6_execution_job import opportunity_now
    from .s2_runtime import m6_priority

    bound = owner.copy()

    def risk_read(scope, native, history):
        at = native["observed_at"]
        if (scope != bound or history["owner"] != bound or history["end"] != at
                or native["history_digest"] != fingerprint(history)
                or native["inflight"] is not False or native["occupied_s2"] != {}):
            raise ValueError("S2_RISK_SOURCE_MISMATCH")
        _bind(native, "4.1", bound, clock(), native["policy_ref"], native["authority_ref"])
        opening, chain, inventory, view, _ = _ledger(factory, bound, flat=True)
        if history["start"] != opening["event"]["effective_at"] or chain[0] > at:
            raise ValueError("S2_RISK_LEDGER_CLOCK")
        # No online read_risk_context here: portfolio diagnostics do not
        # qualify an independent short and may fetch market data.
        if not callable(current):
            raise ValueError("S2_RISK_UNBOUND")
        if current is flat_current:
            source = flat_current(bound.copy(), at, native=native, history=history, inventory=inventory)
        else:
            source = current(bound.copy(), at)
        _bind(source, "4.5", bound, clock(), native["policy_ref"], native["authority_ref"])
        if (source["observed_at"] != at or source["risk_passed"] is not True
                or source.get("receipts_digest", native["receipts_digest"]) != native["receipts_digest"]
                or source.get("history_digest", native["history_digest"]) != native["history_digest"]
                or source["m6_pending"] is not False):
            raise ValueError("S2_RISK_UNQUALIFIED")
        risk = {key: source[key] for key in (
            "schema", "issuer", "owner", "method", "policy_ref", "authority_ref", "complete",
            "observed_at", "risk_passed", "m6_pending")}
        if view.evidence:
            risk["principal_evidence_sha256"] = view.evidence
        risk.update(native_at=at, receipts_digest=native["receipts_digest"],
                    history_digest=native["history_digest"], checkpoint_digest=chain[1],
                    inventory_receipt_sha256=inventory["receipt_sha256"],
                    opening_evidence_sha256=opening["receipt_sha256"],
                    occupied_s2=native["occupied_s2"], withheld=str(number(source["withheld"])),
                    m6_reserved=str(number(source["m6_reserved"])))
        if (source.get("m6_gap_status") == "UNKNOWN"
                or (source.get("m6_gap_status") == "KNOWN" and source.get("m6_gap") is None)):
            raise ValueError("S2_M6_GAP_UNKNOWN")
        opportunity = opportunity_now(at)
        if opportunity:
            risk.update(_current_m6(factory, bound, opportunity, at, native, source, inventory,
                                    view.spot_rewards + view.spot_withheld))
        elif m6_priority(at, "0", False):
            raise ValueError("S2_MONTH_OPEN_PRIORITY")
        elif "m6_gap" in source:
            # A current known shortage is never erased by the calendar.
            if source["m6_gap"] is None and source.get("m6_gap_status") == "NOT_DUE":
                risk.update(m6_gap=None, m6_gap_status="NOT_DUE")
            else:
                risk.update(m6_gap=str(number(source["m6_gap"])), m6_gap_status="KNOWN")
        else:
            risk.update(m6_gap=None, m6_gap_status="NOT_DUE")
        _bind(risk, "4.5", bound, clock(), native["policy_ref"], native["authority_ref"])
        return risk

    return risk_read


def _current_m6(factory, owner, opportunity, at, native, source, inventory, rewards):
    """Only the active five-minute opportunity. No future signal or dispatch."""
    from .m6_signal_job import read_frozen
    from .m6_monthly import current_target, net_principal
    from .spot_sizing import calculate_intent
    from dataclasses import replace

    with factory() as session, session.no_autoflush:
        signal = read_frozen(session, *owner, opportunity)
    if signal is None:
        raise ValueError("S2_CURRENT_M6_NOT_FROZEN")
    evidence = source["m6_evidence"]
    snapshot, limits = evidence["snapshot"], evidence["bounded_limits"]
    events = evidence["capital_events"]
    if (snapshot.account != owner[1] or snapshot.observed_at != at or snapshot.pending
            or number(snapshot.allocated_btc) != inventory["allocated_btc"]
            or limits.policy_ref != native["policy_ref"] or evidence["risk_result"].passed is not True
            or number(snapshot.account_free_usdt) != number(native["wallet_settled"]["spot"])):
        raise ValueError("S2_CURRENT_M6_MISMATCH")
    target = current_target(signal, snapshot, net_external_principal=net_principal(events, as_of=at),
                            now=at, s2_prefunded=prefunded_cash(events, as_of=at))
    if target["signal"] is None:
        raise ValueError("S2_CURRENT_M6_UNKNOWN")
    # Only sizing arithmetic on already qualified inputs. No order object
    # leaves this function; the scheduler retains its month-opening hold.
    result = calculate_intent(target["signal"], replace(snapshot, account_free_usdt=snapshot.cash_total),
                              evidence["quote"], limits, at, reserve_sell_fee=True)
    if result["reason"] not in {"AT_TARGET", "INTENT_ONLY"}:
        raise ValueError("S2_CURRENT_M6_SIZE_UNKNOWN")
    reserve = number(result["intent"]["reserve_usdt"]) if result["intent"] else number(0)
    held = max(number(source["m6_reserved"]), reserve)
    spot = number(snapshot.account_free_usdt) - number(rewards)
    if spot < 0:
        raise ValueError("S2_M6_REWARD_MISMATCH")
    gap = max(number(0), held - spot, number(source.get("m6_gap", "0")))
    return dict(m6_reserved=str(held), m6_gap=str(gap), m6_gap_status="KNOWN",
                m6_target_digest=target["market_signal_digest"], m6_cash=snapshot.cash_total,
                m6_events_digest=fingerprint([asdict(e) for e in events]))
