"""GET-only native movement selector for an acknowledged S2 cash leg.

Internal to the bound venue reader, never a client proof or cash authority.
Use the existing same-UID terminal wallet pages once. A position page cannot
prove Earn history. Only the native row is returned to the settlement verifier.
"""
from backend.services.portfolio_history.spot_wallet_archive import _routes, _rows
from backend.services.broker_sync.binance.earn import _page
from .m6_capital import verify_history
from .s2_native_reader import _require
from .s2_owner_inputs import FUNDING_WINDOW_MS, _bind, verified_quant_cut
from .s2_wallet_roll import _native
from .spot_sizing import fingerprint


def native_cash_record(owner, row, *, native, history, viewer, clock):
    """For a private projected GET cut only. Missing/delayed evidence rejects.

    Inputs are the in-process reader's native result, immutable covered source
    and its same-account Spot history client. All periods are [opening, cut).
    The caller still verifies activity outside these routes, journal identity,
    the three balances and owner approvals before it may close anything.
    """
    intent = row["intent"]
    opening, cut = intent["opening_at"], native["observed_at"]
    _bind(native, "4.1", owner, clock(), native["policy_ref"], intent["authority"])
    _require(type(owner[0]) is int and len(owner) == 2 and owner[1]
             and row["state"] == "ACCEPTED" and row["owner"] == intent["owner"] == owner
             and owner == native["owner"] == history["owner"] and viewer.config.account_id == owner[1]
             and verified_quant_cut(native)
             and native["transfer_allowed"] is True and native["identity_verified"] is True
             and history["complete"] is True and history["um_exclusive"] is True
             and native["history_digest"] == fingerprint(history)
             and type(opening) is int and type(cut) is int and type(row["claimed_at"]) is int
             and 0 < history["start"] <= opening <= row["claimed_at"] < cut == history["end"]
             and cut - opening < 30 * 86400000 and 0 <= clock() - cut < FUNDING_WINDOW_MS)
    pages = history["pages"]
    verify_history(history["start"], cut, pages, history.get("segments"))
    found = []
    for label, _, transfer in _routes():
        for item in _rows(pages[label], transfer):
            if transfer:
                at = item["timestamp"]
                _require(item["type"] == label and type(at) is int and history["start"] <= at < cut)
                if at >= opening:
                    found.append((label, item))
            elif label == "deposit":
                _require(type(item["insertTime"]) is int and type(item["completeTime"]) is int
                         and history["start"] <= item["insertTime"] <= item["completeTime"] < opening)
            else:
                raise ValueError("S2_CASH_WITHDRAWAL_CONFLICT")

    # Reuse the original exhaustive Simple Earn reader. No row filtering by
    # product or id before checking unrelated movements and opposite legs.
    params = {"startTime": opening, "endTime": cut-1}
    for label, path in (("SUBSCRIBE", "history/subscriptionRecord"),
                        ("REDEEM", "history/redemptionRecord"),
                        ("REWARD", "history/rewardsRecord")):
        _require(0 <= clock()-cut < FUNDING_WINDOW_MS and viewer.config.account_id == owner[1])
        args = params | {"type": "ALL"} if label == "REWARD" else params
        result = _page(viewer, path, args)
        found.extend((label, item) for item in result["rows"])

    _require(len(found) == 1)
    direction, record = found[0]
    action = row["action"]
    expected = {"SPOT_TO_UM": "MAIN_UMFUTURE", "UM_TO_SPOT": "UMFUTURE_MAIN",
                "SUBSCRIBE": "SUBSCRIBE", "REDEEM": "REDEEM"}
    _require(direction == expected[action] and viewer.config.account_id == owner[1]
             and 0 <= clock() - cut <= FUNDING_WINDOW_MS)
    proof = dict(before=intent["before"], after=native["wallet_settled"], closing_at=cut-1)
    field = "time" if action in {"REDEEM", "SUBSCRIBE"} else "timestamp"
    _require(type(record[field]) is int and row["claimed_at"] <= record[field] < cut)
    _native(row, proof, record)
    return record.copy()


def settled_legs(session, owner, cut):
    """Exact replay for the owner readers. No projection of an unresolved claim."""
    from .s2_execution import FLOW, ledger
    from .s2_wallet_roll import replay
    rows = ledger(session, owner)
    legs = sorted((r for r in rows.values() if r["action"] in FLOW), key=lambda r:r["claimed_at"])
    if not legs:
        return []
    by_sample = {}
    prior = 0
    for row in legs:
        intent = row["intent"]
        proof = row["receipt"]
        _require(intent["cash_pin"] and row["state"] == "RECONCILED"
                 and intent["history_digest"] == proof["history_digest"]
                 and intent["before"] == proof["before"]
                 and prior < intent["opening_at"] == proof["opening_at"] and proof["closing_at"] < cut)
        prior = proof["closing_at"]
        by_sample.setdefault(intent["sample_id"], {})[row["key"]] = proof
    for sample, evidence in by_sample.items():
        last = max(evidence.values(),key=lambda proof: proof["closing_at"])
        first = rows[next(iter(evidence))]
        replay(owner, rows, observed=cut, wallets=last["after"], sample_id=sample,
               authority=first["intent"]["authority"], receipts=evidence)
    return [dict(key=row["key"], action=row["action"], native_ref=row["native_ref"],
                 claimed_at=row["claimed_at"], intent={k:row["intent"][k] for k in
                 ("amount","product","opening_at","before")}, proof=row["receipt"]) for row in legs]
