"""Approved pre-existing BTCUSDT BUY releases, with durable one-shot cancellation."""
from decimal import Decimal
import json
import re
from sqlalchemy import text

from .models import AuditLog
from .m6_authorization import runtime_reader
from .m6_signal_job import clock_ms
from .spot_sizing import canonical, fingerprint, number

ATTEMPT = "m6_legacy_release_attempt"
DONE = "m6_legacy_release_reconciled"
ACTIVE = {"NEW", "PARTIALLY_FILLED"}
TERMINAL = {"CANCELED","FILLED","EXPIRED"}


def _records(session, portfolio_id, account):
    attempts, done = {}, {}
    for row in session.query(AuditLog).filter(AuditLog.event_type.in_([ATTEMPT,DONE])):
        value=json.loads(row.payload)
        if value["portfolio_id"] != portfolio_id or value["account"] != account:
            continue
        target=attempts if row.event_type==ATTEMPT else done
        ref=value["ref"]
        if ref in target:
            raise ValueError("M6_LEGACY_RECEIPT_CONFLICT")
        target[ref]=value
    if not set(done)<=set(attempts):
        raise ValueError("M6_LEGACY_RECEIPT_CONFLICT")
    return attempts, done


def _read(adapter, ref):
    if not re.fullmatch(r"[1-9][0-9]*",ref):
        raise ValueError("M6_LEGACY_ORDER_ID_INVALID")
    value=adapter._send("GET","/api/v3/order",{"symbol":"BTCUSDT","orderId":ref})
    if (str(value["orderId"])!=ref or value["symbol"]!="BTCUSDT" or value["side"]!="BUY"
            or value["type"]!="LIMIT" or value["timeInForce"]!="GTC"
            or value["status"] not in ACTIVE|TERMINAL):
        raise ValueError("M6_LEGACY_ORDER_IDENTITY_MISMATCH")
    return value


def _fills(adapter, ref, observed):
    trades=adapter._trades_for_order(ref)
    ids=set(); quantity=quote=usdt_fee=Decimal(0)
    for row in trades:
        key=str(row["id"])
        if (str(row["orderId"])!=ref or row.get("symbol")!="BTCUSDT" or row.get("isBuyer") is not True
                or key in ids or row["commissionAsset"] not in {"BTC","USDT","BNB"}):
            raise ValueError("M6_LEGACY_FILL_IDENTITY_MISMATCH")
        ids.add(key)
        quantity+=number(row["qty"],positive=True)
        quote+=number(row["quoteQty"],positive=True)
        fee=number(row["commission"])
        if row["commissionAsset"]=="USDT":
            usdt_fee+=fee
    if quantity!=number(observed["executedQty"]) or quote!=number(observed["cummulativeQuoteQty"]):
        raise ValueError("M6_LEGACY_FILL_COVERAGE_UNQUALIFIED")
    return {"quantity":str(quantity),"quote":str(quote),"usdt_fee":str(usdt_fee),"trade_digest":fingerprint(trades)}


def pending_release(factory, portfolio_id, account):
    with factory() as session:
        attempts,done=_records(session,portfolio_id,account)
        return [attempt for ref,attempt in attempts.items() if ref not in done]


def release(factory, portfolio_id, account, *, adapter, signal, authority, receipt, planned_refs,
            validated_buy_intent, refresh, authority_reader=runtime_reader, policy_reader, clock=clock_ms):
    """Cancel only exact designated legacy BUY rows following a qualified projected buy.

    At most one write per order. Any uncertain outcome is GET-only thereafter;
    a missing terminal or complete fill/fee receipt blocks the subsequent buy.
    """
    if (not signal.long or not signal.opens_at <= clock() < signal.expires_at
            or not validated_buy_intent or validated_buy_intent.get("side") != "BUY"
            or validated_buy_intent.get("account") != account or validated_buy_intent.get("symbol")!="BTCUSDT"
            or validated_buy_intent.get("strategy")!="M6" or not planned_refs
            or not set(planned_refs)<=set(authority["legacy_buy_order_refs"])):
        raise ValueError("M6_LEGACY_RELEASE_NOT_AUTHORIZED")
    if adapter._account_id!=account:
        raise ValueError("M6_EXECUTION_OWNER_MISMATCH")
    adapter._identity()
    before={str(row["native_id"]):row for row in receipt["orders"]}
    for ref in planned_refs:
        with factory() as session:
            attempts,done=_records(session,portfolio_id,account)
        if ref in done:
            continue
        if ref in attempts:
            continue  # already attempted: query-only recovery below
        row=before.get(ref)
        if row is None:
            raise ValueError("M6_LEGACY_PREVIEW_CHANGED")
        observed=_read(adapter,ref)
        if (observed["status"] not in ACTIVE or not observed.get("clientOrderId")
                or number(observed["origQty"])-number(observed["executedQty"])!=number(row["remaining_quantity"])
                or number(observed["price"])!=number(row["limit_price"])):
            raise ValueError("M6_LEGACY_PREVIEW_CHANGED")
        fills=_fills(adapter,ref,observed)
        cancel_id="s8c-"+fingerprint([portfolio_id,account,ref,signal.opportunity])[:28]
        attempt={"portfolio_id":portfolio_id,"account":account,"ref":ref,"cancel_id":cancel_id,
                 "opportunity":signal.opportunity,"authority_ref":authority["authorization_ref"],
                 "policy_ref":validated_buy_intent["policy_ref"],"order":observed,"fills":fills,
                 "account_receipt":receipt}

        def reserve_send():
            now=clock()
            current=authority_reader(portfolio_id,account,now_ms=now)
            if (not current or current["authorization_ref"]!=authority["authorization_ref"]
                    or ref not in current["legacy_buy_order_refs"] or not signal.opens_at<=now<signal.expires_at
                    or now>=validated_buy_intent["expires_at"] or policy_reader(portfolio_id)!=attempt["policy_ref"]):
                raise ValueError("M6_LEGACY_AUTHORITY_CHANGED")
            with factory() as tx:
                tx.execute(text("BEGIN IMMEDIATE"))
                attempts,_=_records(tx,portfolio_id,account)
                if ref in attempts:
                    raise ValueError("M6_LEGACY_ALREADY_ATTEMPTED")
                tx.add(AuditLog(event_type=ATTEMPT,payload=canonical(attempt)))
                tx.commit()
        adapter._send("DELETE","/api/v3/order",{"symbol":"BTCUSDT","orderId":ref,"newClientOrderId":cancel_id},
                      deadline_ms=min(signal.expires_at,validated_buy_intent["expires_at"]),before_transport=reserve_send)
    return reconcile_release(factory,portfolio_id,account,adapter=adapter,refresh=refresh,clock=clock)


def reconcile_release(factory,portfolio_id,account,*,adapter,refresh,clock=clock_ms):
    attempts=pending_release(factory,portfolio_id,account)
    if not attempts:
        return refresh()
    adapter._identity()
    observed_rows=[]
    for attempt in attempts:
        ref=attempt["ref"]
        first=_read(adapter,ref)
        if first["status"] not in TERMINAL:
            raise ValueError("M6_LEGACY_TERMINAL_PENDING")
        fills=_fills(adapter,ref,first)
        second=_read(adapter,ref)
        if first!=second or _fills(adapter,ref,second)!=fills:
            raise ValueError("M6_LEGACY_TERMINAL_CONFLICT")
        if (number(second["origQty"])!=number(attempt["order"]["origQty"])
                or number(second["price"])!=number(attempt["order"]["price"])
                or second.get("clientOrderId") not in {attempt["order"]["clientOrderId"],attempt["cancel_id"]}):
            raise ValueError("M6_LEGACY_TERMINAL_CONFLICT")
        observed_rows.append((attempt,second,fills))
    fresh=refresh()
    balance={r["asset"]:r for r in fresh["balance_inventory"]}["USDT"]
    # Opening capital will only be calculated from real free cash. Require an
    # entirely released USDT reservation and no outstanding prior order.
    if (fresh["account"]!=account or fresh["orders"] or number(balance["locked"])
            or not 0<=clock()-fresh["observed_at"]<=60_000):
        raise ValueError("M6_LEGACY_UNLOCK_UNQUALIFIED")
    original=observed_rows[0][0]["account_receipt"]
    if any(attempt["account_receipt"]!=original for attempt,_,_ in observed_rows):
        raise ValueError("M6_LEGACY_BASELINE_CONFLICT")
    old_balance={r["asset"]:r for r in original["balance_inventory"]}["USDT"]
    expected=number(old_balance["free"])+number(old_balance["locked"])
    for attempt,_,fills in observed_rows:
        delta_quote=number(fills["quote"])-number(attempt["fills"]["quote"])
        delta_fee=number(fills["usdt_fee"])-number(attempt["fills"]["usdt_fee"])
        if delta_quote<0 or delta_fee<0:
            raise ValueError("M6_LEGACY_TERMINAL_CONFLICT")
        expected-=delta_quote+delta_fee
    if expected!=number(balance["free"]):
        raise ValueError("M6_LEGACY_UNLOCK_MISMATCH")
    with factory() as tx:
        tx.execute(text("BEGIN IMMEDIATE"))
        _,done=_records(tx,portfolio_id,account)
        for attempt,observed,fills in observed_rows:
            if attempt["ref"] not in done:
                tx.add(AuditLog(event_type=DONE,payload=canonical({"portfolio_id":portfolio_id,"account":account,
                    "ref":attempt["ref"],"terminal":observed["status"],"fills":fills,"fresh_receipt_sha256":fingerprint(fresh)})))
        tx.commit()
    return fresh
