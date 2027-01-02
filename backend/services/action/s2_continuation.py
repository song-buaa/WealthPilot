from hashlib import sha256
import hmac
import json
import os
from pathlib import Path

from app.shared_sqlite import private_file
from backend.services.investment_policy.colocated import configured_store
from backend.services.investment_policy.contracts import digest
from backend.services.investment_policy.formal_publisher import verify_formal_release
from backend.services.investment_policy.store import clock

from .spot_sizing import fingerprint

OLD = "a6477f43e7608aa8e5ddf0a8cda91d893c2a7a877142073600ff284f83837557"
ACTIVE = "d951824d2a522fba0c38ba0c61e75e6bd38a1a9edb1a2412395d35afaa36e63b"


def _release_pair(scope, current):
    """Recheck the two real releases on one read-only cut, including newer events."""
    from .s2_native_reader import _require
    _require(current["release"]["verified_release_approval"]["operation"] == "PUBLISH_L2")
    store = configured_store(os.environ["WEALTHPILOT_POLICY_DB_PATH"],
                             shared_contract=os.environ["WEALTHPILOT_POLICY_SHARED_CONTRACT"])
    with store.connection() as db:
        rows = db.execute("SELECT * FROM policy_releases WHERE scope=? ORDER BY sequence DESC", (scope,)).fetchall()
        _require(len(rows) == 13)
        snapshots = []
        for seq, expected, row in zip((13, 12), (ACTIVE, OLD), rows[:2]):
            release = store._read(row)
            bundle = store._bundle(db, scope, release["bundle_id"])
            _require(row["sequence"] == seq and row["bundle_id"] == bundle["bundle_id"]
                     and release["scope"] == scope == bundle["scope"]
                     and release["environment"] == "PRODUCTION" and release["synthetic"] is False
                     and release["action"] == "RELEASE" and release["predecessor_sequence"] == seq-1
                     and digest(bundle) == release["bundle_sha256"] == expected)
            verify_formal_release(store, db, bundle, release)
            events = db.execute("SELECT * FROM policy_events WHERE scope=? AND bundle_id=?",
                                (scope, bundle["bundle_id"])).fetchall()
            _require(any(ev["state"] == "APPROVED" and ev["approval_ref"]
                         and clock(ev["recorded_at"]) <= clock(release["effective_at"])
                         for ev in map(store._read, events)))
            if seq == 13:
                _require(current["policy_reference"]["bundle_sha256"] == expected
                         and current["snapshot"] == bundle["snapshot"]
                         and current["release"]["request_sha256"] == release["request_sha256"])
                start = int(clock(release["effective_at"]).timestamp()*1000)
                receipt = digest(release)
            snapshots.append(bundle["snapshot"])
        for key in ("short_direction", "strategy_earn"):
            _require(snapshots[0][key] and digest(snapshots[0][key]) == digest(snapshots[1][key]))
        return receipt, start


def continuation(folder, raw, doc, context, now):
    """A separately pinned resumption never changes the scope of the original grant."""
    from .s2_astar import MANUAL_PREFUND_CAP
    from .spot_sizing import number
    from .s2_allocation import _unique_fields
    from .s2_native_reader import _require
    from .s2_readiness import _pinned_review, _verify_bound_review
    pin = os.environ.get("WEALTHPILOT_S2_CONTINUATION_SHA256", "")
    root = Path(folder)
    if not pin:
        return None
    record = private_file(root / "s2-astar-continuation.json", 0o600).read_bytes()
    _require(hmac.compare_digest(sha256(record).hexdigest(), pin))
    meta = json.loads(record, object_pairs_hook=_unique_fields)
    proof = private_file(root / "s2-astar-resumption.bin", 0o600).read_bytes()
    owner = [doc["portfolio_id"], doc["account"]]
    scope = f"portfolio:{owner[0]}"
    original = fingerprint(doc)
    _require(isinstance(meta, dict) and type(meta["issued_at"]) is int and type(now) is int
             and type(owner[0]) is int and type(owner[1]) is str and owner[1]
             and number(doc["cap_usdt"], positive=True) <= MANUAL_PREFUND_CAP
             and doc["policy_ref"] == OLD and context["policy_reference"]["scope"] == scope
             and context["policy_reference"]["bundle_sha256"] == ACTIVE and proof.strip())
    receipt, start = _release_pair(scope, context)
    expected = dict(schema="wp.s2.astar.continuation.v1", owner=owner, enabled=True,
                    authorization_ref=original, source_sha256=sha256(raw).hexdigest(),
                    scope_sha256=os.environ["WEALTHPILOT_S2_VERIFIED_SCOPE_SHA256"],
                    approval_ref=doc["approval_ref"], old_bundle=OLD, active_bundle=ACTIVE,
                    pm_receipt_sha256=sha256(proof).hexdigest(), release_sha256=receipt,
                    issued_at=meta["issued_at"], expires_at=doc["expires_at"])
    _require(fingerprint(meta) == fingerprint(expected)
             and doc["approved_at"] < start <= meta["issued_at"] <= now < doc["expires_at"])
    region, packet = _pinned_review()
    _require(region["schema"] == "wp.s2.verified-scope.v2" and region["verified_at"] < start)
    _verify_bound_review(region, packet, owner, now, doc | {"authorization_ref": original})
    # On the wire the authority is always the immutable Owner case. Live
    # risk inputs carry the active release, never the archived GET batch.
    return doc | {"authorization_ref": original, "policy_ref": ACTIVE}


def original_review_case(auth):
    """Resolve only the policy tag of the pinned historical GETs, never a grant."""
    if auth["policy_ref"] == ACTIVE:
        source = {k: v for k, v in auth.items() if k != "authorization_ref"}
        if fingerprint(source) != auth["authorization_ref"]:
            if fingerprint(source | {"policy_ref": OLD}) != auth["authorization_ref"]:
                raise ValueError("S2_PRIOR_BINDING_CONFLICT")
            return auth | {"policy_ref": OLD}
    return auth
