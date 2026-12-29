"""Examine scoped native protection in OFF mode. No client or command adapter."""
from .s2_astar import METHOD, POOL
from .s2_execution import FINAL, OPEN, TERMINAL, next_action
from .spot_sizing import fingerprint, number


def project_position(owner, row, siblings, snapshot, now):
    """Use a preverified 4.1 position envelope, never the flat-entry projection.

    The source must provide exclusive attribution and cumulative entry and
    reduction history, plus every surviving native leg for this sample.
    """
    intent = row["intent"]
    asset = intent["asset"]
    if (row["action"] != "ENTRY" or row["state"] != "ACCEPTED"
            or row["owner"] != owner or intent["owner"] != owner or intent["method"] != METHOD
            or asset not in POOL or snapshot["owner"] != owner
            or snapshot["entry_key"] != row["key"] or snapshot["method"] != METHOD
            or snapshot["journal_digest"] != fingerprint(siblings)
            or snapshot["complete"] is not True or snapshot["exclusive"] is not True
            or snapshot["history_complete"] is not True or snapshot["inflight"] is not False
            or type(snapshot["observed_at"]) is not int or not 0 <= now-snapshot["observed_at"] <= 2_000):
        raise ValueError("S2_POSITION_OWNER_UNQUALIFIED")
    orders = snapshot["orders"]
    if type(orders) is not list or len(orders) > 4:
        raise ValueError("S2_POSITION_HISTORY_INCOMPLETE")
    linked = {}
    seen = set()
    refs = set()
    for leg in siblings:
        if (leg["owner"] != owner or leg["intent"]["owner"] != owner
                or leg["intent"]["sample_id"] != intent["sample_id"]
                or leg["intent"]["asset"] != asset or leg["intent"]["method"] != METHOD
                or leg["state"] == "CLAIMED"):
            raise ValueError("S2_POSITION_REQUIRES_QUERY")
        action = leg["action"]
        if leg["state"] in FINAL:
            continue
        expected = fingerprint([owner, METHOD, intent["sample_id"], action, leg["intent"]["sequence"]])
        if (leg["state"] != "ACCEPTED" or leg["key"] != expected
                or leg["client_id"] != "s2-" + expected[:29] or action not in {"ENTRY","STOP","TAKE","EXIT"}
                or action in linked or not leg.get("native_ref")):
            raise ValueError("S2_POSITION_REFERENCE_CONFLICT")
        matches = [o for o in orders if o["client_id"] == leg["client_id"]]
        if len(matches) != 1 or leg["client_id"] in seen:
            raise ValueError("S2_POSITION_REFERENCE_CONFLICT")
        identity = (action in {"STOP", "TAKE"}, leg["native_ref"])
        if identity in refs:
            raise ValueError("S2_NATIVE_REF_REUSED")
        refs.add(identity)
        seen.add(leg["client_id"])
        item = matches[0]
        if (item["native_ref"] != leg["native_ref"] or item["asset"] != asset
                or item["owner"] != owner or item["sample_id"] != intent["sample_id"]
                or item["side"] != ("SELL" if action=="ENTRY" else "BUY")
                or item["position_side"] != "SHORT" or item["action"] != action
                or item["fills_complete"] is not True or item["unknown"] is not False
                or item["state"] not in OPEN | TERMINAL
                or number(item["quantity"], positive=True) != number(leg["intent"].get("quantity", leg["intent"]["qty"]), positive=True)
                or number(item["filled"]) > number(item["quantity"])):
            raise ValueError("S2_POSITION_CORRELATION")
        if action == "ENTRY" and (item.get("limit_price") != intent["entry"]
                or number(item["quantity"]) != number(intent["qty"])):
            raise ValueError("S2_POSITION_PRICE_MISMATCH")
        if (item["state"] == "NEW" and number(item["filled"])
                or item["state"] == "FILLED" and number(item["filled"]) != number(item["quantity"])
                or item["state"] == "PARTIALLY_FILLED" and not 0 < number(item["filled"]) < number(item["quantity"])):
            raise ValueError("S2_FILL_STATE_CONFLICT")
        if action in ("STOP","TAKE") and (item["trigger_price"] != intent[action.lower()]
                or item["basis"] != "CONTRACT_PRICE"):
            raise ValueError("S2_PROTECTION_MISMATCH")
        linked[action] = item
    if len(linked) != len(orders) or linked["ENTRY"]["client_id"] != row["client_id"]:
        raise ValueError("S2_UNSCOPED_POSITION")
    entry = linked["ENTRY"]
    exits = [o for k,o in linked.items() if k!="ENTRY"]
    if (any(number(o["filled"]) for o in exits) or "EXIT" in linked
            or number(snapshot["reduced"]) or number(entry["filled"]) != number(snapshot["quantity"])):
        # Closing claims need exact child trade and fee reconciliation before any resize.
        raise ValueError("S2_EXIT_RECEIPTS_REQUIRED")
    fact = dict(owner=owner, sample_id=intent["sample_id"], asset=asset, side="SHORT",
                at=snapshot["observed_at"], complete=True, exclusive=True, unknown=False,
                entry_state=entry["state"], owned_entry_id=entry["client_id"],
                first_fill=entry["first_fill"], entered=entry["filled"], reduced="0",
                position=snapshot["quantity"], protect_state=snapshot["protect_state"],
                trigger=snapshot["trigger"], settled=False, funds_confirmed=False)
    for kind in ("STOP","TAKE"):
        protection = linked.get(kind)
        fact[kind.lower()+"_qty"] = (protection["quantity"] if protection and protection["state"]=="NEW" else "0")
    return fact


def read_position(owner, row, siblings, snapshot, now):
    fact = project_position(owner, row, siblings, snapshot, now)
    return next_action(row["intent"], fact, now=now, paused=True, m6_gap="0")


def protection_state(owner, rows, position_read, clock):
    """OFF summary only. Do not recover a claim through an adapter that appends to the journal."""
    active = [r for r in rows if r["state"] not in FINAL]
    alert = "QUERY_ONLY_ALERT" if any(r["state"] == "CLAIMED" for r in active) else None
    if not active:
        return None
    if not callable(position_read):
        return alert or "RECONCILE_BEFORE_NEW_RISK"
    for row in active:
        if row["action"] != "ENTRY" or row["state"] != "ACCEPTED":
            continue
        group = [r for r in rows if r["intent"]["sample_id"] == row["intent"]["sample_id"]]
        if any(r["state"] == "CLAIMED" for r in group):
            alert = "S2_PROTECTION_RECONCILIATION_BLOCKED"
            continue
        try:
            snapshot = position_read(owner.copy(), row["key"])
            action = read_position(owner, row, group, snapshot, clock())
            if action == "EMERGENCY_CLOSE_ALERT" or (
                    action == "CANCEL_ENTRY" and (snapshot["protect_state"] == "FAILED"
                    or snapshot["trigger"] == "LIQUIDATION") and number(snapshot["quantity"]) > 0):
                return "EMERGENCY_CLOSE_ALERT"
            if action != "PROTECTED":
                alert = "S2_PROTECTION_RECONCILIATION_BLOCKED"
        except (OSError, LookupError, ValueError, ArithmeticError, AttributeError, TypeError, RuntimeError):
            alert = "S2_PROTECTION_RECONCILIATION_BLOCKED"
    return alert or "RECONCILE_BEFORE_NEW_RISK"
