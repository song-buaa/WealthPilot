"""R07.3: advance the existing one-leg scheduler from qualified native cuts.

No writer or journal mutation. Never use a submitted amount to fund a second
operation. The original M6 / S2 owner readers must also requalify the next cut.
"""
import re
from copy import deepcopy

from backend.services.broker_sync.binance.earn import reconcile_native
from .s2_astar import HOUR, METHOD, SHARED_METHOD, SHARED_PREVIEW
from .s2_execution import FLOW, FINAL, cash_blocked, ledger, verify_transfer
from .s2_principal_only import cash_pending
from .s2_owner_inputs import FUNDING_WINDOW_MS, _require_authority
from .spot_sizing import number, fingerprint


def _require(ok):
    if not ok:
        raise ValueError("S2_CASH_BRIDGE_UNQUALIFIED")


def _native(row, proof, native):
    """Take the single matching raw row of an exhaustive same-owner cut."""
    action = row["action"]
    target = row["intent"]
    ref = row["native_ref"]
    _require(isinstance(ref,str) and re.fullmatch("[1-9][0-9]{0,39}", ref)
             and native["asset"] == "USDT" and type(row["claimed_at"]) is int
             and number(native["amount"], positive=True) == number(target["amount"], positive=True))
    if action in ("REDEEM", "SUBSCRIBE"):
        redeem = action == "REDEEM"
        _require(str(native["redeemId" if redeem else "purchaseId"]) == ref
                 and native.get("projectId", target["product"]) == target["product"]
                 and native["productId"] == target["product"]
                 and native["status"] == ("PAID" if redeem else "SUCCESS"))
        if not redeem:
            _require(native.get("sourceAccount") == "SPOT"
                     and number(native.get("amtFromSpot", target["amount"])) == number(target["amount"])
                     and not number(native.get("amtFromFunding", "0")))
        start, end = proof["before"], proof["after"]
        result = reconcile_native(start["spot"], start["earn"], end["spot"], end["earn"],
                                  redemptions=[native] if redeem else [],
                                  subscriptions=[] if redeem else [native], rewards=[])
        _require(result["qualification"] == "CONDITIONAL_NATIVE_RECONCILIATION")
        at = native["time"]
    else:
        _require(str(native["tranId"]) == ref and native["status"] == "CONFIRMED"
                 and native["type"] == ("MAIN_UMFUTURE" if action == "SPOT_TO_UM" else "UMFUTURE_MAIN"))
        at = native["timestamp"]
    _require(type(at) is int and row["claimed_at"] <= at <= proof["closing_at"])


def replay(owner, rows, *, observed, wallets, sample_id, authority, receipts):
    """Fold a single signal's post-checkpoint legs. Never project a credit from a balance alone."""
    sequence = []
    for index, row in rows.items():
        _require(index == row["key"] and row["owner"] == owner)
        if row["state"] not in FINAL:
            raise ValueError("S2_QUERY_BEFORE_FUNDING")
        if row["action"] not in FLOW or row["intent"]["sample_id"] != sample_id:
            continue
        if row["state"] != "RECONCILED":
            raise ValueError("S2_FAILED_LEG_NO_REDISPATCH")
        sequence.append(row)
    sequence.sort(key=lambda item: item["claimed_at"])
    actions = tuple(r["action"] for r in sequence)
    _require(actions in ((), ("REDEEM",), ("SPOT_TO_UM",), ("REDEEM","SPOT_TO_UM"),
                         ("UM_TO_SPOT",), ("SUBSCRIBE",), ("UM_TO_SPOT","SUBSCRIBE"))
             and set(receipts) == {r["key"] for r in sequence})
    prev = None
    for row in sequence:
        key, ref, client = row["key"], row["native_ref"], row["client_id"]
        intent = row["intent"]
        action = row["action"]
        receipt = receipts[key]
        _require(row["owner"] == intent["owner"] == owner and intent["authority"] == authority
                 and intent["method"] == METHOD and type(intent["sequence"]) is int and intent["sequence"] >= 0
                 and intent["sample_id"] == sample_id and row["action"] in FLOW
                 and key == fingerprint([owner, METHOD, sample_id, action, intent["sequence"]])
                 and client == "s2-"+key[:29] and fingerprint(receipt) == row["proof"]
                 and len(receipt["records"]) == 1
                 and type(receipt["opening_at"]) is int and type(receipt["closing_at"]) is int
                 and receipt["opening_at"] <= row["claimed_at"] <= receipt["closing_at"] <= observed
                 and row["claimed_at"]-receipt["opening_at"] <= FUNDING_WINDOW_MS)
        _require(sum(r.get("native_ref") == ref and r["action"] == action for r in rows.values()) == 1)
        _require(set(receipt["before"]) == set(receipt["after"]) == {"um","spot","earn"})
        for wallet in ("before","after"):
            for value in receipt[wallet].values():
                number(value)
        verify_transfer(action, intent["amount"], receipt, owner=owner, native_ref=ref, client_id=client)
        _native(row, receipt, receipt["records"][0])
        if prev:
            _require(prev["closing_at"] < receipt["opening_at"] and prev["after"] == receipt["before"])
        prev = receipt
    if prev:
        _require(all(number(prev["after"][w]) == number(wallets[w]) for w in ("spot", "um", "earn")))
    return actions


def _pending(session, owner):
    return (cash_pending(session, owner, manual=True) or cash_pending(session, owner, manual=False)
            or cash_blocked(session, *owner))


def next_leg(factory, owner, *, read_cut, clock, authority_read, sample_id, receipts, **terms):
    """One scheduler advance, no send callback. Re-read allocation and size on each tick."""
    from .s2_runtime import shared_preview
    now = clock()
    auth = authority_read(owner.copy(), now)
    _require_authority(owner, auth, now)
    if not isinstance(sample_id, str) or not sample_id.strip():
        raise ValueError("S2_CASH_SCOPE_REQUIRED")
    with factory() as session:
        if _pending(session, owner):
            return "QUERY_ONLY", "0"
        prior = ledger(session, owner)
    if any(r["state"] not in FINAL for r in prior.values()):
        return "QUERY_ONLY", "0"
    original = deepcopy(auth)
    native, allocation, signals = read_cut(owner.copy(), deepcopy(auth))
    signals = list(signals)
    at = clock()
    actions = replay(owner, prior, observed=native["observed_at"], wallets=native["wallet_settled"],
                     sample_id=sample_id, authority=auth["authorization_ref"], receipts=receipts)
    release = terms.get("return_proof")
    if release is not None:
        _require(release["sample_id"] == sample_id and not signals)
        if actions in (("REDEEM",), ("SPOT_TO_UM",), ("REDEEM", "SPOT_TO_UM")):
            return "REPLAN", "0"
    else:
        if not signals or signals[0].sample_id != sample_id:
            return "SIGNAL_GONE", "0"
        _require(all(p.decision == signals[0].decision for p in signals)
                 and signals[0].decision % HOUR == 0)
    plan = shared_preview(factory, owner, signals, now=at, authority=auth, native=native,
                          allocation=allocation, **terms)
    end = clock()
    with factory() as session:
        _require(ledger(session, owner) == prior and not _pending(session, owner))
    _require(plan["method"] == SHARED_METHOD and plan["funding_mode"] == SHARED_PREVIEW
             and authority_read(owner.copy(), end) == original == auth and now <= at <= end < auth["expires_at"]
             and 0 <= end-native["observed_at"] <= FUNDING_WINDOW_MS)
    if release is None:
        if not signals[0].decision+180000 <= end < signals[0].decision+240000:
            return "SIGNAL_EXPIRED", "0"
        if plan.get("sample_id", sample_id) != sample_id:
            return "REPLAN", "0"
    action = plan["action"]
    if action == "FUNDS_READY":
        # Cash sufficiency is not an entry mandate. This interface has no entry route.
        return "CASH_OBSERVED", "0"
    if action in FLOW:
        if action in actions or (action == "REDEEM" and "SPOT_TO_UM" in actions):
            return "QUERY_ONLY", "0"
        # Withdrawals from released UM and new strategy demand must not oscillate.
        if (release is None and ("UM_TO_SPOT" in actions or "SUBSCRIBE" in actions)
                or action == "UM_TO_SPOT" and "SUBSCRIBE" in actions):
            return "REPLAN", "0"
        _require(not number(plan["amount"], positive=True) % number(".00000001"))
    return action, plan["amount"]


def inspect_cycle(factory, owner, *, readers, snapshot, clock, decision, history_read, expected_signals=None, **terms):
    """Reuse the scheduled hour, detector, native reader and allocation in one coherent cut."""
    from .s2_allocation import bind_dynamic_readers

    with factory() as session:
        if _pending(session, owner):
            return "QUERY_ONLY", "0"
    now = clock()
    _require(type(decision) is int and decision % HOUR == 0 and "return_proof" not in terms)
    if not decision + 180_000 <= now < decision + 240_000:
        return "SIGNAL_EXPIRED", "0"
    auth = readers.authority_read(owner.copy(), now)
    _require_authority(owner,auth,now)
    signals = list(readers.signal_read(decision, now))
    if expected_signals is not None:
        _require(signals == expected_signals)
    if not signals:
        return "IDLE", "0"
    _require(all(p.decision == decision for p in signals))
    sid = signals[0].sample_id
    archive = history_read(owner.copy(), sid)

    def cut(scope, current):
        _require(current == auth and scope == owner and now <= clock() < decision + 240_000)
        batch = snapshot()
        hooks = bind_dynamic_readers(factory, scope, clock=clock, read_once=lambda:batch)
        native = hooks["native_read"](scope, current)
        allocation = hooks["allocation_read"](scope, current, native)
        _require(list(readers.signal_read(decision,clock())) == signals)
        return native, allocation, signals

    return next_leg(factory, owner, read_cut=cut, clock=clock, authority_read=readers.authority_read,
                    sample_id=sid, receipts=archive, **terms)


def verify_installed_role(owner):
    """Recheck the private role immediately before a candidate cut; never return a signer."""
    import json
    import os
    from pathlib import Path
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    from app.shared_sqlite import private_file
    from backend.services.broker_sync.binance.client import configuration
    from .brokers.binance_spot_execution import quant_configuration
    from .s2_allocation import _unique_fields
    from .s2_cash_scope import FILE, verify_role

    root = Path(os.environ["WEALTHPILOT_SQLITE_CONTRACT"]).parent
    _require(root.is_absolute() and root.resolve(strict=True) == root
             and root.stat().st_uid == os.getuid() and root.stat().st_mode & 0o7777 == 0o700)
    path = root / FILE
    raw = private_file(path, 0o600).read_bytes()
    _require(0 < len(raw) <= 4096 and path.stat().st_nlink == 1)
    doc = json.loads(raw, object_pairs_hook=_unique_fields)
    _require(type(doc) is dict and set(doc) in (
        {"BINANCE_S8_CASH_KEY", "BINANCE_S8_CASH_SECRET"}, {"BINANCE_S8_CASH_KEY", "private_key"}))
    reader, quant = configuration(), quant_configuration()
    _require(reader.account_id == quant.account_id == owner[1])
    signer = None
    if "private_key" in doc:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        _require(isinstance(doc["private_key"], str) and doc["private_key"].isascii())
        try:
            signer = load_pem_private_key(doc["private_key"].encode("ascii"), None)
        except (TypeError, ValueError):
            raise ValueError("S2_CASH_PRIVATE_FORMAT") from None
        _require(isinstance(signer, Ed25519PrivateKey))
    verify_role(doc["BINANCE_S8_CASH_KEY"], doc.get("BINANCE_S8_CASH_SECRET"),
                reader=reader, quant=quant, signer=signer)
    _require(private_file(path, 0o600).read_bytes() == raw and path.stat().st_nlink == 1)
    # No key material, digest of the credential or cached success crosses the owner boundary.


def _scope(owner, at, parent):
    """Rebind only the approved delta. This is not an entry grant or an activation flag."""
    from .s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_CAP, ORDER_OPERATIONS, MANUAL_PREFUND_SOURCE
    from .s2_continuation import original_review_case
    _require_authority(owner, parent, at)
    original = original_review_case(parent)
    _require(parent.get("funding_mode") == MANUAL_PREFUND and parent.get("source") == MANUAL_PREFUND_SOURCE
             and parent["operations"] == list(ORDER_OPERATIONS)
             and number(parent["cap_usdt"], positive=True) <= MANUAL_PREFUND_CAP
             and fingerprint({k:v for k,v in original.items() if k!="authorization_ref"}) == parent["authorization_ref"])
    # No new profile, expiry extension, risk multiplier, move scope or capital source.
    return fingerprint(["bc3a4597fa4644aadfcccf1181ad5ac29d3df038", owner, parent["authorization_ref"], parent["policy_ref"],
                        parent["expires_at"], SHARED_METHOD, "M6_FIRST", "USDT", "SHARED_SETTLED",
                        ["REDEEM","SPOT_TO_UM","UM_TO_SPOT","SUBSCRIBE"], "SAME_OWNER_ONLY"])


def readiness(factory, owner, *, readers, snapshot, clock, decision, history_read, **terms):
    """Same hour, current mandate, role-bound funding preflight. Never a dispatch."""
    from .s2_runtime import read_authority
    from .s2_readiness import preflight
    from .s2_astar import HOUR

    at = clock()
    _require(type(at) is int and "return_proof" not in terms)
    if type(decision) is not int or decision % HOUR or not decision+180_000 <= at < decision+240_000:
        return "SIGNAL_EXPIRED", "0"
    with factory() as session:
        if _pending(session, owner):
            return "QUERY_ONLY", "0"
        original = ledger(session, owner)
    _require(preflight(factory, owner, at) == "LOCAL_ONLY")
    source = read_authority(*owner, at)
    case = _scope(owner, at, source)
    _require(source == readers.authority_read(owner.copy(), at))
    if any(row["state"] not in FINAL for row in original.values()):
        return "QUERY_ONLY", "0"
    marks = list(readers.signal_read(decision, at))
    if not marks:
        return "IDLE", "0"
    _require(all(plan.decision == decision for plan in marks))
    def same_cut():
        from .s2_native_reader import _check_body, _ROUTES, quant_transfer_bit
        batch = snapshot()
        rights = _check_body(batch["receipts"]["rights"], _ROUTES["rights"])
        if not quant_transfer_bit(rights, owner, source, clock(), legacy=True):
            verify_installed_role(owner)
        return batch

    checked = clock()
    _require(at <= checked < min(decision+240_000, source["expires_at"]) and checked-at <= FUNDING_WINDOW_MS)
    result = inspect_cycle(factory, owner, readers=readers, snapshot=same_cut, clock=clock,
                           decision=decision, history_read=history_read, expected_signals=marks, **terms)
    stop = clock()
    with factory() as session:
        _require(not _pending(session,owner) and ledger(session,owner)==original)
    _require(checked <= stop < min(decision+240_000, source["expires_at"]) and stop-at <= FUNDING_WINDOW_MS)
    _require(list(readers.signal_read(decision, stop)) == marks
             and readers.authority_read(owner.copy(), stop) == source
             and preflight(factory, owner, stop) == "LOCAL_ONLY"
             and case == _scope(owner, stop, read_authority(*owner, stop)))
    end = clock()
    _require(at <= stop <= end < min(decision+240_000, source["expires_at"])
             and end-at <= FUNDING_WINDOW_MS)
    return {"status": "ROLE_AND_CUT_ONLY", "scope": case, "action": result[0], "amount": result[1]}
