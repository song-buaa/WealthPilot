"""Private R07.3 consumer. One qualified leg per existing S2 cycle, no new job."""
import logging
import os
from datetime import datetime, timezone

from .spot_sizing import fingerprint, number
from .s2_execution import FLOW, FINAL, ledger
from .s2_owner_inputs import FUNDING_WINDOW_MS, project_entry_book
from .s2_runtime import shared_preview, m6_priority
from .s2_shared_entry import PIN, FIELD
from .s2_shared_dispatch import close_leg, send_leg, _permit
from .s2_wallet_roll import _require


def _reader():
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient, configuration
    return BinanceReadonlyClient(configuration(), attempts=1, timeout=FUNDING_WINDOW_MS / 1000)


def _receipts(rows, sample):
    return {k:r["receipt"] for k,r in rows.items()
            if r["action"] in FLOW and r["intent"]["sample_id"] == sample and r["state"] == "RECONCILED"}


def eligible_parent(owner, rows, parent, authority):
    """Historical releases and manual capital carry no right to sweep idle funds."""
    from .s2_shared_entry import verify
    from .s2_astar import METHOD
    leg = parent["intent"]
    seal = leg.get(FIELD)
    if not seal or parent["action"] != "ENTRY" or parent["state"] != "RECONCILED":
        return False
    start = parent["claimed_at"]
    # A journaled release of space proves neither a round trip nor the right
    # to sweep the manual reserve. Only a native close in this exact sleeve
    # can make cash returnable. No projection has this field for a legacy case.
    close = parent.get("round_trip")
    if (not close or parent["proof"] != fingerprint(close) or close.get("filled") is None
            or not number(close["filled"]) or close["parent"] != parent["key"]
            or close["native_ref"] != parent["native_ref"] or close["owner"] != owner
            or close["client_id"] != parent["client_id"] or close["asset"] != leg["asset"]
            or close["sample_id"] != leg["sample_id"] or close["pin"] != seal["pin"]
            or type(close["closed_at"]) is not int or not start < close["closed_at"]
            or not all(close[k] is True for k in ("flat","no_siblings","terminal","reconciled",
                       "orders_complete","trades_complete","income_complete","fees_matched","funding_matched"))):
        return False
    return (rows.get(parent["key"]) == parent and parent["owner"] == owner == leg["owner"]
            and leg["method"] == METHOD and leg["authority"] == authority["authorization_ref"]
            and parent["key"] == fingerprint([owner, METHOD, leg["sample_id"], "ENTRY", 0])
            and parent["client_id"] == "s2-"+parent["key"][:29]
            and parent.get("native_ref") and parent.get("proof") and leg["sequence"] == 0
            and leg["ready"] <= start < min(leg["expiry"],leg["ready"]+60_000)
            and seal["pin"] == os.environ.get(PIN)
            and verify(owner,authority,start,seal,active=False) == number(leg["liquid_cap"],positive=True)
            and all(r["state"] in FINAL for r in rows.values()))


def _sweep(factory, owner, rows, case, native, allocation, clock):
    """Only after the full native flat projection. No pending claim, no assumed joint UM."""
    with_gap = number(allocation["m6_gap"] or 0)
    # The last real opening wins, including canceled or manual generations.
    # Never fall back to a previous reviewed round trip on an empty signal set.
    parents = [r for r in rows.values() if r["action"] == "ENTRY"]
    if not parents:
        return None
    last = max(parents, key=lambda r:r["claimed_at"])
    if not eligible_parent(owner, rows, last, case):
        return None
    # The paid return uses a child namespace. Replaying the inbound sample
    # against a later post-fill balance would require the pre-fill wallet.
    sample = fingerprint(["S2_CLOSED_RETURN",owner,last["key"]])
    if any(r["claimed_at"] > last["claimed_at"] and
           r["action"] in {"REDEEM","SPOT_TO_UM","ENTRY"} for r in rows.values()):
        return None
    observed = native["observed_at"]
    # Use only this sample's confirmed prefunding. A win cannot sweep old
    # margin and a loss reduces the attributable return before any rounding.
    inbound = [r for r in rows.values() if r["action"]=="SPOT_TO_UM"
               and r["intent"]["sample_id"]==last["intent"]["sample_id"]]
    if not inbound:
        return None
    credit, = inbound
    from .s2_protection_case import signed
    lost = min(0, signed(last["round_trip"]["delta"]))
    own = number(credit["intent"]["amount"],positive=True) + lost
    if own <= 0:
        return None
    idle = min(own,number(native["um_available"]),number(allocation["shared_sleeves"]["um"]))
    _require(all(r["state"] in FINAL for r in rows.values()) and not native["occupied_s2"]
             and not native["non_s2_um_positions"] and not native["inflight"]
             and native["orders_complete"] and native["position_complete"]
             and allocation["settled_complete"] is True and not number(allocation["withheld"])
             and not allocation["occupied_s2"] and not allocation["m6_pending"]
             and last["round_trip"]["closed_at"] < observed and allocation["m6_gap"] is not None)
    book, proof = project_entry_book(owner, now=clock(), authority=case, native=native, allocation=allocation)
    _require(not book["occupied"] and book["m6_gap"] is not None and number(book["m6_gap"]) == with_gap)
    # Native coverage includes all positions, both conditional/order namespaces,
    # the actual paid close and the attributed margin cut. Missing income/fill
    # history has already vetoed allocation and cannot become idle here.
    return dict(owner=owner.copy(),asset="USDT",sample_id=sample,parent_key=last["key"],authority=case["authorization_ref"],
                source=fingerprint(proof),observed=clock(),owned_idle=str(idle),live_demand="0",
                flat_reconciled=True,fees_settled=True,funding_complete=True,margin_released=True,
                siblings_final=True,no_pending=True,demand_complete=True)


def _terms(owner, product, cut, allocation):
    from .s2_native_reader import _check_body, _ROUTES
    from .m6_earn import subscription_terms
    viewer = _reader()
    _require(viewer.config.account_id == owner[1])
    product_read, minimum, quota = subscription_terms(viewer)
    _require(product == product_read and viewer.config.account_id == owner[1])
    saved = _check_body(cut["receipts"]["earn"],_ROUTES["earn"])["rows"]
    if saved:
        item, = saved
        _require(item["productId"]==product and item["canRedeem"] is True
                 and item["autoSubscribe"] is False and not number(item["collateralAmount"]))
    held = number(allocation["shared_sleeves"]["earn"])
    _require(saved or not held)
    limit = number(allocation["shared_settled"])
    return dict(redemption_quota=str(held), redemption_minimum=".00000001",
                transfer_limit=str(limit)), minimum, quota


def bind_wallet(release, wallet):
    """Call from the private service only. Do not pass this object to the observation runtime."""
    scope, factory, clock = release.owner.copy(), release.factory, release.clock
    from .s2_native_cash import bind_evidence_read

    def reconcile(owner, row):
        _require(scope == owner == row["owner"] and row["action"] in FLOW)
        if row["state"] != "ACCEPTED":
            return "QUERY_ONLY_ALERT"
        reader = bind_evidence_read(scope.copy(), clock=clock, history_client=_reader())
        result = close_leg(factory, scope, row["key"],clock=clock,evidence_read=reader)
        return "RECONCILE_BEFORE_NEW_RISK" if result["state"]=="RECONCILED" else "QUERY_ONLY_ALERT"

    def advance(owner, decision, signals, book):
        if PIN not in os.environ:
            return None
        from .m6_earn_runtime import authority
        from .brokers.binance_s2_funding import QuantWallet
        parent=book["authority"]
        now=clock()
        _require(owner==scope and release.entry_gate(scope,parent["authorization_ref"],now)
                 and decision+180000<=now<decision+240000 and not book["occupied"])
        if release._cut is None or release._cut[0]["authority"] != parent:
            raise ValueError("S2_SHARED_HOST_SCOPE_CHANGED")
        native,allocation,batch = release._current
        _require(release._cut[1][FIELD]["snapshot"] == fingerprint(native)
                 and release._cut[1][FIELD]["allocation"] == fingerprint(allocation)
                 and release._cut[1][FIELD]["pin"] == os.environ[PIN]
                 and not native["non_s2_um_positions"])
        with factory() as db:
            rows=ledger(db,owner)
        _require(all(r["state"] in FINAL for r in rows.values()))
        permit=authority(*owner,now)
        product=permit["product"]
        _permit(owner,now,parent,product)
        back=None
        if not signals:
            back=_sweep(factory,owner,rows,parent,native,allocation,clock)
            if not back:
                # Private, same-cycle admission only. The health observer can report
                # NO_SETUP even when the execution host never consumed that sample.
                logging.getLogger("uvicorn.error.s2_health").info(
                    "component=s2_health decision=%d code=SHARED_IDLE_CUT", decision)
                return None
        limits,minimum,quota=_terms(owner,product,batch,allocation)
        if back:
            limits.update(return_proof=back)
            if datetime.fromtimestamp(now/1000,timezone.utc).day!=1 and not m6_priority(now, book["m6_gap"], book["m6_pending"]):
                limits["earn_terms"]=dict(owner=owner,asset="USDT",observed=back["observed"],source=back["source"],
                    approved=True,band_open=True,product=product,approval=permit["digest"],minimum=str(minimum),
                    quota=str(quota),cap=allocation["shared_sleeves"]["spot"],next_band_reserve=str(max(number(0), number(allocation["m6_reserved"]) - number(allocation["shared_sleeves"]["spot"]))))
        summary=shared_preview(factory,scope,signals,now=clock(),authority=parent,native=native,
                               allocation=allocation,**limits)
        if summary["action"] not in FLOW:
            return None if summary["action"] in {"FUNDS_READY","IDLE"} else "RECONCILE_BEFORE_NEW_RISK"
        sid=summary["sample_id"]
        if signals:
            _require(signals[0].sample_id==sid)
        def read_cut(bound,doc):
            tick=clock()
            _require(bound==scope and doc==parent and release.entry_gate(bound,parent["authorization_ref"],tick)
                     and decision+180000 <= tick < decision+240000 and release._current == (native,allocation,batch)
                     and list(release.readers.signal_read(decision,tick))==signals)
            return native,allocation,signals
        result=send_leg(factory,owner,clock=clock,product=product,sample_id=sid,
                        read_cut=read_cut,receipts=_receipts(rows,sid),
                        transport=QuantWallet(factory,owner),**limits)
        return "RECONCILE_BEFORE_NEW_RISK" if result=="AWAIT_NATIVE_SETTLEMENT" else "QUERY_ONLY_ALERT"

    class BoundWallet:
        def reconcile_flat(self, owner, row):
            from .s2_shared_close import reconcile_close
            _require(owner == scope and PIN in os.environ and row["intent"][FIELD]["pin"]==os.environ[PIN])
            reconcile_close(release,owner,row)

        observe = staticmethod(wallet.observe)

        def advance(self, owner, decision, signals, book):
            return advance(owner, decision, signals, book)

        def reconcile(self, owner, row):
            return reconcile(owner, row)

    return BoundWallet()
