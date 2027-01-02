"""S2 scoped order/funding lifecycle. No registered writer or trading credentials.

A single account owner uses the original SQL audit journal and Earn mutex.
Every transition requires a fresh observation; an order acknowledgement is
never a position, settlement, or a reason to release margin.
"""
from decimal import Decimal
import json

from sqlalchemy import text

from .s2_principal_only import cash_pending
from .models import AuditLog
from .s2_astar import HOUR, MANUAL_PREFUND, MANUAL_PREFUND_CAP, POOL, METHOD
from .spot_sizing import canonical, fingerprint, floor_units, number

EVENT = "s2_astar_claim"
ZERO = Decimal(0)
FLOW = ("REDEEM", "SPOT_TO_UM", "UM_TO_SPOT", "SUBSCRIBE")
CLOSE = ("STOP", "TAKE", "EXIT")
RECOVERY = {*CLOSE, "CANCEL_ENTRY", "CANCEL_PROTECTION"}
OPS = {*FLOW, *RECOVERY, "ENTRY"}
TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}
OPEN = {"NEW", "PARTIALLY_FILLED"}
FINAL = {"RECONCILED", "EXPIRED_UNSENT", "NATIVE_REJECTION", "ZERO_FILL", "R05_LOCAL_RISK_RETIRED", "R07_RISK_ONLY", "R07_EXTERNAL_ONLY"}


def ledger(session, owner):
    rows = {}
    for log in session.query(AuditLog).filter_by(event_type=EVENT).order_by(AuditLog.id):
        row = json.loads(log.payload)
        if row["owner"] == owner:
            rows[row["key"]] = row
    if any(row["state"]=="R07_RISK_ONLY" for row in rows.values()) and not any(
            row["state"]=="R07_LATE_EVIDENCE" for row in rows.values()):
        from .s2_protection_case import validate_pair
        validate_pair(rows, owner)
    if any(row["state"]=="R07_EXTERNAL_ONLY" for row in rows.values()) and not any(
            row["state"]=="R07_LATE_EVIDENCE" for row in rows.values()):
        from .s2_external_exit import verify_archive
        verify_archive(session, rows, owner)
    return rows


def cash_blocked(session, portfolio_id, account):
    """Called under the original BEGIN IMMEDIATE cash boundary."""
    return any(row["state"] not in FINAL and row["action"] in FLOW
               for row in ledger(session, [portfolio_id, account]).values())


def claim(factory, owner, intent, action, *, now, recheck, _fenced=False, reservation_clock=None, expected_cash=None):
    """Commit before any transport. An ambiguous return is always query-only."""
    if (action not in OPS or intent["asset"] not in POOL or intent["method"] != METHOD
            or not intent["sample_id"] or intent["owner"] != owner or not intent["authority"]):
        raise ValueError("S2_CLAIM_SCOPE")
    mode = intent.get("funding_mode")
    if mode not in (None, MANUAL_PREFUND) or (mode == MANUAL_PREFUND and action in FLOW):
        raise ValueError("S2_FUNDING_OPERATION_NOT_AUTHORIZED")
    shared_entry = action=="ENTRY" and "shared_release" in intent
    if shared_entry:
        from .s2_shared_entry import check_entry
        if (mode != MANUAL_PREFUND or _fenced is not True or reservation_clock is None
                or check_entry(owner, now, intent) != 1):
            raise ValueError("S2_SHARED_ENTRY_SCOPE")
    if mode == MANUAL_PREFUND and action == "ENTRY" and not shared_entry and number(intent["liquid_cap"]) > MANUAL_PREFUND_CAP:
        raise ValueError("S2_PREFUND_CAP_EXCEEDED")
    if action=="ENTRY" and (number(intent.get("quantity",intent["qty"]),positive=True)!=number(intent["qty"],positive=True)
            or number(intent.get("remaining_short","0"))):
        raise ValueError("S2_ENTRY_CONTRACT_MISMATCH")
    if action in {"ENTRY", "REDEEM", "SPOT_TO_UM"} and not intent["ready"] <= now < intent["expiry"]:
        raise ValueError("S2_EXPIRED")
    if action in {"ENTRY","REDEEM","SPOT_TO_UM"} and now>=intent["ready"]+60000:
        raise ValueError("S2_MISSED_PLACEMENT")
    if type(intent["sequence"]) is not int or intent["sequence"]<0 or type(owner) is not list or len(owner)!=2:
        raise ValueError("S2_INVALID_OWNER_OR_REVISION")
    key = fingerprint([owner, METHOD, intent["sample_id"], action, intent["sequence"]])
    with factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        prior = ledger(session, owner)
        if expected_cash is not None:
            if action not in FLOW or prior != expected_cash or any(r["state"] not in FINAL for r in prior.values()):
                raise ValueError("S2_CASH_CUT_MOVED")
        if shared_entry and any(item["state"] not in FINAL for item in prior.values()):
            raise ValueError("S2_SHARED_FLAT_CUT_REQUIRED")
        if action == "ENTRY" and any(item["state"]== "R07_LATE_EVIDENCE" for item in prior.values()):
            raise ValueError("S2_LATE_PARENT_REVIEW_REQUIRED")
        if key in prior:
            if prior[key]["intent"] != intent:
                raise ValueError("S2_INTENT_CONFLICT")
            return None
        if action in {"CANCEL_ENTRY","CANCEL_PROTECTION"}:
            origin = intent.get("cancel_of") or {}
            if not origin or prior.get(origin.get("key")) != origin:
                raise ValueError("S2_CANCEL_REFERENCE_NOT_CURRENT")
        if recheck() is not True:
            raise ValueError("S2_REVOKED_OR_CHANGED")
        if any(old["action"]==action and old["state"] not in FINAL
               and old["intent"]["sample_id"]==intent["sample_id"]
               for old in prior.values()):
            raise ValueError("S2_PRIOR_EFFECT_UNCERTAIN")
        if action in FLOW and any(old["action"] in FLOW and old["intent"]["sample_id"]==intent["sample_id"]
                                  and old["action"]==action for old in prior.values()):
            raise ValueError("S2_SETTLED_FLOW_ALREADY_CONSUMED")
        if action in FLOW or action == "ENTRY":
            if cash_pending(session, owner, manual=mode == MANUAL_PREFUND) or cash_blocked(session,*owner):
                raise ValueError("S2_FUNDS_RECONCILIATION_REQUIRED")
        if action=="ENTRY":
            committed=sum((number(r["intent"]["reserve"],positive=True) for r in prior.values()
                            if r["action"]=="ENTRY" and r["state"] not in FINAL),ZERO)
            utilization = Decimal(1) if shared_entry else Decimal(".90")
            if committed+number(intent["reserve"],positive=True)>number(intent["liquid_cap"])*utilization:
                raise ValueError("S2_CONCURRENT_BUDGET_CONFLICT")
        if action == "ENTRY":
            if (intent["sequence"] != 0 or any(
                    old["action"]=="ENTRY" and old["intent"]["sample_id"]==intent["sample_id"]
                    for old in prior.values())):
                raise ValueError("S2_ENTRY_ALREADY_CONSUMED")
            if any(old["state"]=="CLAIMED" for old in prior.values()):
                raise ValueError("S2_QUERY_BEFORE_NEW_RISK")
            active = {row["intent"]["asset"] for row in prior.values()
                      if row["action"]=="ENTRY" and row["state"] not in FINAL}
            if intent["asset"] in active or len(active)>=4:
                raise ValueError("S2_CONCURRENT_SLOT_CONFLICT")
        # The lock wait and owner proof take time. Stamp the reservation
        # after that proof, without extending the original placement window.
        if reservation_clock is not None:
            committed_at = reservation_clock()
            # Recovery uses the same two-pass owner check as entry. A stamp
            # from before the first check makes this call look like a replay.
            entry = (_fenced and action == "ENTRY" and mode == MANUAL_PREFUND)
            recovery = not _fenced and action in RECOVERY
            cash = expected_cash is not None and action in FLOW
            if (type(committed_at) is not int or committed_at < now
                    or not (entry or recovery or cash)
                    or (cash and committed_at >= intent["expiry"])
                    or (entry and committed_at >= min(intent["expiry"], intent["ready"] + 60_000))):
                raise ValueError("S2_RESERVATION_CLOCK_UNQUALIFIED")
            if shared_entry:
                check_entry(owner, committed_at, intent)
            now = committed_at
        row = dict(owner=owner, key=key, action=action, intent=intent,
                   client_id="s2-"+key[:29], state="CLAIMED", claimed_at=now)
        if action == "ENTRY" and _fenced:
            row["dispatch"] = "RESERVED"
        session.add(AuditLog(event_type=EVENT,payload=canonical(row)))
        session.commit()
        return row


def observe_result(factory, owner, key, *, client_id, state, native_ref, proof):
    """Append a native, correlated observation. Loss of response never creates a second claim."""
    if (state not in {"ACCEPTED","RECONCILED"} or not native_ref or not proof
            or proof.get("client_id")!=client_id or proof.get("native_ref")!=native_ref):
        raise ValueError("S2_NATIVE_EVIDENCE_REQUIRED")
    with factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        registry = ledger(session,owner)
        row = registry.get(key)
        if not row:
            raise ValueError("S2_UNKNOWN_INTENT")
        if any(k != key and old["action"]==row["action"] and old.get("native_ref")==native_ref
               and (row["action"] in FLOW or old["intent"]["asset"]==row["intent"]["asset"])
               for k,old in registry.items()):
            raise ValueError("S2_NATIVE_REFERENCE_REUSED")
        if (row["client_id"] != client_id
                or row.get("native_ref",native_ref) != native_ref):
            raise ValueError("S2_RECEIPT_MISMATCH")
        digest = fingerprint(proof)
        if row["state"] in FINAL or row["state"] == state:
            if row["state"] != state or row["proof"] != digest:
                raise ValueError("S2_TERMINAL_CONFLICT")
            return row
        if state == "RECONCILED":
            if row["action"] in FLOW:
                verify_transfer(row["action"], row["intent"]["amount"], proof, owner=owner,
                                native_ref=native_ref, client_id=client_id)
            elif (row["action"]=="ENTRY" and (proof.get("flat") is not True
                  or proof.get("remaining")!="0" or proof.get("history_complete") is not True
                  or proof.get("no_siblings") is not True)):
                raise ValueError("S2_SLOT_STILL_OCCUPIED")
            elif (proof.get("terminal") is not True or proof.get("reconciled") is not True
                  or proof.get("client_id") != client_id or proof.get("native_ref") != native_ref
                  or proof.get("owner") != owner or proof.get("asset") != row["intent"]["asset"]):
                raise ValueError("S2_ORDER_RECONCILIATION_REQUIRED")
        record = row | {"state":state,"native_ref":native_ref,"proof":digest}
        if state == "RECONCILED" and row["action"] in FLOW and row["intent"].get("cash_pin"):
            # Keep the exact bounded wallet proof in the original durable claim.
            # A crash cannot separate the terminal transition from its evidence.
            from .s2_wallet_roll import _native
            raw, = proof["records"]
            _native(record, proof, raw)
            record["receipt"] = json.loads(canonical(proof))
        session.add(AuditLog(event_type=EVENT,payload=canonical(record)))
        session.commit()
        return record


def verify_transfer(action, amount, proof, *, owner, native_ref, client_id):
    """USDT conservation. Never use total account equity or a synthetic sale as principal."""
    if (proof.get("owner") != owner or proof.get("asset") != "USDT"
            or proof.get("operation") != action or proof.get("native_ref") != native_ref
            or proof.get("client_id") != client_id or proof.get("status") != "SETTLED"
            or proof.get("history_complete") is not True or proof.get("other_activity") is not False
            or proof["closing_at"] <= proof["opening_at"]):
        raise ValueError("S2_SETTLEMENT_SCOPE")
    value = number(amount, positive=True)
    expected = {"SPOT_TO_UM":(-value,value,ZERO),"UM_TO_SPOT":(value,-value,ZERO),
                "REDEEM":(value,ZERO,-value),"SUBSCRIBE":(-value,ZERO,value)}[action]
    changes = tuple(number(proof["after"][k])-number(proof["before"][k])
                    for k in ("spot","um","earn"))
    if expected != changes or number(proof["amount"]) != value:
        raise ValueError("S2_WALLET_NOT_RECONCILED")
    return changes


def accounting(*, opening, sold, bought, fees, funding, closing, funding_complete, fills_complete):
    """Require unique trades; funding is signed (+received, -paid), fees are actual USDT."""
    if funding_complete is not True or fills_complete is not True:
        raise ValueError("S2_ACCOUNTING_UNKNOWN")
    realized=number(sold)-number(bought)-number(fees)
    seen={}
    for ref, cashflow in funding:
        if not ref or isinstance(cashflow,(float,bool)):
            raise ValueError("S2_FUNDING_UNQUALIFIED")
        value=Decimal(str(cashflow))
        if not value.is_finite() or (ref in seen and seen[ref]!=value):
            raise ValueError("S2_FUNDING_CONFLICT")
        seen[ref]=value
    total=realized+sum(seen.values(),ZERO)
    if number(opening)+total != number(closing):
        raise ValueError("S2_CAPITAL_NOT_CLOSED")
    return total


def next_action(intent, fact, *, now, m6_gap="0", paused=False):
    """One deterministic command at most. Never access a venue here.

    The position owner supplies cumulative reconciled quantities for this
    particular strategy and the exact surviving protection receipts. Cancel
    references are never obtained by merely matching a symbol.
    """
    if (intent["asset"] not in POOL or intent["method"] != METHOD or fact["owner"] != intent["owner"]
            or fact["sample_id"] != intent["sample_id"] or fact["asset"] != intent["asset"]
            or not 0 <= now-fact["at"] <= 2000 or fact["complete"] is not True
            or fact["exclusive"] is not True or fact["side"] != "SHORT"
            or type(paused) is not bool or m6_gap is None):
        return "HALT_AND_ALERT"
    if fact["unknown"] is not False:
        return "QUERY_ONLY_ALERT"
    status=fact["entry_state"]
    qty=number(fact["position"])
    filled=number(fact["entered"])
    reduced=number(fact["reduced"])
    if (fact["trigger"] not in {None,"STOP","TAKE","LIQUIDATION"}
            or status=="NEW" and filled or status=="FILLED" and filled!=number(intent["qty"])
            or status=="PARTIALLY_FILLED" and not 0 < filled < number(intent["qty"])
            or status not in OPEN | TERMINAL | {"ABSENT"} or filled > number(intent["qty"],positive=True)
            or filled-reduced != qty or status=="ABSENT" and filled):
        return "RECONCILE_ALERT"
    if status=="ABSENT":
        if paused or number(m6_gap) or now >= min(intent["expiry"],intent["ready"]+60000) or now < intent["ready"] or fact["trigger"]:
            return "SKIP"
        return "ENTRY" if fact["funds_confirmed"] is True else "WAIT_FUNDS"
    if status in OPEN and not fact.get("owned_entry_id"):
        return "RECONCILE_ALERT"
    if fact["protect_state"]=="UNKNOWN":
        return "QUERY_ONLY_ALERT"
    if qty:
        if fact["protect_state"]=="FAILED" or fact["trigger"]=="LIQUIDATION":
            return "CANCEL_ENTRY" if status in OPEN else "EMERGENCY_CLOSE_ALERT"
        if (not intent["ready"] <= fact["first_fill"] < intent["expiry"]
                or fact["first_fill"]>now):
            return "RECONCILE_ALERT"
        if number(fact["stop_qty"])>qty or number(fact["take_qty"])>qty:
            return "RESIZE_OWN_PROTECTION"
        if number(fact["stop_qty"])!=qty:
            return "PROTECT_STOP_FIRST"
        if number(fact["take_qty"])!=qty:
            return "PROTECT_TAKE"
        if fact["protect_state"]!="VERIFIED":
            return "VERIFY_PROTECTION"
        if (number(m6_gap) or fact["trigger"] in {"STOP","TAKE","LIQUIDATION"}
                or now >= fact["first_fill"]+14*24*HOUR):
            if status in OPEN:
                return "CANCEL_ENTRY"
            return "REDUCE_FOR_M6" if number(m6_gap) and not fact["trigger"] and now < fact["first_fill"]+14*24*HOUR else "CLOSE_SHORT"
    if status in OPEN:
        if paused or number(m6_gap) or now >= intent["expiry"] or fact["trigger"]:
            return "CANCEL_ENTRY"
        return "WORKING"
    if qty:
        return "PROTECTED"
    if number(fact["stop_qty"]) or number(fact["take_qty"]):
        return "CANCEL_OWN_SIBLING"
    return "RETURN_SETTLED_CASH" if fact["settled"] is True else "WAIT_RECONCILIATION"


def order_parameters(intent, operation, *, quantity, client_id, remaining_short):
    """USD-M hedge mode: BUY/SHORT can only close that short, never enter long.

    Binance does not allow reduceOnly in hedge mode. Do not send that flag in
    this mode. Unknown mode, manual co-position or unknown result freezes risk.
    """
    qty=number(quantity,positive=True)
    if (intent["asset"] not in POOL or intent["method"] != METHOD
            or not client_id.startswith("s2-") or qty>number(intent["qty"],positive=True)
            or operation not in {"ENTRY","STOP","TAKE","EXIT"}):
        raise ValueError("S2_INVALID_ACTION")
    symbol=intent["asset"]+"USDT"
    base=dict(symbol=symbol,positionSide="SHORT",quantity=str(qty))
    if operation=="ENTRY":
        if number(remaining_short) or qty!=number(intent["qty"]):
            raise ValueError("S2_ENTRY_SCOPE")
        return base | dict(side="SELL",type="LIMIT",price=intent["entry"],timeInForce="GTC",
                           newClientOrderId=client_id)
    if qty>number(remaining_short):
        raise ValueError("S2_CLOSE_EXCEEDS_POSITION")
    if operation=="EXIT":
        return base | dict(side="BUY",type="MARKET",newClientOrderId=client_id)
    return base | dict(side="BUY",algoType="CONDITIONAL",clientAlgoId=client_id,
                       type="STOP_MARKET" if operation=="STOP" else "TAKE_PROFIT_MARKET",
                       workingType="CONTRACT_PRICE",
                       triggerPrice=intent["stop" if operation=="STOP" else "take"])


def reclaim(orders, *, gap):
    """Only owned inventory; never assume unconfirmed unlocks, preserve all exits."""
    required=number(gap)
    actions=[]
    seen=set()
    for row in orders:
        if row["owner"]!="S2":
            continue
        if row["known"] is not True or not row["ref"] or row["ref"] in seen:
            raise ValueError("S2_PREEMPT_RECONCILE")
        seen.add(row["ref"])
        if row["role"] not in {"ENTRY","SHORT"}:
            continue
        actions.append(row)
    remaining=required
    plan=[]
    for row in sorted(actions,key=lambda r:(r["role"]!="ENTRY",r["at"],r["ref"])):
        if not remaining:
            break
        if row["role"]=="ENTRY":
            plan.append(("CANCEL_ENTRY",row["ref"]))
            break  # refresh after every terminal cancellation
        qty=min(number(row["qty"],positive=True),
                (remaining/number(row["net_unit"],positive=True)/number(row["step"],positive=True))
                .to_integral_value(rounding="ROUND_CEILING")*number(row["step"],positive=True))
        plan.append(("REDUCE_FOR_M6",row["ref"],str(qty)))
        break  # never promise proceeds before actual venue credit
    return plan
