"""Independent intake status. No order writer, authorization or pre-funding side effects."""
import hmac
import json
import os
from hashlib import sha256
from pathlib import Path

from . import s2_allocation, s2_execution
from .s2_astar import METHOD
from sqlalchemy.exc import SQLAlchemyError


def region_original(owner, observed):
    """Read a previously independently verified venue original in the private host.

    The release owner pins the exact unmodified original AND its verified
    applicability, not a local flag, account-configuration response or country guess.
    Neither pin nor bytes are entry authority. Missing verification stays UNKNOWN.
    """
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
