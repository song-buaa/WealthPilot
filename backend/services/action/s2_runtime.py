"""Private candidate for S2 short-only servicing on the original action clock.

Planning has no authenticated writer, no automatic registration and no credential
fallback. All operations are correlated via the existing session journal.
"""
from datetime import datetime, timezone
from pathlib import Path
import os

from .s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_CAP, METHOD, POOL, case_authority, eligibility, select
from .s2_execution import FINAL, claim, observe_result
from .spot_sizing import fingerprint, number


def read_authority(portfolio_id, account, now):
    from backend.services.investment_policy.runtime import resolve
    from backend.services.investment_policy.contracts import parse_snapshot
    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if not contract:
        return None
    context = resolve(portfolio_id)
    if (context.get("mode") != "POLICY_ACTIVE" or not context.get("snapshot")
            or (context.get("policy_reference") or {}).get("scope")!=f"portfolio:{portfolio_id}"):
        return None
    return case_authority(Path(contract).parent,portfolio_id=portfolio_id,account=account,
                          policy=(context,parse_snapshot(context["snapshot"])),now=now)


def contract_grid(symbols, configurations, *, identity, hedge, multi_asset, futures, transfer,
                  authorization, at, observed_at, transfer_required=True):
    """Venue facts are private readbacks, not product inputs. Reject any ambiguous row."""
    out = {}
    for asset in sorted(POOL):
        symbol = asset+"USDT"
        rows=[x for x in symbols if x.get("symbol")==symbol]
        scoped=[x for x in configurations if x.get("symbol")==symbol]
        if len(rows)!=1 or len(scoped)!=1 or not 0<=at-observed_at<=60_000:
            out[asset]={"gate":"SOURCE_UNQUALIFIED"}
            continue
        row, cfg=rows[0],scoped[0]
        filters={r["filterType"]:r for r in row["filters"]}
        if (row.get("baseAsset") != asset or len(filters)!=len(row["filters"])
                or not {"LOT_SIZE","MARKET_LOT_SIZE","PRICE_FILTER","MIN_NOTIONAL"} <= set(filters)):
            out[asset]={"gate":"GRID_UNKNOWN"}
            continue
        available = eligibility({"contract":row["contractType"],"status":row["status"],
                            "margin":row["marginAsset"],"quote":row["quoteAsset"],
                            "order_types":row["orderTypes"]},
                            (cfg.get("marginType"),cfg.get("leverage")),hedge=hedge,
                            multi_asset=multi_asset,authorized=bool(authorization))
        if identity is not True or futures is not True or (transfer_required and transfer is not True):
            available="ACCOUNT_RIGHTS_UNKNOWN"
        lot,market=filters["LOT_SIZE"],filters["MARKET_LOT_SIZE"]
        step=number(lot["stepSize"],positive=True)
        market_step=number(market["stepSize"],positive=True)
        if step%market_step or number(lot["minQty"])%market_step:
            available="CLOSE_STEP_UNQUALIFIED"
        out[asset]=dict(gate=available,tick=filters["PRICE_FILTER"]["tickSize"],lot=str(step),
                        price_min=filters["PRICE_FILTER"].get("minPrice","0"),
                        price_max=filters["PRICE_FILTER"].get("maxPrice"),
                        minimum=str(max(number(x["minQty"],positive=True) for x in (lot,market))),
                        maximum=str(min(number(x["maxQty"],positive=True) for x in (lot,market))),
                        min_notional=filters["MIN_NOTIONAL"]["notional"])
    return out


def m6_priority(at, current_gap, pending):
    """Conservative month opening. The real M6 owner must also close the gap receipt."""
    stamp = datetime.fromtimestamp(at/1000,timezone.utc)
    return (stamp.day==1 and (stamp.hour,stamp.minute)<(1,5)
            or current_gap is None or number(current_gap)>0 or pending is not False)


def prepare_batch(factory, owner, plans, *, now, authority, venue, occupied, principal,
                  eligible_cash, m6_gap, m6_pending, risk_passed, reconciled, paused, owner_evidence=None,
                  available_after_reservations=None):
    """Evaluate the whole same-clock set once, without a platform write."""
    from .s2_principal_only import cash_pending
    from .s2_execution import cash_blocked, ledger
    if (not authority or authority["method"]!=METHOD or authority["account"]!=owner[1]
            or authority["portfolio_id"]!=owner[0] or authority["enabled"] is not True
            or not authority.get("authorization_ref") or not authority["approved_at"]<=now<authority["expires_at"]):
        return "DISABLED", []
    if paused is not False or risk_passed is not True or reconciled is not True:
        return "RISK_PAUSE", []
    if m6_priority(now,m6_gap,m6_pending):
        return "M6_PRIORITY", []
    cash = number(eligible_cash)
    mode = authority.get("funding_mode")
    if mode not in (None, MANUAL_PREFUND):
        return "DISABLED", []
    manual = mode == MANUAL_PREFUND
    limit = authority["cap_usdt"]
    if manual and available_after_reservations is None:
        return "S2_PREFUND_WALLET_UNQUALIFIED", []
    if limit is None and (manual or authority.get("budget_basis") != "QUALIFIED_SHARED_SETTLED_USDT"):
        return "APPROVED_CAP_UNKNOWN", []
    if not manual and limit is not None and number(principal) > number(limit, positive=True):
        return "APPROVED_CAP_EXCEEDED", []
    with factory() as db:
        if cash_pending(db, owner, manual=manual) or cash_blocked(db,*owner):
            return "RECONCILE_FIRST", []
        existing=ledger(db,owner)
        active={row["intent"]["asset"] for row in existing.values()
                if row["action"]=="ENTRY" and row["state"] not in FINAL}
        if (not active<=set(occupied) or any(row["state"]=="CLAIMED" for row in existing.values())):
            return "RECONCILE_FIRST", []
        used={row["intent"]["sample_id"] for row in existing.values() if row["action"]=="ENTRY"}
    if any(key not in occupied or number(occupied[key]) < number(row["intent"]["reserve"])
           for row in existing.values() if row["action"]=="ENTRY" and row["state"] not in FINAL
           for key in (row["intent"]["asset"],)):
        return "RECONCILE_FIRST", []
    plans=list(plans)
    if any(authority["approved_at"]>p.observed for p in plans):
        return "APPROVED_AFTER_SIGNAL", []
    cash = cash if limit is None else min(cash, number(limit, positive=True))
    if manual:
        from .quant_ops import accepts, operational_limit
        if not accepts(owner[0], "astar_entry"):
            return "PAUSED_RECOVERY_ONLY", []
        cash = operational_limit(owner[0], min(cash, MANUAL_PREFUND_CAP))
    result=select([p for p in plans if p.sample_id not in used],now=now,principal=principal,
                  eligible_cash=cash,
                  occupied=occupied,venue=venue,
                  available_after_reservations=available_after_reservations if manual else None)
    for row in result:
        if row["reason"]=="PLANNED":
            row.update(method=METHOD,owner=owner,authority=authority["authorization_ref"],
                       expiry=row.pop("expires_at"),sequence=0,
                       liquid_cap=str(cash),
                       funds_digest=fingerprint([str(principal),str(eligible_cash),occupied,owner_evidence]))
            if manual:
                row["funding_mode"] = MANUAL_PREFUND
    return "PREVIEW_ONLY", result


def transition(factory, intent, action, *, now, recheck, isolated_transport):
    """Isolated one-shot handoff. Never substitute a test order for a local fill.

    An implementation must observe the original exchange identity, order scope,
    complete trade and wallet history by client ID after every uncertain result.
    """
    if getattr(isolated_transport,"offline_only",None) is not True:
        raise ValueError("S2_NO_AUTHORIZED_WRITER")
    owner=intent["owner"]
    row=claim(factory,owner,intent,action,now=now,recheck=recheck)
    if row is None:
        return "QUERY_ONLY"
    if recheck() is not True:
        return "REVOKED_RECONCILE"
    try:
        result=isolated_transport(row)
    except (TimeoutError,ConnectionError,OSError):
        return "QUERY_ONLY_ALERT"
    if not isinstance(result,dict) or result.get("client_id")!=row["client_id"] or not result.get("native_ref"):
        return "QUERY_ONLY_ALERT"
    observe_result(factory,owner,row["key"],client_id=row["client_id"],
                   state="ACCEPTED",native_ref=result["native_ref"],proof=result)
    return "ACCEPTED_VERIFY"


def hourly_batch(detector, frames, *, decision, received_at, now):
    """Consume the whole original 21-asset hourly prefix before allocating a slot.

    Missing / late clocks do not create catch-up orders. No account, trade
    simulation, strategy output file or supplied sample list is consumed.
    """
    from .s2_astar import observe
    results = {}
    plans = []
    for asset in sorted(POOL | {"BTC"}):
        if asset not in frames or asset not in received_at:
            results[asset] = "MISSING_PREFIX"
            continue
        try:
            plan = observe(detector, asset, frames[asset], decision=decision, observed=received_at[asset])
        except (KeyError, IndexError, ArithmeticError, TypeError, ValueError) as exc:
            results[asset] = str(exc) if str(exc).startswith("S2_") else "INVALID_PREFIX"
            continue
        if asset == "BTC":
            results[asset] = "M6_ONLY"
        elif plan is None:
            results[asset] = "NO_SETUP"
        elif not decision+180000 <= now < decision+240000 or received_at[asset] > now:
            results[asset] = "MISSED_NO_REPLAY"
        else:
            results[asset] = "OBSERVED"
            plans.append(plan)
    return results, sorted(plans, key=lambda p:p.sample_id)


def service_tick(intent, facts, *, now, paused, m6_gap, managed, step, net_release):
    """Translate one owner-qualified snapshot into at most one scoped command.

    NONE of the returned fields are capability tokens. Each subsequent tick
    starts from new native facts, never from expected effects of this plan.
    """
    from .s2_execution import next_action, order_parameters, reclaim
    action = next_action(intent, facts, now=now, paused=paused, m6_gap=m6_gap)
    result = {"action":action, "sample_id":intent["sample_id"]}
    if action == "EMERGENCY_CLOSE_ALERT" or (
        action == "CANCEL_ENTRY" and number(facts["position"]) > 0
        and (facts["protect_state"] == "FAILED" or facts["trigger"] == "LIQUIDATION")
    ):
        result["protection_failure"] = True
    if action == "ENTRY" and (managed is not True or paused is not False):
        return result | {"action":"SKIP"}
    if action in {"CANCEL_ENTRY","CANCEL_OWN_SIBLING"}:
        ids = [facts["owned_entry_id"]] if action=="CANCEL_ENTRY" else facts.get("owned_protection_ids")
        if not ids or not all(isinstance(x,str) and x.startswith("s2-") for x in ids):
            return result | {"action":"RECONCILE_ALERT"}
        return result | {"cancel_id":ids[0]}
    if action == "RETURN_SETTLED_CASH":
        if intent.get("funding_mode") == MANUAL_PREFUND:
            return result | {"action": "PREFUND_RETAINED"}
        free = number(facts["owned_free_um"])
        return result | {"action":"UM_TO_SPOT" if free else "IDLE","amount":str(free)}
    operation = {"ENTRY":"ENTRY","PROTECT_STOP_FIRST":"STOP","PROTECT_TAKE":"TAKE",
                 "EMERGENCY_CLOSE_ALERT":"EXIT","CLOSE_SHORT":"EXIT","REDUCE_FOR_M6":"EXIT"}.get(action)
    if operation is None:
        return result
    qty = intent["qty"] if operation=="ENTRY" else facts["position"]
    if action=="REDUCE_FOR_M6":
        proposal = reclaim([dict(owner="S2",known=True,ref=intent["sample_id"],role="SHORT",
                                 at=facts["first_fill"],qty=qty,step=step,net_unit=net_release)],gap=m6_gap)
        qty=proposal[0][2]
    if number(qty,positive=True)%number(step,positive=True):
        return result | {"action":"RECONCILE_ALERT"}
    revision = facts["revision"]
    if type(revision) is not int or revision < 0:
        return result | {"action":"RECONCILE_ALERT"}
    seq = 0 if operation=="ENTRY" else revision
    key = fingerprint([intent["owner"],METHOD,intent["sample_id"],operation,seq])
    params = order_parameters(intent,operation,quantity=qty,client_id="s2-"+key[:29],
                              remaining_short=facts["position"])
    return result | {"operation":operation, "params":params, "sequence":seq,
                     "alert":action.endswith("_ALERT")}


def funding_step(intent, *, um_available, spot_available, owner_redeemable, quota, cap,
                 wallet_fresh, m6_block, guard, expires, now):
    """Route just the USDT gap, then wait for actual reconciliation on the next tick."""
    from .s2_astar import cash_route
    if (wallet_fresh is not True or guard is not True or m6_block is not False
            or not intent["ready"] <= now < min(expires,intent["expiry"],intent["ready"]+60000)):
        return "FREEZE", "0"
    need = number(intent["reserve"],positive=True) - number(um_available)
    if need <= 0:
        return "FUNDS_READY", "0"
    # Rounding a wallet request up would authorize an extra debit.
    if need % number("0.00000001"):
        return "UNTRANSFERABLE_PRECISION", "0"
    action,value = cash_route(demand=need,spot=spot_available,redeemable=owner_redeemable,
                              quota=quota,m6_need=False,idle="0",minimum="0.01",cap=cap)
    return action,str(value)


def command(row):
    """Translate a committed operation to the existing adapter's method/path/params shape.

    Not a signed request. The caller has no choice of host, symbol, side,
    wallet direction or endpoint. Native sibling orders use the algo namespace.
    """
    from .s2_execution import order_parameters
    from .m6_earn import Transfer
    action, plan, cid = row["action"], row["intent"], row["client_id"]
    digest = fingerprint([row["owner"], METHOD, plan["sample_id"], action, plan["sequence"]])
    if (row["key"]!=digest or row["owner"]!=plan["owner"] or plan["method"]!=METHOD
            or plan["asset"] not in POOL or cid!="s2-"+digest[:29]):
        raise ValueError("S2_COMMAND_NOT_OWNED")
    symbol=plan["asset"]+"USDT"
    if action in {"SUBSCRIBE","REDEEM"}:
        move=Transfer(*row["owner"],plan["product"],action.lower(),plan["amount"],
                      digest,plan["authority"],plan["expiry"])
        return "POST",move.route(),move.parameters()
    if action in {"SPOT_TO_UM","UM_TO_SPOT"}:
        value=number(plan["amount"],positive=True)
        if value % number(".00000001"):
            raise ValueError("S2_TRANSFER_PRECISION")
        return "POST","/sapi/v1/asset/transfer",dict(type="MAIN_UMFUTURE" if action=="SPOT_TO_UM"
                    else "UMFUTURE_MAIN",asset="USDT",amount=format(value,"f"))
    if action in {"CANCEL_ENTRY","CANCEL_PROTECTION"}:
        origin = plan["cancel_of"]
        if (origin["owner"]!=row["owner"] or origin["intent"]["asset"]!=plan["asset"]
                or origin["intent"]["sample_id"]!=plan["sample_id"] or origin["state"]!="ACCEPTED"
                or not origin["native_ref"] or origin["action"] not in
                ({"ENTRY"} if action=="CANCEL_ENTRY" else {"STOP","TAKE"})):
            raise ValueError("S2_CANCEL_NOT_OWNED")
        original=fingerprint([row["owner"],METHOD,plan["sample_id"],origin["action"],origin["intent"]["sequence"]])
        if origin["key"]!=original or origin["client_id"]!="s2-"+original[:29]:
            raise ValueError("S2_CANCEL_REFERENCE_CHANGED")
        if action=="CANCEL_ENTRY":
            return "DELETE","/fapi/v1/order",dict(symbol=symbol,origClientOrderId=origin["client_id"])
        return "DELETE","/fapi/v1/algoOrder",dict(clientAlgoId=origin["client_id"])
    params=order_parameters(plan,action,quantity=plan["quantity"],client_id=cid,
                            remaining_short=plan["remaining_short"])
    route="/fapi/v1/algoOrder" if action in {"STOP","TAKE"} else "/fapi/v1/order"
    return "POST",route,params


def archived_delta(detector, before, receipt, *, decision, now):
    """Reconstruct the exact original prefix from a timely closed-minute receipt.

    The source owner supplies a verified prior prefix and receipt. The
    per-symbol acquisition timestamp is independent of the observation sheet
    completion time. Advance the publication clock only while it is live.
    """
    from .s2_astar import HOUR
    observed = receipt["observed"]
    rows = receipt["rows"]
    if (type(observed) is not int or not decision <= observed <= now < decision + 180_000
            or detector.digest(rows) != receipt["sha256"]):
        raise ValueError("S2_DELTA_UNQUALIFIED")
    detector.validate(before, 721)
    start = before[-1]["t"] + HOUR
    if not 0 < decision - start <= 24 * HOUR:
        raise ValueError("S2_PREFIX_STALE")
    expected = range(start, decision, 60_000)
    if len(rows) != len(expected) or any(
        int(row[0]) != ts or int(row[6]) != ts + 59_999 for row, ts in zip(rows, expected)
    ):
        raise ValueError("S2_MINUTE_GAP")
    after = (before + detector.hour_bars(rows))[-721:]
    detector.validate(after, 721)
    if after[-1]["t"] + HOUR != decision:
        raise ValueError("S2_PREFIX_NOT_CLOSED")
    return after


def observe_live_prefix(detector, before, receipt, *, asset, decision, clock):
    """Publish once before the end of the original minute, using the current clock."""
    from .s2_astar import observe
    now = clock()
    if not decision + 120_000 <= now < decision + 180_000:
        raise ValueError("S2_LATE_OR_EARLY_PUBLICATION")
    bars = archived_delta(detector, before, receipt, decision=decision, now=now)
    plan = observe(detector, asset, bars, decision=decision, observed=clock())
    if clock() >= decision + 180_000:
        raise ValueError("S2_LATE_OR_EARLY_PUBLICATION")
    return plan
