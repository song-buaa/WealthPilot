"""Read one sealed PO decision in the manual-prefund view only. No ledger writes."""
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
from typing import NamedTuple

from . import m6_capital, m6_earn
from .models import AuditLog
from .spot_sizing import fingerprint, number


# Opaque commitment to one private document (including the exact ACCEPTED
# record, prior balances, opening allocation, evidence digest and exclusions).
# No general allowlist, amount tolerance, or caller-selected business key.
_PIN = "1cfe1f9b0413077171c50edc2d21d7f2a26b88746984a913e022eb42abe34923"


class PrincipalView(NamedTuple):
    principal: Decimal
    spot_rewards: Decimal
    product: str | None
    spot_withheld: Decimal
    evidence: str | None

    def qualified_spot(self, observed):
        # Leave the exact bridge downstream intact. Any new unexplained delta
        # must still fail there, even if it happens to be positive.
        return number(number(observed) - self.spot_withheld)


def _receipt():
    from app.shared_sqlite import private_file
    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if not contract:
        return None
    path = Path(contract).parent / "s2-single-principal.json"
    if not path.exists() and not path.is_symlink():
        return None
    raw = private_file(path, 0o600).read_bytes()
    if sha256(raw).hexdigest() != _PIN:
        raise ValueError("S2_PRINCIPAL_RECEIPT_CONFLICT")
    return json.loads(raw)


def prefund_view(session, portfolio_id, account):
    """S2 reserved principal only. M6 still sees ACCEPTED and cannot redispatch."""
    prior, rewards, product, pending = m6_earn.journal(session, portfolio_id, account, before_manual=True)
    if pending is None:
        from .m6_earn_history import bridge_receipt
        if bridge_receipt(session, [portfolio_id, account]):
            # Keep the original gross presentation: the manual redemption is
            # independently verified and subtracted once downstream.
            return PrincipalView(prior, rewards, product, number(_receipt()["spot_withheld"]), _PIN)
        return PrincipalView(prior, rewards, product, Decimal(0), None)
    proof = _receipt()
    if not proof or proof["schema"] != "wp.s2.single-principal.v1":
        raise ValueError("S2_PRINCIPAL_PROOF_MISSING")
    owner = [portfolio_id, account]
    transfer = pending["transfer"]
    opening = m6_capital._opening(session, portfolio_id, account)
    if (pending["state"] != "ACCEPTED" or transfer["operation"] != "subscribe"
            or pending["owner"] != owner or transfer["product"] != product
            or proof["accepted"] != pending or not opening or proof["opening"] != opening
            or proof["rewards"] != "UNKNOWN" or proof["residual"] != "UNKNOWN"
            or number(proof["prior_principal"]) != prior or number(proof["prior_rewards"]) != rewards):
        raise ValueError("S2_PRINCIPAL_SCOPE_CONFLICT")
    # A reused broker ID, extra claim or partial replay must not consume this
    # decision twice, even if the ordinary journal retained only the last row.
    records = []
    for log in session.query(AuditLog).filter_by(event_type=m6_earn.EVENT).order_by(AuditLog.id):
        row = json.loads(log.payload)
        if row["owner"] == owner and (row["key"] == pending["key"]
                                     or str(row.get("broker_id")) == pending["broker_id"]):
            records.append(row)
    claim = pending | {"state": "CLAIMED"}
    del claim["broker_id"]
    amount = number(transfer["amount"], positive=True)
    if (records != [claim, pending] or pending["key"] != fingerprint([*owner, "subscribe", transfer["opportunity"]])
            or number(pending["opening"]["spot_free"]) != amount or number(pending["opening"]["locked_usdt"])
            or pending["opening"]["open_refs"] or prior + amount != number(opening["event"]["amount"])):
        raise ValueError("S2_PRINCIPAL_CHAIN_CONFLICT")
    return PrincipalView(prior + amount, rewards, product, number(proof["spot_withheld"]), _PIN)


def cash_pending(session, owner, *, manual):
    """Recheck inside the original session. All ordinary funding keeps its old veto."""
    if not manual:
        return m6_earn.journal(session, *owner)[3] is not None
    try:
        prefund_view(session, *owner)
    except (ValueError, OSError, ArithmeticError, TypeError, KeyError):
        return True
    return False
