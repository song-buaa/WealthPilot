"""Only settled open-leg cash may reach the original isolated ENTRY guards.

A private, separate R07.3 receipt is required even if no movement is needed.
Never promote a preview or use the Spot/Earn leg to certify exchange margin.
"""
import os
from decimal import Decimal

from .s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_CAP, SHARED_METHOD, METHOD
from .spot_sizing import fingerprint, number

PIN = "WEALTHPILOT_S2_SHARED_RELEASE_SHA256"
FIELD = "shared_release"


def _check(good):
    if not good:
        raise ValueError("S2_ENTRY_RELEASE_MISMATCH")


def settled(owner, now, parent, native, allocation):
    """Original ownership already verified. Derive book and confirmed UM independently."""
    from .s2_shared_dispatch import release_scope
    from .s2_owner_inputs import verified_quant_cut
    from .quant_ops import operations

    pin, expires = release_scope(owner,now,parent)
    _check(native["transfer_allowed"] is True and verified_quant_cut(native) and not native["occupied_s2"]
           and native["observed_at"] <= now < expires and native["owner"] == owner
           and native["policy_ref"]==parent["policy_ref"] and native["authority_ref"]==parent["authorization_ref"]
           and not allocation["occupied_s2"] and allocation["m6_pending"] is False
           and not number(allocation["withheld"]) and type(now) is int)
    sleeves = allocation["shared_sleeves"]
    protected = number(allocation["m6_reserved"])
    total = number(allocation["shared_settled"])
    # Do not infer a reservation's wallet. Until cash has settled, the protected
    # portion must be fully locatable outside the short venue.
    _check(sum((number(sleeves[k]) for k in ("earn","spot","um")),Decimal("0"))==total
           and protected <= number(sleeves["spot"]) + number(sleeves["earn"]))
    cap = number(operations(owner[0],consumer="ASTAR")["astar_limit_usdt"],positive=True)
    free = min(number(sleeves["um"]), number(native["um_available"]), total - protected)
    if cap < MANUAL_PREFUND_CAP:
        free = min(cap,free)
    _check(free >= 0)
    seal = dict(pin=pin, policy=parent["policy_ref"], authority=parent["authorization_ref"],
                cap=str(free), method=SHARED_METHOD, expires=expires, settled_at=native["observed_at"],
                snapshot=fingerprint(native), allocation=fingerprint(allocation))
    return seal


def verify(owner, parent, now, record, *, active=True):
    """Check live first-issuance and allow old immutable journal correlation for exits only."""
    from .s2_owner_inputs import FUNDING_WINDOW_MS, _digest
    _check(isinstance(record,dict) and set(record)=={
        "pin","policy","authority","cap","method","expires","settled_at","snapshot","allocation"}
           and type(now) is int and type(record["expires"]) is int and type(record["settled_at"]) is int
           and all(_digest(record[k]) for k in ("pin","snapshot","allocation"))
           and record["method"] == SHARED_METHOD and parent["funding_mode"] == MANUAL_PREFUND
           and record["policy"] == parent["policy_ref"] and record["authority"] == parent["authorization_ref"]
           and parent["approved_at"] <= record["settled_at"] <= now < record["expires"] <= parent["expires_at"]
           and now - record["settled_at"] <= FUNDING_WINDOW_MS)
    if active:
        from .s2_shared_dispatch import release_scope
        _check(release_scope(owner, now, parent) == (record["pin"],record["expires"]))
    return number(record["cap"])


def stamp(owner, parent, now, source):
    """An installed but incomplete seal vetoes expansion; controls can always narrow."""
    doc = (source or {}).get(FIELD)
    if not os.environ.get(PIN) and doc is None:
        return None
    amount = verify(owner,parent,now,doc)
    _check(doc["settled_at"]==source["as_of_ms"] and doc["allocation"]==source["capital_digest"]
           and doc["snapshot"]==source["native_digest"])
    return amount


def check_entry(owner, at, intent):
    from .s2_runtime import read_authority
    from .quant_ops import operations
    controls = operations(owner[0], consumer="ASTAR")
    limit = number(controls["astar_limit_usdt"], positive=True)
    source = intent[FIELD]
    parent = read_authority(*owner,at)
    _check(parent and type(owner[0]) is int and parent["portfolio_id"] == owner[0] and parent["account"] == owner[1])
    _check(intent["owner"]==owner and intent["method"]==METHOD
           and intent["funding_mode"]==MANUAL_PREFUND and intent["authority"]==parent["authorization_ref"]
           and number(intent["liquid_cap"],positive=True)==verify(owner,parent,at,source)
           and controls["astar_entry"] is True
           and (limit == MANUAL_PREFUND_CAP or number(intent["liquid_cap"]) <= limit))
    return Decimal(1)
