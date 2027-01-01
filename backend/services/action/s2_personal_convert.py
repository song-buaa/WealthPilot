"""One sealed owner-confirmed personal conversion. No cash credit, calls or ledger edits."""
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path

from .spot_sizing import fingerprint, number


# Opaque, salted commitment to one private, immutable native evidence bundle.
# Never select a case by amount, observed surplus, client argument or environment flag.
_SEAL = "4eda9d02fe6eda910a3543e814254bea25b924861cb2204f93ec186ce35fd186"


def _require(ok):
    if not ok:
        raise ValueError("S2_PERSONAL_RECEIPT_CONFLICT")


def _receipt():
    from app.shared_sqlite import private_file

    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if not contract:
        raise ValueError("S2_PERSONAL_RECEIPT_REQUIRED")
    raw = private_file(Path(contract).parent / "s2-personal-convert-r07.json", 0o600).read_bytes()
    _require(sha256(raw).hexdigest() == _SEAL)
    return json.loads(raw)


def _verify(doc, owner, start, end, pages, proofs, view, observed, product):
    from .s2_principal_only import _PIN

    proof, = proofs
    low = proof["closing_at"]
    cut = doc["cut"]
    _require(doc["schema"] == "wp.s2.personal-convert.v1" and doc["owner_digest"] == fingerprint(owner)
             and view.evidence == _PIN and number(doc["anchor"]) == view.spot_withheld
             and doc["prefund_digest"] == fingerprint(proof) and proof["operation"] == "SPOT_TO_UM"
             and doc["start"] == start <= low < cut <= end
             and doc["page_digests"] == {key: fingerprint(page) for key, page in pages.items()})
    # Keep every route and its original ID in both history digests. In particular
    # there must be no new reverse leg, duplicate, changed ID or second transfer.
    page, = pages["MAIN_FUNDING"]
    leg, = page["rows"]
    flow = doc["conversion"]
    deal, = flow["list"]
    _require(doc["movement"] == [page] and page["total"] == 1 and leg["type"] == "MAIN_FUNDING"
             and leg["status"] == "CONFIRMED" and leg["asset"] == "USDC" and leg["tranId"]
             and flow["moreData"] is False and flow["endTime"] == cut
             and low < flow["startTime"] <= leg["timestamp"] < deal["createTime"] <= cut
             and deal["orderId"] and deal["quoteId"] and deal["orderStatus"] == "SUCCESS"
             and deal["walletType"] == "FUNDING" and deal["fromAsset"] == "USDC" and deal["toAsset"] == "USDT"
             and number(leg["amount"], positive=True) == number(deal["fromAmount"], positive=True))
    personal = number(deal["toAmount"], positive=True)
    prior = number(doc["prior"])
    _require(prior == number(proof["after"]["spot"]) and not view.spot_rewards)
    # The closing Spot already contains prior BONUS. Rebuild each UTC day
    # boundary independently; a late posting is counted by its effective time.
    rewards = doc["history"]["history/rewardsRecord"]
    bonuses = [(r["time"], number(r["rewards"], positive=True)) for r in rewards if r["type"] == "BONUS"]
    _require(len(rewards) < 100 and len(set(t for t, _ in bonuses)) == len(bonuses)
             and all(r["asset"] == "USDT" and r["productId"] == view.product
                     and r["type"] in {"BONUS", "REALTIME"} and r["time"] <= cut for r in rewards))

    def paid(at):
        return sum((q for t, q in bonuses if t <= at), Decimal(0))

    first, second = doc["snapshots"]
    _require(low < first["at"] < second["at"] < leg["timestamp"] and second["at"]-first["at"] == 86400000
             and paid(low) == prior and all(number(s["spot"]) == paid(s["at"]) for s in (first, second)))
    sealed = doc["product"]
    _require(sealed["productId"] == view.product == product["productId"]
             and sealed["asset"] == product["asset"] == "USDT"
             and sealed["autoSubscribe"] is product["autoSubscribe"] is False
             and not number(sealed["collateralAmount"]) and not number(product["collateralAmount"])
             and paid(cut) == number(sealed["cumulativeBonusRewards"]) >= prior > view.spot_withheld)
    # FUNDING identifies the source. No fictional FUNDING_MAIN or inference
    # of strategy capital from a wallet difference. Both balances are sealed.
    spot, = [r for r in doc["spot"] if r["asset"] == "USDT"]
    wallet, = doc["wallets"]["Spot"]
    _require(doc["wallets"]["Funding"] == [] and wallet["asset"] == "USDT"
             and not any(number(wallet[k]) for k in ("locked", "freeze", "withdrawing"))
             and not number(spot["locked"]) and number(spot["free"]) == number(wallet["free"]) == paid(cut)+personal)
    # Subsequent rewards must still close the existing exact counter check.
    _require(number(product["cumulativeBonusRewards"]) >= paid(cut)
             and number(observed) == personal + number(product["cumulativeBonusRewards"]))
    return personal


def exclusion(owner, history, proofs, view, observed, product):
    """Only the authenticated manual batch, never the monthly ledger or AUTO."""
    doc = _receipt()
    if "personal" in history:
        from .s2_personal_flow import replay
        return replay(doc, owner, history, proofs, view, observed, product).personal_spot
    return _verify(doc, owner, history["start"], history["end"], history["pages"],
                   proofs, view, observed, product)
