"""Read-only R03 allocation for s2_host.assemble_runtime(allocation_read=...).

Bind a fresh session factory and a private, read-only evidence_read(owner,
authority, native) callable. It supplies independently verified risk/reserves,
the complete transfer history since opening and any non-journal redemptions.
Never bind this to client arguments. No initialization, reconciliation writes,
network requests, wallet actions or inference of ownership from balances.
"""
from dataclasses import asdict
import json
import re

from backend.services.broker_sync.binance.earn import reconcile_native
from .models import AuditLog

from . import m6_capital, m6_earn, m6_inventory, m6_legacy, s2_execution
from .m6_monthly import PREFUND_ROUTES, prefunded_cash
from .s2_astar import MANUAL_PREFUND
from .s2_owner_inputs import _bind, _require_authority, project_entry_book
from .spot_sizing import fingerprint, number


def _ledger(factory, owner):
    with factory() as session, session.no_autoflush:
        conn = session.connection()
        if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN")  # one snapshot even on legacy sqlite3
        opening = m6_capital._opening(session, *owner)
        if not opening:
            raise ValueError("S2_PRIOR_OPENING_REQUIRED")
        earn, rewards, product, pending = m6_earn.journal(session, *owner)
        attempted, done = m6_legacy._records(session, *owner)
        if pending or attempted.keys() != done.keys() or s2_execution.cash_blocked(session, *owner):
            raise ValueError("S2_UNSETTLED_LEDGER")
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
                m6_inventory.inventory(session, *owner), earn, rewards, product, claimed)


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


def _native_redemption(owner, product, proof, reward_ids):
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
    result = reconcile_native(before["spot_free"], before["earn_total"], after["spot_free"],
                              after["earn_total"], subscriptions=[], redemptions=[row], rewards=source["rewards"])
    if (result["qualification"] != "CONDITIONAL_NATIVE_RECONCILIATION"
            or result["reward_identity_coverage"] != "UNIQUE_OBSERVED"):
        raise ValueError("S2_REDEMPTION_RECONCILIATION")


def _redeemed(owner, start, end, product, proofs, claimed):
    # Only independently settled redemptions absent from the journal.
    # Redemption moves Earn to Spot. It is never a capital outflow.
    seen = claimed.copy()
    reward_ids = set()
    total = number(0)
    for proof in proofs:
        ref = proof["native_ref"]
        if (not isinstance(ref, str) or not re.fullmatch(r"[1-9][0-9]{0,39}", ref)
                or ref in seen or not product or proof["product"] != product
                or proof["journal_excluded"] is not True
                or not start <= proof["opening_at"] < proof["closing_at"] <= end):
            raise ValueError("S2_REDEMPTION_CONFLICT")
        amount = number(proof["amount"], positive=True)
        s2_execution.verify_transfer("REDEEM", amount, proof, owner=owner, native_ref=ref, client_id=None)
        _native_redemption(owner, product, proof, reward_ids)
        seen.add(ref)
        total += amount
    return total


def verify_manual_redemption(factory, owner, proof, *, clock):
    """Check one trusted historical Owner receipt, even before a separate UM move.

    This is a replayable check only. No claim, cash availability, approval or
    ledger update. The allocation reader verifies the entire sequence again.
    """
    opening, _, _, earn, _, product, claimed = _ledger(factory, owner)
    if any(type(proof[k]) is not int for k in ("opening_at", "closing_at")):
        raise ValueError("S2_REDEMPTION_CLOCK")
    amount = _redeemed(owner, opening["event"]["effective_at"], clock(), product, [proof], claimed)
    if amount > earn or number(proof["before"]["earn"]) != earn:
        raise ValueError("S2_REDEMPTION_PRINCIPAL")
    return {"operation": "REDEEM", "native_ref": proof["native_ref"], "amount": str(amount),
            "receipt_sha256": fingerprint(proof), "closing_at": proof["closing_at"]}


def bind_allocation_read(factory, *, clock, evidence_read, proofs_read=m6_capital.read_prefund_proofs):
    """Return the existing three-argument allocation_read hook, manual prefund only."""
    def allocation_read(owner, authority, native):
        now = clock()
        _require_authority(owner, authority, now)
        if authority.get("funding_mode") != MANUAL_PREFUND:
            raise ValueError("S2_MANUAL_PREFUND_REQUIRED")
        policy, auth = authority["policy_ref"], authority["authorization_ref"]
        _bind(native, "4.1", owner, now, policy, auth)
        at, digest = native["observed_at"], fingerprint(native)
        opening, history, inventory, earn, rewards, product, claimed = _ledger(factory, owner)
        facts = evidence_read(owner, authority, native)
        _bind(facts, "4.5", owner, clock(), policy, auth)
        if (facts["native_digest"] != digest or facts["native_at"] != at or facts["observed_at"] < at
                or facts["settled_complete"] is not True or facts["risk_passed"] is not True
                or facts["m6_pending"] is not False or native["inflight"] is not False):
            raise ValueError("S2_UNQUALIFIED_ALLOCATION_FACTS")
        start = opening["event"]["effective_at"]
        proofs = proofs_read(*owner)
        flows = _flows(owner, start, at, history, facts, proofs)
        wallet = native["wallet_settled"]
        earn -= _redeemed(owner, start, at, product, facts["manual_redemptions"], claimed)
        spot = number(wallet["spot"]) - number(rewards)
        if spot < 0 or earn < 0 or earn + number(facts["earn_excluded_rewards"]) != number(wallet["earn"]):
            raise ValueError("S2_REWARD_OR_PRINCIPAL_CONFLICT")
        events = m6_capital.reconciled_capital(
            opening, flows, inventory, account=owner[1], cash_total=wallet["spot"], now=at,
            earn_principal=earn, earn_spot_rewards=rewards)
        um = number(facts["s2_um_owned"])
        if um > prefunded_cash(events, as_of=at) or number(native["um_available"]) > um:
            raise ValueError("S2_UNATTRIBUTED_UM")
        if facts["m6_gap"] is None and facts["m6_gap_status"] != "NOT_DUE":
            raise ValueError("S2_M6_GAP_UNKNOWN")
        result = {key: facts[key] for key in (
            "schema", "issuer", "owner", "method", "policy_ref", "authority_ref", "complete",
            "observed_at", "native_at", "native_digest", "risk_passed", "settled_complete",
            "m6_pending", "m6_reserved", "m6_gap", "m6_gap_status", "withheld", "occupied_s2")}
        result.update(
            capital_basis="QUALIFIED_EXTERNAL_NET_CONTRIBUTIONS", capital_complete=True,
            opening_evidence_sha256=opening["receipt_sha256"], capital_events=[asdict(e) for e in events],
            prefund_settlement_sha256=fingerprint(proofs), evidence_digest=fingerprint(facts),
            shared_sleeves=dict(spot=str(spot), earn=str(earn), um=str(um)),
            shared_settled=str(spot + earn + um))
        project_entry_book(owner, now=clock(), authority=authority, native=native, allocation=result)
        return result

    return allocation_read
