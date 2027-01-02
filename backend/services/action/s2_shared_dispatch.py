"""R07.3: a single, durable same-owner wallet leg. A preview cannot call the adapter."""
import json
import hmac
import os
import re
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from app.shared_sqlite import private_file
from .s2_astar import METHOD, SHARED_METHOD
from .s2_execution import FLOW, FINAL, ledger, claim, observe_result, verify_transfer
from .s2_owner_inputs import FUNDING_WINDOW_MS
from .s2_wallet_roll import _scope, _require, _native, _pending, next_leg
from .spot_sizing import fingerprint, number


def release_scope(owner, at, parent):
    """Host pin is installed only after protected same-tree funding acceptance."""
    from .s2_allocation import _unique_fields
    from .s2_runtime import read_authority
    from .quant_ops import accepts

    root = Path(os.environ["WEALTHPILOT_SQLITE_CONTRACT"]).parent
    pin = os.environ.get("WEALTHPILOT_S2_SHARED_RELEASE_SHA256", "")
    ref = _scope(owner, at, parent)
    _require(pin and read_authority(*owner, at) == parent
             and accepts(owner[0],"astar_entry") is True)
    payload = private_file(root/"s2-shared-release.json",0o600).read_bytes()
    _require(hmac.compare_digest(sha256(payload).hexdigest(),pin))
    doc = json.loads(payload,object_pairs_hook=_unique_fields)
    # No absolute amount, no other assets, no transferable strategy authority.
    _require(isinstance(doc,dict) and type(doc.get("active_at")) is int
             and type(doc.get("expires_at")) is int and type(at) is int
             and parent["approved_at"] <= doc["active_at"] <= at < doc["expires_at"] <= parent["expires_at"])
    expected = dict(schema="wp.s2.shared.r07.3", owner=owner, scope=ref,
                    authority=parent["authorization_ref"], policy=parent["policy_ref"],
                    basis="QUALIFIED_SHARED_SETTLED_USDT", method=SHARED_METHOD,
                    asset="USDT", m6_first=True, gross_usage="1.00", external=False,
                    actions=list(FLOW), credential="BINANCE_QUANT", enabled=True,
                    active_at=doc["active_at"],expires_at=doc["expires_at"])
    _require(fingerprint(doc)==fingerprint(expected))
    return pin, doc["expires_at"]


def _permit(owner, now, parent, product):
    from .m6_earn_runtime import authority, sweeps_all_idle
    pin, stop=release_scope(owner, now, parent)
    earn=authority(*owner,now)
    _require(earn and sweeps_all_idle(earn) and earn["product"]==product
             and earn["policy_ref"]==parent["policy_ref"] and earn["spot"]["enabled"] is True)
    return pin, earn["digest"], min(stop,earn["expires_at_ms"] or stop)


def _authorized(row, clock):
    from .s2_runtime import read_authority
    intent = row["intent"]
    start=clock()
    current=read_authority(*row["owner"],start)
    if not current or current["authorization_ref"]!=intent["authority"]:
        return False
    if row["action"]=="SUBSCRIBE":
        from .quant_ops import accepts
        if not accepts(row["owner"][0],"earn_subscribe"):
            return False
    pin, earn, stop=_permit(row["owner"],start,current,intent["product"])
    return (pin==intent["cash_pin"] and earn==intent["earn_ref"]
            and row["claimed_at"]<=start<=clock()<min(stop,intent["expiry"]))


def _native_ack(action, response):
    if action in {"SPOT_TO_UM","UM_TO_SPOT"}:
        ref=response["tranId"]
    else:
        _require(response["success"] is True)
        ref=response["redeemId" if action=="REDEEM" else "purchaseId"]
    _require(type(ref) in (int,str) and re.fullmatch("[1-9][0-9]{0,39}",str(ref)))
    return str(ref)


def _fresh(factory, owner, *, clock, parent, sample_id, read_cut, receipts, limits):
    """Consume only a newly qualified owner cut, never a caller's action/amount."""
    from .s2_runtime import read_authority
    memo = {}

    def capture(scope, case):
        from .s2_owner_inputs import verified_quant_cut
        native, allocation, signals=read_cut(scope,case)
        _require(scope==owner and case==parent and native["transfer_allowed"] is True
                 and verified_quant_cut(native)
                 and native["credential_source"]=="BINANCE_QUANT"
                 and native["credential_source_verified"] is True)
        memo.update(before=native["wallet_settled"].copy(), observed=native["observed_at"],
                    signals=list(signals), history=native["history_digest"])
        return native,allocation,memo["signals"].copy()

    action, value=next_leg(factory, owner, read_cut=capture, clock=clock,
                           authority_read=lambda who,at:read_authority(*who,at),
                           sample_id=sample_id,receipts=receipts,**limits)
    if action not in FLOW:
        return action, None
    at=clock()
    back=limits.get("return_proof")
    if back is None:
        signal=next(p for p in memo["signals"] if p.sample_id==sample_id)
        asset, ready, expiry=signal.asset,signal.decision+180000,signal.decision+240000
        _require(ready<=at<expiry and action in {"REDEEM","SPOT_TO_UM"})
    else:
        if "parent_key" in back:
            from .s2_realized_bridge import released_entry
            key = back["parent_key"]
            _require(sample_id == fingerprint(["S2_CLOSED_RETURN",owner,key]))
            with factory() as db:
                origin = ledger(db,owner)[key]
            _require(origin["action"]=="ENTRY" and (origin["state"]=="RECONCILED"
                     or (released_entry(factory,owner) or {}).get("key")==key))
            parents=[origin]
        else:
            with factory() as db:
                parents=[r for r in ledger(db,owner).values() if r["action"]=="ENTRY"
                         and r["intent"]["sample_id"]==sample_id and r["state"]=="RECONCILED"]
        _require(len(parents)==1 and parents[0]["intent"]["authority"]==parent["authorization_ref"])
        asset,ready,expiry=parents[0]["intent"]["asset"],back["observed"],back["observed"]+FUNDING_WINDOW_MS
        _require(action in {"UM_TO_SPOT","SUBSCRIBE"} and not memo["signals"])
    _require(type(sample_id) is str and sample_id and type(memo["observed"]) is int
             and 0 <= at-memo["observed"] < FUNDING_WINDOW_MS and 0 <= at-ready
             and number(value,positive=True) % number(".00000001")==0)
    return action, dict(method=METHOD,owner=owner.copy(),sample_id=sample_id,sequence=0,asset=asset,
                        authority=parent["authorization_ref"],opening_at=memo["observed"],
                        before=memo["before"],history_digest=memo["history"],
                        amount=format(number(value),"f"),ready=ready,expiry=expiry)


def send_leg(factory, owner, *, clock, product, sample_id, read_cut, receipts, transport, **limits):
    """No trial move, arbitrary URL, retry or transport in reader/signal/preview methods."""
    from .s2_runtime import read_authority
    from .m6_earn_runtime import re_product

    with factory() as db:
        if _pending(db,owner):
            return "QUERY_ONLY"
        prior=ledger(db,owner)
    t=clock()
    parent=read_authority(*owner,t)
    _require(type(product) is str and re_product(product) and type(sample_id) is str and sample_id and len(sample_id)<=128)
    pin,earn,stop=_permit(owner,t,parent,product)
    op, leg=_fresh(factory,owner,clock=clock,parent=parent,sample_id=sample_id,read_cut=read_cut,
                   receipts=receipts,limits=limits)
    if leg is None:
        return op
    if op=="SUBSCRIBE":
        from .quant_ops import accepts
        _require(accepts(owner[0],"earn_subscribe") is True)
        _require(limits["earn_terms"]["product"]==product)
    leg.update(cash_pin=pin,earn_ref=earn,product=product)
    leg["expiry"]=min(stop,leg["expiry"],leg["opening_at"]+FUNDING_WINDOW_MS)
    at=clock()
    _require(t<=at<leg["expiry"])

    def current():
        now=clock()
        return (at <= now < leg["expiry"] and _permit(owner,now,parent,product)==(pin,earn,stop)
                and clock()<leg["expiry"])

    row=claim(factory,owner,leg,op,now=at,recheck=current,expected_cash=prior,
              reservation_clock=clock)
    if not row:
        return "QUERY_ONLY"
    # Commit first. Even a timeout just after dispatch leaves the sole claim
    # and the original M6 mutex occupied until a unique native close.
    try:
        result=transport.send_once(deepcopy(row),clock=clock,check=lambda:_authorized(row,clock))
        ref=_native_ack(op,result)
    except (ValueError,ArithmeticError,TypeError,KeyError,OSError,RuntimeError):
        return "QUERY_ONLY"
    proof=dict(client_id=row["client_id"],native_ref=ref,response_digest=fingerprint(result))
    observe_result(factory,owner,row["key"],client_id=row["client_id"],
                   state="ACCEPTED",native_ref=ref,proof=proof)
    return "AWAIT_NATIVE_SETTLEMENT"


def close_leg(factory, owner, key, *, clock, evidence_read):
    """No dispatch on restart. Both wallet deltas and native identity must agree."""
    with factory() as session:
        rows=ledger(session,owner)
    row=rows[key]
    intent=row["intent"]
    _require(row["owner"] == owner == intent["owner"] and row["action"] in FLOW and intent.get("cash_pin"))
    if row["state"]=="CLAIMED":
        return "QUERY_ONLY"
    _require(row["state"]=="ACCEPTED"
             and all(old["state"] in FINAL for k,old in rows.items() if k!=key))
    proof=evidence_read(owner.copy(),deepcopy(row))
    end=clock()
    ref=proof["native_ref"]
    _require(type(proof["closing_at"]) is int and proof["opening_at"]==intent["opening_at"]
             and type(end) is int and proof["closing_at"] >= row["claimed_at"]
             and set(proof["after"]) == set(proof["before"]) == {"spot","um","earn"}
             and all(r.get("native_ref")!=ref for k,r in rows.items() if k!=key and r["action"]==row["action"])
             and proof["before"]==intent["before"]
             and proof["history_digest"]==intent["history_digest"]
             and proof["closing_at"]<=end and proof["matched_count"]==1 and type(proof["matched_count"]) is int
             and len(proof["records"])==1 and proof["client_id"]==row["client_id"])
    # None of the four routes makes our local id an exchange-side
    # idempotency key. A missing acknowledgement cannot be auto-attributed.
    _require(type(ref) is str and row["native_ref"]==ref and set(proof["before"]) == set(proof["after"]) == {"spot","um","earn"})
    for side in ("before","after"):
        for amount in proof[side].values():
            number(amount)
    _native(row | {"native_ref":ref},proof,proof["records"][0])
    verify_transfer(row["action"],intent["amount"],proof,owner=owner,native_ref=ref,client_id=row["client_id"])
    return observe_result(factory, owner,key,client_id=row["client_id"],state="RECONCILED",
                          native_ref=ref,proof=proof)


def reserve_transport(factory, owner, row, *, clock):
    """Second fence is unique under the original wallet mutex even across crashes."""
    from sqlalchemy import text
    from .s2_execution import AuditLog, EVENT, FINAL, canonical

    with factory() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        live = ledger(db,owner)
        _require(row["state"] == "CLAIMED" and row["action"] in FLOW and row["owner"] == owner
                 and row == live.get(row["key"]) and "transport" not in row
                 and row["intent"]["owner"] == owner and row["intent"]["sequence"] == 0
                 and all(r["state"] in FINAL for k,r in live.items() if k != row["key"])
                 and _authorized(row,clock))
        bound = clock()
        _require(type(bound) is int and row["claimed_at"] <= bound < row["intent"]["expiry"])
        db.add(AuditLog(event_type=EVENT,payload=canonical(row | {"transport": "CONSUMED", "sending_at": bound})))
        db.commit()
