"""Private Earn runtime. The Spot execution schedule and its funding authority remain separate."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
import json
import os
from pathlib import Path

from app.shared_sqlite import private_file
from backend.services.broker_sync.binance.earn import _page
from .m6_authorization import runtime_reader
from .m6_earn import Transfer, buy_redemption, idle_subscription, journal, settle, subscription_terms
from .m6_inventory import inventory
from .m6_monthly import current_target, net_principal, prefunded_cash
from .m6_signal_job import clock_ms
from .spot_sizing import calculate_intent, fingerprint, number

UNIT = Decimal("0.00000001")


def authority(portfolio_id, account, now):
    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if not contract:
        return None
    path = Path(contract).parent / "m6-earn-authorization.json"
    if not path.exists() and not path.is_symlink():
        return None
    from .s2_allocation import _unique_fields
    raw = private_file(path, 0o600).read_bytes()
    config = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return None
    spot = runtime_reader(portfolio_id, account, now_ms=now)
    from .independent_spot_risk import active_scope
    active = active_scope(portfolio_id)
    if (not spot or not active or getattr(active[1], "strategy_earn", None) is None
            or type(config.get("portfolio_id")) is not int or config["portfolio_id"] != portfolio_id
            or config.get("account") != account or config.get("spot_authorization_ref") != spot["authorization_ref"]
            or config.get("mode") not in {"TRIAL","AUTO"}
            or not isinstance(config.get("approval_ref"), str) or not config["approval_ref"].strip()
            or not re_product(config.get("product"))):
        raise ValueError("M6_EARN_AUTHORITY_UNQUALIFIED")
    full_idle = sweeps_all_idle(config)
    if config.get("sweep_all_idle", False) is not full_idle:
        raise ValueError("M6_EARN_AUTHORITY_UNQUALIFIED")
    start, stop = config["not_before_ms"], config["expires_at_ms"]
    if full_idle:
        if stop is not None or any(key in config for key in ("max_principal", "max_transfer", "spot_reserve")):
            raise ValueError("M6_EARN_AUTHORITY_UNQUALIFIED")
    else:
        for key in ("max_principal", "max_transfer", "spot_reserve"):
            number(config[key], positive=True)
        if type(stop) is not int or number(config["max_transfer"]) > number(config["max_principal"]):
            raise ValueError("M6_EARN_AUTHORITY_UNQUALIFIED")
    if type(start) is not int or now < start or (stop is not None and now >= stop):
        return None
    original = fingerprint(config)
    if config.get("policy_ref") != active[0]["policy_reference"]["bundle_sha256"]:
        config = _continued_earn(path.parent, raw, config, active[0], original, now)
    return config | {"digest": original, "spot": spot}


def _continued_earn(root, raw, config, context, original, now):
    """Same Earn mandate and Spot parent. Never inherit a short or wallet permit."""
    import hmac
    from hashlib import sha256
    from .s2_allocation import _unique_fields
    from .s2_continuation import OLD, ACTIVE, _release_pair

    def require(ok):
        if not ok:
            raise ValueError("M6_EARN_AUTHORITY_UNQUALIFIED")

    scope = f"portfolio:{config['portfolio_id']}"
    pin = os.environ.get("WEALTHPILOT_M6_EARN_CONTINUATION_SHA256", "")
    require(config["policy_ref"] == OLD and context["policy_reference"]["bundle_sha256"] == ACTIVE
            and context["policy_reference"]["scope"] == scope and context["mode"] == "POLICY_ACTIVE"
            and context["status"] == "ACTIVE" and sweeps_all_idle(config) and pin)
    record = private_file(root / "m6-earn-continuation.json", 0o600).read_bytes()
    require(hmac.compare_digest(sha256(record).hexdigest(), pin))
    meta = json.loads(record, object_pairs_hook=_unique_fields)
    proof = private_file(root / "m6-earn-resumption.bin", 0o600).read_bytes()
    require(proof.strip() and isinstance(meta, dict) and type(now) is int
            and type(meta.get("issued_at")) is int and type(meta.get("expires_at")) is int)
    receipt, start = _release_pair(scope, context)
    expected = dict(schema="wp.m6.earn.continuation.v1", owner=[config["portfolio_id"], config["account"]],
                    enabled=True, source_sha256=sha256(raw).hexdigest(), authorization_ref=original,
                    spot_authorization_ref=config["spot_authorization_ref"], approval_ref=config["approval_ref"],
                    old_bundle=OLD, active_bundle=ACTIVE, release_sha256=receipt,
                    pm_receipt_sha256=sha256(proof).hexdigest(), issued_at=meta["issued_at"],
                    expires_at=meta["expires_at"])
    require(fingerprint(meta) == fingerprint(expected)
            and config["not_before_ms"] < start <= meta["issued_at"] <= now < meta["expires_at"])
    # Only shorten this read's dispatch horizon. Never mutate the original
    # document, audit fingerprint or identity used to settle an older claim.
    return config | {"policy_ref": ACTIVE, "expires_at_ms": meta["expires_at"], "continuation_pin": pin}


def sweeps_all_idle(config):
    return config.get("mode") == "AUTO" and config.get("sweep_all_idle") is True


def deadline(config, *bounds):
    stop = config["expires_at_ms"]
    return min(*bounds, stop) if stop is not None else min(bounds)


def re_product(value):
    import re
    return isinstance(value, str) and re.fullmatch(r"USDT[A-Za-z0-9_-]{1,60}", value) is not None


def reservation(receipt, allowed_refs):
    """Keep existing broker reservations intact and bind their exact size and order facts."""
    rows=sorted(receipt["orders"],key=lambda row:str(row["native_id"]))
    refs=[str(row["native_id"]) for row in rows]
    if (len(set(refs)) != len(refs) or not set(refs) <= set(allowed_refs) or any(
            row["symbol"] != "BTCUSDT:SPOT" or row["side"] != "BUY" or row["order_type"] != "LIMIT"
            or row["time_in_force"] != "GTC" or row["status"] not in {"NEW","PARTIALLY_FILLED"} for row in rows)):
        raise ValueError("M6_EARN_SPOT_RESERVED")
    amount=sum((number(row["remaining_quantity"],positive=True)*number(row["limit_price"],positive=True)
                for row in rows),Decimal(0))
    # Exclude observation timestamps. The native identity and all execution fields remain bound.
    facts=[{key:row[key] for key in ("native_id","symbol","side","order_type","time_in_force",
                                     "status","remaining_quantity","limit_price")} for row in rows]
    return amount,fingerprint(facts),refs


def wallet(client, receipt, product, *, allowed_refs=()):
    """One qualified USDT product in the same account; locked/collateral is excluded."""
    balances = [row for row in receipt["balance_inventory"] if row["asset"] == "USDT"]
    locked, orders_sha, refs = reservation(receipt,allowed_refs)
    if len(balances) != 1 or number(balances[0]["locked"]) != locked:
        raise ValueError("M6_EARN_SPOT_RESERVED")
    page = _page(client, "position", {})
    rows = page["rows"]
    if (len(rows) > 1 or any(row["productId"] != product or row["autoSubscribe"] is not False
                             or number(row["collateralAmount"]) for row in rows)):
        raise ValueError("M6_EARN_WALLET_UNQUALIFIED")
    return {"account": receipt["account"], "product": product, "observed_at": receipt["observed_at"],
            "spot_free": balances[0]["free"], "earn_total": rows[0]["totalAmount"] if rows else "0",
            "redeemable": rows[0]["canRedeem"] is True if rows else False,
            "locked_usdt":str(locked),"orders_sha":orders_sha,"open_refs":refs}


def recover_pending(factory, portfolio_id, account, service, capture, *, now):
    """Recovery only queries the venue. An uncorrelated claim remains blocked."""
    with factory() as session:
        _, _, _, pending = journal(session,portfolio_id,account)
    if not pending:
        return True
    opening = pending.get("opening")
    if not opening or pending["state"] != "ACCEPTED":
        return False
    transfer = Transfer(**pending["transfer"])
    subscribe = transfer.operation == "subscribe"
    if subscribe:
        from .m6_earn_history import recover
        if recover(factory, pending, service, now):
            return True
    key = "purchaseId" if subscribe else "redeemId"
    start = opening["observed_at"]
    if not start <= now < start+30*86400*1000:
        return False
    params = {"startTime": start, "endTime": now}
    endpoint = "history/subscriptionRecord" if subscribe else "history/redemptionRecord"
    rows = _page(service.client, endpoint, params)["rows"]
    matches = [row for row in rows if str(row.get(key)) == pending["broker_id"]
               and type(row.get("time")) is int and start <= row["time"] <= now]
    if len(matches) != 1 or matches[0].get("status") != ("SUCCESS" if subscribe else "PAID"):
        return False
    closing = wallet(service.client,capture(service),transfer.product,allowed_refs=opening.get("open_refs",()))
    try:
        settle(factory,transfer,native_record=matches[0],opening=opening,closing=closing)
    except ValueError as error:
        if str(error) != "M6_EARN_SETTLEMENT_UNVERIFIED":
            raise
        if closing["observed_at"] >= start+30*86400*1000:
            return False
        rewards = _page(service.client,"history/rewardsRecord",
                        {"type":"ALL","startTime":start,"endTime":closing["observed_at"]})["rows"]
        if any((row.get("productId") or row.get("projectId")) != transfer.product for row in rewards):
            return False
        settle(factory,transfer,native_record=matches[0],opening=opening,closing=closing,rewards=rewards)
    return True


def send(factory, adapter, transfer, config, opening, read_wallet, *, clock=clock_ms):
    def qualify(candidate):
        if candidate.operation == "subscribe":
            from .quant_ops import accepts
            if not accepts(candidate.portfolio_id, "earn_subscribe"):
                return False
        current = authority(candidate.portfolio_id,candidate.account,clock())
        return (current is not None and current["digest"] == config["digest"] == candidate.authority_ref
                and current["product"] == candidate.product
                and current.get("continuation_pin") == config.get("continuation_pin")
                and current["policy_ref"] == config["policy_ref"]
                and current["expires_at_ms"] == config["expires_at_ms"]
                and (sweeps_all_idle(current) or number(candidate.amount) <= number(current["max_transfer"])))
    return adapter.transfer_earn_cash(factory,transfer,qualify=qualify,opening=opening,
        verify_wallet=lambda: read_wallet() == {k:v for k,v in opening.items() if k != "observed_at"})


def idle_tick(factory, portfolio_id, account, *, clock=clock_ms):
    from backend.services.broker_sync.binance.sync_service import BinanceSyncService
    from .m6_capital import checkpoint
    from .m6_owner_inputs import quote_and_limits, read_capital
    from .spot_order_execution import capture_spot_account, create_runtime_adapter
    now = clock()
    config = authority(portfolio_id,account,now)
    if not config or config["mode"] != "AUTO":
        return "EARN_DISABLED"
    stamp = datetime.fromtimestamp(now/1000,timezone.utc)
    # Keep the whole first UTC day free of deposits to Earn.
    if stamp.day == 1:
        return "EARN_MONTHLY_RESERVE_WINDOW"
    service = BinanceSyncService()
    if service.account_id != account:
        raise ValueError("M6_EARN_OWNER_MISMATCH")
    with factory() as session:
        owned = inventory(session,portfolio_id,account)
        principal,spot_rewards,product,pending = journal(session,portfolio_id,account)
    if pending:
        return "EARN_RECONCILED" if recover_pending(factory,portfolio_id,account,service,capture_spot_account,now=now) else "EARN_RECONCILIATION_PENDING"
    from .quant_ops import accepts
    if not accepts(portfolio_id, "earn_subscribe"):
        return "EARN_SUBSCRIBE_PAUSED"
    receipt = capture_spot_account(service)
    product_read, minimum, quota = subscription_terms(service.client)
    if product_read != config["product"] or product not in (None,product_read):
        raise ValueError("M6_EARN_PRODUCT_UNQUALIFIED")
    if receipt["orders"]:
        from .m6_earn import has_archive
        with factory() as session:
            if has_archive(session, portfolio_id, account):
                return "EARN_SPOT_RESERVED"
    if receipt["orders"]:
        # This branch does not create an original M6 opening beside live orders.
        # The separate PO-approved readback fixes the pre-trade allocation.
        if owned["trade_count"] or owned["allocated_btc"]:
            return "EARN_SPOT_RESERVED"
        expected = config.get("reserved_opening")
        before = wallet(service.client,receipt,product_read,allowed_refs=config["spot"]["legacy_buy_order_refs"])
        if (not expected or expected["orders_sha"] != before["orders_sha"]
                or number(expected["spot_free"]) - principal + spot_rewards != number(before["spot_free"])
                or number(expected["spot_locked"]) != number(before["locked_usdt"])):
            return "EARN_SPOT_RESERVED"
        equity_cash = number(before["spot_free"])+principal
        proof = None
    else:
        receipt, equity_cash, _, proof = read_capital(factory,portfolio_id,account,service,receipt,config["spot"],owned,initialize=True)
        before = wallet(service.client,receipt,product_read)
        if "m6_owned_spot" in receipt:
            if (number(receipt["m6_earn_principal"]) != equity_cash - number(receipt["m6_owned_spot"])
                    or number(before["spot_free"]) != number(next(
                        r["free"] for r in receipt["balance_inventory"] if r["asset"] == "USDT"))):
                raise ValueError("M6_BRIDGE_CHANGED")
            principal = number(receipt["m6_earn_principal"])
    actual = number(before["earn_total"])
    if actual < principal or (product is None and actual):
        raise ValueError("M6_EARN_PRINCIPAL_UNQUALIFIED")
    if sweeps_all_idle(config):
        reserve, cap = Decimal(0), number(before["spot_free"])
    else:
        quote, limits, _, _ = quote_and_limits(service.client,policy_ref=config["policy_ref"],equity=equity_cash,clock=clock)
        reserve = max(number(config["spot_reserve"]),number(quote.min_notional)*(1+number(limits.max_fee_rate)))
        cap = min(number(config["max_transfer"]),max(Decimal(0),number(config["max_principal"])-principal))
    amount = idle_subscription(band_open=True,spot_free=before["spot_free"],
        owned_settled=receipt.get("m6_owned_spot", before["spot_free"]),
        reserve=reserve,venue_minimum=minimum,quota=quota,
        cap=cap)
    amount = amount.quantize(UNIT,rounding=ROUND_DOWN)
    if amount < minimum:
        return "EARN_NO_IDLE_CASH"
    transfer = Transfer(portfolio_id,account,product_read,"subscribe",format(amount,"f"),
                        stamp.date().isoformat(),config["digest"],deadline(config,now+60_000))
    if proof:
        with factory() as session:
            checkpoint(session,portfolio_id,account,inventory=owned,account_receipt=receipt,**proof)
    adapter = create_runtime_adapter(factory,portfolio_id,runtime_authorized=True)
    state,_ = send(factory,adapter,transfer,config,before,
                   lambda: _fresh_wallet(service,capture_spot_account,product_read,allowed_refs=before["open_refs"]),clock=clock)
    return state


def trial_tick(factory, portfolio_id, account, *, clock=clock_ms):
    """Manually invoked under separate TRIAL approval. At most one round trip."""
    from .spot_order_execution import capture_spot_account, create_runtime_adapter
    from backend.services.broker_sync.binance.sync_service import BinanceSyncService

    now = clock()
    config = authority(portfolio_id,account,now)
    if not config or config["mode"] != "TRIAL" or datetime.fromtimestamp(now/1000,timezone.utc).day == 1:
        return "EARN_TRIAL_DISABLED"
    amount = number(config["trial_amount"],positive=True)
    if amount > number(config["max_transfer"]) or amount != amount.quantize(UNIT):
        raise ValueError("M6_EARN_TRIAL_AMOUNT_UNQUALIFIED")
    product = config["product"]
    service = BinanceSyncService()
    if service.account_id != account:
        raise ValueError("M6_EARN_OWNER_MISMATCH")
    attempt = "trial:" + fingerprint([portfolio_id,account,config["approval_ref"]])[:24]
    from .m6_earn import trial_state
    with factory() as session:
        principal,spot_rewards,prior_product,pending=journal(session,portfolio_id,account)
        state=trial_state(session,portfolio_id,account,attempt)
    if state == "COMPLETE":
        return "EARN_TRIAL_COMPLETE"
    if pending:
        if pending["transfer"]["opportunity"] != attempt:
            raise ValueError("M6_EARN_TRIAL_CONFLICT")
        return "EARN_TRIAL_RECONCILED" if recover_pending(factory,portfolio_id,account,service,capture_spot_account,now=now) else "EARN_RECONCILIATION_PENDING"
    receipt = capture_spot_account(service)
    before = wallet(service.client,receipt,product,allowed_refs=config["spot"]["legacy_buy_order_refs"])
    expected = config["reserved_opening"]
    if (prior_product not in (None,product) or expected["orders_sha"] != before["orders_sha"]
            or number(expected["spot_locked"]) != number(before["locked_usdt"])
            or number(expected["spot_free"])-principal+spot_rewards != number(before["spot_free"])):
        raise ValueError("M6_EARN_TRIAL_OPENING_CHANGED")
    if state == "SUBSCRIBED":
        if principal != amount or not before["redeemable"] or number(before["earn_total"]) < amount:
            raise ValueError("M6_EARN_TRIAL_PRINCIPAL_UNQUALIFIED")
        operation = "redeem"
    else:
        actual_product,minimum,quota = subscription_terms(service.client)
        if (principal or number(before["earn_total"]) or actual_product != product
                or not minimum <= amount <= quota
                or number(before["spot_free"])-amount < number(config["spot_reserve"])):
            raise ValueError("M6_EARN_TRIAL_PRINCIPAL_UNQUALIFIED")
        operation = "subscribe"
    transfer = Transfer(portfolio_id,account,product,operation,format(amount,"f"),attempt,config["digest"],
                        deadline(config,now+60_000))
    adapter = create_runtime_adapter(factory,portfolio_id,runtime_authorized=True)
    venue_state,_=send(factory,adapter,transfer,config,before,lambda: _fresh_wallet(
        service,capture_spot_account,product,allowed_refs=before["open_refs"]),clock=clock)
    return venue_state


def _fresh_wallet(service, capture, product, *, allowed_refs=()):
    observed = wallet(service.client,capture(service),product,allowed_refs=allowed_refs)
    return {k:v for k,v in observed.items() if k != "observed_at"}


def projected_buy(signal, evidence, result, now):
    """Use the original qualified risk bounds to calculate a funding request only."""
    snapshot, bounded = evidence["snapshot"],result.get("bounded_limits")
    principal = number(evidence["account_receipt"].get("m6_earn_principal",0))
    if not principal or not bounded or not result.get("risk_result") or not result["risk_result"].passed:
        return None
    events = evidence["capital_events"]
    target = current_target(signal, snapshot, net_external_principal=net_principal(events, as_of=now),
                            now=now, s2_prefunded=prefunded_cash(events, as_of=now))
    if target["signal"] is None:
        return None
    free = number(evidence["account_receipt"].get("m6_owned_spot", snapshot.account_free_usdt))
    if free > number(snapshot.account_free_usdt):
        raise ValueError("M6_EARN_CASH_CONFLICT")
    projected = replace(snapshot,account_free_usdt=str(free+principal))
    intent = calculate_intent(target["signal"],projected,evidence["quote"],bounded,now,reserve_sell_fee=True)["intent"]
    if not intent or intent["side"] != "BUY":
        return None
    gap = (number(intent["reserve_usdt"])-free).quantize(UNIT,rounding=ROUND_CEILING)
    return gap if gap > 0 else None


def redeem_for_buy(factory, portfolio_id, account, signal, evidence, result, *, clock=clock_ms):
    from .m6_execution_job import opportunity_now
    from .spot_order_execution import capture_spot_account, create_runtime_adapter
    from backend.services.broker_sync.binance.sync_service import BinanceSyncService
    now = clock()
    if opportunity_now(now) != signal.opportunity:
        return "EARN_OUTSIDE_WINDOW"
    gap = projected_buy(signal,evidence,result,now)
    if gap is None:
        return None
    config = authority(portfolio_id,account,now)
    if not config or config["mode"] != "AUTO":
        return None
    service = BinanceSyncService()
    with factory() as session:
        principal,_,product,pending = journal(session,portfolio_id,account)
    if pending:
        return "EARN_RECONCILIATION_PENDING"
    if "m6_owned_spot" in evidence.get("account_receipt", {}):
        from .m6_split_cash import verified_principal
        principal = verified_principal(factory, [portfolio_id,account], principal, evidence["account_receipt"])
    if service.account_id != account or product != config["product"]:
        raise ValueError("M6_EARN_OWNER_MISMATCH")
    before = wallet(service.client,capture_spot_account(service),product)
    if number(before["spot_free"]) != number(evidence["snapshot"].account_free_usdt):
        return "EARN_SPOT_CASH_CHANGED"
    if not before["redeemable"] or number(before["earn_total"]) < principal:
        return "EARN_REDEMPTION_UNAVAILABLE"
    amount = buy_redemption(qualified_buy=True,in_window=True,spot_free=before["spot_free"],
        required_cash=number(before["spot_free"])+gap,owned_redeemable=principal,
        quota=before["earn_total"],cap=principal if sweeps_all_idle(config) else config["max_transfer"])
    if not amount:
        intent = result.get("intent")
        # A verified zero under the existing cap creates no funding claim.
        # The qualified Spot BUY can still use its actual free cash.
        if (intent and intent["side"] == "BUY"
                and prefunded_cash(evidence.get("capital_events", ()), as_of=now)):
            return None
        return "EARN_REDEMPTION_LIMIT"
    end = int(datetime.fromtimestamp(now/1000,timezone.utc).replace(minute=5,second=0,microsecond=0).timestamp()*1000)
    transfer = Transfer(portfolio_id,account,product,"redeem",format(amount,"f"),signal.opportunity,
        config["digest"],deadline(config,end,signal.expires_at,now+60_000,
                             evidence["quote"].observed_at+result["bounded_limits"].max_age_ms))
    adapter = create_runtime_adapter(factory,portfolio_id,runtime_authorized=True)
    state,_ = send(factory,adapter,transfer,config,before,lambda: _fresh_wallet(service,capture_spot_account,product),clock=clock)
    if state == "ACCEPTED" and recover_pending(factory,portfolio_id,account,service,capture_spot_account,now=clock()):
        return "EARN_SETTLED_REBUILD"
    return "EARN_RECONCILIATION_PENDING"
