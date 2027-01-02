"""Independent intake status. No order writer, authorization or pre-funding side effects."""
import hmac
import json
import os
from hashlib import sha256
from pathlib import Path

from . import s2_allocation, s2_execution
from .s2_astar import MANUAL_PREFUND, METHOD
from sqlalchemy.exc import SQLAlchemyError


def region_original(owner, observed):
    """Read a pinned private review, including the binding to the original evidence.

    The release owner pins the exact unmodified original AND its verified
    applicability, not a local flag, account-configuration response or country guess.
    Neither pin nor bytes are entry authority. Missing verification stays UNKNOWN.
    """
    doc, raw = _pinned_review()
    if doc["schema"] == "wp.s2.verified-scope.v2":
        try:
            _check_joint_review(doc, raw, owner, observed)
        except (AttributeError, LookupError, TypeError, ArithmeticError, ValueError, SQLAlchemyError) as exc:
            raise ValueError("S2_JOINT_REVIEW_INVALID") from exc
        return raw
    if (doc["owner"] != owner or type(doc["owner"][0]) is not int
            or doc["schema"] != "wp.s2.verified-scope.v1" or doc["method"] != METHOD
            or doc["venue"] != "BINANCE" or doc["product"] != "USDT_PERPETUAL"
            or doc["disposition"] != "ELIGIBLE" or doc["source"] != "VENUE_ORIGINAL"
            or doc["original_sha256"] != sha256(raw).hexdigest()
            or type(doc["verified_at"]) is not int or type(doc["expires_at"]) is not int
            or not 0 < doc["verified_at"] <= observed < doc["expires_at"]
            or not isinstance(doc["review_ref"], str) or not doc["review_ref"].strip()):
        raise ValueError("S2_REGION_SCOPE_MISMATCH")
    return raw


def _pinned_review():
    from app.shared_sqlite import private_file

    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    commitment = os.environ.get("WEALTHPILOT_S2_VERIFIED_SCOPE_SHA256", "")
    if not contract or len(commitment) != 64:
        raise ValueError("S2_REGION_SOURCE_MISSING")
    root = Path(contract).parent
    raw = private_file(root / "s2-product-original.bin", 0o600).read_bytes()
    meta = private_file(root / "s2-product-scope.json", 0o600).read_bytes()
    if (not raw.strip() or not hmac.compare_digest(sha256(meta).hexdigest(), commitment)):
        raise ValueError("S2_REGION_CONFLICT")
    doc = json.loads(meta, object_pairs_hook=s2_allocation._unique_fields)
    if not isinstance(doc, dict):
        raise ValueError("S2_REGION_SCOPE_MISMATCH")
    return doc, raw


def _check_joint_review(doc, raw, owner, observed):
    """One release-reviewed personal confirmation AND the matching authenticated GETs.

    The host commitment covers the independent review, including the PO statement.
    This is not a jurisdiction determination by the account API. Live technical
    permissions still have to pass on the entry batch; a denial blocks.
    """
    from .s2_runtime import read_authority
    from .s2_owner_inputs import _require_authority

    auth = read_authority(*owner, observed)
    _require_authority(owner, auth, observed)
    # Replay the sealed GET batch against the exact document it observed.
    # The current policy proof stays on this cut and on live risk inputs.
    from .s2_continuation import original_review_case
    _verify_bound_review(doc, raw, owner, observed, original_review_case(auth))


def _verify_bound_review(doc, raw, owner, observed, auth):
    from backend.services.broker_sync.binance.client import verify_spot_identity
    from .s2_native_reader import _check_body, _require, _ROUTES
    from .s2_runtime import contract_grid
    from .spot_sizing import fingerprint
    from .s2_owner_inputs import _digest

    _require(auth.get("funding_mode") == MANUAL_PREFUND and type(owner[1]) is str and owner[1])
    _require(type(observed) is int and type(owner[0]) is int
             and doc["owner"] == owner and type(doc["owner"][0]) is int
             and doc["method"] == METHOD and doc["venue"] == "BINANCE"
             and doc["product"] == "USDT_PERPETUAL" and doc["source"] == "OWNER_AND_NATIVE_GET"
             and doc["disposition"] == "OWNER_CONFIRMED"
             and _digest(doc["review_ref"]) and doc["review_ref"] not in {doc["owner_statement_sha256"], doc["original_sha256"]}
             and doc["authorization_ref"] == auth["authorization_ref"]
             and doc["original_sha256"] == sha256(raw).hexdigest())
    start = doc["captured_at"]
    _require(all(type(doc[k]) is int for k in ("captured_at", "verified_at", "expires_at"))
             and auth["approved_at"] <= start <= doc["verified_at"] <= observed
             < doc["expires_at"] <= auth["expires_at"])
    _require(_digest(doc["owner_statement_sha256"])
             and auth["approval_ref"] == "pm-po-sha256:" + doc["owner_statement_sha256"])
    packet = json.loads(raw, object_pairs_hook=s2_allocation._unique_fields)
    _require(isinstance(packet, dict) and set(packet) == {"spot", "rights", "mode", "config", "venue"})
    batch = fingerprint([owner, start, auth["policy_ref"], auth["authorization_ref"]])
    for key, row in packet.items():
        _require(isinstance(row, dict) and row["batch_id"] == batch
                 and row["owner"] == owner and type(row["owner"][0]) is int
                 and row["method"] == "GET" and row["unfiltered"] is True
                 and type(row["start"]) is int and type(row["end"]) is int
                 and start <= row["start"] <= row["end"] <= min(start+10_000, doc["verified_at"]))
    data = {k: _check_body(row, _ROUTES[k]) for k, row in packet.items()}
    verify_spot_identity(data["spot"], owner[1])
    _require(data["spot"]["canTrade"] is True and data["rights"]["enableSpotAndMarginTrading"] is True)
    key, mode = data["rights"], data["mode"]
    from .s2_native_reader import quant_transfer_bit
    quant_transfer_bit(key, owner, auth, observed)
    _require(not any(mode.get(k) is True for k in ("restricted", "isRestricted", "tradingDisabled")))
    _require(key["enableFutures"] is True and key["enableReading"] is True
             and key["enableWithdrawals"] is False and key["enableInternalTransfer"] is False
             and mode["canTrade"] is True
             and mode["dualSidePosition"] is True and mode["multiAssetsMargin"] is False)
    grid = contract_grid(data["venue"]["symbols"], data["config"], identity=True,
                         hedge=mode["dualSidePosition"], multi_asset=mode["multiAssetsMargin"],
                         futures=key["enableFutures"], transfer=key["permitsUniversalTransfer"],
                         authorization=auth["authorization_ref"], at=max(row["end"] for row in packet.values()),
                         observed_at=start, transfer_required=False)
    _require(grid and all(row["gate"] == "QUALIFIED" for row in grid.values()))


def preflight(factory, owner, now):
    """Independent, non-authorizing checks even without an approval or first transfer."""
    from .m6_capital import read_prefund_proofs
    from .s2_coverage import _private_legs
    from .s2_principal_only import prefund_view

    if (type(owner[0]) is not int or owner[0] <= 0 or type(owner[1]) is not str or not owner[1].strip()):
        return "OWNER_UNKNOWN"
    reasons = []
    try:
        region_original(owner.copy(), now)
    except (ValueError, TypeError, LookupError, OSError, RuntimeError):
        reasons.append("REGION_UNKNOWN")
    try:
        with factory() as db, db.no_autoflush:
            book = prefund_view(db, *owner)
            if not book.principal:
                reasons.append("NO_PRINCIPAL")
            if s2_execution.cash_blocked(db, *owner):
                reasons.append("INFLIGHT")
    except (ValueError, TypeError, LookupError, OSError, RuntimeError, ArithmeticError, SQLAlchemyError):
        reasons.append("PRINCIPAL_UNKNOWN")
    try:
        _private_legs(owner)
        if not read_prefund_proofs(*owner):
            reasons.append("PREFUND_UNKNOWN")
    except (ValueError, LookupError, TypeError, OSError, ArithmeticError, RuntimeError):
        reasons.append("PREFUND_UNKNOWN")
    return "_".join(reasons) or "LOCAL_ONLY"
